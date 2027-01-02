import base64
import json
from collections import defaultdict

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count
from django.http import HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.text import slugify
from django.views.decorators.cache import cache_control
from django.views.decorators.http import conditional_page, require_POST

from game.forms import TagSelectMultiple
from game.models import Game, opens_every_game
from maps import editing, kml, property_sheets, searchlight
from maps.copying import copy_map
from maps.importing import KIND_LABELS, KINDS, MapImportError, import_map, load_json
from maps.models import (
    DISPLAY_SETTINGS,
    KmlUpload,
    Landmark,
    Line,
    Map,
    MapVersion,
    RoutePoint,
    Zone,
    theme_context,
    timezone_names,
)
from maps.properties import property_choices
from maps.versions import VersionError, delete_version, new_version

# Create your views here.


def _load(form, mp, rows, replace=KINDS):
    """Load `rows()` (the four row lists) into the map version `mp`, replacing the kinds in `replace`;
    the summary, or None after adding a form error."""
    try:
        with transaction.atomic():
            return import_map(mp, **rows(), replace=replace)
    except MapImportError as error:
        form.add_error(None, str(error))
        return None


class MapFilesForm(forms.Form):
    """The four JSON files a map is loaded from (see maps/importing.py)."""
    zones = forms.FileField(label="Map Zones", required=True)
    lines = forms.FileField(label="Map Lines", required=True)
    route_points = forms.FileField(label="Map Route Points", required=True)
    landmarks = forms.FileField(label="Map Landmarks", required=True)

    def load(self, mp):
        return _load(self, mp, lambda: {
            name: load_json(self.cleaned_data[name], self.fields[name].label)
            for name in ("zones", "lines", "route_points", "landmarks")
        })


def replace_field():
    """Which kinds a re-import replaces (maps/importing.py); the others stay as they are."""
    return forms.MultipleChoiceField(
        label="What to replace", choices=list(KIND_LABELS.items()), initial=list(KINDS),
        widget=forms.CheckboxSelectMultiple,
        help_text="What you leave unticked stays as it is, e.g. landmarks you set up in the map editor.")


class MapFilesReimportForm(MapFilesForm):
    """Re-importing from the four files: only the files of what is replaced are needed."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["replace"] = replace_field()
        self.order_fields(["replace"])  # first: it decides which files are needed
        for name in KINDS:
            self.fields[name].required = False
            self.fields[name].help_text = "Only needed when you replace these."

    def clean(self):
        cleaned = super().clean()
        for name in cleaned.get("replace", []):
            if not cleaned.get(name):
                self.add_error(name, f"Add the {self.fields[name].label.lower()} file to replace them.")
        return cleaned

    def load(self, mp):
        replace = self.cleaned_data["replace"]
        return _load(self, mp, lambda: {
            name: load_json(self.cleaned_data[name], self.fields[name].label) for name in replace
        }, replace)


class MapForm(MapFilesForm):
    name = forms.CharField(label="Map Name", max_length=200)
    field_order = ["name"]


class SearchlightFilesForm(forms.Form):
    """A Searchlight game file (see maps/searchlight.py). Its own prefix keeps it
    apart from the map files form on the same page."""
    prefix = "searchlight"

    game = forms.FileField(label="Searchlight game file", help_text="The *.game.json file Searchlight exports.")
    zone_layer = forms.CharField(
        label="Zone layer", required=False, max_length=200,
        help_text="The region layer that becomes the zones, e.g. Arrondissement. Leave it empty to use the "
                  "first region layer with hiding zones in it, or else the play area.")
    landmark_layers = forms.CharField(
        label="Landmark layers", required=False, max_length=1000,
        help_text="Point layers whose sites become landmarks, comma-separated, e.g. Museum, Park. Each "
                  "layer's name becomes its landmarks' category, which bounty drops pick from. Leave it "
                  "empty to use every point layer.")

    def clean_game(self):
        try:
            self.game_data = json.load(self.cleaned_data["game"])
        except (ValueError, UnicodeDecodeError) as error:
            raise forms.ValidationError(f"This is not valid JSON: {error}") from error
        if not isinstance(self.game_data, dict):
            raise forms.ValidationError("This should hold one object ({...}), as Searchlight exports it.")
        return self.cleaned_data["game"]

    def load(self, mp):
        return _load(self, mp, lambda: searchlight.convert(
            self.game_data, zone_layer=self.cleaned_data["zone_layer"],
            landmark_layers=self.cleaned_data["landmark_layers"]))


class SearchlightReimportForm(SearchlightFilesForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["replace"] = replace_field()
        self.order_fields(["replace"])  # first, as with the map files

    def load(self, mp):
        return _load(self, mp, lambda: searchlight.convert(
            self.game_data, zone_layer=self.cleaned_data["zone_layer"],
            landmark_layers=self.cleaned_data["landmark_layers"]), self.cleaned_data["replace"])


class SearchlightMapForm(SearchlightFilesForm):
    name = forms.CharField(label="Map Name", max_length=200, required=False,
                           help_text="Leave it empty to use the game's name.")
    field_order = ["name"]

    def map_name(self) -> str:
        name = self.cleaned_data["name"] or self.game_data.get("name")
        return name.strip()[:200] if isinstance(name, str) and name.strip() else "Searchlight game"


def _import_forms(request, files_form, searchlight_form):
    """Both import forms for the page, with the posted one bound: (files, searchlight, posted)."""
    if request.method != "POST":
        return files_form(), searchlight_form(), None
    if request.POST.get("importer") == "searchlight":
        return files_form(), searchlight_form(data=request.POST, files=request.FILES), "searchlight"
    return files_form(data=request.POST, files=request.FILES), searchlight_form(), "files"


class KmlFileForm(forms.Form):
    """The first step of a KML import: the file, which is read and kept until the layers are assigned."""
    prefix = "kml"

    file = forms.FileField(label="KML file", help_text="A .kml or .kmz file, such as a Google My Maps export. "
                           "Next you say what each of its layers is for.")

    def clean_file(self):
        try:
            self.kml_text = kml.read_upload(self.cleaned_data["file"])
            kml.parse(self.kml_text)
        except MapImportError as error:
            raise forms.ValidationError(str(error)) from error
        return self.cleaned_data["file"]


class KmlLayersForm(forms.Form):
    """The second step of a KML import: what each layer of the file is for (see maps/kml.py)."""

    def __init__(self, document: kml.Document, *args, new_map: bool, **kwargs):
        super().__init__(*args, **kwargs)
        self.document = document
        if new_map:
            self.fields["name"] = forms.CharField(label="Map Name", max_length=200, initial=document.name[:200])
        else:
            self.fields["replace"] = replace_field()
        guessed_zones = False
        for number, layer in enumerate(document.layers):
            roles = layer.roles()
            initial = _guess_role(layer, guessed_zones)
            guessed_zones = guessed_zones or initial == kml.ZONES
            self.fields[f"layer_{number}"] = forms.ChoiceField(
                label=layer.name, help_text=layer.summary(), initial=initial, required=False,
                choices=[(role, kml.ROLE_LABELS[role]) for role in roles])

    def roles(self) -> list[str]:
        return [self.cleaned_data[f"layer_{number}"] for number in range(len(self.document.layers))]

    def load(self, mp):
        """Import the file into `mp`; (summary, notes), or (None, []) after adding a form error."""
        try:
            rows, notes = kml.convert(self.document, self.roles())
        except MapImportError as error:
            self.add_error(None, str(error))
            return None, []
        return _load(self, mp, lambda: rows, self.cleaned_data.get("replace", KINDS)), notes


def _guess_role(layer: kml.Layer, guessed_zones) -> str:
    """A first guess for a layer: lines are lines, points landmarks, and the first layer of shapes the zones.

    A layer with open lines is lines even when some are closed: a circle line
    is a line, not an area."""
    roles = layer.roles()
    if kml.ZONES in roles and not guessed_zones and layer.count("lines") == layer.count("boundaries"):
        return kml.ZONES
    if kml.LINES in roles:
        return kml.LINES
    if kml.LANDMARKS in roles:
        return kml.LANDMARKS
    return kml.LEAVE_OUT


class MapSettingsForm(forms.ModelForm):
    class Meta:
        model = Map
        # The display switches take their labels from the fields' verbose names.
        fields = ["name", "timezone", "theme", *DISPLAY_SETTINGS, "shown_properties"]
        widgets = {"timezone": forms.Select(choices=[(name, name) for name in timezone_names()])}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = Map._meta.get_field("shown_properties")
        self.fields["shown_properties"] = forms.MultipleChoiceField(
            label="Show properties", required=False, help_text=field.help_text, widget=TagSelectMultiple,
            choices=property_choices(self.instance.latest_version().id, self.instance.shown_properties),
        )


@login_required
@permission_required("map.change_map", raise_exception=True)
def edit_map(request, id: str):
    mp = get_object_or_404(Map, id=id)
    form = MapSettingsForm(data=request.POST, instance=mp) if request.method == "POST" else MapSettingsForm(instance=mp)
    if form.is_valid():
        form.save()
        messages.success(request, f"Saved {mp.name}.")
        return redirect("map.list")
    return render(request, "import_map.html", {"form": form, "map": mp, "title": f"Edit {mp.name}", "submit": "Save"})


@login_required
@permission_required("map.add_map", raise_exception=True)
def import_files(request):
    files_form, searchlight_form, posted = _import_forms(request, MapForm, SearchlightMapForm)
    form = searchlight_form if posted == "searchlight" else files_form
    if posted and form.is_valid():
        name = form.map_name() if posted == "searchlight" else form.cleaned_data["name"]
        with transaction.atomic():
            new_map = Map.objects.create(name=name)
            summary = form.load(new_map)
            if not summary:
                transaction.set_rollback(True)  # no empty map when the files are wrong
        if summary:
            messages.success(request, f"Imported {new_map.name}. {summary.text()}")
            if Map.objects.visible_to(request.user).filter(id=new_map.id).exists():
                return redirect("map.view", new_map.id)
            return redirect("map.list")
    return render(request, "import_map.html", {
        "form": files_form, "searchlight_form": searchlight_form, "posted": posted,
        "kml_form": KmlFileForm(), "kml_url": reverse("map.import_kml"),
        "title": "Import map", "submit": "Import",
    })


@login_required
@permission_required("map.change_map", raise_exception=True)
def reimport_files(request, id: str):
    """Load new files into a new version of an existing map. What is in both keeps its key (see
    maps/importing.py), so games can move to the new version and keep their claims."""
    mp = get_object_or_404(Map, id=id)
    files_form, searchlight_form, posted = _import_forms(request, MapFilesReimportForm, SearchlightReimportForm)
    form = searchlight_form if posted == "searchlight" else files_form
    if posted and form.is_valid():
        with transaction.atomic():
            version = new_version(mp, note=f"Re-import ({'Searchlight' if posted == 'searchlight' else 'files'})")
            summary = form.load(version)
            if not summary:
                transaction.set_rollback(True)  # no version when the files are wrong
        if summary:
            messages.success(request, f"Re-imported {mp.name} as {version.label}. {summary.text()}")
            return redirect("map.versions", mp.id)
    return render(request, "import_map.html", {
        "form": files_form, "searchlight_form": searchlight_form, "posted": posted,
        "kml_form": KmlFileForm(), "kml_url": reverse("map.reimport_kml", args=[mp.id]),
        "map": mp, "title": f"Re-import {mp.name}", "submit": "Re-import",
        "intro": "The files go into a new version of the map, a copy of the latest; games keep the "
                 "version they play on until they move. Route points, landmarks, zones and lines with "
                 "the same name stay the same place, so a game that moves keeps its claims there. What "
                 "the files no longer have is left out of the new version. Pick what to replace: the "
                 "rest stays as it is.",
    })


@login_required
def import_kml(request, id: str | None = None):
    """Step one of a KML import: upload the file. It is kept (KmlUpload) for step two, `import_kml_layers`."""
    mp = _kml_target(request, id)
    if isinstance(mp, HttpResponse):
        return mp
    form = KmlFileForm(data=request.POST, files=request.FILES) if request.method == "POST" else KmlFileForm()
    if form.is_valid():
        KmlUpload.clear_stale()
        upload = KmlUpload.objects.create(user=request.user, map=mp, file_name=form.cleaned_data["file"].name[:255],
                                          kml=form.kml_text)
        return redirect("map.import_kml_layers", upload.id)
    return render(request, "import_map.html", {
        "form": form, "map": mp, "submit": "Next",
        "title": f"Re-import {mp.name} from KML" if mp else "Import map from KML",
    })


@login_required
def import_kml_layers(request, upload: str):
    """Step two of a KML import: say what each layer is for, and import."""
    upload = get_object_or_404(KmlUpload, id=upload, user=request.user)
    mp = _kml_target(request, upload.map_id)
    if isinstance(mp, HttpResponse):
        return mp
    try:
        document = kml.parse(upload.kml)
    except MapImportError as error:  # it parsed in step one; only a change to the parser gets here
        upload.delete()
        messages.error(request, str(error))
        return redirect("map.import")
    data = request.POST if request.method == "POST" else None
    form = KmlLayersForm(document, data=data, new_map=mp is None)
    if data is not None and form.is_valid():
        with transaction.atomic():
            target = mp or Map.objects.create(name=form.cleaned_data["name"])
            version = new_version(mp, note="Re-import (KML)") if mp else target.latest_version()
            summary, notes = form.load(version)
            if summary:
                upload.delete()
            else:
                transaction.set_rollback(True)  # no empty map when the file does not import
        if summary:
            done = f"Re-imported {target.name} as {version.label}" if mp else f"Imported {target.name}"
            messages.success(request, f"{done}. {summary.text()}")
            for note in notes:
                messages.warning(request, note)
            if mp:
                return redirect("map.versions", mp.id)
            if Map.objects.visible_to(request.user).filter(id=target.id).exists():
                return redirect("map.view", target.id)
            return redirect("map.list")
    return render(request, "import_kml_layers.html", {
        "form": form, "map": mp, "upload": upload,
        "title": f"Re-import {mp.name} from KML" if mp else "Import map from KML",
        "submit": "Re-import" if mp else "Import",
        "back": reverse("map.reimport_kml", args=[mp.id]) if mp else reverse("map.import_kml"),
    })


def _kml_target(request, id) -> Map | None | HttpResponse:
    """The map a KML import goes into (None for a new one), or the response that refuses it."""
    if id is None:
        if not request.user.has_perm("map.add_map"):
            raise PermissionDenied
        return None
    if not request.user.has_perm("map.change_map"):
        raise PermissionDenied
    return get_object_or_404(Map, id=id)


def _version(mp: Map, number: int | None) -> MapVersion:
    """Version `number` of the map, or its latest for None."""
    if number is None:
        return mp.latest_version()
    return get_object_or_404(MapVersion, map=mp, number=number)


def _in_use_reason(version: MapVersion) -> str:
    names = ", ".join(f"“{game.name}”" for game in version.games())
    return f"games play on it ({names})"


@login_required
@permission_required("map.change_map", raise_exception=True)
def editor(request, id: str, number: int | None = None):
    """The map editor: move and change places in a version of the map (maps/editing.py,
    static/js/map-editor.js); without a number its latest version."""
    mp = get_object_or_404(Map, id=id)
    version = _version(mp, number)
    if version.in_use():
        messages.error(request, f"{version.label} of {mp.name} cannot be edited: {_in_use_reason(version)}. "
                                "Make a new version and edit that.")
        return redirect("map.versions", mp.id)
    return render(request, "map_editor.html", {
        "map": mp,
        "version": version,
        "config": {
            "mapName": f"{mp.name} {version.label}",
            "mapDataUrl": reverse("map.version_data", args=[mp.id, version.number]),
            "editUrl": reverse("map.version_editor_edit", args=[mp.id, version.number]),
            "backUrl": reverse("map.versions", args=[mp.id]),
            "csrfToken": get_token(request),
        },
        **theme_context(mp, f"map-{mp.id}"),
    })


@login_required
@permission_required("map.change_map", raise_exception=True)
@require_POST
def editor_edit(request, id: str, number: int | None = None):
    """Make one edit (a JSON object, see maps/editing.py) to a version of the map (its latest without a
    number); answers what changed, or {"error"} with status 400."""
    mp = _version(get_object_or_404(Map, id=id), number)
    try:
        edit = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "The edit is not valid JSON."}, status=400)
    try:
        changes = editing.apply(mp, edit)
    except editing.EditError as error:
        return JsonResponse({"error": str(error)}, status=400)
    return JsonResponse(changes.to_dict())


class SheetForm(forms.Form):
    """Which properties a sheet to download has (maps/property_sheets.py)."""
    COMMA, SEMICOLON = ",", ";"

    properties = forms.MultipleChoiceField(required=False)
    new_name = forms.CharField(required=False, max_length=property_sheets.NAME_LENGTH)
    new_kind = forms.ChoiceField(choices=[("single", "Single value"), ("list", "List")], required=False)
    separator = forms.ChoiceField(choices=[
        (COMMA, "Comma (Google Sheets, LibreOffice, English Excel)"),
        (SEMICOLON, "Semicolon (Excel in Dutch, German and most of Europe)"),
    ], required=False)

    def __init__(self, found, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["properties"].choices = [(info.name, info.name) for info in found]


# How many changes the preview of a sheet lists. What is removed comes first.
PREVIEW_CHANGES = 500


@login_required
@permission_required("map.change_map", raise_exception=True)
def properties(request, id: str, number: int):
    """The properties of a version's route points as a sheet (maps/property_sheets.py): pick what to
    download, or upload one. An upload first shows what it would change; saving is a second post, which
    brings the sheet along and is refused when the changes are no longer those shown."""
    mp = get_object_or_404(Map, id=id)
    version = _version(mp, number)
    context = {"map": mp, "version": version, "found": property_sheets.describe(version), "in_use": version.in_use(),
               "form": SheetForm([]), **theme_context(mp, f"map-{mp.id}")}
    if request.method != "POST":
        return render(request, "map_properties.html", context)
    try:
        if "save" in request.POST:
            try:
                data = base64.b64decode(request.POST.get("sheet", ""), validate=True)
            except ValueError as error:
                raise property_sheets.SheetError("Upload the sheet again.") from error
        elif "file" in request.FILES:
            if request.FILES["file"].size > property_sheets.MAX_SHEET_BYTES:
                raise property_sheets.SheetError("The file is too large (at most 1 MB).")
            data = request.FILES["file"].read()
        else:
            raise property_sheets.SheetError("Pick a file to import.")
        if context["in_use"]:
            raise property_sheets.SheetError(f"{version.label} cannot change: {_in_use_reason(version)}.")
        sheet = property_sheets.read(property_sheets.decode(data))
        if "save" in request.POST:
            done = property_sheets.apply(version, sheet, request.POST.get("digest", ""))
            if done is not None:
                count = len(done.route_points)
                messages.success(request, f"Changed the properties of {count} route point{'' if count == 1 else 's'}.")
                return redirect("map.version_properties", mp.id, version.number)
            messages.warning(request, "The map changed since you saw this preview. Check it again.")
        plan = property_sheets.plan(version, sheet)
    except property_sheets.SheetError as error:
        return render(request, "map_properties.html", {**context, "error": str(error)}, status=400)
    return render(request, "map_properties_preview.html", {
        **context, "plan": plan, "sheet": base64.b64encode(data).decode(), "shown": plan.changes[:PREVIEW_CHANGES],
        "more": max(0, len(plan.changes) - PREVIEW_CHANGES),
        "counts": [(action, plan.count(action)) for action in ("removed", "changed", "added")],
    })


@login_required
@permission_required("map.change_map", raise_exception=True)
def properties_sheet(request, id: str, number: int):
    """Download a version's sheet with the picked properties."""
    mp = get_object_or_404(Map, id=id)
    version = _version(mp, number)
    found = property_sheets.describe(version)
    form = SheetForm(found, data=request.GET)
    try:
        if not form.is_valid():
            raise property_sheets.SheetError("Pick the properties again: the map changed, or the new name is too long.")
        values = form.cleaned_data
        text = property_sheets.write(version, values["properties"], new=values["new_name"],
                                     new_is_list=values["new_kind"] == "list",
                                     delimiter=values["separator"] or SheetForm.COMMA)
    except property_sheets.SheetError as error:
        return render(request, "map_properties.html", {
            "map": mp, "version": version, "found": found, "in_use": version.in_use(), "form": SheetForm([]),
            "error": str(error), **theme_context(mp, f"map-{mp.id}"),
        }, status=400)
    # The mark at the start tells Excel that it is UTF-8.
    response = HttpResponse("\ufeff" + text, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{slugify(mp.name) or "map"}-{version.label}-properties.csv"'
    return response


class CopyMapForm(forms.Form):
    name = forms.CharField(label="Name of the copy", max_length=200)


@login_required
@permission_required("map.add_map", raise_exception=True)
def copy(request, id: str):
    """A new map with the same zones, lines, route points and landmarks, and no games (see maps/copying.py)."""
    source = get_object_or_404(Map.objects.visible_to(request.user), id=id)
    if request.method == "POST":
        form = CopyMapForm(data=request.POST)
        if form.is_valid():
            mp = copy_map(source, name=form.cleaned_data["name"])
            messages.success(request, f"Copied {source.name} to {mp.name}.")
            return redirect("map.list")
    else:
        form = CopyMapForm(initial={"name": f"{source.name} (copy)"})
    return render(request, "import_map.html", {
        "form": form, "map": source, "title": f"Copy {source.name}", "submit": "Copy",
        "intro": "The copy is a new map with the zones, lines, route points and landmarks of the "
                 "latest version, and no games or older versions.",
    })


@login_required
def map_list(request):
    maps = list(Map.objects.visible_to(request.user).order_by("name"))
    latest = {}
    for version in MapVersion.objects.filter(map__in=maps).order_by("map_id", "number"):
        latest[version.map_id] = version  # the last one wins
    used = set(Game.objects.filter(map_version__in=latest.values()).values_list("map_version_id", flat=True))
    for mp in maps:
        mp.latest = latest.get(mp.id)
        mp.latest_in_use = mp.latest is not None and mp.latest.id in used
    return render(request, "map_list.html", {"maps": maps})


@login_required
def view_map(request, id: str, number: int | None = None):
    """The map with the places of one version (its latest without a number)."""
    mp = get_object_or_404(Map.objects.visible_to(request.user), id=id)
    version = _version(mp, number)
    return render(request, "map.html", {
        "map": mp,
        "version": version,
        "config": {"mapDataUrl": reverse("map.version_data", args=[mp.id, version.number])},
        **theme_context(mp, f"map-{mp.id}"),
    })


class NewVersionForm(forms.Form):
    based_on = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    note = forms.CharField(max_length=200, required=False, label="What it is for")


@login_required
@permission_required("map.change_map", raise_exception=True)
def versions(request, id: str):
    """A map's versions, newest first, with the games on each: make a new one, edit, or delete those no game uses."""
    mp = get_object_or_404(Map, id=id)
    games = defaultdict(list)
    for game in Game.objects.filter(map=mp).order_by("name", "id"):
        games[game.map_version_id].append(game)
    rows = []
    counts = {model: dict(model.objects.filter(map=mp).values_list("version").annotate(n=Count("id")))
              for model in (Zone, Line, RoutePoint, Landmark)}
    for version in mp.versions.order_by("-number").select_related("based_on"):
        version.game_list = games.get(version.id, [])
        version.counts = []
        for model in (Zone, Line, RoutePoint, Landmark):
            n = counts[model].get(version.id, 0)
            version.counts.append((n, model._meta.verbose_name if n == 1 else model._meta.verbose_name_plural))
        rows.append(version)
    return render(request, "map_versions.html", {
        "map": mp, "versions": rows, "latest": rows[0] if rows else None, "form": NewVersionForm(),
    })


@login_required
@permission_required("map.change_map", raise_exception=True)
@require_POST
def version_create(request, id: str):
    """A new version, a copy of the one posted (`based_on`), to edit or re-import."""
    mp = get_object_or_404(Map, id=id)
    form = NewVersionForm(data=request.POST)
    if not form.is_valid():
        messages.error(request, "Pick the version to start from.")
        return redirect("map.versions", mp.id)
    based_on = get_object_or_404(MapVersion, map=mp, number=form.cleaned_data["based_on"])
    note = form.cleaned_data["note"] or f"Copy of {based_on.label}"
    version = new_version(mp, based_on=based_on, note=note)
    messages.success(request, f"Made {version.label} of {mp.name} from {based_on.label}. Edit it or re-import it; "
                              "it stays editable until a game plays on it.")
    return redirect("map.versions", mp.id)


@login_required
@permission_required("map.change_map", raise_exception=True)
@require_POST
def version_delete(request, id: str, number: int):
    """Delete a version no game plays on; deleting the last one deletes the map."""
    mp = get_object_or_404(Map, id=id)
    version = get_object_or_404(MapVersion, map=mp, number=number)
    try:
        map_gone = delete_version(version)
    except VersionError as error:
        messages.error(request, str(error))
        return redirect("map.versions", mp.id)
    if map_gone:
        messages.success(request, f"Deleted {mp.name}: {version.label} was its last version.")
        return redirect("map.list")
    messages.success(request, f"Deleted {version.label} of {mp.name}.")
    return redirect("map.versions", mp.id)


def sees_landmarks(user, mp: Map) -> bool:
    """Whether `user` may see a map's landmarks: those who manage maps or
    games, and the helpdesk of a game on this map. Not players: they would
    know where the next bounties can drop. They get a game's bounties from the
    game itself.
    """
    if user.has_perm("map.view_map") or user.has_perm("map.change_map") or opens_every_game(user):
        return True
    return Game.objects.filter(map=mp, helpdesk=user).exists()


@login_required
@conditional_page
@cache_control(private=True, no_cache=True)
def map_data(request, id: str, number: int | None = None):
    """The geometry of a version of the map (its latest without a number), for the map pages.
    Zones make it large, and it rarely changes: the browser keeps it and asks again with its
    ETag, and an unchanged map is answered with an empty 304."""
    mp = get_object_or_404(Map.objects.visible_to(request.user), id=id)
    version = _version(mp, number)
    return JsonResponse({
        "map": {**mp.to_dict(), "version": version.number},
        "lines": Line.of_version(version),
        "route_points": RoutePoint.of_version(version),
        "landmarks": Landmark.of_version(version) if sees_landmarks(request.user, mp) else [],
        "zones": Zone.of_version(version),
    })

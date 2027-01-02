"""Setting up games outside the admin: settings, teams and helpdesk. Features add
their own setup pages (bounties/views.py, challenges/views.py).

Everything here needs the `game.change_game` permission (give it to a group,
e.g. the devs, in the admin). Maps stay in the admin.

Setting games up does not make anyone part of running them: on the game map
devs only see what their role there allows (player, helpdesk or neither; see
`game.views.Audience`). The helpdesk runs a game while it is played.
"""
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.timezone import now
from django.views.decorators.http import require_POST

from game.copying import copy_game
from game.features import features
from game.forms import (
    CopyGameForm,
    GameForm,
    MapSettingsForm,
    TeamForm,
    VocabularyForm,
)
from game.map_versions import CannotMove, move_to_version
from game.models import (
    Claim,
    CoinTransfer,
    Game,
    GameAction,
    GameWipe,
    MemberLocation,
    Team,
    TeamPosition,
)
from game.resetting import can_reset, reset_game
from game.wipes import WIPE_DELAYS, CannotWipe, cancel_wipe, plan_wipe, wipe_now
from maps.models import MapVersion

PERMISSION = "game.change_game"


def setup_required(view):
    """Logged in with `game.change_game`; others get a 403."""
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not (request.user.is_active and request.user.has_perm(PERMISSION)):
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return wrapped


@setup_required
def game_list(request):
    games = (
        Game.objects.select_related("map", "wipe")
        .annotate(team_count=Count("team", distinct=True))
        .in_play_order()
    )
    return render(request, "game/setup/game_list.html", {"games": games})


def feature_forms(game: Game | None, data) -> list[tuple[str, object]]:
    """(title, form) for the settings of each feature (game/features.py), on the
    game's settings page under the game's own settings. `game` is None for a new game."""
    return [(feature.title, form) for feature in features()
            if (form := feature.settings_form(game, data)) is not None]


def all_valid(form, forms) -> bool:
    """Whether the game's settings and every feature's are valid (each checked, so each shows its errors)."""
    return all([form.is_valid(), *(f.is_valid() for _, f in forms)])


def save_feature_forms(game: Game, forms) -> None:
    for _, form in forms:
        form.instance.game = game
        form.save()


@setup_required
def game_create(request):
    form = GameForm(posted(request))
    forms = feature_forms(None, posted(request))
    if request.method == "POST" and all_valid(form, forms):
        with transaction.atomic():
            game = form.save()
            save_feature_forms(game, forms)
        messages.success(request, f"Created “{game}”. Add its teams next.")
        return redirect("game.setup.edit", game.id)
    return render(request, "game/setup/game_form.html", {"form": form, "feature_forms": forms})


@setup_required
def game_edit(request, game_id):
    game = get_object_or_404(Game, id=game_id)
    form = GameForm(posted(request), instance=game)
    forms = feature_forms(game, posted(request))
    if request.method == "POST" and all_valid(form, forms):
        with transaction.atomic():
            current = Game.objects.select_for_update().get(id=game.id)
            before = current.override
            game.keep_clock_of(current)
            if "override" not in form.changed_data:
                # The page may have been open for a while: keep what the helpdesk
                # switched the game to since, instead of what the page showed.
                game.override = before
            form.save()
            save_feature_forms(game, forms)
            if game.override != before and not game.always_open:
                # Open maps follow it, as when the helpdesk switches (views.set_override).
                GameAction.objects.create(
                    game=game, user=request.user, created_at=now(), event_type="game.override",
                    event_content={"override": game.override},
                )
        messages.success(request, f"Saved “{game}”.")
        return redirect("game.setup.edit", game.id)
    return render(request, "game/setup/game_form.html", {
        "form": form,
        "feature_forms": forms,
        "game": game,
        "can_reset": can_reset(game),
        "wipe": GameWipe.objects.filter(game=game).select_related("user").first(),
        "reset_days": WIPE_DELAYS[GameWipe.Kind.RESET].days,
        "delete_days": WIPE_DELAYS[GameWipe.Kind.DELETE].days,
        **map_version_context(game),
        "teams": game.team_set.order_by("name").prefetch_related("users"),
        # Sections the features it uses add, such as the bounty drops (game/features.py).
        "feature_sections": [s for s in (f.setup_section(game) for f in features(game)) if s is not None],
    })


@setup_required
def game_copy(request, game_id):
    source = get_object_or_404(Game, id=game_id)
    form = CopyGameForm(posted(request), initial={"name": f"{source.name} (copy)"}, source=source)
    if request.method == "POST" and form.is_valid():
        game = copy_game(source, **form.copy_kwargs())
        messages.success(request, f"Created “{game}” from the setup of “{source}”. Schedule it when it is ready.")
        return redirect("game.setup.edit", game.id)
    return render(request, "game/setup/game_copy.html", {
        "form": form,
        "source": source,
        "team_count": source.team_set.count(),
        "player_count": source.team_set.values("users").exclude(users=None).distinct().count(),
        "helpdesk_count": source.helpdesk.count(),
    })


@setup_required
@require_POST
def game_reset(request, game_id):
    game = get_object_or_404(Game, id=game_id)
    if not can_reset(game):
        messages.error(request, f"“{game}” has already run, so it cannot be reset here.")
    else:
        reset_game(game, request.user)
        messages.success(request, f"Reset “{game}”: nothing has happened in it yet.")
    return redirect("game.setup.edit", game.id)


@setup_required
@require_POST
def game_wipe(request, game_id, kind):
    """Reset or delete a live game, also one that has run, after a delay (game/wipes.py)."""
    if kind not in GameWipe.Kind.values:
        raise Http404
    game = get_object_or_404(Game.objects.select_related("map"), id=game_id)
    try:
        wipe = plan_wipe(game, kind, request.user)
    except CannotWipe as error:
        messages.error(request, str(error))
    else:
        done = "deleted" if kind == GameWipe.Kind.DELETE else "reset"
        messages.success(request, f"“{game}” will be {done} on {game.local(wipe.due_at):%Y-%m-%d %H:%M}. "
                                  "You can cancel that until then.")
    return redirect("game.setup.edit", game.id)


@setup_required
@require_POST
def game_wipe_now(request, game_id, kind):
    """Do a planned reset or deletion without waiting (game/wipes.py). Admins only: it skips the
    time in which others can call it off."""
    if not request.user.is_superuser:
        raise PermissionDenied
    game = get_object_or_404(Game, id=game_id)
    try:
        wipe_now(game, kind, request.user)
    except CannotWipe as error:
        messages.error(request, str(error))
        return redirect("game.setup.edit", game.id)
    if kind == GameWipe.Kind.DELETE:
        messages.success(request, f"Deleted “{game}”.")
        return redirect("game.setup.list")
    messages.success(request, f"Reset “{game}”: nothing has happened in it yet.")
    return redirect("game.setup.edit", game.id)


@setup_required
@require_POST
def game_cancel_wipe(request, game_id):
    game = get_object_or_404(Game, id=game_id)
    if cancel_wipe(game):
        messages.success(request, f"Cancelled: “{game}” stays as it is.")
    else:
        messages.error(request, f"“{game}” was not being reset or deleted.")
    return redirect("game.setup.edit", game.id)


def map_version_context(game: Game) -> dict:
    """The game's map version for its setup page, with the others it may move to (game/map_versions.py)."""
    versions = list(game.map.versions.order_by("-number"))
    return {
        "map_version": game.map_version,
        "latest_map_version": versions[0] if versions else None,
        "other_map_versions": [v for v in versions if v.id != game.map_version_id],
        # Live games move only while fresh; simulated ones move along with what they hold.
        "may_move_map_version": game.simulated or game.is_fresh(),
    }


@setup_required
@require_POST
def game_map_version(request, game_id):
    """Move the game to another version of its map (game/map_versions.py)."""
    game = get_object_or_404(Game.objects.select_related("map", "map_version"), id=game_id)
    try:
        number = int(request.POST.get("number", ""))
    except ValueError:
        messages.error(request, "Pick a version of the map.")
        return redirect("game.setup.edit", game.id)
    target = get_object_or_404(MapVersion, map=game.map, number=number)
    try:
        move_to_version(game, target, request.user)
    except CannotMove as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"“{game}” now plays on {target.label} of {game.map.name}.")
    return redirect("game.setup.edit", game.id)


@setup_required
def game_vocabulary(request, game_id):
    """The game's words for route points, coins, ...; the game map uses them."""
    game = get_object_or_404(Game, id=game_id)
    form = VocabularyForm(posted(request), game=game)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Saved the vocabulary of “{game}”.")
        return redirect("game.setup.edit", game.id)
    return render(request, "game/setup/vocabulary.html", {"form": form, "game": game})


@setup_required
def game_map_settings(request, game_id):
    """How the game's map is drawn, where the game wants it differently from the map."""
    game = get_object_or_404(Game.objects.select_related("map"), id=game_id)
    form = MapSettingsForm(posted(request), game=game)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Saved the map settings of “{game}”.")
        return redirect("game.setup.edit", game.id)
    return render(request, "game/setup/map_settings.html", {"form": form, "game": game})


# Teams

def team_has_played(team: Team) -> bool:
    """Whether deleting `team` would take something that happened in the game with it.

    Challenge awards point at the team, so they would go too, and the challenge
    would open again without open maps hearing of it. Coin changes other than
    the starting coins are part of the game's history as well.
    """
    return (
        Claim.objects.filter(team=team).exists()
        or TeamPosition.objects.filter(team=team).exists()
        or MemberLocation.objects.filter(team=team).exists()
        or any(feature.team_played(team) for feature in features())
        or CoinTransfer.objects.filter(Q(from_team=team) | Q(to_team=team)).exclude(reason="start").exists()
    )


@setup_required
def team_form(request, game_id, team_id=None):
    game = get_object_or_404(Game, id=game_id)
    team = get_object_or_404(Team, id=team_id, game=game) if team_id else None
    form = TeamForm(posted(request), instance=team, game=game)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, f"Saved team “{saved}”.")
        return redirect(f"{edit_url(game)}#teams")
    return render(request, "game/setup/team_form.html", {
        "form": form, "game": game, "team": team,
        "can_delete": team is not None and not team_has_played(team),
    })


@setup_required
@require_POST
def team_delete(request, game_id, team_id):
    team = get_object_or_404(Team, id=team_id, game_id=game_id)
    if team_has_played(team):
        messages.error(request, f"“{team}” has played (claims, positions, bounties, challenges or coin changes), so it cannot be deleted here.")
    else:
        team.delete()
        messages.success(request, f"Deleted team “{team}”.")
    return redirect(f"{edit_url(team.game)}#teams")


def posted(request):
    """The submitted data, or None to show an unbound form (also when a POST is empty)."""
    return request.POST if request.method == "POST" else None


def edit_url(game: Game) -> str:
    return reverse("game.setup.edit", args=[game.id])

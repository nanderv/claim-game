"""What the photo book adds to a game, as the game core asks for it (game/features.py)."""
from django import forms
from django.db.models import Exists, OuterRef
from django.urls import reverse

from game import places
from game.features import GameFeature
from photobook.forms import PhotoBookSettingsForm
from photobook.models import PhotoBookSettings, PhotoEntry, PhotoTask


class PhotoBookFeature(GameFeature):
    title = "Photo book"
    settings_model = PhotoBookSettings
    settings_form_class = PhotoBookSettingsForm

    def played(self):
        return Exists(PhotoEntry.objects.filter(game=OuterRef("pk")))

    def team_played(self, team):
        return PhotoEntry.objects.filter(team=team).exists()

    def page_config(self, game, base_url, args):
        # The book has pages of its own; the map links to them while it has tasks.
        if not PhotoTask.objects.filter(game=game).exists():
            return {}
        return {
            # A page of a team's book is <photoBookUrl><task id>/?team=<team id> (photobook/urls.py).
            "photoBookUrl": reverse("photobook.index", args=args),
            # The book in short, for the map's Missions view (photobook/views.py summary).
            "photoBookSummaryUrl": reverse("photobook.summary", args=args),
            # The helpdesk reviews a photo at <photoBookEntryBaseUrl><entry id>/approve (or /reject).
            "photoBookEntryBaseUrl": base_url + "photobook/photo/",
            # A photo is at <photoBaseUrl><photo id>, its thumbnail at .../thumb (uploads/urls.py).
            "photoBaseUrl": base_url + "photo/",
        }

    def menu_links(self, game, role):
        # The same rule as the book's pages (views._book_game): teams and the helpdesk, while it has tasks.
        if (role.team is None and not role.sees_all) or not PhotoTask.objects.filter(game=game).exists():
            return []
        return [("Photo book", reverse("photobook.index", args=[game.id, role.slug]))]

    def state(self, game, role):
        # The helpdesk inbox (static/js/helpdesk-inbox.js): every team's photos waiting for review.
        if not role.is_helpdesk:
            return {}
        waiting = PhotoEntry.objects.filter(game=game, status=PhotoEntry.Status.PENDING) \
            .select_related("task").order_by("created_at", "id")
        return {"photobook_entries": [entry.to_dict() for entry in waiting]}

    def setup_section(self, game):
        return {"template": "photobook/setup_section.html", "tasks": PhotoTask.objects.filter(game=game),
                "settings": PhotoBookSettings.of(game)}

    def copy_fields(self, source):
        count = PhotoTask.objects.filter(game=source).count()
        return {
            "photo_tasks": forms.BooleanField(
                required=False, initial=True, label="Copy the photo book",
                help_text=f"{count} page{'' if count == 1 else 's'}, without any team's photos.",
            ),
        }

    def copy(self, source, game, options):
        if not options.get("photo_tasks", True):
            return
        PhotoTask.objects.bulk_create(
            PhotoTask(game=game, position=t.position, title=t.title, description=t.description)
            for t in PhotoTask.objects.filter(game=source)
        )

    def copy_rewards(self, game, translate):
        settings = PhotoBookSettings.of(game)
        settings.reward_tiers = [{**tier, "reward": translate(tier.get("reward") or [])}
                                 for tier in settings.reward_tiers]
        settings.save(update_fields=["reward_tiers"])

    def place_keys(self, game):
        seen, collect = places.collect()
        for tier in PhotoBookSettings.of(game).reward_tiers or []:
            if isinstance(tier, dict):
                places.map_formula(tier.get("reward"), collect)
        return seen

    def convert_places(self, game, convert):
        self.copy_rewards(game, lambda formula: places.map_formula(formula, convert))

    def lock_for_reset(self, game):
        list(PhotoEntry.objects.select_for_update().filter(game=game).order_by("id").values_list("id"))

    def reset(self, game):
        """Every team's book is empty again; the pages stay."""
        PhotoEntry.objects.filter(game=game).delete()

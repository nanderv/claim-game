"""What bounties add to a game, as the game core asks for it (game/features.py)."""
from django import forms
from django.db.models import Exists, F, OuterRef
from django.urls import reverse
from django.utils import timezone

from bounties import drops as bounty_drops
from bounties.forms import BountySettingsForm
from bounties.models import Bounty, BountyClaim, BountyDrop, BountySettings
from game import places
from game.features import GameFeature
from game.tracking import Marker
from maps.models import Landmark


def pending_drops(game) -> list[dict]:
    """The bounty drops still to come, for the helpdesk: the next one first,
    then those without a time (only dropped by hand)."""
    drops = BountyDrop.objects.filter(game=game, executed_at__isnull=True).select_related("repeat_of") \
        .order_by(F("scheduled_at").asc(nulls_last=True), "id")
    return [
        {"id": d.id, "scheduled_at": d.scheduled_at.isoformat() if d.scheduled_at else None,
         "rules": d.rules_description()}
        for d in drops
    ]


class BountiesFeature(GameFeature):
    title = "Bounties"
    marker_kinds = ("bounty",)
    settings_model = BountySettings
    settings_form_class = BountySettingsForm

    def markers(self, game):
        return [
            Marker("bounty", b["id"], b["latitude"], b["longitude"], b["name"])
            for b in Bounty.open_in(game).values("id", "latitude", "longitude", "name")
        ]

    def run_due(self):
        bounty_drops.run_due_drops()

    def next_due(self, game, after):
        return bounty_drops.next_due(game, after)

    def run_due_in(self, game):
        bounty_drops.run_due_in(game)

    def played(self):
        return Exists(Bounty.objects.filter(game=OuterRef("pk")))

    def team_played(self, team):
        return Bounty.objects.filter(completed_by=team).exists() \
            or BountyClaim.objects.filter(team=team).exists()

    @staticmethod
    def _has_photos_page(game) -> bool:
        """Whether the photos sent of bounties get a page (views.claim_photos): while the
        game claims bounties with a photo, or once one was sent."""
        return BountySettings.of(game).photo_claims != BountySettings.PhotoClaims.OFF \
            or BountyClaim.objects.filter(game=game).exists()

    def menu_links(self, game, role):
        # Only for the roles that may open the page.
        if (role.team is None and not role.sees_all) or not self._has_photos_page(game):
            return []
        return [("📷 Bounty photos", reverse("bounties.claim_photos", args=[game.id, role.slug]))]

    def page_config(self, game, base_url, args):
        config = {}
        # The event log links a bounty's photo to that page (static/js/event-log.js).
        if self._has_photos_page(game):
            config["bountyPhotosUrl"] = reverse("bounties.claim_photos", args=args)
        return config | {
            # Award URLs are <bountyBaseUrl><bounty id>/award
            "bountyBaseUrl": base_url + "bounty/",
            # Helpdesk: drop-now URLs are <dropBaseUrl><drop id>/drop-now
            "dropBaseUrl": base_url + "drop/",
            # Teams send a photo to <bountyBaseUrl><bounty id>/claim; the helpdesk
            # approves, rejects or undoes it at <bountyClaimBaseUrl><claim id>/<call>.
            "bountyClaimBaseUrl": base_url + "bounty-claim/",
            # A photo is at <photoBaseUrl><photo id>, its thumbnail at .../thumb (uploads/urls.py).
            "photoBaseUrl": base_url + "photo/",
        }

    def state(self, game, role):
        # Photos waiting for the helpdesk (bounties/claims.py): every team's for the
        # helpdesk inbox, a team's own so its map shows what it already sent.
        claims = BountyClaim.objects.none()
        if role.is_helpdesk:
            claims = BountyClaim.objects.filter(game=game)
        elif role.team is not None:
            claims = BountyClaim.objects.filter(game=game, team=role.team)
        claims = claims.filter(status=BountyClaim.Status.OPEN).select_related("bounty").order_by("created_at", "id")
        return {
            "bounties_enabled": True,
            "bounties": [b.to_dict() for b in Bounty.open_in(game)],
            "bounty_drops": pending_drops(game) if role.is_helpdesk else [],
            "bounty_photo_claims": BountySettings.of(game).photo_claims,
            "bounty_claims": [c.to_dict() for c in claims],
        }

    def setup_section(self, game):
        drops = game.bounty_drops.select_related("repeat_of").prefetch_related("spawned") \
            .order_by(F("executed_at").desc(nulls_first=True), F("scheduled_at").asc(nulls_first=True), "id")
        return {"template": "bounties/setup_drops.html", "drops": drops}

    def copy_fields(self, source):
        count = BountyDrop.objects.filter(game=source).count()
        return {
            "bounty_drops": forms.BooleanField(
                required=False, initial=True, label="Copy the bounty drops",
                help_text=f"{count} drop{'' if count == 1 else 's'}. With the same rules and repeats, but "
                          "without a time: they only drop when launched by hand until you schedule them.",
            ),
        }

    def copy(self, source, game, options):
        """Copied drops have not happened and have no time: they only run by hand until scheduled."""
        if not options.get("bounty_drops", True):
            return
        copies = {}
        drops = list(BountyDrop.objects.filter(game=source).order_by(F("scheduled_at").asc(nulls_last=True), "id"))
        for drop in drops:
            copies[drop.id] = BountyDrop.objects.create(game=game, scheduled_at=None, **drop.rules())
        # Repeats repeat the copy of their drop.
        for drop in drops:
            if drop.repeat_of_id in copies:
                copy = copies[drop.id]
                copy.repeat_of = copies[drop.repeat_of_id]
                copy.save()

    def copy_rewards(self, game, translate):
        for drop in BountyDrop.objects.filter(game=game).exclude(reward=[]):
            drop.reward = translate(drop.reward)
            drop.save(update_fields=["reward"])

    def map_places(self, game):
        # A bounty keeps its own name and place, but its landmark keeps drops from picking it again.
        return {Landmark: set(Bounty.objects.filter(game=game, landmark__isnull=False)
                              .values_list("landmark_id", flat=True))}

    def move_map_places(self, game, moved):
        for old, new in moved.get(Landmark, {}).items():
            Bounty.objects.filter(game=game, landmark_id=old).update(landmark_id=new)

    def place_keys(self, game):
        seen, collect = places.collect()
        for model in (BountyDrop, Bounty):
            for reward in model.objects.filter(game=game).values_list("reward", flat=True):
                places.map_formula(reward, collect)
        return seen

    def convert_places(self, game, convert):
        self.copy_rewards(game, lambda formula: places.map_formula(formula, convert))
        for bounty in Bounty.objects.filter(game=game).exclude(reward=[]):
            bounty.reward = places.map_formula(bounty.reward, convert)
            bounty.save(update_fields=["reward"])

    def lock_for_reset(self, game):
        list(Bounty.objects.select_for_update().filter(game=game).order_by("id").values_list("id"))

    def reset(self, game):
        """Every bounty that dropped goes, so all of the map's landmarks can become bounties again.

        Drops are as if they never ran, and keep their times: simulated games
        only drop by hand anyway, and a live game's schedule belongs to the day
        it is played. Only in a live game, drops whose time has already passed
        become drops by hand, so they do not drop right away.
        """
        Bounty.objects.filter(game=game).delete()
        drops = BountyDrop.objects.filter(game=game)
        drops.update(executed_at=None, note="")
        if not game.simulated:
            drops.filter(scheduled_at__lte=timezone.now()).update(scheduled_at=None)

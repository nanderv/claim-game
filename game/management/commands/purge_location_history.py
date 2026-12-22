from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from game.live import HISTORY_KEPT_DAYS
from game.models import Game, GameAction, LocationFix, MemberLocation

# The event every player's position goes out in (game/live.py).
MEMBER_POSITION_EVENT = "member.position"


class Command(BaseCommand):
    help = (
        "Delete players' own location history (each phone's fixes, last locations and position events) "
        "of games that ended more than --days ago. Team positions, claims and the rest of the game stay."
    )

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=HISTORY_KEPT_DAYS,
                            help=f"Keep games that ended fewer days ago (default {HISTORY_KEPT_DAYS}).")
        parser.add_argument("--dry-run", action="store_true", help="Only say what would be deleted.")

    def handle(self, *args, days, dry_run, **options):
        cutoff = timezone.now() - timedelta(days=days)
        games = Game.objects.ended_before(cutoff)
        querysets = {
            "location fixes": LocationFix.objects.filter(game__in=games),
            "last locations": MemberLocation.objects.filter(game__in=games),
            "position events": GameAction.objects.filter(game__in=games, event_type=MEMBER_POSITION_EVENT),
        }
        if dry_run:
            counts = {name: qs.count() for name, qs in querysets.items()}
        else:
            with transaction.atomic():
                counts = {name: qs.delete()[0] for name, qs in querysets.items()}
        verb = "Would delete" if dry_run else "Deleted"
        self.stdout.write(f"{verb} " + ", ".join(f"{n} {name}" for name, n in counts.items())
                          + f" of games that ended before {cutoff:%Y-%m-%d}.")

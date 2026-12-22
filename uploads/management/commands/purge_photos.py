from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from game.models import Game
from uploads.models import PHOTOS_KEPT_DAYS, Photo


class Command(BaseCommand):
    help = (
        "Delete the photos players uploaded (and their files) in games that ended more than --days ago. "
        "What they were for stays: a bounty claim keeps who sent it and what came of it."
    )

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=PHOTOS_KEPT_DAYS,
                            help=f"Keep games that ended fewer days ago (default {PHOTOS_KEPT_DAYS}).")
        parser.add_argument("--dry-run", action="store_true", help="Only say what would be deleted.")

    def handle(self, *args, days, dry_run, **options):
        cutoff = timezone.now() - timedelta(days=days)
        photos = Photo.objects.filter(game__in=Game.objects.ended_before(cutoff))
        if dry_run:
            count = photos.count()
        else:
            # The files go once the rows are deleted for good (uploads/models.py).
            with transaction.atomic():
                count = photos.delete()[1].get(Photo._meta.label, 0)
        verb = "Would delete" if dry_run else "Deleted"
        self.stdout.write(f"{verb} {count} photos of games that ended before {cutoff:%Y-%m-%d}.")

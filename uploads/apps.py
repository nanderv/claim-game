from django.apps import AppConfig


class UploadsConfig(AppConfig):
    name = "uploads"

    def ready(self):
        from game.features import register
        from uploads.feature import UploadsFeature

        # Resetting a game deletes its photos (uploads/feature.py); deleting a
        # photo's row deletes its files (uploads/models.py, imported with it).
        register(UploadsFeature())

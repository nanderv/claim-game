from django.apps import AppConfig


class PhotoBookConfig(AppConfig):
    name = "photobook"
    verbose_name = "Photo book"

    def ready(self):
        from game.features import register
        from photobook.feature import PhotoBookFeature

        register(PhotoBookFeature())

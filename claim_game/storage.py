from django.contrib.staticfiles.storage import ManifestStaticFilesStorage


class HashedStaticFilesStorage(ManifestStaticFilesStorage):
    """Static files get a content hash in their name (css/app.3f2a1b9c0d4e.css).

    Each deploy changes the URL of every file that changed, so Caddy can let
    browsers cache static files for a long time without serving stale code.

    A template that references a missing file (the error pages and the header
    template do) gets the plain URL instead of failing to render; the browser
    then just gets a 404 for that file.
    """

    manifest_strict = False

    def stored_name(self, name):
        try:
            return super().stored_name(name)
        except ValueError:
            return name

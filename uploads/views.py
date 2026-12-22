"""Serving the photos players uploaded, to the viewers who may see them (uploads/models.py).

The app checks who asks; the file itself is sent by Caddy when the app runs
behind it (settings.MEDIA_SENDFILE). The view then answers with only an
`X-Accel-Redirect` header naming the file, and Caddy serves that file from the
media folder instead of the app's answer (see the Caddyfile). Caddy has no
route to the media folder of its own, so a file is only reachable through
this check. Without Caddy (runserver) the app sends the file itself.
"""
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.files.storage import default_storage
from django.http import FileResponse, Http404, HttpResponse
from django.views.decorators.http import require_GET

from game.views import get_game_and_role, is_id
from uploads.models import Photo

# The files never change (each upload gets a new name), but only this viewer
# may see them: a browser may keep them, a shared cache must not.
CACHE_CONTROL = "private, max-age=86400"


def send_file(name: str) -> HttpResponse:
    """A response with the stored file `name` (a JPEG)."""
    if settings.MEDIA_SENDFILE:
        response = HttpResponse(content_type="image/jpeg")
        response["X-Accel-Redirect"] = "/" + name
    else:
        try:
            response = FileResponse(default_storage.open(name), content_type="image/jpeg")
        except FileNotFoundError:
            raise Http404("That photo is gone.") from None
    response["Cache-Control"] = CACHE_CONTROL
    return response


@login_required
@require_GET
def photo(request, game_id, photo_id, role, thumbnail=False):
    """A photo of the game (or its thumbnail), when the viewer in `role` may see it."""
    game, role = get_game_and_role(request, game_id, role)
    found = Photo.objects.filter(game=game, id=photo_id).first() if is_id(photo_id) else None
    if found is None or not found.visible_to(role):
        raise Http404("No such photo.")
    return send_file(found.thumbnail if thumbnail else found.file)

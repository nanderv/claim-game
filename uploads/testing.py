"""Test helpers for photos: images made on the spot, and a media folder of the test's own."""
import io
import shutil
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image


def image_bytes(width=40, height=30, fmt="JPEG", color="red", mode="RGB", exif=None) -> bytes:
    out = io.BytesIO()
    options = {"exif": exif} if exif is not None else {}
    Image.new(mode, (width, height), color).save(out, fmt, **options)
    return out.getvalue()


def uploaded_photo(name="photo.jpg", **kwargs) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, image_bytes(**kwargs), content_type="image/jpeg")


class MediaFolderMixin:
    """Stores the test's uploads in a folder of its own, removed afterwards."""

    def setUp(self):
        super().setUp()
        folder = tempfile.mkdtemp(prefix="claim-game-media-")
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        media = override_settings(MEDIA_ROOT=folder, MEDIA_SENDFILE=False)
        media.enable()
        self.addCleanup(media.disable)
        self.media_root = folder

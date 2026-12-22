"""Shrinking players' photos before they are stored.

Phones send photos of several megabytes. The game page shrinks them before it
uploads (static/js/photo-upload.js), but the server cannot count on that, so
every photo is decoded and saved again here:

- what is not an image Pillow can read is refused, so nothing else is ever
  stored or served as a photo;
- the photo is turned the way the phone held it (EXIF orientation), and then
  saved without its EXIF data, which holds the phone's GPS position and model;
- it is shrunk to MAX_SIDE pixels on its longest side, enough to read a sign
  on it, and saved as a JPEG; a THUMB_SIDE thumbnail goes with it for lists.

No database access here, so the rules can be tested on their own.
"""
import io
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_SIDE = 1600
THUMB_SIDE = 400
JPEG_QUALITY = 80
# Uploads larger than this are refused before they are decoded.
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
# A small file can still decode to an enormous image (a "decompression
# bomb"). Phones take up to about 50 megapixels; refuse anything beyond that.
MAX_PIXELS = 60_000_000


class NotAPhoto(Exception):
    """The upload is not a photo we can store; the message says why, for the player."""


@dataclass(frozen=True)
class ShrunkPhoto:
    jpeg: bytes
    thumbnail: bytes
    width: int
    height: int


def _jpeg(image: Image.Image, side: int) -> tuple[bytes, Image.Image]:
    copy = image.copy()
    copy.thumbnail((side, side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    # No exif= argument: the saved file carries no EXIF data at all.
    copy.save(out, "JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
    return out.getvalue(), copy


def _flatten(image: Image.Image) -> Image.Image:
    """The image in RGB, a transparent background turned white (JPEG has no transparency)."""
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def shrink(data) -> ShrunkPhoto:
    """`data` (a file object) as a stored photo and its thumbnail. Raises NotAPhoto."""
    try:
        with Image.open(data) as opened:
            if opened.width * opened.height > MAX_PIXELS:
                raise NotAPhoto("That photo is too large. Please send a smaller one.")
            opened.load()
            image = _flatten(ImageOps.exif_transpose(opened))
    except NotAPhoto:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError) as error:
        raise NotAPhoto("That file is not a photo we can read. Please send a JPEG or PNG.") from error
    jpeg, shrunk = _jpeg(image, MAX_SIDE)
    thumbnail, _ = _jpeg(shrunk, THUMB_SIDE)
    return ShrunkPhoto(jpeg, thumbnail, shrunk.width, shrunk.height)


def shrink_upload(upload) -> ShrunkPhoto:
    """An uploaded file (request.FILES) as a stored photo. Raises NotAPhoto,
    also when nothing was sent or it is larger than MAX_UPLOAD_BYTES."""
    if upload is None:
        raise NotAPhoto("Add a photo.")
    if upload.size > MAX_UPLOAD_BYTES:
        raise NotAPhoto(f"That photo is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB. "
                        "Please send a smaller one.")
    return shrink(upload)

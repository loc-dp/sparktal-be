"""Company logos and banners are stored small, as WebP."""

from __future__ import annotations

import os
from functools import partial
from io import BytesIO
from typing import Any, Literal

from django.core.files import File
from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image

from apps.core.errors import coded

ImageKind = Literal["logo", "banner"]

# (max width, max height or None for "scale by width only")
IMAGE_LIMITS: dict[ImageKind, tuple[int, int | None]] = {
    "logo": (512, 512),
    "banner": (1920, None),
}
WEBP_QUALITY = 85

# Refused from the header, before any pixel is decoded: a few hundred KB of PNG can claim
# gigabytes of pixels, and the API runs under a small memory cap.
MAX_SOURCE_PIXELS = 25_000_000
MAX_SOURCE_SIDE = 12_000

_ORIENTATION_TAG = 0x0112
_UNDO_ORIENTATION = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
_SAFE_TO_RESIZE = {"RGB", "RGBA", "L", "LA", "CMYK"}  # P and 1 would be resized nearest-neighbour
_SIXTEEN_BIT = {"I;16", "I;16B", "I;16L", "I"}  # convert() clips these to 0-255: mostly white
# Modes whose embedded ICC profile still describes the RGB(A) we save; a CMYK or greyscale
# profile does not, so it is dropped.
_KEEPS_ICC_PROFILE = {"RGB", "RGBA", "P", "PA"}
_UNBOUNDED = 1_000_000
_BAND_PIXELS = 4_000_000  # source pixels premultiplied at a time when shrinking an alpha image


IMAGE_TOO_LARGE = coded("The image is too large to process.", "image_too_large")


class ImageTooLarge(ValueError):
    """The header claims more pixels than we are willing to decode."""


def _display_fit(size: tuple[int, int], kind: ImageKind) -> tuple[int, int]:
    """`size` scaled to fit inside IMAGE_LIMITS[kind], never enlarged."""
    max_width, max_height = IMAGE_LIMITS[kind]
    width, height = size
    scale = min(1.0, max_width / width, max_height / height if max_height else 1.0)
    return max(1, round(width * scale)), max(1, round(height * scale))


def reduce_in_bands(image: Image.Image, factor: int) -> Image.Image:
    """`image.reduce(factor)` for an RGBA or LA image without the full-size premultiplied copy
    Pillow makes for the whole image: bands of rows are cut out, reduced (premultiplied, so
    transparent pixels do not bleed colour) and pasted into the result."""
    reduced = Image.new(image.mode, (-(-image.width // factor), -(-image.height // factor)))
    rows = max(factor, _BAND_PIXELS // image.width // factor * factor)
    for top in range(0, image.height, rows):
        band = image.crop((0, top, image.width, min(image.height, top + rows)))
        reduced.paste(band.reduce(factor), (0, top // factor))
    return reduced


def fits_limits(file: File[Any], kind: ImageKind) -> bool:
    """True when the image's header says it is already inside IMAGE_LIMITS[kind]."""
    file.seek(0)
    with Image.open(file) as image:
        return _display_fit(image.size, kind) == image.size


def shrink_to_webp(file: File[Any], kind: ImageKind) -> ContentFile[bytes]:
    """Decoded, EXIF-transposed, first frame, RGB or RGBA (alpha kept), fitted inside
    IMAGE_LIMITS[kind] without enlarging, saved as WebP at WEBP_QUALITY. The ContentFile's
    name is the original stem + '.webp'. Raises ValueError when Pillow cannot decode it or
    its header claims more than MAX_SOURCE_PIXELS / MAX_SOURCE_SIDE."""
    try:
        file.seek(0)
        with Image.open(file) as opened:  # lazy: the header only, nothing decoded yet
            width, height = opened.size
            if width * height > MAX_SOURCE_PIXELS or max(width, height) > MAX_SOURCE_SIDE:
                raise ImageTooLarge(IMAGE_TOO_LARGE)
            # `Image.open` sits on frame 0, so an animated image keeps its first frame.
            source_mode = opened.mode
            orientation = opened.getexif().get(_ORIENTATION_TAG, 1)
            turned = orientation in (5, 6, 7, 8)  # the stored pixels are on their side
            max_width, max_height = IMAGE_LIMITS[kind]
            bounds = (max_width, max_height or _UNBOUNDED)
            if turned:
                bounds = (bounds[1], bounds[0])
            if opened.format == "JPEG":  # let the decoder skip pixels it will not need
                target = _display_fit((height, width) if turned else (width, height), kind)
                opened.draft("RGB", (target[1], target[0]) if turned else target)
            has_alpha = opened.mode in ("RGBA", "LA", "PA") or "transparency" in opened.info
            mode = "RGBA" if has_alpha else "RGB"
            if opened.mode in _SIXTEEN_BIT:  # scale to 8 bits, then carry on as greyscale
                image = opened.convert("I").point(lambda v: v * (1 / 257)).convert("L")
            elif opened.mode in _SAFE_TO_RESIZE:
                image = opened
            else:
                image = opened.convert(mode)
            if image.mode in ("RGBA", "LA"):
                # Pillow premultiplies alpha at full size before it resizes (and skips its own
                # reducing step then), so shrink the bulk first, to no less than the target.
                # A banner has no height limit (or no width limit, turned).
                ratios = [
                    side / bound
                    for side, bound in zip(image.size, bounds, strict=True)
                    if bound != _UNBOUNDED
                ]
                factor = int(min(ratios))
                if factor >= 2:
                    image = reduce_in_bands(image, factor)
            image.thumbnail(bounds, Image.Resampling.LANCZOS, reducing_gap=3.0)  # never enlarges
            if image.mode != mode:
                image = image.convert(mode)
            if orientation in _UNDO_ORIENTATION:
                image = image.transpose(_UNDO_ORIENTATION[orientation])
            buffer = BytesIO()
            # Pillow's WebP writer embeds only the profile it is handed.
            icc_profile = (
                opened.info.get("icc_profile") if source_mode in _KEEPS_ICC_PROFILE else None
            )
            image.save(buffer, format="WEBP", quality=WEBP_QUALITY, icc_profile=icc_profile)
    except ImageTooLarge:
        raise
    except (
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        # UnidentifiedImageError is an OSError.
        raise ValueError("The file is not an image Pillow can decode.") from exc
    stem = os.path.splitext(os.path.basename(file.name or ""))[0] or "image"
    return ContentFile(buffer.getvalue(), name=f"{stem}.webp")


def delete_after_commit(storage: Any, name: str) -> None:
    """Delete a stored object once the surrounding transaction commits (at once outside one),
    so a rollback never leaves a field pointing at a deleted object."""
    transaction.on_commit(partial(storage.delete, name))


def store_image(company: Any, kind: ImageKind, converted: ContentFile[bytes]) -> None:
    """Save the new file and the field, and only then delete the object it replaces."""
    field = getattr(company, kind)
    old_name, storage = field.name, field.storage
    field.save(converted.name, converted, save=False)
    company.save(update_fields=[kind, "updated_at"])
    if old_name and old_name != field.name:
        delete_after_commit(storage, old_name)

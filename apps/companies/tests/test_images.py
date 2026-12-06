from __future__ import annotations

import struct
import zlib
from collections.abc import Callable
from contextlib import AbstractContextManager
from io import BytesIO
from typing import Any, cast

import pytest
from django.contrib import admin
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, RequestFactory
from PIL import Image, ImageCms, PngImagePlugin

from apps.accounts.models import User
from apps.companies import images
from apps.companies.admin import CompanyAdmin
from apps.companies.images import (
    MAX_SOURCE_PIXELS,
    MAX_SOURCE_SIDE,
    shrink_to_webp,
)
from apps.companies.models import Company
from apps.companies.tests.factories import CompanyFactory

CaptureCommits = Callable[..., AbstractContextManager[list[Callable[[], Any]]]]


def encode(image: Image.Image, fmt: str = "PNG", **options: Any) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format=fmt, **options)
    return buffer.getvalue()


def solid_png(width: int, height: int) -> bytes:
    """A greyscale PNG of zeros built row by row: small on disk, huge once decoded."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    squeeze = zlib.compressobj(9)
    row = bytes(width + 1)
    packed = b"".join(squeeze.compress(row) for _ in range(height)) + squeeze.flush()
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", packed) + chunk(b"IEND", b"")
    )


def upload(content: bytes, name: str = "acme.png") -> ContentFile[bytes]:
    return ContentFile(content, name=name)


def decoded(result: ContentFile[bytes]) -> Image.Image:
    image = Image.open(BytesIO(result.read()))
    image.load()
    return image


def alpha_at(image: Image.Image, xy: tuple[int, int]) -> int:
    return cast(tuple[int, ...], image.getpixel(xy))[3]


def test_logo_fits_512() -> None:
    source = upload(encode(Image.new("RGB", (2000, 1000), "navy")))

    assert decoded(shrink_to_webp(source, "logo")).size == (512, 256)


def test_banner_width_1920_height_scaled() -> None:
    source = upload(encode(Image.new("RGB", (4000, 1000), "navy")))

    assert decoded(shrink_to_webp(source, "banner")).size == (1920, 480)


def test_small_image_is_not_enlarged() -> None:
    source = upload(encode(Image.new("RGB", (100, 100), "navy")))

    assert decoded(shrink_to_webp(source, "logo")).size == (100, 100)
    assert decoded(shrink_to_webp(upload(encode(Image.new("RGB", (100, 100)))), "banner")).size == (
        100,
        100,
    )


def test_png_alpha_is_kept() -> None:
    image = Image.new("RGBA", (40, 40), (255, 0, 0, 255))
    image.putpixel((0, 0), (0, 0, 0, 0))

    result = decoded(shrink_to_webp(upload(encode(image)), "logo"))

    assert result.mode == "RGBA"
    assert alpha_at(result, (0, 0)) == 0
    assert alpha_at(result, (20, 20)) == 255


def test_palette_png_with_transparency_keeps_alpha() -> None:
    image = Image.new("P", (10, 10), 0)
    image.putpalette([255, 0, 0] * 256)
    result = decoded(shrink_to_webp(upload(encode(image, transparency=0)), "logo"))

    assert result.mode == "RGBA"
    assert alpha_at(result, (5, 5)) == 0


def test_exif_rotation_is_applied() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 clockwise to display
    source = upload(encode(Image.new("RGB", (300, 100), "navy"), "JPEG", exif=exif), "photo.jpg")

    assert decoded(shrink_to_webp(source, "logo")).size == (100, 300)


def test_animated_keeps_first_frame() -> None:
    first, second = Image.new("RGB", (30, 30), (255, 0, 0)), Image.new("RGB", (30, 30), (0, 0, 255))
    animated = encode(first, "WEBP", save_all=True, append_images=[second], lossless=True)
    assert getattr(Image.open(BytesIO(animated)), "n_frames", 1) == 2

    result = decoded(shrink_to_webp(upload(animated, "spin.webp"), "logo"))

    assert getattr(result, "n_frames", 1) == 1
    red, _green, blue = result.convert("RGB").getpixel((15, 15))
    assert red > 200
    assert blue < 60


def test_output_is_webp_named_after_input() -> None:
    result = shrink_to_webp(upload(encode(Image.new("RGB", (20, 20)))), "logo")

    assert result.name == "acme.webp"
    assert decoded(result).format == "WEBP"


def srgb_profile() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def test_rgb_icc_profile_is_kept() -> None:
    profile = srgb_profile()
    source = upload(encode(Image.new("RGB", (40, 40), "navy"), icc_profile=profile))

    assert decoded(shrink_to_webp(source, "logo")).info.get("icc_profile") == profile


def test_cmyk_icc_profile_is_dropped() -> None:
    image = Image.new("CMYK", (40, 40), (0, 100, 200, 0))
    source = upload(encode(image, "JPEG", icc_profile=srgb_profile()), "print.jpg")
    assert Image.open(BytesIO(source.read())).info.get("icc_profile")

    assert not decoded(shrink_to_webp(source, "logo")).info.get("icc_profile")


@pytest.mark.parametrize("mode", ["I;16", "I;16B", "I;16L", "I"])
def test_sixteen_bit_grey_is_scaled_not_clipped_to_white(mode: str) -> None:
    # TIFF keeps each mode as written (PNG cannot write I;16L; Pillow reads that back as I;16).
    source = upload(encode(Image.new(mode, (600, 300), 20000), "TIFF"), "scan.tiff")

    result = decoded(shrink_to_webp(source, "logo")).convert("L")

    assert result.size == (512, 256)
    assert abs(cast(int, result.getpixel((256, 128))) - 78) <= 2


def test_undecodable_raises() -> None:
    with pytest.raises(ValueError, match="not an image"):
        shrink_to_webp(upload(b"not an image"), "logo")


def test_pixel_cap_is_25_million() -> None:
    assert MAX_SOURCE_PIXELS == 25_000_000
    assert MAX_SOURCE_SIDE == 12_000


def test_large_rgba_goes_through_reduce_and_keeps_alpha(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    real = images.reduce_in_bands

    def spy(image: Image.Image, factor: int) -> Image.Image:
        calls.append(factor)
        return real(image, factor)

    monkeypatch.setattr(images, "reduce_in_bands", spy)
    monkeypatch.setattr(images, "_BAND_PIXELS", 500_000)  # several bands, the last one short
    source = Image.new("RGBA", (3000, 3001), (255, 0, 0, 0))  # transparent red on the left
    source.paste(Image.new("RGBA", (1500, 3001), (0, 0, 255, 255)), (1500, 0))  # opaque blue

    result = decoded(shrink_to_webp(upload(encode(source)), "logo"))

    assert calls == [5]
    assert result.size[1] == 512
    assert result.size[0] in (511, 512)  # Pillow's aspect rounding on the reduced image
    assert result.mode == "RGBA"
    assert alpha_at(result, (10, 256)) == 0
    assert alpha_at(result, (500, 256)) == 255
    assert cast(tuple[int, ...], result.getpixel((500, 256)))[:3] == (0, 0, 255)
    # Transparent red must not bleed into the opaque blue next to it.
    assert cast(tuple[int, ...], result.getpixel((300, 256)))[0] < 10


@pytest.mark.parametrize(
    ("size", "turned", "factor", "expected"),
    [
        ((6000, 1000), False, 3, (1920, 320)),
        ((5000, 2000), False, 2, (1920, 768)),
        ((4000, 4000), False, 2, (1920, 1920)),
        ((1000, 6000), True, 3, (1920, 320)),  # stored on its side: displayed 6000 x 1000
    ],
    ids=["wide", "5000x2000", "square", "turned"],
)
def test_large_rgba_banner_goes_through_reduce(
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
    turned: bool,
    factor: int,
    expected: tuple[int, int],
) -> None:
    calls: list[int] = []
    real = images.reduce_in_bands

    def spy(image: Image.Image, factor: int) -> Image.Image:
        calls.append(factor)
        return real(image, factor)

    monkeypatch.setattr(images, "reduce_in_bands", spy)
    source = Image.new("RGBA", size, (255, 0, 0, 0))  # transparent on the left half
    source.paste(Image.new("RGBA", (size[0] // 2, size[1]), (0, 0, 255, 255)), (size[0] // 2, 0))
    options: dict[str, Any] = {}
    if turned:
        exif = Image.Exif()
        exif[0x0112] = 6  # 90 clockwise: the stored left half ends up on top
        options["exif"] = exif

    result = decoded(shrink_to_webp(upload(encode(source, **options)), "banner"))

    assert calls == [factor]
    assert abs(result.size[0] - expected[0]) <= 1
    assert abs(result.size[1] - expected[1]) <= 1
    assert result.mode == "RGBA"
    width, height = result.size
    if turned:  # the stored left half is the displayed top
        probes = ((width // 2, 5), (width // 2, height - 5))
    else:
        probes = ((5, height // 2), (width - 5, height // 2))
    top_left, bottom_right = (alpha_at(result, point) for point in probes)
    assert (top_left, bottom_right) == (0, 255)


def test_reduce_in_bands_matches_a_plain_reduce(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(images, "_BAND_PIXELS", 301 * 18)  # bands of 16 rows: crosses edges
    image = Image.effect_noise((301, 207), 80).convert("RGBA")
    image.putalpha(Image.effect_noise((301, 207), 60))

    banded = images.reduce_in_bands(image, 4)

    assert banded.size == image.reduce(4).size == (76, 52)
    assert banded.tobytes() == image.reduce(4).tobytes()


def test_pixel_cap_refuses_before_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*args: object, **kwargs: object) -> None:
        raise AssertionError("pixels were decoded")

    monkeypatch.setattr(PngImagePlugin.PngImageFile, "load", never)
    huge = solid_png(12_000, 12_000)
    assert MAX_SOURCE_PIXELS < 12_000 * 12_000
    assert len(huge) < 1_000_000

    with pytest.raises(ValueError, match="too large"):
        shrink_to_webp(upload(huge), "logo")


@pytest.mark.parametrize("size", [(MAX_SOURCE_SIDE + 1, 10), (10, MAX_SOURCE_SIDE + 1)])
def test_side_cap_refuses(size: tuple[int, int]) -> None:
    with pytest.raises(ValueError, match="too large"):
        shrink_to_webp(upload(encode(Image.new("L", size))), "banner")


def test_large_jpeg_is_shrunk_via_draft() -> None:
    source = upload(encode(Image.new("RGB", (4000, 3000), "navy"), "JPEG"), "big.jpg")

    assert decoded(shrink_to_webp(source, "banner")).size == (1920, 1440)
    assert decoded(shrink_to_webp(source, "logo")).size == (512, 384)


def test_rotated_jpeg_banner_is_fitted_as_displayed() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6
    source = upload(encode(Image.new("RGB", (3000, 4000), "navy"), "JPEG", exif=exif), "r.jpg")

    # Displayed 4000 wide by 3000 high.
    assert decoded(shrink_to_webp(source, "banner")).size == (1920, 1440)


def stored_company(**fields: str) -> Company:
    company = cast(Company, CompanyFactory())
    for kind, name in fields.items():
        getattr(company, kind).save(name, ContentFile(encode(Image.new("RGB", (900, 900)))))
    company.save()
    return company


@pytest.mark.django_db
def test_command_converts_and_deletes_old(
    django_capture_on_commit_callbacks: CaptureCommits,
) -> None:
    company = stored_company(logo="acme.png", banner="wide.png")
    old = {kind: getattr(company, kind).name for kind in ("logo", "banner")}

    with django_capture_on_commit_callbacks(execute=True):
        call_command("convert_company_images")

    company.refresh_from_db()
    assert str(company.logo.name).endswith(".webp")
    assert str(company.banner.name).endswith(".webp")
    for name in old.values():
        assert not default_storage.exists(name)
    with company.logo.open("rb") as handle:
        assert Image.open(handle).size == (512, 512)


@pytest.mark.django_db
def test_command_twice_is_a_no_op(
    capsys: pytest.CaptureFixture[str], django_capture_on_commit_callbacks: CaptureCommits
) -> None:
    company = stored_company(logo="acme.png")
    with django_capture_on_commit_callbacks(execute=True):
        call_command("convert_company_images")
    company.refresh_from_db()
    once = company.logo.name

    call_command("convert_company_images")

    company.refresh_from_db()
    assert company.logo.name == once
    assert "converted 0, skipped 1, failed 0" in capsys.readouterr().out


@pytest.mark.django_db
def test_command_dry_run_changes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    company = stored_company(logo="acme.png")
    before = company.logo.name

    call_command("convert_company_images", "--dry-run")

    company.refresh_from_db()
    assert company.logo.name == before
    assert default_storage.exists(before)
    assert "converted 1, skipped 0, failed 0" in capsys.readouterr().out


@pytest.mark.django_db
def test_command_keeps_going_past_a_failure(
    capsys: pytest.CaptureFixture[str], django_capture_on_commit_callbacks: CaptureCommits
) -> None:
    broken = stored_company(logo="broken.png")
    default_storage.delete(broken.logo.name)
    fine = stored_company(logo="fine.png")

    with django_capture_on_commit_callbacks(execute=True):
        call_command("convert_company_images")

    fine.refresh_from_db()
    broken.refresh_from_db()
    assert str(fine.logo.name).endswith(".webp")
    assert str(broken.logo.name).endswith("broken.png")
    assert "converted 1, skipped 0, failed 1" in capsys.readouterr().out


@pytest.mark.django_db
def test_command_shrinks_an_oversized_webp_and_then_skips_it(
    capsys: pytest.CaptureFixture[str], django_capture_on_commit_callbacks: CaptureCommits
) -> None:
    company = cast(Company, CompanyFactory())
    big = encode(Image.new("RGB", (4000, 1000), "navy"), "WEBP")
    company.banner.save("wide.webp", ContentFile(big))
    company.logo.save("small.webp", ContentFile(encode(Image.new("RGB", (100, 100)), "WEBP")))
    company.save()
    old_banner, old_logo = company.banner.name, company.logo.name

    with django_capture_on_commit_callbacks(execute=True):
        call_command("convert_company_images")

    company.refresh_from_db()
    assert "converted 1, skipped 1, failed 0" in capsys.readouterr().out
    assert company.logo.name == old_logo
    assert company.banner.name != old_banner
    assert not default_storage.exists(old_banner)
    with company.banner.open("rb") as stored:
        assert Image.open(stored).size == (1920, 480)

    once = company.banner.name
    with django_capture_on_commit_callbacks(execute=True):
        call_command("convert_company_images")

    company.refresh_from_db()
    assert company.banner.name == once
    assert "converted 0, skipped 2, failed 0" in capsys.readouterr().out


def admin_form(company: Company, upload_file: SimpleUploadedFile) -> Any:
    request = RequestFactory().post("/")
    model_admin = cast(CompanyAdmin, admin.site._registry[Company])
    form_class = model_admin.get_form(request, company, fields=("logo", "banner"))
    return model_admin, request, form_class(data={}, files={"logo": upload_file}, instance=company)


@pytest.mark.django_db
def test_admin_converts_an_upload_and_deletes_the_replaced_file_on_commit(
    django_capture_on_commit_callbacks: CaptureCommits,
) -> None:
    company = stored_company(logo="old.png")
    old_name = company.logo.name
    new = SimpleUploadedFile(
        "new.png", encode(Image.new("RGB", (900, 900), "navy")), content_type="image/png"
    )
    model_admin, request, form = admin_form(company, new)

    assert form.is_valid(), form.errors
    with django_capture_on_commit_callbacks() as callbacks:
        model_admin.save_model(request, form.instance, form, change=True)
    assert default_storage.exists(old_name)  # not before the commit
    for callback in callbacks:
        callback()

    company.refresh_from_db()
    assert str(company.logo.name).endswith("new.webp")
    with company.logo.open("rb") as stored:
        assert Image.open(stored).size == (512, 512)
    assert not default_storage.exists(old_name)


@pytest.mark.django_db
def test_admin_refuses_an_image_pillow_cannot_convert(monkeypatch: pytest.MonkeyPatch) -> None:
    company = stored_company(logo="old.png")
    old_name = company.logo.name

    def refuse(*args: object, **kwargs: object) -> None:
        raise ValueError("cannot decode")

    monkeypatch.setattr("apps.companies.admin.shrink_to_webp", refuse)
    new = SimpleUploadedFile("new.png", encode(Image.new("RGB", (9, 9))), content_type="image/png")
    _model_admin, _request, form = admin_form(company, new)

    assert not form.is_valid()
    assert "isn't a supported image" in form.errors["logo"][0]
    company.refresh_from_db()
    assert company.logo.name == old_name
    assert default_storage.exists(old_name)


@pytest.mark.django_db
def test_admin_change_page_still_lists_every_company_field() -> None:
    User.objects.create_superuser(email="s@sparktal.vn", password="pass-1234-word", full_name="S")
    client = Client()
    client.login(email="s@sparktal.vn", password="pass-1234-word")
    company = cast(Company, CompanyFactory())

    response = client.get(f"/admin/companies/company/{company.pk}/change/")

    assert response.status_code == 200
    for field in ("name", "logo", "banner", "about"):
        assert f'name="{field}"' in response.content.decode()

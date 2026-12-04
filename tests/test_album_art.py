from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path
import random

import pytest
from PIL import Image
from structlog.testing import capture_logs

import ha_tux.mpris.album_art as album_art_module
from ha_tux.mpris.album_art import (
    ALBUM_ART_MAX_DATA_URL_BYTES,
    ALBUM_ART_MAX_DIMENSION_PX,
    AlbumArtResolver,
)

WEBP_DATA_URL_PREFIX = "data:image/webp;base64,"


def _make_image_bytes(
    size: tuple[int, int],
    *,
    fmt: str = "PNG",
    mode: str = "RGB",
    color: tuple[int, ...] = (32, 96, 160),
) -> bytes:
    image = Image.new(mode, size, color)
    buffer = BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def _make_noisy_image_bytes(size: tuple[int, int], *, seed: int = 42) -> bytes:
    rng = random.Random(seed)
    pixel_count = size[0] * size[1]
    raw = bytes(rng.randrange(256) for _ in range(pixel_count * 3))
    image = Image.frombytes("RGB", size, raw)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _decode_webp_data_url(url: str) -> Image.Image:
    assert url.startswith(WEBP_DATA_URL_PREFIX)
    raw = base64.b64decode(url.removeprefix(WEBP_DATA_URL_PREFIX))
    with Image.open(BytesIO(raw)) as opened:
        assert opened.format == "WEBP"
        return opened.copy()


def test_http_album_art_is_remotely_accessible_and_beats_youtube_page_url() -> None:
    payload = AlbumArtResolver().resolve(
        "https://example.test/art.png",
        page_url="https://www.youtube.com/watch?v=S0zHEEG-oF4",
    )

    assert payload.url == "https://example.test/art.png"
    assert payload.remotely_accessible is True


def test_youtube_page_url_beats_local_file_without_reading_file(
    tmp_path: Path,
) -> None:
    local_art = tmp_path / "missing-or-unused.png"

    payload = AlbumArtResolver().resolve(
        local_art.as_uri(),
        page_url="https://www.youtube.com/watch?v=S0zHEEG-oF4",
    )

    assert payload.url == "https://i.ytimg.com/vi/S0zHEEG-oF4/hq720.jpg"
    assert payload.remotely_accessible is True


@pytest.mark.parametrize(
    ("input_size", "expected_size"),
    [
        ((336, 188), (256, 143)),
        ((600, 600), (256, 256)),
        ((100, 80), (100, 80)),
    ],
)
def test_local_file_transcodes_to_bounded_webp(
    tmp_path: Path,
    input_size: tuple[int, int],
    expected_size: tuple[int, int],
) -> None:
    art = tmp_path / "firefox-art.png"
    original_bytes = _make_image_bytes(input_size, fmt="PNG")
    _ = art.write_bytes(original_bytes)

    with capture_logs() as logs:
        payload = AlbumArtResolver().resolve(art.as_uri())

    assert payload.remotely_accessible is True
    assert len(payload.url) <= ALBUM_ART_MAX_DATA_URL_BYTES
    decoded = _decode_webp_data_url(payload.url)
    assert decoded.size == expected_size
    assert max(decoded.size) <= ALBUM_ART_MAX_DIMENSION_PX

    transcode_logs = [
        entry for entry in logs if entry.get("event") == "Transcoded local album art"
    ]
    assert len(transcode_logs) == 1
    assert transcode_logs[0]["original_dimensions"] == input_size
    assert transcode_logs[0]["encoded_dimensions"] == expected_size
    assert transcode_logs[0]["original_bytes"] == len(original_bytes)
    assert transcode_logs[0]["data_url_bytes"] == len(payload.url)


def test_noisy_image_steps_down_quality_or_dimensions_to_fit_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    art = tmp_path / "noisy.png"
    _ = art.write_bytes(_make_noisy_image_bytes((336, 188)))
    monkeypatch.setattr(album_art_module, "ALBUM_ART_MAX_DATA_URL_BYTES", 3_500)

    with capture_logs() as logs:
        payload = AlbumArtResolver().resolve(art.as_uri())

    assert payload.remotely_accessible is True
    assert 0 < len(payload.url) <= 3_500
    transcode_logs = [
        entry for entry in logs if entry.get("event") == "Transcoded local album art"
    ]
    assert len(transcode_logs) == 1
    assert transcode_logs[0]["quality"] != 80 or transcode_logs[0][
        "encoded_dimensions"
    ] != (256, 143)


def test_rgba_alpha_is_preserved_in_webp(tmp_path: Path) -> None:
    art = tmp_path / "alpha.png"
    _ = art.write_bytes(
        _make_image_bytes((300, 300), fmt="PNG", mode="RGBA", color=(10, 20, 30, 128))
    )

    payload = AlbumArtResolver().resolve(art.as_uri())

    decoded = _decode_webp_data_url(payload.url)
    assert decoded.size == (256, 256)
    assert decoded.has_transparency_data


def test_missing_album_art_file_clears_image(tmp_path: Path) -> None:
    payload = AlbumArtResolver().resolve((tmp_path / "missing").as_uri())

    assert payload.url == ""
    assert payload.remotely_accessible is False


def test_undecodable_album_art_file_logs_warning_and_clears_image(
    tmp_path: Path,
) -> None:
    art = tmp_path / "not-image"
    _ = art.write_bytes(b"not image")

    with capture_logs() as logs:
        payload = AlbumArtResolver().resolve(art.as_uri())

    assert payload.url == ""
    assert payload.remotely_accessible is False
    assert any(
        entry.get("log_level") == "warning"
        and entry.get("event") == "Unable to decode album art file"
        for entry in logs
    )


def test_album_art_exceeding_byte_ceiling_logs_warning_and_drops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    art = tmp_path / "art.png"
    _ = art.write_bytes(_make_image_bytes((336, 188), fmt="PNG"))
    monkeypatch.setattr(album_art_module, "ALBUM_ART_MAX_DATA_URL_BYTES", 32)

    with capture_logs() as logs:
        payload = AlbumArtResolver().resolve(art.as_uri())

    assert payload.url == ""
    assert payload.remotely_accessible is False
    assert any(
        entry.get("log_level") == "warning"
        and entry.get("event") == "Dropping album art exceeding payload byte ceiling"
        for entry in logs
    )


def test_album_art_cache_reuses_unchanged_file_and_invalidates_on_change(
    tmp_path: Path,
) -> None:
    art = tmp_path / "chrome-temp-art"
    _ = art.write_bytes(_make_image_bytes((120, 120), fmt="PNG"))
    resolver = AlbumArtResolver()

    with capture_logs() as logs:
        first = resolver.resolve(art.as_uri())
        second = resolver.resolve(art.as_uri())
        assert first == second
        assert first.url.startswith(WEBP_DATA_URL_PREFIX)
        assert (
            sum(
                1
                for entry in logs
                if entry.get("event") == "Transcoded local album art"
            )
            == 1
        )

        _ = art.write_bytes(
            _make_image_bytes((200, 150), fmt="PNG", color=(200, 50, 10))
        )
        third = resolver.resolve(art.as_uri())
        assert third != first
        assert (
            sum(
                1
                for entry in logs
                if entry.get("event") == "Transcoded local album art"
            )
            == 2
        )


def test_missing_album_art_file_warns_once_without_traceback(tmp_path: Path) -> None:
    art = tmp_path / "deleted-firefox-art.png"
    art_uri = art.as_uri()
    resolver = AlbumArtResolver()

    with capture_logs() as logs:
        first = resolver.resolve(art_uri)
        second = resolver.resolve(art_uri)

        assert first.url == ""
        assert first.remotely_accessible is False
        assert second == first
        missing_logs = [
            entry for entry in logs if entry.get("event") == "Album art file not found"
        ]
        assert len(missing_logs) == 1
        assert missing_logs[0]["log_level"] == "warning"
        assert "exc_info" not in missing_logs[0]

        _ = art.write_bytes(_make_image_bytes((64, 64), fmt="PNG"))
        resolved = resolver.resolve(art_uri)
        assert resolved.remotely_accessible is True

        art.unlink()
        missing_again = resolver.resolve(art_uri)
        assert missing_again.url == ""
        missing_logs = [
            entry for entry in logs if entry.get("event") == "Album art file not found"
        ]
        assert len(missing_logs) == 2

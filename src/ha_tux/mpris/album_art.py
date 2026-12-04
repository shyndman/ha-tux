import base64
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Final
from urllib.parse import parse_qs, unquote, urlparse

from libsh import get_logger
from PIL import Image, UnidentifiedImageError

LOGGER = get_logger("mpris")

DATA_URL_PREFIX: Final = "data:"
BASE64_MARKER: Final = ";base64,"
HTTP_SCHEMES: Final = frozenset({"http", "https"})
LOCAL_FILE_HOSTS: Final = frozenset({"", "localhost"})

ALBUM_ART_MAX_DIMENSION_PX: Final = 256
ALBUM_ART_MAX_DATA_URL_BYTES: Final = 15_360
ALBUM_ART_WEBP_MIME_TYPE: Final = "image/webp"
ALBUM_ART_WEBP_QUALITIES: Final[tuple[int, ...]] = (80, 65, 50, 35, 20)
ALBUM_ART_FALLBACK_DIMENSIONS_PX: Final[tuple[int, ...]] = (
    ALBUM_ART_MAX_DIMENSION_PX,
    192,
    128,
    96,
)

YOUTUBE_HOSTS: Final = frozenset(
    {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
)
YOUTUBE_SHORT_HOST: Final = "youtu.be"
# ponytail: hq720 may 404 on some videos; switch to hqdefault.jpg (always present) if it bites
YOUTUBE_THUMBNAIL_TEMPLATE: Final = "https://i.ytimg.com/vi/{video_id}/hq720.jpg"


def youtube_thumbnail_url(page_url: str | None) -> str | None:
    """Return a YouTube thumbnail URL for watch/short links, or ``None``."""
    if not page_url:
        return None

    parsed = urlparse(page_url)
    if parsed.hostname == YOUTUBE_SHORT_HOST:
        video_id = parsed.path.lstrip("/")
    elif parsed.hostname in YOUTUBE_HOSTS:
        video_id = next(iter(parse_qs(parsed.query).get("v", [])), "")
    else:
        return None

    if not video_id:
        return None

    return YOUTUBE_THUMBNAIL_TEMPLATE.format(video_id=video_id)


@dataclass(frozen=True, slots=True)
class AlbumArtPayload:
    """Resolved album art URL and whether Home Assistant can reach it remotely."""

    url: str
    remotely_accessible: bool


@dataclass(frozen=True, slots=True)
class AlbumArtCacheKey:
    """File metadata key invalidating cached local album art when the file changes."""

    path: Path
    mtime_ns: int
    size: int


@dataclass(frozen=True, slots=True)
class _CachedAlbumArt:
    original_url: str
    key: AlbumArtCacheKey
    payload: AlbumArtPayload


@dataclass(frozen=True, slots=True)
class _EncodedWebP:
    data_url: str
    encoded_bytes: int
    dimensions: tuple[int, int]
    quality: int


class AlbumArtResolver:
    """Resolves MPRIS album art URLs and bounds local files for WebSocket MQTT."""

    def __init__(self) -> None:
        self._cached_file: _CachedAlbumArt | None = None
        self._last_missing_url: str | None = None

    def resolve(
        self, art_url: str | None, *, page_url: str | None = None
    ) -> AlbumArtPayload:
        """Resolve art using remote URL, then YouTube thumbnail, then local file."""
        parsed = urlparse(art_url) if art_url else None
        if art_url and parsed is not None and parsed.scheme in HTTP_SCHEMES:
            self._last_missing_url = None
            return AlbumArtPayload(url=art_url, remotely_accessible=True)

        youtube_url = youtube_thumbnail_url(page_url)
        if youtube_url is not None:
            self._last_missing_url = None
            LOGGER.debug(
                "Using YouTube thumbnail URL for MPRIS album art",
                thumbnail_url=youtube_url,
            )
            return AlbumArtPayload(url=youtube_url, remotely_accessible=True)

        if parsed is None or art_url is None:
            self._last_missing_url = None
            return AlbumArtPayload(url="", remotely_accessible=False)

        if parsed.scheme != "file":
            self._last_missing_url = None
            LOGGER.warning("Unsupported album art URL scheme", scheme=parsed.scheme)
            return AlbumArtPayload(url="", remotely_accessible=False)

        if parsed.netloc not in LOCAL_FILE_HOSTS:
            self._last_missing_url = None
            LOGGER.warning("Unsupported album art file host", host=parsed.netloc)
            return AlbumArtPayload(url="", remotely_accessible=False)

        return self._resolve_file_url(art_url, Path(unquote(parsed.path)))

    def _resolve_file_url(self, original_url: str, path: Path) -> AlbumArtPayload:
        try:
            stat = path.stat()
        except FileNotFoundError:
            self._log_missing_file(original_url, path)
            return AlbumArtPayload(url="", remotely_accessible=False)
        except OSError:
            self._last_missing_url = None
            LOGGER.exception("Unable to stat album art file", path=str(path))
            return AlbumArtPayload(url="", remotely_accessible=False)

        self._last_missing_url = None

        if not path.is_file():
            LOGGER.warning("Album art path is not a regular file", path=str(path))
            return AlbumArtPayload(url="", remotely_accessible=False)

        key = AlbumArtCacheKey(path=path, mtime_ns=stat.st_mtime_ns, size=stat.st_size)
        cached = self._cached_file
        if (
            cached is not None
            and cached.original_url == original_url
            and cached.key == key
        ):
            return cached.payload

        try:
            file_bytes = path.read_bytes()
        except FileNotFoundError:
            self._log_missing_file(original_url, path)
            return AlbumArtPayload(url="", remotely_accessible=False)
        except OSError:
            LOGGER.exception("Unable to read album art file", path=str(path))
            return AlbumArtPayload(url="", remotely_accessible=False)

        payload = _transcode_local_image(file_bytes, path=path)
        if not payload.url:
            return payload

        self._cached_file = _CachedAlbumArt(
            original_url=original_url,
            key=key,
            payload=payload,
        )
        return payload

    def _log_missing_file(self, original_url: str, path: Path) -> None:
        if self._last_missing_url == original_url:
            return

        self._last_missing_url = original_url
        LOGGER.warning("Album art file not found", path=str(path))


def _transcode_local_image(file_bytes: bytes, *, path: Path) -> AlbumArtPayload:
    try:
        with Image.open(BytesIO(file_bytes)) as opened:
            original_dimensions = opened.size
            target_mode = "RGBA" if opened.has_transparency_data else "RGB"
            normalized = opened.convert(target_mode)
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        SyntaxError,
        EOFError,
    ) as error:
        LOGGER.warning(
            "Unable to decode album art file",
            path=str(path),
            error=str(error),
        )
        return AlbumArtPayload(url="", remotely_accessible=False)

    encoded = _encode_within_budget(normalized)
    if encoded is None:
        LOGGER.warning(
            "Dropping album art exceeding payload byte ceiling",
            path=str(path),
            original_dimensions=original_dimensions,
            original_bytes=len(file_bytes),
            max_data_url_bytes=ALBUM_ART_MAX_DATA_URL_BYTES,
        )
        return AlbumArtPayload(url="", remotely_accessible=False)

    LOGGER.info(
        "Transcoded local album art",
        path=str(path),
        original_dimensions=original_dimensions,
        encoded_dimensions=encoded.dimensions,
        original_bytes=len(file_bytes),
        encoded_bytes=encoded.encoded_bytes,
        data_url_bytes=len(encoded.data_url),
        quality=encoded.quality,
    )
    return AlbumArtPayload(url=encoded.data_url, remotely_accessible=True)


def _encode_within_budget(image: Image.Image) -> _EncodedWebP | None:
    for max_dim in ALBUM_ART_FALLBACK_DIMENSIONS_PX:
        candidate = image.copy()
        candidate.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

        for quality in ALBUM_ART_WEBP_QUALITIES:
            buffer = BytesIO()
            candidate.save(buffer, format="WEBP", quality=quality)
            encoded_bytes = buffer.getvalue()
            encoded_b64 = base64.b64encode(encoded_bytes).decode("ascii")
            data_url = f"{DATA_URL_PREFIX}{ALBUM_ART_WEBP_MIME_TYPE}{BASE64_MARKER}{encoded_b64}"

            if len(data_url) <= ALBUM_ART_MAX_DATA_URL_BYTES:
                return _EncodedWebP(
                    data_url=data_url,
                    encoded_bytes=len(encoded_bytes),
                    dimensions=candidate.size,
                    quality=quality,
                )

    return None

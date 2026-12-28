"""Image cache: recipe images are fetched once on the server and served from here afterwards.

That way the family's browsers never contact Chefkoch & co. directly. Images are only fetched from
fixed image servers (no fetching of arbitrary URLs → no SSRF), without redirects, with a size limit
and a check of the file content (JPEG/PNG/GIF/WebP only, never SVG).
"""

import hashlib
import logging
import os
import threading
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import httpx

from app.config import get_settings
from app.recipe_sources.base import USER_AGENT

log = logging.getLogger("mampfplan.images")

ALLOWED_HOSTS = frozenset(
    {
        "img.chefkoch-cdn.de",  # Chefkoch
        "www.themealdb.com",  # TheMealDB
        "themealdb.com",
        "img.spoonacular.com",  # Spoonacular
    }
)
MAX_IMAGE_BYTES = 3 * 1024 * 1024
MAX_UPLOAD_BYTES = 8 * 1024 * 1024  # own photos (the browser shrinks them before uploading)
# Own recipe photos get an address on a reserved, never resolvable host: they are stored once in a separate
# folder that the cache cleanup never touches, and are served like every other cached image.
UPLOAD_HOST = "uploads.mampfplan.invalid"
PHOTO_TYPES = ("jpg", "png", "gif", "webp")
MAX_URL_LENGTH = 500
DOWNLOAD_TIMEOUT = 8.0
FAILURE_TTL_SECONDS = 300
TOUCH_AFTER_SECONDS = 24 * 3600
PRUNE_EVERY_N_WRITES = 20

MIME_BY_EXT = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp", "ico": "image/x-icon"}
MAX_REDIRECTS = 3


class ImageError(Exception):
    pass


def is_allowed_url(url: str | None) -> bool:
    """Only https URLs of the allowed image servers (without credentials and without a foreign port)."""
    if not url or len(url) > MAX_URL_LENGTH:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname in ALLOWED_HOSTS
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
    )


def sniff_extension(data: bytes) -> str | None:
    """Detect the file type from the content; the other side's Content-Type is not trusted."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:4] == b"\x00\x00\x01\x00":  # favicon.ico (store logos)
        return "ico"
    return None


def is_cacheable_url(url: str | None) -> bool:
    """Shape of an image address that may be cached (https, no credentials, not too long)."""
    if not url or len(url) > MAX_URL_LENGTH:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and parts.username is None and parts.password is None


def cached_image_src(url: str | None, base: str) -> str:
    """Address under which the app itself serves the (cached) image; empty if not available.

    The cache fetches images of the allowed image servers itself when needed. Images of other sites
    (recipe converter) only exist if the converter fetched and stored them safely while converting.
    """
    if is_allowed_url(url) or (is_cacheable_url(url) and get_image_cache().lookup(url)):
        return f"{base}/img?u={quote(url, safe='')}"
    return ""


def is_upload_url(url: str | None) -> bool:
    return bool(url) and urlsplit(url).hostname == UPLOAD_HOST


class ImageCache:
    def __init__(self, directory: Path, client: httpx.Client, max_bytes: int, upload_directory: Path | None = None):
        self.directory = directory
        self.upload_directory = upload_directory or directory.parent / "recipe_images"
        self.client = client
        self.max_bytes = max_bytes
        self._failures: dict[str, float] = {}
        self._writes = 0
        self._lock = threading.Lock()
        self.directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def key(url: str) -> str:
        return hashlib.sha256(url.encode()).hexdigest()

    def lookup(self, url: str) -> tuple[Path, str] | None:
        key = self.key(url)
        if is_upload_url(url):
            for ext in PHOTO_TYPES:
                path = self.upload_directory / f"{key}.{ext}"
                if path.is_file():
                    return path, MIME_BY_EXT[ext]
            return None
        for ext, mime in MIME_BY_EXT.items():
            path = self.directory / f"{key}.{ext}"
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > TOUCH_AFTER_SECONDS:  # note last use so cleanup deletes the oldest first
                try:
                    os.utime(path)
                except OSError:
                    pass
            return path, mime
        return None

    def get(self, url: str) -> tuple[Path, str] | None:
        """Path and MIME type of the image, from the cache or freshly fetched; None if not possible.

        Only fetched from the allowed image servers; other images only exist if they were stored
        via store().
        """
        if not is_cacheable_url(url):
            return None
        hit = self.lookup(url)
        if hit or not is_allowed_url(url):
            return hit
        key = self.key(url)
        if time.monotonic() - self._failures.get(key, -FAILURE_TTL_SECONDS) < FAILURE_TTL_SECONDS:
            return None  # failed recently: don't retry on every page view
        try:
            data, ext = self._download(url)
        except ImageError as exc:
            log.info("Bild nicht geladen (%s): %s", exc, urlsplit(url).path[-60:])
            self._failures[key] = time.monotonic()
            return None
        self._failures.pop(key, None)
        return self._write(key, data, ext)

    def get_from_site(self, url: str, domain: str) -> tuple[Path, str] | None:
        """Like get(), for a fixed address on a known website (store favicons).

        Redirects are followed, but only to https addresses on the same website.
        """
        hit = self.lookup(url)
        if hit:
            return hit
        key = self.key(url)
        if time.monotonic() - self._failures.get(key, -FAILURE_TTL_SECONDS) < FAILURE_TTL_SECONDS:
            return None

        def same_site(target: str) -> bool:
            parts = urlsplit(target)
            host = parts.hostname or ""
            return parts.scheme == "https" and (host == domain or host.endswith("." + domain)) and parts.port in (None, 443)

        try:
            data, ext = self._download(url, may_follow=same_site)
        except ImageError as exc:
            log.info("Logo nicht geladen (%s): %s", exc, url)
            self._failures[key] = time.monotonic()
            return None
        self._failures.pop(key, None)
        return self._write(key, data, ext)

    def store(self, url: str, data: bytes) -> tuple[Path, str] | None:
        """Store an image fetched elsewhere (safely) under this address; None for invalid content."""
        ext = sniff_extension(data)
        if not is_cacheable_url(url) or ext is None or len(data) > MAX_IMAGE_BYTES:
            return None
        return self.lookup(url) or self._write(self.key(url), data, ext)

    def store_upload(self, data: bytes) -> str | None:
        """Keep an own photo permanently; returns its address for the recipe (None: no supported image)."""
        ext = sniff_extension(data)
        if ext not in PHOTO_TYPES or len(data) > MAX_UPLOAD_BYTES:
            return None
        url = f"https://{UPLOAD_HOST}/{hashlib.sha256(data).hexdigest()}.{ext}"
        if self.lookup(url) is None:
            self.upload_directory.mkdir(parents=True, exist_ok=True)
            key = self.key(url)
            temp = self.upload_directory / f".{key}.{os.getpid()}.{threading.get_ident()}.tmp"
            temp.write_bytes(data)
            os.replace(temp, self.upload_directory / f"{key}.{ext}")
        return url

    def _write(self, key: str, data: bytes, ext: str) -> tuple[Path, str]:
        final = self.directory / f"{key}.{ext}"
        temp = self.directory / f".{key}.{os.getpid()}.{threading.get_ident()}.tmp"
        temp.write_bytes(data)
        os.replace(temp, final)  # atomic: never serve half-written files
        self._after_write()
        return final, MIME_BY_EXT[ext]

    def _download(self, url: str, may_follow=None) -> tuple[bytes, str]:
        """Fetch an image. Redirects only if `may_follow(target)` allows them (otherwise: error)."""
        chunks: list[bytes] = []
        try:
            for _hop in range(MAX_REDIRECTS + 1):
                with self.client.stream("GET", url, follow_redirects=False) as response:
                    if response.is_redirect and may_follow is not None:
                        target = urljoin(url, response.headers.get("location", ""))
                        if may_follow(target):
                            url = target
                            continue
                    if response.status_code != 200:  # including redirects: they could point to foreign servers
                        raise ImageError(f"HTTP {response.status_code}")
                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > MAX_IMAGE_BYTES:
                        raise ImageError("zu groß")
                    total = 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > MAX_IMAGE_BYTES:
                            raise ImageError("zu groß")
                        chunks.append(chunk)
                    break
            else:
                raise ImageError("zu viele Weiterleitungen")
        except httpx.HTTPError as exc:
            raise ImageError(type(exc).__name__) from exc
        data = b"".join(chunks)
        ext = sniff_extension(data)
        if ext is None:
            raise ImageError("kein unterstütztes Bildformat")
        return data, ext

    def _after_write(self) -> None:
        with self._lock:
            self._writes += 1
            due = self._writes % PRUNE_EVERY_N_WRITES == 0
        if due:
            self.prune()

    def prune(self) -> int:
        """Delete the oldest files until the cache is below the limit. Returns: deleted files."""
        files = []
        for path in self.directory.iterdir():
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            if path.is_file():
                files.append((stat.st_mtime, stat.st_size, path))
        total = sum(size for _, size, _ in files)
        removed = 0
        for _, size, path in sorted(files):
            if total <= self.max_bytes:
                break
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            total -= size
            removed += 1
        return removed


def _make_client() -> httpx.Client:
    return httpx.Client(timeout=DOWNLOAD_TIMEOUT, headers={"User-Agent": USER_AGENT}, follow_redirects=False)


@lru_cache
def get_image_cache() -> ImageCache:
    settings = get_settings()
    return ImageCache(
        settings.image_cache_path, _make_client(), settings.image_cache_max_mb * 1024 * 1024, settings.recipe_image_path
    )

"""MD5-keyed disk cache and single-flight image downloader for online chapters.

Pure Python (no Qt imports).  All network requests reuse an injected
:class:`HttpClient` so the caller's ``CookieJar``, timeout, retry and size-cap
policies apply uniformly.  Per-image failures degrade to ``ImageBlock(error=...)``
and never fail the whole chapter.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from minireader.core.rich_content import ContentBlock, ImageBlock

from .channels.base import ChannelError

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_IMAGE_TTL_SECONDS",
    "DEFAULT_IMAGE_CACHE_BYTES",
    "image_cache_key",
    "ImageCacheStore",
]

DEFAULT_IMAGE_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_IMAGE_CACHE_BYTES = 64 * 1024 * 1024
_META_SUFFIX = ".meta.json"
_DATA_SUFFIX = ".img"


def image_cache_key(url: str) -> str:
    """Return the full lowercase MD5 hex digest used as the on-disk file stem."""
    return hashlib.md5(str(url).encode("utf-8", "surrogatepass")).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> bool:
    tmp_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
        return True
    except OSError as exc:
        logger.warning("cannot write cached image %s: %s", path, exc)
        return False
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> bool:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return _atomic_write_bytes(path, raw)


def _is_http_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


@dataclass
class _Inflight:
    event: threading.Event = field(default_factory=threading.Event)
    result: ImageBlock | None = None


class ImageCacheStore:
    """Bounded MD5 disk cache with TTL expiration and single-flight dedup.

    Passing ``<data_dir>/cache`` places files inside ``<data_dir>/cache/images``;
    passing a directory already named ``images`` uses it directly.
    """

    def __init__(
        self,
        cache_dir: Path | str,
        *,
        http_client: Any = None,
        ttl_seconds: float = DEFAULT_IMAGE_TTL_SECONDS,
        max_bytes: int | None = DEFAULT_IMAGE_CACHE_BYTES,
        clock: Any = time.time,
    ) -> None:
        candidate = Path(cache_dir)
        self.images_dir = (
            candidate if candidate.name.lower() == "images" else candidate / "images"
        )
        self.http_client = http_client
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.max_bytes = None if max_bytes is None else max(0, int(max_bytes))
        self._clock = clock
        self._lock = threading.RLock()
        self._inflight: dict[str, _Inflight] = {}
        try:
            self.images_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("cannot create image cache directory %s: %s", self.images_dir, exc)

    def _data_path(self, key: str) -> Path:
        return self.images_dir / f"{key}{_DATA_SUFFIX}"

    def _meta_path(self, key: str) -> Path:
        return self.images_dir / f"{key}{_META_SUFFIX}"

    def _read_fresh_cached(self, key: str) -> Path | None:
        data_path = self._data_path(key)
        meta_path = self._meta_path(key)
        try:
            stat = data_path.stat()
        except FileNotFoundError:
            return None
        except OSError:
            return None
        if stat.st_size <= 0:
            self._remove_entry_unlocked(key)
            return None
        now = float(self._clock())
        expires_at: float | None = None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, Mapping) and meta.get("expires_at") is not None:
                expires_at = float(meta["expires_at"])
        except (OSError, ValueError, TypeError):
            expires_at = None
        if expires_at is None:
            expires_at = stat.st_mtime + self.ttl_seconds
        if self.ttl_seconds <= 0 or now >= expires_at:
            self._remove_entry_unlocked(key)
            return None
        try:
            os.utime(data_path, None)
        except OSError:
            pass
        return data_path

    def _remove_entry_unlocked(self, key: str) -> None:
        for path in (self._data_path(key), self._meta_path(key)):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _enforce_limits_unlocked(self) -> int:
        if self.max_bytes is None:
            return 0
        entries: list[tuple[float, str, int]] = []
        try:
            children = list(self.images_dir.iterdir())
        except OSError:
            return 0
        for child in children:
            if not child.is_file() or child.suffix != _DATA_SUFFIX:
                continue
            try:
                stat = child.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, child.stem, int(stat.st_size)))
        total = sum(size for _mtime, _stem, size in entries)
        if total <= self.max_bytes:
            return 0
        entries.sort(key=lambda item: (item[0], item[1]))
        removed = 0
        for _mtime, stem, size in entries:
            if total <= self.max_bytes:
                break
            self._remove_entry_unlocked(stem)
            total -= size
            removed += 1
        return removed

    def get_cached_path(self, url: str) -> Path | None:
        """Return the cached local file if present and unexpired, else ``None``."""
        text = str(url or "").strip()
        if not text:
            return None
        key = image_cache_key(text)
        with self._lock:
            return self._read_fresh_cached(key)

    def _download_bytes(
        self,
        url: str,
        client: Any,
        headers: Mapping[str, Any] | None,
    ) -> bytes:
        if hasattr(client, "request_bytes_with_url"):
            data, _final_url = client.request_bytes_with_url(
                url,
                headers=headers,
                channel_id="legado",
            )
            return bytes(data)
        if hasattr(client, "request_bytes"):
            return bytes(
                client.request_bytes(
                    url,
                    headers=headers,
                    channel_id="legado",
                )
            )
        raise ChannelError("HTTP 客户端不支持二进制图片下载", "network_error", "legado")

    def fetch(
        self,
        url: str,
        *,
        alt: str = "",
        http_client: Any = None,
        headers: Mapping[str, Any] | None = None,
    ) -> ImageBlock:
        """Return an ``ImageBlock`` backed by disk cache or downloaded via *http_client*.

        Concurrent callers requesting the same URL share a single in-flight
        request.  Errors never raise; they populate ``ImageBlock.error``.
        """
        target = str(url or "").strip()
        if not target:
            return ImageBlock(url=target, alt=alt, error="empty_url")
        if not _is_http_url(target):
            return ImageBlock(url=target, alt=alt, error="unsupported_scheme")

        key = image_cache_key(target)
        owner = False
        with self._lock:
            cached = self._read_fresh_cached(key)
            if cached is not None:
                return ImageBlock(url=target, alt=alt, local_path=str(cached))
            inflight = self._inflight.get(key)
            if inflight is None:
                inflight = _Inflight()
                self._inflight[key] = inflight
                owner = True

        if not owner:
            inflight.event.wait()
            shared = inflight.result
            if shared is None:
                return ImageBlock(url=target, alt=alt, error="download_failed")
            return ImageBlock(
                url=target,
                alt=alt,
                local_path=shared.local_path,
                error=shared.error,
            )

        result = ImageBlock(url=target, alt=alt, error="download_failed")
        try:
            client = http_client if http_client is not None else self.http_client
            if client is None:
                result = ImageBlock(url=target, alt=alt, error="missing_http_client")
            else:
                data = self._download_bytes(target, client, headers)
                if not data:
                    result = ImageBlock(url=target, alt=alt, error="empty_image")
                else:
                    data_path = self._data_path(key)
                    meta_path = self._meta_path(key)
                    now = float(self._clock())
                    meta = {
                        "url": target,
                        "fetched_at": now,
                        "expires_at": now + self.ttl_seconds,
                        "size": len(data),
                    }
                    with self._lock:
                        ok = _atomic_write_bytes(data_path, data)
                        if ok:
                            _atomic_write_json(meta_path, meta)
                            self._enforce_limits_unlocked()
                    if ok:
                        result = ImageBlock(url=target, alt=alt, local_path=str(data_path))
                    else:
                        result = ImageBlock(url=target, alt=alt, error="cache_write_failed")
        except Exception as exc:  # noqa: BLE001 - single image must not break chapter
            message = str(exc).strip() or exc.__class__.__name__
            result = ImageBlock(url=target, alt=alt, error=message)
        finally:
            with self._lock:
                inflight.result = result
                self._inflight.pop(key, None)
                inflight.event.set()
        return result

    def resolve_blocks(
        self,
        blocks: Sequence[ContentBlock],
        *,
        http_client: Any = None,
        headers: Mapping[str, Any] | None = None,
        max_workers: int = 4,
    ) -> list[ContentBlock]:
        """Resolve all ``ImageBlock`` items while preserving order and text blocks."""
        unique_urls: list[str] = []
        seen: set[str] = set()
        for block in blocks:
            if isinstance(block, ImageBlock) and block.url not in seen:
                seen.add(block.url)
                unique_urls.append(block.url)

        if not unique_urls:
            return list(blocks)

        fetched: dict[str, ImageBlock] = {}
        workers = max(1, min(int(max_workers), len(unique_urls)))
        if workers == 1:
            for url in unique_urls:
                fetched[url] = self.fetch(url, http_client=http_client, headers=headers)
        else:
            with ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="minireader-img"
            ) as pool:
                futures = {
                    url: pool.submit(
                        self.fetch, url, http_client=http_client, headers=headers
                    )
                    for url in unique_urls
                }
                for url, future in futures.items():
                    try:
                        fetched[url] = future.result()
                    except Exception as exc:  # noqa: BLE001
                        fetched[url] = ImageBlock(
                            url=url, error=str(exc).strip() or exc.__class__.__name__
                        )

        resolved: list[ContentBlock] = []
        for block in blocks:
            if isinstance(block, ImageBlock):
                item = fetched.get(block.url)
                resolved.append(
                    ImageBlock(
                        url=block.url,
                        alt=block.alt,
                        local_path=item.local_path if item is not None else None,
                        error=item.error if item is not None else "download_failed",
                    )
                )
            else:
                resolved.append(block)
        return resolved

"""Read-only HTTPS client for Azure File Share catalog artifacts with bounded /tmp LRU cache."""

from __future__ import annotations

import base64
from email.utils import formatdate
import hashlib
import hmac
import os
from pathlib import Path, PurePosixPath
import re
import threading
import time
from typing import Dict, Optional, Tuple
from urllib.parse import quote

import httpx

from ..core.config import settings
from ..utils.logger import logger

__all__ = [
    "AzureFilesCatalogClient",
    "RemoteCatalogUnavailableError",
    "azure_files_catalog_client",
    "build_shared_key_authorization",
]

_WS_RE = re.compile(r"\s+")


class RemoteCatalogUnavailableError(OSError):
    """Raised when remote Azure File Share storage fails due to network or HTTP 5xx/auth errors."""


def build_shared_key_authorization(
    method: str,
    account_name: str,
    account_key: str,
    resource_path: str,
    x_ms_headers: Dict[str, str],
    query_params: Optional[Dict[str, str]] = None,
) -> str:
    """Compute an Azure Files REST API SharedKey Authorization header."""
    normalized_headers = sorted(
        (key.strip().lower(), _WS_RE.sub(" ", value.strip()))
        for key, value in x_ms_headers.items()
        if key.strip().lower().startswith("x-ms-")
    )
    canonicalized_headers = "".join(f"{key}:{value}\n" for key, value in normalized_headers)

    clean_path = resource_path if resource_path.startswith("/") else f"/{resource_path}"
    canonicalized_resource = f"/{account_name}{clean_path}"
    if query_params:
        for q_key, q_val in sorted((k.strip().lower(), str(v)) for k, v in query_params.items()):
            canonicalized_resource += f"\n{q_key}:{q_val}"

    string_to_sign = (
        "\n".join([method.upper(), "", "", "", "", "", "", "", "", "", "", ""])
        + "\n"
        + canonicalized_headers
        + canonicalized_resource
    )
    decoded_key = base64.b64decode(account_key)
    signature = base64.b64encode(
        hmac.new(decoded_key, string_to_sign.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    return f"SharedKey {account_name}:{signature}"


def _sanitize_relative_path(relative: str) -> str:
    raw = (relative or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/"):
        raise ValueError("Artifact escapes catalog root")
    posix = PurePosixPath(raw)
    if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
        raise ValueError("Artifact escapes catalog root")
    return "/".join(posix.parts)


class AzureFilesCatalogClient:
    """
    Fetches verified catalog manifests (`index.json`) and immutable artifact binaries
    (`detail.json`, `native-*.f32`) from Azure Files over HTTPS using SharedKey auth,
    maintaining a short-TTL index cache and bounded local `/tmp` LRU cache.
    """

    API_VERSION = "2023-11-03"

    def __init__(self) -> None:
        self._index_lock = threading.RLock()
        self._client_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._http_client: Optional[httpx.Client] = None
        self._index_bytes: Optional[bytes] = None
        self._index_fetched_at: float = 0.0
        self._index_generation: int = 0

    @staticmethod
    def _credentials() -> Tuple[str, str, str]:
        account = (getattr(settings, "AZURE_STORAGE_ACCOUNT", None) or "").strip()
        key = (getattr(settings, "AZURE_STORAGE_KEY", None) or "").strip()
        share = (getattr(settings, "AZURE_CATALOG_SHARE_NAME", None) or "").strip()
        return account, key, share

    def is_configured(self) -> bool:
        """Returns True when Azure Storage account, key, and share name are all configured."""
        account, key, share = self._credentials()
        return bool(account and key and share)

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._http_client is None:
                timeout_s = max(2, int(getattr(settings, "AZURE_FILES_TIMEOUT_SECONDS", 15)))
                self._http_client = httpx.Client(timeout=timeout_s, follow_redirects=True)
            return self._http_client

    def invalidate(self) -> None:
        """Clears cached index.json bytes and resets persistent HTTP pool."""
        with self._index_lock:
            self._index_bytes = None
            self._index_fetched_at = 0.0
            self._index_generation += 1
        with self._client_lock:
            if self._http_client is not None:
                try:
                    self._http_client.close()
                except Exception:
                    pass
                self._http_client = None

    def index_cache_token(self) -> Tuple[str, str, int]:
        """Returns an invalidation-aware token identifying the configured Azure catalog."""
        account, _, share = self._credentials()
        with self._index_lock:
            return account, share, self._index_generation

    def _http_get_bytes(self, relative: str) -> bytes:
        account, key, share = self._credentials()
        if not (account and key and share):
            raise FileNotFoundError(relative)

        clean_rel = _sanitize_relative_path(relative)
        encoded_rel = "/".join(quote(part, safe="-_.~") for part in clean_rel.split("/"))
        encoded_share = quote(share, safe="-_.~")
        resource_path = f"/{encoded_share}/{encoded_rel}"
        url = f"https://{account}.file.core.windows.net{resource_path}"

        x_ms_headers = {
            "x-ms-date": formatdate(usegmt=True),
            "x-ms-version": self.API_VERSION,
        }
        headers = {
            **x_ms_headers,
            "Authorization": build_shared_key_authorization(
                method="GET",
                account_name=account,
                account_key=key,
                resource_path=resource_path,
                x_ms_headers=x_ms_headers,
            ),
        }

        try:
            resp = self._get_client().get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise RemoteCatalogUnavailableError(f"Azure Files GET failed for '{clean_rel}': {exc}") from exc

        if resp.status_code == 404:
            raise FileNotFoundError(clean_rel)
        if resp.status_code != 200:
            raise RemoteCatalogUnavailableError(
                f"Azure Files GET failed ({resp.status_code}) for '{clean_rel}'"
            )
        return resp.content

    def read_index_bytes(self, force: bool = False) -> bytes:
        """Returns cached or freshly fetched `index.json` bytes from Azure File Share."""
        ttl = max(0, int(getattr(settings, "CATALOG_INDEX_TTL_SECONDS", 60)))
        with self._index_lock:
            now = time.monotonic()
            if not force and self._index_bytes is not None and (now - self._index_fetched_at) < ttl:
                return self._index_bytes

        payload = self._http_get_bytes("index.json")
        with self._index_lock:
            if payload != self._index_bytes:
                self._index_generation += 1
            self._index_bytes = payload
            self._index_fetched_at = time.monotonic()
        return payload

    def read_artifact_bytes(self, relative: str) -> bytes:
        """Reads an immutable catalog artifact from bounded `/tmp` cache or fetches over HTTPS."""
        account, _, share = self._credentials()
        if not account or not share:
            raise FileNotFoundError(relative)

        clean_rel = _sanitize_relative_path(relative)
        cache_base = Path(getattr(settings, "CATALOG_REMOTE_CACHE_DIR", "/tmp/breathe-geos-cf-catalog")).resolve()
        cache_root = (cache_base / account / share).resolve()
        cache_path = (cache_root / clean_rel).resolve()
        if not cache_path.is_relative_to(cache_root):
            raise ValueError("Artifact escapes catalog root")

        if cache_path.is_file():
            try:
                os.utime(cache_path, None)
            except OSError:
                pass
            return cache_path.read_bytes()

        payload = self._http_get_bytes(clean_rel)
        with self._cache_lock:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = cache_path.with_name(f".{cache_path.name}.{threading.get_ident()}.tmp")
            try:
                tmp_path.write_bytes(payload)
                os.replace(tmp_path, cache_path)
            except OSError as exc:
                logger.warning(f"Failed to persist cached catalog artifact {clean_rel}: {exc}")
                tmp_path.unlink(missing_ok=True)
                return payload

            max_mb = max(1, int(getattr(settings, "CATALOG_REMOTE_CACHE_MAX_MB", 256)))
            self._enforce_cache_cap(cache_root, max_bytes=max_mb * 1024 * 1024, protect=cache_path)

        return payload

    @staticmethod
    def _enforce_cache_cap(cache_root: Path, *, max_bytes: int, protect: Optional[Path] = None) -> None:
        if not cache_root.exists():
            return
        entries: list[tuple[float, int, Path]] = []
        total_size = 0
        for path in cache_root.rglob("*"):
            if not path.is_file() or path.name.endswith(".tmp"):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            total_size += st.st_size
            entries.append((st.st_mtime, st.st_size, path))

        if total_size <= max_bytes:
            return

        entries.sort(key=lambda item: item[0])  # Oldest accessed/modified first (LRU)
        protect_resolved = protect.resolve() if protect is not None else None
        for _, size, path in entries:
            if total_size <= max_bytes:
                break
            if protect_resolved is not None and path.resolve() == protect_resolved:
                continue
            try:
                path.unlink(missing_ok=True)
                total_size -= size
            except OSError:
                continue


azure_files_catalog_client = AzureFilesCatalogClient()

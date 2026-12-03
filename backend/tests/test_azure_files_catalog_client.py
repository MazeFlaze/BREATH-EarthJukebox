"""Tests for Azure Files HTTPS Catalog Reader, LRU /tmp Cache, and End-to-End Integration."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import os
from pathlib import Path
from urllib.parse import unquote

import httpx
import numpy as np
import pytest
import xarray as xr
from fastapi.testclient import TestClient

try:
    from backend.src.core.config import settings
    from backend.src.main import app
    from backend.src.providers import geos_cf_provenance as provenance
    from backend.src.providers.geos_cf import GEOSCFProvider
    from backend.src.services.azure_files_catalog_client import (
        AzureFilesCatalogClient,
        azure_files_catalog_client,
        build_shared_key_authorization,
    )
    from backend.src.services.catalog_grid_service import catalog_grid_service
    from backend.src.services.geos_cf_catalog_service import export_catalog
    from backend.src.services.scientific_catalog_service import ScientificCatalog
except ImportError:
    from src.core.config import settings
    from src.main import app
    from src.providers import geos_cf_provenance as provenance
    from src.providers.geos_cf import GEOSCFProvider
    from src.services.azure_files_catalog_client import (
        AzureFilesCatalogClient,
        azure_files_catalog_client,
        build_shared_key_authorization,
    )
    from src.services.catalog_grid_service import catalog_grid_service
    from src.services.geos_cf_catalog_service import export_catalog
    from src.services.scientific_catalog_service import ScientificCatalog


def _synthetic_key() -> str:
    return base64.b64encode(b"breathe-test-storage-key-0123456").decode("ascii")


def _build_full_grid_netcdf(path: Path, dt: datetime, co_mol_per_mol: float = 2.0e-7) -> None:
    lats = np.arange(-90.0, 90.25, 0.25, dtype=np.float64)
    lons = np.arange(-180.0, 180.0, 0.25, dtype=np.float64)
    shape = (1, len(lats), len(lons))
    ts64 = np.datetime64(dt.strftime("%Y-%m-%dT%H:%M:%S"))
    arrays = {
        "PM25_RH35": (np.full(shape, np.float32(25.0), dtype=np.float32), "ug m-3"),
        "PM10_RH35": (np.full(shape, np.float32(42.0), dtype=np.float32), "ug m-3"),
        "CO": (np.full(shape, np.float32(co_mol_per_mol), dtype=np.float32), "mol mol-1"),
        "NO2": (np.full(shape, np.float32(1.5e-8), dtype=np.float32), "mol mol-1"),
        "O3": (np.full(shape, np.float32(3.0e-8), dtype=np.float32), "mol mol-1"),
        "SO2": (np.full(shape, np.float32(5.0e-9), dtype=np.float32), "mol mol-1"),
    }
    ds = xr.Dataset(
        {name: (("time", "lat", "lon"), val, {"units": unit}) for name, (val, unit) in arrays.items()},
        coords={"time": [ts64], "lat": lats, "lon": lons},
        attrs={"institution": "NASA GMAO", "VersionID": "v2"},
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.to_netcdf(path, engine="netcdf4")


def test_shared_key_authorization_exact_signature() -> None:
    key_b64 = _synthetic_key()
    x_ms = {
        "x-ms-version": "2023-11-03",
        "X-Ms-Date": "Thu, 03 Dec 2026 04:00:00 GMT",
    }
    auth = build_shared_key_authorization(
        method="GET",
        account_name="stbreathetest",
        account_key=key_b64,
        resource_path="/geos-cf-catalog/index.json",
        x_ms_headers=x_ms,
    )
    expected_canonical_headers = "x-ms-date:Thu, 03 Dec 2026 04:00:00 GMT\nx-ms-version:2023-11-03\n"
    expected_canonical_resource = "/stbreathetest/geos-cf-catalog/index.json"
    expected_string_to_sign = (
        "GET\n\n\n\n\n\n\n\n\n\n\n\n"
        + expected_canonical_headers
        + expected_canonical_resource
    )
    # 12 standard lines + 2 x-ms header lines + 1 resource line = 15 lines (14 newlines, no double \n before resource)
    assert expected_string_to_sign.count("\n") == 14
    expected_sig = base64.b64encode(
        hmac.new(base64.b64decode(key_b64), expected_string_to_sign.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    assert auth == f"SharedKey stbreathetest:{expected_sig}"


def test_azure_client_index_ttl_invalidate_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_b64 = _synthetic_key()
    monkeypatch.setattr(settings, "AZURE_STORAGE_ACCOUNT", "stbreathetest")
    monkeypatch.setattr(settings, "AZURE_STORAGE_KEY", key_b64)
    monkeypatch.setattr(settings, "AZURE_CATALOG_SHARE_NAME", "geos-cf-catalog")
    monkeypatch.setattr(settings, "CATALOG_REMOTE_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(settings, "CATALOG_INDEX_TTL_SECONDS", 60)

    calls: list[str] = []
    index_version = 1

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.headers["Authorization"].startswith("SharedKey stbreathetest:")
        assert request.headers["x-ms-version"] == "2023-11-03"
        if request.url.path.endswith("/index.json"):
            return httpx.Response(200, content=f'{{"v": {index_version}}}'.encode("utf-8"))
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    client = AzureFilesCatalogClient()
    assert client.is_configured() is True

    # First read hits Azure Files; second read inside TTL uses in-memory cache
    assert client.read_index_bytes() == b'{"v": 1}'
    assert client.read_index_bytes() == b'{"v": 1}'
    assert len(calls) == 1

    # invalidate() clears in-memory cache and forces refetch
    index_version = 2
    client.invalidate()
    assert client.read_index_bytes() == b'{"v": 2}'
    assert len(calls) == 2

    # 404 raises FileNotFoundError; path traversal raises ValueError
    with pytest.raises(FileNotFoundError):
        client.read_artifact_bytes("missing/detail.json")
    with pytest.raises(ValueError, match="Artifact escapes catalog root"):
        client.read_artifact_bytes("../secret.txt")
    with pytest.raises(ValueError, match="Artifact escapes catalog root"):
        client.read_artifact_bytes("/abs/path.txt")


def test_azure_client_artifact_cache_and_lru_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_b64 = _synthetic_key()
    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(settings, "AZURE_STORAGE_ACCOUNT", "stbreathetest")
    monkeypatch.setattr(settings, "AZURE_STORAGE_KEY", key_b64)
    monkeypatch.setattr(settings, "AZURE_CATALOG_SHARE_NAME", "geos-cf-catalog")
    monkeypatch.setattr(settings, "CATALOG_REMOTE_CACHE_DIR", cache_dir)
    monkeypatch.setattr(settings, "CATALOG_REMOTE_CACHE_MAX_MB", 1)  # 1 MiB cap

    blob_a = b"A" * (650 * 1024)
    blob_b = b"B" * (650 * 1024)
    fetches: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetches.append(request.url.path)
        if request.url.path.endswith("/hash1/a.f32"):
            return httpx.Response(200, content=blob_a)
        if request.url.path.endswith("/hash2/b.f32"):
            return httpx.Response(200, content=blob_b)
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    client = AzureFilesCatalogClient()
    assert client.read_artifact_bytes("hash1/a.f32") == blob_a
    # Cached hit requires zero HTTP requests
    assert client.read_artifact_bytes("hash1/a.f32") == blob_a
    assert len(fetches) == 1

    file_a = cache_dir / "stbreathetest" / "geos-cf-catalog" / "hash1" / "a.f32"
    assert file_a.is_file()
    # Set file_a mtime cleanly in the past so LRU ordering is deterministic even on coarse filesystems
    os.utime(file_a, (1_700_000_000, 1_700_000_000))

    # Fetching blob_b (650 KB) pushes total past 1 MiB -> file_a must be evicted while file_b remains
    assert client.read_artifact_bytes("hash2/b.f32") == blob_b
    assert len(fetches) == 2
    file_b = cache_dir / "stbreathetest" / "geos-cf-catalog" / "hash2" / "b.f32"
    assert not file_a.exists()
    assert file_b.is_file()


def test_end_to_end_azure_files_integration_with_catalog_and_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staging_nc = tmp_path / "staging_nc"
    remote_root = tmp_path / "remote_catalog"
    empty_local_catalog = tmp_path / "empty_local_catalog"
    empty_archive = tmp_path / "empty_archive"
    empty_raw = tmp_path / "empty_raw"
    cache_dir = tmp_path / "tmp_cache"
    empty_local_catalog.mkdir()
    empty_archive.mkdir()
    empty_raw.mkdir()

    dt_1 = datetime(2026, 12, 2, 10, 30, tzinfo=timezone.utc)
    nc_1 = staging_nc / f"GEOS.cf.ana.{provenance.PRODUCT}.{dt_1.strftime('%Y%m%d_%H%Mz')}.R0.nc4"
    _build_full_grid_netcdf(nc_1, dt_1, co_mol_per_mol=2.0e-7)
    provenance.write_receipt(
        nc_1,
        f"{provenance.NCCS_PREFIX}Y{dt_1.strftime('%Y')}/M{dt_1.strftime('%m')}/D{dt_1.strftime('%d')}/{nc_1.name}",
    )
    export_catalog([staging_nc], remote_root, scientific_only=True)

    key_b64 = _synthetic_key()
    monkeypatch.setattr(settings, "GEOS_CF_CATALOG_ROOT", empty_local_catalog)
    monkeypatch.setattr(settings, "NASA_ARCHIVE_ROOT", empty_archive)
    monkeypatch.setattr(settings, "DATA_STORAGE_ROOT", empty_raw)
    monkeypatch.setattr(settings, "NASA_SYNC_MODE", "catalog_readonly")
    monkeypatch.setattr(settings, "AZURE_STORAGE_ACCOUNT", "stbreathetest")
    monkeypatch.setattr(settings, "AZURE_STORAGE_KEY", key_b64)
    monkeypatch.setattr(settings, "AZURE_CATALOG_SHARE_NAME", "geos-cf-catalog")
    monkeypatch.setattr(settings, "CATALOG_REMOTE_CACHE_DIR", cache_dir)
    monkeypatch.setattr(settings, "CATALOG_INDEX_TTL_SECONDS", 60)

    def handler(request: httpx.Request) -> httpx.Response:
        prefix = "/geos-cf-catalog/"
        assert request.url.path.startswith(prefix)
        rel = unquote(request.url.path[len(prefix) :])
        target = (remote_root / rel).resolve()
        if target.is_relative_to(remote_root.resolve()) and target.is_file():
            return httpx.Response(200, content=target.read_bytes())
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    azure_files_catalog_client.invalidate()
    catalog_grid_service.invalidate()

    api_client = TestClient(app)
    cat_resp = api_client.get("/api/v1/scientific/catalog")
    assert cat_resp.status_code == 200
    assert cat_resp.json()["ready_count"] == 1

    assert GEOSCFProvider().list_available_times() == ["2026-12-02T10:30:00Z"]

    opened = catalog_grid_service.open_as_xarray_dataset("2026-12-02T10:30:00Z", ["PM25_RH35", "CO"])
    assert opened is not None
    ds, _ = opened
    assert float(np.nanmean(ds["PM25_RH35"].values)) == pytest.approx(25.0, rel=1e-4)
    # CO exported as ppmv (0.2) and restored to mol mol-1 (2.0e-7)
    assert float(np.nanmean(ds["CO"].values)) == pytest.approx(2.0e-7, rel=1e-4)

    # Publish a newer granule on Azure Files while old index.json is still within TTL
    dt_2 = datetime(2026, 12, 2, 11, 30, tzinfo=timezone.utc)
    nc_2 = staging_nc / f"GEOS.cf.ana.{provenance.PRODUCT}.{dt_2.strftime('%Y%m%d_%H%Mz')}.R0.nc4"
    _build_full_grid_netcdf(nc_2, dt_2, co_mol_per_mol=3.0e-7)
    provenance.write_receipt(
        nc_2,
        f"{provenance.NCCS_PREFIX}Y{dt_2.strftime('%Y')}/M{dt_2.strftime('%m')}/D{dt_2.strftime('%d')}/{nc_2.name}",
    )
    export_catalog([staging_nc], remote_root, scientific_only=True)

    # Before Refresh NASA, TTL keeps 1 snapshot
    assert GEOSCFProvider().list_available_times() == ["2026-12-02T10:30:00Z"]

    # Refresh NASA in catalog_readonly invalidates index.json TTL cache immediately
    sync_resp = api_client.post(
        "/api/v1/datasets/geos-cf-v2-aqc/sync",
        json={"scientificOnly": True, "background": True},
    )
    assert sync_resp.status_code == 200
    sync_data = sync_resp.json()
    assert sync_data["syncMode"] == "catalog_readonly"
    assert sync_data["latestTimestampUtc"] == "2026-12-02T11:30:00Z"
    assert sync_data["availableTimes"] == [
        "2026-12-02T10:30:00Z",
        "2026-12-02T11:30:00Z",
    ]
    assert ScientificCatalog().read().ready_count == 2

    azure_files_catalog_client.invalidate()
    catalog_grid_service.invalidate()

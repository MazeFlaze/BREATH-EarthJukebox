"""Tests for Unified NASA Auto-Sync Service, Sync API Endpoints, and Storage Unification."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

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
    from backend.src.services.nasa_sync_service import NasaAutoSyncService, latest_midpoint_utc
    from backend.src.utils.storage import get_portable_storage_path, resolve_asset_path
except ImportError:
    from src.core.config import settings
    from src.main import app
    from src.providers import geos_cf_provenance as provenance
    from src.providers.geos_cf import GEOSCFProvider
    from src.services.nasa_sync_service import NasaAutoSyncService, latest_midpoint_utc
    from src.utils.storage import get_portable_storage_path, resolve_asset_path

client = TestClient(app)


def _build_full_grid_netcdf_bytes(scratch_dir: Path, dt: datetime, fill_value: float = 12.5) -> bytes:
    scratch_dir.mkdir(parents=True, exist_ok=True)
    values = np.full((1, 721, 1440), np.float32(fill_value), dtype=np.float32)
    ts64 = np.datetime64(dt.strftime("%Y-%m-%dT%H:%M:%S"))
    ds = xr.Dataset(
        {
            key: (
                ("time", "lat", "lon"),
                values,
                {"units": "ug m-3" if key.startswith("PM") else "mol mol-1"},
            )
            for key in provenance.VARIABLES
        },
        coords={
            "time": [ts64],
            "lat": np.arange(-90.0, 90.25, 0.25),
            "lon": np.arange(-180.0, 180.0, 0.25),
        },
        attrs={"institution": "NASA GMAO", "VersionID": "v2"},
    )
    scratch = scratch_dir / f"payload-{dt.strftime('%Y%m%d_%H%M')}.nc4"
    ds.to_netcdf(scratch, engine="netcdf4")
    payload = scratch.read_bytes()
    scratch.unlink()
    return payload


def test_storage_resolves_archive_before_raw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive_dir = tmp_path / "nasa-archive"
    raw_dir = tmp_path / "raw"
    archive_dir.mkdir()
    raw_dir.mkdir()
    monkeypatch.setattr(settings, "NASA_ARCHIVE_ROOT", archive_dir)
    monkeypatch.setattr(settings, "DATA_STORAGE_ROOT", raw_dir)

    fn = "GEOS.cf.ana.aqc_tavg_1hr_glo_L1440x721_slv.20261114_0330z.R0.nc4"
    arch_file = archive_dir / fn
    raw_file = raw_dir / fn
    arch_file.write_bytes(b"archive-bytes")
    raw_file.write_bytes(b"raw-bytes")

    resolved = resolve_asset_path(f"data/raw/{fn}", fn)
    assert resolved == arch_file
    assert get_portable_storage_path(arch_file) == f"data/nasa-archive/{fn}"
    assert get_portable_storage_path(raw_file) == f"data/raw/{fn}"


def test_nasa_auto_sync_service_probing_download_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive_dir = tmp_path / "archive"
    raw_dir = tmp_path / "raw"
    catalog_dir = tmp_path / "catalog"
    scratch_dir = tmp_path / "scratch"
    archive_dir.mkdir()
    raw_dir.mkdir()

    monkeypatch.setattr(settings, "NASA_ARCHIVE_ROOT", archive_dir)
    monkeypatch.setattr(settings, "DATA_STORAGE_ROOT", raw_dir)
    monkeypatch.setattr(settings, "GEOS_CF_CATALOG_ROOT", catalog_dir)
    monkeypatch.setattr(settings, "NASA_SYNC_MODE", "local_write")

    end_utc = datetime(2026, 11, 15, 0, 30, tzinfo=timezone.utc)
    dt_1 = end_utc - timedelta(hours=1)  # 2026-11-14T23:30:00Z
    dt_2 = end_utc - timedelta(hours=4)  # 2026-11-14T20:30:00Z (step_hours=3 from dt_1)

    payloads = {
        dt_1.strftime("%Y%m%d_%H%Mz"): _build_full_grid_netcdf_bytes(scratch_dir, dt_1, fill_value=18.0),
        dt_2.strftime("%Y%m%d_%H%Mz"): _build_full_grid_netcdf_bytes(scratch_dir, dt_2, fill_value=24.0),
    }

    from importlib import import_module
    provider_module = import_module(GEOSCFProvider.__module__)
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for token, data in payloads.items():
            if token in url:
                return httpx.Response(200, content=data, headers={"Content-Length": str(len(data))})
        return httpx.Response(404)

    monkeypatch.setattr(
        provider_module.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setattr(provider_module.time, "sleep", lambda *_: None)

    service = NasaAutoSyncService()
    status = service.trigger_sync(
        latest_hours=2,
        step_hours=3,
        max_probe_hours=6,
        scientific_only=True,
        background=False,
        end_utc=end_utc,
    )

    assert status.state == "completed"
    assert status.progressCompleted == 2
    assert status.progressTotal == 2
    assert status.ingestedCount == 2
    assert status.skippedCount == 0
    assert status.lastError is None
    assert status.lastSyncedAt is not None
    assert "2026-11-14T20:30:00Z" in status.availableTimes
    assert "2026-11-14T23:30:00Z" in status.availableTimes
    assert status.latestTimestampUtc == "2026-11-14T23:30:00Z"
    assert (catalog_dir / "index.json").exists()

    # Second run reuses cached receipted granules
    status_cached = service.trigger_sync(
        latest_hours=2,
        step_hours=3,
        max_probe_hours=6,
        scientific_only=True,
        background=False,
        end_utc=end_utc,
    )
    assert status_cached.state == "completed"
    assert status_cached.ingestedCount == 0
    assert status_cached.skippedCount == 2


def test_sync_api_endpoints_and_error_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    status_resp = client.get("/api/v1/datasets/geos-cf-v2-aqc/sync/status")
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    assert status_data["datasetId"] == "geos-cf-v2-aqc"
    assert status_data["state"] in {"idle", "probing", "downloading", "indexing", "completed", "error"}
    assert isinstance(status_data["availableTimes"], list)

    # Unknown dataset returns 404
    assert client.get("/api/v1/datasets/unknown-ds/sync/status").status_code == 404
    assert client.post("/api/v1/datasets/unknown-ds/sync", json={"background": False}).status_code == 404

    # Verify NaT and out-of-range coordinate guards return 422 instead of 500
    nat_resp = client.get(
        "/api/v1/jukebox/temporal",
        params={"lat": 21.0, "lon": 105.8, "start": "", "end": "2026-11-13T01:30:00Z"},
    )
    assert nat_resp.status_code == 422

    bad_lon_resp = client.post(
        "/api/v1/jukebox/region",
        json={
            "datasetId": "geos-cf-v2-aqc",
            "timestamp": "2026-11-13T01:30:00Z",
            "variable": "PM25_RH35",
            "center": {"lat": 21.0, "lon": 500.0},
        },
    )
    assert bad_lon_resp.status_code == 422


def test_catalog_readonly_sync_refreshes_without_network_or_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from importlib import import_module

    try:
        from backend.src.services.catalog_grid_service import catalog_grid_service
        from backend.src.services.geos_cf_catalog_service import export_catalog
    except ImportError:
        from src.services.catalog_grid_service import catalog_grid_service
        from src.services.geos_cf_catalog_service import export_catalog

    empty_archive = tmp_path / "empty_archive"
    empty_raw = tmp_path / "empty_raw"
    staging_dir = tmp_path / "staging"
    catalog_dir = tmp_path / "catalog"
    empty_archive.mkdir()
    empty_raw.mkdir()

    dt = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)
    nc_path = staging_dir / f"GEOS.cf.ana.{provenance.PRODUCT}.{dt.strftime('%Y%m%d_%H%Mz')}.R0.nc4"
    nc_path.parent.mkdir(parents=True, exist_ok=True)
    nc_path.write_bytes(_build_full_grid_netcdf_bytes(tmp_path / "scratch", dt, fill_value=15.0))
    provenance.write_receipt(
        nc_path,
        f"{provenance.NCCS_PREFIX}Y{dt.strftime('%Y')}/M{dt.strftime('%m')}/D{dt.strftime('%d')}/{nc_path.name}",
    )
    export_catalog([staging_dir], catalog_dir, scientific_only=True)

    monkeypatch.setattr(settings, "NASA_ARCHIVE_ROOT", empty_archive)
    monkeypatch.setattr(settings, "DATA_STORAGE_ROOT", empty_raw)
    monkeypatch.setattr(settings, "GEOS_CF_CATALOG_ROOT", catalog_dir)
    monkeypatch.setattr(settings, "NASA_SYNC_MODE", "catalog_readonly")
    catalog_grid_service.invalidate()

    provider_module = import_module(GEOSCFProvider.__module__)
    monkeypatch.setattr(
        provider_module.httpx,
        "Client",
        MagicMock(side_effect=AssertionError("catalog_readonly must not make HTTP calls")),
    )

    resp = client.post("/api/v1/datasets/geos-cf-v2-aqc/sync", json={"scientificOnly": True, "background": True})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["syncMode"] == "catalog_readonly"
    assert payload["state"] == "completed"
    assert payload["latestTimestampUtc"] == "2026-12-01T06:30:00Z"
    assert payload["availableTimes"] == ["2026-12-01T06:30:00Z"]
    assert payload["catalogGeneratedAt"] is not None
    assert not list(empty_archive.iterdir())
    assert not list(empty_raw.iterdir())
    catalog_grid_service.invalidate()


def test_fetch_granule_404_fails_fast_without_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib import import_module

    provider_module = import_module(GEOSCFProvider.__module__)
    real_client = httpx.Client
    attempts = 0
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(404)

    monkeypatch.setattr(
        provider_module.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setattr(provider_module.time, "sleep", lambda sec: slept.append(sec))

    provider = GEOSCFProvider(raw_storage_dir=tmp_path, max_retries=3)
    with pytest.raises(FileNotFoundError):
        provider.fetch_granule("2026-12-01T00:30:00Z")

    assert attempts == 1
    assert slept == []


def test_get_status_while_active_skips_disk_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        from backend.src.services.catalog_grid_service import catalog_grid_service
    except ImportError:
        from src.services.catalog_grid_service import catalog_grid_service

    monkeypatch.setattr(settings, "NASA_SYNC_MODE", "local_write")
    service = NasaAutoSyncService()
    service._state = "downloading"
    service._progress_completed = 5
    service._progress_total = 8
    service._latest_timestamp_utc = "2026-12-01T08:30:00Z"
    service._cached_available_times = ["2026-12-01T05:30:00Z", "2026-12-01T08:30:00Z"]
    service._cached_catalog_generated_at = "2026-12-01T09:00:00Z"

    monkeypatch.setattr(
        GEOSCFProvider,
        "list_available_times",
        MagicMock(side_effect=AssertionError("get_status must not scan disk while active")),
    )
    monkeypatch.setattr(
        catalog_grid_service,
        "get_catalog_meta",
        MagicMock(side_effect=AssertionError("get_status must not read catalog meta while active")),
    )

    for active_state in ("probing", "downloading", "indexing"):
        service._state = active_state
        status = service.get_status()
        assert status.state == active_state
        assert status.progressCompleted == 5
        assert status.progressTotal == 8
        assert status.latestTimestampUtc == "2026-12-01T08:30:00Z"
        assert status.availableTimes == ["2026-12-01T05:30:00Z", "2026-12-01T08:30:00Z"]
        assert status.catalogGeneratedAt == "2026-12-01T09:00:00Z"
        assert status.syncMode == "local_write"

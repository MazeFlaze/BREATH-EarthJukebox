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

"""Tests for GET /api/v1/datasets/{dataset_id}/raster quantized binary endpoint."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest
import xarray as xr
from fastapi.testclient import TestClient

try:
    from backend.src.core.config import settings
    from backend.src.main import app
    from backend.src.providers import geos_cf_provenance as provenance
    from backend.src.services.catalog_grid_service import catalog_grid_service
    from backend.src.services.geos_cf_catalog_service import export_catalog
except ImportError:
    from src.core.config import settings
    from src.main import app
    from src.providers import geos_cf_provenance as provenance
    from src.services.catalog_grid_service import catalog_grid_service
    from src.services.geos_cf_catalog_service import export_catalog

client = TestClient(app)


def _write_test_netcdf(path: Path, dt: datetime) -> None:
    lats = np.arange(-90.0, 90.25, 0.25, dtype=np.float64)
    lons = np.arange(-180.0, 180.0, 0.25, dtype=np.float64)
    shape = (1, len(lats), len(lons))

    # PM25_RH35: 75.0 ug/m3 everywhere except (0, 0) south-first -> NaN, top row after north flip
    pm25 = np.full(shape, np.float32(75.0), dtype=np.float32)
    pm25[0, -1, 0] = np.nan  # south-first last row (lat=+90) -> row 0 after north-first flip

    # CO: 325 ppbv -> 3.25e-7 mol/mol (0.325 ppmv in catalog). (325 - 50) / (600 - 50) = 0.5 -> round(0.5 * 254) = 127
    co = np.full(shape, np.float32(3.25e-7), dtype=np.float32)

    arrays = {
        "PM25_RH35": (pm25, "ug m-3"),
        "PM10_RH35": (np.full(shape, np.float32(100.0), dtype=np.float32), "ug m-3"),
        "CO": (co, "mol mol-1"),
        "NO2": (np.full(shape, np.float32(22.5e-9), dtype=np.float32), "mol mol-1"),
        "O3": (np.full(shape, np.float32(30.0e-9), dtype=np.float32), "mol mol-1"),
        "SO2": (np.full(shape, np.float32(12.5e-9), dtype=np.float32), "mol mol-1"),
    }
    ts64 = np.datetime64(dt.strftime("%Y-%m-%dT%H:%M:%S"))
    ds = xr.Dataset(
        {name: (("time", "lat", "lon"), val, {"units": unit}) for name, (val, unit) in arrays.items()},
        coords={"time": [ts64], "lat": lats, "lon": lons},
        attrs={"institution": "NASA GMAO", "VersionID": "v2"},
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.to_netcdf(path, engine="netcdf4")


def test_raster_endpoint_quantization_co_units_etag_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staging_dir = tmp_path / "staging"
    catalog_dir = tmp_path / "catalog"
    dt = datetime(2026, 12, 3, 5, 30, tzinfo=timezone.utc)
    nc_path = staging_dir / f"GEOS.cf.ana.{provenance.PRODUCT}.{dt.strftime('%Y%m%d_%H%Mz')}.R0.nc4"
    _write_test_netcdf(nc_path, dt)
    provenance.write_receipt(
        nc_path,
        f"{provenance.NCCS_PREFIX}Y{dt.strftime('%Y')}/M{dt.strftime('%m')}/D{dt.strftime('%d')}/{nc_path.name}",
    )
    export_catalog([staging_dir], catalog_dir, scientific_only=True)

    monkeypatch.setattr(settings, "GEOS_CF_CATALOG_ROOT", catalog_dir)
    catalog_grid_service.invalidate()

    # 1. PM25_RH35 at default stride=2 -> 720x361 north-first, NaN mapped to 255, 75.0 -> round(0.5*254) = 127
    resp = client.get(
        "/api/v1/datasets/geos-cf-v2-aqc/raster",
        params={"variable": "PM25_RH35", "timestamp": "2026-12-03T05:30:00Z"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/octet-stream"
    assert resp.headers["x-grid-width"] == "720"
    assert resp.headers["x-grid-height"] == "361"
    assert resp.headers["x-source-timestamp"] == "2026-12-03T05:30:00Z"
    assert len(resp.headers["x-source-sha256"]) == 64
    assert resp.headers["x-variable"] == "PM25_RH35"
    assert resp.headers["x-stride"] == "2"
    assert resp.headers["cache-control"] == "public, max-age=3600"
    etag = resp.headers["etag"]

    grid = np.frombuffer(resp.content, dtype=np.uint8).reshape(361, 720)
    assert grid[0, 0] == 255
    assert grid[100, 100] == 127

    # 2. If-None-Match -> 304 Not Modified
    not_mod = client.get(
        "/api/v1/datasets/geos-cf-v2-aqc/raster",
        params={"variable": "PM25_RH35", "timestamp": "2026-12-03T05:30:00Z"},
        headers={"If-None-Match": etag},
    )
    assert not_mod.status_code == 304

    # 3. CO unit scaling (ppmv * 1000 -> ppbv against [50, 600]) with stride=4 -> 360x181
    co_resp = client.get(
        "/api/v1/datasets/geos-cf-v2-aqc/raster",
        params={"variable": "CO", "timestamp": "2026-12-03T05:30:00Z", "stride": 4},
    )
    assert co_resp.status_code == 200
    assert co_resp.headers["x-grid-width"] == "360"
    assert co_resp.headers["x-grid-height"] == "181"
    co_grid = np.frombuffer(co_resp.content, dtype=np.uint8).reshape(181, 360)
    assert co_grid[50, 50] == 127

    # 4. Scientific & validation guards
    aod_resp = client.get(
        "/api/v1/datasets/geos-cf-v2-aqc/raster",
        params={"variable": "AOD", "timestamp": "2026-12-03T05:30:00Z"},
    )
    assert aod_resp.status_code == 422

    bad_stride = client.get(
        "/api/v1/datasets/geos-cf-v2-aqc/raster",
        params={"variable": "PM25_RH35", "timestamp": "2026-12-03T05:30:00Z", "stride": 8},
    )
    assert bad_stride.status_code == 422

    missing_ts = client.get(
        "/api/v1/datasets/geos-cf-v2-aqc/raster",
        params={"variable": "PM25_RH35", "timestamp": "2026-11-01T00:30:00Z"},
    )
    assert missing_ts.status_code == 404

    unknown_ds = client.get(
        "/api/v1/datasets/unknown-ds/raster",
        params={"variable": "PM25_RH35", "timestamp": "2026-12-03T05:30:00Z"},
    )
    assert unknown_ds.status_code == 404

    catalog_grid_service.invalidate()

"""Tests for CatalogGridService and catalog-backed Jukebox/Availability APIs (zero local .nc4 simulation)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest
import xarray as xr
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

try:
    from backend.src.core.cache import app_cache
    from backend.src.core.config import settings
    from backend.src.core.database import Base, get_db
    from backend.src.main import app
    from backend.src.processors.netcdf_processor import NetCDFProcessor
    from backend.src.processors.observation_normalizer import ObservationNormalizer
    from backend.src.providers import geos_cf_provenance as provenance
    from backend.src.services.catalog_grid_service import catalog_grid_service
    from backend.src.services.geos_cf_catalog_service import export_catalog
except ImportError:
    from src.core.cache import app_cache
    from src.core.config import settings
    from src.core.database import Base, get_db
    from src.main import app
    from src.processors.netcdf_processor import NetCDFProcessor
    from src.processors.observation_normalizer import ObservationNormalizer
    from src.providers import geos_cf_provenance as provenance
    from src.services.catalog_grid_service import catalog_grid_service
    from src.services.geos_cf_catalog_service import export_catalog


def _build_varied_grid_netcdf(path: Path, dt: datetime, offset: float = 0.0) -> None:
    lats = np.arange(-90.0, 90.25, 0.25, dtype=np.float64)
    lons = np.arange(-180.0, 180.0, 0.25, dtype=np.float64)
    lat2d, lon2d = np.meshgrid(lats, lons, indexing="ij")
    base = 10.0 + offset + 5.0 * np.cos(np.deg2rad(lat2d)) + 3.0 * np.sin(np.deg2rad(lon2d))
    base = base.astype(np.float32)
    base[0, 0] = np.nan

    var_scales = {
        "PM25_RH35": (2.5, "ug m-3"),
        "PM10_RH35": (4.0, "ug m-3"),
        "CO": (2.0e-8, "mol mol-1"),   # ~200-400 ppbv -> 0.2-0.4 ppmv
        "NO2": (1.0e-9, "mol mol-1"),  # ~10-20 ppbv
        "O3": (2.5e-9, "mol mol-1"),   # ~25-45 ppbv
        "SO2": (5.0e-10, "mol mol-1"), # ~5-10 ppbv
    }
    ts64 = np.datetime64(dt.strftime("%Y-%m-%dT%H:%M:%S"))
    ds = xr.Dataset(
        {
            name: (
                ("time", "lat", "lon"),
                (base * np.float32(scale))[np.newaxis, :, :],
                {"units": unit},
            )
            for name, (scale, unit) in var_scales.items()
        },
        coords={"time": [ts64], "lat": lats, "lon": lons},
        attrs={"institution": "NASA GMAO", "VersionID": "v2"},
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.to_netcdf(path, engine="netcdf4")


def test_catalog_grid_service_numeric_parity_and_production_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staging_dir = tmp_path / "staging"
    empty_raw = tmp_path / "empty_raw"
    empty_archive = tmp_path / "empty_archive"
    catalog_dir = tmp_path / "catalog"
    empty_raw.mkdir()
    empty_archive.mkdir()

    dt_1 = datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc)
    dt_2 = datetime(2026, 12, 1, 3, 30, tzinfo=timezone.utc)
    nc_1 = staging_dir / f"GEOS.cf.ana.{provenance.PRODUCT}.{dt_1.strftime('%Y%m%d_%H%Mz')}.R0.nc4"
    nc_2 = staging_dir / f"GEOS.cf.ana.{provenance.PRODUCT}.{dt_2.strftime('%Y%m%d_%H%Mz')}.R0.nc4"
    _build_varied_grid_netcdf(nc_1, dt_1, offset=0.0)
    _build_varied_grid_netcdf(nc_2, dt_2, offset=3.0)
    for nc_path, dt in ((nc_1, dt_1), (nc_2, dt_2)):
        provenance.write_receipt(
            nc_path,
            f"{provenance.NCCS_PREFIX}Y{dt.strftime('%Y')}/M{dt.strftime('%m')}/D{dt.strftime('%d')}/{nc_path.name}",
        )

    # Capture ground-truth NetCDF summary & point values across all 6 variables before deleting .nc4 files
    truth_bbox: dict[str, dict] = {}
    truth_point: dict[str, dict] = {}
    with NetCDFProcessor.open_dataset(nc_1) as ds_nc:
        for var in ("PM25_RH35", "PM10_RH35", "CO", "NO2", "O3", "SO2"):
            truth_bbox[var] = NetCDFProcessor.extract_bbox_summary(
                ds_nc, var, lat_min=18.0, lat_max=23.0, lon_min=103.0, lon_max=108.0, timestamp=dt_1
            )
            truth_point[var] = NetCDFProcessor.extract_point_value(
                ds_nc, var, lat=21.03, lon=105.85, timestamp=dt_1
            )

    exported = export_catalog([staging_dir], catalog_dir, scientific_only=True)
    assert exported.ready_count == 2

    # Remove all .nc4 files completely to simulate Azure Container Apps production (catalog mount only)
    for p in staging_dir.rglob("*"):
        if p.is_file():
            p.unlink()

    monkeypatch.setattr(settings, "DATA_STORAGE_ROOT", empty_raw)
    monkeypatch.setattr(settings, "NASA_ARCHIVE_ROOT", empty_archive)
    monkeypatch.setattr(settings, "GEOS_CF_CATALOG_ROOT", catalog_dir)
    monkeypatch.setattr(settings, "NASA_SYNC_MODE", "catalog_readonly")
    catalog_grid_service.invalidate()
    app_cache.invalidate_dataset("geos-cf-v2-aqc")

    # Verify exact physical unit + spatial grid parity for all 6 variables
    ds_res = catalog_grid_service.open_as_xarray_dataset(
        "2026-12-01T00:30:00Z",
        ["PM25_RH35", "PM10_RH35", "CO", "NO2", "O3", "SO2"],
    )
    assert ds_res is not None
    ds_cat, _ = ds_res
    with ds_cat:
        for var in ("PM25_RH35", "PM10_RH35", "CO", "NO2", "O3", "SO2"):
            cat_bbox = NetCDFProcessor.extract_bbox_summary(
                ds_cat, var, lat_min=18.0, lat_max=23.0, lon_min=103.0, lon_max=108.0, timestamp=dt_1
            )
            cat_pt = NetCDFProcessor.extract_point_value(
                ds_cat, var, lat=21.03, lon=105.85, timestamp=dt_1
            )
            assert cat_bbox["raw_unit"] == truth_bbox[var]["raw_unit"]
            assert cat_bbox["valid_count"] == truth_bbox[var]["valid_count"]
            assert cat_bbox["mean"] == pytest.approx(truth_bbox[var]["mean"], rel=1e-4)
            assert cat_bbox["p90"] == pytest.approx(truth_bbox[var]["p90"], rel=1e-4)
            assert cat_pt["value"] == pytest.approx(truth_point[var]["value"], rel=1e-4)

            # Verify display conversion parity (especially CO ppmv -> mol mol-1 -> ppbv)
            disp_truth = ObservationNormalizer.to_display_unit(var, truth_point[var]["value"], raw_unit=truth_point[var]["unit"])
            disp_cat = ObservationNormalizer.to_display_unit(var, cat_pt["value"], raw_unit=cat_pt["unit"])
            assert disp_cat.display_unit == disp_truth.display_unit
            assert disp_cat.display_value == pytest.approx(disp_truth.display_value, rel=1e-4)

    # Isolated clean SQLite DB with zero pre-existing samples/assets
    engine = create_engine(f"sqlite:///{(tmp_path / 'isolated.db').as_posix()}", connect_args={"check_same_thread": False})
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)

        avail = client.get("/api/v1/datasets/geos-cf-v2-aqc/availability")
        assert avail.status_code == 200
        avail_data = avail.json()
        assert avail_data["totalGranules"] == 2
        assert avail_data["availableTimes"] == ["2026-12-01T00:30:00Z", "2026-12-01T03:30:00Z"]
        assert avail_data["timeRange"] == {"start": "2026-12-01T00:30:00Z", "end": "2026-12-01T03:30:00Z"}

        # Region Jukebox with bounds + polygons + diurnal series
        region_resp = client.post(
            "/api/v1/jukebox/region",
            json={
                "datasetId": "geos-cf-v2-aqc",
                "timestamp": "2026-12-01T00:30:00Z",
                "variable": "CO",
                "bounds": {"latMin": 18.0, "latMax": 23.0, "lonMin": 103.0, "lonMax": 108.0},
                "includeSeries": True,
                "seriesStepHours": 3,
            },
        )
        assert region_resp.status_code == 200
        region_data = region_resp.json()
        assert region_data["isMock"] is False
        assert region_data["displayUnit"] == "ppbv"
        expected_co_mean_ppbv = truth_bbox["CO"]["mean"] * 1e9
        assert region_data["summary"]["displayMean"] == pytest.approx(expected_co_mean_ppbv, rel=1e-4)
        assert region_data["seriesTimestamps"] == ["2026-12-01T00:30:00Z", "2026-12-01T03:30:00Z"]
        assert len(region_data["series"]) == 2

        # Spatial Jukebox hits mounted catalog on present hour and returns 404 without NASA download on absent hour
        spatial_resp = client.post(
            "/api/v1/jukebox/spatial",
            json={
                "datasetId": "geos-cf-v2-aqc",
                "timestamp": "2026-12-01T00:30:00Z",
                "variable": "PM25_RH35",
                "locations": [{"id": "hanoi", "lat": 21.03, "lon": 105.85}],
            },
        )
        assert spatial_resp.status_code == 200
        assert spatial_resp.json()["points"][0]["value"] == pytest.approx(truth_point["PM25_RH35"]["value"], rel=1e-4)

        missing_spatial = client.post(
            "/api/v1/jukebox/spatial",
            json={
                "datasetId": "geos-cf-v2-aqc",
                "timestamp": "2026-12-01T12:30:00Z",
                "variable": "PM25_RH35",
                "locations": [{"id": "hanoi", "lat": 21.03, "lon": 105.85}],
            },
        )
        assert missing_spatial.status_code == 404

        # Temporal Jukebox reads across catalog timestamps
        temporal_resp = client.get(
            "/api/v1/jukebox/temporal",
            params={
                "dataset_id": "geos-cf-v2-aqc",
                "lat": 21.03,
                "lon": 105.85,
                "variable": "NO2",
                "start": "2026-12-01T00:30:00Z",
                "end": "2026-12-01T03:30:00Z",
                "interval": "3h",
                "offline_only": "true",
            },
        )
        assert temporal_resp.status_code == 200
        pts = temporal_resp.json()["points"]
        assert len(pts) == 2
        assert pts[0]["quality"] == "valid"
        assert pts[1]["quality"] == "valid"
        assert pts[0]["value"] == pytest.approx(truth_point["NO2"]["value"], rel=1e-4)
    finally:
        app.dependency_overrides.clear()
        catalog_grid_service.invalidate()
        app_cache.invalidate_dataset("geos-cf-v2-aqc")

"""Read-only adapter exposing verified GEOS-CF native catalog grids to Jukebox/availability services."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import xarray as xr
from fastapi import HTTPException

from ..api.schemas.geos_cf_catalog_schema import CatalogEntry, GeosCfCatalog
from ..core.config import settings
from .azure_files_catalog_client import azure_files_catalog_client
from .scientific_catalog_service import ScientificCatalog

__all__ = ["CatalogGridService", "catalog_grid_service"]

# Maps API uppercase variable names to (catalog pollutant key, inverse scale to native NetCDF unit, native NetCDF unit).
# NOTE: native-co.f32 stores ppmv (1e6), whereas native-no2/o3/so2.f32 store ppbv (1e9).
_VAR_TO_POLLUTANT: Dict[str, Tuple[str, float, str]] = {
    "PM25_RH35": ("pm25_rh35", 1.0, "ug m-3"),
    "PM10_RH35": ("pm10_rh35", 1.0, "ug m-3"),
    "CO": ("co", 1e-6, "mol mol-1"),
    "NO2": ("no2", 1e-9, "mol mol-1"),
    "O3": ("o3", 1e-9, "mol mol-1"),
    "SO2": ("so2", 1e-9, "mol mol-1"),
}


def _normalize_utc_iso(raw: str | datetime | None) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class CatalogGridService:
    """
    Provides SHA-256-verified, read-only access to exported GEOS-CF v2 native float32
    catalog artifacts (`GEOS_CF_CATALOG_ROOT`) without performing network calls or disk writes.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cached_key: Optional[Tuple[str, int, int]] = None
        self._cached_catalog: Optional[GeosCfCatalog] = None

    @staticmethod
    def _catalog_root() -> Path:
        return Path(settings.GEOS_CF_CATALOG_ROOT).resolve()

    def invalidate(self) -> None:
        """Clears cached index.json snapshots so the next read re-validates from disk or Azure Files."""
        azure_files_catalog_client.invalidate()
        with self._lock:
            self._cached_key = None
            self._cached_catalog = None

    def read_catalog_safe(self) -> Optional[GeosCfCatalog]:
        """Reads and validates index.json from GEOS_CF_CATALOG_ROOT or Azure Files, returning None if absent/invalid."""
        root = self._catalog_root()
        index_path = root / "index.json"
        try:
            stat = index_path.stat()
        except OSError:
            if not azure_files_catalog_client.is_configured():
                with self._lock:
                    self._cached_key = None
                    self._cached_catalog = None
                return None
            try:
                return ScientificCatalog(root).read()
            except (HTTPException, FileNotFoundError, ValueError, OSError):
                return None

        cache_key = (str(root), stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if self._cached_key == cache_key and self._cached_catalog is not None:
                return self._cached_catalog

        try:
            catalog = ScientificCatalog(root).read()
        except (HTTPException, FileNotFoundError, ValueError, OSError):
            return None

        with self._lock:
            self._cached_key = cache_key
            self._cached_catalog = catalog
        return catalog

    def list_ready_timestamps(self) -> List[str]:
        """Returns sorted unique UTC ISO timestamps for all ready verified catalog entries."""
        catalog = self.read_catalog_safe()
        if catalog is None:
            return []
        times: set[str] = set()
        for entry in catalog.entries:
            if entry.status != "ready" or not entry.timestamp_utc:
                continue
            normalized = _normalize_utc_iso(entry.timestamp_utc)
            if normalized:
                times.add(normalized)
        return sorted(times)

    def get_catalog_meta(self) -> Dict[str, Any]:
        """Returns summary metadata about the currently mounted verified catalog."""
        catalog = self.read_catalog_safe()
        if catalog is None:
            return {
                "generated_at": None,
                "ready_count": 0,
                "available_times": [],
                "latest_timestamp_utc": None,
            }
        times = self.list_ready_timestamps()
        return {
            "generated_at": catalog.generated_at,
            "ready_count": catalog.ready_count,
            "available_times": times,
            "latest_timestamp_utc": times[-1] if times else None,
        }

    def find_ready_entry(self, timestamp_utc: str | datetime) -> Optional[CatalogEntry]:
        """Finds a verified ready CatalogEntry matching the requested UTC timestamp."""
        target_iso = _normalize_utc_iso(timestamp_utc)
        if not target_iso:
            return None
        catalog = self.read_catalog_safe()
        if catalog is None:
            return None
        for entry in catalog.entries:
            if entry.status != "ready" or not entry.timestamp_utc:
                continue
            if _normalize_utc_iso(entry.timestamp_utc) == target_iso:
                return entry
        return None

    def open_as_xarray_dataset(
        self,
        timestamp_utc: str | datetime,
        variables: Sequence[str],
    ) -> Optional[Tuple[xr.Dataset, CatalogEntry]]:
        """
        Reconstructs an xarray.Dataset matching GEOS-CF NetCDF4 layout and native physical units
        from verified `native-{pollutant}.f32` files via ScientificCatalog.field().
        """
        entry = self.find_ready_entry(timestamp_utc)
        if entry is None:
            return None

        root = self._catalog_root()
        sc = ScientificCatalog(root)
        data_vars: Dict[str, Tuple[Tuple[str, str, str], np.ndarray, Dict[str, str]]] = {}
        manifest_ref = None

        for var_name in variables:
            mapping = _VAR_TO_POLLUTANT.get(var_name)
            if mapping is None:
                continue
            pollutant_key, scale_to_raw, raw_unit = mapping
            try:
                manifest, values_north_first = sc.field(entry, pollutant_key)
            except HTTPException:
                return None

            manifest_ref = manifest
            south_first = values_north_first[::-1, :]
            raw_array = np.asarray(south_first, dtype=np.float64) * scale_to_raw
            data_vars[var_name] = (
                ("time", "lat", "lon"),
                raw_array[np.newaxis, :, :],
                {"units": raw_unit},
            )

        if manifest_ref is None:
            return None

        ts_iso = _normalize_utc_iso(entry.timestamp_utc) or str(entry.timestamp_utc)
        ts_naive = np.datetime64(ts_iso.rstrip("Z"))
        lats = np.linspace(-90.0, 90.0, manifest_ref.rows, dtype=np.float64)
        lons = -180.0 + np.arange(manifest_ref.cols, dtype=np.float64) * (360.0 / manifest_ref.cols)

        ds = xr.Dataset(
            data_vars,
            coords={
                "time": [ts_naive],
                "lat": lats,
                "lon": lons,
            },
            attrs={
                "institution": "NASA GMAO",
                "VersionID": "v2",
                "source_sha256": entry.id,
                "source_url": entry.source_url or "",
            },
        )
        return ds, entry


catalog_grid_service = CatalogGridService()

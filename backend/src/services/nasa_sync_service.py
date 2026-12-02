"""Unified NASA GEOS-CF v2 Live Auto-Sync Service (Backward Probe + Incremental Ingest + Catalog Export)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import threading
from typing import List, Literal, Optional, Union

import httpx
from fastapi import HTTPException

from ..api.schemas.dataset_metadata_schema import DatasetSyncStatus
from ..core.cache import app_cache
from ..core.config import settings
from ..core.database import SessionLocal
from ..providers import geos_cf as geos_cf_module
from ..providers.geos_cf import GEOSCFProvider
from ..providers.geos_cf_provenance import checksum_file, inspect_asset, receipt_path, valid_receipt
from ..utils.logger import logger
from .catalog_grid_service import catalog_grid_service
from .geos_cf_catalog_service import export_catalog
from .ingestion_service import IngestionService


def latest_midpoint_utc(reference_now: Optional[datetime] = None) -> datetime:
    """Return the latest :30Z UTC hourly midpoint timestamp <= reference_now."""
    now = reference_now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    shifted = now - timedelta(minutes=30)
    floored = shifted.replace(minute=0, second=0, microsecond=0)
    return floored + timedelta(minutes=30)


def _parse_utc_datetime(raw: Union[str, datetime, None]) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
    normalized = str(raw).strip()
    if not normalized:
        return None
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class NasaAutoSyncService:
    """
    Coordinates live backward-probing discovery, incremental NetCDF-4 download,
    database preset materialization, scientific catalog export, and cache invalidation.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._state: str = "idle"
        self._progress_completed: int = 0
        self._progress_total: int = 0
        self._latest_timestamp_utc: Optional[str] = None
        self._last_synced_at: Optional[str] = None
        self._last_error: Optional[str] = None
        self._ingested_count: int = 0
        self._skipped_count: int = 0
        self._cached_available_times: List[str] = []
        self._cached_catalog_generated_at: Optional[str] = None

    def _validate_dataset_id(self, dataset_id: str) -> None:
        if dataset_id != GEOSCFProvider.DATASET_ID:
            raise HTTPException(
                status_code=404,
                detail=f"Dataset '{dataset_id}' does not support live NASA GEOS-CF sync. Available: ['{GEOSCFProvider.DATASET_ID}']",
            )

    @staticmethod
    def resolve_sync_mode() -> Literal["catalog_readonly", "local_write"]:
        """
        Determines whether sync operates in read-only catalog refresh mode (production ACA /
        ReadOnly Azure File Share) or local write/download mode (local development).
        """
        configured = getattr(settings, "NASA_SYNC_MODE", "auto")
        if configured in ("catalog_readonly", "local_write"):
            return configured  # type: ignore[return-value]
        if str(getattr(settings, "ENVIRONMENT", "")).strip().lower() == "production":
            return "catalog_readonly"
        probe = Path(settings.GEOS_CF_CATALOG_ROOT)
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if probe.exists() and not os.access(probe, os.W_OK):
            return "catalog_readonly"
        return "local_write"

    def get_status(self, dataset_id: str = GEOSCFProvider.DATASET_ID) -> DatasetSyncStatus:
        """Returns current live sync status and available local/archive/catalog timestamps."""
        self._validate_dataset_id(dataset_id)
        sync_mode = self.resolve_sync_mode()

        if sync_mode == "catalog_readonly":
            available_times = GEOSCFProvider().list_available_times()
            catalog_meta = catalog_grid_service.get_catalog_meta()
            catalog_generated_at = catalog_meta.get("generated_at")
            latest_ts = available_times[-1] if available_times else None
            return DatasetSyncStatus(
                datasetId=dataset_id,
                state="completed" if available_times else "idle",
                progressCompleted=len(available_times),
                progressTotal=len(available_times),
                latestTimestampUtc=latest_ts,
                availableTimes=available_times,
                lastSyncedAt=catalog_generated_at,
                lastError=None,
                ingestedCount=0,
                skippedCount=len(available_times),
                syncMode="catalog_readonly",
                catalogGeneratedAt=catalog_generated_at,
            )

        with self._lock:
            if self._state in ("probing", "downloading", "indexing"):
                return DatasetSyncStatus(
                    datasetId=dataset_id,
                    state=self._state,  # type: ignore[arg-type]
                    progressCompleted=self._progress_completed,
                    progressTotal=self._progress_total,
                    latestTimestampUtc=self._latest_timestamp_utc,
                    availableTimes=list(self._cached_available_times),
                    lastSyncedAt=self._last_synced_at,
                    lastError=self._last_error,
                    ingestedCount=self._ingested_count,
                    skippedCount=self._skipped_count,
                    syncMode="local_write",
                    catalogGeneratedAt=self._cached_catalog_generated_at,
                )

        available_times = GEOSCFProvider().list_available_times()
        catalog_meta = catalog_grid_service.get_catalog_meta()
        catalog_generated_at = catalog_meta.get("generated_at")
        latest_ts = available_times[-1] if available_times else None

        with self._lock:
            self._cached_available_times = list(available_times)
            self._cached_catalog_generated_at = catalog_generated_at
            return DatasetSyncStatus(
                datasetId=dataset_id,
                state=self._state,  # type: ignore[arg-type]
                progressCompleted=self._progress_completed,
                progressTotal=self._progress_total,
                latestTimestampUtc=latest_ts or self._latest_timestamp_utc,
                availableTimes=available_times,
                lastSyncedAt=self._last_synced_at,
                lastError=self._last_error,
                ingestedCount=self._ingested_count,
                skippedCount=self._skipped_count,
                syncMode="local_write",
                catalogGeneratedAt=catalog_generated_at,
            )

    def trigger_sync(
        self,
        dataset_id: str = GEOSCFProvider.DATASET_ID,
        *,
        latest_hours: Optional[int] = None,
        step_hours: Optional[int] = None,
        max_probe_hours: int = 72,
        scientific_only: bool = True,
        background: bool = True,
        end_utc: Optional[Union[datetime, str]] = None,
    ) -> DatasetSyncStatus:
        """
        Triggers a NASA GEOS-CF sync job (in `local_write` mode) or safely invalidates caches and
        re-reads the mounted verified catalog (in `catalog_readonly` production mode).
        """
        self._validate_dataset_id(dataset_id)

        if self.resolve_sync_mode() == "catalog_readonly":
            catalog_grid_service.invalidate()
            app_cache.invalidate_dataset(GEOSCFProvider.DATASET_ID)
            logger.info("NASA sync running in catalog_readonly mode; refreshed mounted catalog cache.")
            return self.get_status(dataset_id)

        target_count = max(1, int(latest_hours or settings.NASA_AUTO_SYNC_LATEST_HOURS))
        stride_hours = max(1, int(step_hours or settings.NASA_AUTO_SYNC_STEP_HOURS))
        probe_limit = max(1, int(max_probe_hours))

        if not self._run_lock.acquire(blocking=False):
            logger.info("NASA Auto-Sync already in progress; returning current status.")
            return self.get_status(dataset_id)

        available_times = GEOSCFProvider().list_available_times()
        catalog_generated_at = catalog_grid_service.get_catalog_meta().get("generated_at")
        with self._lock:
            self._cached_available_times = list(available_times)
            self._cached_catalog_generated_at = catalog_generated_at
            if available_times:
                self._latest_timestamp_utc = available_times[-1]
            self._state = "probing"
            self._progress_completed = 0
            self._progress_total = target_count
            self._last_error = None
            self._ingested_count = 0
            self._skipped_count = 0

        if background:
            worker = threading.Thread(
                target=self._run_sync_locked,
                kwargs={
                    "target_count": target_count,
                    "stride_hours": stride_hours,
                    "max_probe_hours": probe_limit,
                    "scientific_only": scientific_only,
                    "end_utc": end_utc,
                },
                daemon=True,
                name="breathe-nasa-auto-sync",
            )
            worker.start()
            return self.get_status(dataset_id)

        self._run_sync_locked(
            target_count=target_count,
            stride_hours=stride_hours,
            max_probe_hours=probe_limit,
            scientific_only=scientific_only,
            end_utc=end_utc,
        )
        return self.get_status(dataset_id)

    def _run_sync_locked(
        self,
        *,
        target_count: int,
        stride_hours: int,
        max_probe_hours: int,
        scientific_only: bool,
        end_utc: Optional[Union[datetime, str]],
    ) -> None:
        try:
            self._execute_sync(
                target_count=target_count,
                stride_hours=stride_hours,
                max_probe_hours=max_probe_hours,
                scientific_only=scientific_only,
                end_utc=end_utc,
            )
        except Exception as exc:
            logger.error(f"NASA Auto-Sync failed: {exc}")
            with self._lock:
                self._state = "error"
                self._last_error = str(exc)
        finally:
            self._run_lock.release()

    @staticmethod
    def _is_cached_with_valid_receipt(path: Path, remote_url: str) -> bool:
        if not path.exists() or not receipt_path(path).exists():
            return False
        try:
            info = inspect_asset(path)
            return valid_receipt(path, checksum_file(path), info["timestamp_utc"], remote_url) is not None
        except (ValueError, OSError):
            return False

    def _execute_sync(
        self,
        *,
        target_count: int,
        stride_hours: int,
        max_probe_hours: int,
        scientific_only: bool,
        end_utc: Optional[Union[datetime, str]],
    ) -> None:
        archive_dir = Path(settings.NASA_ARCHIVE_ROOT)
        archive_dir.mkdir(parents=True, exist_ok=True)
        provider = GEOSCFProvider(raw_storage_dir=archive_dir, preserve_raw=True, max_retries=1)

        reference_dt = _parse_utc_datetime(end_utc)
        anchor = latest_midpoint_utc(reference_dt)

        # Fast persistent HEAD probe to jump past unpublished NASA edge hours before GET downloads
        start_offset = 0
        try:
            with geos_cf_module.httpx.Client(timeout=min(provider.timeout_seconds, 8), follow_redirects=True) as probe_client:
                for probe_offset in range(max_probe_hours):
                    probe_dt = anchor - timedelta(hours=probe_offset)
                    expected_path = archive_dir / provider.format_granule_filename(probe_dt)
                    remote_url = provider.build_remote_url(probe_dt)
                    if self._is_cached_with_valid_receipt(expected_path, remote_url):
                        start_offset = probe_offset
                        break
                    try:
                        resp = probe_client.head(remote_url)
                        if resp.status_code == 200 or resp.status_code == 405:
                            start_offset = probe_offset
                            break
                    except Exception:
                        continue
                else:
                    start_offset = max_probe_hours
        except Exception:
            start_offset = 0

        selected: List[Path] = []
        seen_paths: set[Path] = set()
        ingested_count = 0
        skipped_count = 0

        offset = start_offset
        while offset < max_probe_hours and len(selected) < target_count:
            probe_dt = anchor - timedelta(hours=offset)
            iso_ts = probe_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            expected_path = archive_dir / provider.format_granule_filename(probe_dt)
            remote_url = provider.build_remote_url(probe_dt)
            was_cached = self._is_cached_with_valid_receipt(expected_path, remote_url)

            with self._lock:
                self._state = "probing" if not selected else "downloading"

            try:
                granule_path = provider.fetch_granule(iso_ts, target_dir=archive_dir, auto_cleanup=False)
            except (RuntimeError, httpx.HTTPError, OSError, ValueError) as exc:
                logger.debug(f"NASA Auto-Sync probe skipped {iso_ts}: {exc}")
                offset += 1
                continue

            resolved = granule_path.resolve()
            if resolved not in seen_paths:
                seen_paths.add(resolved)
                selected.append(resolved)
                if was_cached:
                    skipped_count += 1
                else:
                    ingested_count += 1
                with self._lock:
                    self._state = "downloading"
                    self._progress_completed = len(selected)
                    self._ingested_count = ingested_count
                    self._skipped_count = skipped_count

            offset += stride_hours

        if not selected:
            # Check if we still have local/archive granules available offline
            existing_times = GEOSCFProvider().list_available_times()
            catalog_generated_at = catalog_grid_service.get_catalog_meta().get("generated_at")
            with self._lock:
                self._cached_available_times = list(existing_times)
                self._cached_catalog_generated_at = catalog_generated_at
                self._state = "error"
                self._last_error = (
                    f"No verified NASA GEOS-CF granules discovered within {max_probe_hours} hours of "
                    f"{anchor.strftime('%Y-%m-%dT%H:%M:%SZ')}."
                )
                if existing_times:
                    self._latest_timestamp_utc = existing_times[-1]
            return

        with self._lock:
            self._state = "indexing"

        # 1. Ingest into database (preset station materialization & asset registration)
        ingestion = IngestionService(provider=provider)
        try:
            with SessionLocal() as db:
                for nc_path in selected:
                    try:
                        ingestion.ingest_local_file(nc_path, db=db, dry_run=False)
                    except Exception as db_exc:
                        db.rollback()
                        logger.warning(f"Database ingestion warning for {nc_path.name}: {db_exc}")
        except Exception as session_exc:
            logger.warning(f"Database session unavailable during NASA Auto-Sync: {session_exc}")

        # 2. Export scientific/web catalog so /scientific/* and frontend detail caches stay fresh
        try:
            export_catalog(
                [archive_dir, settings.DATA_STORAGE_ROOT],
                settings.GEOS_CF_CATALOG_ROOT,
                scientific_only=scientific_only,
            )
            catalog_grid_service.invalidate()
        except Exception as cat_exc:
            logger.warning(f"Catalog export warning during NASA Auto-Sync: {cat_exc}")
            with self._lock:
                self._state = "error"
                self._last_error = f"Catalog export failed: {cat_exc}"
            return

        # 3. Enforce archive retention cap while keeping all newly selected granules
        self._prune_excess_archive_granules(
            archive_dir=archive_dir,
            keep_count=max(settings.MAX_RAW_FILES_TO_KEEP, len(selected)),
            protected=seen_paths,
        )

        # 4. Invalidate in-memory API cache
        app_cache.invalidate_dataset(GEOSCFProvider.DATASET_ID)

        available_times = GEOSCFProvider().list_available_times()
        catalog_generated_at = catalog_grid_service.get_catalog_meta().get("generated_at")
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            self._cached_available_times = list(available_times)
            self._cached_catalog_generated_at = catalog_generated_at
            self._state = "completed"
            self._progress_completed = len(selected)
            self._latest_timestamp_utc = available_times[-1] if available_times else None
            self._last_synced_at = now_iso
            self._last_error = None
            self._ingested_count = ingested_count
            self._skipped_count = skipped_count

    @staticmethod
    def _prune_excess_archive_granules(
        archive_dir: Path,
        keep_count: int,
        protected: set[Path],
    ) -> List[str]:
        if keep_count < 1 or not archive_dir.exists():
            return []
        files = sorted(
            [f for f in archive_dir.glob("GEOS.cf.ana.*.nc4") if f.is_file()],
            key=lambda p: (p.name, p.stat().st_mtime),
        )
        if len(files) <= keep_count:
            return []
        evicted: List[str] = []
        excess = len(files) - keep_count
        for candidate in files:
            if excess <= 0:
                break
            if candidate.resolve() in protected:
                continue
            try:
                sidecar = receipt_path(candidate)
                candidate.unlink(missing_ok=True)
                sidecar.unlink(missing_ok=True)
                evicted.append(candidate.name)
                excess -= 1
            except OSError as exc:
                logger.warning(f"Could not prune old archive granule {candidate.name}: {exc}")
        return evicted


nasa_auto_sync_service = NasaAutoSyncService()

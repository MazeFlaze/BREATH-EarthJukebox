"""Probe NASA NCCS backward for verified GEOS-CF v2 granules and sync the web catalog."""
import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

import httpx
import pandas as pd

_SCRIPT_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _SCRIPT_DIR.parent
_PROJECT_ROOT = _BACKEND_DIR.parent
for _p in (str(_PROJECT_ROOT), str(_BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from backend.src.api.schemas.geos_cf_catalog_schema import CatalogEntry, CatalogGap, GeosCfCatalog
    from backend.src.core.config import settings
    from backend.src.core.database import SessionLocal, init_db
    from backend.src.providers import geos_cf as geos_cf_module
    from backend.src.providers.geos_cf import GEOSCFProvider
    from backend.src.providers.geos_cf_provenance import receipt_path
    from backend.src.repositories.dataset_repository import DatasetRepository
    from backend.src.services.geos_cf_catalog_service import export_catalog
    from backend.src.services.ingestion_service import IngestionService
    from backend.src.utils.logger import logger
except ImportError:
    from src.api.schemas.geos_cf_catalog_schema import CatalogEntry, CatalogGap, GeosCfCatalog
    from src.core.config import settings
    from src.core.database import SessionLocal, init_db
    from src.providers import geos_cf as geos_cf_module
    from src.providers.geos_cf import GEOSCFProvider
    from src.providers.geos_cf_provenance import receipt_path
    from src.repositories.dataset_repository import DatasetRepository
    from src.services.geos_cf_catalog_service import export_catalog
    from src.services.ingestion_service import IngestionService
    from src.utils.logger import logger

_HEX64_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def latest_midpoint_utc(reference_now: datetime | None = None) -> datetime:
    """Return the latest :30Z UTC hourly midpoint timestamp <= reference_now."""
    now = reference_now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    shifted = now - timedelta(minutes=30)
    floored = shifted.replace(minute=0, second=0, microsecond=0)
    return floored + timedelta(minutes=30)


def _parse_utc_datetime(raw: str) -> datetime:
    normalized = raw.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def resolve_reference_contract(reference_contract: Path | None = None) -> Path | None:
    """Resolve an optional notebook-demo reference contract, returning None when absent."""
    if reference_contract is not None:
        return reference_contract if reference_contract.exists() else None
    script_path = Path(__file__).resolve()
    if len(script_path.parents) > 2:
        repo_default = script_path.parents[2] / "frontend" / "public" / "data" / "notebook-demo" / "contract.json"
        if repo_default.exists():
            return repo_default
    cwd_default = Path("frontend/public/data/notebook-demo/contract.json")
    return cwd_default if cwd_default.exists() else None


def _stage_file(source: Path, destination: Path) -> None:
    try:
        os.link(source, destination)
        return
    except OSError:
        pass
    try:
        destination.symlink_to(source.resolve())
        return
    except OSError:
        pass
    shutil.copy2(source, destination)


def _stage_selected_window(selected: list[Path], stage_dir: Path) -> None:
    for nc_path in selected:
        _stage_file(nc_path, stage_dir / nc_path.name)
        sidecar = receipt_path(nc_path)
        if sidecar.exists():
            _stage_file(sidecar, stage_dir / sidecar.name)


def prune_catalog_output(output: Path, keep_hashes: set[str]) -> list[str]:
    """Delete stale 64-hex snapshot directories from output without touching non-hash files."""
    if not output.exists():
        return []
    removed: list[str] = []
    for child in sorted(output.iterdir()):
        if not child.is_dir() or not _HEX64_PATTERN.fullmatch(child.name):
            continue
        if child.name not in keep_hashes:
            shutil.rmtree(child)
            removed.append(child.name)
    return removed


def prune_archive_dir(archive_dir: Path, keep_paths: list[Path]) -> list[Path]:
    """Delete stale raw NetCDF granules and .source.json sidecars outside the selected window."""
    if not archive_dir.exists():
        return []
    keep_resolved = {path.resolve() for path in keep_paths}
    keep_sidecars = {receipt_path(path).resolve() for path in keep_resolved}
    removed: list[Path] = []
    for candidate in sorted(archive_dir.rglob("*")):
        if ".validation" in candidate.parts or not candidate.is_file():
            continue
        resolved = candidate.resolve()
        is_netcdf = candidate.suffix.lower() in {".nc", ".nc4"}
        is_sidecar = candidate.name.endswith(".source.json")
        if (is_netcdf and resolved not in keep_resolved) or (is_sidecar and resolved not in keep_sidecars):
            candidate.unlink()
            removed.append(candidate)
    return removed


def probe_latest_available_timestamp(
    provider: GEOSCFProvider,
    *,
    max_probe_hours: int = 72,
    end_utc: datetime | str | None = None,
) -> datetime | None:
    """Probes NASA NCCS DataShare via HTTP HEAD backward from anchor UTC to find the newest published :30Z hour."""
    reference_dt = _parse_utc_datetime(end_utc) if isinstance(end_utc, str) else end_utc
    anchor = latest_midpoint_utc(reference_dt)
    timeout = min(provider.timeout_seconds, 10)
    with geos_cf_module.httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for offset in range(max(1, int(max_probe_hours))):
            probe_dt = anchor - timedelta(hours=offset)
            url = provider.build_remote_url(probe_dt)
            try:
                resp = client.head(url)
                if resp.status_code == 200:
                    return probe_dt
            except Exception as exc:
                logger.debug(f"HEAD probe failed for {url}: {exc}")
    return None


def _load_valid_remote_dirs(remote_dirs_file: Path | None) -> set[str] | None:
    if remote_dirs_file is None or not remote_dirs_file.exists():
        return None
    dirs: set[str] = set()
    for line in remote_dirs_file.read_text(encoding="utf-8").splitlines():
        token = line.strip()
        if _HEX64_PATTERN.fullmatch(token):
            dirs.add(token)
    return dirs


def _load_remote_ready_timestamps(
    remote_index_path: Path | None,
    valid_remote_ids: set[str] | None = None,
) -> set[str]:
    if remote_index_path is None or not remote_index_path.exists():
        return set()
    try:
        catalog = GeosCfCatalog.model_validate_json(remote_index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    ready_times: set[str] = set()
    for entry in catalog.entries:
        if entry.status != "ready" or not entry.timestamp_utc:
            continue
        if valid_remote_ids is not None and entry.id not in valid_remote_ids:
            continue
        ready_times.add(_parse_utc_datetime(entry.timestamp_utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return ready_times


def should_skip_sync(
    remote_index_path: Path,
    latest_remote_dt: datetime,
    *,
    min_ready_count: int = 1,
    valid_remote_ids: set[str] | None = None,
) -> bool:
    """Returns True when remote_index_path already covers latest_remote_dt with >= min_ready_count ready entries."""
    if not remote_index_path.exists():
        return False
    try:
        catalog = GeosCfCatalog.model_validate_json(remote_index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    ready_entries = [
        e
        for e in catalog.entries
        if e.status == "ready"
        and e.timestamp_utc
        and (valid_remote_ids is None or e.id in valid_remote_ids)
    ]
    if len(ready_entries) < max(1, int(min_ready_count)):
        return False
    newest_dt = max(_parse_utc_datetime(e.timestamp_utc) for e in ready_entries if e.timestamp_utc)
    return newest_dt >= latest_remote_dt


def merge_and_trim_catalog(
    remote_catalog: GeosCfCatalog | None,
    local_catalog: GeosCfCatalog,
    *,
    retention_hours: int = 48,
    valid_remote_ids: set[str] | None = None,
) -> GeosCfCatalog:
    """
    Merges existing remote catalog entries with newly exported local entries, keeping the newest
    `retention_hours` ready snapshots, recomputing hourly gaps, and preserving `manual_only` policy.
    """
    by_ts: dict[str, CatalogEntry] = {}
    if remote_catalog is not None:
        for entry in remote_catalog.entries:
            if entry.status != "ready" or not entry.timestamp_utc:
                continue
            if valid_remote_ids is not None and entry.id not in valid_remote_ids:
                continue
            ts_key = _parse_utc_datetime(entry.timestamp_utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            by_ts[ts_key] = entry.model_copy(update={"timestamp_utc": ts_key})

    for entry in local_catalog.entries:
        if entry.status != "ready" or not entry.timestamp_utc:
            continue
        ts_key = _parse_utc_datetime(entry.timestamp_utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        by_ts[ts_key] = entry.model_copy(update={"timestamp_utc": ts_key})

    ordered_ready = sorted(by_ts.values(), key=lambda e: e.timestamp_utc or "")
    if retention_hours > 0 and len(ordered_ready) > retention_hours:
        ordered_ready = ordered_ready[-retention_hours:]

    gaps: list[CatalogGap] = []
    for first, second in zip(ordered_ready, ordered_ready[1:]):
        hours = (pd.Timestamp(second.timestamp_utc) - pd.Timestamp(first.timestamp_utc)).total_seconds() / 3600
        if hours > 1:
            gaps.append(
                CatalogGap(
                    after=first.timestamp_utc or "",
                    before=second.timestamp_utc or "",
                    missing_hours=max(1, int(hours) - 1),
                )
            )

    return GeosCfCatalog(
        generated_at=datetime.now(timezone.utc).isoformat(),
        entries=ordered_ready,
        gaps=gaps,
        ready_count=len(ordered_ready),
    )


def sync_granules_to_db(
    granule_paths: list[Path],
    *,
    db_retention_days: int = 15,
    reference_now: datetime | None = None,
) -> dict[str, int]:
    """Ingests verified NetCDF granules into the configured DB and prunes records older than db_retention_days."""
    init_db()
    ingested_files = 0
    materialized_samples = 0
    retention_days = max(1, int(db_retention_days))
    cutoff_utc = (reference_now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(days=retention_days)

    with SessionLocal() as db:
        if granule_paths:
            provider = GEOSCFProvider(raw_storage_dir=granule_paths[0].parent, preserve_raw=True)
            ingestion = IngestionService(provider=provider)
            for nc_path in granule_paths:
                try:
                    res = ingestion.ingest_local_file(nc_path, db=db, dry_run=False)
                    ingested_files += 1
                    materialized_samples += int(res.get("materialized_samples", 0))
                except Exception as exc:
                    db.rollback()
                    logger.warning(f"DB ingestion warning for {nc_path.name}: {exc}")

        prune_stats = DatasetRepository.prune_older_than(db, GEOSCFProvider.DATASET_ID, cutoff_utc)

    return {
        "ingested_files": ingested_files,
        "materialized_samples": materialized_samples,
        "deleted_samples": prune_stats["deleted_samples"],
        "deleted_assets": prune_stats["deleted_assets"],
    }


def sync_catalog(
    *,
    latest_hours: int = 24,
    max_probe_hours: int = 72,
    archive_dir: Path = settings.NASA_ARCHIVE_ROOT,
    output: Path = settings.GEOS_CF_CATALOG_ROOT,
    reference_contract: Path | None = None,
    scientific_only: bool = False,
    append: bool = False,
    end_utc: datetime | str | None = None,
    remote_index_path: Path | None = None,
    remote_dirs_file: Path | None = None,
    force_download: bool = False,
    sync_db: bool = False,
    db_retention_days: int = 15,
) -> GeosCfCatalog:
    """Probe backward for latest verified GEOS-CF granules, export catalog, and optionally prune or sync DB."""
    if latest_hours < 1:
        raise ValueError("--latest-hours must be >= 1")
    if max_probe_hours < 1:
        raise ValueError("--max-probe-hours must be >= 1")

    reference_dt = _parse_utc_datetime(end_utc) if isinstance(end_utc, str) else end_utc
    anchor = latest_midpoint_utc(reference_dt)

    valid_remote_ids = _load_valid_remote_dirs(remote_dirs_file)
    remote_ready_ts = (
        set()
        if force_download
        else _load_remote_ready_timestamps(remote_index_path, valid_remote_ids=valid_remote_ids)
    )

    provider = GEOSCFProvider(raw_storage_dir=archive_dir, preserve_raw=True)
    selected: list[Path] = []
    seen_paths: set[Path] = set()
    remote_covered: list[str] = []

    for offset in range(max_probe_hours):
        if len(selected) + len(remote_covered) >= latest_hours:
            break
        probe_dt = anchor - timedelta(hours=offset)
        iso_ts = probe_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        if iso_ts in remote_ready_ts:
            remote_covered.append(iso_ts)
            continue
        try:
            granule_path = provider.fetch_granule(iso_ts, auto_cleanup=False)
        except (RuntimeError, httpx.HTTPError, OSError, ValueError) as exc:
            logger.warning(f"Skipping {iso_ts}: {exc}")
            continue
        resolved = granule_path.resolve()
        if resolved not in seen_paths:
            seen_paths.add(resolved)
            selected.append(resolved)

    if not selected and not remote_covered:
        print(
            f"Error: 0 verified GEOS-CF granules found after probing {max_probe_hours} hours from "
            f"{anchor.strftime('%Y-%m-%dT%H:%M:%SZ')}.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    if not selected and remote_covered:
        output.mkdir(parents=True, exist_ok=True)
        empty_local = GeosCfCatalog(
            generated_at=datetime.now(timezone.utc).isoformat(),
            entries=[],
            gaps=[],
            ready_count=0,
        )
        tmp_idx = output / "index.tmp"
        tmp_idx.write_text(empty_local.model_dump_json(indent=2), encoding="utf-8")
        tmp_idx.replace(output / "index.json")
        if sync_db:
            db_stats = sync_granules_to_db([], db_retention_days=db_retention_days)
            print(f"DBSync={db_stats}", flush=True)
        print(f"Synced=0; RemoteCovered={len(remote_covered)}; Ready=0; Output={output}", flush=True)
        return empty_local

    resolved_reference = resolve_reference_contract(reference_contract)
    index_file = output / "index.json"
    previous_index = index_file.read_bytes() if index_file.exists() else None
    if append:
        exported = export_catalog(
            [archive_dir],
            output,
            resolved_reference,
            scientific_only=scientific_only,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="breathe-sync-window-") as tmp_dir:
            stage_dir = Path(tmp_dir)
            _stage_selected_window(selected, stage_dir)
            exported = export_catalog(
                [stage_dir],
                output,
                resolved_reference,
                scientific_only=scientific_only,
            )

    if exported.ready_count <= 0:
        if previous_index is not None:
            tmp_restore = output / "index.tmp"
            tmp_restore.write_bytes(previous_index)
            tmp_restore.replace(index_file)
        print("Error: Catalog export produced 0 ready snapshots; skipping prune.", file=sys.stderr)
        raise SystemExit(1)

    if sync_db:
        db_stats = sync_granules_to_db(selected, db_retention_days=db_retention_days)
        print(f"DBSync={db_stats}", flush=True)

    if not append:
        keep_hashes = {entry.id for entry in exported.entries if entry.status == "ready"}
        prune_catalog_output(output, keep_hashes)
        prune_archive_dir(archive_dir, selected)

    print(f"Synced={len(selected)}; Ready={exported.ready_count}; Output={output}", flush=True)
    return exported


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--latest-hours",
        type=int,
        default=24,
        help="Target number of latest available hourly :30Z granules to sync (default: 24)",
    )
    parser.add_argument(
        "--max-probe-hours",
        type=int,
        default=72,
        help="Maximum hourly steps to probe backward from anchor UTC (default: 72)",
    )
    parser.add_argument(
        "--archive-dir",
        type=Path,
        default=settings.NASA_ARCHIVE_ROOT,
        help="Local verified NASA archive directory",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=settings.GEOS_CF_CATALOG_ROOT,
        help="Destination catalog output directory",
    )
    parser.add_argument(
        "--reference-contract",
        type=Path,
        default=None,
        help="Optional notebook-demo contract.json path",
    )
    parser.add_argument(
        "--scientific-only",
        action="store_true",
        help="Export index, detail manifests, and native float32 grids without legacy snapshot PNGs",
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help="Retain existing archive granules and catalog hash directories instead of mirroring",
    )
    parser.add_argument(
        "--end-utc",
        type=str,
        default=None,
        help="Optional UTC ISO anchor timestamp for backward probing (defaults to current UTC)",
    )
    parser.add_argument(
        "--skip-if-current-index",
        type=Path,
        default=None,
        help="Probe NASA HEAD for latest hour; exit 0 printing UP_TO_DATE if this index.json is already current",
    )
    parser.add_argument(
        "--remote-index",
        type=Path,
        default=None,
        help="Existing remote index.json used to skip re-downloading hours already present remotely",
    )
    parser.add_argument(
        "--remote-dirs-file",
        type=Path,
        default=None,
        help="Optional newline-delimited list of 64-hex snapshot directories present on remote storage",
    )
    parser.add_argument(
        "--force-download",
        action="store_true",
        help="Ignore --remote-index coverage and re-fetch the full --latest-hours window",
    )
    parser.add_argument(
        "--merge-only",
        action="store_true",
        help="Merge --remote-index and --local-index, trim to --retention-hours, and write --merged-output",
    )
    parser.add_argument(
        "--local-index",
        type=Path,
        default=None,
        help="Local exported index.json path for --merge-only mode",
    )
    parser.add_argument(
        "--retention-hours",
        type=int,
        default=48,
        help="Maximum rolling hourly snapshots to retain when merging catalogs (default: 48)",
    )
    parser.add_argument(
        "--merged-output",
        type=Path,
        default=None,
        help="Destination path for merged index.json in --merge-only mode",
    )
    parser.add_argument(
        "--sync-db",
        action="store_true",
        help="Ingest synced granules into DATABASE_URL and prune records older than --db-retention-days",
    )
    parser.add_argument(
        "--db-retention-days",
        type=int,
        default=15,
        help="Rolling database retention window in days when --sync-db is enabled (default: 15)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    try:
        valid_remote_ids = _load_valid_remote_dirs(args.remote_dirs_file)

        if args.merge_only:
            if args.local_index is None or args.merged_output is None:
                raise ValueError("--merge-only requires --local-index and --merged-output")
            local_cat = GeosCfCatalog.model_validate_json(args.local_index.read_text(encoding="utf-8"))
            remote_cat = (
                GeosCfCatalog.model_validate_json(args.remote_index.read_text(encoding="utf-8"))
                if args.remote_index is not None and args.remote_index.exists()
                else None
            )
            merged = merge_and_trim_catalog(
                remote_cat,
                local_cat,
                retention_hours=args.retention_hours,
                valid_remote_ids=valid_remote_ids,
            )
            args.merged_output.parent.mkdir(parents=True, exist_ok=True)
            tmp_merged = args.merged_output.with_suffix(".tmp")
            tmp_merged.write_text(merged.model_dump_json(indent=2), encoding="utf-8")
            tmp_merged.replace(args.merged_output)
            print(f"MergedReady={merged.ready_count}; Output={args.merged_output}", flush=True)
            return

        if args.skip_if_current_index is not None:
            provider = GEOSCFProvider(raw_storage_dir=args.archive_dir, preserve_raw=True)
            latest_dt = probe_latest_available_timestamp(
                provider,
                max_probe_hours=args.max_probe_hours,
                end_utc=args.end_utc,
            )
            if latest_dt is not None and should_skip_sync(
                args.skip_if_current_index,
                latest_dt,
                min_ready_count=args.latest_hours,
                valid_remote_ids=valid_remote_ids,
            ):
                print(
                    f"UP_TO_DATE; LatestRemote={latest_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}",
                    flush=True,
                )
                return
            print(
                f"SYNC_REQUIRED; LatestRemote={latest_dt.strftime('%Y-%m-%dT%H:%M:%SZ') if latest_dt else 'unknown'}",
                flush=True,
            )
            return

        sync_catalog(
            latest_hours=args.latest_hours,
            max_probe_hours=args.max_probe_hours,
            archive_dir=args.archive_dir,
            output=args.output,
            reference_contract=args.reference_contract,
            scientific_only=args.scientific_only,
            append=args.append,
            end_utc=args.end_utc,
            remote_index_path=args.remote_index,
            remote_dirs_file=args.remote_dirs_file,
            force_download=args.force_download,
            sync_db=args.sync_db,
            db_retention_days=args.db_retention_days,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()

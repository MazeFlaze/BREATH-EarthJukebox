from pathlib import Path
from typing import Optional, Union
from ..core.config import settings


def get_portable_storage_path(file_path: Union[str, Path]) -> str:
    """
    Returns a portable relative storage path for database persistence.
    Example: 'data/raw/GEOS.cf.ana.aqc_tavg_1hr_glo_L1440x721_slv.20260915_0130z.R0.nc4'
    """
    path_obj = Path(file_path)
    filename = path_obj.name
    archive_root = getattr(settings, "NASA_ARCHIVE_ROOT", None)
    if archive_root is not None:
        try:
            if path_obj.resolve().is_relative_to(Path(archive_root).resolve()):
                return f"data/nasa-archive/{filename}"
        except Exception:
            pass
    if "nasa-archive" in path_obj.parts:
        return f"data/nasa-archive/{filename}"
    return f"data/raw/{filename}"


def resolve_asset_path(
    storage_path: Optional[str] = None,
    original_filename: Optional[str] = None,
) -> Optional[Path]:
    """
    Resolves the actual physical file path across local dev, Docker container (/app),
    or volume mounts, searching both NASA_ARCHIVE_ROOT and DATA_STORAGE_ROOT
    (preferring NASA_ARCHIVE_ROOT when present).
    """
    roots: list[Path] = []
    for candidate_root in (getattr(settings, "NASA_ARCHIVE_ROOT", None), settings.DATA_STORAGE_ROOT):
        if candidate_root is not None:
            root_path = Path(candidate_root)
            if root_path not in roots:
                roots.append(root_path)

    candidate_names: list[str] = []
    if storage_path:
        p = Path(storage_path)
        if p.is_absolute() and p.exists() and p.is_file():
            return p
        if p.name and p.name not in candidate_names:
            candidate_names.append(p.name)

    if original_filename and original_filename not in candidate_names:
        candidate_names.append(original_filename)

    for name in candidate_names:
        for root in roots:
            cand = root / name
            if cand.exists() and cand.is_file():
                return cand

    if storage_path:
        p = Path(storage_path)
        if p.exists() and p.is_file():
            return p

    return None

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional
import pandas as pd
from sqlalchemy.orm import Session
from fastapi import HTTPException

from ..api.schemas.jukebox_schema import (
    SpatialJukeboxRequest,
    JukeboxResponse,
    JukeboxPoint,
    CoordinatePair,
    NormalizationMeta,
    ProvenanceMeta,
)
from ..core.cache import app_cache
from ..core.config import settings
from ..processors.netcdf_processor import NetCDFProcessor
from ..processors.observation_normalizer import ObservationNormalizer
from ..providers.geos_cf import GEOSCFProvider
from ..repositories.dataset_repository import DatasetRepository
from ..repositories.observation_repository import ObservationRepository
from ..utils.logger import logger
from ..utils.storage import get_portable_storage_path, resolve_asset_path
from .catalog_grid_service import catalog_grid_service
from .jukebox_helpers import (
    build_normalization_meta,
    build_provenance_meta,
    normalize_and_convert,
    validate_dataset_and_variable,
)


class SpatialQueryService:
    """
    Executes Feature A: Spatial Jukebox queries.
    Retrieves observations across an ordered sequence of locations for a single timestamp.
    """

    def __init__(self, provider: Optional[GEOSCFProvider] = None):
        self.provider = provider or GEOSCFProvider(raw_storage_dir=settings.DATA_STORAGE_ROOT)

    def execute_spatial_query(self, request: SpatialJukeboxRequest, db: Session) -> JukeboxResponse:
        var_info = validate_dataset_and_variable(self.provider, request.datasetId, request.variable)

        # Parse and validate timestamp
        try:
            if not request.timestamp or not str(request.timestamp).strip():
                raise ValueError("Empty timestamp")
            req_dt = pd.to_datetime(request.timestamp, utc=True)
            if pd.isna(req_dt):
                raise ValueError("NaT timestamp")
            iso_time = req_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            raise HTTPException(status_code=422, detail=f"Invalid ISO 8601 timestamp: '{request.timestamp}'")

        # Check in-memory cache
        cache_key = app_cache.create_key(
            "jukebox_spatial",
            {
                "datasetId": request.datasetId,
                "timestamp": iso_time,
                "variable": request.variable,
                "locations": [{"id": l.id, "lat": l.lat, "lon": l.lon} for l in request.locations],
                "normalizationMethod": request.normalizationMethod,
            },
        )
        cached_result = app_cache.get(cache_key)
        if cached_result:
            logger.info(f"Cache hit for spatial query [{request.variable} at {iso_time}]")
            return JukeboxResponse(**cached_result)

        norm_meta = build_normalization_meta(request.variable, request.normalizationMethod)
        meta = self.provider.get_source_metadata()
        provenance = build_provenance_meta(self.provider)
        resolved_display_unit = ObservationNormalizer.to_display_unit(
            request.variable, None, raw_unit=var_info["unit"]
        ).display_unit

        # Step 1: Read-Through Database Lookup
        # Check if all requested locations already exist in observation_samples
        db_points_map = {}
        all_in_db = True
        for idx, loc in enumerate(request.locations):
            try:
                val_lat, val_lon = NetCDFProcessor.validate_coordinates(loc.lat, loc.lon)
            except ValueError as ve:
                raise HTTPException(status_code=422, detail=str(ve)) from ve
            grid_lat = round(round(val_lat * 4) / 4, 2)
            grid_lon = round(round(val_lon * 4) / 4, 2)
            if grid_lon >= 180.0:
                grid_lon = -180.0
            sample = ObservationRepository.get_sample(
                db=db,
                dataset_source_id=request.datasetId,
                variable=request.variable,
                timestamp_utc=req_dt.to_pydatetime(),
                grid_lat=grid_lat,
                grid_lon=grid_lon,
            )
            if sample is not None and (sample.value is not None or sample.quality_status == "missing"):
                db_points_map[idx] = sample
            else:
                all_in_db = False

        if all_in_db and len(db_points_map) == len(request.locations):
            logger.info(f"Database Read-Through Hit: all {len(request.locations)} points retrieved from observation_samples.")
            points: List[JukeboxPoint] = []
            for idx, loc in enumerate(request.locations):
                sample = db_points_map[idx]
                val = sample.value
                norm_val, disp_val, disp_unit = normalize_and_convert(
                    request.variable, val, request.normalizationMethod, sample.unit or var_info["unit"]
                )
                resolved_display_unit = disp_unit
                points.append(
                    JukeboxPoint(
                        order=idx,
                        locationId=loc.id,
                        timestamp=iso_time,
                        requestedCoordinates=CoordinatePair(lat=loc.lat, lon=loc.lon),
                        gridCoordinates=CoordinatePair(lat=sample.grid_latitude, lon=sample.grid_longitude),
                        value=val,
                        normalizedValue=norm_val,
                        displayValue=disp_val,
                        displayUnit=disp_unit,
                        quality=sample.quality_status,
                    )
                )

            response = JukeboxResponse(
                mode="spatial",
                datasetId=request.datasetId,
                variable=request.variable,
                unit=var_info["unit"],
                displayUnit=resolved_display_unit,
                dataType=meta["dataType"],
                isMock=False,
                normalization=norm_meta,
                points=points,
                provenance=provenance,
            )
            app_cache.set(cache_key, response.model_dump(), dataset_id=request.datasetId)
            return response

        # Step 2: Database Miss - Resolve asset file and extract from NetCDF
        expected_filename = self.provider.format_granule_filename(req_dt.to_pydatetime())
        asset = DatasetRepository.get_asset_by_time(db, request.datasetId, req_dt.to_pydatetime())
        file_path = resolve_asset_path(
            asset.storage_path if asset else None,
            asset.original_filename if asset else expected_filename,
        )
        raw_points = None
        catalog_entry = None

        if not file_path:
            candidate_path = self.provider.raw_storage_dir / expected_filename
            if candidate_path.exists():
                file_path = candidate_path
            else:
                catalog_res = catalog_grid_service.open_as_xarray_dataset(iso_time, [request.variable])
                if catalog_res is not None:
                    ds_cat, catalog_entry = catalog_res
                    with ds_cat:
                        try:
                            extracted_points = []
                            for idx, loc in enumerate(request.locations):
                                pt = NetCDFProcessor.extract_point_value(
                                    ds_cat, request.variable, loc.lat, loc.lon, timestamp=iso_time
                                )
                                pt["order"] = idx
                                pt["locationId"] = loc.id
                                extracted_points.append(pt)
                            raw_points = extracted_points
                        except KeyError as ke:
                            raise HTTPException(
                                status_code=404,
                                detail=f"Variable '{request.variable}' is not available in catalog for '{iso_time}': {ke}",
                            ) from ke
                        except ValueError as ve:
                            raise HTTPException(status_code=422, detail=str(ve)) from ve
                else:
                    from .nasa_sync_service import nasa_auto_sync_service

                    if nasa_auto_sync_service.resolve_sync_mode() == "catalog_readonly":
                        raise HTTPException(
                            status_code=404,
                            detail=f"NASA observation for timestamp '{iso_time}' not available in verified catalog.",
                        )

                    # Attempt OPeNDAP remote subsetting first without downloading 6.5MB file
                    opendap_succeeded = True
                    opendap_points = []
                    for idx, loc in enumerate(request.locations):
                        pt = self.provider.extract_point_opendap(req_dt.to_pydatetime(), loc.lat, loc.lon, request.variable)
                        if pt:
                            pt["order"] = idx
                            pt["locationId"] = loc.id
                            opendap_points.append(pt)
                        else:
                            opendap_succeeded = False
                            break

                    if opendap_succeeded and len(opendap_points) == len(request.locations):
                        raw_points = opendap_points
                        file_path = None
                    else:
                        # Fallback to upstream full granule download
                        try:
                            file_path = self.provider.fetch_granule(iso_time)
                        except FileNotFoundError:
                            raise HTTPException(
                                status_code=404,
                                detail=f"NASA observation for timestamp '{iso_time}' not available upstream or locally.",
                            )
                        except Exception as e:
                            logger.error(f"Upstream fetch error: {e}")
                            raise HTTPException(
                                status_code=503,
                                detail=f"Upstream NASA data service temporarily unavailable: {e}",
                            )

        # Ensure DatasetSource is registered
        source = DatasetRepository.get_source(db, request.datasetId)
        if not source:
            source = DatasetRepository.upsert_source(
                db=db,
                source_id=meta["datasetId"],
                provider=meta["provider"],
                product=meta["product"],
                product_version=meta["productVersion"],
                data_type=meta["dataType"],
                temporal_resolution=meta["temporalResolution"],
                spatial_resolution=meta["spatialResolution"],
                source_url=meta["sourceUrl"],
            )

        # Ensure DatasetAsset is registered
        if not asset:
            filename = (
                file_path.name
                if file_path
                else (catalog_entry.filename if catalog_entry else self.provider.format_granule_filename(req_dt.to_pydatetime()))
            )
            asset_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{request.datasetId}:{filename}"))
            asset = DatasetRepository.get_asset(db, asset_id)
            if not asset:
                storage_ref = (
                    get_portable_storage_path(file_path)
                    if file_path
                    else (
                        f"catalog:{catalog_entry.id}"
                        if catalog_entry
                        else f"opendap:{self.provider.build_opendap_url(req_dt.to_pydatetime())}"
                    )
                )
                asset = DatasetRepository.register_asset(
                    db=db,
                    asset_id=asset_id,
                    dataset_source_id=request.datasetId,
                    original_filename=filename,
                    storage_path=storage_ref,
                    checksum_sha256=catalog_entry.id if catalog_entry else "",
                    time_start=req_dt.to_pydatetime(),
                    time_end=req_dt.to_pydatetime(),
                )

        # Extract spatial points using NetCDFProcessor if not already extracted via OPeNDAP
        if raw_points is None:
            loc_dicts = [{"id": l.id, "lat": l.lat, "lon": l.lon} for l in request.locations]
            try:
                raw_points = NetCDFProcessor.extract_spatial_slice(
                    file_path=file_path,
                    variable=request.variable,
                    locations=loc_dicts,
                    timestamp=iso_time,
                )
            except KeyError as ke:
                raise HTTPException(
                    status_code=404,
                    detail=f"Variable '{request.variable}' is not available in granule for '{iso_time}': {ke}",
                ) from ke
            except ValueError as ve:
                raise HTTPException(status_code=422, detail=str(ve)) from ve

        points: List[JukeboxPoint] = []
        for p in raw_points:
            val = p["value"]
            norm_val, disp_val, disp_unit = normalize_and_convert(
                request.variable, val, request.normalizationMethod, var_info["unit"]
            )
            resolved_display_unit = disp_unit
            grid_lat = p["grid_coordinates"]["lat"]
            grid_lon = p["grid_coordinates"]["lon"]

            # Read-Through Persistence: Save extracted point into observation_samples
            try:
                ObservationRepository.upsert_sample(
                    db=db,
                    dataset_source_id=request.datasetId,
                    dataset_asset_id=asset.id,
                    grid_lat=grid_lat,
                    grid_lon=grid_lon,
                    timestamp_utc=req_dt.to_pydatetime(),
                    variable=request.variable,
                    value=val,
                    unit=var_info["unit"],
                    quality_status=p["quality"],
                )
            except Exception as e:
                db.rollback()
                logger.warning(f"Could not persist sample to DB: {e}")

            pt = JukeboxPoint(
                order=p["order"],
                locationId=p.get("locationId"),
                timestamp=p["timestamp"] or iso_time,
                requestedCoordinates=CoordinatePair(**p["requested_coordinates"]),
                gridCoordinates=CoordinatePair(**p["grid_coordinates"]),
                value=val,
                normalizedValue=norm_val,
                displayValue=disp_val,
                displayUnit=disp_unit,
                quality=p["quality"],
            )
            points.append(pt)

        response = JukeboxResponse(
            mode="spatial",
            datasetId=request.datasetId,
            variable=request.variable,
            unit=var_info["unit"],
            displayUnit=resolved_display_unit,
            dataType=meta["dataType"],
            isMock=False,
            normalization=norm_meta,
            points=points,
            provenance=provenance,
        )

        # Cache response
        app_cache.set(cache_key, response.model_dump(), dataset_id=request.datasetId)
        return response


spatial_query_service = SpatialQueryService()

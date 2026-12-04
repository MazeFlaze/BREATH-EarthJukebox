from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Body, Header, HTTPException, Path, Query, Response

from ...api.schemas.dataset_metadata_schema import (
    DatasetSummary,
    VariableMeta,
    DatasetAvailability,
    DatasetSyncRequest,
    DatasetSyncStatus,
)
from ...providers.geos_cf import GEOSCFProvider
from ...services.catalog_grid_service import (
    RASTER_SUPPORTED_VARIABLES,
    _normalize_utc_iso,
    catalog_grid_service,
)
from ...services.data_service import backend_data_service
from ...services.nasa_sync_service import nasa_auto_sync_service

router = APIRouter(prefix="/datasets", tags=["Dataset Metadata"])
geos_cf_provider = GEOSCFProvider()


@router.get("", response_model=List[DatasetSummary], summary="List Available Datasets")
def list_datasets():
    """Returns all available atmospheric products in the system."""
    geos_meta = geos_cf_provider.get_source_metadata()
    datasets = [
        DatasetSummary(
            id=geos_meta["datasetId"],
            title="NASA GMAO GEOS-CF Composition Analysis v2",
            provider=geos_meta["provider"],
            product=geos_meta["product"],
            version=geos_meta["productVersion"],
            dataType=geos_meta["dataType"],
            temporalResolution=geos_meta["temporalResolution"],
            spatialResolution=geos_meta["spatialResolution"],
            isMock=False,
        ),
        DatasetSummary(
            id="nasa-svs5533-geos-cf-2024",
            title="NASA SVS 5533: GEOS-CF Air Quality & Wildfire Transport (July - August 2024)",
            provider="NASA GMAO & SVS",
            product="SVS-5533-Events",
            version="1.0.0-prototype",
            dataType="prototype_demonstration",
            temporalResolution="event-based",
            spatialResolution="regional-transboundary",
            isMock=True,
        ),
        DatasetSummary(
            id="mock-nasa-aod-series-2026",
            title="Aerosol Optical Depth (AOD 550nm) Prototype Series",
            provider="NASA Earthdata MODIS (Modeled)",
            product="MODIS-AOD-550nm",
            version="0.1.0-mock",
            dataType="prototype_demonstration",
            temporalResolution="daily",
            spatialResolution="global-prototype",
            isMock=True,
        ),
    ]
    return datasets


@router.get("/{dataset_id}/variables", response_model=List[VariableMeta], summary="List Dataset Variables")
def get_dataset_variables(
    dataset_id: str = Path(..., description="Unique dataset identifier"),
):
    """Lists available variables, physical units, and descriptions for a dataset."""
    if dataset_id == geos_cf_provider.DATASET_ID:
        vars_dict = geos_cf_provider.list_variables()
        return [
            VariableMeta(
                variable=code,
                name=info["name"],
                unit=info["unit"],
                displayUnit=info["display_unit"],
                description=info["description"],
                type=info["type"],
            )
            for code, info in vars_dict.items()
        ]
    elif dataset_id == "nasa-svs5533-geos-cf-2024":
        return [
            VariableMeta(
                variable="PM25",
                name="Particulate Matter (PM2.5)",
                unit="ug m-3",
                displayUnit="µg/m³",
                description="Surface Particulate Matter <= 2.5 µm (Synthetic Prototype)",
                type="mass_concentration",
            )
        ]
    elif dataset_id == "mock-nasa-aod-series-2026":
        return [
            VariableMeta(
                variable="AOD",
                name="Aerosol Optical Depth (550nm)",
                unit="dimensionless",
                displayUnit="dimensionless",
                description="Total atmospheric column light extinction (dimensionless)",
                type="optical_depth",
            )
        ]
    else:
        raise HTTPException(status_code=404, detail=f"Dataset '{dataset_id}' not found.")


@router.get("/{dataset_id}/availability", response_model=DatasetAvailability, summary="Get Dataset Availability")
def get_dataset_availability(
    dataset_id: str = Path(..., description="Unique dataset identifier"),
):
    """Returns available temporal range and timestamps for a dataset."""
    if dataset_id != geos_cf_provider.DATASET_ID:
        # Check in memory datasets
        if dataset_id == "nasa-svs5533-geos-cf-2024":
            ds = backend_data_service.get_dataset("svs5533") or backend_data_service.get_dataset("air_quality")
            times = [o.timestamp for o in ds.observations] if ds else []
            return DatasetAvailability(
                datasetId=dataset_id,
                availableTimes=times,
                timeRange={"start": times[0] if times else None, "end": times[-1] if times else None},
                totalGranules=len(times),
            )
        elif dataset_id == "mock-nasa-aod-series-2026":
            ds = backend_data_service.get_dataset("aod")
            times = [o.timestamp for o in ds.observations] if ds else []
            return DatasetAvailability(
                datasetId=dataset_id,
                availableTimes=times,
                timeRange={"start": times[0] if times else None, "end": times[-1] if times else None},
                totalGranules=len(times),
            )
        raise HTTPException(status_code=404, detail=f"Dataset '{dataset_id}' not found.")

    available_times = geos_cf_provider.list_available_times()
    start_time = available_times[0] if available_times else None
    end_time = available_times[-1] if available_times else None

    return DatasetAvailability(
        datasetId=dataset_id,
        availableTimes=available_times,
        timeRange={"start": start_time, "end": end_time},
        totalGranules=len(available_times),
    )


@router.post("/{dataset_id}/sync", response_model=DatasetSyncStatus, summary="Trigger Live NASA GEOS-CF Sync")
def trigger_dataset_sync(
    dataset_id: str = Path(..., description="Unique dataset identifier"),
    request: Optional[DatasetSyncRequest] = Body(default=None),
):
    """Probes NASA NCCS DataShare backward for the latest available GEOS-CF v2 granules and syncs local storage."""
    opts = request or DatasetSyncRequest()
    return nasa_auto_sync_service.trigger_sync(
        dataset_id=dataset_id,
        latest_hours=opts.latestHours,
        step_hours=opts.stepHours,
        max_probe_hours=opts.maxProbeHours,
        scientific_only=opts.scientificOnly,
        background=opts.background,
    )


@router.get("/{dataset_id}/sync/status", response_model=DatasetSyncStatus, summary="Get NASA GEOS-CF Sync Status")
def get_dataset_sync_status(
    dataset_id: str = Path(..., description="Unique dataset identifier"),
):
    """Returns current live sync state, progress counters, and available timestamps."""
    return nasa_auto_sync_service.get_status(dataset_id=dataset_id)


@router.get("/{dataset_id}/raster", summary="Get Quantized Binary Raster Grid")
def get_dataset_raster(
    dataset_id: str = Path(..., description="Unique dataset identifier"),
    variable: str = Query(..., description="Atmosphere variable (PM25_RH35, NO2, O3, CO, SO2)"),
    timestamp: str = Query(..., description="ISO 8601 UTC midpoint timestamp (e.g. 2026-12-03T05:30:00Z)"),
    stride: int = Query(default=2, ge=1, le=4, description="Grid subsampling stride (2 -> 720x361)"),
    if_none_match: Optional[str] = Header(default=None, alias="If-None-Match"),
):
    """Serves a quantized uint8 EPSG:4326 north-first grid (0..254 normalized, 255=NaN) from the verified catalog."""
    if dataset_id != geos_cf_provider.DATASET_ID:
        raise HTTPException(status_code=404, detail=f"Dataset '{dataset_id}' not found.")

    var_upper = variable.strip().upper()
    if var_upper not in RASTER_SUPPORTED_VARIABLES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unsupported raster variable '{variable}'. Supported: {list(RASTER_SUPPORTED_VARIABLES)}. "
                "Note: AOD is dimensionless and never substituted with PM2.5."
            ),
        )

    normalized_ts = _normalize_utc_iso(timestamp)
    if normalized_ts is None:
        raise HTTPException(status_code=422, detail=f"Invalid ISO UTC timestamp '{timestamp}'.")

    raster = catalog_grid_service.export_quantized_raster(normalized_ts, var_upper, stride=stride)
    if raster is None:
        raise HTTPException(
            status_code=404,
            detail=f"No verified catalog raster found for {var_upper} at {normalized_ts}.",
        )

    headers = {
        "ETag": str(raster["etag"]),
        "Cache-Control": "public, max-age=3600",
        "X-Grid-Width": str(raster["width"]),
        "X-Grid-Height": str(raster["height"]),
        "X-Source-Timestamp": str(raster["timestamp"]),
        "X-Source-Sha256": str(raster["sha256"]),
        "X-Variable": str(raster["variable"]),
        "X-Stride": str(raster["stride"]),
    }

    if if_none_match:
        cleaned_inm = if_none_match.strip()
        if cleaned_inm.startswith("W/"):
            cleaned_inm = cleaned_inm[2:].strip()
        etag_val = str(raster["etag"])
        if cleaned_inm == etag_val or cleaned_inm.strip('"') == etag_val.strip('"'):
            return Response(status_code=304, headers=headers)

    return Response(
        content=raster["data"],
        media_type="application/octet-stream",
        headers=headers,
    )

from typing import List, Dict, Any, Optional, Literal
from pydantic import BaseModel, Field


class VariableMeta(BaseModel):
    """Metadata for an atmospheric variable."""
    variable: str = Field(..., description="Variable code (e.g. 'PM25_RH35')")
    name: str = Field(..., description="Human-readable variable title")
    unit: str = Field(..., description="Physical unit in NetCDF")
    displayUnit: str = Field(..., description="Formatted display unit (e.g. 'µg/m³')")
    description: str = Field(..., description="Scientific description")
    type: str = Field(..., description="Variable type ('mass_concentration' or 'mole_fraction')")


class DatasetSummary(BaseModel):
    """Summary of an available atmospheric dataset."""
    id: str = Field(..., description="Dataset identifier")
    title: str = Field(..., description="Title")
    provider: str = Field(..., description="NASA scientific body")
    product: str = Field(..., description="NASA product name")
    version: str = Field(..., description="Product version")
    dataType: str = Field(..., description="Classification (model_analysis vs satellite_observation)")
    temporalResolution: str = Field(..., description="Temporal cadence")
    spatialResolution: str = Field(..., description="Spatial grid")
    isMock: bool = Field(False, description="Whether dataset is synthetic prototype")


class DatasetAvailability(BaseModel):
    """Temporal and spatial coverage of a dataset."""
    datasetId: str = Field(..., description="Dataset identifier")
    availableTimes: List[str] = Field(..., description="List of available UTC ISO timestamps")
    timeRange: Dict[str, Optional[str]] = Field(..., description="Start and end of available temporal window")
    totalGranules: int = Field(..., description="Number of locally or cataloged granules")


class LocationItem(BaseModel):
    """A preset or saved geographic location."""
    id: str = Field(..., description="Location code")
    name: str = Field(..., description="City or region name")
    lat: float = Field(..., description="Latitude")
    lon: float = Field(..., description="Longitude")
    region: str = Field(..., description="Continental / geopolitical region")
    isPreset: bool = Field(True, description="Whether location is a system preset")


class DatasetSyncRequest(BaseModel):
    """Optional parameters when triggering a live NASA GEOS-CF dataset sync."""
    latestHours: Optional[int] = Field(None, ge=1, le=72, description="Target number of latest verified granules to sync")
    stepHours: Optional[int] = Field(None, ge=1, le=24, description="Temporal stride in hours between synced granules")
    maxProbeHours: int = Field(72, ge=1, le=168, description="Maximum hours to probe backward from current UTC")
    scientificOnly: bool = Field(True, description="Export scientific native float32 detail without legacy snapshot PNGs")
    background: bool = Field(True, description="Run sync asynchronously in background thread")


class DatasetSyncStatus(BaseModel):
    """Live progress and availability status of the NASA GEOS-CF auto-sync pipeline."""
    datasetId: str = Field("geos-cf-v2-aqc", description="Dataset identifier")
    state: Literal["idle", "probing", "downloading", "indexing", "completed", "error"] = Field(
        "idle", description="Current sync lifecycle state"
    )
    progressCompleted: int = Field(0, ge=0, description="Number of granules processed in current/last sync run")
    progressTotal: int = Field(0, ge=0, description="Target number of granules in current/last sync run")
    latestTimestampUtc: Optional[str] = Field(None, description="Newest available UTC ISO timestamp")
    availableTimes: List[str] = Field(default_factory=list, description="Sorted list of available UTC ISO timestamps")
    lastSyncedAt: Optional[str] = Field(None, description="UTC ISO timestamp when sync last completed")
    lastError: Optional[str] = Field(None, description="Last error message if state is 'error'")
    ingestedCount: int = Field(0, ge=0, description="Number of granules newly downloaded/ingested")
    skippedCount: int = Field(0, ge=0, description="Number of granules already cached locally")
    syncMode: Optional[Literal["catalog_readonly", "local_write"]] = Field(
        None, description="Effective sync mode ('catalog_readonly' on production ReadOnly mounts or 'local_write' locally)"
    )
    catalogGeneratedAt: Optional[str] = Field(
        None, description="UTC ISO timestamp from the mounted verified catalog index.json"
    )

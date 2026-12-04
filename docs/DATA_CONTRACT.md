# BREATHE – Shared Data & API Contract

> **Primary Owners:** N01 (Data Engineering), N02 (Scientific Research), & N04 (Frontend)  
> **Status:** Production Interface Specification (`v2.1.0` — Fullstack Runtime Proxy + GEOS-CF v2 Pipeline)

---

## 1. Overview & Core Scientific Invariants

This contract governs every payload exchanged across the **Python FastAPI Backend**, the **Next.js App Router API Proxy** (`/api/v1/[...path]`), the **Client Web Audio Sonification Engine**, and **Static Offline NASA GEOS-CF v2 Fallback Assets**.

### Scientific & Engineering Rules
1. **Strict Physical Separation (`AOD` $\neq$ `AQI` $\neq$ `PM2.5`):**
   - **Aerosol Optical Depth (AOD 550nm)** is **dimensionless** column light extinction and must never be conflated with Air Quality Index (**AQI**) or ground-level mass concentration (**PM2.5** in `µg/m³`).
   - Trace gases (`NO2`, `O3`, `SO2`, `CO`) are stored natively in GEOS-CF v2 NetCDF-4 files as `mol mol-1` and converted for human display/sonification via `1e9` (`ppbv`).
2. **Explicit Provenance & Mock Flagging:**
   - Verified NASA GMAO GEOS-CF v2 observations and NetCDF-4 queries MUST carry `isMock: false`.
   - Synthetic development/prototype datasets MUST carry `isMock: true`.
3. **UTC Time & Spatial Projection Integrity:**
   - All timestamps follow ISO 8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`, centered at `:30Z` for hourly GEOS-CF `tavg_1hr` granules).
   - GEOS-CF v2 offline equirectangular PNG overlays strictly cover `EPSG:4326` `[-180, 180] x [-90, 90]` at `1920x1080` so `(lat, lon)` pixel lookup matches backend NetCDF-4 grid cell sampling.

---

## 2. Schema Definitions (TypeScript & Pydantic v2)

### A. Observation & Dataset Catalog (`observation_schema.py` ↔ `observation.ts` / `dataset.ts`)

| Model | Fields | Source File |
| :--- | :--- | :--- |
| `Observation` / `ObservationSchema` | `id`, `timestamp`, `imageUrl`, `offlineImageUrl?`, `value`, `unit`, `variable`, `description`, `isMock`, `coordinates { lat, lon, regionName }`, `provenance { satellite, instrument, processingLevel, citationUrl }` | `backend/src/api/schemas/observation_schema.py`, `frontend/src/types/observation.ts` |
| `Dataset` / `DatasetSchema` | `id`, `title`, `source`, `sourceUrl`, `variable`, `unit`, `description`, `observations[]`, `isMock`, `range { min, max }` | `backend/src/api/schemas/observation_schema.py`, `frontend/src/types/dataset.ts` |

### B. Dataset Metadata, Availability, Auto-Sync & Locations (`dataset_metadata_schema.py` ↔ `backendApi.ts`)

| Schema | Key Fields | Purpose |
| :--- | :--- | :--- |
| `DatasetSummary` | `id`, `title`, `provider`, `product`, `version`, `dataType`, `temporalResolution`, `spatialResolution`, `isMock` | Catalog of live (`geos-cf-v2-aqc`) and prototype datasets |
| `VariableMeta` | `variable`, `name`, `unit`, `displayUnit`, `description`, `type` | Unit & physical meaning lookup (`displayUnit: "ppbv"` for trace gases) |
| `DatasetAvailability` | `datasetId`, `availableTimes: string[]`, `timeRange: { start, end }`, `totalGranules: number` | Active UTC timestamps merged from mounted verified catalog (`GEOS_CF_CATALOG_ROOT`) and local storage (`NASA_ARCHIVE_ROOT` + `DATA_STORAGE_ROOT`) |
| `DatasetSyncRequest` | `latestHours?`, `stepHours?`, `scientificOnly?`, `background?` | Parameters for on-demand local sync (`local_write`) or read-only catalog refresh (`catalog_readonly`) |
| `DatasetSyncStatus` | `datasetId`, `state ("idle" \| "probing" \| "downloading" \| "indexing" \| "completed" \| "error")`, `progressCompleted`, `progressTotal`, `latestTimestampUtc`, `availableTimes`, `lastSyncedAt`, `lastError`, `ingestedCount`, `skippedCount`, `syncMode?`, `catalogGeneratedAt?` | Real-time telemetry for NASA catalog status & Auto-Sync |
| `LocationItem` | `id`, `name`, `lat`, `lon`, `region`, `isPreset` | Global preset stations & saved spatial anchors |

### C. Spatial, Temporal & Region Jukebox (`jukebox_schema.py` ↔ `geosCfRaster.ts` / `backendApi.ts`)

| Schema | Key Fields | Purpose |
| :--- | :--- | :--- |
| `SpatialJukeboxRequest` | `datasetId`, `timestamp`, `variable`, `locations[]`, `normalizationMethod` | Spatial scan across ordered cities/points at one timestamp |
| `TemporalJukeboxQuery` | Query params: `dataset_id`, `lat`, `lon`, `variable`, `start`, `end`, `interval`, `normalization_method`, `offline_only` | Single-location diurnal time series (`GET /api/v1/jukebox/temporal`) |
| `JukeboxResponse` | `mode ("spatial" \| "temporal")`, `datasetId`, `variable`, `unit`, `displayUnit`, `dataType`, `isMock`, `normalization`, `points[]`, `provenance { provider, sourceUrl, productVersion, spatialResolution, temporalResolution, sourceName? }` | Playlist points with `value`, `displayValue`, `displayUnit`, `normalizedValue [0..1]`, `requestedCoordinates`, `gridCoordinates`, `quality` |
| `RegionJukeboxRequest` | `datasetId`, `timestamp`, `variable`, `bounds { latMin, latMax, lonMin, lonMax }`, `center?`, `deltaDeg?`, `polygon?`, `polygons?`, `includeSeries`, `seriesStepHours`, `normalizationMethod` | Single-ROI drag-box / country border / MultiPolygon spatial aggregation |
| `RegionJukeboxResponse` | `mode ("region")`, `maskMode ("bounds" \| "polygon")`, `datasetId`, `variable`, `timestamp`, `unit`, `displayUnit`, `dataType`, `isMock`, `bounds`, `normalization`, `summary { min, mean, p90, max, display*, normalized*, validCount, missingCount, totalCount, snappedToNearest, tierRatios }`, `series?`, `seriesTimestamps?`, `provenance` | Powers Explore/Studio `RegionStats` & diurnal audio curve (`series`) |

---

## 3. Atmospheric Variables & Unit Calibration (`geos_cf.py`, `observation_normalizer.py` & `render_geos_cf_maps.py`)

| Variable Code | Display Name | Native Unit | Display Unit (`factor`) | Colormap Calibration `[vmin, vmax]` |
| :--- | :--- | :--- | :--- | :--- |
| `PM25_RH35` | Surface Particulate Matter (≤ 2.5 µm, RH 35%) | `ug m-3` | `µg/m³` (`× 1`) | `inferno` `[0.0, 150.0]` |
| `PM10_RH35` | Surface Coarse Particulate Matter (≤ 10 µm, RH 35%) | `ug m-3` | `µg/m³` (`× 1`) | `[0.0, 500.0]` (Jukebox & Scientific Session) |
| `NO2` | Nitrogen Dioxide (`NO2`) | `mol mol-1` | `ppbv` (`× 1e9`) | `magma` `[0.0, 45.0]` |
| `O3` | Tropospheric Ozone (`O3`) | `mol mol-1` | `ppbv` (`× 1e9`) | `viridis` `[10.0, 50.0]` |
| `CO` | Carbon Monoxide (`CO`) | `mol mol-1` | `ppbv` (`× 1e9`) *(Jukebox/Maps)*; `ppmv` (`× 1e6`) *(Scientific Session `/api/v1/scientific/*`)* | `cividis` `[50.0, 600.0]` (`ppbv`) |
| `SO2` | Sulfur Dioxide (`SO2`) | `mol mol-1` | `ppbv` (`× 1e9`) | `plasma` `[0.0, 25.0]` |
| `AOD` *(independent)* | Aerosol Optical Depth (550 nm) | `dimensionless` | `dimensionless` (`× 1`) | Never substituted for `PM25_RH35` |

---

## 4. Backend REST API Endpoints (`/api/v1`)

| Method & Path | Request / Query | Response Model | Frontend Consumer |
| :--- | :--- | :--- | :--- |
| `GET /api/v1/health` | — | `BackendHealthStatus` (`status`, `dataset_loaded`, `observations_count`, `active_variable`) | `BreatheContext.tsx` (`checkBackendHealth`) |
| `GET /api/v1/datasets` | — | `List[DatasetSummary]` | `backendApi.ts` (`fetchDatasets`) |
| `GET /api/v1/datasets/{dataset_id}/variables` | `dataset_id` | `List[VariableMeta]` | `backendApi.ts` (`fetchDatasetVariables`) |
| `GET /api/v1/datasets/{dataset_id}/availability` | `dataset_id` | `DatasetAvailability` | `BreatheContext.tsx` (`fetchDatasetAvailability`), `learn/page.tsx` |
| `GET /api/v1/datasets/{dataset_id}/raster` | `variable`, `timestamp`, `stride` (`1..4`, default `2`) | `application/octet-stream` (`uint8` `0..254` = `[0,1]`, `255` = NaN; headers `X-Grid-Width`, `X-Grid-Height`, `X-Source-Timestamp`, `X-Source-Sha256`, `ETag`) | `raster-tile-worker.js`, `geosCfRaster.ts`, `MapScanOverlay.tsx` |
| `POST /api/v1/datasets/{dataset_id}/sync` | `DatasetSyncRequest` (`latestHours`, `stepHours`, `scientificOnly`, `background`) | `DatasetSyncStatus` | `BreatheContext.tsx` (`syncNasaData`) / `backendApi.ts` (`triggerDatasetSync`) |
| `GET /api/v1/datasets/{dataset_id}/sync/status` | `dataset_id` | `DatasetSyncStatus` | `BreatheContext.tsx` (`syncNasaData`) / `backendApi.ts` (`fetchDatasetSyncStatus`) |
| `GET /api/v1/locations` | — | `List[LocationItem]` | `BreatheContext.tsx` (`fetchBackendLocations`) |
| `POST /api/v1/jukebox/spatial` | `SpatialJukeboxRequest` | `JukeboxResponse` (`mode="spatial"`) | `backendApi.ts` (`fetchSpatialJukebox`) |
| `GET /api/v1/jukebox/temporal` | `lat`, `lon`, `variable`, `start`, `end`, `interval` | `JukeboxResponse` (`mode="temporal"`) | `geosCfRaster.ts` (`samplePointSeries`) for Learning Lab |
| `POST /api/v1/jukebox/region` | `RegionJukeboxRequest` | `RegionJukeboxResponse` | `geosCfRaster.ts` (`fetchBackendRegionStats`, `samplePolygonSeries`) |
| `GET /api/v1/observations/air-quality` | — | `DatasetSchema` (prefers verified `geos_cf_offline_maps.json` when available) | `dataService.ts` (`getDataset`) |
| `GET /api/v1/observations/aod` | — | `DatasetSchema` | `dataService.ts` AOD fallback |
| `GET /api/v1/scientific/catalog` | — | `GeosCfCatalog` (`geos-cf-local-catalog-v1`) | `scientificSession.ts` (`scientificCatalog`) |
| `POST /api/v1/scientific/sessions` | `SessionRequest` (`breathe-session-request-v1`) | `SessionPlan` (`breathe-session-plan-v1`) | `scientificSession.ts` (`prepareScientificSession`) |
| `POST /api/v1/scientific/frames` | `FrameRequest` | `FrameView` (`breathe-frame-view-v1`) | `scientificSession.ts` (`scientificFrame`) |
| `GET /api/v1/scientific/sessions/{id}/views/{slot}` | `id`, `slot` | `FrameView` (`breathe-frame-view-v1`) | Convenience view endpoint (410 after expiry) |

---

## 5. Runtime Proxy, Resilience & Offline Asset Policy

1. **Same-Origin Next.js Proxy (`frontend/src/app/api/v1/[...path]/route.ts`):**
   - Browser clients default to relative `/api/v1/...` calls when `NEXT_PUBLIC_BACKEND_URL` / `NEXT_PUBLIC_API_URL` are unset.
   - Next.js server routes `/api/v1/*` at runtime to `BACKEND_API_URL` (Docker Compose: `http://backend:8000`; Azure Container Apps: `https://<backend-fqdn>`; local default: `http://localhost:8000`), avoiding build-time URL lock-in and CORS fragility.
   - Setting `NEXT_PUBLIC_BACKEND_URL` explicitly bypasses the proxy cleanly when direct browser-to-API access is desired.
2. **Offline Fallback & Circuit Breaker (`geosCfRaster.ts`):**
   - `fetchBackendRegionStats` (3500 ms timeout), `samplePolygonSeries` (5000 ms timeout), live raster overlay tiles (`breathe-earth://overlay/...`), and `loadLayerScalarGrid` (`MapScanOverlay`) query the live backend (`/datasets/geos-cf-v2-aqc/raster` or `/jukebox/region`) first and enter a 30 s cooldown upon backend error/timeout, automatically falling back to committed 1920x1080 equirectangular PNGs indexed by `frontend/public/images/geos-cf/manifest.json`.
   - `samplePointSeries` / `samplePointSeriesDetailed` accepts an optional dynamic 24h `{ start, end }` window (used by Learning Lab `/learn`) and falls back seamlessly to bundled `2026-11-12` offline PNG pixel sampling.
3. **Data Pipeline & Repository Asset Governance (`backend/scripts/run_data_pipeline.py`):**
   - Unified orchestrator discovers the latest available NASA NCCS GEOS-CF v2 UTC date (`--date latest`), ingests NetCDF-4 granules into SQLite/PostgreSQL, refreshes `backend/src/data/eda_outputs/eda_summary_metrics.json`, and updates offline PNG maps (`render_geos_cf_maps.py`).
   - Heavy NetCDF-4 binaries (`*.nc4`) and regenerable EDA plots (`backend/src/data/eda_outputs/*.png`) are gitignored; the 40 equirectangular map PNGs (`frontend/public/images/geos-cf/*.png`) remain committed to preserve instant offline M4 map/sonification operation.

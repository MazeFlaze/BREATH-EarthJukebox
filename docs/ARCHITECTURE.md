# BREATHE – System Architecture

This document describes the decoupled architectural foundation of **BREATHE**, detailing the separation of concerns between the **Next.js Frontend** and the **Python FastAPI Backend**, their communication interfaces, and ownership across the 6 hackathon workstreams.

---

## 1. High-Level Architectural Diagram

```mermaid
flowchart TD
    subgraph NASAData["NASA Earth Observation Providers"]
        NCCS["NASA NCCS GEOS-CF v2 Archive & OPeNDAP"]
        GIBS["NASA GIBS (WMTS Tiles)"]
        CMR["NASA Earthdata CMR API"]
    end

    subgraph BackendModule["backend/ (Python 3.12 + FastAPI + xarray/NetCDF4 + SQLAlchemy)"]
        Archive["NASA_ARCHIVE_ROOT & DATA_STORAGE_ROOT (.nc4)"]
        CatalogRoot["GEOS_CF_CATALOG_ROOT (detail.json + native-*.f32)"]
        AutoSync["NasaAutoSyncService (/api/v1/datasets/{id}/sync)"]
        Processors["NetCDFProcessor, ObservationNormalizer & ScientificSessionProcessor"]
        QueryServices["Spatial, Temporal, Region & ScientificSession Services"]
        Database["Neon Serverless PostgreSQL / SQLite Fallback"]
        FastAPI["FastAPI REST API (/api/v1)"]

        NCCS --> AutoSync
        AutoSync --> Archive
        AutoSync --> CatalogRoot
        AutoSync --> Database
        Archive --> Processors
        CatalogRoot --> QueryServices
        Processors --> QueryServices
        Database <--> QueryServices
        QueryServices --> FastAPI
    end

    subgraph FrontendModule["frontend/ (Next.js 14 App Router + TypeScript + MapLibre + Web Audio)"]
        ApiProxy["Next.js Runtime Proxy (/api/v1/[...path]/route.ts)"]
        BackendApiTS["backendApi.ts, dataService.ts & scientificSession.ts"]
        OfflineAssets["public/images/geos-cf/*.png & src/data/observations.json"]
        RasterEngine["geosCfRaster.ts + Web Worker Tile Pool"]
        Contexts["BreatheContext.tsx & ScientificSessionContext.tsx"]
        Routes["/explore, /explore/region, /studio, /gallery, /learn"]
        AudioEngine["sonificationService.ts + GeosCfStreamAudio (AudioWorklet)"]

        FastAPI <== "BACKEND_API_URL" ==> ApiProxy
        ApiProxy <== "Same-Origin /api/v1/*" ==> BackendApiTS
        OfflineAssets --> RasterEngine
        BackendApiTS --> RasterEngine
        BackendApiTS --> Contexts
        RasterEngine --> Contexts
        Contexts --> Routes
        Routes --> AudioEngine
    end
```

---

## 2. Directory Structure

```text
BREATHE-EarthJukebox/
├── frontend/                   # Frontend Client (Next.js 14 Standalone, React 18, Web Audio)
│   ├── public/                 # GEOS-CF equirectangular PNGs, AudioWorklet modules, raster worker
│   ├── src/
│   │   ├── app/                # App Router (/explore, /studio, /gallery, /learn, /api/v1/[...path])
│   │   ├── components/         # breathe/ (GeoMap, MapScanOverlay, SharedUI), scientific/, landing/
│   │   ├── context/            # BreatheContext.tsx, ScientificSessionContext.tsx
│   │   ├── hooks/              # useSonification.ts
│   │   ├── services/           # backendApi.ts, dataService.ts, scientificSession.ts, sonificationService.ts
│   │   ├── types/              # breathe.ts, scientificSession.ts, geosCfDetail.ts, observation.ts, audio.ts
│   │   ├── data/               # observations.json (Verified GEOS-CF v2 offline M4 dataset)
│   │   └── lib/                # geosCfRaster.ts, breatheData.ts, worldBoundaries.ts, antimeridian.ts
│   ├── tests/                  # Contract, proxy, raster, map lock, and boundary test suites
│   ├── scripts/                # test runners & scientific parity fixtures
│   ├── Dockerfile
│   └── package.json
│
├── backend/                    # Scientific Backend (FastAPI, xarray, NetCDF4, SQLAlchemy, Psycopg 3)
│   ├── src/
│   │   ├── api/
│   │   │   ├── routes/         # health.py, datasets.py, locations.py, jukebox.py, observations.py, scientific_sessions.py
│   │   │   └── schemas/        # dataset_metadata_schema.py, jukebox_schema.py, observation_schema.py, scientific_session_schema.py
│   │   ├── core/               # config.py, database.py, cache.py
│   │   ├── models/             # entities.py (Location, DatasetSource, DatasetAsset, ObservationSample)
│   │   ├── providers/          # geos_cf.py, geos_cf_provenance.py
│   │   ├── processors/         # netcdf_processor.py, observation_normalizer.py, scientific_session_processor.py
│   │   ├── repositories/       # dataset_repository.py, location_repository.py, observation_repository.py
│   │   ├── services/           # nasa_sync_service.py, region/spatial/temporal_query_service.py, scientific_session_service.py
│   │   └── main.py             # FastAPI entrypoint, CORS & optional auto-sync background lifespan
│   ├── tests/                  # Pytest suite (API, NetCDF, polygon masking, scientific sessions, auto-sync)
│   ├── scripts/                # run_data_pipeline.py, sync_verified_catalog.py, ingest_geos_cf.py, render_geos_cf_maps.py
│   ├── Dockerfile
│   └── pyproject.toml
│
├── docs/                       # Shared Architecture & Interface Contracts
│   ├── ARCHITECTURE.md         # This document
│   ├── DATA_CONTRACT.md        # Fullstack API & schema contract
│   ├── DATA_PIPELINE_API_SPEC.md # GEOS-CF v2 data pipeline, Jukebox & Auto-Sync API spec
│   ├── SCIENTIFIC_SESSION_CONTRACT.md # Verified native-grid scientific session contract
│   └── SONIFICATION_CONTRACT.md # Web Audio synthesizer & AudioWorklet contract
│
├── docker-compose.yml
├── scripts/deploy-azure.sh
└── package.json
```

---

## 3. Workstream Decoupling & Module Ownership

| Workstream | Role | Primary Directory | Ownership Rules |
| :--- | :--- | :--- | :--- |
| **N01 – Data Engineering** | NASA GEOS-CF v2 retrieval, NetCDF-4 ingestion, Auto-Sync & Jukebox APIs | `backend/` | Owns Python providers, processors, schemas, and FastAPI routes. |
| **N02 – Scientific Research** | Physical unit calibration (`ppbv`, `µg/m³`), cosine-lat weighting, EDA | `docs/`, `backend/src/processors/` | Validates `PM25_RH35` $\ne$ `AOD` $\ne$ `AQI`, verifies unit conversions. |
| **N03 – Sonification** | Web Audio sequencer, 2D spatial scan chimes & Scientific AudioWorklet | `frontend/src/services/sonificationService.ts`, `geosCfStreamAudio.ts` | Controls client-side Web Audio synthesis and shared `AudioContext`. |
| **N04 – Frontend Development** | 3D/2D MapLibre workspace (`/explore`, `/studio`), timeline, Live NASA Sync UI | `frontend/src/` | Connects UI components to `BreatheContext`, `ScientificSessionContext`, and `/api/v1` proxy. |
| **N05 – UI/UX & Storytelling** | Visual direction, equirectangular colormaps, Gallery & Learning Lab | `frontend/public/`, `frontend/src/app/` | Curates visual textures, map colormaps, and editorial layouts. |
| **N06 – Integration & QA** | Cross-stack contracts, runtime proxy, Docker/Azure CI/CD, security | Root configs, `docs/`, `.github/workflows/` | Enforces contracts, secret scanning, and deployment pipelines. |

---

## 4. Communication & Integration Protocol

1. **Same-Origin Next.js Runtime Proxy (`/api/v1/[...path]/route.ts`):**
   - Browser clients default to relative `/api/v1/...` requests when `NEXT_PUBLIC_BACKEND_URL` is unset.
   - The Next.js server forwards `/api/v1/*` at runtime to `BACKEND_API_URL` (`http://backend:8000` in Docker Compose, `https://<backend-fqdn>` on Azure Container Apps, or `http://localhost:8000` in local dev).
2. **Live NASA Auto-Sync & Dynamic Timeline (`CatalogGridService` & `NasaAutoSyncService` ↔ `BreatheContext.tsx`):**
   - On production Azure Container Apps (`NASA_SYNC_MODE=catalog_readonly`), a scheduled GitHub Actions workflow (`sync-verified-catalog.yml`, cron every 12h at `37 3,15 * * *` UTC) probes NASA NCCS DataShare for the newest 24h `:30Z` granules, merges into a **48h rolling catalog** on the Azure File Share (`geos-cf-catalog`), and syncs 15-day preset city samples to Neon PostgreSQL.
   - `ScientificCatalog` and `CatalogGridService` read locally from `GEOS_CF_CATALOG_ROOT` when mounted (Standard ACA / local dev) or transparently over HTTPS (`SharedKey` via `secretref`) from Azure Files on ACA Express environments with bounded `/tmp` LRU caching (256 MB) and 60s `index.json` TTL.
   - `CatalogGridService` exposes SHA-256-verified `native-*.f32` grids directly to `/api/v1/datasets/{id}/availability`, `/api/v1/datasets/{id}/raster` (quantized `uint8` `720×361` stream with `ETag`/`GZip` for off-thread `raster-tile-worker.js` MapLibre tiles & `MapScanOverlay` 2D acoustic sweeps), and `/api/v1/jukebox/{region,spatial,temporal}` (including Learning Lab's dynamic 24h window) so live visual, acoustic, and statistical views share exact timestamp alignment.
   - Users can trigger `POST /api/v1/datasets/geos-cf-v2-aqc/sync` (**"Sync NASA Live"** locally or **"Refresh NASA"** in `catalog_readonly` production mode to invalidate caches and reload the latest `index.json`).
   - `BreatheContext` polls `GET /api/v1/datasets/geos-cf-v2-aqc/sync/status` and binds `availableTimestamps` from `GET /api/v1/datasets/geos-cf-v2-aqc/availability` to the active timeline.
3. **Offline Fallback & Circuit Breaker (`geosCfRaster.ts` & `dataService.ts`):**
   - `fetchBackendRegionStats`, `samplePolygonSeries`, and `samplePointSeries` query `/api/v1/jukebox/region` and `/api/v1/jukebox/temporal` first. On network failure or timeout, a 30-second circuit breaker activates and seamlessly samples the committed 1920×1080 equirectangular GEOS-CF v2 PNGs (`frontend/public/images/geos-cf/*.png`).
   - `dataService.ts` queries `/api/v1/observations/air-quality` (preferring verified `geos_cf_offline_maps.json` over synthetic prototype data) and never downgrades a verified `isMock: false` dataset to a mock dataset.

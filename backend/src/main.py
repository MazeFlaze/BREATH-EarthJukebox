import asyncio
import os
import sys
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from .api.routes.health import router as health_router
from .api.routes.observations import router as observations_router
from .api.routes.jukebox import router as jukebox_router
from .api.routes.datasets import router as datasets_router
from .api.routes.locations import router as locations_router
from .api.routes.scientific_sessions import router as scientific_sessions_router
from .core.config import settings
from .core.database import init_db
from .services.nasa_sync_service import nasa_auto_sync_service
from .utils.logger import logger


async def _periodic_nasa_sync_loop() -> None:
    """Background loop that periodically syncs latest NASA GEOS-CF granules when enabled."""
    interval_seconds = max(1, int(settings.NASA_AUTO_SYNC_INTERVAL_MINUTES)) * 60
    while True:
        try:
            logger.info("Starting scheduled NASA GEOS-CF background sync...")
            nasa_auto_sync_service.trigger_sync(background=True)
        except Exception as exc:
            logger.warning(f"Scheduled NASA sync trigger warning: {exc}")
        await asyncio.sleep(interval_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown lifecycle management."""
    logger.info("Initializing BREATHE database and models...")
    try:
        init_db()
    except Exception as e:
        logger.warning(f"Database initialization notice: {e}")

    sync_task: asyncio.Task | None = None
    if settings.NASA_AUTO_SYNC_ENABLED:
        sync_task = asyncio.create_task(_periodic_nasa_sync_loop())

    try:
        yield
    finally:
        if sync_task is not None:
            sync_task.cancel()
            try:
                await sync_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="BREATHE - Earth Information Jukebox API",
    description="Scientific API providing NASA atmospheric observation datasets and Spatial/Temporal Jukebox playback for interactive sonification.",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# CORS Configuration - Allows communication from Next.js frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "ETag",
        "Cache-Control",
        "X-Grid-Width",
        "X-Grid-Height",
        "X-Source-Timestamp",
        "X-Source-Sha256",
        "X-Variable",
        "X-Stride",
    ],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)

# Mount API Routers under /api/v1
app.include_router(health_router, prefix="/api/v1")
app.include_router(observations_router, prefix="/api/v1")
app.include_router(jukebox_router, prefix="/api/v1")
app.include_router(datasets_router, prefix="/api/v1")
app.include_router(locations_router, prefix="/api/v1")
app.include_router(scientific_sessions_router, prefix="/api/v1")


@app.get("/", tags=["Root"])
def root():
    """Root entrypoint with API discovery links."""
    return {
        "project": "BREATHE",
        "challenge": "NASA Space Apps Challenge 2026 – The Earth Information Jukebox",
        "description": "Scientific API serving atmospheric Earth observations for interactive sonification.",
        "documentation": "/docs",
        "health": "/api/v1/health",
        "jukebox_spatial": "/api/v1/jukebox/spatial",
        "jukebox_temporal": "/api/v1/jukebox/temporal",
        "datasets": "/api/v1/datasets",
        "locations": "/api/v1/locations",
        "scientific_catalog": "/api/v1/scientific/catalog",
        "scientific_sessions": "/api/v1/scientific/sessions",
        "air_quality": "/api/v1/observations/air-quality",
        "aod": "/api/v1/observations/aod",
    }


if __name__ == "__main__":
    import uvicorn

    # Support running either from repository root or from inside backend/
    project_root = Path(__file__).resolve().parent.parent.parent
    project_root_str = str(project_root)
    backend_dir_str = str(project_root / "backend")

    if project_root_str not in sys.path:
        sys.path.insert(0, project_root_str)
    if backend_dir_str not in sys.path:
        sys.path.insert(0, backend_dir_str)

    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "0.0.0.0")
    logger.info(f"Starting BREATHE API on http://{host}:{port}")

    # Pass initialized FastAPI app instance to allow execution across different CWDs
    uvicorn.run(app, host=host, port=port)

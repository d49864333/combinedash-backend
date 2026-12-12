from contextlib import asynccontextmanager
import asyncio
from pathlib import Path
import socketio
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config.settings import settings
from app.core.auth_routes import router as auth_router
from app.core.redis_client import is_redis_ready
from app.database.session import check_db_health
from app.database.startup import initialize_database
from app.modules.auto_resolution.routes.ar_routes import router as ar_router
from app.modules.auto_resolution.routes.ar_extended_routes import router as ar_extended_router
from app.modules.auto_resolution.routes.ar_parity_routes import router as ar_parity_router
from app.modules.auto_resolution.routes.core_routes import router as core_router
from app.modules.social_media.routes.smm_core_routes import router as smm_core_router
from app.modules.social_media.routes.smm_parity_routes import router as smm_parity_router
from app.modules.social_media.routes.smm_publishing_routes import router as smm_publishing_router
from app.sockets.sio import set_event_loop, sio
from app.webhooks.ar_webhooks import router as ar_webhook_router
from app.workers.scheduler import start_scheduler, stop_scheduler


import logging

logger = logging.getLogger("aminoid.api")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info("Starting Aminoid AI Unified Platform API (Python FastAPI) on port %s", settings.PORT)
    set_event_loop(asyncio.get_running_loop())
    try:
        initialize_database()
    except Exception:
        logger.exception("Database initialization failed; refusing to start the API.")
        raise
    start_scheduler()
    try:
        yield
    finally:
        logger.info("Shutting down Aminoid AI Unified Platform API...")
        stop_scheduler()


fastapi_app = FastAPI(
    title="Aminoid AI Unified Platform API (Python)",
    version="2.0.0",
    lifespan=lifespan,
)

fastapi_app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list or ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@fastapi_app.exception_handler(Exception)
async def global_exception_handler(_request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"success": False, "detail": str(exc)},
    )


@fastapi_app.get("/health")
def health():
    db_ok = check_db_health()
    redis_ok = is_redis_ready()
    return {
        "success": db_ok,
        "status": "healthy" if db_ok else "unhealthy",
        "backend": "python-fastapi",
        "databases": {
            "auto_resolution": "connected" if db_ok else "disconnected",
            "social_media": "connected" if db_ok else "disconnected",
        },
        "redis": "connected" if redis_ok else "standby",
        "port": settings.PORT,
    }


# Phase 1: Core + Auto Resolution mounts (matching existing frontend /api/ar and /api/v1 prefixes)
fastapi_app.include_router(auth_router, prefix="/api/v1")
fastapi_app.include_router(auth_router, prefix="/api/ar")
fastapi_app.include_router(ar_router, prefix="/api/v1")
fastapi_app.include_router(ar_router, prefix="/api/ar")
fastapi_app.include_router(ar_router, prefix="/api")
fastapi_app.include_router(ar_extended_router, prefix="/api/v1")
fastapi_app.include_router(ar_extended_router, prefix="/api/ar")
fastapi_app.include_router(ar_extended_router, prefix="/api")
fastapi_app.include_router(core_router, prefix="/api/v1")
fastapi_app.include_router(core_router, prefix="/api/ar")
fastapi_app.include_router(core_router, prefix="/api")
fastapi_app.include_router(ar_parity_router, prefix="/api/v1")
fastapi_app.include_router(ar_parity_router, prefix="/api/ar")
fastapi_app.include_router(ar_parity_router, prefix="/api")

# Phase 2: Social Media Management mounts (/api/smm)
fastapi_app.include_router(smm_core_router, prefix="/api/smm")
fastapi_app.include_router(smm_publishing_router, prefix="/api/smm")
fastapi_app.include_router(smm_parity_router, prefix="/api/smm")

uploads_dir = Path(__file__).resolve().parents[1] / "uploads"
uploads_dir.mkdir(parents=True, exist_ok=True)
fastapi_app.mount("/uploads", StaticFiles(directory=str(uploads_dir)), name="uploads")
fastapi_app.include_router(ar_webhook_router, prefix="/api/v1/webhooks")
fastapi_app.include_router(ar_webhook_router, prefix="/api/ar/webhooks")
fastapi_app.include_router(ar_webhook_router, prefix="/api/webhooks")

app = socketio.ASGIApp(sio, other_asgi_app=fastapi_app)

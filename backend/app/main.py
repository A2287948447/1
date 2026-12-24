import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import auth as auth_service
from .channels import qq as qq_channel
from .config import settings
from .db import SessionLocal, init_db
from .memory.daily import scheduler_loop
from .memory.embedding import embedding_backfill_loop
from .memory.graph import backfill_legacy_superseded
from .memory.tasks import scheduled_task_loop
from .routers import api_sources, auth, memory, sessions, tasks, workspace

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db()
    try:
        with SessionLocal() as db:
            backfilled = backfill_legacy_superseded(db)
            if backfilled:
                logger.info("已回填 %s 条历史已过期记忆的 superseded_by 关系", backfilled)
    except Exception:  # noqa: BLE001
        logger.exception("回填历史已过期记忆失败")
    auth_service.log_status()
    stop_event = asyncio.Event()
    scheduler = asyncio.create_task(scheduler_loop(stop_event))
    task_scheduler = asyncio.create_task(scheduled_task_loop(stop_event))
    qq_task = asyncio.create_task(qq_channel.run_channel(stop_event))
    embedding_task = asyncio.create_task(embedding_backfill_loop(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        scheduler.cancel()
        task_scheduler.cancel()
        qq_task.cancel()
        embedding_task.cancel()
        await asyncio.gather(
            scheduler, task_scheduler, qq_task, embedding_task, return_exceptions=True
        )


app = FastAPI(title=settings.app_name, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 无需登录即可访问的路径
PUBLIC_API_PATHS = {
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/health",
}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    needs_auth = (
        path.startswith("/api")
        and path not in PUBLIC_API_PATHS
        and not path.startswith("/api/auth/")
        and request.method != "OPTIONS"
    )
    if needs_auth and auth_service.auth_enabled():
        if auth_service.current_user(request.cookies) is None:
            return JSONResponse(status_code=401, content={"detail": "请先登录"})
    return await call_next(request)


app.include_router(auth.router)
app.include_router(api_sources.router)
app.include_router(sessions.router)
app.include_router(memory.router)
app.include_router(tasks.router)
app.include_router(workspace.router)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "app": settings.app_name}


# 生产环境（容器）下由后端直接托管前端构建产物，单个进程即可访问
FRONTEND_DIR = Path(settings.frontend_dir)
if (FRONTEND_DIR / "index.html").is_file():
    assets_dir = FRONTEND_DIR / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_spa(full_path: str) -> FileResponse:
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")

        candidate = (FRONTEND_DIR / full_path).resolve()
        if full_path and candidate.is_file() and candidate.is_relative_to(FRONTEND_DIR.resolve()):
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIR / "index.html")

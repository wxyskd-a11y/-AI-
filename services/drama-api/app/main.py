import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Protocol

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from app.config import load_settings
from app.database import create_engine_for, initialize_database, make_call_logger
from app.models.http import ErrorDetail, ErrorResponse
from app.providers.asset_source import build_asset_source_registry
from app.providers.final_review import GeminiFinalReviewer
from app.providers.image import build_image_provider
from app.providers.llm.deepseek import DeepSeekProvider
from app.providers.llm.gemini import GeminiLLMProvider
from app.providers.storage.s3 import S3Storage
from app.providers.tts.mock import build_tts_provider
from app.providers.video import build_video_provider
from app.routers.asset_import import router as asset_import_router
from app.routers.dova_bgm import router as dova_bgm_router
from app.routers.final_review import router as final_review_router
from app.routers.health import router as health_router
from app.routers.image import router as image_router
from app.routers.puppet import router as puppet_router
from app.routers.render import router as render_router
from app.routers.review import router as review_router
from app.routers.script import router as script_router
from app.routers.storyboard import router as storyboard_router
from app.routers.video import router as video_router
from app.routers.voice import router as voice_router
from app.services.final_review import FinalReviewWorker
from app.services.image_tasks import ImageWorker
from app.services.render_tasks import RenderWorker
from app.services.sprite_cutout import RembgCliCutout
from app.services.sprite_tasks import SpriteWorker
from app.services.video_tasks import VideoWorker
from app.services.voice_tasks import VoiceWorker

logger = logging.getLogger(__name__)


class QueueWorker(Protocol):
    def run_once(self) -> bool: ...


async def run_worker(worker: QueueWorker, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            if await run_in_threadpool(worker.run_once):
                continue
        except Exception:
            logger.exception("%s queue operation failed", type(worker).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.0)
        except TimeoutError:
            pass


def error_response(status: int, code: str, message: str) -> JSONResponse:
    body = ErrorResponse(error=ErrorDetail(code=code, message=message))
    return JSONResponse(status_code=status, content=body.model_dump())


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings = load_settings()
        app.state.settings = settings
        try:
            await run_in_threadpool(initialize_database, settings)
        except Exception:
            raise RuntimeError(
                "Database initialization failed; check database configuration."
            ) from None

        engine = create_engine_for(settings)
        stop = asyncio.Event()
        tasks: list[asyncio.Task[None]] = []
        storage = None
        image_provider = None
        reviewer = None
        asset_sources = None
        try:
            app.state.engine = engine
            app.state.call_logger = make_call_logger(engine)
            asset_sources = build_asset_source_registry()
            app.state.asset_sources = asset_sources
            deepseek_provider = DeepSeekProvider(
                api_key=settings.deepseek_api_key.get_secret_value()
                if settings.deepseek_api_key
                else None,
                base_url=settings.deepseek_base_url,
                model=settings.deepseek_model,
                call_logger=app.state.call_logger,
                usd_cny_rate=float(settings.usd_cny_rate),
            )
            gemini_text_provider = (
                GeminiLLMProvider(
                    api_key=settings.gemini_api_key.get_secret_value(),
                    base_url=settings.gemini_base_url,
                    model=settings.gemini_text_model,
                    call_logger=app.state.call_logger,
                    usd_cny_rate=float(settings.usd_cny_rate),
                )
                if settings.gemini_api_key
                else None
            )

            def _pick_llm(stage: str, choice: str):
                if choice == "gemini":
                    if gemini_text_provider is not None:
                        return gemini_text_provider
                    logger.warning(
                        "%s_llm_provider=gemini requested without GEMINI_API_KEY; "
                        "falling back to DeepSeek",
                        stage,
                    )
                return deepseek_provider

            outline_provider = _pick_llm("outline", settings.outline_llm_provider)
            episode_provider = _pick_llm("episode", settings.episode_llm_provider)
            storyboard_provider = _pick_llm("storyboard", settings.storyboard_llm_provider)
            app.state.provider = deepseek_provider
            app.state._initial_provider = deepseek_provider
            app.state.outline_provider = outline_provider
            app.state.episode_provider = episode_provider
            app.state.storyboard_provider = storyboard_provider
            app.state._initial_stage_providers = {
                "outline_provider": outline_provider,
                "episode_provider": episode_provider,
                "storyboard_provider": storyboard_provider,
            }
            app.state.tts = build_tts_provider(
                settings.tts_provider,
                gptsovits_base_url=settings.gptsovits_base_url,
                gptsovits_voices_json=settings.gptsovits_voices_json,
                gptsovits_default_text_lang=settings.gptsovits_default_text_lang,
                gptsovits_timeout_sec=settings.gptsovits_timeout_sec,
            )
            video_provider = build_video_provider(settings.video_provider)
            image_provider = build_image_provider(
                settings.image_provider,
                gemini_api_key=settings.gemini_api_key.get_secret_value()
                if settings.gemini_api_key
                else None,
                gemini_base_url=settings.gemini_base_url,
                gemini_model=settings.gemini_image_model,
            )
            app.state.image_provider = image_provider
            storage = S3Storage(
                endpoint=settings.minio_endpoint,
                bucket=settings.minio_bucket,
                access_key=settings.minio_root_user,
                secret_key=settings.minio_root_password.get_secret_value(),
            )
            app.state.storage = storage
            app.state.cutout = RembgCliCutout(
                binary=settings.rembg_bin,
                model=settings.rembg_model,
                timeout_sec=settings.rembg_timeout_sec,
            )
            if settings.final_review_enabled:
                reviewer = GeminiFinalReviewer(
                    settings.gemini_base_url,
                    settings.gemini_api_key.get_secret_value() if settings.gemini_api_key else None,
                    settings.gemini_review_model,
                    app.state.call_logger,
                )
            if engine.dialect.name == "postgresql":
                for worker in (
                    VoiceWorker(engine, app.state.tts, storage, app.state.call_logger),
                    ImageWorker(engine, image_provider, storage, app.state.call_logger),
                    SpriteWorker(
                        engine, image_provider, storage, app.state.call_logger, app.state.cutout
                    ),
                    RenderWorker(
                        engine,
                        storage,
                        final_review_enabled=reviewer is not None,
                        library_dir=settings.asset_library_dir,
                        fx_mode=settings.fx_mode,
                    ),
                    VideoWorker(engine, storage, video_provider, app.state.call_logger),
                ):
                    tasks.append(asyncio.create_task(run_worker(worker, stop)))
                if reviewer is not None:
                    tasks.append(
                        asyncio.create_task(
                            run_worker(FinalReviewWorker(engine, storage, reviewer), stop)
                        )
                    )
            yield
        finally:
            stop.set()
            await asyncio.gather(*tasks)
            if reviewer is not None:
                reviewer.close()
            if asset_sources is not None:
                for source_provider in asset_sources.values():
                    source_provider.close()
            if image_provider is not None and hasattr(image_provider, "close"):
                image_provider.close()
            if storage is not None and hasattr(storage, "close"):
                storage.close()
            engine.dispose()

    app = FastAPI(title="Drama API — M6", lifespan=lifespan)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail:
            return error_response(
                exc.status_code, str(detail["code"]), str(detail.get("message", ""))
            )
        return error_response(exc.status_code, f"HTTP_{exc.status_code}", str(detail))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return error_response(422, "VALIDATION_ERROR", "Request validation failed.")

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        return error_response(500, "INTERNAL_ERROR", "Internal server error.")

    app.include_router(health_router)
    app.include_router(script_router)
    app.include_router(storyboard_router)
    app.include_router(voice_router)
    app.include_router(image_router)
    app.include_router(puppet_router)
    app.include_router(asset_import_router)
    app.include_router(render_router)
    app.include_router(dova_bgm_router)
    app.include_router(final_review_router)
    app.include_router(video_router)
    app.include_router(review_router)
    return app

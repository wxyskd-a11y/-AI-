from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from app.config import load_settings
from app.database import create_engine_for, initialize_database, make_call_logger
from app.models.http import ErrorDetail, ErrorResponse
from app.providers.llm.deepseek import DeepSeekProvider
from app.routers.health import router as health_router
from app.routers.script import router as script_router
from app.routers.storyboard import router as storyboard_router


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
        app.state.engine = engine
        app.state.provider = DeepSeekProvider(
            api_key=settings.deepseek_api_key.get_secret_value()
            if settings.deepseek_api_key
            else None,
            base_url=settings.deepseek_base_url,
            model=settings.deepseek_model,
            call_logger=make_call_logger(engine),
            usd_cny_rate=float(settings.usd_cny_rate),
        )
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(title="Drama API — M1", lifespan=lifespan)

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
    return app

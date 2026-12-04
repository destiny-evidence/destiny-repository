"""Root API router for the repository API."""

import pathlib
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.middleware import Middleware
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

from app.api.exception_handlers import (
    ExceptionHandler,
    es_exception_handler,
    integrity_exception_handler,
    invalid_payload_exception_handler,
    log_server_errors,
    not_found_exception_handler,
    parse_error_exception_handler,
    sdk_to_domain_exception_handler,
    vocabulary_fetch_exception_handler,
)
from app.api.middleware import LoggerMiddleware
from app.core.exceptions import (
    ESMalformedDocumentError,
    ESQueryError,
    IntegrityError,
    InvalidPayloadError,
    NotFoundError,
    ParseError,
    SDKToDomainError,
    VocabularyFetchError,
)
from app.core.telemetry.fastapi import FastAPITracingMiddleware, trace_path_params
from app.core.telemetry.logger import get_logger
from app.domain.imports.routes import router as import_router_v1
from app.domain.references.routes import (
    enhancement_request_router as enhancement_request_router_v1,
)
from app.domain.references.routes import reference_router as reference_router_v1
from app.domain.references.routes import (
    robot_enhancement_batch_router as robot_enhancement_batch_router_v1,
)
from app.domain.robots.routes import router as robot_management_router_v1
from app.system.routes import router as system_utilities_router_v1
from app.utils.files import get_project_root

logger = get_logger(__name__)

EXCEPTION_HANDLERS: dict[type[Exception], ExceptionHandler] = {
    NotFoundError: not_found_exception_handler,
    IntegrityError: integrity_exception_handler,
    SDKToDomainError: sdk_to_domain_exception_handler,
    InvalidPayloadError: invalid_payload_exception_handler,
    ESMalformedDocumentError: es_exception_handler,
    ESQueryError: es_exception_handler,
    ParseError: parse_error_exception_handler,
    VocabularyFetchError: vocabulary_fetch_exception_handler,
}


def create_v1_router() -> APIRouter:
    """Create the v1 API router with all domain-specific routers."""
    api_v1 = APIRouter(
        prefix="/v1", tags=["v1"], dependencies=[Depends(trace_path_params)]
    )
    api_v1.include_router(import_router_v1)
    api_v1.include_router(enhancement_request_router_v1)
    api_v1.include_router(robot_enhancement_batch_router_v1)
    api_v1.include_router(reference_router_v1)
    api_v1.include_router(robot_management_router_v1)
    api_v1.include_router(system_utilities_router_v1)
    return api_v1


def mount_static_files(app: FastAPI, static_dir: pathlib.Path) -> None:
    """Mount static files to the FastAPI application."""
    app.mount("/v1/static", StaticFiles(directory=static_dir), name="static")


def register_api(
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager],
    cors_allow_origins: list[str],
    *,
    otel_enabled: bool,
) -> FastAPI:
    """Register the API routers and configure the FastAPI application."""
    app = FastAPI(
        title="DESTINY Climate and Health Repository",
        summary=(
            "Powering a comprehensive repository of climate and health research.<br/>"
            "[Documentation](https://destiny-evidence.github.io/destiny-repository/).<br/>"
            "[GitHub](https://github.com/destiny-evidence/destiny-repository).<br/>"
            "[Project Homepage](https://destiny-evidence.github.io/website/)."
        ),
        description=pathlib.Path(
            pathlib.Path(__file__).parent, "description.md"
        ).read_text(encoding="utf-8"),
        version="1.0.0",
        lifespan=lifespan,
        middleware=[
            Middleware(LoggerMiddleware),  # type: ignore[arg-type]
            Middleware(
                CORSMiddleware,
                allow_origins=cors_allow_origins,
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
            ),
        ],
        exception_handlers={
            exception: log_server_errors(handler)
            for exception, handler in EXCEPTION_HANDLERS.items()
        },
        redoc_url=None,  # Custom definition of redoc below
        openapi_tags=[
            {
                "name": "references",
                "description": "Requires `reference.reader` auth scope.",
            },
            {
                "name": "search",
                "description": "Requires `reference.reader` auth scope.",
            },
            {
                "name": "enhancement-requests",
                "description": "Requires `enhancement_request.writer` auth scope.",
            },
            {
                "name": "automated-enhancement-requests",
                "description": "Requires `enhancement_request.writer` auth scope.",
            },
            {
                "name": "robot-enhancement-batches",
                "description": "Requires `enhancement_request.writer` auth scope "
                "or HMAC `robot` authentication.",
            },
            {
                "name": "robot-management",
                "description": "Requires `robot.writer` auth scope.",
            },
            {
                "name": "imports",
                "description": "Requires `import.writer` auth scope.",
            },
            {
                "name": "import-batches",
                "description": "Requires `import.writer` auth scope.",
            },
            {
                "name": "import-records",
                "description": "Requires `import.writer` auth scope.",
            },
            {
                "name": "duplicate-decisions",
                "description": "Requires `reference.deduplicator` auth scope.",
            },
            {
                "name": "system-utilities",
                "description": "Requires `administrator` auth scope.",
            },
        ],
    )

    @app.get("/")
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/redoc")

    @app.get("/redoc", include_in_schema=False)
    async def redoc_html(req: Request) -> HTMLResponse:
        """Override redoc to use different CDN."""
        root_path = req.scope.get("root_path", "").rstrip("/")
        return get_redoc_html(
            openapi_url=root_path + app.openapi_url,
            title="DESTINY API",
            redoc_js_url="https://cdn.jsdelivr.net/npm/redoc@2.5.2/bundles/redoc.standalone.js",
        )

    app.include_router(create_v1_router())

    mount_static_files(app, static_dir=get_project_root() / "static")

    if otel_enabled:
        FastAPIInstrumentor().instrument_app(app)
        app.add_middleware(FastAPITracingMiddleware)  # type: ignore[arg-type]

    return app

#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Builds the FastAPI application that serves the agent API and UI.

Uvicorn serves the module-level `app`, as `narratives_agent.server.app:app`,
both in the container and in local development. Importing this module
configures logging before it builds `app`, because Uvicorn applies its own
logging configuration before the import and `create_app` logs.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from narratives_agent import model_armor, telemetry
from narratives_agent.config import bootstrap_config_from_url
from narratives_agent.gcp_auth import init_dc_api_key
from narratives_agent.logging_setup import configure_logging
from narratives_agent.mcp import client as mcp_client
from narratives_agent.server.routes import chat, spa, system
from narratives_agent.server.security_headers import SecurityHeadersMiddleware
from narratives_agent.settings import get_settings
from narratives_agent.token_budget import init_token_budgets
from narratives_agent.workflows.transcript import init_signing_key

logger = logging.getLogger(__name__)


def _allowed_origins() -> list[str]:
    """Resolves the CORS allow-list, failing closed outside local development.

    ALLOWED_ORIGIN is a comma-separated list of origins. It is required whenever
    the process is not running locally: a deployed service that fell back to "*"
    would let any site drive the agent with the caller's credentials.

    Returns:
        The configured origins, or the loopback origins when unset locally.
    """
    settings = get_settings()
    configured = settings.allowed_origin
    if configured:
        return [
            origin.strip() for origin in configured.split(",") if origin.strip()
        ]

    # K_SERVICE (Cloud Run) and KUBERNETES_SERVICE_HOST (GKE) indicate a
    # deployed environment rather than local development.
    if settings.k_service or settings.kubernetes_service_host:
        logger.error(
            "ALLOWED_ORIGIN is unset in a deployed environment; refusing to "
            "allow all origins. Set it to the service URL."
        )
        return []

    logger.warning(
        "ALLOWED_ORIGIN is unset; defaulting to localhost origins for local "
        "development only."
    )
    return ["http://localhost:3000", "http://127.0.0.1:3000"]


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Bootstraps the agent config and closes pooled clients at shutdown.

    The config bootstrap runs before the first request, so every later
    load_config() call is served from process memory. It swallows its own
    failures rather than stopping the server from starting: an unreachable or
    malformed CONFIG_URL leaves the agent with no configuration, so the broken
    bucket surfaces as a `config_missing` error on every turn instead of being
    masked by the configuration shipped with the image.

    The Model Armor and MCP clients' pooled HTTP clients are opened on first
    use and closed here at shutdown.

    Telemetry is configured here rather than when the module is imported, so
    importing the application in a test or a tool installs no global tracer
    provider. Spans that are still buffered are written at shutdown.
    """
    init_signing_key()
    init_dc_api_key()
    model_armor.init_model_armor()
    init_token_budgets()
    telemetry.configure_telemetry()
    bootstrap_config_from_url()
    async with AsyncExitStack() as stack:
        stack.callback(telemetry.flush_telemetry)
        stack.push_async_callback(mcp_client.aclose)
        stack.push_async_callback(model_armor.aclose)
        yield


def create_app() -> FastAPI:
    """Builds the application from its middleware, routers, and static files.

    Each part of the URL space has one owner (prefixed by `base_path` when
    mounted under a subpath such as `/narratives`):

      <base_path>/agent/*       the agent's own API
      <base_path>/*             the SPA

    The API routers are included under `<base_path><agent_api_prefix>`.

    Returns:
        The application, without API documentation routes.
    """
    settings = get_settings()
    app = FastAPI(
        lifespan=_lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # No trailing-slash redirects: one would be built from the request
        # URL, which names http:// behind Cloud Run.
        redirect_slashes=False,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins(),
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # This middleware is added after `CORSMiddleware` so that it wraps
    # `CORSMiddleware` and also sets the security headers on preflight
    # responses, which `CORSMiddleware` sends without calling the app.
    # `telemetry.instrument_app` wraps the whole middleware stack regardless
    # of the order, so its request span includes this middleware.
    app.add_middleware(SecurityHeadersMiddleware)
    telemetry.instrument_app(app)

    # The app serves each request from the first route that matches, in
    # registration order, and the static mount matches every path under
    # `base_path` (or "/"). The mount therefore comes last, so every path the
    # routers do not claim falls through to the SPA.
    base_path = settings.base_path
    api_prefix = f"{base_path}{settings.agent_api_prefix}"
    for api_router in (system.router, chat.router):
        app.include_router(api_router, prefix=api_prefix)
    app.include_router(spa.router)
    if base_path:
        app.include_router(spa.router, prefix=base_path)

        @app.api_route(base_path, methods=["GET", "HEAD"])
        async def _redirect_base_path(request: Request) -> RedirectResponse:
            target = f"{base_path}/"
            if request.url.query:
                target = f"{target}?{request.url.query}"
            return RedirectResponse(
                url=target, status_code=status.HTTP_307_TEMPORARY_REDIRECT
            )

    app.mount(
        base_path or "/",
        spa.SpaStaticFiles(
            directory=settings.static_root,
            html=True,
            check_dir=False,
            settings=settings,
        ),
    )
    return app


configure_logging(get_settings().log_format)
app = create_app()

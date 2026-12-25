"""FastAPI app for PhishTank Sandbox.

The request path is intentionally thin:

    /analyze-link
        -> AnalysisCache.get_or_compute(canonical_url, factory)
              -> SandboxBackend(url)              # in-process or docker
              -> orchestrator.analyze_link(...)   # asks the AI

    /send-batch-links
        -> receives all links from the Chrome extension
        -> dispatches each URL through the analyze-link pipeline

Both the sandbox backend and the cache are pluggable. See
``sandbox_backend.get_backend`` and ``cache.AnalysisCache``.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, HttpUrl

from batch_processor import process_links_stream
from cache import AnalysisCache, canonicalize_url
from gemma_client import GemmaBusyError, GemmaClient
from k2_client import K2Client
from orchestrator import check_link
from sandbox import CaptureError
from sandbox_backend import SandboxBackend, get_backend

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    backend: SandboxBackend = get_backend()
    isolated = backend.name != "inprocess"
    logger.info("sandbox backend: %s (container isolation: %s)", backend.name, isolated)
    if not isolated:
        logger.warning("running IN-PROCESS (no container isolation) — set SANDBOX_BACKEND=docker for real use")

    cache = AnalysisCache(
        max_entries=int(os.getenv("ANALYSIS_CACHE_MAX", "10000")),
        ttl_seconds=float(os.getenv("ANALYSIS_CACHE_TTL_S", "3600")),
    )
    logger.info("analysis cache: max=%s ttl=%ss", cache._cache.max_entries, cache._cache.ttl_seconds)

    app.state.sandbox_backend = backend
    app.state.cache = cache
    logger.info("startup complete")
    try:
        yield
    finally:
        logger.info("shutting down sandbox backend: %s", backend.name)
        await backend.aclose()


app = FastAPI(title="PhishTank Backend", lifespan=lifespan)

# No CORS headers on purpose. The extension doesn't need them, and without them
# other websites can't use this server from someone's browser.


@app.middleware("http")
async def log_requests(request: Request, call_next: Any) -> Any:
    start = time.monotonic()
    response = await call_next(request)
    ms = (time.monotonic() - start) * 1000
    logger.info("%s %s -> %d (%.0fms)", request.method, request.url.path, response.status_code, ms)
    return response


class LinkInput(BaseModel):
    url: HttpUrl
    text: str


class AnalyzeLinksRequest(BaseModel):
    page_url: HttpUrl
    links: list[LinkInput] = Field(max_length=500)  # same cap as the extension
    dom_signals: dict | None = None
    sanitized_html_excerpt: str | None = None
    content_hash_hint: str | None = None


class AnalyzeLinkRequest(BaseModel):
    url: HttpUrl = Field(..., description="The URL to capture and analyze.")
    force_refresh: bool = Field(
        default=False,
        description="If true, bypass the analysis cache and re-run the pipeline.",
    )


class InvalidateRequest(BaseModel):
    url: HttpUrl


_gemma_client: GemmaClient | None = None
_k2_client: K2Client | None = None
_active_analysis_jobs = 0
_active_analysis_jobs_lock = threading.Lock()


def _increment_active_analysis_jobs() -> None:
    global _active_analysis_jobs
    with _active_analysis_jobs_lock:
        _active_analysis_jobs += 1


def _decrement_active_analysis_jobs() -> None:
    global _active_analysis_jobs
    with _active_analysis_jobs_lock:
        _active_analysis_jobs = max(0, _active_analysis_jobs - 1)


def _get_active_analysis_jobs() -> int:
    with _active_analysis_jobs_lock:
        return _active_analysis_jobs


def _get_gemma_client() -> GemmaClient:
    global _gemma_client
    if _gemma_client is None:
        _gemma_client = GemmaClient()
    return _gemma_client


def _get_k2_client() -> K2Client | None:
    """K2 is an optional second stage, off unless USE_K2=1."""
    global _k2_client
    if os.getenv("USE_K2", "0") != "1":
        return None
    if _k2_client is None:
        _k2_client = K2Client()
    return _k2_client


@app.get("/health")
def health() -> dict[str, str]:
    return {
        "status": "ok",
        "sandbox_backend": getattr(app.state.sandbox_backend, "name", "unknown"),
    }


@app.get("/analysis-status")
def analysis_status() -> dict[str, Any]:
    active_jobs = _get_active_analysis_jobs()
    return {
        "is_analyzing": active_jobs > 0,
        "active_jobs": active_jobs,
    }


@app.get("/cache/stats")
def cache_stats() -> dict[str, Any]:
    cache: AnalysisCache = app.state.cache
    return cache.stats()


@app.post("/cache/invalidate")
def cache_invalidate(payload: InvalidateRequest) -> dict[str, Any]:
    cache: AnalysisCache = app.state.cache
    key = canonicalize_url(str(payload.url))
    return {"invalidated": cache.invalidate(key), "key": key}


@app.post("/send-batch-links")
async def send_batch_links(payload: AnalyzeLinksRequest) -> StreamingResponse:
    unique_urls = list(dict.fromkeys(str(link.url) for link in payload.links))
    # Count only: the links on a page can contain private tokens.
    logger.info("checking %d links", len(unique_urls))

    try:
        gemma = _get_gemma_client()
        k2 = _get_k2_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    backend: SandboxBackend = app.state.sandbox_backend
    cache: AnalysisCache = app.state.cache

    _increment_active_analysis_jobs()

    async def event_stream():
        try:
            async for result in process_links_stream(
                unique_urls,
                backend=backend,
                cache=cache,
                gemma=gemma,
                k2=k2,
            ):
                yield f"data: {json.dumps(result)}\n\n"
            yield 'data: {"done": true}\n\n'
        finally:
            _decrement_active_analysis_jobs()

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.post("/analyze-link")
async def analyze_link_route(payload: AnalyzeLinkRequest) -> dict[str, Any]:
    """Capture the URL via the active sandbox backend, then ask the AI.

    Results are cached by canonicalized URL with single-flight coalescing
    so concurrent hovers on the same link only run the pipeline once.
    """
    try:
        gemma = _get_gemma_client()
        k2 = _get_k2_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    backend: SandboxBackend = app.state.sandbox_backend
    cache: AnalysisCache = app.state.cache
    url = str(payload.url)
    key = canonicalize_url(url)

    if payload.force_refresh:
        cache.invalidate(key)

    async def factory() -> dict[str, Any]:
        return await check_link(url, backend=backend, gemma=gemma, k2=k2)

    _increment_active_analysis_jobs()
    try:
        result, status = await cache.get_or_compute(key, factory)
        return {**result, "_cache": status, "_cache_key": key}
    except CaptureError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except GemmaBusyError as exc:
        raise HTTPException(status_code=503, detail="the AI service is busy") from exc
    finally:
        _decrement_active_analysis_jobs()

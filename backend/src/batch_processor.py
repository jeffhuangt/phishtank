"""Batch link processor: runs URLs through the sandbox and the AI concurrently.

Yields one result dict per URL as each finishes (order not guaranteed).
Errors per URL are returned as result dicts rather than raised so the stream
is never interrupted by a single bad URL.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

from cache import AnalysisCache, canonicalize_url
from gemma_client import GemmaBusyError, GemmaClient
from k2_client import K2Client
from orchestrator import UNKNOWN_EXPLANATION, check_link
from sandbox import CaptureError
from sandbox_backend import SandboxBackend

logger = logging.getLogger(__name__)

MAX_CONCURRENT = 5  # links checked at once, per request


async def process_links_stream(
    urls: list[str],
    *,
    backend: SandboxBackend,
    cache: AnalysisCache,
    gemma: GemmaClient,
    k2: K2Client | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Process each URL through the sandbox and the AI.

    Yields one result dict as each URL finishes.
    """
    if not urls:
        return

    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    semaphore = asyncio.Semaphore(MAX_CONCURRENT)

    async def process_one(url: str) -> None:
        result: dict[str, Any] = _error_result(url, "unknown error")
        try:
            async with semaphore:
                key = canonicalize_url(url)

                async def factory() -> dict[str, Any]:
                    return await check_link(url, backend=backend, gemma=gemma, k2=k2)

                result, status = await cache.get_or_compute(key, factory)
                logger.info(
                    "done url=%s cache=%s risk=%s score=%s",
                    url, status, result.get("risk"), result.get("score"),
                )
        except asyncio.CancelledError:
            result = _error_result(url, "cancelled")
            raise
        except CaptureError as exc:
            logger.warning("capture failed %s: %s", url, exc)
            result = _error_result(url, str(exc))
        except GemmaBusyError as exc:
            logger.warning("gave up on %s, Gemma is busy: %s", url, exc)
            result = _error_result(url, "the AI service is busy, so try again soon")
        except Exception as exc:  # noqa: BLE001
            # Details go to the log, not to the user.
            logger.error("pipeline error for %s: %r", url, exc)
            result = _error_result(url, "something went wrong during the check")
        finally:
            await queue.put(result)

    tasks = [asyncio.create_task(process_one(url)) for url in urls]

    for _ in urls:
        yield await queue.get()

    await asyncio.gather(*tasks, return_exceptions=True)


def _error_result(url: str, reason: str) -> dict[str, Any]:
    return {
        "url": url,
        "risk": "UNKNOWN",
        "score": 0,
        "explanation": f"{UNKNOWN_EXPLANATION} Reason: {reason}.",
        "key_signals": [],
        "error": reason,
    }

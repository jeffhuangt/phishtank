"""Google's AI service is sometimes busy for a moment."""
import asyncio

import httpx
import pytest

import gemma_client
from gemma_client import GemmaBusyError, GemmaClient

ANSWER = {"candidates": [{"content": {"parts": [{"text": "hello"}]}}]}


def ask(monkeypatch, *statuses):
    """Ask Gemma, with Google giving these status codes in order."""
    left = list(statuses)

    async def fake_post(self, url, **kwargs):
        return httpx.Response(left.pop(0), json=ANSWER, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(gemma_client, "RETRY_WAITS_S", (0, 0))
    text, _ = asyncio.run(GemmaClient(api_key="test").ask("hi", b"img"))
    return text, left


def test_retries_until_it_works(monkeypatch):
    assert ask(monkeypatch, 503, 503, 200) == ("hello", [])


def test_gives_up_when_always_busy(monkeypatch):
    with pytest.raises(GemmaBusyError):
        ask(monkeypatch, 503, 503, 503)


def test_wrong_key_is_not_retried(monkeypatch):
    with pytest.raises(httpx.HTTPStatusError):
        ask(monkeypatch, 403, 200)


def test_rate_limit_is_not_retried(monkeypatch):
    with pytest.raises(GemmaBusyError):
        ask(monkeypatch, 429, 200)

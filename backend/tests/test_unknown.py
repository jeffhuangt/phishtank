"""If we could not fully check a link, we must never call it safe."""
import asyncio
import json

import pytest

import main
from batch_processor import process_links_stream
from cache import AnalysisCache
from gemma_client import _build_score, parse_json_object
from orchestrator import _build_prompt, analyze_link
from sandbox import CaptureError

URL = "https://example.com/"
GARBAGE = "sorry, I can't help with that"


def reply(score, risk=None):
    return json.dumps({"score": score, "risk": risk, "summary": "s", "explanation": "e"})


class FakeGemma:
    def __init__(self, text):
        self.text = text

    async def score_screenshot(self, image, *, url=None):
        return _build_score(parse_json_object(self.text), raw={})

    async def ask(self, prompt, image):
        return self.text, {}


class FakeK2:
    def __init__(self, text):
        self.content = text  # chat() returns self, so this is the reply

    async def chat(self, messages, *, temperature=None):
        return self


async def working_sandbox(url):
    return {"url": url, "screenshot_b64": "aW1n"}


def analyze(gemma_text, k2_text=None):
    k2 = None if k2_text is None else FakeK2(k2_text)
    return asyncio.run(analyze_link(URL, b"img", gemma=FakeGemma(gemma_text), k2=k2))


@pytest.mark.parametrize("gemma_text, expected", [
    (reply(5, "LOW"), "LOW"),
    (reply(50, "MEDIUM"), "MEDIUM"),
    (reply(85, "HIGH"), "HIGH"),
    (f"[{reply(5, 'LOW')}]", "LOW"),  # Gemma sometimes adds a list around it
    (f"```json\n{reply(5, 'LOW')}\n```", "LOW"),
    (f"[{reply(5, 'LOW')}, {reply(5, 'LOW')}]", "UNKNOWN"),
    (GARBAGE, "UNKNOWN"),
    ("", "UNKNOWN"),
    (reply(None, "LOW"), "UNKNOWN"),
    (reply(None, "HIGH"), "HIGH"),
    (reply(85, "LOW"), "HIGH"),  # contradicts itself: believe the serious half
])
def test_verdict_with_gemma_only(gemma_text, expected):
    result = analyze(gemma_text)
    assert result.risk == expected
    assert result.explanation


@pytest.mark.parametrize("gemma_text, k2_text, expected", [
    (reply(5), reply(5, "LOW"), "LOW"),
    (reply(80), reply(85, "HIGH"), "HIGH"),
    # Missing a reply: "safe" becomes UNKNOWN, but a warning is kept.
    (GARBAGE, GARBAGE, "UNKNOWN"),
    (GARBAGE, reply(5, "LOW"), "UNKNOWN"),
    (reply(5), GARBAGE, "UNKNOWN"),
    (reply(5), reply(None, "LOW"), "UNKNOWN"),
    (reply(5), "", "UNKNOWN"),
    (GARBAGE, reply(85, "HIGH"), "HIGH"),
    (reply(80), GARBAGE, "HIGH"),
    (reply(5), '{"score": Infinity}', "UNKNOWN"),
    # K2 contradicts itself: believe the more serious half.
    (reply(5), reply(85, "LOW"), "HIGH"),
    (reply(5), reply(5, "HIGH"), "HIGH"),
])
def test_verdict_with_k2(gemma_text, k2_text, expected):
    result = analyze(gemma_text, k2_text)
    assert result.risk == expected
    assert result.explanation


def run_twice(sandbox, gemma_text):
    """Analyze the same link twice, sharing one cache."""
    cache = AnalysisCache(max_entries=10, ttl_seconds=3600)

    async def once():
        stream = process_links_stream(
            [URL], backend=sandbox, cache=cache,
            gemma=FakeGemma(gemma_text),
        )
        return [result async for result in stream][0]

    async def both():
        return [await once(), await once()]

    return asyncio.run(both()), cache


def test_failed_capture_is_tried_again():
    calls = []

    async def fails_once(url):
        calls.append(url)
        if len(calls) == 1:
            raise CaptureError("temporary problem")
        return await working_sandbox(url)

    results, _ = run_twice(fails_once, reply(5, "LOW"))
    assert [result["risk"] for result in results] == ["UNKNOWN", "LOW"]


def test_unknown_is_not_cached_but_real_verdicts_are():
    _, cache = run_twice(working_sandbox, GARBAGE)
    assert cache.stats()["hits"] == 0
    _, cache = run_twice(working_sandbox, reply(5, "LOW"))
    assert cache.stats()["hits"] == 1


def test_k2_is_off_unless_asked_for(monkeypatch):
    monkeypatch.setenv("K2_API_KEY", "test")
    monkeypatch.setattr(main, "_k2_client", None)
    monkeypatch.delenv("USE_K2", raising=False)
    assert main._get_k2_client() is None
    monkeypatch.setenv("USE_K2", "1")
    assert main._get_k2_client() is not None


def test_popup_screenshot_is_not_put_in_the_prompt():
    vision = _build_score({"score": 5}, raw={})
    popup = {"url": URL, "child_result": {"page_title": "Win!", "screenshot_b64": "HUGE"}}
    signals = {"popups_detected": [popup, {"url": None, "child_result": None}]}
    prompt = _build_prompt(url=URL, vision=vision, sandbox_signals=signals)
    assert "Win!" in prompt
    assert "HUGE" not in prompt
    assert popup["child_result"]["screenshot_b64"] == "HUGE"  # original left alone

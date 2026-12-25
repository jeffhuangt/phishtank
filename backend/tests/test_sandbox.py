"""Open harmless and hostile local pages in the real sandbox browser."""
import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import safe_proxy
import sandbox

LOOP = asyncio.new_event_loop()  # shared, because the browser is shared

PAGES = {
    "/links": "<title>Links</title><a href='http://a:99999'>x</a><a href='https://paypa1.com/'>y</a>",
    "/popups": "<script>for (let i = 0; i < 6; i++) window.open('/plain?' + i)</script>",
    "/js-redirect": "<script>location.href = '/plain'</script>",
    "/js-download": "<body><script>setTimeout(() => location.href = '/file', 200)</script>",
    "/frozen": "<script>setTimeout(() => { while (true) {} }, 100)</script>",
}


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.visited.append(self.path)
        redirect = {"/redirect": "/plain", "/to-private": "http://10.0.0.1/"}.get(self.path)
        self.send_response(302 if redirect else 200)
        if redirect:
            self.send_header("Location", redirect)
        if self.path == "/file":
            self.send_header("Content-Disposition", "attachment; filename=virus.exe")
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGES.get(self.path, "plain page").encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    server.visited = []
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


@pytest.fixture
def allow_test_site(monkeypatch):
    """Our test site is on localhost, so let that one address through."""
    real = safe_proxy.is_public
    monkeypatch.setattr(safe_proxy, "is_public", lambda ip: ip == "127.0.0.1" or real(ip))


def capture(*urls):
    async def run():
        try:
            return await asyncio.gather(*(sandbox.capture(url) for url in urls))
        finally:
            await sandbox.shutdown_browser()
    return LOOP.run_until_complete(run())


@pytest.mark.parametrize("address, public", [
    ("8.8.8.8", True), ("2606:4700::1111", True),
    ("127.0.0.1", False), ("10.0.0.1", False), ("192.168.1.1", False),
    ("169.254.169.254", False), ("::1", False), ("::ffff:127.0.0.1", False),
])
def test_is_public(address, public):
    assert safe_proxy.is_public(address) == public


def test_private_pages_are_never_contacted(site):
    results = capture(site.url, f"http://localhost:{site.server_port}/")
    assert [result["screenshot_b64"] for result in results] == [None, None]
    assert site.visited == []


@pytest.mark.parametrize("url", ["file:///etc/hosts", "javascript:alert(1)", "chrome://version"])
def test_only_web_links(url):
    with pytest.raises(sandbox.CaptureError):
        capture(url)


def test_pages(site, allow_test_site):
    links, redirect, js_redirect, private = capture(
        *(site.url + path for path in ("/links", "/redirect", "/js-redirect", "/to-private"))
    )
    assert links["page_title"] == "Links" and links["screenshot_b64"]
    assert links["suspicious_links"][0]["host"] == "paypa1.com"
    assert links["redirect_chain"] == [site.url + "/links"]
    assert redirect["redirect_chain"] == [site.url + "/redirect", site.url + "/plain"]
    assert redirect["final_url"] == js_redirect["final_url"] == site.url + "/plain"
    assert private["screenshot_b64"] is None  # it redirected to a private address


def test_popups_and_downloads(site, allow_test_site):
    popups, file, js_file = capture(
        *(site.url + path for path in ("/popups", "/file", "/js-download"))
    )
    opened = popups["popups_detected"]
    assert 1 <= len(opened) <= sandbox.MAX_POPUPS
    assert all(popup["child_result"]["screenshot_b64"] for popup in opened)
    for result in (file, js_file):
        assert result["downloads_detected"][0]["filename"] == "virus.exe"


def test_frozen_page_does_not_block_the_next_one(site, allow_test_site, monkeypatch):
    monkeypatch.setattr(sandbox, "MAX_CAPTURE_S", 4)

    async def run():
        try:
            with pytest.raises(sandbox.CaptureError):
                await sandbox.capture(site.url + "/frozen")
            return await sandbox.capture(site.url + "/plain")
        finally:
            await sandbox.shutdown_browser()

    assert LOOP.run_until_complete(asyncio.wait_for(run(), 20))["screenshot_b64"]

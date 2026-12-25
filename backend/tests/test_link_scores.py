"""The checks that only look at a link's text."""
import pytest

from cache import canonicalize_url
from sandbox import _build_link_lists, _check_link


@pytest.mark.parametrize("url, reason", [
    ("https://paypa1.com/", "lookalike_brand"),
    ("https://rnicrosoft-login.com/", "lookalike_brand"),
    ("https://paypal.evil.com/", "brand_in_subdomain:paypal"),
    ("https://paypal.evil.co.uk/", "brand_in_subdomain:paypal"),
    ("http://93.184.216.34/", "ip_literal_host"),
    ("https://google.com@evil.com/", "userinfo_in_url"),
])
def test_suspicious(url, reason):
    assert reason in _check_link(url)["reasons"]


@pytest.mark.parametrize("url", [
    "https://www.paypal.com/", "https://www.google.co.uk/", "https://ucla.edu/",
])
def test_normal_sites_score_zero(url):
    assert _check_link(url)["suspicion_score"] == 0


def test_invalid_links_are_skipped():
    links = ["http://a:99999/", "http://[bad/", "https://ok.com/"]
    targets, *_ = _build_link_lists(links, "example.com")
    assert [link["host"] for link in targets] == ["ok.com"]


def test_cache_key():
    assert canonicalize_url("HTTPS://user:pw@Example.com:443/A?b=C#d") == "https://example.com/A?b=C"

"""Addresses that are none: the standard library reports them as an error in one place, or as another host."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from codefactory.core import host_side_url, split_url


@pytest.mark.parametrize(
    "url",
    [
        "https://[::1",
        "http://[broken",
        "http://host:99999",
        "http://host:port",
        "https://a b",
        "https://good.example\n.evil.example/",
        "https://good.\texample",
        "https://good.example\u2028",
        "",
    ],
)
def test_a_text_that_is_no_address_has_no_parts(url: str) -> None:
    parts = split_url(url)
    assert (parts.scheme, parts.netloc, parts.hostname, parts.port) == ("", "", None, None)
    assert host_side_url(url) == url


def test_an_address_is_taken_apart_as_urlsplit_does() -> None:
    parts = split_url("https://User@Example.com:8443/a/b?c=d#e")
    assert (parts.scheme, parts.hostname, parts.port, parts.path, parts.query) == (
        "https", "example.com", 8443, "/a/b", "c=d",
    )  # fmt: skip
    assert split_url("http://[::1]:80/").hostname == "::1"
    assert host_side_url("http://host.docker.internal:8790/v1") == "http://127.0.0.1:8790/v1"


def test_nothing_else_takes_an_address_apart() -> None:
    root = Path(__file__).parents[3]
    sources = [p for top in ("packages", "apps") for p in root.glob(f"{top}/*/src/**/*.py") if p.name != "urls.py"]
    found = [str(p.relative_to(root)) for p in sources if re.search(r"\burl(split|parse)\(", p.read_text())]
    # It decides whether a value has a password in it: what cannot be taken apart is hidden there, not passed over.
    assert found == ["apps/machine/src/codefactory/machine/passed_env.py"], "use codefactory.core.split_url"

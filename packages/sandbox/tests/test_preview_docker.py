"""cf-preview in the sandbox image (D-24), against the real image (``make test-docker``).

Found while building the C10 coding eval: Chromium asks every site for /favicon.ico on its own, and cf-preview
reported the 404 as "console error: Failed to load resource … 404" without saying what failed, so the agent was told
about a problem it could neither find nor needed to fix. Also from the review of D-24: a bad ``--only`` did nothing
and exited 0, and a failed resource did not name its URL.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import docker
import docker.errors
import pytest
from docker.models.containers import Container

from codefactory.sandbox.connection import connect

pytestmark = pytest.mark.docker

IMAGE = os.environ.get("CF_SANDBOX_IMAGE", "codefactory-sandbox:local")

PAGE = """<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
<title>t</title></head><body><h1>Hello</h1>{extra}</body></html>"""


@pytest.fixture
def sandbox() -> Iterator[Container]:
    try:
        client = connect()
        client.images.get(IMAGE)
    except docker.errors.ImageNotFound:
        pytest.skip(f"{IMAGE} not built (sandbox-image/build.sh)")
    except Exception as error:
        pytest.skip(f"Docker not reachable: {error}")
    container = client.containers.run(
        IMAGE, entrypoint="sleep", command="300", detach=True, user="root", labels={"pytest": "cf-preview"}
    )
    try:
        yield container
    finally:
        container.remove(force=True)


def serve(container: Container, html: str) -> None:
    script = f"mkdir -p /site && cat > /site/index.html <<'EOF'\n{html}\nEOF\n"
    script += "cd /site && (python3 -m http.server 4173 > /tmp/http.log 2>&1 &) && sleep 1"
    result = container.exec_run(["bash", "-c", script])
    assert result.exit_code == 0, result.output


def preview(container: Container, *args: str) -> tuple[int | None, str]:
    result = container.exec_run(["cf-preview", *args])
    output = result.output
    assert isinstance(output, bytes)  # not streamed
    return result.exit_code, output.decode(errors="replace")


def test_a_site_without_a_favicon_has_no_problems(sandbox: Container) -> None:
    serve(sandbox, PAGE.format(extra=""))
    code, report = preview(sandbox, "http://localhost:4173")
    assert code == 0, report
    assert report.count("no problems found") == 2, report
    assert "console error:" not in report and "note: no /favicon.ico" in report, report


def test_a_missing_resource_is_named(sandbox: Container) -> None:
    serve(sandbox, PAGE.format(extra='<img src="/img/logo.svg" alt="">'))
    code, report = preview(sandbox, "http://localhost:4173", "--only", "mobile")
    assert code == 0, report
    assert "/img/logo.svg" in report, report


def test_a_page_error_is_reported(sandbox: Container) -> None:
    serve(sandbox, PAGE.format(extra='<script>document.querySelector("#nope").addEventListener("x", () => 1)</script>'))
    _, report = preview(sandbox, "http://localhost:4173", "--only", "desktop")
    assert "page error" in report and "addEventListener" in report, report


def test_an_unknown_viewport_is_refused(sandbox: Container) -> None:
    serve(sandbox, PAGE.format(extra=""))
    code, report = preview(sandbox, "http://localhost:4173", "--only", "tablet")
    assert code == 2, report
    assert "desktop" in report and "mobile" in report, report


def test_a_page_that_never_answers_fails_clearly(sandbox: Container) -> None:
    code, report = preview(sandbox, "http://localhost:4999", "--only", "mobile")
    assert code == 1, report
    assert "could not load" in report, report

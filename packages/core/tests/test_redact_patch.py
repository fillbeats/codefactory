"""The saved diff is the agent's code and must still apply (resume): only token shapes in added lines are replaced."""

import base64
import random
import time

import pytest

from codefactory.core import REDACTED
from codefactory.core.logging import redact_patch, redact_text, redact_tokens

PROSE = [
    "# Pass the token returned by GitHub",
    "var token interface{}",
    "if token instanceof Error {",
    "token character varying(255),",
    " * Basic authentication is not supported",
    "const bearer = headers.authorization;",
]


@pytest.mark.parametrize("line", PROSE)
def test_prose_and_code_about_tokens_are_kept(line: str) -> None:
    """Review of D-21: the bearer/token/basic rule took the next word for a token: `token [REDACTED] by`."""
    assert redact_tokens(line) == line


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz",
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVl",
        "AKIAIOSFODNN7EXAMPLE",
        "sk_live_51HabcdefghijklmnopqrstUV",
        "xoxb-123456789012-1234567890123-abcdefghijklmnopqrstuvwx",
    ],
)
def test_token_shapes_are_replaced(secret: str) -> None:
    assert secret not in redact_tokens(f"const k = '{secret}';")
    assert secret not in redact_text(f"value: {secret}")


def test_free_text_still_hides_bearer_values() -> None:
    assert redact_text("Authorization: Bearer abcdefghijklmnop") == f"Authorization: Bearer {REDACTED}"


PATCH = """diff --git a/auth.py b/auth.py
index 1111111..2222222 100644
--- a/auth.py
+++ b/auth.py
@@ -1,4 +1,5 @@
 # the token returned by the API is cached here
-CACHE = {}
+CACHE: dict[str, str] = {}
+DEFAULT = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
 def get(token):
     return CACHE.get(token)
"""


def test_only_added_lines_are_redacted_so_the_patch_still_applies() -> None:
    out = redact_patch(PATCH)
    assert " # the token returned by the API is cached here\n" in out  # context line verbatim
    assert "-CACHE = {}\n" in out
    assert "+CACHE: dict[str, str] = {}\n" in out
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in out
    assert f'+DEFAULT = "{REDACTED}"\n' in out


def test_a_private_key_in_an_added_file_is_replaced_whole() -> None:
    patch = (
        "diff --git a/k.pem b/k.pem\nnew file mode 100644\n--- /dev/null\n+++ b/k.pem\n@@ -0,0 +1,4 @@\n"
        "+-----BEGIN RSA PRIVATE KEY-----\n+MIIEpAIBAAKCAQEA1234\n+abcdEFGH5678\n+-----END RSA PRIVATE KEY-----\n"
    )
    out = redact_patch(patch)
    assert "MIIEpAIBAAKCAQEA1234" not in out and "abcdEFGH5678" not in out
    assert out.count("\n+") == 5  # still four added lines (and the +++ header): the hunk header stays right


def test_context_lines_with_a_token_shape_are_kept_verbatim() -> None:
    """A context line is the repository's own text: changing it makes `git apply` refuse the whole patch."""
    patch = PATCH.replace(" def get(token):", " def get(token):  # e.g. ghp_abcdefghijklmnopqrstuvwxyz0123456789")
    assert " def get(token):  # e.g. ghp_abcdefghijklmnopqrstuvwxyz0123456789\n" in redact_patch(patch)


def pem(kind: str) -> str:
    body = base64.b64encode(random.Random(4).randbytes(900)).decode()  # noqa: S311
    lines = "\n".join(body[at : at + 64] for at in range(0, len(body), 64))
    return f"-----BEGIN {kind}-----\n{lines}\n-----END {kind}-----\n"


KEY = pem("PRIVATE KEY")
IN_BASE64 = {
    "alone": KEY,
    "after a certificate": pem("CERTIFICATE") + KEY,
    "after the curve": "-----BEGIN EC PARAMETERS-----\nBggqhkjOPQMBBw==\n-----END EC PARAMETERS-----\n" + KEY,
    "after an empty line": "\n" + KEY,
    "after two": "\n\n" + KEY,
}


@pytest.mark.parametrize("before", IN_BASE64)
@pytest.mark.parametrize("width", [0, 64, 76])
@pytest.mark.parametrize("line", ["{}", "    {}", "tls.key: {}", 'KEY="{}"'])
def test_a_private_key_in_base64_is_masked_wherever_it_begins(before: str, width: int, line: str) -> None:
    """Only one at the very beginning was, and of one that ``base64`` had wrapped only the first line."""
    text = base64.b64encode(IN_BASE64[before].encode()).decode()
    wrapped = [text[at : at + width] for at in range(0, len(text), width)] if width else [text]
    indented = "\n" + line[: len(line) - len(line.lstrip())]
    lines = [*line.format(indented.join(wrapped)).split("\n"), "EOF", "the end"]
    patch = "\n".join(["--- /dev/null", "+++ b/a", f"@@ -0,0 +1,{len(lines)} @@", *(f"+{one}" for one in lines), ""])
    for masked in (redact_text("\n".join(lines)), redact_patch(patch)):
        assert not any(part in masked for part in wrapped)
        assert masked.count("\n") == ("\n".join(lines) if masked[0] != "-" else patch).count("\n")
        assert "EOF" in masked and "the end" in masked, "what comes after it is not a part of it"


def test_other_base64_stays() -> None:
    for kind in ("CERTIFICATE", "PUBLIC KEY"):
        text = base64.encodebytes(pem(kind).encode()).decode()
        assert redact_text(text) == text == redact_tokens(text)
    shown = f"a\n{KEY.splitlines()[1]}\nkey\n"
    assert redact_tokens(shown) == shown


def test_a_large_change_is_masked_at_once() -> None:
    word = base64.b64encode(random.Random(5).randbytes(57)).decode()  # noqa: S311
    for line in (word, "x", "a" * 5000, "UFJJVkFURSBLRV" + "a" * 60):
        lines = [f"+{line}"] * (5_000_000 // (len(line) + 2))
        started = time.perf_counter()
        redact_patch("\n".join([f"--- /dev/null\n+++ b/a\n@@ -0,0 +1,{len(lines)} @@", *lines]))
        assert time.perf_counter() - started < 12, line[:20]

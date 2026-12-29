"""A key in the agent's change is named, so that nobody approves it unseen."""

from codefactory.contracts import KEYS_MAX
from codefactory.core import redact_patch
from codefactory.runner.keys_in_change import keys_in_change


def patch(path: str, *lines: str, start: int = 1) -> str:
    body = "".join(f"+{line}\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -{start - 1},0 +{start},{len(lines)} @@\n{body}"
    )


def found(diff: str, *files: str, request: str = "Add a mailer") -> list[str]:
    return keys_in_change(diff, redact_patch(diff), list(files), request=request)


def test_a_token_is_named_by_file_and_line() -> None:
    diff = patch("src/pay.ts", "import x", 'const k = "sk_live_51HabcdefghijklmnopqrstUV"', "done", start=10)
    assert found(diff, "src/pay.ts") == ["src/pay.ts:11"]


def test_a_key_from_the_request_is_found_though_it_looks_like_nothing() -> None:
    diff = patch("src/mail.ts", 'const key = process.env.KEY ?? "8f3a9b2c4d5e6f708192a3b4c5d6e7f8";')
    assert found(diff, "src/mail.ts") == []
    assert found(diff, "src/mail.ts", request="Our key is 8f3a9b2c4d5e6f708192a3b4c5d6e7f8") == ["src/mail.ts:1"]


def test_files_that_hold_secrets_are_named_themselves() -> None:
    files = [".env", "app/.env.production", "certs/id_rsa", "store.p12", ".env.example", ".env.local.sample", "env.ts"]
    diff = patch(".env", "A=1", "STRIPE=sk_live_51HabcdefghijklmnopqrstUV")
    assert found(diff, *files) == [".env", "app/.env.production", "certs/id_rsa", "store.p12"]


def test_nothing_is_said_about_lines_that_were_there_or_go() -> None:
    line = 'k = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"'
    diff = f"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n {line}\n-{line}\n+k = load()\n"
    assert found(diff, "a.py") == []


def test_only_so_many_are_named() -> None:
    diff = patch("a.py", *(["ghp_abcdefghijklmnopqrstuvwxyz0123456789"] * 100))
    assert len(found(diff, "a.py")) == KEYS_MAX
    assert len(found("", *(f"d{n}/.env" for n in range(100)))) == KEYS_MAX

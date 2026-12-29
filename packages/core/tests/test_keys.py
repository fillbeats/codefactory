"""Keys in what a user asks for stay out of what others read: the commit message, the branch, the pull request."""

import time

import pytest

from codefactory.core import REDACTED, added_lines, keys_said, mask_keys, redact_patch

GIVEN = [
    ("Send mails with Mailhost. Our key is 8f3a9b2c4d5e6f708192a3b4c5d6e7f8.", "8f3a9b2c4d5e6f708192a3b4c5d6e7f8"),
    ("Log in as admin, the password is Tr0ub4dor&3, and take the CSV", "Tr0ub4dor&3"),
    ('Use API_KEY="kx-2291-aa81-0c" for the map', "kx-2291-aa81-0c"),
    ("api key: `wx_77af01bb`", "wx_77af01bb"),
    ("Use the token `q1w2e3r4t5` for now", "q1w2e3r4t5"),
    ("The database is postgres://app:pa55word@db.example.com/app", "pa55word"),
    ("Hier der Schlüssel für die Karten: Zx81Kq02Lm55Pa93Rt17", "Zx81Kq02Lm55Pa93Rt17"),
    ("call it with sk_live_51HabcdefghijklmnopqrstUV", "sk_live_51HabcdefghijklmnopqrstUV"),
    ("deploy key:\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNza\n-----END OPENSSH PRIVATE KEY-----", "b3BlbnNza"),
]


@pytest.mark.parametrize(("request_text", "secret"), GIVEN)
def test_a_key_in_the_request_is_masked(request_text: str, secret: str) -> None:
    masked = mask_keys(request_text)
    assert secret not in masked and REDACTED in masked


@pytest.mark.parametrize(
    "request_text",
    [
        "Add token refreshing to the login, the token is expired after 15 minutes",
        "The token is base64url-encoded, the key is sha256-hashed and the password is bcrypt-hashed",
        "const key = process.env.API_KEY_2; token = ${TOKEN_2}; the secret is config.secrets.v2",
        "Pin the action to 8f4b7f84864484a7bf31766abe9204da3cbe65b3",
        "The primary key is user_id, the password must be at least 12 characters",
        "Fix the crash in handleKeyboardInputForModalDialogs when a key: value pair is empty",
        "Fixes #12: password reset mails are sent twice (see https://example.com/issues/12?token=abc)",
        "Passwords are hashed; keys:\n- sort by key\n- 2 tokens per user",
    ],
)
def test_ordinary_words_stay(request_text: str) -> None:
    assert keys_said(request_text) == []
    assert mask_keys(request_text) == request_text


def test_what_the_agent_wrote_has_the_users_key_masked_too() -> None:
    request = "our key is 8f3a9b2c4d5e6f708192a3b4c5d6e7f8"
    assert "8f3a" not in mask_keys("Set MAIL_KEY=8f3a9b2c4d5e6f708192a3b4c5d6e7f8 on the server.", said_in=request)


def test_a_long_request_is_read_at_once() -> None:
    for text in ("key " * 25_000, "a1" * 50_000, "http://" * 15_000, "password is " * 9_000, "key:" + "'" * 100_000):
        started = time.perf_counter()
        mask_keys(text)
        assert time.perf_counter() - started < 1, text[:20]


PATCH = """diff --git a/notes.diff b/notes.diff
--- /dev/null
+++ b/notes.diff
@@ -0,0 +1,3 @@
+--- a/x
++++ b/ghp_abcdefghijklmnopqrstuvwxyz0123456789
+last\x0cline \x85 of it
diff --git "a/f\\303\\274r.py" "b/f\\303\\274r.py"
--- "a/f\\303\\274r.py"
+++ "b/f\\303\\274r.py"
@@ -4 +4,2 @@ def f():
-old
+new
+more
\\ No newline at end of file
@@ -9,2 +10,0 @@
-gone
-gone
"""


def test_added_lines_are_told_by_what_the_hunk_says() -> None:
    """An added line ``++ b/...`` looks like the header of a file: a token in it was left as it was."""
    found = [(a.path, a.number) for a in added_lines(PATCH.split("\n"))]
    assert found == [
        ("notes.diff", 1), ("notes.diff", 2), ("notes.diff", 3), ("f\\303\\274r.py", 4), ("f\\303\\274r.py", 5)
    ]  # fmt: skip
    masked = redact_patch(PATCH)
    assert masked == PATCH.replace("ghp_abcdefghijklmnopqrstuvwxyz0123456789", REDACTED)

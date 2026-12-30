"""Keys in what a user asks for stay out of what others read: the commit message, the branch, the pull request."""

import random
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
    (
        "Our key for the mail service is 3f2b8c1e-9d4a-4c7b-8e21-5a6f7b8c9d0e, use it.",
        "3f2b8c1e-9d4a-4c7b-8e21-5a6f7b8c9d0e",
    ),
    ("Our key for the mail service is mk7Hq2-9fLp-Xw83-Kd2m.", "mk7Hq2-9fLp-Xw83-Kd2m"),
    ("The password for the admin user is Tr0ub4dor-and-3.", "Tr0ub4dor-and-3"),
    ("The passwords are Winter2026-kd and Summer2026-kd.", "Winter2026-kd"),
    ("The passwords are Winter2026-kd and Summer2026-kd.", "Summer2026-kd"),
    ("API keys: 7f3a-99bc-41de-aa02", "7f3a-99bc-41de-aa02"),
    ("The database password is Xk9,vR2m$Lq7Zt", "vR2m$Lq7Zt"),
    ("The database password is aB3(kL9mPq2wZ8", "aB3(kL9mPq2wZ8"),
    ("The database password is $Tr0ngPassw0rd77", "$Tr0ngPassw0rd77"),
    ("password: {8Kq-2mZx-91Lp", "{8Kq-2mZx-91Lp"),
    ("The admin password is k3yB0x7", "k3yB0x7"),
    ("The admin password is 8264017359", "8264017359"),
    ("user: admin, pwd: Tr0ub4dor-and-3", "Tr0ub4dor-and-3"),
    ("login admin pass: Tr0ub4dor-and-3", "Tr0ub4dor-and-3"),
    ("Log in with admin / Tr0ub4dor-and-3 and take a screenshot", "Tr0ub4dor-and-3"),
    ("curl -u admin:hunterhunter https://x.example/api", "hunterhunter"),
    ("Fetch https://api.example.com/v1/weather?key=8c1e-9d4a-4c7b-8e21&city=x", "8c1e-9d4a-4c7b-8e21"),
    ("Fetch https://api.example.org/data?appid=9d4a4c7b8e215a6f7b8c9d0e1f2a3b4c", "9d4a4c7b8e215a6f7b8c9d0e1f2a3b4c"),
    ("Post to https://hooks.example.com/services/T02AB3CD4/aB3dE5fG7hI9jK1lM3nO5pQ7", "aB3dE5fG7hI9jK1lM3nO5pQ7"),
    ("Use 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", "TwL2iGABf9DHoTf"),
    ("AWS secret access key wJalrXUtnFEMI/K7MDENG/bPxRfiCY3X4MPL3K3Y", "bPxRfiCY3X4MPL3K3Y"),
    ("our storage account key is Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1/K1SZFPTOtr/KBHBeksoGMGw==", "Eby8vdM02x"),
    ('the config is {"api_key":"abc-12d3-e4","user":"x"}', "abc-12d3-e4"),
    ("Server=db;Password=abc123xyz;Database=app", "abc123xyz"),
    ("Clone https://9d4a4c7b8e21@git.example.com/a.git", "9d4a4c7b8e21"),
    ("The database is postgres://app:secretword@db.example.com/app", "secretword"),
    ("Das Passwort lautet Sommer2026!", "Sommer2026"),
    ("The password is P@ssword", "P@ssword"),
    ("Set API_KEY to q7Rt9XzP2mLk4Vb8", "q7Rt9XzP2mLk4Vb8"),
    ("Use q7Rt9XzP2mLk4Vb8 as the API key", "q7Rt9XzP2mLk4Vb8"),
    ("q7Rt9XzP2mLk4Vb8 is our key for the maps", "q7Rt9XzP2mLk4Vb8"),
    ("The API key should be q7Rt9XzP2mLk4Vb8", "q7Rt9XzP2mLk4Vb8"),
    ("API key:\n```\nq7Rt9XzP2mLk4Vb8\n```", "q7Rt9XzP2mLk4Vb8"),
    ("API key:\n\n```text\nq7Rt9XzP2mLk4Vb8\n```", "q7Rt9XzP2mLk4Vb8"),
    ("Send Authorization: Bearer q7Rt9XzP2mLk4Vb8", "q7Rt9XzP2mLk4Vb8"),
    ("Send Authorization: Basic Y2k6V2ludGVyMjAyNCFwdWxs", "Y2k6V2ludGVyMjAyNCFwdWxs"),
    ("| password | Winter2024! |", "Winter2024"),
    ("| user | password |\n| --- | --- |\n| ci | Winter2024! |", "Winter2024"),
    ("Username admin and password Winter2024", "Winter2024"),
    ("Start it with --password hunter2hunter", "hunter2hunter"),
    ("Every account uses the password **`Demo@1234`**.", "Demo@1234"),
    ("Use Winter2024! as the password", "Winter2024"),
    ("Change the password to Winter2024!", "Winter2024"),
    ("Log in with admin@example.com and Winter2024!", "Winter2024"),
    ("Log in with ci / Winter2024!", "Winter2024"),
    ("Log in with admin:Winter2024!", "Winter2024"),
    ("mysql -u root -pWinter2024!", "Winter2024"),
    ("docker login -u ci -p hunterhunter registry.example", "hunterhunter"),
    ("The pass is Winter2024!", "Winter2024"),
    ("AWS secret access key wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("License key ABCD-1234-EFGH-5678", "ABCD-1234"),
    ("q7Rt9XzP2mLk4Vb8 - API key", "q7Rt9XzP2mLk4Vb8"),
    ("q7Rt9XzP2mLk4Vb8 (that's the API key)", "q7Rt9XzP2mLk4Vb8"),
    ("q7Rt9XzP2mLk4Vb8 (API key)", "q7Rt9XzP2mLk4Vb8"),
    ("key(s): q7Rt9XzP2mLk4Vb8", "q7Rt9XzP2mLk4Vb8"),
    ("Set the env var MAILGUN to q7Rt9XzP2mLk4Vb8", "q7Rt9XzP2mLk4Vb8"),
    ("Set the environment variable MAILGUN=q7Rt9XzP2mLk4Vb8", "q7Rt9XzP2mLk4Vb8"),
    ("access code q7Rt9XzP2mLk4Vb8", "q7Rt9XzP2mLk4Vb8"),
    ("use q7Rt9XzP2mLk4Vb8 to authenticate", "q7Rt9XzP2mLk4Vb8"),
    ("curl -H 'X-Auth: q7Rt9XzP2mLk4Vb8' https://x.example", "q7Rt9XzP2mLk4Vb8"),
    ("login admin pw Winter2024!", "Winter2024"),
    ("pw Winter2024!", "Winter2024"),
    ("login: admin\nWinter2024!", "Winter2024"),
    ("user admin, Winter2024!", "Winter2024"),
    ("admin/Winter2024!", "Winter2024"),
    ("The admin account uses Winter2024!", "Winter2024"),
    ("ssh root@host, Winter2024!", "Winter2024"),
    ("psql -W Winter2024!", "Winter2024"),
    ("Kennwort: Winter2024!", "Winter2024"),
    ("mot de passe : Winter2024!", "Winter2024"),
    ("contrase\u00f1a: Winter2024!", "Winter2024"),
    ("la clave es Winter2024!", "Winter2024"),
    ("\u5bc6\u7801: Winter2024!", "Winter2024"),
    ("\u5bc6\u7801\uff1aWinter2024!", "Winter2024"),
    ("PIN: 948271", "948271"),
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
        "Fix the translation key `checkout.step2.title`, it shows the wrong text",
        "The cache key is user:profile:v2, invalidate it after an update; the S3 key is `uploads/2026/report.pdf`",
        "The primary key of the orders table is order_id_2026",
        "Revert migration CreateInvoices1735467890123",
        "Design: https://www.figma.com/file/aB3dE5fG7hI9jK1lM3nO5p/Checkout",
        "Use the key 'Ctrl+Shift+F5' to reload, the hotkey is Alt+F4",
        "Keys are `<kind>:<sha256>`, passwords are $PASSWORD_2 or ${ADMIN_PASSWORD_2} or {{ password2 }}",
        "Log in as admin and check that iPhone15 shows the menu; the login page is src/login2/page3.tsx",
        "Set password = hash2(password, salt) and the token to user2.token",
        "The password column is varchar255, its token is a uuid",
        "The password is sent to admin@example.com; the password: admin@mail.example.com",
        "Use order_id_2026 as the key, bcrypt as the password hash and OAuth2PKCE as the password flow",
        "Change the primary key to user_id_2 and the token to at least 32 characters",
        "| column | type |\n| --- | --- |\n| password | varchar(255) |\n| api_key | text |",
        "Bearer authentication, basic authentication2 and a bearer token",
        "The pass is over in section2, the test pass is green on Node18",
        "Log in as admin and check that Order2024 is shown; admin/Dashboard shows page 2",
        "docker run -p 8080:8080 app; then mysql -u root -p $MYSQL_PASSWORD and docker login -p ${PASS}",
        "Sort by key a1b2c3d4, group by key b2c3d4e5 and order by key c3d4e5f6",
        "The secret page is /admin/v2/x1y2z3",
        "Bearer tokens2go; docker login -p 8080:8080 is wrong",
        "The admin account uses Order2024 and node18; the root user, Ubuntu24",
        "Pin the version: 948271 users; the pin is 12 px wide",
        "Set the env var PORT to 8080 and NODE_ENV to production2",
        "The password reset-mail-is-sent-twice bug; password must-be-changed is shown",
        "Use OAuth2 to authenticate, use passport2 to log in",
        "Read it from an env variable ([#167](https://github.com/x/y/issues/167)) ([92b52f6](https://github.com/x/y))",
        "Authentication with Next.js: [Video (11 minutes)](https://www.youtube.com/watch?v=DJvM2lSPn6w).",
        "RFC 4226 (HOTP Password Algorithm) and `RFC 6238 <https://tools.example/html/rfc6238>`_ (One-Time Password)",
        "Document the token: [Token Usage](https://docs.example.org/en/stable/oauth2/specs/rfc6750.html)",
    ],
)
def test_ordinary_words_stay(request_text: str) -> None:
    assert keys_said(request_text) == []
    assert mask_keys(request_text) == request_text


def test_what_the_agent_wrote_has_the_users_key_masked_too() -> None:
    request = "our key is 8f3a9b2c4d5e6f708192a3b4c5d6e7f8"
    assert "8f3a" not in mask_keys("Set MAIL_KEY=8f3a9b2c4d5e6f708192a3b4c5d6e7f8 on the server.", said_in=request)


def test_a_long_request_is_read_at_once() -> None:
    many = [
        "key ",
        "http://",
        "password is ",
        "key is a1b2c3d4e5, ",
        "login a1b2c3d4e5 ",
        "password for x ",
        "-u a:",
        "key=",
    ]
    many += [
        "| key ",
        "| password | a1b2c3d4 |\n",
        "x as key ",
        "as ",
        "bearer ",
        "bearer a1b2c3d4 ",
        "mysql -p ",
        "```\nkey:\n",
    ]
    many += [
        "a1b2c3d4 as the password ",
        "login / ",
        "login admin:a1b2c3d4 ",
        "ABCD-1234-",
        "key to ",
        "docker login -p a",
    ]
    many += ["admin A1a! ", "A1a!", "-H 'a: ", "auth. ", "\u5bc6\u7801", "PIN:", "(key", "- key "]
    many += ["pw:(", "a1", "a1b2c3 ", "x://a:", "key: https://", "pass,", "password: a1,", "`key` ", "is is is : "]
    lines = [word * (100_000 // len(word)) for word in many]
    lines += [f"key: {'a1' * 50_000}", f"key: {'(' * 50_000}{')' * 50_000}", "key:" + "'" * 100_000]
    lines += [f"|{'key|' * 12_500}\n{'|a|' + chr(10)}" + "|a|\n" * 12_500]
    for text in lines:
        started = time.perf_counter()
        mask_keys(text)
        assert time.perf_counter() - started < 1.5, text[:20]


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


def test_an_ordinary_word_used_as_a_password_stays_an_ordinary_word() -> None:
    """Each "postgres" in the text was taken for the password, and "developer" became "[REDACTED]eloper"."""
    text = "Develop against mysql://dev:dev@localhost/app and update the developer docs for the device page"
    assert mask_keys(text) == text.replace("dev:dev@", f"dev:{REDACTED}@")
    assert keys_said("The database is postgres://postgres:postgres@localhost:5432/app") == []


def test_anything_can_stand_in_a_request() -> None:
    pieces = ["key", "password is", "the token for", ":", "=", "'", '"', "`", "(", "<", ">", "{", "$", "-u a:", "://"]
    pieces += ["@", "/", "a1b2c3d4e5", "\n", ". ", "\x00", "\ud800", "é", "\u3000", "login", ",", "and", "\\", "SG."]
    pieces += ["|", "```", "as the", "to", "bearer", "basic", "mysql ", " -p", "ABCD-1234-EFGH", "**", "Y2k6V2ludGVy"]
    rnd = random.Random(5)  # noqa: S311
    for _ in range(3000):
        text = "".join(rnd.choice(pieces) + rnd.choice(["", " "]) for _ in range(rnd.randrange(1, 30)))
        for value in keys_said(text):
            assert value and value in text
        mask_keys(text, said_in=text)

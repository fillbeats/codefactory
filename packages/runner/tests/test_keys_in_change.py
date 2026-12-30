"""A key in the agent's change is named, so that nobody approves it unseen. With real git and grep."""

import base64
import random
import subprocess
import time
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from codefactory.agent.testing import LocalAgentWorkspace
from codefactory.contracts import KEYS_MAX
from codefactory.core import hide_values
from codefactory.core.logging import _hidden  # pyright: ignore[reportPrivateUsage]
from codefactory.runner.keys_in_change import WORDS_NAME, KeysFound, find_keys
from codefactory.runner.workspace_ops import collect_diff

STRIPE = "sk_live_51HabcdefghijklmnopqrstUV"
GITHUB = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"

Files = Mapping[str, str | bytes | None]


def git(folder: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],  # noqa: S607
        cwd=folder, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def write(folder: Path, files: Files) -> None:
    for name, content in files.items():
        path = folder / name
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)


async def search(
    root: Path,
    after: Files,
    *,
    before: Files | None = None,
    request: str = "Add a mailer",
    config: Mapping[str, str] | None = None,
) -> KeysFound:
    project = root / "project"
    project.mkdir()
    git(project, "init", "-q")
    for name, value in (config or {}).items():
        git(project, "config", name, value)
    write(project, {"README.md": "x\n", **(before or {})})
    git(project, "add", "-A")
    git(project, "commit", "-qm", "base")
    write(project, after)
    ws = LocalAgentWorkspace(root)
    base = git(project, "rev-parse", "HEAD")
    diff = await collect_diff(ws, base)
    found = await find_keys(ws, base, diff.tree, diff.stats.files, request=request)
    assert not (project / WORDS_NAME).exists()
    return found


async def test_a_token_is_named_by_file_and_line(tmp_path: Path) -> None:
    found = await search(tmp_path, {"src/pay.ts": f'import x\n\nconst k = "{STRIPE}"\ndone\n'})
    assert found == KeysFound(["src/pay.ts:3"], complete=True)


async def test_the_line_is_the_one_in_the_new_file(tmp_path: Path) -> None:
    old = "".join(f"line {n}\n" for n in range(100))
    new = old.replace("line 5\n", "").replace("line 50\n", f"a\nb\nk={GITHUB}\n").replace("line 99\n", f"t={STRIPE}")
    found = await search(tmp_path, {"a.txt": new}, before={"a.txt": old})
    lines = new.split("\n")
    assert found.places == [f"a.txt:{lines.index(f'k={GITHUB}') + 1}", f"a.txt:{len(lines)}"]


async def test_a_key_from_the_request_is_found_though_it_looks_like_nothing(tmp_path: Path) -> None:
    key = "8f3a9b2c4d5e.6f7+08192a(3b4c5"
    code = {"src/mail.ts": f'const key = process.env.KEY ?? "{key}";\nconst other = "{key.replace(".", "x")}";\n'}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert (await search(tmp_path / "a", code)).places == []
    assert (await search(tmp_path / "b", code, request=f"Our key is '{key}'")).places == ["src/mail.ts:1"]


async def test_a_key_that_begins_like_a_line_number(tmp_path: Path) -> None:
    key = "4711471147:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
    found = await search(tmp_path, {"bot.py": f"a\nb\n{key}\nT='{key}'\n"}, request=f"The bot's token is {key}")
    assert found == KeysFound(["bot.py:3", "bot.py:4"], complete=True)


async def test_files_that_hold_secrets_are_named_themselves(tmp_path: Path) -> None:
    names = [".env", "app/.env.production", "certs/id_rsa", "store.p12", ".env.example", ".env.local.sample", "env.ts"]
    found = await search(tmp_path, {name: f"A=1\nSTRIPE={STRIPE}\n" for name in names})
    named = [".env", "app/.env.production", "certs/id_rsa", "store.p12"]
    assert found.places == [*named, ".env.example:2", ".env.local.sample:2", "env.ts:2"]


async def test_nothing_is_said_about_what_was_there_or_goes(tmp_path: Path) -> None:
    line = f'k = "{GITHUB}"\n'
    before = {"a.py": f"{line}one\n{line}", ".env": f"K={STRIPE}\nB=2\n", "certs/id_rsa": "x\n", "gone.py": line}
    after = {"a.py": f"{line}two\n", ".env": "B=2\n", "certs/id_rsa": None, "gone.py": None}
    assert await search(tmp_path, after, before=before) == KeysFound([], complete=True)


async def test_what_the_saved_diff_leaves_out_is_searched_too(tmp_path: Path) -> None:
    source = f'export const stripe = new Stripe("{STRIPE}");\n'
    attributes = {".gitattributes": "dist/** -diff\n*.min.js binary\n"}
    after: Files = {
        "a.jsonl": "".join(f'{{"id": {n}, "name": "some fixture of a data file"}}\n' for n in range(130_000)),
        "dist/app.js": source,
        "public/app.min.js": "x();" * 200_000 + source,
        "deploy.ps1": ("one\r\n" + source).encode("utf-16"),
        "photo.bin": b"\x00\x01\xff\n\xfe" + source.encode(),
    }
    found = await search(tmp_path, after, before=attributes)
    assert found.complete
    assert sorted(found.places) == ["deploy.ps1:2", "dist/app.js:1", "photo.bin:2", "public/app.min.js:1"]


async def test_odd_names_and_contents(tmp_path: Path) -> None:
    after: Files = {
        'd ir/ü "q".ts': f"k={GITHUB}\n",
        "header.txt": f"++ b/other.ts\n@@ -1 +1 @@\n\\ No newline\nk={GITHUB}\n",
        "feed.txt": f"a\x0cb\u2028c\rd\nk={GITHUB}",
        "two.txt": "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n",
        "empty/.env": "",
    }
    found = await search(tmp_path, after)
    assert found.complete
    expected = {'d ir/ü \\"q\\".ts:1', "header.txt:4", "feed.txt:2", "two.txt:1"}
    assert set(found.places) == expected


async def test_one_file_does_not_push_the_others_out(tmp_path: Path) -> None:
    after = {"a.py": f"k={GITHUB}\n" * 100, "z.py": f"k={STRIPE}\n"}
    found = await search(tmp_path, after, request="The password is Winter2026")
    assert found.places == ["a.py:1", "a.py:2", "a.py:3", "z.py:1"]


async def test_only_so_many_are_named(tmp_path: Path) -> None:
    after = {f"d{n}/.env": "A=1\n" for n in range(KEYS_MAX + 10)}
    assert len((await search(tmp_path, after)).places) == KEYS_MAX


@pytest.fixture
def passed_on() -> Iterator[str]:
    value = "acme-registry-token-4711"
    hide_values([value])
    yield value
    _hidden.clear()


async def test_a_variable_of_the_users_shell_is_named(tmp_path: Path, passed_on: str) -> None:
    assert (await search(tmp_path, {".npmrc": f"a=1\n//r.example/:_x={passed_on}\n"})).places == [".npmrc:2"]


async def test_a_certificate_passed_too_does_not_push_a_token_out(tmp_path: Path, passed_on: str) -> None:
    lines = [base64.b64encode(random.Random(n).randbytes(48)).decode() for n in range(300)]  # noqa: S311
    hide_values(["\n".join(lines), *lines, "a short one"])
    npmrc = f"//r.example/:_authToken={passed_on}\n"
    assert (await search(tmp_path, {".npmrc": npmrc})).places == [".npmrc:1"]


async def test_a_private_key_in_base64_is_one(tmp_path: Path) -> None:
    def secret(kind: str) -> str:
        pem = f"-----BEGIN {kind}-----\n{'MIIEabcd' * 8}\n-----END {kind}-----\n"
        return f"data:\n  tls: {base64.b64encode(pem.encode()).decode()}\n"

    after = {"secret.yaml": secret("RSA PRIVATE KEY"), "ssh.yaml": secret("OPENSSH PRIVATE KEY")}
    found = await search(tmp_path, {**after, "ca.yaml": secret("CERTIFICATE"), "pub.yaml": secret("PUBLIC KEY")})
    assert found == KeysFound(["secret.yaml:2", "ssh.yaml:2"], complete=True)


async def test_a_private_key_in_base64_may_come_after_something(tmp_path: Path) -> None:
    key = f"-----BEGIN PRIVATE KEY-----\n{'MIIEabcd' * 8}\n-----END PRIVATE KEY-----\n"
    both = base64.b64encode(
        f"-----BEGIN CERTIFICATE-----\n{'MIIDabcd' * 200}\n-----END CERTIFICATE-----\n{key}".encode()
    )
    wrapped = base64.encodebytes(key.encode()).decode()
    found = await search(tmp_path, {"both.yaml": f"a: 1\ntls: {both.decode()}\n", "key.b64": wrapped})
    assert found.complete and found.places[:2] == ["both.yaml:2", "key.b64:1"]


@pytest.mark.parametrize(("chars", "complete"), [(20_000, True), (60_000, False)])
async def test_what_is_cut_counts_as_not_searched(tmp_path: Path, chars: int, complete: bool) -> None:
    """A key at the end of one very long word was lost, and nothing said so."""
    text = f"x=sk-{'a-' * 5}!{'b' * chars}&k={STRIPE}\n"
    found = await search(tmp_path, {"q.txt": text, "z.ts": f'k = "{STRIPE}"\n'})
    assert found == KeysFound(["q.txt:1", "z.ts:1"] if complete else ["z.ts:1"], complete=complete)


async def test_a_long_line_does_not_end_the_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A source map inside the file begins like a token, and can be some megabytes long."""
    monkeypatch.setattr("codefactory.runner.keys_in_change.MAX_FOUND_BYTES", 40_000)
    data = "eyJ2ZXJzaW9uIjoz" + base64.b64encode(random.Random(1).randbytes(150_000)).decode()  # noqa: S311
    built = f"x();\n//# sourceMappingURL=data:application/json;base64,{data}\n"
    found = await search(tmp_path, {"dist/app.js": built, "z.ts": f'\nconst k = "{STRIPE}"\n'})
    assert found == KeysFound(["z.ts:2"], complete=True)


async def test_the_repositorys_own_settings_do_not_mislead(tmp_path: Path) -> None:
    before = {"a.txt": "".join(f"{n}\n" for n in range(1, 7))}
    after = {"a.txt": f"1\nk={GITHUB}\n3\n4\nk={GITHUB}\n6\n"}
    odd = {
        "diff.interHunkContext": "5",
        "diff.context": "9",
        "diff.orderFile": "not-there",
        "diff.noprefix": "true",
        "diff.mnemonicPrefix": "true",
        "diff.external": "false",
        "color.ui": "always",
        "core.quotePath": "false",
    }
    assert await search(tmp_path, after, before=before, config=odd) == KeysFound(["a.txt:2", "a.txt:5"], complete=True)


async def test_a_search_that_does_not_end_is_said(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codefactory.runner.keys_in_change.MAX_FOUND_BYTES", 300)
    after = {"a.py": f"k={GITHUB}\n" * 100, "certs/id_rsa": "x\n"}
    found = await search(tmp_path, after)
    assert not found.complete
    assert found.places[0] == "certs/id_rsa" and "a.py:1" in found.places


async def test_a_large_change_is_searched_quickly(tmp_path: Path) -> None:
    after = {f"d{n}/data.csv": f"{n},some words of a table,eyJust,npm_x,SG.x\n" * 100_000 for n in range(6)}
    started = time.process_time()
    found = await search(tmp_path, {**after, "z.py": f"k={GITHUB}\n"})
    assert found == KeysFound(["z.py:1"], complete=True)
    assert time.process_time() - started < 20

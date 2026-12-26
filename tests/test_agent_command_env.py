"""H1 step A: a command the agent runs inherits an allowlisted environment, never the app's database login or an
API key (nous.utils.agent_command_env)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from nous.utils import AGENT_COMMAND_ENV, agent_command_env, command_start

_SECRETS = {
    "DB_PASSWORD": "app-db-password",
    "DB_USER": "nous_app",
    "ANTHROPIC_API_KEY": "anthropic-key",
    "ANTHROPIC_AUTH_TOKEN": "anthropic-token",
    "CLAUDE_CODE_OAUTH_TOKEN": "oauth-token",
    "OPENAI_API_KEY": "openai-key",
    "NOUS_MODEL_SERVER_KEY": "model-key",
    "NOUS_EMBEDDING_SERVER_KEY": "embedding-key",
    "NOUS_TELEGRAM_BOT_TOKEN": "bot-token",
    "GOOGLE_SERVICE_ACCOUNT_JSON": '{"private_key": "x"}',
    "NOUS_OWNER_ROUTE_SECRET": "owner-secret",
    "TYPESAFE_API_KEY": "judge-key",
}


@pytest.fixture
def env(monkeypatch):
    for name, value in _SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NOUS_SOME_FLAG", "unlisted")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    monkeypatch.setenv("NOUS_WORKSPACE_DIR", "/ws")
    monkeypatch.setenv("DB_HOST", "db.example")
    monkeypatch.setenv("DB_PORT", "6543")
    monkeypatch.setenv("DB_NAME", "nousdb")
    monkeypatch.setenv("NOUS_READER_DB_USER", "nous_reader")
    monkeypatch.setenv("NOUS_READER_DB_PASSWORD", "reader-password")
    return monkeypatch


def test_secrets_are_dropped_and_the_tools_variables_kept(env):
    got = agent_command_env()
    assert not set(_SECRETS) & set(got) and "NOUS_SOME_FLAG" not in got
    assert got["GITHUB_TOKEN"] == "gh-token" and got["NOUS_WORKSPACE_DIR"] == "/ws" and "PATH" in got


def test_the_read_only_login_is_offered_as_pg_variables(env):
    got = agent_command_env()
    assert {k: got[k] for k in ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD")} == {
        "PGHOST": "db.example",
        "PGPORT": "6543",
        "PGDATABASE": "nousdb",
        "PGUSER": "nous_reader",
        "PGPASSWORD": "reader-password",
    }
    assert "app-db-password" not in got.values()


def test_the_lineage_list_is_a_subset():
    from nous.api.builtin_tools import _LINEAGE_BASH_ENV

    assert _LINEAGE_BASH_ENV <= AGENT_COMMAND_ENV


def test_no_reader_password_means_no_pg_variables(env):
    env.setenv("NOUS_READER_DB_PASSWORD", "")
    assert not any(k.startswith("PG") for k in agent_command_env())


@pytest.mark.skipif(sys.platform == "win32", reason="bash tool runs cmd.exe on Windows; ${VAR:-absent} is not expanded")
async def test_the_agents_bash_sees_no_app_login_or_api_key(env, tmp_path):
    from nous.api.builtin_tools import bash_tool

    out = await bash_tool(
        'echo "[${DB_PASSWORD:-absent}] [${ANTHROPIC_API_KEY:-absent}] [${CLAUDE_CODE_OAUTH_TOKEN:-absent}] '
        '[${NOUS_SOME_FLAG:-absent}] [$PGUSER] [$GITHUB_TOKEN]"',
        _workspace_dir=str(tmp_path),
    )
    text = out["content"][0]["text"]
    assert "[absent] [absent] [absent] [absent] [nous_reader] [gh-token]" in text


def test_without_a_command_user_a_command_keeps_the_process_user(monkeypatch):
    monkeypatch.setenv("NOUS_COMMAND_USER", " ")
    env = {"HOME": "/root", "HF_HOME": "/root/cache"}
    assert command_start(env) == {"env": env}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX users")
def test_a_command_user_gets_its_own_ids_and_home(monkeypatch):
    import pwd

    user = pwd.getpwall()[-1]
    monkeypatch.setenv("NOUS_COMMAND_USER", user.pw_name)
    monkeypatch.setattr("os.geteuid", lambda: 1234)
    with pytest.raises(PermissionError, match=f"NOUS_COMMAND_USER is {user.pw_name}"):
        command_start({})
    monkeypatch.setattr("os.geteuid", lambda: 0)
    assert command_start({"HOME": "/root", "HF_HOME": "/root/cache", "GITHUB_TOKEN": "t"}) == {
        "env": {"HOME": user.pw_dir, "USER": user.pw_name, "LOGNAME": user.pw_name, "GITHUB_TOKEN": "t"},
        "user": user.pw_uid,
        "group": user.pw_gid,
        "extra_groups": [],
        "umask": 0o002,
    }


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX users")
async def test_an_unknown_command_user_starts_nothing(monkeypatch, tmp_path):
    from nous.api.builtin_tools import bash_tool

    monkeypatch.setenv("NOUS_COMMAND_USER", "no-such-user")
    out = await bash_tool("touch made", _workspace_dir=str(tmp_path))
    assert "no-such-user" in out["content"][0]["text"] and not (tmp_path / "made").exists()


_START = re.compile(r"await asyncio\.create_subprocess_|^ +(?:\w+ = )?subprocess\.(?:run|Popen|call|check_\w+)\(", re.M)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the file is opened through /proc")
def test_an_unknown_command_user_refuses_a_video(monkeypatch, tmp_path):
    from nous.api.video_inspection import VideoRefused, video_preview

    monkeypatch.setenv("NOUS_COMMAND_USER", "no-such-user")
    (tmp_path / "a.mp4").write_bytes(b"x")
    with (tmp_path / "a.mp4").open("rb") as snapshot, pytest.raises(VideoRefused):
        video_preview(snapshot, webm=False)


def test_every_program_start_uses_the_command_user():
    """The browser's network filter alone does not: it sets rules only root may set, with fixed arguments."""
    root = Path(__file__).resolve().parents[1] / "nous"
    starts, users = {}, {}
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(root).as_posix()
        starts[name] = len(_START.findall(text))
        users[name] = text.count("**command_start(")
    assert starts.pop("browser/firewall.py") == 1
    assert starts == {name: users[name] for name in starts} and sum(users.values()) > 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX users")
def test_a_configured_command_user_must_be_unprivileged(monkeypatch):
    monkeypatch.setenv("NOUS_COMMAND_USER", "root")
    monkeypatch.setattr("os.geteuid", lambda: 0)
    with pytest.raises(PermissionError, match="NOUS_COMMAND_USER"):
        command_start({})

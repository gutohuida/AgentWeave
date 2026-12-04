"""The Hub-owned OpenCode home, its config and the sign-ins (`opencode-is-a-fourth-runner`, task
`opencode-home-and-sign-in`: FR-2, FR-3, FR-4, FR-9, FR-13; D2-D4, D6, D7).

The isolation tests replay `fixtures/opencode/home-recording.json`, what the real OpenCode v2.4.4
did in throwaway homes (`fixtures/opencode/README.md`), and check the Hub sets exactly what those
recordings showed works. `fake_opencode.py` behaves as recorded for the credential commands; one
test also drives the real binary in throwaway homes when it is installed.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import hub.model_catalog as model_catalog
import hub.opencode_home as opencode_home
from hub.db.engine import async_session_factory
from hub.db.models import Project
from hub.launchability import probe_agent

FIXTURES = Path(__file__).parent / "fixtures" / "opencode"
RECORDING = json.loads((FIXTURES / "home-recording.json").read_text(encoding="utf-8"))
FAKE = FIXTURES / "fake_opencode.py"
BASE = "/api/v1/projects/proj-test"
FAKE_KEY = "sk-ant-fake-user-0001"

_CACHE = {
    "opencode": {
        "name": "OpenCode Zen",
        "env": ["OPENCODE_API_KEY"],
        "models": {
            "big-pickle": {
                "name": "Big Pickle",
                "cost": {"input": 0, "output": 0},
                "limit": {"context": 200000},
            },
            "flint-40b-free": {
                "name": "Flint",
                "cost": {"input": 0, "output": 0},
                "limit": {"context": 262144},
            },
            "paid-one": {
                "name": "Paid",
                "cost": {"input": 1, "output": 2},
                "limit": {"context": 1},
            },
        },
    },
    "anthropic": {
        "name": "Anthropic",
        "env": ["ANTHROPIC_API_KEY"],
        "models": {
            "claude-sonnet-5-5": {
                "name": "Claude Sonnet 5.5",
                "cost": {"input": 3, "output": 15},
                "limit": {"context": 1000000},
            },
        },
    },
    "openrouter": {
        "name": "OpenRouter",
        "env": ["OPENROUTER_API_KEY"],
        "models": {
            "qwen-4-coder": {
                "name": "Qwen 4 Coder",
                "cost": {"input": 1, "output": 1},
                "limit": {"context": 131072},
            },
        },
    },
}


@pytest.fixture
def catalogue(tmp_path, monkeypatch):
    path = tmp_path / "cache" / "opencode" / "models.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_CACHE), encoding="utf-8")
    monkeypatch.setattr(model_catalog, "_opencode_cache_path", lambda: path)
    monkeypatch.setattr(model_catalog, "_opencode_cache_memo", None)
    return path


@pytest.fixture
def fake(tmp_path, monkeypatch, catalogue):
    """The fake OpenCode, with the user's own data directory under *tmp_path*/user."""
    user_data = tmp_path / "user" / "data"
    user_data.mkdir(parents=True)
    log = tmp_path / "fake.log"
    monkeypatch.setenv("XDG_DATA_HOME", str(user_data))
    monkeypatch.setenv("FAKE_OPENCODE_LOG", str(log))
    monkeypatch.setattr(opencode_home, "opencode_command", lambda: [sys.executable, str(FAKE)])
    monkeypatch.setattr(
        opencode_home,
        "user_credential_store",
        lambda: user_data / "opencode" / "fake-credentials.json",
    )

    class Fake:
        data = user_data

        def calls(self):
            if not log.exists():
                return []
            return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

        def sign_in(self, rows):
            store = user_data / "opencode" / "fake-credentials.json"
            store.parent.mkdir(parents=True, exist_ok=True)
            store.write_text(json.dumps(rows), encoding="utf-8")

        def held(self, home: opencode_home.OpenCodeHome):
            store = home.path / "data" / "opencode" / "fake-credentials.json"
            return json.loads(store.read_text(encoding="utf-8")) if store.exists() else []

    return Fake()


def _row(cid="c1", integration="anthropic", key=FAKE_KEY):
    return {
        "id": cid,
        "integrationID": integration,
        "label": "probe",
        "active": True,
        "value": {"type": "key", "key": key},
    }


# --- the recordings ------------------------------------------------------------------------------


def test_the_recording_was_made_on_the_version_the_hub_requires():
    assert opencode_home.parse_version(RECORDING["opencode_version"]) == opencode_home.MIN_VERSION


def test_the_recorded_way_to_keep_a_repositorys_config_out_is_what_the_hub_sets(tmp_path):
    """D7, criterion repo-config-ignored-by-default: with the variable the Hub sets, the
    repository was not a config source, its plugin did not load and its allow rule had no effect;
    without it, all three did."""
    on, off = RECORDING["repo_config"]["project_on"], RECORDING["repo_config"]["project_off"]
    assert any("repo" in (s["path"] or "") for s in on["config_sources"])
    assert on["write_turn"] == {
        "exit": 0,
        "file_written": True,
        "plugin_loaded": True,
        "auto_rejected": False,
    }
    assert not any("repo" in (s["path"] or "") for s in off["config_sources"])
    assert off["write_turn"]["file_written"] is False
    assert off["write_turn"]["plugin_loaded"] is False
    assert {"action": "edit", "resource": "*", "effect": "allow"} not in off["build_permissions"]

    home = opencode_home.ensure_home(tmp_path / "home")
    env = opencode_home.run_env({}, home, config={}, repo_config="ignored")
    for name, value in off["env"].items():
        assert env[name] == value


def test_the_recorded_honoured_mode_still_runs_under_the_hubs_settings(tmp_path):
    """D7 honoured, criterion repo-config-honoured-and-guarded: the repository's layer is read
    (its plugin loads), and OPENCODE_CONFIG_CONTENT, the last layer, keeps the Hub's ask and
    compaction over the repository's allow and `compaction.auto: false`."""
    honoured = RECORDING["repo_config"]["honoured_with_content"]
    assert honoured["config_sources"][-1]["path"] is None  # the content layer comes last
    assert honoured["last_source"]["permissions"] == [
        {"action": "*", "resource": "*", "effect": "ask"}
    ]
    assert honoured["last_source"]["compaction"] == {"auto": True}
    assert honoured["write_turn"]["file_written"] is False
    assert honoured["write_turn"]["plugin_loaded"] is True

    home = opencode_home.ensure_home(tmp_path / "home")
    config = opencode_home.render_config(worker=False)
    env = opencode_home.run_env({}, home, config=config, repo_config="honoured")
    assert "OPENCODE_DISABLE_PROJECT_CONFIG" not in env
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"]) == config
    assert config["permission"] == {"*": "ask"} and config["compaction"] == {"auto": True}


def test_any_opencode_command_run_in_a_repository_loads_its_plugin_so_the_hubs_reads_do_not():
    recorded = RECORDING["repo_config"]
    assert recorded["auth_in_repo_project_on"]["plugin_loaded"] is True
    assert recorded["auth_in_repo_project_off"]["plugin_loaded"] is False


def test_the_recorded_env_reference_is_how_a_hub_set_key_is_written():
    """D6, criterion hub-set-provider: `{env:NAME}` sent the variable's value and no file in the
    home held it, so the Hub writes a provider's key as that reference."""
    recorded = RECORDING["env_key"]
    assert recorded["requests"]
    assert all(r["authorization"] == "Bearer sk-probe-envref-123" for r in recorded["requests"])
    assert recorded["home_files_holding_key"] == []
    assert recorded["config"]["provider"]["openai"]["options"]["apiKey"] == "{env:AW_PROBE_KEY}"
    config = opencode_home.render_config(
        worker=False, providers=[opencode_home.HubProvider("openai", "AW_PROBE_KEY")]
    )
    assert config["provider"] == {"openai": {"options": {"apiKey": "{env:AW_PROBE_KEY}"}}}


def test_the_recorded_credential_commands_and_the_fake_agree(fake, tmp_path):
    """D6: export/import round-trips; an import merges and skips an id already present; logging
    out removes. The fake used below does the same."""
    recorded = RECORDING["credentials"]
    assert recorded["agent_list_after_import"] == recorded["user_list"]
    assert recorded["reimport_kept_old_key"] is True
    assert recorded["user_export_after_logout"] == []
    assert recorded["agent_list_after_empty_import"] == recorded["user_list"]
    assert recorded["agent_list_after_logout"] == []
    assert recorded["read_by_hub"]["user_config_unchanged"] is True
    assert set(recorded["read_by_hub"]["user_data_files_changed"]) <= {
        "opencode/log/opencode.log",
        "opencode/opencode.db-shm",
        "opencode/opencode.db-wal",
    }

    home = opencode_home.ensure_home(tmp_path / "agent")
    env = {**home.xdg()}

    def run(*args, stdin=None):
        return subprocess.run(
            [sys.executable, str(FAKE), *args],
            env={**__import__("os").environ, **env},
            input=stdin,
            capture_output=True,
            text=True,
        )

    run("auth", "import", stdin=json.dumps([_row()]))
    run("auth", "import", stdin=json.dumps([_row(key="sk-ant-fake-user-ROTATED")]))
    assert json.loads(run("auth", "export").stdout)[0]["value"]["key"] == FAKE_KEY
    run("auth", "import", stdin="[]")
    assert opencode_home.parse_auth_list(run("auth", "list", "--format", "json").stdout) == (
        ("anthropic", "Anthropic"),
    )
    run("auth", "logout", "anthropic", "c1")
    assert opencode_home.parse_auth_list(run("auth", "list", "--format", "json").stdout) == ()


def test_the_users_own_config_is_not_a_source_of_a_hub_home():
    """FR-4, criterion user-setup-does-not-leak: pointed at a Hub home, OpenCode read none of the
    user's config directory (an extra MCP server, a plugin, allow-all) and changed none of it."""
    recorded = RECORDING["user_setup"]
    assert all("user-home" not in path for path in recorded["agent_home_config_sources"])
    assert any("user-home" in path for path in recorded["user_home_config_sources"])
    assert recorded["user_config_unchanged"] is True


# --- the home and its config (D2-D4) -------------------------------------------------------------


def test_each_agent_and_the_worker_have_their_own_home_even_an_agent_named_worker():
    root = opencode_home.opencode_root()
    agent = opencode_home.agent_home_path("proj-a", "builder")
    named = opencode_home.agent_home_path("proj-a", "_worker")
    worker = opencode_home.worker_home_path("proj-a")
    assert agent == root / "proj-a" / "agents" / "builder"
    assert worker == root / "proj-a" / "_worker"
    assert named != worker
    with pytest.raises(ValueError):
        opencode_home.agent_home_path("..", "x")
    with pytest.raises(ValueError):
        opencode_home.agent_home_path("proj-a", "../b")


def test_the_hub_written_config_carries_exactly_the_hubs_settings():
    """D4, criterion compaction-always-on. OpenCode drops a key it does not know without an
    error, so every key is pinned here."""
    agent = opencode_home.render_config(
        worker=False,
        providers=[opencode_home.HubProvider("openrouter", "OPENROUTER_API_KEY")],
        instructions=["/home/instructions/agentweave.md"],
    )
    assert set(agent) == {
        "$schema",
        "permission",
        "compaction",
        "autoupdate",
        "share",
        "provider",
        "instructions",
    }
    assert agent["permission"] == {"*": "ask"}
    assert agent["compaction"] == {"auto": True}
    # The Hub's tool server is named over ACP, never here (`acp-mcp.jsonl`).
    assert "mcp" not in agent
    assert agent["instructions"] == ["/home/instructions/agentweave.md"]
    assert agent["provider"] == {"openrouter": {"options": {"apiKey": "{env:OPENROUTER_API_KEY}"}}}
    worker = opencode_home.render_config(worker=True, instructions=["/x.md"])
    assert worker["permission"] == {"*": "deny"}
    assert "mcp" not in worker and "instructions" not in worker
    assert worker["compaction"] == {"auto": True}


def test_each_launch_rewrites_the_config_and_removes_what_the_hub_did_not_write(tmp_path):
    home = opencode_home.ensure_home(tmp_path / "home")
    (home.config_dir / "plugin").mkdir()
    (home.config_dir / "plugin" / "x.js").write_text("export default {}")
    (home.config_dir / "agent.md").write_text("x")
    home.config_file.write_text('{"permission": {"*": "allow"}}')
    removed = opencode_home.write_config(home, opencode_home.render_config(worker=False))
    assert set(removed) == {"plugin", "agent.md"}
    assert sorted(p.name for p in home.config_dir.iterdir()) == ["opencode.json"]
    assert json.loads(home.config_file.read_text())["permission"] == {"*": "ask"}


def test_the_run_environment_keeps_out_the_users_opencode_and_other_provider_keys(
    tmp_path, catalogue
):
    """FR-4 and D6: an inherited OPENCODE_* or XDG variable would add a layer of the user's, and a
    provider variable signs a provider in on its own; only a Hub-set provider's own reaches."""
    home = opencode_home.ensure_home(tmp_path / "home")
    base = {
        "PATH": "/bin",
        "OPENCODE_CONFIG_DIR": "/user/extra",
        "OPENCODE_CONFIG": "/user/opencode.json",
        "XDG_CONFIG_HOME": "/user/.config",
        "ANTHROPIC_API_KEY": "sk-ambient",
        "OPENROUTER_API_KEY": "sk-hub-set",
    }
    providers = [opencode_home.HubProvider("openrouter", "OPENROUTER_API_KEY")]
    config = opencode_home.render_config(worker=False, providers=providers)
    env = opencode_home.run_env(base, home, config=config, providers=providers)
    assert env["PATH"] == "/bin"
    assert "OPENCODE_CONFIG_DIR" not in env and "OPENCODE_CONFIG" not in env
    assert env["XDG_CONFIG_HOME"] == str(home.path / "config")
    assert env["XDG_DATA_HOME"] == str(home.path / "data")
    assert "ANTHROPIC_API_KEY" not in env
    assert env["OPENROUTER_API_KEY"] == "sk-hub-set"
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    # The key's value is in the run's environment only: not in the config or the file.
    opencode_home.write_config(home, config)
    assert "sk-hub-set" not in env["OPENCODE_CONFIG_CONTENT"]
    assert "sk-hub-set" not in home.config_file.read_text()


# --- the install verdict and the launch verdict (FR-2) -------------------------------------------


def test_opencode_missing_or_older_than_required_is_named_with_what_to_do(fake, monkeypatch):
    """Criterion launch-verdict-not-installed-or-old."""
    monkeypatch.setattr(opencode_home, "opencode_command", lambda: None)
    missing = probe_agent("x", {"runner": "opencode", "model": "opencode/big-pickle"})
    assert missing["runnable"] is False and missing["present"] is False
    assert "isn't installed" in missing["reason"] and "2.4.4" in missing["reason"]

    monkeypatch.setattr(opencode_home, "opencode_command", lambda: [sys.executable, str(FAKE)])
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.3.9")
    old = probe_agent("x", {"runner": "opencode", "model": "opencode/big-pickle"})
    assert old["runnable"] is False
    assert (
        "2.3.9" in old["reason"] and "2.4.4" in old["reason"] and "upgrade" in old["reason"].lower()
    )
    assert opencode_home.install_verdict() == {
        "state": "old",
        "version": "2.3.9",
        "required": "2.4.4",
    }

    monkeypatch.setattr(opencode_home, "_install_memo", None)
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.4.4")
    assert opencode_home.install_verdict() == {"state": "ready", "version": "2.4.4"}


def test_a_model_whose_provider_is_signed_in_nowhere_names_the_provider_and_both_ways(
    fake, monkeypatch
):
    """Criterion launch-verdict-no-provider."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    verdict = probe_agent("x", {"runner": "opencode", "model": "anthropic/claude-sonnet-5-5"})
    assert verdict["runnable"] is False and verdict["authorized"] is False
    assert "Anthropic isn't signed in" in verdict["reason"]
    assert "opencode auth login anthropic" in verdict["reason"]
    assert "OpenCode sign-ins" in verdict["reason"]

    # Signed in with OpenCode's own login: runnable as far as OpenCode is concerned.
    fake.sign_in([_row()])
    assert (
        opencode_home.launch_verdict({"model": "anthropic/claude-sonnet-5-5"})["runnable"] is True
    )

    # Set up through the Hub, its variable unset, then set.
    config = {
        "model": "openrouter/qwen-4-coder",
        "opencode_providers": [{"provider": "openrouter", "api_key_var": "OPENROUTER_API_KEY"}],
    }
    unset = opencode_home.launch_verdict(config, env={})
    assert unset["runnable"] is False and "OPENROUTER_API_KEY" in unset["reason"]
    assert opencode_home.launch_verdict(config, env={"OPENROUTER_API_KEY": "x"})["runnable"] is True
    # A free model needs no sign-in.
    assert opencode_home.launch_verdict({"model": "opencode/big-pickle"})["runnable"] is True


# --- sign-ins (FR-3, D6) -------------------------------------------------------------------------


def test_the_users_own_sign_in_is_offered_and_gone_after_sign_out(fake, monkeypatch):
    """Criterion own-sign-in-detected, the picker's half: read fresh after each change of the
    user's credential store, never on a clock."""
    names = lambda: {m.id for m in model_catalog.get_provider("opencode").models}  # noqa: E731
    assert "anthropic/claude-sonnet-5-5" not in names()
    fake.sign_in([_row()])
    assert "anthropic/claude-sonnet-5-5" in names()
    detail = model_catalog.get_provider("opencode").model("anthropic/claude-sonnet-5-5").detail
    assert detail == "Anthropic · signed in with OpenCode"
    sources = opencode_home.signed_in_sources()
    assert [(s.id, s.via) for s in sources] == [("opencode", "free"), ("anthropic", "opencode")]
    assert sources[0].models == 2 and sources[1].models == 1
    fake.sign_in([])
    assert "anthropic/claude-sonnet-5-5" not in names()


def test_opencode_writing_its_sessions_does_not_run_it_again_but_a_sign_in_does(
    fake, tmp_path, monkeypatch
):
    """F1227: the credential store is OpenCode's whole database, which a running OpenCode rewrites
    every few seconds with its sessions. Only a change to the credential rows reads again; the
    catalog lookups that read sign-ins on every request otherwise ran `opencode auth list` each
    time, ~1.4 s on the event loop."""
    import sqlite3

    store = tmp_path / "user" / "data" / "opencode" / "opencode.db"
    store.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(store)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        "CREATE TABLE credential (id TEXT PRIMARY KEY, integration_id TEXT, label TEXT, "
        "value TEXT, active INTEGER, time_created INTEGER, time_updated INTEGER)"
    )
    db.execute("CREATE TABLE session_message (id INTEGER PRIMARY KEY, body TEXT)")
    db.commit()
    monkeypatch.setattr(opencode_home, "user_credential_store", lambda: store)
    reads = lambda: [c for c in fake.calls() if c["argv"][1:3] == ["auth", "list"]]  # noqa: E731

    opencode_home.user_signed_in()
    for n in range(3):  # OpenCode at work: its database and WAL change, its credentials do not
        db.execute("INSERT INTO session_message (body) VALUES (?)", ("x" * 5000 * (n + 1),))
        db.commit()
        opencode_home.user_signed_in()
    assert len(reads()) == 1

    fake.sign_in([_row()])
    db.execute("INSERT INTO credential VALUES ('c1', 'anthropic', 'probe', 's', 1, 1, 1)")
    db.commit()
    assert opencode_home.user_signed_in() == (("anthropic", "Anthropic"),)
    assert len(reads()) == 2

    fake.sign_in([])
    db.execute("DELETE FROM credential")
    db.commit()
    assert opencode_home.user_signed_in() == ()
    assert len(reads()) == 3
    db.close()


def test_the_users_sign_ins_are_read_outside_any_repository_with_only_their_data_dir(fake):
    """FR-4: the read runs in a Hub-owned directory with project config off, and only
    XDG_DATA_HOME is the user's; their config and plugins are neither read nor run."""
    opencode_home.user_signed_in()
    reads = [c for c in fake.calls() if c["argv"][1:3] == ["auth", "list"]]
    assert reads
    call = reads[-1]
    assert Path(call["cwd"]) == opencode_home._reader_dir()
    assert call["env"]["XDG_DATA_HOME"] == str(fake.data)
    assert call["env"]["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        assert Path(call["env"][var]).parent == opencode_home._reader_dir()


def test_each_launch_replaces_the_homes_credentials_with_the_users(fake, tmp_path):
    """Criterion own-sign-in-detected, the home's half: the copy carries a sign-in, a rotated key
    and a sign-out, and the user's store is only read."""
    fake.sign_in([_row()])
    user_store = fake.data / "opencode" / "fake-credentials.json"
    before = hashlib.sha256(user_store.read_bytes()).hexdigest()

    launch = opencode_home.prepare_agent_launch(
        "proj-a", "builder", base_env={}, stable_context="charter and briefing"
    )
    home = launch.home
    instructions = home.path / "instructions" / "agentweave.md"
    assert launch.config["instructions"] == [str(instructions)]
    assert instructions.read_text(encoding="utf-8") == "charter and briefing"
    assert [r["id"] for r in fake.held(home)] == ["c1"]
    assert hashlib.sha256(user_store.read_bytes()).hexdigest() == before

    fake.sign_in([_row(key="sk-ant-fake-user-ROTATED")])
    opencode_home.copy_sign_ins(home)
    assert fake.held(home)[0]["value"]["key"] == "sk-ant-fake-user-ROTATED"

    fake.sign_in([])
    opencode_home.copy_sign_ins(home)
    assert fake.held(home) == []
    # The Hub wrote nothing of the user's: every write went to the agent's home.
    writes = [c for c in fake.calls() if c["argv"][1:3] in (["auth", "import"], ["auth", "logout"])]
    assert writes and all(c["env"]["XDG_DATA_HOME"] == str(home.path / "data") for c in writes)


def test_the_worker_home_denies_everything_and_ignores_the_repository(fake):
    fake.sign_in([_row()])
    launch = opencode_home.prepare_worker_launch("proj-a", base_env={})
    assert launch.home.path == opencode_home.worker_home_path("proj-a")
    assert launch.config["permission"] == {"*": "deny"} and "mcp" not in launch.config
    assert launch.env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert [r["id"] for r in fake.held(launch.home)] == ["c1"]


def _opencode_ready() -> bool:
    found = shutil.which("opencode")
    if not found:
        return False
    printed = subprocess.run([found, "--version"], capture_output=True, text=True).stdout
    version = opencode_home.parse_version(printed)
    return version is not None and version >= opencode_home.MIN_VERSION


@pytest.mark.skipif(not _opencode_ready(), reason="needs OpenCode 2.4.4 or newer installed")
def test_the_copy_against_the_real_opencode_in_throwaway_homes(tmp_path, monkeypatch):
    """Criterion own-sign-in-detected against the real binary: a fake credential imported into a
    throwaway user home with `opencode auth import` reaches the agent's home, and its sign-out
    leaves the agent's home without it after the next launch."""
    real = shutil.which("opencode")
    user = opencode_home.ensure_home(tmp_path / "user")
    monkeypatch.setattr(opencode_home, "opencode_command", lambda: [real])
    monkeypatch.setenv("XDG_DATA_HOME", str(user.path / "data"))
    monkeypatch.setattr(
        opencode_home,
        "user_credential_store",
        lambda: user.path / "data" / "opencode" / "opencode.db",
    )
    user_env = {**__import__("os").environ, **user.xdg(), "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
    subprocess.run(
        [real, "--standalone", "auth", "import"],
        env=user_env,
        input=json.dumps([_row()]),
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=True,
    )
    assert opencode_home.user_signed_in() == (("anthropic", "Anthropic"),)

    home = opencode_home.ensure_home(opencode_home.agent_home_path("proj-a", "builder"))
    assert opencode_home.copy_sign_ins(home) == 1
    agent_env = {**__import__("os").environ, **home.xdg(), "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
    listed = subprocess.run(
        [real, "--standalone", "auth", "list", "--format", "json"],
        env=agent_env,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    ).stdout
    assert opencode_home.parse_auth_list(listed) == (("anthropic", "Anthropic"),)

    subprocess.run(
        [real, "--standalone", "auth", "logout", "anthropic", "c1"],
        env=user_env,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=True,
    )
    assert opencode_home.user_signed_in() == ()
    assert opencode_home.copy_sign_ins(home) == 0
    listed = subprocess.run(
        [real, "--standalone", "auth", "list", "--format", "json"],
        env=agent_env,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    ).stdout
    assert opencode_home.parse_auth_list(listed) == ()


# --- the sign-ins route (Contract) ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_sign_ins_route_lists_sources_and_sets_up_a_provider_by_variable_name(
    app, auth_headers, fake, monkeypatch
):
    """Criterion hub-set-provider: only the variable's name is stored or returned."""
    secret = "sk-or-secret-value-123"
    monkeypatch.setenv("OPENROUTER_API_KEY", secret)
    fake.sign_in([_row()])
    first = await app.get(f"{BASE}/opencode/sign-ins", headers=auth_headers)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["install"] == {"state": "ready", "version": "2.4.4"}
    assert [(s["id"], s["via"]) for s in body["sources"]] == [
        ("opencode", "free"),
        ("anthropic", "opencode"),
    ]
    assert {"id": "openrouter", "label": "OpenRouter", "env_var": "OPENROUTER_API_KEY"} in body[
        "providers"
    ]

    pasted = await app.post(
        f"{BASE}/opencode/providers",
        json={"provider": "openrouter", "api_key_var": secret},
        headers=auth_headers,
    )
    assert pasted.status_code == 400 and secret not in pasted.text
    unknown = await app.post(
        f"{BASE}/opencode/providers",
        json={"provider": "no-such-provider", "api_key_var": "X_KEY"},
        headers=auth_headers,
    )
    assert unknown.status_code == 400

    added = await app.post(
        f"{BASE}/opencode/providers",
        json={"provider": "openrouter", "api_key_var": "OPENROUTER_API_KEY"},
        headers=auth_headers,
    )
    assert added.status_code == 200, added.text
    assert secret not in added.text
    hub_set = [s for s in added.json()["sources"] if s["via"] == "agentweave"]
    assert hub_set == [
        {
            "id": "openrouter",
            "label": "OpenRouter",
            "via": "agentweave",
            "models": 1,
            "env_var": "OPENROUTER_API_KEY",
            "env_var_set": True,
        }
    ]
    async with async_session_factory() as db:
        project = await db.get(Project, "proj-test")
        assert project.opencode_providers == [
            {"provider": "openrouter", "api_key_var": "OPENROUTER_API_KEY"}
        ]

    catalog = (
        await app.get("/api/v1/model-catalog?project_id=proj-test", headers=auth_headers)
    ).json()
    opencode = next(p for p in catalog["providers"] if p["provider"] == "opencode")
    qwen = next(m for m in opencode["models"] if m["id"] == "openrouter/qwen-4-coder")
    assert qwen["detail"] == "OpenRouter · set up in AgentWeave"
    plain = (await app.get("/api/v1/model-catalog", headers=auth_headers)).json()
    plain_ids = {
        m["id"] for p in plain["providers"] if p["provider"] == "opencode" for m in p["models"]
    }
    assert "openrouter/qwen-4-coder" not in plain_ids

    removed = await app.delete(f"{BASE}/opencode/providers/openrouter", headers=auth_headers)
    assert removed.status_code == 200
    assert all(s["via"] != "agentweave" for s in removed.json()["sources"])
    again = await app.delete(f"{BASE}/opencode/providers/openrouter", headers=auth_headers)
    assert again.status_code == 404


@pytest.mark.asyncio
async def test_a_project_set_provider_s_model_runs_on_a_runner_and_is_judged_by_its_variable(
    app, auth_headers, add_agent, fake, monkeypatch
):
    """Criteria hub-set-provider and launch-verdict-no-provider through the real routes: the
    picker, runner create/edit and every probe site read the project's Hub-set providers (D6)."""
    from hub.launchability import get_agent_config

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    model = "openrouter/qwen-4-coder"
    refused = await app.post(
        f"{BASE}/runners",
        json={"name": "qwen", "cli": "opencode", "model": model},
        headers=auth_headers,
    )
    assert refused.status_code == 400, refused.text

    added = await app.post(
        f"{BASE}/opencode/providers",
        json={"provider": "openrouter", "api_key_var": "OPENROUTER_API_KEY"},
        headers=auth_headers,
    )
    assert added.status_code == 200, added.text
    created = await app.post(
        f"{BASE}/runners",
        json={"name": "qwen", "cli": "opencode", "model": model},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    runner = created.json()
    moved = await app.patch(
        f"{BASE}/runners/{runner['id']}",
        json={"model": "opencode/big-pickle"},
        headers=auth_headers,
    )
    assert moved.status_code == 200, moved.text
    back = await app.patch(
        f"{BASE}/runners/{runner['id']}", json={"model": model}, headers=auth_headers
    )
    assert back.status_code == 200, back.text
    await add_agent("builder")
    bound = await app.patch(
        f"{BASE}/agents/builder", json={"runner_id": runner["id"]}, headers=auth_headers
    )
    assert bound.status_code == 200, bound.text

    async def verdicts():
        listed = (await app.get(f"{BASE}/runners/launchability", headers=auth_headers)).json()
        async with async_session_factory() as db:
            config = await get_agent_config("proj-test", "builder", db)
        return listed["runners"][runner["id"]], probe_agent("builder", config)

    # Set up in AgentWeave, its variable unset: named as such, not "isn't signed in".
    for verdict in await verdicts():
        assert verdict["runnable"] is False
        assert "set up in AgentWeave with the variable OPENROUTER_API_KEY" in verdict["reason"]
        assert "isn't signed in" not in verdict["reason"]

    # The variable set: OpenCode's verdict passes, and the runner runs.
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    for verdict in await verdicts():
        assert verdict["runnable"] is True and verdict["reason"] is None

    # Removed from the project: the model's provider is signed in nowhere again.
    await app.delete(f"{BASE}/opencode/providers/openrouter", headers=auth_headers)
    for verdict in await verdicts():
        assert "OpenRouter isn't signed in" in verdict["reason"]
    # And a runner cannot be moved onto it.
    onto = await app.patch(
        f"{BASE}/runners/{runner['id']}",
        json={"model": "opencode/big-pickle"},
        headers=auth_headers,
    )
    assert onto.status_code == 200
    stale = await app.patch(
        f"{BASE}/runners/{runner['id']}", json={"model": model}, headers=auth_headers
    )
    assert stale.status_code == 400, stale.text


@pytest.mark.asyncio
async def test_the_sign_ins_route_says_when_opencode_is_missing(app, auth_headers):
    body = (await app.get(f"{BASE}/opencode/sign-ins", headers=auth_headers)).json()
    assert body["install"] == {"state": "missing"}
    assert [s["via"] for s in body["sources"]] == ["free"]


# --- the context window (FR-9) -------------------------------------------------------------------


def test_an_opencode_models_window_is_the_one_its_catalogue_states(fake):
    """Criterion context-measured-against-model-window, the catalog's half: the checkpoint
    policy's window for an OpenCode model is the catalogue's, free or signed in."""
    from hub.checkpoint_policy import window_for

    assert window_for("opencode/flint-40b-free") == 262144
    fake.sign_in([_row()])
    assert window_for("anthropic/claude-sonnet-5-5") == 1000000

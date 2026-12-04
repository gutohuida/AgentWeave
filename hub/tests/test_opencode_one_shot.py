"""The OpenCode adapter's one-shot members (`opencode-is-a-fourth-runner`, FR-11)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from hub import model_catalog, opencode_home
from hub.runner_adapters import get_adapter
from hub.runner_adapters.one_shot import stdin_of

FIXTURE = Path(__file__).parent / "fixtures" / "opencode" / "run-json-printing.jsonl"


def _stdout_of(path: Path) -> str:
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(raw)
        if row.get("dir") == "recv" and row.get("stream") == "stdout":
            lines.append(row["raw"])
    return "\n".join(lines)


def _step(kind: str, **part: Any) -> str:
    return json.dumps({"type": kind, "part": part})


@pytest.fixture()
def adapter(monkeypatch):
    monkeypatch.setattr(opencode_home, "opencode_command", lambda: ["/bin/opencode"])
    found = get_adapter("opencode")
    assert found is not None
    return found


def test_the_recorded_run_gives_its_answer_and_usage(adapter):
    answer, usage, error = adapter.parse_one_shot(_stdout_of(FIXTURE))
    assert error is None
    assert answer == "DONE"
    assert usage.input_tokens == 16946  # the recorded run has two steps, summed
    assert usage.output_tokens == 45
    assert usage.cache_read_tokens == 3840
    assert usage.cost_usd_micros == 0


def test_usage_and_cost_are_summed_over_every_step(adapter):
    out = "\n".join(
        [
            _step("step_start"),
            _step("step_finish", cost=0.5, tokens={"input": 3, "output": 2, "cache": {"read": 1}}),
            _step("step_start"),
            _step("text", text="final"),
            _step(
                "step_finish",
                cost=0.25,
                tokens={"input": 4, "output": 1, "reasoning": 7, "cache": {"write": 9}},
            ),
        ]
    )
    answer, usage, error = adapter.parse_one_shot(out)
    assert (answer, error) == ("final", None)
    assert (usage.input_tokens, usage.output_tokens) == (7, 3)
    assert (usage.cache_read_tokens, usage.cache_write_tokens) == (1, 9)
    assert usage.reasoning_tokens == 7
    assert usage.cost_usd_micros == 750_000


def test_an_error_event_is_the_failure(adapter):
    out = json.dumps({"type": "error", "error": {"name": "X", "data": {"message": "no key"}}})
    answer, _usage, error = adapter.parse_one_shot(out)
    assert answer is None and "no key" in (error or "")
    failure = adapter.one_shot_failure(out)
    assert failure is not None and "no key" in failure.reason


def test_no_text_is_an_error(adapter):
    answer, usage, error = adapter.parse_one_shot("")
    assert answer is None and error and usage.input_tokens is None


def test_the_call_offers_no_tool_and_carries_the_prompt_on_stdin(adapter):
    cmd = adapter.one_shot("title", model="opencode/big-pickle", prompt="hi @x", system="sys")
    assert list(cmd)[:5] == ["/bin/opencode", "run", "--format", "json", "--standalone"]
    assert list(cmd)[5:7] == ["--model", "opencode/big-pickle"]
    assert "--auto" not in cmd and "--file" not in cmd
    assert stdin_of(cmd).startswith("sys\n\nhi ")


def test_without_opencode_the_call_cannot_spawn(monkeypatch):
    monkeypatch.setattr(opencode_home, "opencode_command", lambda: None)
    found = get_adapter("opencode")
    with pytest.raises(FileNotFoundError):
        found.one_shot("worker", model=None, prompt="p")


def test_the_environment_is_the_worker_home_with_every_tool_denied(adapter, monkeypatch, tmp_path):
    monkeypatch.setattr(opencode_home, "copy_sign_ins", lambda home: 0)
    monkeypatch.setenv("OPENCODE_CONFIG", "/users/own.json")
    env = adapter.one_shot_env("worker", {"project_id": "proj-abc"})
    assert env is not None and "OPENCODE_CONFIG" not in env
    config: Dict[str, Any] = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert config["permission"] == {"*": "deny"}
    assert "proj-abc" in env["XDG_CONFIG_HOME"] and "_worker" in env["XDG_CONFIG_HOME"]


def test_the_environment_needs_the_project(adapter):
    with pytest.raises(FileNotFoundError):
        adapter.one_shot_env("worker", {})


def _cache(monkeypatch, models: Dict[str, Any]) -> None:
    monkeypatch.setattr(
        model_catalog, "_opencode_cache", lambda: ({"opencode": {"models": models}}, None)
    )


def test_a_file_is_attached_only_where_the_model_takes_images(adapter, monkeypatch):
    _cache(
        monkeypatch,
        {
            "seer-free": {"modalities": {"input": ["text", "image"]}},
            "blind-free": {"modalities": {"input": ["text"]}},
        },
    )
    seeing = adapter.read_one_shot(model="opencode/seer-free", prompt="read", files=["/tmp/a.png"])
    assert seeing is not None
    argv = list(seeing)
    assert argv[argv.index("--file") + 1] == "/tmp/a.png"
    assert adapter.read_one_shot(model="opencode/blind-free", prompt="p", files=["/a.png"]) is None
    assert adapter.read_one_shot(model="opencode/unknown", prompt="p", files=["/a.png"]) is None
    assert adapter.read_one_shot(model="opencode/seer-free", prompt="p") is None
    assert adapter.reads_file("opencode/seer-free") and not adapter.reads_file(
        "opencode/blind-free"
    )


def test_the_data_in_the_prompt_callers_read_no_directory(adapter):
    # Pre-mortems and retrospectives read a directory with a Read tool; no tool is offered here,
    # so their data goes in the prompt.
    assert adapter.one_shot_reads_files is False

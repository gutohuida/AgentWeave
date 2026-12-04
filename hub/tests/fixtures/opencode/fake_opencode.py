"""A stand-in for `opencode` that does what `home-recording.json` recorded the real one doing.

Only what `hub/hub/opencode_home.py` runs: `--version`, and `auth list --format json`, `auth
export`, `auth import` (stdin) and `auth logout <integration> <id>`, each against the credentials
of the home `XDG_DATA_HOME` names. As recorded on v2.4.4, an import merges and skips an id already
present. `FAKE_OPENCODE_VERSION` sets what `--version` prints; `FAKE_OPENCODE_LOG` names a file
each call appends its arguments, working directory and OpenCode environment to.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

NAMES = {"anthropic": "Anthropic", "openai": "OpenAI", "openrouter": "OpenRouter"}


def _store() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "opencode" / "fake-credentials.json"


def _load() -> list:
    try:
        return json.loads(_store().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save(rows: list) -> None:
    _store().parent.mkdir(parents=True, exist_ok=True)
    _store().write_text(json.dumps(rows), encoding="utf-8")


def main(argv: list) -> int:
    log = os.environ.get("FAKE_OPENCODE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            seen = {k: v for k, v in os.environ.items() if k.startswith(("OPENCODE_", "XDG_"))}
            handle.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "env": seen}) + "\n")
    args = [a for a in argv if a not in ("--standalone",)]
    if "--log-level" in args:
        index = args.index("--log-level")
        del args[index : index + 2]
    if args == ["--version"]:
        print(os.environ.get("FAKE_OPENCODE_VERSION", "opencode v2.4.4"))
        return 0
    if args[:2] == ["auth", "list"]:
        grouped: dict = {}
        for row in _load():
            grouped.setdefault(row["integrationID"], []).append(
                {"type": "credential", "id": row["id"], "label": row["label"], "method": "key"}
            )
        print(
            json.dumps(
                [{"id": k, "name": NAMES.get(k, k), "connections": v} for k, v in grouped.items()]
            )
        )
        return 0
    if args[:2] == ["auth", "export"]:
        print(json.dumps(_load(), indent=2))
        return 0
    if args[:2] == ["auth", "import"]:
        incoming = json.loads(sys.stdin.read() or "[]")
        rows = _load()
        held = {row["id"] for row in rows}
        added = [row for row in incoming if row["id"] not in held]
        _save(rows + added)
        print(f"Imported {len(added)} credentials", file=sys.stderr)
        return 0
    if args[:2] == ["auth", "logout"] and len(args) == 4:
        _save(
            [
                row
                for row in _load()
                if not (row["integrationID"] == args[2] and row["id"] == args[3])
            ]
        )
        return 0
    print(f"fake opencode does not do {args}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Freeze and thaw the Copilot harness under a process, for the s1201 drive's silent turn (FR-11).

Copilot CLI caps a shell call's `initial_wait` at 600 s and then reports "still running", so no
prompt keeps the SDK silent for the 60 minutes the quiet notice needs (CRTSC-6, QA 2026-12-02).
Suspending the Copilot process the SDK spawned does: it sends nothing until it is resumed, the
same silence a hung harness gives. Windows only (NtSuspendProcess); stdlib only.
"""

from __future__ import annotations

import ctypes
import json
import subprocess
from typing import Dict, List

#: The harness's own process names; the shells it runs and their consoles are left alone.
HARNESS_NAMES = ("copilot.exe", "node.exe")
PROCESS_SUSPEND_RESUME = 0x0800


def _processes() -> List[Dict]:
    out = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name "
            "| ConvertTo-Json -Compress",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    rows = json.loads(out or "[]")
    return rows if isinstance(rows, list) else [rows]


def harness_pids(root_pid: int) -> List[int]:
    """The Copilot processes descended from *root_pid* (the Hub's, or a probe's)."""
    rows = _processes()
    children: Dict[int, List[Dict]] = {}
    for row in rows:
        children.setdefault(row["ParentProcessId"], []).append(row)
    found, stack = [], [root_pid]
    while stack:
        for row in children.get(stack.pop(), []):
            if row["ProcessId"] == root_pid:
                continue
            stack.append(row["ProcessId"])
            if str(row["Name"]).lower() in HARNESS_NAMES:
                found.append(row["ProcessId"])
    return found


def _each(pids: List[int], call: str) -> None:
    ntdll, kernel32 = ctypes.WinDLL("ntdll"), ctypes.WinDLL("kernel32")
    for pid in pids:
        handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
        if not handle:
            raise OSError(f"cannot open process {pid} to {call}")
        try:
            status = getattr(ntdll, call)(handle)
            if status != 0:
                raise OSError(f"{call}({pid}) returned NTSTATUS {status:#x}")
        finally:
            kernel32.CloseHandle(handle)


def freeze(pids: List[int]) -> None:
    _each(pids, "NtSuspendProcess")


def thaw(pids: List[int]) -> None:
    _each(pids, "NtResumeProcess")

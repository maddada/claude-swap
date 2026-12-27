"""Direct tests for ``claude_swap.process_tree.run_and_reap``."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_swap import process_tree


def _pid_alive_windows(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def test_run_and_reap_returns_completed_process():
    result = process_tree.run_and_reap(
        [sys.executable, "-c", "import sys; print('hi'); print('err', file=sys.stderr)"],
        env=dict(os.environ),
        timeout=10,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "hi"
    assert result.stderr.strip() == "err"


def test_run_and_reap_raises_timeout():
    with pytest.raises(subprocess.TimeoutExpired):
        process_tree.run_and_reap(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env=dict(os.environ),
            timeout=0.3,
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object behavior")
class TestWindowsJobReaping:
    def test_reaps_grandchild_left_behind(self, tmp_path: Path):
        pid_file = tmp_path / "grandchild.pid"
        script = (
            "import subprocess, sys, pathlib\n"
            "p = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            "    stdin=subprocess.DEVNULL,\n"
            "    stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "print('done')\n"
        )
        result = process_tree.run_and_reap(
            [sys.executable, "-c", script],
            env=dict(os.environ),
            timeout=10,
        )
        assert result.returncode == 0
        assert result.stdout.strip() == "done"
        grandchild_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 3.0
        while _pid_alive_windows(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _pid_alive_windows(grandchild_pid)

    def test_timeout_reaps_grandchild_holding_inherited_pipes(self, tmp_path: Path):
        pid_file = tmp_path / "grandchild.pid"
        script = (
            "import subprocess, sys, pathlib\n"
            "p = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            ")\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "print('child-done', flush=True)\n"
        )
        started = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            process_tree.run_and_reap(
                [sys.executable, "-c", script],
                env=dict(os.environ),
                timeout=0.5,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 5.0
        grandchild_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 3.0
        while _pid_alive_windows(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _pid_alive_windows(grandchild_pid)

    def test_exception_during_communicate_reaps_tree_promptly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        pid_file = tmp_path / "grandchild.pid"
        script = (
            "import subprocess, sys, time, pathlib\n"
            "p = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            ")\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "time.sleep(60)\n"
        )

        orig_communicate = subprocess.Popen.communicate

        def interrupt_once(self, *args, **kwargs):
            deadline = time.monotonic() + 5.0
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            raise KeyboardInterrupt("simulated ctrl-c")

        monkeypatch.setattr(subprocess.Popen, "communicate", interrupt_once)
        started = time.monotonic()
        with pytest.raises(KeyboardInterrupt, match="simulated ctrl-c"):
            process_tree.run_and_reap(
                [sys.executable, "-c", script],
                env=dict(os.environ),
                timeout=30,
            )
        elapsed = time.monotonic() - started
        monkeypatch.setattr(subprocess.Popen, "communicate", orig_communicate)
        assert elapsed < 5.0
        grandchild_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 3.0
        while _pid_alive_windows(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _pid_alive_windows(grandchild_pid)

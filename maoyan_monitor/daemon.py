"""Windows-safe background daemon start/stop/status management."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from typing import Any, Dict, List, Optional

from .browser_session import has_saved_profile
from .config import ProjectPaths, load_config, load_state, update_state
from .watchdog import is_watchdog_task_registered, register_watchdog_task, unregister_watchdog_task


STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def is_pid_running(pid: int) -> bool:
    """Check whether a PID is alive using Win32 API on Windows (or os.kill on POSIX)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_pid(paths: Optional[ProjectPaths] = None) -> Optional[int]:
    paths = paths or ProjectPaths()
    if not paths.pid_file.exists():
        return None
    try:
        raw = paths.pid_file.read_text(encoding="utf-8").strip()
        return int(raw) if raw.isdigit() else None
    except OSError:
        return None


def start_daemon(
    paths: Optional[ProjectPaths] = None,
    *,
    register_watchdog: bool = True,
) -> Dict[str, Any]:
    paths = paths or ProjectPaths()
    paths.ensure_dirs()
    def _mark_started(state) -> None:
        state.desired_running = True

    update_state(_mark_started, paths)

    existing = read_pid(paths)
    if existing and is_pid_running(existing):
        wd_ok = None
        if register_watchdog and os.name == "nt":
            wd_ok, _ = register_watchdog_task(paths)
        return {
            "started": False,
            "already_running": True,
            "pid": existing,
            "watchdog_registered": wd_ok,
        }

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    log_fh = paths.log_file.open("a", encoding="utf-8")
    creation_flags = 0
    if os.name == "nt":
        creation_flags = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        )
    proc = subprocess.Popen(
        [sys.executable, "-m", "maoyan_monitor", "run"],
        cwd=str(paths.root),
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        env=env,
        creationflags=creation_flags,
        close_fds=True,
    )
    log_fh.close()
    paths.pid_file.write_text(str(proc.pid), encoding="utf-8")

    wd_ok = None
    if register_watchdog and os.name == "nt":
        wd_ok, _ = register_watchdog_task(paths)
    return {
        "started": True,
        "already_running": False,
        "pid": proc.pid,
        "watchdog_registered": wd_ok,
    }


def stop_daemon(
    paths: Optional[ProjectPaths] = None,
    *,
    unregister_watchdog: bool = True,
    update_desired_state: bool = True,
) -> Dict[str, Any]:
    paths = paths or ProjectPaths()
    if update_desired_state:
        def _mark_stopped(state) -> None:
            state.desired_running = False
            state.watchdog_degraded = False

        update_state(_mark_stopped, paths)

    pid = read_pid(paths)
    if not pid or not is_pid_running(pid):
        if paths.pid_file.exists():
            paths.pid_file.unlink(missing_ok=True)
        wd_ok = None
        if unregister_watchdog and os.name == "nt":
            wd_ok, _ = unregister_watchdog_task()
        return {
            "stopped": False,
            "was_running": False,
            "pid": pid,
            "watchdog_unregistered": wd_ok,
        }

    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        os.kill(pid, 15)

    paths.pid_file.unlink(missing_ok=True)
    wd_ok = None
    if unregister_watchdog and os.name == "nt":
        wd_ok, _ = unregister_watchdog_task()
    return {
        "stopped": True,
        "was_running": True,
        "pid": pid,
        "watchdog_unregistered": wd_ok,
    }


def tail_logs(paths: Optional[ProjectPaths] = None, lines: int = 40) -> List[str]:
    paths = paths or ProjectPaths()
    if not paths.log_file.exists():
        return []
    content = paths.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    return content[-max(1, lines) :]


def daemon_status(paths: Optional[ProjectPaths] = None) -> Dict[str, Any]:
    paths = paths or ProjectPaths()
    pid = read_pid(paths)
    running = bool(pid and is_pid_running(pid))
    if not running and paths.pid_file.exists():
        paths.pid_file.unlink(missing_ok=True)
        pid = None

    cfg = load_config(paths)
    state = load_state(paths)
    return {
        "running": running,
        "pid": pid,
        "desired_running": state.desired_running,
        "bark_configured": bool(cfg.bark_url),
        "callmebot_configured": bool(cfg.callmebot_user),
        "login_profile_exists": has_saved_profile(paths),
        "seat_monitor_paused": state.seat_monitor_paused,
        "pause_reason": state.pause_reason,
        "last_heartbeat": state.last_heartbeat,
        "last_error": state.last_error,
        "daily_health_enabled": cfg.daily_health_enabled,
        "daily_health_time": cfg.daily_health_time,
        "last_daily_report_date": state.last_daily_report_date,
        "watchdog_task_registered": is_watchdog_task_registered(),
        "total_watches": len(cfg.watches),
        "enabled_watches": sum(1 for w in cfg.watches if w.enabled),
        "log_file": str(paths.log_file),
    }

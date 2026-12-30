"""External Windows Task Scheduler watchdog & daily Bark health reporter."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .browser_session import SeatFetcher, has_saved_profile
from .config import MonitorState, ProjectPaths, load_config, load_state, update_state
from .notifier import send_bark


WATCHDOG_TASK_NAME = "MaoyanTicketMonitorWatchdog"
WATCHDOG_ALERT_COOLDOWN_SEC = 1800
LOGIN_PROBE_INTERVAL_SEC = 6 * 3600


def _pythonw_executable() -> str:
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.exists():
        return str(pythonw)
    return str(exe)


def is_watchdog_task_registered() -> bool:
    if os.name != "nt":
        return False
    ps = (
        f"$t = Get-ScheduledTask -TaskName '{WATCHDOG_TASK_NAME}' -ErrorAction SilentlyContinue; "
        "if ($t) { Write-Output $t.State }"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return bool(res.returncode == 0 and res.stdout.strip())


def register_watchdog_task(paths: Optional[ProjectPaths] = None) -> Tuple[bool, str]:
    """Register a silent 5-minute Windows Scheduled Task for health/anomaly checks."""
    if os.name != "nt":
        return False, "Windows Scheduled Task is only supported on Windows."
    paths = paths or ProjectPaths()
    pythonw = _pythonw_executable().replace("'", "''")
    workdir = str(paths.root).replace("'", "''")
    ps = (
        "$ErrorActionPreference = 'Stop'; "
        f"$action = New-ScheduledTaskAction -Execute '{pythonw}' -Argument '-m maoyan_monitor watchdog' -WorkingDirectory '{workdir}'; "
        "$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
        "-RepetitionInterval (New-TimeSpan -Minutes 5) "
        "-RepetitionDuration (New-TimeSpan -Days 3650); "
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
        "-ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable; "
        f"Register-ScheduledTask -TaskName '{WATCHDOG_TASK_NAME}' -Action $action -Trigger $trigger "
        "-Settings $settings -Description '5-minute watchdog & daily health report for maoyan-ticket-monitor' -Force | Out-Null; "
        f"$t = Get-ScheduledTask -TaskName '{WATCHDOG_TASK_NAME}'; "
        "Write-Output $t.State"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    out = (res.stdout or res.stderr or "").strip()
    return (res.returncode == 0), out or f"exit {res.returncode}"


def unregister_watchdog_task() -> Tuple[bool, str]:
    """Remove the Windows Scheduled Task when monitoring is stopped."""
    if os.name != "nt":
        return False, "Windows Scheduled Task is only supported on Windows."
    ps = (
        f"$t = Get-ScheduledTask -TaskName '{WATCHDOG_TASK_NAME}' -ErrorAction SilentlyContinue; "
        "if ($t) { "
        f"Unregister-ScheduledTask -TaskName '{WATCHDOG_TASK_NAME}' -Confirm:$false; "
        "Write-Output 'unregistered' "
        "} else { Write-Output 'not_registered' }"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    out = (res.stdout or res.stderr or "").strip()
    return (res.returncode == 0), out or f"exit {res.returncode}"


def _log_watchdog(paths: ProjectPaths, level: str, message: str) -> None:
    """Append a structured UTF-8 audit line to logs/watchdog.log."""
    try:
        paths.ensure_dirs()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{ts} [{level}] {message}\n"
        with paths.watchdog_log_file.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _parse_heartbeat(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def run_watchdog_check(
    paths: Optional[ProjectPaths] = None,
    *,
    now: Optional[datetime] = None,
    force_daily_report: bool = False,
    dry_run: bool = False,
    alert_fn: Callable[..., Tuple[bool, str]] = send_bark,
    start_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    stop_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    is_pid_running_fn: Optional[Callable[[int], bool]] = None,
    login_probe_fn: Optional[Callable[[], Tuple[str, str]]] = None,
) -> Dict[str, Any]:
    """Check daemon health, auto-restart on crash/hang, alert on anomalies, and send daily report."""
    from .daemon import is_pid_running, read_pid, start_daemon, stop_daemon

    paths = paths or ProjectPaths()
    now_dt = now or datetime.now()
    now_ts = now_dt.timestamp()
    cfg = load_config(paths)
    state = load_state(paths)

    if not state.desired_running and not force_daily_report:
        return {"skipped": True, "reason": "stopped"}

    start_impl = start_fn or start_daemon
    stop_impl = stop_fn or stop_daemon
    alive_impl = is_pid_running_fn or is_pid_running

    pid = read_pid(paths)
    running = bool(pid and alive_impl(pid))

    hb_dt = _parse_heartbeat(state.last_heartbeat)
    stale = False
    stale_min = 0
    if running and hb_dt is not None:
        age_sec = (now_dt - hb_dt).total_seconds()
        if age_sec > cfg.watchdog_stale_sec:
            stale = True
            stale_min = max(1, int(age_sec // 60))

    issues: List[str] = []
    restarted = False
    restart_note = ""
    degraded_changed = False
    watchdog_alert_at_updated = False
    login_probe_updated = False
    daily_report_date_updated = False

    if not running or stale:
        if not running:
            issues.append("后台监控进程已意外退出")
        else:
            issues.append(f"心跳超过 {stale_min} 分钟未更新（最近 {state.last_heartbeat}），疑似卡死")

        if not dry_run:
            if stale and running:
                stop_impl(paths, unregister_watchdog=False, update_desired_state=False)
            res = start_impl(paths, register_watchdog=False)
            restarted = bool(res.get("started") or res.get("already_running"))
            new_pid = res.get("pid")
            restart_note = f"已自动重启拉起（新 PID={new_pid}）" if restarted else "尝试自动重启失败"
            if restarted:
                pid = new_pid
                running = True
        else:
            restart_note = "演练模式未执行重启"

        if not state.watchdog_degraded:
            state.watchdog_degraded = True
            degraded_changed = True
        alert_summary = "cooldown"
        if (now_ts - state.last_watchdog_alert_at) >= WATCHDOG_ALERT_COOLDOWN_SEC:
            body_lines = [
                f"发现异常：{'；'.join(issues)}",
                f"自动处理：{restart_note}",
                f"日志：{paths.log_file}",
            ]
            if not dry_run:
                ok, alert_msg = alert_fn(
                    cfg,
                    "⚠️ 猫眼监控巡检异常",
                    "\n".join(body_lines),
                    urgent=False,
                )
                alert_summary = f"ok={ok} ({alert_msg})"
                if ok:
                    state.last_watchdog_alert_at = now_ts
                    watchdog_alert_at_updated = True
            else:
                alert_summary = "dry_run"
        _log_watchdog(
            paths,
            "WARNING",
            f"Anomaly detected: {'；'.join(issues)} | {restart_note} | alert={alert_summary}",
        )
    elif state.watchdog_degraded and not state.seat_monitor_paused and not state.last_error:
        state.watchdog_degraded = False
        degraded_changed = True
        if not dry_run:
            ok, alert_msg = alert_fn(
                cfg,
                "✅ 猫眼监控已恢复正常",
                f"后台进程在线（PID={pid}），心跳正常（{state.last_heartbeat}）。",
                urgent=False,
            )
            _log_watchdog(
                paths,
                "INFO" if ok else "WARNING",
                f"Recovery notice: ok={ok} ({alert_msg}) | pid={pid} | heartbeat={state.last_heartbeat}",
            )

    if state.seat_monitor_paused:
        issues.append(f"座位监测已暂停（{state.pause_reason or '需重新登录'}）")
    if state.last_error:
        issues.append(f"最近错误：{state.last_error}")

    # Periodic 6-hour Maoyan login keepalive probe (read-only)
    need_login_probe = has_saved_profile(paths) and (
        force_daily_report or (now_ts - state.last_login_probe_at) >= LOGIN_PROBE_INTERVAL_SEC
    )
    if need_login_probe:
        try:
            if login_probe_fn is not None:
                probe_status, probe_msg = login_probe_fn()
            else:
                with SeatFetcher(paths) as sf:
                    probe_status, probe_msg = sf.check_login_session()
        except Exception as exc:  # noqa: BLE001
            probe_status, probe_msg = "error", str(exc)

        state.last_login_probe_at = now_ts
        state.login_session_status = probe_status
        login_probe_updated = True
        probe_alert_summary = ""
        if probe_status == "auth_required":
            issues.append("猫眼登录态已过期")
            if not dry_run and (now_ts - state.last_watchdog_alert_at) >= WATCHDOG_ALERT_COOLDOWN_SEC:
                ok, alert_msg = alert_fn(
                    cfg,
                    "⚠️ 猫眼登录态已过期，请尽快双击 login.bat 续期",
                    f"{probe_msg}\n续期后放票才能自动锁座并读取实时座位图。",
                    urgent=False,
                )
                probe_alert_summary = f" | alert ok={ok} ({alert_msg})"
                if ok:
                    state.last_watchdog_alert_at = now_ts
                    watchdog_alert_at_updated = True
        _log_watchdog(
            paths,
            "INFO" if probe_status == "ok" else "WARNING",
            f"Login probe: status={probe_status} msg={probe_msg}{probe_alert_summary}",
        )

    daily_sent = False
    daily_msg = ""
    today_str = now_dt.strftime("%Y-%m-%d")
    now_hhmm = now_dt.strftime("%H:%M")
    should_send_daily = force_daily_report or (
        cfg.daily_health_enabled
        and state.last_daily_report_date != today_str
        and now_hhmm >= cfg.daily_health_time
    )

    if should_send_daily:
        enabled_watches = [w for w in cfg.watches if w.enabled]
        names_preview = "、".join(w.name or w.movie_keyword for w in enabled_watches[:3])
        if len(enabled_watches) > 3:
            names_preview += f" 等{len(enabled_watches)}个"
        login_ok = has_saved_profile(paths)
        status_map = {
            "ok": "有效",
            "auth_required": "已过期",
            "captcha_blocked": "遇验证拦截",
            "error": "探活异常",
            "unknown": "未检测",
        }
        login_label = (
            status_map.get(state.login_session_status, state.login_session_status)
            if login_ok
            else "未登录"
        )

        if not issues and running:
            title = "✅ 猫眼监控每日巡检：运行正常"
            body = (
                f"进程在线（PID={pid}）| 最近心跳：{state.last_heartbeat or '刚启动'}\n"
                f"监控任务：{len(enabled_watches)} 个（{names_preview or '无'}）\n"
                f"座位登录态：{login_label} | 当前无异常"
            )
        else:
            title = "⚠️ 猫眼监控每日巡检：存在异常需处理"
            detail = "；".join(issues) if issues else "后台进程未运行"
            fix_hint = (
                "请双击 login.bat 登录后运行 resume-seats"
                if state.seat_monitor_paused
                else "请查看 logs/monitor.log 或重启监控"
            )
            body = (
                f"状态：{detail}\n"
                + (f"自动处理：{restart_note}\n" if restart_note else "")
                + f"监控任务：{len(enabled_watches)} 个（{names_preview or '无'}）\n"
                + f"建议处理：{fix_hint}"
            )

        if not dry_run:
            ok, daily_msg = alert_fn(cfg, title, body, urgent=False)
            daily_sent = ok
            if ok and not force_daily_report:
                state.last_daily_report_date = today_str
                daily_report_date_updated = True
            elif not ok:
                restart_note = f"{restart_note}; daily_report_failed={daily_msg}".strip("; ")
            _log_watchdog(
                paths,
                "INFO" if ok else "WARNING",
                f"Daily report: force={force_daily_report} dry_run=False ok={ok} title={title} msg={daily_msg}",
            )
        else:
            daily_sent = True
            daily_msg = "dry_run"
            _log_watchdog(
                paths,
                "INFO",
                f"Daily report: force={force_daily_report} dry_run=True ok=True title={title} msg=dry_run",
            )

    if not dry_run and (
        degraded_changed
        or watchdog_alert_at_updated
        or login_probe_updated
        or daily_report_date_updated
    ):
        def _apply_watchdog_state(latest: MonitorState) -> None:
            if daily_report_date_updated:
                latest.last_daily_report_date = state.last_daily_report_date
            if watchdog_alert_at_updated:
                latest.last_watchdog_alert_at = state.last_watchdog_alert_at
            if degraded_changed:
                latest.watchdog_degraded = state.watchdog_degraded
            if login_probe_updated:
                latest.last_login_probe_at = state.last_login_probe_at
                latest.login_session_status = state.login_session_status

        update_state(_apply_watchdog_state, paths)

    return {
        "skipped": False,
        "healthy": len(issues) == 0 and running,
        "running": running,
        "pid": pid,
        "stale": stale,
        "restarted": restarted,
        "issues": issues,
        "daily_report_sent": daily_sent,
        "daily_report_msg": daily_msg,
    }

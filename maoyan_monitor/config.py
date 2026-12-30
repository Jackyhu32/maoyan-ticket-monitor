"""Configuration, state persistence, and project path definitions."""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

if os.name == "nt":
    import msvcrt
else:
    import fcntl


PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class ProjectPaths:
    root: Path = PROJECT_ROOT

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def cities_cache_file(self) -> Path:
        return self.cache_dir / "cities.json"

    @property
    def config_file(self) -> Path:
        return self.data_dir / "config.json"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def state_lock_file(self) -> Path:
        return self.data_dir / "state.lock"

    @property
    def browser_profile_dir(self) -> Path:
        return self.data_dir / "browser_profile"

    @property
    def pid_file(self) -> Path:
        return self.data_dir / "monitor.pid"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "monitor.log"

    @property
    def alerts_file(self) -> Path:
        return self.logs_dir / "alerts.jsonl"

    @property
    def watchdog_log_file(self) -> Path:
        return self.logs_dir / "watchdog.log"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)


@dataclass
class SeatRule:
    mode: str = "golden"  # "golden" | "rows" | "any"
    seat_count: int = 1
    min_row: Optional[int] = None
    max_row: Optional[int] = None
    row_ratio: List[float] = field(default_factory=lambda: [0.40, 0.78])
    col_ratio: List[float] = field(default_factory=lambda: [0.25, 0.75])

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "SeatRule":
        if not data:
            return cls()
        row_ratio = data.get("row_ratio", [0.40, 0.78])
        col_ratio = data.get("col_ratio", [0.25, 0.75])
        return cls(
            mode=str(data.get("mode", "golden")),
            seat_count=max(1, int(data.get("seat_count", 1))),
            min_row=int(data["min_row"]) if data.get("min_row") is not None else None,
            max_row=int(data["max_row"]) if data.get("max_row") is not None else None,
            row_ratio=[float(row_ratio[0]), float(row_ratio[1])],
            col_ratio=[float(col_ratio[0]), float(col_ratio[1])],
        )


@dataclass
class WatchRule:
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    enabled: bool = True
    name: str = ""
    city_id: int = 1
    city_name: str = "北京"
    movie_keyword: str = ""
    movie_id: Optional[int] = None
    cinema_ids: List[int] = field(default_factory=list)
    cinema_keywords: List[str] = field(default_factory=list)
    dates: List[str] = field(default_factory=list)
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    time_from: Optional[str] = None
    time_to: Optional[str] = None
    end_time_to: Optional[str] = None
    exclude_midnight: bool = True
    hall_keywords: List[str] = field(default_factory=list)
    exclude_hall_keywords: List[str] = field(default_factory=list)
    lang_keywords: List[str] = field(default_factory=list)
    watch_schedule: bool = True
    watch_seats: bool = True
    auto_lock: bool = False
    lock_group: str = ""
    max_locks: int = 1
    seat_rule: SeatRule = field(default_factory=SeatRule)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WatchRule":
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:8]),
            enabled=bool(data.get("enabled", True)),
            name=str(data.get("name", "")),
            city_id=int(data.get("city_id", 1)),
            city_name=str(data.get("city_name", "北京")),
            movie_keyword=str(data.get("movie_keyword", "")),
            movie_id=int(data["movie_id"]) if data.get("movie_id") is not None else None,
            cinema_ids=[int(x) for x in data.get("cinema_ids", [])],
            cinema_keywords=[str(x) for x in data.get("cinema_keywords", []) if str(x).strip()],
            dates=[str(x) for x in data.get("dates", []) if str(x).strip()],
            date_from=data.get("date_from") or None,
            date_to=data.get("date_to") or None,
            time_from=data.get("time_from") or None,
            time_to=data.get("time_to") or None,
            end_time_to=data.get("end_time_to") or None,
            exclude_midnight=bool(data.get("exclude_midnight", True)),
            hall_keywords=[str(x) for x in data.get("hall_keywords", []) if str(x).strip()],
            exclude_hall_keywords=[str(x) for x in data.get("exclude_hall_keywords", []) if str(x).strip()],
            lang_keywords=[str(x) for x in data.get("lang_keywords", []) if str(x).strip()],
            watch_schedule=bool(data.get("watch_schedule", True)),
            watch_seats=bool(data.get("watch_seats", True)),
            auto_lock=bool(data.get("auto_lock", False)),
            lock_group=str(data.get("lock_group", "")).strip(),
            max_locks=1,
            seat_rule=SeatRule.from_dict(data.get("seat_rule")),
        )


@dataclass
class AppConfig:
    bark_url: str = ""
    bark_call: bool = True
    bark_level: str = "timeSensitive"
    bark_sound: str = "alarm"
    bark_group: str = "猫眼电影监控"
    bark_url_mode: str = "maoyan_app"
    callmebot_user: str = ""
    callmebot_lang: str = "cmn-CN-Standard-A"
    callmebot_rpt: int = 2
    callmebot_timeout: int = 30
    callmebot_proxy_url: str = "http://127.0.0.1:7897"
    callmebot_urgent_only: bool = True
    desktop_notify: bool = False
    auto_open_browser: bool = False
    alert_webhook_url: str = ""
    on_alert_command: str = ""
    browser_channel: str = "auto"
    schedule_interval_sec: int = 60
    seat_interval_sec: int = 20
    jitter_ratio: float = 0.25
    alert_cooldown_sec: int = 600
    daily_health_enabled: bool = True
    daily_health_time: str = "10:00"
    watchdog_stale_sec: int = 300
    watches: List[WatchRule] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppConfig":
        watches = [WatchRule.from_dict(w) for w in data.get("watches", [])]
        return cls(
            bark_url=str(data.get("bark_url", "")).strip(),
            bark_call=bool(data.get("bark_call", True)),
            bark_level=str(data.get("bark_level", "timeSensitive")),
            bark_sound=str(data.get("bark_sound", "alarm")),
            bark_group=str(data.get("bark_group", "猫眼电影监控")),
            bark_url_mode=str(data.get("bark_url_mode", "maoyan_app")),
            callmebot_user=str(data.get("callmebot_user", "")).strip(),
            callmebot_lang=str(data.get("callmebot_lang", "cmn-CN-Standard-A")).strip() or "cmn-CN-Standard-A",
            callmebot_rpt=max(1, min(5, int(data.get("callmebot_rpt", 2)))),
            callmebot_timeout=max(10, min(60, int(data.get("callmebot_timeout", 30)))),
            callmebot_proxy_url=str(data.get("callmebot_proxy_url", "http://127.0.0.1:7897")).strip(),
            callmebot_urgent_only=bool(data.get("callmebot_urgent_only", True)),
            desktop_notify=bool(data.get("desktop_notify", False)),
            auto_open_browser=bool(data.get("auto_open_browser", False)),
            alert_webhook_url=str(data.get("alert_webhook_url", "")).strip(),
            on_alert_command=str(data.get("on_alert_command", "")).strip(),
            browser_channel=str(data.get("browser_channel", "auto")),
            schedule_interval_sec=max(10, int(data.get("schedule_interval_sec", 60))),
            seat_interval_sec=max(10, int(data.get("seat_interval_sec", 20))),
            jitter_ratio=max(0.0, min(0.5, float(data.get("jitter_ratio", 0.25)))),
            alert_cooldown_sec=max(30, int(data.get("alert_cooldown_sec", 600))),
            daily_health_enabled=bool(data.get("daily_health_enabled", True)),
            daily_health_time=str(data.get("daily_health_time", "10:00")).strip() or "10:00",
            watchdog_stale_sec=max(90, int(data.get("watchdog_stale_sec", 300))),
            watches=watches,
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MonitorState:
    seen_shows: Dict[str, List[str]] = field(default_factory=dict)
    baseline_initialized: List[str] = field(default_factory=list)
    alert_history: Dict[str, float] = field(default_factory=dict)
    seat_monitor_paused: bool = False
    pause_reason: str = ""
    last_warning_at: float = 0.0
    last_heartbeat: Optional[str] = None
    last_error: str = ""
    desired_running: bool = False
    last_daily_report_date: str = ""
    last_watchdog_alert_at: float = 0.0
    watchdog_degraded: bool = False
    locked_watches: Dict[str, str] = field(default_factory=dict)
    last_login_probe_at: float = 0.0
    login_session_status: str = "unknown"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MonitorState":
        return cls(
            seen_shows={
                str(k): [str(s) for s in v]
                for k, v in data.get("seen_shows", {}).items()
            },
            baseline_initialized=[str(x) for x in data.get("baseline_initialized", [])],
            alert_history={
                str(k): float(v)
                for k, v in data.get("alert_history", {}).items()
            },
            seat_monitor_paused=bool(data.get("seat_monitor_paused", False)),
            pause_reason=str(data.get("pause_reason", "")),
            last_warning_at=float(data.get("last_warning_at", 0.0)),
            last_heartbeat=data.get("last_heartbeat"),
            last_error=str(data.get("last_error", "")),
            desired_running=bool(data.get("desired_running", False)),
            last_daily_report_date=str(data.get("last_daily_report_date", "")),
            last_watchdog_alert_at=float(data.get("last_watchdog_alert_at", 0.0)),
            watchdog_degraded=bool(data.get("watchdog_degraded", False)),
            locked_watches={
                str(k): str(v)
                for k, v in data.get("locked_watches", {}).items()
            },
            last_login_probe_at=float(data.get("last_login_probe_at", 0.0)),
            login_session_status=str(data.get("login_session_status", "unknown")),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write UTF-8 JSON to disk via temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def load_config(paths: Optional[ProjectPaths] = None) -> AppConfig:
    """Load config from data/config.json, initializing a default file if absent."""
    paths = paths or ProjectPaths()
    paths.ensure_dirs()
    if not paths.config_file.exists():
        cfg = AppConfig()
        atomic_write_json(paths.config_file, cfg.to_dict())
        return cfg
    with paths.config_file.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    return AppConfig.from_dict(raw)


def save_config(cfg: AppConfig, paths: Optional[ProjectPaths] = None) -> None:
    paths = paths or ProjectPaths()
    paths.ensure_dirs()
    atomic_write_json(paths.config_file, cfg.to_dict())


def load_state(paths: Optional[ProjectPaths] = None) -> MonitorState:
    paths = paths or ProjectPaths()
    paths.ensure_dirs()
    if not paths.state_file.exists():
        return MonitorState()
    try:
        with paths.state_file.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return MonitorState.from_dict(raw)
    except (OSError, ValueError):
        return MonitorState()


class _StateLock:
    """Cross-process exclusive lock for data/state.json."""

    def __init__(self, lock_path: Path, timeout_sec: float = 10.0) -> None:
        self.lock_path = lock_path
        self.timeout_sec = timeout_sec
        self._fh: Optional[Any] = None

    def acquire(self) -> None:
        if self._fh is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"1")
                fh.flush()
            fh.seek(0)
            deadline = time.monotonic() + max(0.0, self.timeout_sec)
            while True:
                try:
                    if os.name == "nt":
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._fh = fh
                    return
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out waiting for state lock: {self.lock_path}"
                        )
                    time.sleep(0.05)
        except Exception:
            try:
                fh.close()
            except OSError:
                pass
            raise

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            fh.seek(0)
            if os.name == "nt":
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass

    def __enter__(self) -> "_StateLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def save_state(state: MonitorState, paths: Optional[ProjectPaths] = None) -> None:
    paths = paths or ProjectPaths()
    paths.ensure_dirs()
    with _StateLock(paths.state_lock_file):
        atomic_write_json(paths.state_file, state.to_dict())


def update_state(
    updater: Callable[[MonitorState], None],
    paths: Optional[ProjectPaths] = None,
) -> MonitorState:
    """Atomically load, mutate, and persist state.json under a cross-process lock."""
    paths = paths or ProjectPaths()
    paths.ensure_dirs()
    with _StateLock(paths.state_lock_file):
        state = load_state(paths)
        updater(state)
        atomic_write_json(paths.state_file, state.to_dict())
        return state

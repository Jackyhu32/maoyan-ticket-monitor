"""Unit tests for external watchdog, auto-restart, and daily Bark health reports."""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from maoyan_monitor.config import AppConfig, MonitorState, ProjectPaths, WatchRule, save_config, save_state
from maoyan_monitor.watchdog import run_watchdog_check


class WatchdogTests(unittest.TestCase):
    def _seed(self, tmp: str, *, desired_running: bool = True, paused: bool = False, last_error: str = ""):
        paths = ProjectPaths(root=Path(tmp))
        paths.ensure_dirs()
        cfg = AppConfig(
            bark_url="https://api.day.app/test",
            daily_health_enabled=True,
            daily_health_time="10:00",
            watchdog_stale_sec=300,
            watches=[WatchRule(id="w1", name="沙丘3晚场", city_id=20, movie_keyword="沙丘3")],
        )
        save_config(cfg, paths)
        now = datetime(2026, 12, 15, 10, 5, 0)
        state = MonitorState(
            desired_running=desired_running,
            last_heartbeat=(now - timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S"),
            seat_monitor_paused=paused,
            pause_reason="auth_required" if paused else "",
            last_error=last_error,
        )
        save_state(state, paths)
        paths.pid_file.write_text("12345", encoding="utf-8")
        return paths, now

    def test_skipped_when_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, now = self._seed(tmp, desired_running=False)
            alerts = []
            res = run_watchdog_check(
                paths,
                now=now,
                alert_fn=lambda c, t, b, **kw: alerts.append((t, b)) or (True, "ok"),
                is_pid_running_fn=lambda pid: False,
            )
            self.assertTrue(res["skipped"])
            self.assertEqual(len(alerts), 0)

    def test_daily_healthy_report_fires_once_per_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, now = self._seed(tmp, desired_running=True)
            alerts = []

            def fake_alert(cfg, title, body, *, url=None, urgent=True):
                alerts.append((title, body, urgent))
                return True, "HTTP 200"

            res1 = run_watchdog_check(
                paths,
                now=now,
                alert_fn=fake_alert,
                start_fn=lambda p, **kw: {"started": False},
                stop_fn=lambda p, **kw: {"stopped": False},
                is_pid_running_fn=lambda pid: True,
            )
            self.assertTrue(res1["healthy"])
            self.assertTrue(res1["daily_report_sent"])
            self.assertEqual(len(alerts), 1)
            self.assertIn("运行正常", alerts[0][0])
            self.assertFalse(alerts[0][2])

            # Second check same day (still within fresh heartbeat window) does not duplicate daily report
            res2 = run_watchdog_check(
                paths,
                now=now + timedelta(minutes=2),
                alert_fn=fake_alert,
                start_fn=lambda p, **kw: {"started": False},
                stop_fn=lambda p, **kw: {"stopped": False},
                is_pid_running_fn=lambda pid: True,
            )
            self.assertFalse(res2["daily_report_sent"])
            self.assertEqual(len(alerts), 1)

    def test_daily_unhealthy_report_flags_paused_or_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, now = self._seed(tmp, desired_running=True, paused=True, last_error="HTTP 403")
            alerts = []
            res = run_watchdog_check(
                paths,
                now=now,
                alert_fn=lambda c, t, b, **kw: alerts.append((t, b)) or (True, "ok"),
                start_fn=lambda p, **kw: {"started": False},
                stop_fn=lambda p, **kw: {"stopped": False},
                is_pid_running_fn=lambda pid: True,
            )
            self.assertFalse(res["healthy"])
            self.assertTrue(res["daily_report_sent"])
            self.assertIn("存在异常", alerts[0][0])
            self.assertIn("login.bat", alerts[0][1])

    def test_dead_daemon_restarts_alerts_cooldown_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, now = self._seed(tmp, desired_running=True)
            # Before daily report time so only anomaly/recovery alerts fire
            early = datetime(2026, 12, 15, 8, 0, 0)
            state_dt = (early - timedelta(seconds=20)).strftime("%Y-%m-%d %H:%M:%S")
            from maoyan_monitor.config import load_state
            st = load_state(paths)
            st.last_heartbeat = state_dt
            save_state(st, paths)

            alerts = []
            restarts = []

            def fake_alert(cfg, title, body, *, url=None, urgent=True):
                alerts.append((title, body, urgent))
                return True, "ok"

            def fake_start(p, register_watchdog=False):
                restarts.append(register_watchdog)
                p.pid_file.write_text("99999", encoding="utf-8")
                return {"started": True, "already_running": False, "pid": 99999}

            # Dead process -> auto-restart + 1 anomaly alert
            res1 = run_watchdog_check(
                paths,
                now=early,
                alert_fn=fake_alert,
                start_fn=fake_start,
                is_pid_running_fn=lambda pid: False,
            )
            self.assertTrue(res1["restarted"])
            self.assertEqual(len(restarts), 1)
            self.assertEqual(len(alerts), 1)
            self.assertIn("巡检异常", alerts[0][0])

            # Dead again within 30 min -> restarts again, anomaly alert suppressed by cooldown
            res2 = run_watchdog_check(
                paths,
                now=early + timedelta(minutes=5),
                alert_fn=fake_alert,
                start_fn=fake_start,
                is_pid_running_fn=lambda pid: False,
            )
            self.assertTrue(res2["restarted"])
            self.assertEqual(len(alerts), 1)

            # Alive again -> sends recovery notice once
            st2 = load_state(paths)
            st2.last_heartbeat = (early + timedelta(minutes=9)).strftime("%Y-%m-%d %H:%M:%S")
            save_state(st2, paths)
            res3 = run_watchdog_check(
                paths,
                now=early + timedelta(minutes=10),
                alert_fn=fake_alert,
                start_fn=fake_start,
                is_pid_running_fn=lambda pid: True,
            )
            self.assertTrue(res3["healthy"])
            self.assertEqual(len(alerts), 2)
            self.assertIn("恢复正常", alerts[1][0])

    def test_stale_heartbeat_triggers_stop_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, now = self._seed(tmp, desired_running=True)
            early = datetime(2026, 12, 15, 8, 0, 0)
            from maoyan_monitor.config import load_state
            st = load_state(paths)
            st.last_heartbeat = (early - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
            save_state(st, paths)

            stopped = []
            started = []
            alerts = []

            res = run_watchdog_check(
                paths,
                now=early,
                alert_fn=lambda c, t, b, **kw: alerts.append((t, b)) or (True, "ok"),
                stop_fn=lambda p, **kw: stopped.append(kw) or {"stopped": True},
                start_fn=lambda p, **kw: started.append(kw) or {"started": True, "pid": 88888},
                is_pid_running_fn=lambda pid: True,
            )
            self.assertTrue(res["stale"])
            self.assertTrue(res["restarted"])
            self.assertEqual(len(stopped), 1)
            self.assertEqual(len(started), 1)
            self.assertIn("心跳超过", alerts[0][1])

    def test_six_hour_login_probe_alerts_on_auth_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, now = self._seed(tmp, desired_running=True)
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
            early = datetime(2026, 12, 15, 8, 0, 0)
            from maoyan_monitor.config import load_state
            st = load_state(paths)
            st.last_heartbeat = (early - timedelta(seconds=20)).strftime("%Y-%m-%d %H:%M:%S")
            st.last_login_probe_at = 0.0
            save_state(st, paths)

            alerts = []
            res = run_watchdog_check(
                paths,
                now=early,
                alert_fn=lambda c, t, b, **kw: alerts.append((t, b)) or (True, "ok"),
                start_fn=lambda p, **kw: {"started": False},
                stop_fn=lambda p, **kw: {"stopped": False},
                is_pid_running_fn=lambda pid: True,
                login_probe_fn=lambda: ("auth_required", "登录态已过期"),
            )
            self.assertFalse(res["healthy"])
            self.assertEqual(len(alerts), 1)
            self.assertIn("登录态已过期", alerts[0][0])
            st_after = load_state(paths)
            self.assertEqual(st_after.login_session_status, "auth_required")

    def test_watchdog_logs_daily_report_and_does_not_mark_sent_on_bark_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, now = self._seed(tmp, desired_running=True)
            from maoyan_monitor.config import load_state

            # First attempt fails -> must NOT mark today's report sent and must log WARNING
            res1 = run_watchdog_check(
                paths,
                now=now,
                alert_fn=lambda c, t, b, **kw: (False, "HTTP 500: boom"),
                start_fn=lambda p, **kw: {"started": False},
                stop_fn=lambda p, **kw: {"stopped": False},
                is_pid_running_fn=lambda pid: True,
            )
            self.assertFalse(res1["daily_report_sent"])
            self.assertEqual(res1["daily_report_msg"], "HTTP 500: boom")
            self.assertEqual(load_state(paths).last_daily_report_date, "")
            log_text_1 = paths.watchdog_log_file.read_text(encoding="utf-8")
            self.assertIn("[WARNING]", log_text_1)
            self.assertIn("HTTP 500: boom", log_text_1)

            # Second attempt succeeds -> marks date and logs INFO
            res2 = run_watchdog_check(
                paths,
                now=now + timedelta(minutes=2),
                alert_fn=lambda c, t, b, **kw: (True, "HTTP 200 code=200 (success)"),
                start_fn=lambda p, **kw: {"started": False},
                stop_fn=lambda p, **kw: {"stopped": False},
                is_pid_running_fn=lambda pid: True,
            )
            self.assertTrue(res2["daily_report_sent"])
            self.assertEqual(load_state(paths).last_daily_report_date, "2026-12-15")
            log_text_2 = paths.watchdog_log_file.read_text(encoding="utf-8")
            self.assertIn("[INFO]", log_text_2)
            self.assertIn("code=200", log_text_2)

    def test_watchdog_and_engine_state_update_do_not_clobber_each_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            from maoyan_monitor.config import load_state
            from maoyan_monitor.engine import MonitorEngine, _persist_engine_state

            paths, now = self._seed(tmp, desired_running=True)
            # Simulate engine having loaded state before watchdog runs
            stale_engine_state = load_state(paths)
            initial_paused = stale_engine_state.seat_monitor_paused
            initial_reason = stale_engine_state.pause_reason

            # Watchdog runs and updates last_daily_report_date to 2026-12-26
            wd_now = datetime(2026, 12, 26, 10, 1, 0)
            st_pre = load_state(paths)
            st_pre.last_heartbeat = (wd_now - timedelta(seconds=15)).strftime("%Y-%m-%d %H:%M:%S")
            save_state(st_pre, paths)

            res = run_watchdog_check(
                paths,
                now=wd_now,
                alert_fn=lambda c, t, b, **kw: (True, "HTTP 200 code=200 (success)"),
                start_fn=lambda p, **kw: {"started": False},
                stop_fn=lambda p, **kw: {"stopped": False},
                is_pid_running_fn=lambda pid: True,
            )
            self.assertTrue(res["daily_report_sent"])
            self.assertEqual(load_state(paths).last_daily_report_date, "2026-12-26")

            # Engine persists its stale snapshot -> must NOT clobber watchdog's daily report date
            stale_engine_state.last_heartbeat = "2026-12-26 10:01:20"
            _persist_engine_state(stale_engine_state, paths, initial_paused, initial_reason)

            # And engine.run_once(dry_run=False) also preserves it
            class EmptyClient:
                def resolve_movie_id(self, keyword: str, city_id: int = 1):
                    return None

                def get_cinema_schedule(self, cinema_id: int):
                    return []

            engine = MonitorEngine(
                paths=paths,
                client=EmptyClient(),
                alert_fn=lambda c, t, b, **kw: (True, "ok"),
            )
            engine.run_once(dry_run=False)

            final_state = load_state(paths)
            self.assertEqual(final_state.last_daily_report_date, "2026-12-26")
            self.assertTrue(final_state.last_heartbeat)
            self.assertNotEqual(final_state.last_heartbeat, "2026-12-15 10:04:30")


if __name__ == "__main__":
    unittest.main()

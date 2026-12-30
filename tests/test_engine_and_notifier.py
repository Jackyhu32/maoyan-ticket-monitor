"""Unit tests for engine filtering, cooldowns, Bark payloads, and auth pause handling."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from maoyan_monitor.browser_session import SeatFetchResult, SeatLockResult
from maoyan_monitor.config import AppConfig, MonitorState, ProjectPaths, SeatRule, WatchRule
from maoyan_monitor.engine import MonitorEngine, match_showtime, showtime_priority_key
from maoyan_monitor.maoyan_api import MaoyanApiError, MaoyanClient, RateLimitError, Showtime
from maoyan_monitor.notifier import (
    append_alert_event,
    build_bark_payload,
    build_callmebot_params,
    build_callmebot_url,
    build_webhook_payload,
    dispatch_alert,
    send_bark,
    send_callmebot_call,
    wait_for_alert,
)
from maoyan_monitor.seat_analyzer import parse_seat_payload


def _sample_show(
    seq_no: str = "202612160001",
    date: str = "2026-12-16",
    time_str: str = "19:30",
    hall: str = "1号IMAX激光厅",
    hall_type: str = "IMAX/激光/3D",
    lang: str = "英语原版",
    enter_show_seat: int = 1,
) -> Showtime:
    return Showtime(
        cinema_id=27189,
        cinema_name="万达影城（房山店）",
        movie_id=1474442,
        movie_name="复仇者联盟5",
        seq_no=seq_no,
        date=date,
        time=time_str,
        hall=hall,
        hall_type=hall_type,
        lang=lang,
        enter_show_seat=enter_show_seat,
        ticket_status=0,
        ticket_status_content="",
        pre_show_tag="预售",
        sale_date="",
        sale_time_text="",
        vip_price="59",
    )


class FakeClient:
    def __init__(self, shows):
        self._shows = shows

    def get_cinema_schedule(self, cinema_id: int):
        return list(self._shows)


class FakeFetcher:
    def __init__(self, result: SeatFetchResult):
        self.result = result
        self.calls = 0

    def fetch_seat_map(self, seq_no: str):
        self.calls += 1
        return self.result

    def close(self):
        pass


class EngineAndNotifierTests(unittest.TestCase):
    def test_match_showtime_filters(self):
        watch = WatchRule(
            id="w1",
            name="复联IMAX晚场",
            city_id=1,
            movie_keyword="复仇者联盟5",
            cinema_ids=[27189],
            dates=["2026-12-16"],
            time_from="18:00",
            time_to="22:00",
            hall_keywords=["IMAX"],
            lang_keywords=["英语"],
        )
        self.assertTrue(match_showtime(_sample_show(), watch))
        self.assertFalse(match_showtime(_sample_show(time_str="14:00"), watch))
        self.assertFalse(match_showtime(_sample_show(hall="3号厅", hall_type="2D"), watch))
        self.assertFalse(match_showtime(_sample_show(lang="国语"), watch))
        self.assertFalse(match_showtime(_sample_show(date="2026-12-17"), watch))

    def test_bark_payload_urgent_and_non_urgent(self):
        cfg = AppConfig(
            bark_url="https://api.day.app/testkey/",
            bark_call=True,
            bark_level="timeSensitive",
            bark_sound="alarm",
        )
        urgent = build_bark_payload(
            cfg,
            "余票提醒",
            "7排5座、7排6座",
            url="https://i.maoyan.com/seats/123",
            urgent=True,
        )
        self.assertEqual(urgent["call"], "1")
        self.assertEqual(urgent["level"], "timeSensitive")
        self.assertEqual(urgent["sound"], "alarm")
        self.assertEqual(urgent["url"], "https://i.maoyan.com/seats/123")

        warn = build_bark_payload(cfg, "暂停提示", "请重登", urgent=False)
        self.assertNotIn("call", warn)
        self.assertEqual(warn["level"], "timeSensitive")

    def test_schedule_baseline_then_new_show_and_seat_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)

            s1 = _sample_show(seq_no="1001", time_str="19:30")
            s2 = _sample_show(seq_no="1002", time_str="21:30")
            client = FakeClient([s1])

            seat_payload = {
                "regions": [
                    {
                        "rows": [
                            {
                                "rowId": str(r),
                                "seats": [
                                    {"columnId": str(c), "seatNo": f"{r}-{c}", "seatStatus": "N"}
                                    for c in range(1, 9)
                                ],
                            }
                            for r in range(1, 9)
                        ]
                    }
                ]
            }
            smap = parse_seat_payload("1001", seat_payload)
            fetcher = FakeFetcher(SeatFetchResult(status="ok", seat_map=smap))

            sent_alerts = []

            def fake_alert(cfg, title, body, *, url=None, urgent=True):
                sent_alerts.append((title, body, url, urgent))
                return True, "ok"

            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                alert_cooldown_sec=600,
                watches=[
                    WatchRule(
                        id="w1",
                        name="测试任务",
                        city_id=1,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[27189],
                        seat_rule=SeatRule(mode="golden", seat_count=2),
                    )
                ],
            )
            state = MonitorState()
            engine = MonitorEngine(
                paths=paths,
                client=client,
                seat_fetcher_factory=lambda: fetcher,
                alert_fn=fake_alert,
            )

            # Pass 1: baseline schedule summary (1) + seat alert (1)
            matched = engine.run_schedule_cycle(cfg, state)
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            self.assertEqual(len(sent_alerts), 2)
            self.assertEqual(
                sent_alerts[1][2],
                "meituanmovie://www.meituan.com/web?url=https%3A%2F%2Fi.maoyan.com%2Fseats%2F1001",
            )
            self.assertEqual(
                s1.jump_url("meituan_app"),
                "imeituan://www.meituan.com/web?url=https%3A%2F%2Fi.maoyan.com%2Fseats%2F1001",
            )
            self.assertEqual(s1.jump_url("web"), "https://i.maoyan.com/seats/1001")

            # Pass 2: same showtime & same seats -> suppressed by cooldown
            matched = engine.run_schedule_cycle(cfg, state)
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            self.assertEqual(len(sent_alerts), 2)

            # Pass 3: new showtime s2 appears -> triggers new schedule alert + seat alert for s2
            client._shows = [s1, s2]
            matched = engine.run_schedule_cycle(cfg, state)
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            self.assertEqual(len(sent_alerts), 4)

    def test_auth_required_pauses_seat_monitor_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)

            client = FakeClient([_sample_show(seq_no="2001")])
            fetcher = FakeFetcher(SeatFetchResult(status="auth_required", message="Login expired"))
            alerts = []

            def fake_alert(cfg, title, body, *, url=None, urgent=True):
                alerts.append((title, urgent))
                return True, "ok"

            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[
                    WatchRule(id="w1", name="t", city_id=1, movie_keyword="复仇者联盟5", cinema_ids=[27189])
                ],
            )
            state = MonitorState()
            engine = MonitorEngine(
                paths=paths,
                client=client,
                seat_fetcher_factory=lambda: fetcher,
                alert_fn=fake_alert,
            )
            matched = engine.run_schedule_cycle(cfg, state)
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            self.assertTrue(state.seat_monitor_paused)
            self.assertIn("auth_required", state.pause_reason)
            # 1 schedule baseline (urgent=True) + 1 pause warning (urgent=False)
            self.assertEqual(len(alerts), 2)
            self.assertFalse(alerts[1][1])

    def test_rate_limit_error_triggers_anomaly_alert_with_cooldown(self):
        class RateLimitClient:
            def get_cinema_schedule(self, cinema_id: int):
                raise RateLimitError("HTTP 403")

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            alerts = []

            def fake_alert(cfg, title, body, *, url=None, urgent=True):
                alerts.append((title, body, urgent))
                return True, "ok"

            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[WatchRule(id="w1", name="t", city_id=1, movie_keyword="复仇者联盟5", cinema_ids=[27189])],
            )
            state = MonitorState()
            engine = MonitorEngine(paths=paths, client=RateLimitClient(), alert_fn=fake_alert)
            engine.run_schedule_cycle(cfg, state)
            engine.run_schedule_cycle(cfg, state)
            self.assertEqual(len(alerts), 1)
            self.assertIn("风控", alerts[0][0])
            self.assertFalse(alerts[0][2])

    def test_consecutive_api_errors_threshold(self):
        class FlakyClient:
            def get_cinema_schedule(self, cinema_id: int):
                raise MaoyanApiError("timeout")

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            alerts = []

            def fake_alert(cfg, title, body, *, url=None, urgent=True):
                alerts.append((title, urgent))
                return True, "ok"

            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[WatchRule(id="w1", name="t", city_id=1, movie_keyword="复仇者联盟5", cinema_ids=[27189])],
            )
            state = MonitorState()
            engine = MonitorEngine(paths=paths, client=FlakyClient(), alert_fn=fake_alert)
            engine.run_schedule_cycle(cfg, state)
            self.assertEqual(len(alerts), 0)
            engine.run_schedule_cycle(cfg, state)
            self.assertEqual(len(alerts), 0)
            engine.run_schedule_cycle(cfg, state)
            self.assertEqual(len(alerts), 1)
            self.assertIn("连续异常", alerts[0][0])

    def test_login_missing_triggers_anomaly_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            # Intentionally do NOT create browser_profile/Default
            client = FakeClient([_sample_show(seq_no="3001")])
            alerts = []

            def fake_alert(cfg, title, body, *, url=None, urgent=True):
                alerts.append((title, urgent))
                return True, "ok"

            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[WatchRule(id="w1", name="t", city_id=1, movie_keyword="复仇者联盟5", cinema_ids=[27189])],
            )
            state = MonitorState()
            engine = MonitorEngine(paths=paths, client=client, alert_fn=fake_alert)
            matched = engine.run_schedule_cycle(cfg, state)
            engine.run_seat_cycle(cfg, state, matched)
            self.assertEqual(len(alerts), 2)
            self.assertIn("尚未登录", alerts[1][0])
            self.assertFalse(alerts[1][1])

    def test_consecutive_seat_fetch_errors_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
            client = FakeClient([_sample_show(seq_no="4001")])
            fetcher = FakeFetcher(SeatFetchResult(status="no_data", message="no xhr"))
            alerts = []

            def fake_alert(cfg, title, body, *, url=None, urgent=True):
                alerts.append((title, urgent))
                return True, "ok"

            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[WatchRule(id="w1", name="t", city_id=1, movie_keyword="复仇者联盟5", cinema_ids=[27189])],
            )
            state = MonitorState()
            engine = MonitorEngine(
                paths=paths,
                client=client,
                seat_fetcher_factory=lambda: fetcher,
                alert_fn=fake_alert,
            )
            matched = engine.run_schedule_cycle(cfg, state)
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            # Only baseline schedule alert so far (2 seat errors < 3)
            self.assertEqual(len(alerts), 1)
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            self.assertEqual(len(alerts), 2)
            self.assertIn("座位监控异常", alerts[1][0])

    def test_build_callmebot_params_sanitization_and_truncation(self):
        cfg = AppConfig(callmebot_user="@testuser", callmebot_rpt=3, callmebot_timeout=25)
        long_text = "第一行通知\n第二行   详情：" + ("A" * 260)
        params = build_callmebot_params(cfg, long_text)
        self.assertEqual(params["user"], "@testuser")
        self.assertEqual(params["lang"], "cmn-CN-Standard-A")
        self.assertEqual(params["rpt"], "3")
        self.assertEqual(params["timeout"], "25")
        self.assertEqual(params["cc"], "no")
        self.assertNotIn("\n", params["text"])
        self.assertLessEqual(len(params["text"]), 220)

    def test_dispatch_alert_calls_callmebot_only_on_urgent_when_urgent_only(self):
        cfg = AppConfig(
            bark_url="https://api.day.app/test",
            callmebot_user="@testuser",
            callmebot_urgent_only=True,
        )
        calls = []

        class ImmediateThread:
            def __init__(self, target, name=None, daemon=None):
                self._target = target

            def start(self):
                self._target()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_paths = ProjectPaths(root=Path(tmp))
            with (
                patch("maoyan_monitor.notifier.send_bark", return_value=(True, "HTTP 200")),
                patch("maoyan_monitor.notifier.send_callmebot_call", side_effect=lambda c, t: calls.append(t) or (True, "ok")),
                patch("maoyan_monitor.notifier.threading.Thread", ImmediateThread),
            ):
                dispatch_alert(cfg, "异常告警", "仅普通通知", urgent=False, paths=tmp_paths)
                self.assertEqual(len(calls), 0)

                dispatch_alert(cfg, "新排期提醒：沙丘3", "美亚云门\n12-24 19:30", url="meituanmovie://x", urgent=True, paths=tmp_paths)
                self.assertEqual(len(calls), 1)
                self.assertIn("新排期提醒：沙丘3", calls[0])

    def test_send_callmebot_call_strips_html_and_detects_errors(self):
        class FakeResp:
            def __init__(self, status_code: int, text: str):
                self.status_code = status_code
                self.ok = 200 <= status_code < 300
                self.text = text

        cfg = AppConfig(callmebot_user="+85200000000")

        with patch(
            "maoyan_monitor.notifier.requests.get",
            return_value=FakeResp(
                200,
                "<head><!-- comment --><script>window.onerror=1;</script></head>"
                "<body><p>Call initiated successfully</p></body>",
            ),
        ):
            ok, msg = send_callmebot_call(cfg, "测试呼叫")
            self.assertTrue(ok)
            self.assertEqual(msg, "Call initiated successfully")

        with patch(
            "maoyan_monitor.notifier.requests.get",
            return_value=FakeResp(
                200,
                "<head><script>gtag()</script></head><body>Error: User not authorized</body>",
            ),
        ):
            ok, msg = send_callmebot_call(cfg, "测试呼叫")
            self.assertFalse(ok)
            self.assertEqual(msg, "Error: User not authorized")

        with patch(
            "maoyan_monitor.notifier.requests.get",
            return_value=FakeResp(
                200,
                "<body>Checking if line is busy... Script started! Script end</body>",
            ),
        ):
            ok, msg = send_callmebot_call(cfg, "测试呼叫")
            self.assertTrue(ok)
            self.assertIn("Script started", msg)

        with patch(
            "maoyan_monitor.notifier.requests.get",
            return_value=FakeResp(
                200,
                "<body>Checking if line is busy... Result: Line is busy</body>",
            ),
        ):
            ok, msg = send_callmebot_call(cfg, "测试呼叫")
            self.assertFalse(ok)
            self.assertIn("Line is busy", msg)

    def test_build_callmebot_url_preserves_plus_and_at(self):
        u_phone = build_callmebot_url(AppConfig(callmebot_user="+85200000000"), "测试")
        self.assertIn("?user=+85200000000&", u_phone)
        self.assertNotIn("%2B", u_phone)

        u_name = build_callmebot_url(AppConfig(callmebot_user="@testuser"), "测试")
        self.assertIn("?user=@testuser&", u_name)
        self.assertNotIn("%40", u_name)

    def test_maoyan_client_detects_code_406_antibot(self):
        class Fake406Resp:
            status_code = 200
            ok = True
            headers = {}
            text = '{"code": 406}'

            def json(self):
                return {
                    "msg": "您的网络好像不太给力，请稍后再试",
                    "code": 406,
                    "customData": {
                        "verifyPageUrl": "https://verify.meituan.com/v2/app/general_page?requestCode=123"
                    },
                }

        client = MaoyanClient()
        with patch.object(client.session, "request", return_value=Fake406Resp()):
            with self.assertRaises(RateLimitError):
                client.get_cinema_schedule(1485)

    def test_auto_lock_success_and_dedup(self):
        class LockingFetcher(FakeFetcher):
            def __init__(self, res, lock_res):
                super().__init__(res)
                self.lock_res = lock_res
                self.lock_calls = 0

            def attempt_lock_seats(self, seq_no: str, seats):
                self.lock_calls += 1
                return self.lock_res

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
            seat_payload = {
                "regions": [
                    {
                        "rows": [
                            {
                                "rowId": str(r),
                                "seats": [
                                    {"columnId": str(c), "seatNo": f"{r}-{c}", "seatStatus": "N"}
                                    for c in range(1, 9)
                                ],
                            }
                            for r in range(1, 9)
                        ]
                    }
                ]
            }
            smap = parse_seat_payload("5001", seat_payload)
            fetcher = LockingFetcher(
                SeatFetchResult(status="ok", seat_map=smap),
                SeatLockResult(
                    status="locked",
                    message="ok",
                    order_url="meituanmovie://www.meituan.com/mine/orderlist/seatorder",
                ),
            )
            alerts = []
            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[
                    WatchRule(
                        id="w_lock",
                        name="东莞GT",
                        city_id=91,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[1485],
                        auto_lock=True,
                        seat_rule=SeatRule(mode="center_then_back", seat_count=2),
                    )
                ],
            )
            state = MonitorState()
            engine = MonitorEngine(
                paths=paths,
                client=FakeClient([_sample_show(seq_no="5001")]),
                seat_fetcher_factory=lambda: fetcher,
                alert_fn=lambda c, t, b, *, url=None, urgent=True: alerts.append((t, b, url, urgent)) or (True, "ok"),
            )
            matched = engine.run_schedule_cycle(cfg, state)
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            self.assertEqual(fetcher.lock_calls, 1)
            self.assertIn("w_lock", state.locked_watches)
            self.assertIn("已自动锁座", alerts[1][0])
            self.assertEqual(alerts[1][2], "meituanmovie://www.meituan.com/mine/orderlist/seatorder")

            # Subsequent cycle skips already-locked watch
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            self.assertEqual(fetcher.lock_calls, 1)

    def test_auto_lock_captcha_falls_back_to_urgent_bark(self):
        class CaptchaLockFetcher(FakeFetcher):
            def attempt_lock_seats(self, seq_no: str, seats):
                return SeatLockResult(status="captcha_blocked", message="slider hit")

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
            seat_payload = {
                "regions": [
                    {
                        "rows": [
                            {
                                "rowId": str(r),
                                "seats": [
                                    {"columnId": str(c), "seatNo": f"{r}-{c}", "seatStatus": "N"}
                                    for c in range(1, 9)
                                ],
                            }
                            for r in range(1, 9)
                        ]
                    }
                ]
            }
            smap = parse_seat_payload("6001", seat_payload)
            fetcher = CaptchaLockFetcher(SeatFetchResult(status="ok", seat_map=smap))
            alerts = []
            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[
                    WatchRule(
                        id="w_cap",
                        name="东莞GT",
                        city_id=91,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[1485],
                        auto_lock=True,
                        seat_rule=SeatRule(mode="center_then_back", seat_count=2),
                    )
                ],
            )
            state = MonitorState()
            engine = MonitorEngine(
                paths=paths,
                client=FakeClient([_sample_show(seq_no="6001")]),
                seat_fetcher_factory=lambda: fetcher,
                alert_fn=lambda c, t, b, *, url=None, urgent=True: alerts.append((t, b, url, urgent)) or (True, "ok"),
            )
            matched = engine.run_schedule_cycle(cfg, state)
            engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            self.assertTrue(state.seat_monitor_paused)
            self.assertNotIn("w_cap", state.locked_watches)
            self.assertIn("遇验证码", alerts[1][0])
            self.assertTrue(alerts[1][3])
            self.assertIn("meituanmovie://", alerts[1][2])

    def test_schedule_rate_limit_falls_back_to_browser_session(self):
        class RateLimitClient:
            def get_cinema_schedule(self, cinema_id: int):
                raise RateLimitError("code=406")

        class BrowserScheduleFetcher:
            def __init__(self):
                self.closed = False

            def fetch_cinema_schedule(self, cinema_id: int):
                return "ok", [_sample_show(seq_no="7001")], "ok"

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
            bf = BrowserScheduleFetcher()
            alerts = []
            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[
                    WatchRule(
                        id="w_fb",
                        name="回退测试",
                        city_id=20,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[27189],
                    )
                ],
            )
            state = MonitorState(last_error="old 406")
            engine = MonitorEngine(
                paths=paths,
                client=RateLimitClient(),
                seat_fetcher_factory=lambda: bf,
                alert_fn=lambda c, t, b, *, url=None, urgent=True: alerts.append((t, urgent)) or (True, "ok"),
            )
            matched = engine.run_schedule_cycle(cfg, state)
            self.assertTrue(bf.closed)
            self.assertEqual(state.last_error, "")
            self.assertEqual(len(matched["w_fb"][1]), 1)
            self.assertEqual(len(alerts), 1)
            self.assertIn("排期就绪", alerts[0][0])

    def test_lock_group_prevents_second_watch_locking_and_front_only_fallback(self):
        class GroupFetcher:
            def __init__(self, seat_map):
                self.seat_map = seat_map
                self.lock_calls = 0

            def fetch_seat_map(self, seq_no: str):
                return SeatFetchResult(status="ok", seat_map=self.seat_map)

            def attempt_lock_seats(self, seq_no: str, seats):
                self.lock_calls += 1
                return SeatLockResult(
                    status="locked",
                    message="ok",
                    order_url="meituanmovie://www.meituan.com/mine/orderlist/seatorder",
                )

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
            rows = []
            for r in range(1, 9):
                rows.append(
                    {
                        "rowId": str(r),
                        "seats": [
                            {"columnId": str(c), "seatNo": f"{r}-{c}", "seatStatus": "N"}
                            for c in range(1, 9)
                        ],
                    }
                )
            smap_full = parse_seat_payload("8001", {"regions": [{"rows": rows}]})
            fetcher = GroupFetcher(smap_full)
            alerts = []
            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[
                    WatchRule(
                        id="w_jan2",
                        name="1月2日",
                        city_id=91,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[27189],
                        dates=["2026-12-16"],
                        auto_lock=True,
                        lock_group="dg_gt",
                        seat_rule=SeatRule(mode="center_then_back", seat_count=2),
                    ),
                    WatchRule(
                        id="w_jan3",
                        name="1月3日",
                        city_id=91,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[27189],
                        dates=["2026-12-16"],
                        auto_lock=True,
                        lock_group="dg_gt",
                        seat_rule=SeatRule(mode="center_then_back", seat_count=2),
                    ),
                ],
            )
            state = MonitorState()
            engine = MonitorEngine(
                paths=paths,
                client=FakeClient([_sample_show(seq_no="8001")]),
                seat_fetcher_factory=lambda: fetcher,
                alert_fn=lambda c, t, b, *, url=None, urgent=True: alerts.append((t, b, url, urgent)) or (True, "ok"),
            )
            with patch.object(engine, "_schedule_payment_reminders"):
                matched = engine.run_schedule_cycle(cfg, state)
                engine.run_seat_cycle(cfg, state, matched, fetcher=fetcher)
            self.assertEqual(fetcher.lock_calls, 1)
            self.assertIn("dg_gt", state.locked_watches)

            # Test front-only fallback when only row 1 has seats
            rows_front = []
            for r in range(1, 9):
                rows_front.append(
                    {
                        "rowId": str(r),
                        "seats": [
                            {
                                "columnId": str(c),
                                "seatNo": f"{r}-{c}",
                                "seatStatus": "N" if r == 1 else "LK",
                            }
                            for c in range(1, 9)
                        ],
                    }
                )
            smap_front = parse_seat_payload("9001", {"regions": [{"rows": rows_front}]})
            fetcher_front = GroupFetcher(smap_front)
            alerts_front = []
            cfg_front = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[
                    WatchRule(
                        id="w_front",
                        name="前排测试",
                        city_id=91,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[27189],
                        auto_lock=True,
                        seat_rule=SeatRule(mode="center_then_back", seat_count=2),
                    )
                ],
            )
            st_front = MonitorState()
            eng_front = MonitorEngine(
                paths=paths,
                client=FakeClient([_sample_show(seq_no="9001")]),
                seat_fetcher_factory=lambda: fetcher_front,
                alert_fn=lambda c, t, b, *, url=None, urgent=True: alerts_front.append((t, b)) or (True, "ok"),
            )
            m_front = eng_front.run_schedule_cycle(cfg_front, st_front)
            eng_front.run_seat_cycle(cfg_front, st_front, m_front, fetcher=fetcher_front)
            self.assertEqual(fetcher_front.lock_calls, 0)
            self.assertTrue(any("仅剩前排/散座" in a[0] for a in alerts_front))

    def test_send_bark_validates_json_code_and_rejects_html_or_error_code(self):
        class FakeResp:
            def __init__(self, status_code: int, text: str, json_data=None, json_err: bool = False):
                self.status_code = status_code
                self.ok = 200 <= status_code < 300
                self.text = text
                self._json_data = json_data
                self._json_err = json_err

            def json(self):
                if self._json_err:
                    raise ValueError("not json")
                return self._json_data

        cfg = AppConfig(bark_url="https://api.day.app/testkey")

        # 1. Valid Bark code=200
        with patch(
            "maoyan_monitor.notifier.requests.post",
            return_value=FakeResp(
                200,
                '{"code":200,"message":"success","timestamp":1798258000}',
                json_data={"code": 200, "message": "success", "timestamp": 1798258000},
            ),
        ):
            ok, msg = send_bark(cfg, "t", "b", retry_delay=0)
            self.assertTrue(ok)
            self.assertIn("code=200", msg)

        # 2. HTTP 200 with Bark error code=400
        with patch(
            "maoyan_monitor.notifier.requests.post",
            return_value=FakeResp(
                200,
                '{"code":400,"message":"failed to get device token"}',
                json_data={"code": 400, "message": "failed to get device token"},
            ),
        ):
            ok, msg = send_bark(cfg, "t", "b", retry_delay=0)
            self.assertFalse(ok)
            self.assertIn("bark_code=400", msg)

        # 3. HTTP 200 non-JSON HTML (e.g. proxy/captive portal)
        with patch(
            "maoyan_monitor.notifier.requests.post",
            return_value=FakeResp(200, "<html>blocked</html>", json_err=True),
        ):
            ok, msg = send_bark(cfg, "t", "b", retry_delay=0)
            self.assertFalse(ok)
            self.assertIn("non-JSON", msg)

        # 4. Transient HTTP 500 followed by HTTP 200 code=200 succeeds on retry
        with patch(
            "maoyan_monitor.notifier.requests.post",
            side_effect=[
                FakeResp(500, "server error"),
                FakeResp(
                    200,
                    '{"code":200,"message":"success","timestamp":1798258001}',
                    json_data={"code": 200, "message": "success", "timestamp": 1798258001},
                ),
            ],
        ) as mock_post:
            ok, msg = send_bark(cfg, "t", "b", retries=1, retry_delay=0)
            self.assertTrue(ok)
            self.assertEqual(mock_post.call_count, 2)
            self.assertIn("code=200", msg)

    def test_default_time_end_and_midnight_filtering_matches_dune3_schedule(self):
        def _mk(date_str: str, tm: str, seq: str, zero_flag: str = ""):
            return Showtime(
                cinema_id=1485,
                cinema_name="万达影城（华南MALL-IMAXGT激光店）",
                movie_id=1503101,
                movie_name="沙丘3",
                seq_no=seq,
                date=date_str,
                time=tm,
                hall="IMAX厅",
                hall_type="IMAX/激光",
                lang="英语",
                enter_show_seat=1,
                ticket_status=0,
                ticket_status_content="",
                pre_show_tag="",
                sale_date="",
                sale_time_text="",
                vip_price="87",
                duration_min=151,
                zero_flag=zero_flag,
            )

        shows = [
            _mk("2027-01-02", "00:50", "s_0050", zero_flag="次日放映"),
            _mk("2027-01-02", "07:20", "s_0720"),
            _mk("2027-01-02", "13:10", "s_1310"),
            _mk("2027-01-02", "16:05", "s_1605"),
            _mk("2027-01-02", "19:00", "s_1900"),
            _mk("2027-01-02", "21:55", "s_2155"),
        ]
        watch = WatchRule(
            id="w_dg",
            name="沙丘3白天场",
            city_id=91,
            movie_id=1503101,
            cinema_ids=[1485],
            dates=["2027-01-02"],
            time_from="10:30",
            end_time_to="23:00",
            exclude_midnight=True,
            hall_keywords=["IMAX"],
        )
        matched = [s for s in shows if match_showtime(s, watch)]
        matched.sort(key=showtime_priority_key)
        self.assertEqual([s.time for s in matched], ["13:10", "16:05", "19:00"])

        # Explicit allow-midnight with no start/end limits includes 00:50 and 21:55
        watch_all = WatchRule(
            id="w_all",
            city_id=91,
            movie_id=1503101,
            cinema_ids=[1485],
            dates=["2027-01-02"],
            time_from="00:00",
            end_time_to=None,
            exclude_midnight=False,
        )
        matched_all = [s for s in shows if match_showtime(s, watch_all)]
        matched_all.sort(key=showtime_priority_key)
        self.assertEqual(len(matched_all), 6)
        self.assertEqual(matched_all[0].time, "13:10")

    def test_batch_new_showtimes_merge_into_single_bark_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            s_init = _sample_show(seq_no="1000", time_str="13:00")
            new_batch = [
                _sample_show(seq_no=f"100{i}", time_str=tm)
                for i, tm in enumerate(("11:00", "13:10", "15:20", "17:30", "19:00", "20:00"), start=1)
            ]
            client = FakeClient([s_init])
            alerts = []
            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[
                    WatchRule(
                        id="w_batch",
                        name="批量测试",
                        city_id=91,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[27189],
                    )
                ],
            )
            state = MonitorState()
            engine = MonitorEngine(
                paths=paths,
                client=client,
                alert_fn=lambda c, t, b, *, url=None, urgent=True: alerts.append((t, b, url, urgent)) or (True, "ok"),
            )
            engine.run_schedule_cycle(cfg, state)
            self.assertEqual(len(alerts), 1)  # baseline

            client._shows = [s_init] + new_batch
            engine.run_schedule_cycle(cfg, state)
            self.assertEqual(len(alerts), 2)  # merged into 1 alert, NOT 6
            self.assertIn("新放 6 场", alerts[1][0])
            self.assertIn("1002", alerts[1][2])  # prime slot 13:10 jump URL

    def test_option_a_locks_single_best_slot_and_lists_other_links_and_unpaid_guard(self):
        class SingleLockFetcher(FakeFetcher):
            def __init__(self, seat_map, statuses):
                super().__init__(SeatFetchResult(status="ok", seat_map=seat_map))
                self._statuses = list(statuses)
                self.lock_seqs = []

            def attempt_lock_seats(self, seq_no: str, seats):
                self.lock_seqs.append(seq_no)
                st = self._statuses.pop(0) if self._statuses else "fallback_manual"
                return SeatLockResult(
                    status=st,
                    message=st,
                    order_url="meituanmovie://www.meituan.com/mine/orderlist/seatorder" if st == "locked" else "",
                )

        rows = [
            {
                "rowId": str(r),
                "seats": [
                    {"columnId": str(c), "seatNo": f"{r}-{c}", "seatStatus": "N"}
                    for c in range(1, 9)
                ],
            }
            for r in range(1, 9)
        ]
        smap = parse_seat_payload("m1", {"regions": [{"rows": rows}]})

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
            shows = [
                _sample_show(seq_no="s1", time_str="13:10"),
                _sample_show(seq_no="s2", time_str="16:05"),
                _sample_show(seq_no="s3", time_str="19:00"),
            ]
            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[
                    WatchRule(
                        id="w_opt_a",
                        name="选项A测试",
                        city_id=91,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[27189],
                        auto_lock=True,
                        lock_group="grp_opt_a",
                        seat_rule=SeatRule(mode="center_then_back", seat_count=2),
                    )
                ],
            )

            # Case 1: Locks only prime slot s1, includes direct App links for s2 & s3
            fetcher1 = SingleLockFetcher(smap, ["locked", "locked", "locked"])
            alerts1 = []
            st1 = MonitorState()
            eng1 = MonitorEngine(
                paths=paths,
                client=FakeClient(shows),
                seat_fetcher_factory=lambda: fetcher1,
                alert_fn=lambda c, t, b, *, url=None, urgent=True: alerts1.append((t, b)) or (True, "ok"),
            )
            with patch.object(eng1, "_schedule_payment_reminders"):
                matched1 = eng1.run_schedule_cycle(cfg, st1)
                eng1.run_seat_cycle(cfg, st1, matched1, fetcher=fetcher1)
            self.assertEqual(fetcher1.lock_seqs, ["s1"])
            lock_alert = next(a for a in alerts1 if "已自动锁座最优场" in a[0])
            self.assertIn("其他合规场次直达", lock_alert[1])
            self.assertIn("16:05", lock_alert[1])
            self.assertIn("19:00", lock_alert[1])
            self.assertIn("meituanmovie://", lock_alert[1])

            # Case 2: unpaid_order_exists stops locking remaining shows & degrades to manual alert
            fetcher2 = SingleLockFetcher(smap, ["unpaid_order_exists", "locked"])
            alerts2 = []
            st2 = MonitorState()
            eng2 = MonitorEngine(
                paths=paths,
                client=FakeClient(shows),
                seat_fetcher_factory=lambda: fetcher2,
                alert_fn=lambda c, t, b, *, url=None, urgent=True: alerts2.append((t, b)) or (True, "ok"),
            )
            with patch.object(eng2, "_schedule_payment_reminders"):
                matched2 = eng2.run_schedule_cycle(cfg, st2)
                eng2.run_seat_cycle(cfg, st2, matched2, fetcher=fetcher2)
            self.assertEqual(fetcher2.lock_seqs, ["s1"])
            self.assertFalse(st2.seat_monitor_paused)
            self.assertTrue(any("未支付订单" in a[0] for a in alerts2))
            self.assertTrue(any("余票提醒" in a[0] and "16:05" in a[0] for a in alerts2))

    def test_captcha_handoff_lists_other_valid_showtimes(self):
        class CaptchaFetcher(FakeFetcher):
            def attempt_lock_seats(self, seq_no: str, seats):
                return SeatLockResult(status="captcha_blocked", message="verify hit")

        rows = [
            {
                "rowId": str(r),
                "seats": [
                    {"columnId": str(c), "seatNo": f"{r}-{c}", "seatStatus": "N"}
                    for c in range(1, 9)
                ],
            }
            for r in range(1, 9)
        ]
        smap = parse_seat_payload("c1", {"regions": [{"rows": rows}]})

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            (paths.browser_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
            shows = [
                _sample_show(seq_no="c1", time_str="13:10"),
                _sample_show(seq_no="c2", time_str="16:05"),
                _sample_show(seq_no="c3", time_str="19:00"),
            ]
            cfg = AppConfig(
                bark_url="https://api.day.app/test",
                watches=[
                    WatchRule(
                        id="w_cap2",
                        name="验证码交接测试",
                        city_id=91,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[27189],
                        auto_lock=True,
                        seat_rule=SeatRule(mode="center_then_back", seat_count=2),
                    )
                ],
            )
            alerts = []
            st = MonitorState()
            eng = MonitorEngine(
                paths=paths,
                client=FakeClient(shows),
                seat_fetcher_factory=lambda: CaptchaFetcher(SeatFetchResult(status="ok", seat_map=smap)),
                alert_fn=lambda c, t, b, *, url=None, urgent=True: alerts.append((t, b)) or (True, "ok"),
            )
            matched = eng.run_schedule_cycle(cfg, st)
            eng.run_seat_cycle(cfg, st, matched, fetcher=CaptchaFetcher(SeatFetchResult(status="ok", seat_map=smap)))
            self.assertTrue(st.seat_monitor_paused)
            cap_alert = next(a for a in alerts if "遇验证码" in a[0])
            self.assertIn("其他合规场次", cap_alert[1])
            self.assertIn("16:05", cap_alert[1])
            self.assertIn("19:00", cap_alert[1])

    def test_dispatch_alert_without_bark_writes_alerts_jsonl_and_succeeds(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            cfg = AppConfig(bark_url="", desktop_notify=False, auto_open_browser=False)
            ok, msg = dispatch_alert(
                cfg,
                "新排期提醒：沙丘3",
                "13:10 IMAX",
                url="meituanmovie://www.meituan.com/web?url=https%3A%2F%2Fi.maoyan.com%2Fseats%2F1",
                urgent=True,
                paths=paths,
            )
            self.assertTrue(ok)
            self.assertIn("alerts_jsonl", msg)
            lines = paths.alerts_file.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["title"], "新排期提醒：沙丘3")
            self.assertEqual(rec["body"], "13:10 IMAX")
            self.assertTrue(rec["urgent"])
            self.assertIn("meituanmovie://", rec["url"])

            # Engine with default dispatch_alert and no bark_url records cooldown instead of re-alerting
            cfg_e = AppConfig(
                bark_url="",
                desktop_notify=False,
                auto_open_browser=False,
                watches=[
                    WatchRule(
                        id="w_nobark",
                        name="免Bark测试",
                        city_id=91,
                        movie_keyword="复仇者联盟5",
                        cinema_ids=[27189],
                    )
                ],
            )
            s1 = _sample_show(seq_no="nb1", time_str="13:10")
            s2 = _sample_show(seq_no="nb2", time_str="16:05")
            client = FakeClient([s1])
            state = MonitorState()
            engine = MonitorEngine(paths=paths, client=client)
            engine.run_schedule_cycle(cfg_e, state)
            client._shows = [s1, s2]
            engine.run_schedule_cycle(cfg_e, state)
            engine.run_schedule_cycle(cfg_e, state)  # same show, must be suppressed by cooldown
            all_records = [
                json.loads(ln)
                for ln in paths.alerts_file.read_text(encoding="utf-8").strip().splitlines()
            ]
            # 1 from direct call + 1 baseline + 1 new show (NOT 2)
            self.assertEqual(len(all_records), 3)
            self.assertIn("sched:w_nobark:nb2", state.alert_history)

    def test_webhook_payload_formats_wecom_feishu_dingtalk_and_generic(self):
        wecom = build_webhook_payload(
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
            "新排期",
            "13:10 IMAX",
            url="https://i.maoyan.com/seats/1",
        )
        self.assertEqual(wecom["msgtype"], "text")
        self.assertIn("新排期", wecom["text"]["content"])

        feishu = build_webhook_payload(
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "新排期",
            "13:10 IMAX",
        )
        self.assertEqual(feishu["msg_type"], "text")
        self.assertIn("13:10 IMAX", feishu["content"]["text"])

        ding = build_webhook_payload(
            "https://oapi.dingtalk.com/robot/send?access_token=abc",
            "新排期",
            "13:10 IMAX",
        )
        self.assertEqual(ding["msgtype"], "text")

        generic = build_webhook_payload("https://example.com/hook", "新排期", "13:10 IMAX", urgent=True)
        self.assertEqual(generic["title"], "新排期")
        self.assertTrue(generic["urgent"])

    def test_dispatch_alert_triggers_webhook_and_on_alert_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            cfg = AppConfig(
                bark_url="",
                alert_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
                on_alert_command="echo wake",
            )
            with (
                patch("maoyan_monitor.notifier.send_webhook", return_value=(True, "HTTP 200")) as mock_wh,
                patch("maoyan_monitor.notifier.run_on_alert_command", return_value=True) as mock_cmd,
            ):
                ok, msg = dispatch_alert(cfg, "放票提醒", "13:10 黄金座", url="meituanmovie://x", urgent=True, paths=paths)
            self.assertTrue(ok)
            self.assertIn("webhook", msg)
            self.assertIn("hook", msg)
            mock_wh.assert_called_once()
            mock_cmd.assert_called_once()

    def test_wait_for_alert_wakes_immediately_and_respects_urgent_only(self):
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()
            # Pre-existing alert must be ignored by wait_for_alert
            append_alert_event(paths, "旧提醒", "应忽略", urgent=True)

            def _writer():
                time.sleep(0.1)
                append_alert_event(paths, "普通巡检", "跳过", urgent=False)
                time.sleep(0.1)
                append_alert_event(paths, "紧急放票", "13:10 2连座", url="meituanmovie://1", urgent=True)

            t = threading.Thread(target=_writer, daemon=True)
            t.start()
            rec = wait_for_alert(paths, urgent_only=True, timeout_sec=3.0, poll_interval=0.05)
            t.join(timeout=1.0)
            self.assertIsNotNone(rec)
            self.assertEqual(rec["title"], "紧急放票")
            self.assertTrue(rec["urgent"])


if __name__ == "__main__":
    unittest.main()

"""Unit tests for browser profile locking and Playwright teardown."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from maoyan_monitor.browser_session import (
    SeatFetcher,
    _ProfileLock,
    _has_unpaid_order_text,
    _is_captcha_response,
)
from maoyan_monitor.config import ProjectPaths


class BrowserSessionTests(unittest.TestCase):
    def test_profile_lock_blocks_concurrent_acquire_and_releases(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "browser_profile.lock"
            lock1 = _ProfileLock(lock_path, timeout_sec=0.4)
            lock2 = _ProfileLock(lock_path, timeout_sec=0.35)

            lock1.acquire()
            try:
                with self.assertRaises(TimeoutError):
                    lock2.acquire()
            finally:
                lock1.release()

            # After release, lock2 should acquire cleanly
            lock2.acquire()
            lock2.release()

    def test_seat_fetcher_open_cleans_up_playwright_and_lock_on_launch_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = ProjectPaths(root=Path(tmp))
            paths.ensure_dirs()

            fake_pw = MagicMock()
            fake_cm = MagicMock()
            fake_cm.start.return_value = fake_pw

            fetcher = SeatFetcher(paths)
            with (
                patch("maoyan_monitor.browser_session.sync_playwright", return_value=fake_cm),
                patch(
                    "maoyan_monitor.browser_session.launch_persistent",
                    side_effect=RuntimeError("chrome: profile in use"),
                ),
            ):
                with self.assertRaises(RuntimeError):
                    fetcher.open()

            fake_pw.stop.assert_called_once()
            self.assertIsNone(fetcher._pw)
            self.assertIsNone(fetcher._ctx)
            self.assertIsNone(fetcher._profile_lock)

            # Lock must be released and immediately re-acquirable
            check_lock = _ProfileLock(paths.data_dir / "browser_profile.lock", timeout_sec=0.2)
            check_lock.acquire()
            check_lock.release()

    def test_captcha_response_ignores_static_yoda_js_but_catches_real_challenges(self):
        class FakeResp:
            def __init__(self, url: str, resource_type: str = "xhr", content_type: str = "", body=None):
                self.url = url
                self.request = MagicMock(resource_type=resource_type)
                self.headers = {"content-type": content_type}
                self._body = body

            def json(self):
                if isinstance(self._body, Exception):
                    raise self._body
                return self._body

        # Static SDK JS containing 'yoda' must NOT trigger false positive
        self.assertFalse(
            _is_captcha_response(
                FakeResp("https://s0.meituan.net/static/yoda.min.js", resource_type="script")
            )
        )
        self.assertFalse(
            _is_captcha_response(
                FakeResp("https://p0.pipi.cn/yoda/icon.png", resource_type="image")
            )
        )

        # Real verification host, API path, or code=406 JSON MUST trigger
        self.assertTrue(
            _is_captcha_response(
                FakeResp("https://verify.meituan.com/v2/app/general_page?requestCode=1", resource_type="document")
            )
        )
        self.assertTrue(
            _is_captcha_response(
                FakeResp("https://i.maoyan.com/api/yoda/check", resource_type="xhr")
            )
        )
        self.assertTrue(
            _is_captcha_response(
                FakeResp(
                    "https://i.maoyan.com/api/order/create",
                    resource_type="xhr",
                    content_type="application/json",
                    body={"code": 406, "customData": {"verifyPageUrl": "https://verify.meituan.com/v2"}},
                )
            )
        )

    def test_has_unpaid_order_text(self):
        self.assertTrue(_has_unpaid_order_text("您当前有一笔未支付订单，请先完成支付"))
        self.assertTrue(_has_unpaid_order_text("存在待支付订单"))
        self.assertFalse(_has_unpaid_order_text("确认选座 8排22座"))


if __name__ == "__main__":
    unittest.main()

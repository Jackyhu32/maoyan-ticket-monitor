"""Playwright persistent browser session for one-time login and seat XHR capture."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from playwright.sync_api import BrowserContext, Playwright, sync_playwright

from .config import ProjectPaths
from .maoyan_api import MOBILE_UA, Showtime, parse_cinema_schedule_payload
from .seat_analyzer import Seat, SeatMap, _find_regions_or_rows, parse_seat_payload


LOGIN_URL = "https://passport.maoyan.com/mtrade/login?redirectURL=https%3A%2F%2Fi.maoyan.com%2F"


@dataclass
class SeatFetchResult:
    status: str  # "ok" | "auth_required" | "captcha_blocked" | "no_data" | "error"
    seat_map: Optional[SeatMap] = None
    raw_payload: Optional[Dict[str, Any]] = None
    message: str = ""


@dataclass
class SeatLockResult:
    status: str  # "locked" | "captcha_blocked" | "auth_required" | "fallback_manual" | "error"
    message: str = ""
    order_url: str = ""


def has_saved_profile(paths: Optional[ProjectPaths] = None) -> bool:
    paths = paths or ProjectPaths()
    prof = paths.browser_profile_dir
    if not prof.exists():
        return False
    return (prof / "Default").exists() or any(prof.iterdir())


def _channel_candidates(preferred: str = "auto") -> List[Optional[str]]:
    if preferred and preferred != "auto":
        return [preferred, "chrome", "msedge", None]
    return ["chrome", "msedge", None]


class _ProfileLock:
    """Cross-process exclusive lock for data/browser_profile."""

    def __init__(self, lock_path: Path, timeout_sec: float = 45.0) -> None:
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
                            f"Timed out waiting for browser profile lock: {self.lock_path}"
                        )
                    time.sleep(0.25)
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

    def __enter__(self) -> "_ProfileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def launch_persistent(
    pw: Playwright,
    profile_dir: Path,
    *,
    headless: bool,
    preferred_channel: str = "auto",
) -> BrowserContext:
    profile_dir.mkdir(parents=True, exist_ok=True)
    errors: List[str] = []
    for channel in _channel_candidates(preferred_channel):
        kwargs: Dict[str, Any] = {
            "user_data_dir": str(profile_dir),
            "headless": headless,
            "viewport": {"width": 390, "height": 844},
            "user_agent": MOBILE_UA,
            "locale": "zh-CN",
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if channel is not None:
            kwargs["channel"] = channel
        try:
            return pw.chromium.launch_persistent_context(**kwargs)
        except Exception as exc:  # noqa: BLE001
            first_line = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            errors.append(f"{channel or 'chromium'}: {first_line}")
            continue
    raise RuntimeError("Failed to launch persistent browser context: " + " | ".join(errors))


def interactive_login(
    paths: Optional[ProjectPaths] = None,
    timeout_sec: int = 300,
    preferred_channel: str = "auto",
) -> bool:
    """Open a visible browser so the user can manually log into Maoyan once."""
    paths = paths or ProjectPaths()
    paths.ensure_dirs()
    lock = _ProfileLock(paths.data_dir / "browser_profile.lock", timeout_sec=30.0)
    with lock:
        with sync_playwright() as pw:
            ctx = launch_persistent(
                pw,
                paths.browser_profile_dir,
                headless=False,
                preferred_channel=preferred_channel,
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
                elapsed = 0
                step_ms = 1000
                while elapsed < timeout_sec * 1000:
                    if page.is_closed():
                        return False
                    host = urlparse(page.url).netloc.lower()
                    if host.endswith("maoyan.com") and "passport" not in host:
                        # Wait briefly so cookies flush to profile
                        page.wait_for_timeout(1500)
                        return True
                    page.wait_for_timeout(step_ms)
                    elapsed += step_ms
                return False
            finally:
                ctx.close()


def _looks_like_seat_payload(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    rows, flat_seats = _find_regions_or_rows(data)
    return bool(rows or flat_seats)


def _is_captcha_url_or_text(url: str, body_text: str) -> bool:
    u = url.lower()
    if any(tok in u for tok in ("verify.meituan.com", "yoda", "captcha")):
        return True
    b = body_text.lower()
    return any(tok in b for tok in ("滑块", "拖动下方滑块", "安全验证", "请完成验证", "captcha"))


_STATIC_ASSET_EXTS = (
    ".js",
    ".mjs",
    ".css",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".map",
)


def _is_static_asset_url(url: str) -> bool:
    """Return True if URL path looks like a static asset (JS/CSS/image/font)."""
    path = urlparse(url or "").path.lower()
    return path.endswith(_STATIC_ASSET_EXTS)


def _is_captcha_response(resp: Any) -> bool:
    """Detect real CAPTCHA/anti-bot HTTP responses without false-positiving on static SDK JS."""
    url = str(getattr(resp, "url", "") or "")
    url_lower = url.lower()
    if _is_static_asset_url(url):
        return False

    try:
        rtype = str(resp.request.resource_type or "").lower()
    except Exception:  # noqa: BLE001
        rtype = ""
    if rtype in ("script", "stylesheet", "image", "font", "media"):
        return False

    host = urlparse(url_lower).netloc
    path = urlparse(url_lower).path
    if "verify.meituan.com" in host:
        return True
    if any(tok in path for tok in ("/captcha", "/yoda/", "/verify/v")):
        return True

    try:
        ctype = str((resp.headers or {}).get("content-type", "") or "").lower()
    except Exception:  # noqa: BLE001
        ctype = ""
    if "json" in ctype:
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            return False
        if isinstance(data, dict):
            code = data.get("code")
            txt = json.dumps(data, ensure_ascii=False).lower()
            if code == 406 or "verifypageurl" in txt or "verify.meituan.com" in txt:
                return True
    return False


def _has_unpaid_order_text(body_text: str) -> bool:
    """Return True if visible page text indicates Maoyan rejected lock due to an unpaid order."""
    if not body_text:
        return False
    return any(
        tok in body_text
        for tok in ("未支付", "待支付订单", "未付款订单", "有一笔订单", "已有未完成订单")
    )


class SeatFetcher:
    """Reuses a headless persistent browser context to read seat availability."""

    def __init__(
        self,
        paths: Optional[ProjectPaths] = None,
        preferred_channel: str = "auto",
    ) -> None:
        self.paths = paths or ProjectPaths()
        self.preferred_channel = preferred_channel
        self._pw: Optional[Playwright] = None
        self._ctx: Optional[BrowserContext] = None
        self._profile_lock: Optional[_ProfileLock] = None

    def __enter__(self) -> "SeatFetcher":
        self.open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def open(self) -> None:
        if self._ctx is not None:
            return
        self.paths.ensure_dirs()
        lock = _ProfileLock(self.paths.data_dir / "browser_profile.lock", timeout_sec=45.0)
        lock.acquire()
        self._profile_lock = lock
        try:
            self._pw = sync_playwright().start()
            self._ctx = launch_persistent(
                self._pw,
                self.paths.browser_profile_dir,
                headless=True,
                preferred_channel=self.preferred_channel,
            )
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:  # noqa: BLE001
                pass
            self._ctx = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._pw = None
        if self._profile_lock is not None:
            try:
                self._profile_lock.release()
            except Exception:  # noqa: BLE001
                pass
            self._profile_lock = None

    def fetch_seat_map(
        self,
        seq_no: str,
        dump_raw_path: Optional[Path] = None,
        wait_ms: int = 5000,
    ) -> SeatFetchResult:
        if self._ctx is None:
            self.open()
        assert self._ctx is not None

        captured: List[Dict[str, Any]] = []
        unauthorized = False

        page = self._ctx.new_page()

        def on_response(resp: Any) -> None:
            nonlocal unauthorized
            url_lower = resp.url.lower()
            if "seat" not in url_lower:
                return
            if resp.status == 401:
                unauthorized = True
                return
            if not resp.ok:
                return
            try:
                ctype = (resp.headers or {}).get("content-type", "").lower()
                if "json" not in ctype and "javascript" not in ctype and "text/plain" not in ctype:
                    return
                data = resp.json()
                if _looks_like_seat_payload(data):
                    captured.append(data)
            except Exception:  # noqa: BLE001
                return

        page.on("response", on_response)
        target_url = f"https://i.maoyan.com/seats/{seq_no}"

        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
            elapsed = 0
            while elapsed < wait_ms and not captured and not unauthorized:
                if "passport.maoyan.com" in page.url.lower():
                    return SeatFetchResult(
                        status="auth_required",
                        message="Redirected to passport.maoyan.com login page.",
                    )
                page.wait_for_timeout(300)
                elapsed += 300

            final_url = page.url.lower()
            if "passport.maoyan.com" in final_url or unauthorized:
                return SeatFetchResult(
                    status="auth_required",
                    message="Maoyan login session missing or expired.",
                )

            try:
                body_text = page.inner_text("body")[:2000]
            except Exception:  # noqa: BLE001
                body_text = ""

            if _is_captcha_url_or_text(final_url, body_text):
                return SeatFetchResult(
                    status="captcha_blocked",
                    message="Encountered anti-bot / CAPTCHA verification challenge.",
                )

            if not captured:
                return SeatFetchResult(
                    status="no_data",
                    message="Loaded seat page but no seat JSON response was captured.",
                )

            raw = captured[-1]
            if dump_raw_path is not None:
                dump_raw_path.parent.mkdir(parents=True, exist_ok=True)
                dump_raw_path.write_text(
                    json.dumps(raw, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            seat_map = parse_seat_payload(seq_no, raw)
            return SeatFetchResult(
                status="ok",
                seat_map=seat_map,
                raw_payload=raw,
                message=f"Parsed {len(seat_map.seats)} seats ({seat_map.available_count} available).",
            )
        except Exception as exc:  # noqa: BLE001
            return SeatFetchResult(status="error", message=str(exc))
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

    def _click_and_confirm_on_page(
        self,
        page: Any,
        target_seats: List[Seat],
        *,
        is_captcha_hit: Callable[[], bool],
        is_unauthorized: Callable[[], bool],
        has_order_captured: Callable[[], bool],
    ) -> SeatLockResult:
        """Click exact target seats and confirm on an already-loaded seat page."""
        final_url = page.url.lower()
        if "passport.maoyan.com" in final_url or is_unauthorized():
            return SeatLockResult(
                status="auth_required",
                message="Maoyan login session missing or expired.",
            )

        try:
            body_text = page.inner_text("body")[:2000]
        except Exception:  # noqa: BLE001
            body_text = ""

        if is_captcha_hit() or _is_captcha_url_or_text(final_url, body_text):
            return SeatLockResult(
                status="captcha_blocked",
                message="Anti-bot / CAPTCHA triggered before seat selection.",
            )
        if _has_unpaid_order_text(body_text):
            return SeatLockResult(
                status="unpaid_order_exists",
                message="Maoyan reported an existing unpaid order on this account.",
            )

        clicked_count = 0
        for seat in target_seats:
            clicked = page.evaluate(
                """([rIdx, rowIdx, colIdx]) => {
                    const regions = document.querySelectorAll('div[class*="seatRegion-"]');
                    const region = regions[rIdx];
                    if (!region) return false;
                    const rows = region.querySelectorAll(':scope > div[class*="seatRow-"]');
                    const rowEl = rows[rowIdx];
                    if (!rowEl) return false;
                    const el = rowEl.children[colIdx];
                    if (!el) return false;
                    const cls = String(el.className || '');
                    if (cls.includes('no-seat')) return false;
                    el.scrollIntoView({block: 'center', inline: 'center'});
                    el.click();
                    return true;
                }""",
                [seat.grid_region_idx, seat.grid_row_idx, seat.grid_col_idx],
            )
            if clicked:
                clicked_count += 1
                page.wait_for_timeout(250)

        if clicked_count < len(target_seats):
            return SeatLockResult(
                status="fallback_manual",
                message="Could not click all target seat elements in seatRegion DOM.",
            )

        confirmed = page.evaluate(
            """() => {
                const btns = Array.from(document.querySelectorAll('button, div, span, a'));
                for (const el of btns) {
                    const txt = (el.innerText || '').trim();
                    if (/确认选座|确认购票|立即购票|提交订单/.test(txt) && !txt.includes('请先选座')) {
                        el.click();
                        return true;
                    }
                }
                return false;
            }"""
        )
        if not confirmed:
            return SeatLockResult(
                status="fallback_manual",
                message="Could not locate enabled confirm button after clicking seats.",
            )

        page.wait_for_timeout(3500)
        post_url = page.url.lower()
        try:
            post_body = page.inner_text("body")[:2000]
        except Exception:  # noqa: BLE001
            post_body = ""

        if is_captcha_hit() or _is_captcha_url_or_text(post_url, post_body):
            return SeatLockResult(
                status="captcha_blocked",
                message="CAPTCHA verification triggered on confirm; stopped immediately.",
            )
        if "passport.maoyan.com" in post_url or is_unauthorized():
            return SeatLockResult(
                status="auth_required",
                message="Redirected to login during order confirmation.",
            )
        if _has_unpaid_order_text(post_body):
            return SeatLockResult(
                status="unpaid_order_exists",
                message="Maoyan rejected lock because an unpaid order already exists.",
            )
        if "留空" in post_body or "空座" in post_body:
            return SeatLockResult(
                status="fallback_manual",
                message="Maoyan orphan-seat rule rejected selection.",
            )
        if has_order_captured() or any(tok in post_url for tok in ("pay", "cashier", "order")):
            return SeatLockResult(
                status="locked",
                message="Order locked successfully; please pay within 15 minutes.",
                order_url="meituanmovie://www.meituan.com/mine/orderlist/seatorder",
            )

        return SeatLockResult(
            status="fallback_manual",
            message="Confirm click did not transition to cashier; manual check required.",
        )

    def fetch_and_lock_seat_map(
        self,
        seq_no: str,
        select_seats_fn: Optional[Callable[[SeatMap], Optional[List[Seat]]]] = None,
        wait_ms: int = 6000,
    ) -> Tuple[SeatFetchResult, Optional[SeatLockResult]]:
        """Single-page fetch of seat map and optional lock attempt without double-loading."""
        if self._ctx is None:
            self.open()
        assert self._ctx is not None

        captured: List[Dict[str, Any]] = []
        order_captured: List[Dict[str, Any]] = []
        captcha_hit = False
        unauthorized = False

        page = self._ctx.new_page()

        def on_response(resp: Any) -> None:
            nonlocal captcha_hit, unauthorized
            if _is_captcha_response(resp):
                captcha_hit = True
                return
            url_lower = resp.url.lower()
            if resp.status == 401:
                unauthorized = True
                return
            if "seat" in url_lower and resp.ok:
                try:
                    ctype = (resp.headers or {}).get("content-type", "").lower()
                    if "json" in ctype or "javascript" in ctype or "text/plain" in ctype:
                        data = resp.json()
                        if _looks_like_seat_payload(data):
                            captured.append(data)
                except Exception:  # noqa: BLE001
                    pass
            if any(tok in url_lower for tok in ("order", "lock", "create")) and resp.ok:
                try:
                    data = resp.json()
                    txt = json.dumps(data, ensure_ascii=False).lower()
                    if "orderid" in txt or "payurl" in txt or "cashier" in txt:
                        order_captured.append(data)
                except Exception:  # noqa: BLE001
                    pass

        page.on("response", on_response)
        target_url = f"https://i.maoyan.com/seats/{seq_no}"

        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
            elapsed = 0
            while elapsed < wait_ms:
                if "passport.maoyan.com" in page.url.lower() or unauthorized:
                    return (
                        SeatFetchResult(
                            status="auth_required",
                            message="Redirected to passport.maoyan.com login page.",
                        ),
                        None,
                    )
                if captured and (
                    select_seats_fn is None or page.locator('div[class*="seatRegion-"]').count() > 0
                ):
                    break
                page.wait_for_timeout(300)
                elapsed += 300

            final_url = page.url.lower()
            if "passport.maoyan.com" in final_url or unauthorized:
                return (
                    SeatFetchResult(
                        status="auth_required",
                        message="Maoyan login session missing or expired.",
                    ),
                    None,
                )

            try:
                body_text = page.inner_text("body")[:2000]
            except Exception:  # noqa: BLE001
                body_text = ""

            if captcha_hit or _is_captcha_url_or_text(final_url, body_text):
                return (
                    SeatFetchResult(
                        status="captcha_blocked",
                        message="Encountered anti-bot / CAPTCHA verification challenge.",
                    ),
                    None,
                )

            if not captured:
                return (
                    SeatFetchResult(
                        status="no_data",
                        message="Loaded seat page but no seat JSON response was captured.",
                    ),
                    None,
                )

            raw = captured[-1]
            seat_map = parse_seat_payload(seq_no, raw)
            fetch_res = SeatFetchResult(
                status="ok",
                seat_map=seat_map,
                raw_payload=raw,
                message=f"Parsed {len(seat_map.seats)} seats ({seat_map.available_count} available).",
            )
            if select_seats_fn is None:
                return fetch_res, None

            target_seats = select_seats_fn(seat_map)
            if not target_seats:
                return fetch_res, None

            lock_res = self._click_and_confirm_on_page(
                page,
                target_seats,
                is_captcha_hit=lambda: captcha_hit,
                is_unauthorized=lambda: unauthorized,
                has_order_captured=lambda: bool(order_captured),
            )
            return fetch_res, lock_res
        except Exception as exc:  # noqa: BLE001
            return SeatFetchResult(status="error", message=str(exc)), None
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

    def attempt_lock_seats(
        self,
        seq_no: str,
        target_seats: List[Seat],
        wait_ms: int = 6000,
    ) -> SeatLockResult:
        """Attempt DOM seat selection + lock without ever bypassing CAPTCHA or auth."""
        if not target_seats:
            return SeatLockResult(status="fallback_manual", message="No target seats provided.")
        if self._ctx is None:
            self.open()
        assert self._ctx is not None

        order_captured: List[Dict[str, Any]] = []
        captcha_hit = False
        unauthorized = False

        page = self._ctx.new_page()

        def on_response(resp: Any) -> None:
            nonlocal captcha_hit, unauthorized
            if _is_captcha_response(resp):
                captcha_hit = True
                return
            url_lower = resp.url.lower()
            if resp.status == 401:
                unauthorized = True
                return
            if any(tok in url_lower for tok in ("order", "lock", "create")) and resp.ok:
                try:
                    data = resp.json()
                    txt = json.dumps(data, ensure_ascii=False).lower()
                    if "orderid" in txt or "payurl" in txt or "cashier" in txt:
                        order_captured.append(data)
                except Exception:  # noqa: BLE001
                    pass

        page.on("response", on_response)
        target_url = f"https://i.maoyan.com/seats/{seq_no}"

        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
            elapsed = 0
            while elapsed < wait_ms:
                if "passport.maoyan.com" in page.url.lower() or unauthorized:
                    return SeatLockResult(
                        status="auth_required",
                        message="Maoyan login session missing or expired.",
                    )
                if page.locator('div[class*="seatRegion-"]').count() > 0:
                    break
                page.wait_for_timeout(300)
                elapsed += 300

            return self._click_and_confirm_on_page(
                page,
                target_seats,
                is_captcha_hit=lambda: captcha_hit,
                is_unauthorized=lambda: unauthorized,
                has_order_captured=lambda: bool(order_captured),
            )
        except Exception as exc:  # noqa: BLE001
            return SeatLockResult(status="error", message=str(exc))
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

    def fetch_cinema_schedule(
        self,
        cinema_id: int,
        wait_ms: int = 5000,
    ) -> Tuple[str, List[Showtime], str]:
        """Fetch cinema schedule via persistent logged-in browser context."""
        if self._ctx is None:
            self.open()
        assert self._ctx is not None

        captured: List[Dict[str, Any]] = []
        page = self._ctx.new_page()

        def on_response(resp: Any) -> None:
            url_lower = resp.url.lower()
            if "cinema/shows.json" not in url_lower and "cinemadetail" not in url_lower:
                return
            if not resp.ok:
                return
            try:
                data = resp.json()
                if isinstance(data, dict) and ("movies" in str(data)[:2000] or "showData" in data or "data" in data):
                    captured.append(data)
            except Exception:  # noqa: BLE001
                return

        page.on("response", on_response)
        target_url = f"https://i.maoyan.com/shows/{cinema_id}"

        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
            elapsed = 0
            while elapsed < wait_ms and not captured:
                page.wait_for_timeout(300)
                elapsed += 300

            final_url = page.url.lower()
            try:
                body_text = page.inner_text("body")[:2000]
            except Exception:  # noqa: BLE001
                body_text = ""

            if _is_captcha_url_or_text(final_url, body_text):
                return "captcha_blocked", [], "Encountered anti-bot / CAPTCHA verification on cinema page."

            if not captured:
                return "no_data", [], "Loaded cinema page but no schedule JSON response was captured."

            shows = parse_cinema_schedule_payload(cinema_id, captured[-1])
            return "ok", shows, "ok"
        except Exception as exc:  # noqa: BLE001
            return "error", [], str(exc)
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

    def check_login_session(self, probe_cinema_id: int = 1485) -> Tuple[str, str]:
        """Verify Maoyan login state read-only against an open showtime seat page."""
        status, shows, msg = self.fetch_cinema_schedule(probe_cinema_id)
        if status == "captcha_blocked":
            return "captcha_blocked", msg
        if status != "ok" or not shows:
            return "error", f"Unable to load probe cinema {probe_cinema_id}: {msg}"
        open_show = next((s for s in shows if s.enter_show_seat == 1), None)
        if open_show is None:
            return "error", f"No open seat showtime found at cinema {probe_cinema_id}"
        res = self.fetch_seat_map(open_show.seq_no)
        if res.status == "ok":
            return "ok", "登录态有效"
        if res.status == "auth_required":
            return "auth_required", "登录态已过期，请双击 login.bat 重新登录"
        if res.status == "captcha_blocked":
            return "captcha_blocked", f"遇到验证拦截：{res.message}"
        return "error", f"{res.status}: {res.message}"

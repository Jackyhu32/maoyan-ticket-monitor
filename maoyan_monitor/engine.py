"""Two-tier monitoring engine: schedule sniffing + golden-zone seat tracking."""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple

from .browser_session import SeatFetcher, has_saved_profile
from .config import (
    AppConfig,
    MonitorState,
    ProjectPaths,
    WatchRule,
    load_config,
    load_state,
    update_state,
)
from .maoyan_api import (
    MaoyanApiError,
    MaoyanClient,
    RateLimitError,
    Showtime,
    hhmm_to_minutes,
)
from .notifier import dispatch_alert
from .seat_analyzer import find_matching_seats


logger = logging.getLogger("maoyan_monitor")
ANOMALY_WARNING_COOLDOWN_SEC = 1800
AUTH_WARNING_COOLDOWN_SEC = ANOMALY_WARNING_COOLDOWN_SEC
CONSECUTIVE_ERROR_THRESHOLD = 3
MAX_SEEN_PER_WATCH = 400


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _locked_entries(state: MonitorState, lock_key: str) -> List[str]:
    raw = (state.locked_watches.get(lock_key) or "").strip()
    if not raw:
        return []
    return [part.strip() for part in raw.split("||") if part.strip()]


def _locked_seq_nos(state: MonitorState, lock_key: str) -> set[str]:
    seqs: set[str] = set()
    for entry in _locked_entries(state, lock_key):
        seq = entry.split(":", 1)[0].strip()
        if seq:
            seqs.add(seq)
    return seqs


def _append_locked_entry(state: MonitorState, lock_key: str, entry: str) -> List[str]:
    entries = _locked_entries(state, lock_key)
    entries.append(entry)
    state.locked_watches[lock_key] = " || ".join(entries)
    return entries


def showtime_priority_key(show: Showtime) -> Tuple[int, str, str, int]:
    """Sort key preferring prime daytime/evening slots (13:00-19:30) over early/late slots."""
    start_min = hhmm_to_minutes(show.time)
    if start_min is None:
        tier = 2
    elif 13 * 60 <= start_min <= 19 * 60 + 30:
        tier = 0
    elif (10 * 60 + 30 <= start_min < 13 * 60) or (19 * 60 + 30 < start_min <= 21 * 60):
        tier = 1
    else:
        tier = 2
    return (tier, show.date, show.time, show.cinema_id)


def match_showtime(show: Showtime, watch: WatchRule) -> bool:
    """Return True if a Showtime satisfies all WatchRule filters."""
    if watch.movie_id is not None:
        if show.movie_id != watch.movie_id:
            return False
    elif watch.movie_keyword:
        if watch.movie_keyword.strip().lower() not in show.movie_name.lower():
            return False

    if watch.exclude_midnight and show.zero_flag:
        if "次日" in show.zero_flag or "零点" in show.zero_flag:
            return False

    if watch.dates:
        if show.date not in watch.dates:
            return False
    else:
        if watch.date_from and show.date < watch.date_from:
            return False
        if watch.date_to and show.date > watch.date_to:
            return False

    if watch.time_from and show.time < watch.time_from:
        return False
    if watch.time_to and show.time > watch.time_to:
        return False

    if watch.end_time_to:
        end_limit = hhmm_to_minutes(watch.end_time_to)
        est_end = show.estimated_end_minutes()
        if end_limit is not None and est_end is not None and est_end > end_limit:
            return False

    combined_hall = f"{show.hall} {show.hall_type} {show.lang}".lower()
    if watch.hall_keywords:
        if not any(kw.strip().lower() in combined_hall for kw in watch.hall_keywords):
            return False
    if watch.exclude_hall_keywords:
        if any(kw.strip().lower() in combined_hall for kw in watch.exclude_hall_keywords):
            return False
    if watch.lang_keywords:
        lang_lower = show.lang.lower()
        if not any(kw.strip().lower() in lang_lower for kw in watch.lang_keywords):
            return False

    return True


def _target_dates_for_watch(watch: WatchRule) -> List[str]:
    if watch.dates:
        return watch.dates[:7]
    today = datetime.now().date()
    if watch.date_from:
        try:
            start = datetime.strptime(watch.date_from, "%Y-%m-%d").date()
        except ValueError:
            start = today
    else:
        start = today
    if watch.date_to:
        try:
            end = datetime.strptime(watch.date_to, "%Y-%m-%d").date()
        except ValueError:
            end = start + timedelta(days=3)
    else:
        end = start + timedelta(days=3)
    days: List[str] = []
    cur = start
    while cur <= end and len(days) < 7:
        days.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return days


def _persist_engine_state(
    state: MonitorState,
    paths: ProjectPaths,
    initial_paused: bool,
    initial_pause_reason: str,
) -> None:
    """Persist only engine-owned state fields without clobbering watchdog/daemon fields."""
    paused_changed = (
        state.seat_monitor_paused != initial_paused
        or state.pause_reason != initial_pause_reason
    )

    def _apply(latest: MonitorState) -> None:
        latest.seen_shows = {k: list(v) for k, v in state.seen_shows.items()}
        latest.baseline_initialized = list(state.baseline_initialized)
        latest.alert_history = dict(state.alert_history)
        latest.last_warning_at = state.last_warning_at
        latest.last_heartbeat = state.last_heartbeat
        latest.last_error = state.last_error
        latest.locked_watches = dict(state.locked_watches)
        if paused_changed:
            latest.seat_monitor_paused = state.seat_monitor_paused
            latest.pause_reason = state.pause_reason

    update_state(_apply, paths)


def compute_jittered_delay(base_sec: int, jitter_ratio: float) -> float:
    spread = base_sec * max(0.0, min(0.5, jitter_ratio))
    return max(5.0, base_sec + random.uniform(-spread, spread))


class MonitorEngine:
    """Coordinates Tier-1 schedule sniffing and Tier-2 seat availability polling."""

    def __init__(
        self,
        paths: Optional[ProjectPaths] = None,
        client: Optional[MaoyanClient] = None,
        seat_fetcher_factory: Optional[Callable[[], SeatFetcher]] = None,
        alert_fn: Callable[..., Tuple[bool, str]] = dispatch_alert,
    ) -> None:
        self.paths = paths or ProjectPaths()
        self.client = client or MaoyanClient(self.paths)
        self.seat_fetcher_factory = seat_fetcher_factory or (
            lambda: SeatFetcher(self.paths)
        )
        if alert_fn is dispatch_alert:
            def _bound_dispatch(cfg: AppConfig, title: str, body: str, *, url: Optional[str] = None, urgent: bool = True) -> Tuple[bool, str]:
                return dispatch_alert(cfg, title, body, url=url, urgent=urgent, paths=self.paths)
            self.alert_fn = _bound_dispatch
        else:
            self.alert_fn = alert_fn
        self._resolved_cinemas_cache: Dict[str, List[int]] = {}
        self._resolved_movie_ids: Dict[str, int] = {}
        self._consecutive_api_errors: int = 0
        self._consecutive_seat_errors: int = 0

    def resolve_cinemas(self, watch: WatchRule) -> List[int]:
        if watch.cinema_ids:
            return list(dict.fromkeys(watch.cinema_ids))

        cache_key = f"{watch.id}:{watch.city_id}:{watch.movie_id}:{watch.movie_keyword}:{','.join(watch.cinema_keywords)}"
        if cache_key in self._resolved_cinemas_cache:
            return self._resolved_cinemas_cache[cache_key]

        cinema_ids: List[int] = []
        movie_id = watch.movie_id or self._resolved_movie_ids.get(cache_key)
        if movie_id is None and watch.movie_keyword:
            try:
                movie_id = self.client.resolve_movie_id(watch.movie_keyword, city_id=watch.city_id)
                if movie_id is not None:
                    self._resolved_movie_ids[cache_key] = movie_id
            except MaoyanApiError as exc:
                logger.warning("Failed to resolve movie_id for %s: %s", watch.movie_keyword, exc)

        if movie_id is not None:
            for day in _target_dates_for_watch(watch)[:4]:
                try:
                    cinemas = self.client.get_movie_cinemas(movie_id, watch.city_id, day, limit=30)
                except MaoyanApiError:
                    continue
                for c in cinemas:
                    cid = int(c.get("id", 0) or 0)
                    cname = str(c.get("nm", "")).lower()
                    if not cid:
                        continue
                    if watch.cinema_keywords and not any(
                        kw.strip().lower() in cname for kw in watch.cinema_keywords
                    ):
                        continue
                    if cid not in cinema_ids:
                        cinema_ids.append(cid)

        if not cinema_ids and watch.cinema_keywords:
            for kw in watch.cinema_keywords[:3]:
                try:
                    res = self.client.search(kw, city_id=watch.city_id)
                    for c in res.get("cinemas", []):
                        cid = int(c.get("id", 0) or 0)
                        if cid and cid not in cinema_ids:
                            cinema_ids.append(cid)
                except MaoyanApiError as exc:
                    logger.warning("Cinema keyword search failed (%s): %s", kw, exc)

        if cinema_ids:
            self._resolved_cinemas_cache[cache_key] = cinema_ids[:12]
        return cinema_ids[:12]

    def _in_cooldown(self, state: MonitorState, key: str, cooldown_sec: int, now_ts: float) -> bool:
        last_ts = state.alert_history.get(key)
        if last_ts is None:
            return False
        return (now_ts - last_ts) < cooldown_sec

    def _record_alert(self, state: MonitorState, key: str, now_ts: float) -> None:
        state.alert_history[key] = now_ts
        if len(state.alert_history) > 1000:
            sorted_items = sorted(state.alert_history.items(), key=lambda kv: kv[1], reverse=True)
            state.alert_history = dict(sorted_items[:500])

    def _notify_anomaly(
        self,
        cfg: AppConfig,
        state: MonitorState,
        category: str,
        title: str,
        body: str,
        *,
        dry_run: bool,
        now_ts: float,
        cooldown_sec: int = ANOMALY_WARNING_COOLDOWN_SEC,
    ) -> bool:
        key = f"anomaly:{category}"
        if self._in_cooldown(state, key, cooldown_sec, now_ts):
            return False
        logger.warning("Anomaly [%s]: %s | %s", category, title, body.replace("\n", " ; "))
        if dry_run:
            return False
        ok, msg = self.alert_fn(cfg, title, body, urgent=False)
        logger.info("Anomaly Bark alert (%s, %s): %s", category, ok, msg)
        if ok:
            self._record_alert(state, key, now_ts)
            state.last_warning_at = now_ts
        return ok

    def _handle_schedule_matches(
        self,
        cfg: AppConfig,
        state: MonitorState,
        watch: WatchRule,
        matched: List[Showtime],
        *,
        dry_run: bool,
        now_ts: float,
    ) -> int:
        sent_count = 0
        seen = state.seen_shows.setdefault(watch.id, [])
        seen_set = set(seen)
        is_first_pass = watch.id not in state.baseline_initialized

        new_shows = [s for s in matched if s.seq_no not in seen_set]
        for s in new_shows:
            seen.append(s.seq_no)
        if len(seen) > MAX_SEEN_PER_WATCH:
            state.seen_shows[watch.id] = seen[-MAX_SEEN_PER_WATCH:]

        if is_first_pass:
            state.baseline_initialized.append(watch.id)

        if not watch.watch_schedule or not new_shows:
            return 0

        if is_first_pass:
            # Summarize existing open showtimes once instead of spamming per-slot on startup
            sample = new_shows[:3]
            lines = [
                f"{s.date} {s.time} {s.hall_display} ({s.cinema_name})"
                for s in sample
            ]
            more = f"\n另有 {len(new_shows) - len(sample)} 场" if len(new_shows) > len(sample) else ""
            title = f"排期就绪：{sample[0].movie_name} ({len(new_shows)}场)"
            prefix = f"任务：{watch.name}\n" if watch.name else ""
            body = prefix + "\n".join(lines) + more
            if dry_run:
                logger.info("[DRY-RUN] %s | %s", title, body.replace("\n", " ; "))
                return 0
            ok, msg = self.alert_fn(cfg, title, body, url=sample[0].jump_url(cfg.bark_url_mode), urgent=True)
            logger.info("Schedule baseline alert (%s): %s", ok, msg)
            return 1 if ok else 0

        pending_shows = [
            s
            for s in new_shows
            if not self._in_cooldown(state, f"sched:{watch.id}:{s.seq_no}", cfg.alert_cooldown_sec, now_ts)
        ]
        if not pending_shows:
            return 0

        pending_shows.sort(key=showtime_priority_key)
        prefix = f"任务：{watch.name}\n" if watch.name else ""

        if len(pending_shows) >= 2:
            sample = pending_shows[:5]
            lines = [
                f"{s.date} {s.time} {s.hall_display} ({s.cinema_name})"
                for s in sample
            ]
            more = (
                f"\n另有 {len(pending_shows) - len(sample)} 场"
                if len(pending_shows) > len(sample)
                else ""
            )
            title = f"新排期提醒：{sample[0].movie_name}（新放 {len(pending_shows)} 场）"
            body = prefix + "\n".join(lines) + more + "\n点击优先跳转最佳时段选座！"
            if dry_run:
                logger.info(
                    "[DRY-RUN] %s | %s -> %s",
                    title,
                    body.replace("\n", " ; "),
                    sample[0].seat_url,
                )
                return 0
            ok, msg = self.alert_fn(
                cfg,
                title,
                body,
                url=sample[0].jump_url(cfg.bark_url_mode),
                urgent=True,
            )
            logger.info("Batched schedule alert sent (%s, count=%d): %s", ok, len(pending_shows), msg)
            if ok:
                for s in pending_shows:
                    self._record_alert(state, f"sched:{watch.id}:{s.seq_no}", now_ts)
                sent_count += 1
            return sent_count

        s = pending_shows[0]
        cooldown_key = f"sched:{watch.id}:{s.seq_no}"
        status_note = s.ticket_status_content or s.pre_show_tag or ("可选座" if s.enter_show_seat else "待开售")
        title = f"新排期提醒：{s.movie_name}"
        body = (
            f"{prefix}{s.cinema_name}\n"
            f"{s.date} {s.time} | {s.hall_display}\n"
            f"状态：{status_note}"
            + (f" | {s.sale_time_text}" if s.sale_time_text else "")
        )
        if dry_run:
            logger.info("[DRY-RUN] %s | %s -> %s", title, body.replace("\n", " ; "), s.seat_url)
            return 0
        ok, msg = self.alert_fn(cfg, title, body, url=s.jump_url(cfg.bark_url_mode), urgent=True)
        logger.info("Schedule alert sent (%s, seq=%s): %s", ok, s.seq_no, msg)
        if ok:
            self._record_alert(state, cooldown_key, now_ts)
            sent_count += 1
        return sent_count

    def run_schedule_cycle(
        self,
        cfg: AppConfig,
        state: MonitorState,
        *,
        fetcher: Optional[SeatFetcher] = None,
        dry_run: bool = False,
    ) -> Dict[str, Tuple[WatchRule, List[Showtime]]]:
        """Run one Tier-1 schedule check across all enabled watches."""
        enabled = [w for w in cfg.watches if w.enabled]
        if not enabled:
            return {}

        cinema_schedule_cache: Dict[int, List[Showtime]] = {}
        matched_by_watch: Dict[str, Tuple[WatchRule, List[Showtime]]] = {}
        now_ts = time.time()
        had_error = False
        use_browser_schedule = False
        local_fetcher: Optional[SeatFetcher] = None

        def _fetch_via_browser(cid: int) -> Tuple[str, List[Showtime], str]:
            nonlocal local_fetcher
            active = fetcher or local_fetcher
            if active is None:
                active = self.seat_fetcher_factory()
                local_fetcher = active
            return active.fetch_cinema_schedule(cid)

        try:
            for watch in enabled:
                cids = self.resolve_cinemas(watch)
                if not cids:
                    logger.debug("Watch %s (%s) has no resolved cinemas yet.", watch.id, watch.name)
                    continue
                watch_matches: List[Showtime] = []
                for cid in cids:
                    if cid not in cinema_schedule_cache:
                        if not use_browser_schedule:
                            try:
                                cinema_schedule_cache[cid] = self.client.get_cinema_schedule(cid)
                                self._consecutive_api_errors = 0
                            except RateLimitError as exc:
                                if has_saved_profile(self.paths):
                                    logger.info("Schedule API rate-limited on %s; switching to browser session fallback.", cid)
                                    use_browser_schedule = True
                                else:
                                    had_error = True
                                    state.last_error = str(exc)
                                    self._notify_anomaly(
                                        cfg,
                                        state,
                                        "schedule_rate_limit",
                                        "猫眼排期监控触发风控/限流",
                                        f"影院 {cid} 请求被拦截：{exc}\n请检查网络或适当调大轮询间隔后观察。",
                                        dry_run=dry_run,
                                        now_ts=now_ts,
                                    )
                                    return matched_by_watch
                            except MaoyanApiError as exc:
                                had_error = True
                                state.last_error = str(exc)
                                self._consecutive_api_errors += 1
                                logger.warning("MaoyanApiError fetching cinema %s: %s", cid, exc)
                                if self._consecutive_api_errors >= CONSECUTIVE_ERROR_THRESHOLD:
                                    self._notify_anomaly(
                                        cfg,
                                        state,
                                        "schedule_api_error",
                                        "猫眼排期接口连续异常",
                                        f"已连续失败 {self._consecutive_api_errors} 次，最近错误：{exc}\n请检查本机网络或排期接口状态。",
                                        dry_run=dry_run,
                                        now_ts=now_ts,
                                    )
                                continue

                        if use_browser_schedule and cid not in cinema_schedule_cache:
                            try:
                                b_status, b_shows, b_msg = _fetch_via_browser(cid)
                            except Exception as exc:  # noqa: BLE001
                                b_status, b_shows, b_msg = "error", [], str(exc)
                            if b_status == "ok":
                                cinema_schedule_cache[cid] = b_shows
                                self._consecutive_api_errors = 0
                            elif b_status == "captcha_blocked":
                                had_error = True
                                state.last_error = b_msg
                                self._notify_anomaly(
                                    cfg,
                                    state,
                                    "schedule_rate_limit",
                                    "猫眼排期监控触发风控/限流",
                                    f"影院 {cid} 浏览器也遇到验证拦截：{b_msg}\n请打开浏览器完成验证后观察。",
                                    dry_run=dry_run,
                                    now_ts=now_ts,
                                )
                                return matched_by_watch
                            else:
                                had_error = True
                                state.last_error = f"cinema {cid} {b_status}: {b_msg}"
                                self._consecutive_api_errors += 1
                                logger.warning("Browser schedule fallback failed for %s: %s (%s)", cid, b_status, b_msg)
                                if self._consecutive_api_errors >= CONSECUTIVE_ERROR_THRESHOLD:
                                    self._notify_anomaly(
                                        cfg,
                                        state,
                                        "schedule_api_error",
                                        "猫眼排期接口连续异常",
                                        f"浏览器排期回退已连续失败 {self._consecutive_api_errors} 次：{b_msg}",
                                        dry_run=dry_run,
                                        now_ts=now_ts,
                                    )
                                continue

                    for show in cinema_schedule_cache[cid]:
                        if match_showtime(show, watch):
                            watch_matches.append(show)

                watch_matches.sort(key=showtime_priority_key)
                matched_by_watch[watch.id] = (watch, watch_matches)
                self._handle_schedule_matches(
                    cfg,
                    state,
                    watch,
                    watch_matches,
                    dry_run=dry_run,
                    now_ts=now_ts,
                )

            if not had_error and not state.seat_monitor_paused:
                state.last_error = ""

            return matched_by_watch
        finally:
            if local_fetcher is not None:
                local_fetcher.close()

    def _schedule_payment_reminders(
        self,
        cfg: AppConfig,
        title_base: str,
        body_base: str,
        target_url: str,
    ) -> None:
        """Send stepped Bark reminders (+3m, +7m, +11m) within Maoyan's 15-min payment window."""
        def _worker() -> None:
            steps = ((180, 12), (240, 8), (240, 4))
            for delay_sec, mins_left in steps:
                time.sleep(delay_sec)
                try:
                    ok, msg = self.alert_fn(
                        cfg,
                        f"⏰ 付款倒计时约{mins_left}分钟：{title_base}",
                        f"{body_base}\n请尽快点击前往猫眼待付款订单支付！",
                        url=target_url,
                        urgent=True,
                    )
                    logger.info("Stepped payment reminder (%dm left, ok=%s): %s", mins_left, ok, msg)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Stepped payment reminder failed: %s", exc)

        threading.Thread(target=_worker, name="payment-reminders", daemon=True).start()

    def run_seat_cycle(
        self,
        cfg: AppConfig,
        state: MonitorState,
        matched_by_watch: Dict[str, Tuple[WatchRule, List[Showtime]]],
        *,
        fetcher: Optional[SeatFetcher] = None,
        dry_run: bool = False,
    ) -> int:
        """Run one Tier-2 seat-availability check on matched bookable shows."""
        if state.seat_monitor_paused:
            return 0

        targets: List[Tuple[WatchRule, Showtime]] = []
        for watch, shows in matched_by_watch.values():
            if not watch.watch_seats:
                continue
            lock_key = watch.lock_group or watch.id
            locked_count = len(_locked_entries(state, lock_key))
            locked_seqs = _locked_seq_nos(state, lock_key)
            if watch.auto_lock and locked_count >= watch.max_locks:
                continue
            for show in shows:
                if show.enter_show_seat == 1 and show.seq_no not in locked_seqs:
                    targets.append((watch, show))
        targets.sort(key=lambda pair: showtime_priority_key(pair[1]))

        if not targets:
            return 0

        now_ts = time.time()
        if not has_saved_profile(self.paths):
            self._notify_anomaly(
                cfg,
                state,
                "login_missing",
                "猫眼尚未登录，座位监控未生效",
                "当前有开启座位监测的任务，但本地尚无登录会话。\n请双击运行 login.bat 或执行 python -m maoyan_monitor login 完成登录。",
                dry_run=dry_run,
                now_ts=now_ts,
            )
            return 0

        # Deduplicate seq_no fetches within one cycle
        seat_cache: Dict[str, object] = {}
        group_lock_blocked: set[str] = set()
        alerts_sent = 0

        own_fetcher = fetcher is None
        try:
            active_fetcher = fetcher or self.seat_fetcher_factory()
        except Exception as exc:  # noqa: BLE001
            state.last_error = str(exc)
            self._consecutive_seat_errors += 1
            self._notify_anomaly(
                cfg,
                state,
                "seat_fetch_error",
                "猫眼座位监控异常",
                f"启动浏览器座位抓取器失败：{exc}\n请检查本机 Chrome/Edge 或重启监控。",
                dry_run=dry_run,
                now_ts=now_ts,
            )
            return 0

        def _other_show_summary(current_seq: str, *, include_links: bool = False) -> str:
            others: List[str] = []
            seen_seq: set[str] = {current_seq}
            for _, other_show in targets:
                if other_show.seq_no in seen_seq:
                    continue
                seen_seq.add(other_show.seq_no)
                if include_links:
                    others.append(
                        f"• {other_show.date} {other_show.time}：{other_show.jump_url(cfg.bark_url_mode)}"
                    )
                else:
                    others.append(f"{other_show.date} {other_show.time}")
                if len(others) >= 4:
                    break
            if not others:
                return ""
            if include_links:
                return "其他合规场次直达：\n" + "\n".join(others)
            return "其他合规场次：" + " / ".join(others)

        try:
            for watch, show in targets:
                lock_key = watch.lock_group or watch.id
                locked_entries = _locked_entries(state, lock_key)
                if watch.auto_lock and len(locked_entries) >= watch.max_locks:
                    continue
                if show.seq_no in _locked_seq_nos(state, lock_key):
                    continue

                want_lock_this_show = (
                    watch.auto_lock
                    and not dry_run
                    and lock_key not in group_lock_blocked
                    and len(locked_entries) < watch.max_locks
                )
                use_single_page_lock = (
                    want_lock_this_show
                    and show.seq_no not in seat_cache
                    and callable(getattr(active_fetcher, "fetch_and_lock_seat_map", None))
                )

                lock_res = None
                selected_match = None

                if use_single_page_lock:
                    def _select_cb(smap: object, _watch: WatchRule = watch, _show: Showtime = show):
                        nonlocal selected_match
                        m = find_matching_seats(smap, _watch.seat_rule)
                        selected_match = m
                        if not m.matched:
                            return None
                        ckey = f"seat:{_watch.id}:{_show.seq_no}:{m.signature}"
                        if self._in_cooldown(state, ckey, cfg.alert_cooldown_sec, now_ts):
                            return None
                        return m.blocks[0].seats

                    try:
                        res, lock_res = active_fetcher.fetch_and_lock_seat_map(
                            show.seq_no, select_seats_fn=_select_cb
                        )
                        seat_cache[show.seq_no] = res
                    except Exception as exc:  # noqa: BLE001
                        state.last_error = str(exc)
                        self._consecutive_seat_errors += 1
                        logger.warning("SeatFetcher single-page exception for %s: %s", show.seq_no, exc)
                        if self._consecutive_seat_errors >= CONSECUTIVE_ERROR_THRESHOLD:
                            self._notify_anomaly(
                                cfg,
                                state,
                                "seat_fetch_error",
                                "猫眼座位监控异常",
                                f"座位抓取连续异常 {self._consecutive_seat_errors} 次，最近错误：{exc}",
                                dry_run=dry_run,
                                now_ts=now_ts,
                            )
                        continue
                else:
                    if show.seq_no not in seat_cache:
                        try:
                            seat_cache[show.seq_no] = active_fetcher.fetch_seat_map(show.seq_no)
                        except Exception as exc:  # noqa: BLE001
                            state.last_error = str(exc)
                            self._consecutive_seat_errors += 1
                            logger.warning("SeatFetcher exception for %s: %s", show.seq_no, exc)
                            if self._consecutive_seat_errors >= CONSECUTIVE_ERROR_THRESHOLD:
                                self._notify_anomaly(
                                    cfg,
                                    state,
                                    "seat_fetch_error",
                                    "猫眼座位监控异常",
                                    f"座位抓取连续异常 {self._consecutive_seat_errors} 次，最近错误：{exc}",
                                    dry_run=dry_run,
                                    now_ts=now_ts,
                                )
                            continue
                    res = seat_cache[show.seq_no]

                if res.status in ("auth_required", "captcha_blocked"):
                    state.seat_monitor_paused = True
                    state.pause_reason = f"{res.status}: {res.message}"
                    logger.warning("Seat monitor paused: %s", state.pause_reason)
                    extra = _other_show_summary(show.seq_no)
                    warn_title = "猫眼座位监控已暂停（需重新登录/验证）"
                    warn_body = (
                        f"原因：{state.pause_reason}\n"
                        + (f"{extra}\n" if extra else "")
                        + "排期嗅探仍在继续。请在电脑双击 login.bat 或运行 python -m maoyan_monitor login，完成后运行 resume-seats。"
                    )
                    self._notify_anomaly(
                        cfg,
                        state,
                        f"seat_{res.status}",
                        warn_title,
                        warn_body,
                        dry_run=dry_run,
                        now_ts=now_ts,
                    )
                    break

                if res.status != "ok" or res.seat_map is None:
                    self._consecutive_seat_errors += 1
                    state.last_error = f"seat {show.seq_no} {res.status}: {res.message}"
                    logger.debug("Seat fetch skipped for %s: %s (%s)", show.seq_no, res.status, res.message)
                    if self._consecutive_seat_errors >= CONSECUTIVE_ERROR_THRESHOLD:
                        self._notify_anomaly(
                            cfg,
                            state,
                            "seat_fetch_error",
                            "猫眼座位监控异常",
                            f"已连续 {self._consecutive_seat_errors} 次未获取到座位图（{res.status}）：{res.message}",
                            dry_run=dry_run,
                            now_ts=now_ts,
                        )
                    continue

                self._consecutive_seat_errors = 0
                match = selected_match or find_matching_seats(res.seat_map, watch.seat_rule)
                if not match.matched:
                    if watch.auto_lock and res.seat_map.available_count >= watch.seat_rule.seat_count:
                        front_key = f"front_only:{watch.id}:{show.seq_no}"
                        if not self._in_cooldown(state, front_key, cfg.alert_cooldown_sec, now_ts):
                            prefix = f"任务：{watch.name}\n" if watch.name else ""
                            title = f"📢 仅剩前排/散座（未自动锁）：{show.movie_name} {show.date} {show.time}"
                            body = (
                                f"{prefix}{show.cinema_name} | {show.hall_display}\n"
                                f"中心与后排已无匹配连座（总余票 {res.seat_map.available_count} 张），请手动决定是否购买！"
                            )
                            if not dry_run:
                                ok, msg = self.alert_fn(
                                    cfg, title, body, url=show.jump_url(cfg.bark_url_mode), urgent=True
                                )
                                logger.info("Front-only fallback alert (%s, seq=%s): %s", ok, show.seq_no, msg)
                                if ok:
                                    self._record_alert(state, front_key, now_ts)
                                    alerts_sent += 1
                    continue

                cooldown_key = f"seat:{watch.id}:{show.seq_no}:{match.signature}"
                if self._in_cooldown(state, cooldown_key, cfg.alert_cooldown_sec, now_ts):
                    continue

                prefix = f"任务：{watch.name}\n" if watch.name else ""

                if want_lock_this_show:
                    if lock_res is None:
                        lock_res = active_fetcher.attempt_lock_seats(
                            show.seq_no, match.blocks[0].seats
                        )
                    if lock_res.status == "locked":
                        entries = _append_locked_entry(
                            state, lock_key, f"{show.seq_no}:{match.blocks[0].label}"
                        )
                        group_lock_blocked.add(lock_key)
                        extra = _other_show_summary(show.seq_no, include_links=True)
                        title = f"🎉 已自动锁座最优场！请15分钟内付款：{show.movie_name}"
                        body_core = (
                            f"{prefix}{show.cinema_name} | {show.date} {show.time} | {show.hall_display}\n"
                            f"已锁定座位：{match.blocks[0].label}"
                        )
                        body = (
                            f"{body_core}\n"
                            + (f"{extra}\n" if extra else "")
                            + "请点击通知前往猫眼订单页立即支付！"
                        )
                        target_url = (
                            lock_res.order_url
                            if cfg.bark_url_mode == "maoyan_app" and lock_res.order_url
                            else show.jump_url(cfg.bark_url_mode)
                        )
                        ok, msg = self.alert_fn(cfg, title, body, url=target_url, urgent=True)
                        logger.info("Auto-lock alert sent (%s, seq=%s, count=%d): %s", ok, show.seq_no, len(entries), msg)
                        self._schedule_payment_reminders(
                            cfg,
                            f"{show.movie_name} {show.date} {show.time}",
                            body_core,
                            target_url,
                        )
                        if ok:
                            self._record_alert(state, cooldown_key, now_ts)
                            alerts_sent += 1
                        continue
                    if lock_res.status == "unpaid_order_exists":
                        group_lock_blocked.add(lock_key)
                        extra = _other_show_summary(show.seq_no)
                        title = f"ℹ️ 猫眼已有未支付订单，已停止继续锁座：{show.movie_name}"
                        body = (
                            f"{prefix}{show.cinema_name} | {show.date} {show.time} | {show.hall_display}\n"
                            f"推荐座位：{' / '.join(match.top_labels)}\n"
                            + (f"{extra}\n" if extra else "")
                            + "受单账号未付单上限约束，其余场次请点通知手动查看。"
                        )
                        ok, msg = self.alert_fn(
                            cfg, title, body, url=show.jump_url(cfg.bark_url_mode), urgent=True
                        )
                        logger.info("Unpaid-order cap hit (%s, seq=%s): %s", ok, show.seq_no, msg)
                        if ok:
                            self._record_alert(state, cooldown_key, now_ts)
                            alerts_sent += 1
                        continue
                    if lock_res.status == "captcha_blocked":
                        state.seat_monitor_paused = True
                        state.pause_reason = f"captcha_blocked: {lock_res.message}"
                        extra = _other_show_summary(show.seq_no, include_links=True)
                        title = f"⚠️ 自动锁座遇验证码，请立刻手动选座：{show.movie_name}"
                        body = (
                            f"{prefix}{show.cinema_name} | {show.date} {show.time} | {show.hall_display}\n"
                            f"推荐座位：{' / '.join(match.top_labels)}\n"
                            + (f"{extra}\n" if extra else "")
                            + "已停止自动下单，点击通知直达猫眼选座页手动下单！"
                        )
                        ok, msg = self.alert_fn(
                            cfg, title, body, url=show.jump_url(cfg.bark_url_mode), urgent=True
                        )
                        logger.warning("Auto-lock hit CAPTCHA (%s, seq=%s): %s", ok, show.seq_no, msg)
                        if ok:
                            self._record_alert(state, cooldown_key, now_ts)
                            alerts_sent += 1
                        break
                    if lock_res.status == "auth_required":
                        state.seat_monitor_paused = True
                        state.pause_reason = f"auth_required: {lock_res.message}"
                        self._notify_anomaly(
                            cfg,
                            state,
                            "seat_auth_required",
                            "猫眼座位监控已暂停（需重新登录）",
                            f"自动锁座时登录态失效：{lock_res.message}\n请运行 login.bat 后执行 resume-seats。",
                            dry_run=dry_run,
                            now_ts=now_ts,
                        )
                        break

                title = f"余票提醒：{show.movie_name} {show.date} {show.time}"
                body = (
                    f"{prefix}{show.cinema_name} | {show.hall_display}\n"
                    f"推荐座位：{' / '.join(match.top_labels)}\n"
                    f"总余票：{match.total_available} 张（点击直达选座）"
                )
                if dry_run:
                    logger.info("[DRY-RUN] %s | %s -> %s", title, body.replace("\n", " ; "), show.seat_url)
                    continue

                ok, msg = self.alert_fn(cfg, title, body, url=show.jump_url(cfg.bark_url_mode), urgent=True)
                logger.info("Seat alert sent (%s, seq=%s): %s", ok, show.seq_no, msg)
                if ok:
                    self._record_alert(state, cooldown_key, now_ts)
                    alerts_sent += 1
        finally:
            if own_fetcher:
                active_fetcher.close()

        return alerts_sent

    def run_once(self, *, dry_run: bool = False) -> Dict[str, int]:
        """Execute one schedule pass + one seat pass."""
        cfg = load_config(self.paths)
        state = load_state(self.paths)
        initial_paused = state.seat_monitor_paused
        initial_pause_reason = state.pause_reason
        matched = self.run_schedule_cycle(cfg, state, dry_run=dry_run)
        seat_alerts = self.run_seat_cycle(cfg, state, matched, dry_run=dry_run)
        state.last_heartbeat = _now_iso()
        if not dry_run:
            _persist_engine_state(state, self.paths, initial_paused, initial_pause_reason)
        total_shows = sum(len(v[1]) for v in matched.values())
        return {
            "watches": sum(1 for w in cfg.watches if w.enabled),
            "matched_shows": total_shows,
            "seat_alerts": seat_alerts,
        }

    def run_forever(self, stop_flag: Optional[Callable[[], bool]] = None) -> None:
        """Continuous daemon loop with separate schedule and seat intervals."""
        logger.info("Maoyan monitor loop started.")
        last_schedule_ts = 0.0
        cached_matches: Dict[str, Tuple[WatchRule, List[Showtime]]] = {}
        fetcher: Optional[SeatFetcher] = None

        try:
            while True:
                if stop_flag and stop_flag():
                    break
                cfg = load_config(self.paths)
                state = load_state(self.paths)
                initial_paused = state.seat_monitor_paused
                initial_pause_reason = state.pause_reason
                now_ts = time.time()
                need_seats = False
                try:
                    if (now_ts - last_schedule_ts) >= cfg.schedule_interval_sec or not cached_matches:
                        cached_matches = self.run_schedule_cycle(
                            cfg, state, fetcher=fetcher, dry_run=False
                        )
                        last_schedule_ts = time.time()

                    has_seat_targets = any(
                        w.watch_seats and any(s.enter_show_seat == 1 for s in shows)
                        for w, shows in cached_matches.values()
                    )
                    need_seats = (
                        not state.seat_monitor_paused
                        and has_saved_profile(self.paths)
                        and has_seat_targets
                    )
                    if has_seat_targets and not state.seat_monitor_paused and not has_saved_profile(self.paths):
                        self.run_seat_cycle(cfg, state, cached_matches, dry_run=False)
                    elif need_seats:
                        if fetcher is None:
                            fetcher = self.seat_fetcher_factory()
                        self.run_seat_cycle(cfg, state, cached_matches, fetcher=fetcher, dry_run=False)
                    elif fetcher is not None:
                        fetcher.close()
                        fetcher = None
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Unhandled error in monitor loop: %s", exc)
                    state.last_error = str(exc)
                    self._notify_anomaly(
                        cfg,
                        state,
                        "daemon_runtime_error",
                        "猫眼监控进程发生运行异常",
                        f"异常详情：{exc}\n守护进程已自动捕获并继续运行，请查看 logs/monitor.log。",
                        dry_run=False,
                        now_ts=time.time(),
                    )
                    if fetcher is not None:
                        fetcher.close()
                        fetcher = None

                state.last_heartbeat = _now_iso()
                _persist_engine_state(state, self.paths, initial_paused, initial_pause_reason)

                base_wait = cfg.seat_interval_sec if need_seats else cfg.schedule_interval_sec
                sleep_sec = compute_jittered_delay(base_wait, cfg.jitter_ratio)
                time.sleep(sleep_sec)
        except KeyboardInterrupt:
            logger.info("Monitor stopped via KeyboardInterrupt.")
        finally:
            if fetcher is not None:
                fetcher.close()

"""Command-line interface for Maoyan Movie Ticket Monitor."""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from pathlib import Path
from typing import List, Optional

from .browser_session import SeatFetcher, has_saved_profile, interactive_login
from .config import ProjectPaths, SeatRule, WatchRule, load_config, save_config, update_state
from .daemon import daemon_status, start_daemon, stop_daemon, tail_logs
from .engine import MonitorEngine
from .maoyan_api import MaoyanClient
from .notifier import send_bark, send_callmebot_call, send_webhook, wait_for_alert
from .seat_analyzer import find_matching_seats
from .watchdog import run_watchdog_check


def _force_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


def _configure_logging(paths: ProjectPaths, verbose: bool = False) -> None:
    paths.ensure_dirs()
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def _split_csv(val: Optional[str]) -> List[str]:
    if not val:
        return []
    return [x.strip() for x in val.split(",") if x.strip()]


def _cmd_cities(args: argparse.Namespace, paths: ProjectPaths) -> int:
    client = MaoyanClient(paths)
    matches = client.resolve_city(args.query)
    if not matches:
        print(f"未找到匹配城市：{args.query}")
        return 1
    for c in matches[:20]:
        print(f"{c.id}\t{c.name}\t({c.pinyin})")
    return 0


def _cmd_search(args: argparse.Namespace, paths: ProjectPaths) -> int:
    client = MaoyanClient(paths)
    city_matches = client.resolve_city(args.city)
    if not city_matches:
        print(f"未找到城市：{args.city}")
        return 1
    city = city_matches[0]
    res = client.search(args.keyword, city_id=city.id)
    print(f"城市：{city.name} (id={city.id})")
    movies = res.get("movies", [])
    cinemas = res.get("cinemas", [])
    if movies:
        print("\n[影片]")
        for m in movies[:10]:
            print(f"  id={m.get('id')}\t{m.get('nm')}\t({m.get('rt', '')})")
    if cinemas:
        print("\n[影院]")
        for c in cinemas[:15]:
            halls = "/".join(c.get("hallType", []) or [])
            print(f"  id={c.get('id')}\t{c.get('nm')}\t[{halls}]\t{c.get('addr', '')}")
    if not movies and not cinemas:
        print("未检索到匹配影片或影院。")
    return 0


def _cmd_shows(args: argparse.Namespace, paths: ProjectPaths) -> int:
    client = MaoyanClient(paths)
    shows = client.get_cinema_schedule(args.cinema_id)
    if args.movie:
        kw = args.movie.strip().lower()
        shows = [s for s in shows if kw in s.movie_name.lower()]
    if not shows:
        print("当前暂无匹配排期。")
        return 0
    print(f"影院：{shows[0].cinema_name} (id={shows[0].cinema_id})，共 {len(shows)} 场：")
    for s in shows:
        seat_tag = "可选座" if s.enter_show_seat == 1 else (s.ticket_status_content or s.pre_show_tag or "待开售")
        print(
            f"  {s.date} {s.time}\t{s.movie_name}\t{s.hall_display}\t"
            f"状态={seat_tag}\tseq={s.seq_no}\t{s.seat_url}"
        )
    return 0


def _cmd_config(args: argparse.Namespace, paths: ProjectPaths) -> int:
    cfg = load_config(paths)
    if args.config_action == "show":
        data = cfg.to_dict()
        if data.get("bark_url"):
            u = data["bark_url"]
            data["bark_url_masked"] = (u[:28] + "...") if len(u) > 28 else u
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.config_action == "bark":
        cfg.bark_url = args.url.strip().rstrip("/")
        if args.call is not None:
            cfg.bark_call = args.call
        if args.level:
            cfg.bark_level = args.level
        if args.sound:
            cfg.bark_sound = args.sound
        if args.url_mode:
            cfg.bark_url_mode = args.url_mode
        save_config(cfg, paths)
        print(
            f"已更新 Bark 配置：call={cfg.bark_call}, level={cfg.bark_level}, "
            f"sound={cfg.bark_sound}, url_mode={cfg.bark_url_mode}"
        )
        return 0

    if args.config_action == "callmebot":
        cfg.callmebot_user = args.user.strip()
        if args.lang:
            cfg.callmebot_lang = args.lang.strip()
        if args.rpt is not None:
            cfg.callmebot_rpt = max(1, min(5, args.rpt))
        if args.timeout is not None:
            cfg.callmebot_timeout = max(10, min(60, args.timeout))
        if args.proxy is not None:
            cfg.callmebot_proxy_url = args.proxy.strip()
        if args.urgent_only is not None:
            cfg.callmebot_urgent_only = args.urgent_only
        save_config(cfg, paths)
        print(
            f"已更新 CallMeBot 配置：user={cfg.callmebot_user}, lang={cfg.callmebot_lang}, "
            f"rpt={cfg.callmebot_rpt}, timeout={cfg.callmebot_timeout}s, urgent_only={cfg.callmebot_urgent_only}"
        )
        return 0

    if args.config_action == "intervals":
        if args.schedule is not None:
            cfg.schedule_interval_sec = max(10, args.schedule)
        if args.seat is not None:
            cfg.seat_interval_sec = max(10, args.seat)
        if args.cooldown is not None:
            cfg.alert_cooldown_sec = max(30, args.cooldown)
        save_config(cfg, paths)
        print(
            f"已更新间隔：schedule={cfg.schedule_interval_sec}s, "
            f"seat={cfg.seat_interval_sec}s, cooldown={cfg.alert_cooldown_sec}s"
        )
        return 0

    if args.config_action == "health":
        if args.enabled is not None:
            cfg.daily_health_enabled = args.enabled
        if args.time is not None:
            t_str = args.time.strip()
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t_str):
                print("时间格式无效，请使用 24 小时制 HH:MM，例如 10:00 或 21:30")
                return 1
            cfg.daily_health_time = t_str
        save_config(cfg, paths)
        print(
            f"已更新每日巡检配置：enabled={cfg.daily_health_enabled}, "
            f"time={cfg.daily_health_time}"
        )
        return 0

    if args.config_action == "notify":
        if args.desktop is not None:
            cfg.desktop_notify = args.desktop
        if args.auto_open is not None:
            cfg.auto_open_browser = args.auto_open
        save_config(cfg, paths)
        print(
            f"已更新本地提醒配置：desktop_notify={cfg.desktop_notify}, "
            f"auto_open_browser={cfg.auto_open_browser}"
        )
        return 0

    if args.config_action == "webhook":
        if args.clear:
            cfg.alert_webhook_url = ""
        elif args.url is not None:
            cfg.alert_webhook_url = args.url.strip()
        save_config(cfg, paths)
        print(f"已更新 Webhook 配置：enabled={bool(cfg.alert_webhook_url)}")
        return 0

    if args.config_action == "hook":
        if args.clear:
            cfg.on_alert_command = ""
        elif args.command is not None:
            cfg.on_alert_command = args.command.strip()
        save_config(cfg, paths)
        print(f"已更新本地唤醒命令：enabled={bool(cfg.on_alert_command)}")
        return 0
    return 1


def _cmd_test_webhook(args: argparse.Namespace, paths: ProjectPaths) -> int:
    cfg = load_config(paths)
    ok, msg = send_webhook(
        cfg,
        "猫眼电影监控 Webhook 测试通知",
        "放票时会通过此通道秒级推送场次与直达链接。",
        url="https://i.maoyan.com/",
        urgent=True,
    )
    print(f"Webhook 测试结果：ok={ok} ({msg})")
    return 0 if ok else 1


def _cmd_test_bark(args: argparse.Namespace, paths: ProjectPaths) -> int:
    cfg = load_config(paths)
    ok, msg = send_bark(
        cfg,
        "猫眼电影监控测试通知",
        "Bark 强提醒链路正常，点击可直达猫眼页面。",
        url="https://i.maoyan.com/",
        urgent=True,
    )
    print(f"Bark 测试结果：ok={ok} ({msg})")
    return 0 if ok else 1


def _cmd_test_callmebot(args: argparse.Namespace, paths: ProjectPaths) -> int:
    cfg = load_config(paths)
    ok, msg = send_callmebot_call(cfg, args.text)
    print(f"CallMeBot 语音呼叫结果：ok={ok} ({msg})")
    if not ok and "authorized" in msg.lower():
        print("提示：请先在 Telegram 搜索 @CallMeBot_txtbot 并发送 /start 完成授权后再试。")
    return 0 if ok else 1


def _cmd_login(args: argparse.Namespace, paths: ProjectPaths) -> int:
    print("正在打开猫眼登录窗口，请在浏览器中完成登录（完成后将自动关闭）...")
    ok = interactive_login(paths, timeout_sec=args.timeout)
    if ok:
        def _clear_pause(state) -> None:
            state.seat_monitor_paused = False
            state.pause_reason = ""

        update_state(_clear_pause, paths)
        print("登录成功！持久化会话已保存，座位监控已就绪。")
        return 0
    print("登录超时未完成，请重试。")
    return 1


def _cmd_resume_seats(args: argparse.Namespace, paths: ProjectPaths) -> int:
    def _clear_pause(state) -> None:
        state.seat_monitor_paused = False
        state.pause_reason = ""

    update_state(_clear_pause, paths)
    print("已恢复座位余票监控状态。")
    return 0


def _cmd_inspect_seat(args: argparse.Namespace, paths: ProjectPaths) -> int:
    if not has_saved_profile(paths):
        print("尚未保存猫眼登录会话，请先运行：python -m maoyan_monitor login")
        return 1
    dump_path = Path(args.dump_raw) if args.dump_raw else None
    with SeatFetcher(paths) as fetcher:
        res = fetcher.fetch_seat_map(args.seq_no, dump_raw_path=dump_path)
    print(f"抓取状态：{res.status} - {res.message}")
    if res.status != "ok" or res.seat_map is None:
        return 1
    rule = SeatRule(mode=args.mode, seat_count=args.seats)
    match = find_matching_seats(res.seat_map, rule)
    print(
        f"影厅规模：{match.total_rows}排 x {match.total_cols}列，"
        f"总余票：{match.total_available}，匹配推荐块：{len(match.blocks)}"
    )
    for b in match.blocks[:10]:
        print(f"  {b.label} (中心评分={b.score})")
    return 0


def _cmd_watch(args: argparse.Namespace, paths: ProjectPaths) -> int:
    cfg = load_config(paths)
    if args.watch_action == "list":
        if not cfg.watches:
            print("当前没有任何监控任务。")
            return 0
        for w in cfg.watches:
            flag = "ON " if w.enabled else "OFF"
            lock_tag = " | 自动锁座=ON(最优1单)" if w.auto_lock else ""
            grp_tag = f" | 锁座组={w.lock_group}" if w.lock_group else ""
            time_tag = f"{w.time_from or '00:00'}~{w.time_to or '23:59'}"
            if w.end_time_to:
                time_tag += f"(散场<={w.end_time_to})"
            if not w.exclude_midnight:
                time_tag += "[含零点]"
            print(
                f"[{flag}] id={w.id} | {w.name} | 城市={w.city_name}({w.city_id}) | "
                f"影片={w.movie_keyword or w.movie_id} | 影院IDs={w.cinema_ids or w.cinema_keywords} | "
                f"时段={time_tag} | 制式={w.hall_keywords or '不限'} | "
                f"座位={w.seat_rule.mode}/{w.seat_rule.seat_count}张{lock_tag}{grp_tag}"
            )
        return 0

    if args.watch_action == "add":
        client = MaoyanClient(paths)
        cities = client.resolve_city(args.city)
        if not cities:
            print(f"无法识别城市：{args.city}")
            return 1
        city = cities[0]
        cinema_ids = [int(x) for x in _split_csv(args.cinema_ids)]
        seat_rule = SeatRule(
            mode=args.seat_mode,
            seat_count=args.seat_count,
            min_row=args.min_row,
            max_row=args.max_row,
        )
        watch = WatchRule(
            name=args.name or f"{args.movie}-{city.name}",
            city_id=city.id,
            city_name=city.name,
            movie_keyword=args.movie or "",
            movie_id=args.movie_id,
            cinema_ids=cinema_ids,
            cinema_keywords=_split_csv(args.cinema_keywords),
            dates=_split_csv(args.dates),
            date_from=args.date_from,
            date_to=args.date_to,
            time_from=args.time_from or None,
            time_to=args.time_to or None,
            end_time_to=args.end_time_to or None,
            exclude_midnight=not args.allow_midnight,
            hall_keywords=_split_csv(args.halls),
            exclude_hall_keywords=_split_csv(args.exclude_halls),
            lang_keywords=_split_csv(args.lang),
            watch_schedule=not args.no_schedule,
            watch_seats=not args.no_seats,
            auto_lock=args.auto_lock,
            lock_group=args.lock_group or "",
            max_locks=1,
            seat_rule=seat_rule,
        )
        cfg.watches.append(watch)
        save_config(cfg, paths)
        print(f"已添加监控任务 id={watch.id}: {watch.name}")
        return 0

    if args.watch_action in ("remove", "enable", "disable"):
        target = next((w for w in cfg.watches if w.id == args.id), None)
        if not target:
            print(f"未找到任务 id={args.id}")
            return 1
        if args.watch_action == "remove":
            cfg.watches = [w for w in cfg.watches if w.id != args.id]
            save_config(cfg, paths)
            print(f"已删除任务 id={args.id}")
        elif args.watch_action == "enable":
            target.enabled = True
            save_config(cfg, paths)
            print(f"已启用任务 id={args.id}")
        else:
            target.enabled = False
            save_config(cfg, paths)
            print(f"已禁用任务 id={args.id}")
        return 0

    return 1


def _cmd_run(args: argparse.Namespace, paths: ProjectPaths) -> int:
    _configure_logging(paths, verbose=args.verbose)
    engine = MonitorEngine(paths)
    if args.once:
        summary = engine.run_once(dry_run=args.dry_run)
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    engine.run_forever()
    return 0


def _cmd_daemon(args: argparse.Namespace, paths: ProjectPaths) -> int:
    if args.cmd == "start":
        res = start_daemon(paths)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.cmd == "stop":
        res = stop_daemon(paths)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.cmd == "status":
        res = daemon_status(paths)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "logs":
        for line in tail_logs(paths, lines=args.tail):
            print(line)
        return 0
    if args.cmd == "alerts":
        if not paths.alerts_file.exists():
            print("[]" if args.json else "暂无提醒记录。")
            return 0
        raw_lines = [
            ln.strip()
            for ln in paths.alerts_file.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip()
        ]
        recent = raw_lines[-max(1, args.tail):]
        if args.json:
            parsed = []
            for ln in recent:
                try:
                    parsed.append(json.loads(ln))
                except ValueError:
                    continue
            print(json.dumps(parsed, ensure_ascii=False, indent=2))
            return 0
        for ln in recent:
            try:
                rec = json.loads(ln)
            except ValueError:
                print(ln)
                continue
            tag = "紧急" if rec.get("urgent") else "普通"
            print(f"[{rec.get('time', '')}] ({tag}) {rec.get('title', '')}")
            if rec.get("body"):
                print(f"  {str(rec['body']).replace(chr(10), ' | ')}")
            if rec.get("url"):
                print(f"  直达链接: {rec['url']}")
        return 0
    if args.cmd == "wait-alert":
        rec = wait_for_alert(
            paths,
            urgent_only=args.urgent_only,
            timeout_sec=args.timeout,
        )
        if rec is None:
            if args.json:
                print("{}")
            else:
                print("等待超时，期间暂无新提醒。")
            return 124
        if args.json:
            print(json.dumps(rec, ensure_ascii=False))
            return 0
        tag = "紧急" if rec.get("urgent") else "普通"
        print(f"[{rec.get('time', '')}] ({tag}) {rec.get('title', '')}")
        if rec.get("body"):
            print(rec["body"])
        if rec.get("url"):
            print(f"直达链接: {rec['url']}")
        return 0
    if args.cmd == "watchdog":
        res = run_watchdog_check(paths, dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.cmd == "health-report":
        res = run_watchdog_check(paths, force_daily_report=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "probe-login":
        if not has_saved_profile(paths):
            print("尚未保存猫眼登录会话，请先运行 login.bat。")
            return 1
        with SeatFetcher(paths) as sf:
            st, msg = sf.check_login_session()
        print(json.dumps({"status": st, "message": msg}, ensure_ascii=False))
        return 0 if st == "ok" else 1
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m maoyan_monitor",
        description="猫眼电影排期嗅探与黄金座余票监控 CLI",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_city = sub.add_parser("cities", help="查询猫眼城市 ID")
    p_city.add_argument("query", help="城市中文名、拼音或 ID")

    p_search = sub.add_parser("search", help="搜索影片和影院")
    p_search.add_argument("keyword", help="影片或影院关键词")
    p_search.add_argument("--city", default="北京", help="城市名或 ID")

    p_shows = sub.add_parser("shows", help="查看指定影院当前排期")
    p_shows.add_argument("--cinema-id", type=int, required=True, help="影院 ID")
    p_shows.add_argument("--movie", default="", help="按电影名过滤")

    p_cfg = sub.add_parser("config", help="查看或修改全局配置")
    cfg_sub = p_cfg.add_subparsers(dest="config_action", required=True)
    cfg_sub.add_parser("show", help="显示当前配置")
    p_bark = cfg_sub.add_parser("bark", help="配置 Bark 推送 URL 与参数")
    p_bark.add_argument("url", help="Bark 推送地址，如 https://api.day.app/YOUR_KEY")
    p_bark.add_argument("--call", dest="call", action="store_true", default=None, help="启用持续响铃 call=1")
    p_bark.add_argument("--no-call", dest="call", action="store_false", help="关闭持续响铃")
    p_bark.add_argument("--level", choices=["timeSensitive", "critical", "active", "passive"], help="通知级别")
    p_bark.add_argument("--sound", help="铃声名，如 alarm")
    p_bark.add_argument("--url-mode", choices=["maoyan_app", "meituan_app", "web"], help="通知点击跳转方式")
    p_cmb = cfg_sub.add_parser("callmebot", help="配置 CallMeBot Telegram 语音来电参数")
    p_cmb.add_argument("user", help="Telegram 用户名（如 @yourname）或带区号手机号")
    p_cmb.add_argument("--lang", help="TTS 语音，默认 cmn-CN-Standard-A")
    p_cmb.add_argument("--rpt", type=int, help="语音重复播报次数（1-5）")
    p_cmb.add_argument("--timeout", type=int, help="响铃超时（秒，10-60）")
    p_cmb.add_argument("--proxy", help="备用 HTTP 代理，如 http://127.0.0.1:7897（传空串禁用）")
    p_cmb.add_argument("--urgent-only", dest="urgent_only", action="store_true", default=None, help="仅抢票/排期紧急提醒时拨打电话")
    p_cmb.add_argument("--all-alerts", dest="urgent_only", action="store_false", help="包括异常告警也拨打电话")
    p_int = cfg_sub.add_parser("intervals", help="配置轮询间隔与去重冷却")
    p_int.add_argument("--schedule", type=int, help="排期嗅探间隔（秒，最小 10）")
    p_int.add_argument("--seat", type=int, help="座位余票监测间隔（秒，最小 10）")
    p_int.add_argument("--cooldown", type=int, help="同类提醒去重冷却（秒，最小 30）")
    p_health = cfg_sub.add_parser("health", help="配置每日巡检报平安通知")
    p_health.add_argument("--enable", dest="enabled", action="store_true", default=None, help="启用每日巡检通知")
    p_health.add_argument("--disable", dest="enabled", action="store_false", help="关闭每日巡检通知")
    p_health.add_argument("--time", help="每日通知时间（24小时制 HH:MM，默认 10:00）")
    p_notify = cfg_sub.add_parser("notify", help="配置免 Bark 本地弹窗与自动打开选座页（适合 AI 自行通知模式）")
    p_notify.add_argument("--desktop", dest="desktop", action="store_true", default=None, help="开启桌面系统弹窗提醒")
    p_notify.add_argument("--no-desktop", dest="desktop", action="store_false", help="关闭桌面系统弹窗提醒")
    p_notify.add_argument("--auto-open", dest="auto_open", action="store_true", default=None, help="放票时自动用浏览器打开选座页")
    p_notify.add_argument("--no-auto-open", dest="auto_open", action="store_false", help="关闭自动打开选座页")
    p_wh = cfg_sub.add_parser("webhook", help="配置企业微信/飞书/钉钉或通用 Webhook 提醒")
    p_wh.add_argument("url", nargs="?", default=None, help="Webhook URL")
    p_wh.add_argument("--clear", action="store_true", help="清空 Webhook 配置")
    p_hook = cfg_sub.add_parser("hook", help="配置放票瞬间触发的本地唤醒命令（环境变量传递告警内容）")
    p_hook.add_argument("command", nargs="?", default=None, help="命令字符串，如 curl/脚本路径")
    p_hook.add_argument("--clear", action="store_true", help="清空本地唤醒命令")

    sub.add_parser("test-bark", help="发送一条测试 Bark 强提醒")
    sub.add_parser("test-webhook", help="发送一条测试 Webhook 提醒")
    p_tcmb = sub.add_parser("test-callmebot", help="发起一次 CallMeBot Telegram 语音来电测试")
    p_tcmb.add_argument(
        "--text",
        default="猫眼电影监控语音来电测试，沙丘3测试呼叫",
        help="语音播报内容",
    )

    p_login = sub.add_parser("login", help="打开浏览器进行一次性猫眼扫码/手机登录")
    p_login.add_argument("--timeout", type=int, default=300, help="等待登录超时（秒）")

    sub.add_parser("resume-seats", help="重新登录后清除座位监测暂停标记")

    p_insp = sub.add_parser("inspect-seat", help="诊断指定 seqNo 的实时座位图与黄金座匹配")
    p_insp.add_argument("seq_no", help="场次 seqNo")
    p_insp.add_argument("--mode", choices=["golden", "center_then_back", "rows", "any"], default="golden")
    p_insp.add_argument("--seats", type=int, default=2, help="所需连座数")
    p_insp.add_argument("--dump-raw", default="", help="保存原始座位 JSON 到指定路径")

    p_watch = sub.add_parser("watch", help="管理电影监控任务")
    w_sub = p_watch.add_subparsers(dest="watch_action", required=True)
    w_sub.add_parser("list", help="列出所有监控任务")
    p_wadd = w_sub.add_parser("add", help="添加监控任务")
    p_wadd.add_argument("--name", default="", help="任务名称")
    p_wadd.add_argument("--city", default="北京", help="城市名或 ID")
    p_wadd.add_argument("--movie", default="", help="电影关键词")
    p_wadd.add_argument("--movie-id", type=int, default=None, help="电影 ID")
    p_wadd.add_argument("--cinema-ids", default="", help="影院 ID 列表，逗号分隔")
    p_wadd.add_argument("--cinema-keywords", default="", help="影院名称关键词，逗号分隔")
    p_wadd.add_argument("--dates", default="", help="指定日期 YYYY-MM-DD，逗号分隔")
    p_wadd.add_argument("--date-from", default=None, help="起始日期 YYYY-MM-DD")
    p_wadd.add_argument("--date-to", default=None, help="结束日期 YYYY-MM-DD")
    p_wadd.add_argument("--time-from", default="10:30", help="最早开场时间 HH:MM（默认 10:30）")
    p_wadd.add_argument("--time-to", default=None, help="最晚开场时间 HH:MM")
    p_wadd.add_argument("--end-time-to", default="23:00", help="最晚散场时间 HH:MM（默认 23:00，传空串禁用）")
    p_wadd.add_argument("--allow-midnight", action="store_true", help="允许次日放映/零点首映场次（默认排除）")
    p_wadd.add_argument("--halls", default="", help="目标影厅/制式关键词，逗号分隔，如 IMAX,杜比")
    p_wadd.add_argument("--exclude-halls", default="", help="排除影厅关键词")
    p_wadd.add_argument("--lang", default="", help="语言关键词，如 原版,英语,国语")
    p_wadd.add_argument("--seat-mode", choices=["golden", "center_then_back", "rows", "any"], default="golden")
    p_wadd.add_argument("--seat-count", type=int, default=1, help="连座数量")
    p_wadd.add_argument("--min-row", type=int, default=None, help="最小排号")
    p_wadd.add_argument("--max-row", type=int, default=None, help="最大排号")
    p_wadd.add_argument("--no-schedule", action="store_true", help="关闭新排期提醒")
    p_wadd.add_argument("--no-seats", action="store_true", help="关闭座位余票监测（仅做排期嗅探）")
    p_wadd.add_argument("--auto-lock", action="store_true", help="匹配好座后尝试自动锁最优1场（遇验证码停下通知）")
    p_wadd.add_argument("--lock-group", default="", help="共享锁座防重分组 ID（同组仅锁最优1单）")

    for act in ("remove", "enable", "disable"):
        p_act = w_sub.add_parser(act, help=f"{act} 监控任务")
        p_act.add_argument("id", help="任务 ID")

    p_run = sub.add_parser("run", help="前台运行监控循环（或单次检查）")
    p_run.add_argument("--once", action="store_true", help="仅执行一轮巡检后退出")
    p_run.add_argument("--dry-run", action="store_true", help="演练模式，不发送真实 Bark 且不落盘状态")
    p_run.add_argument("--verbose", action="store_true", help="输出调试日志")

    sub.add_parser("start", help="后台启动监控守护进程")
    sub.add_parser("stop", help="停止后台监控守护进程")
    sub.add_parser("status", help="查看监控守护状态")
    p_logs = sub.add_parser("logs", help="查看监控日志")
    p_logs.add_argument("--tail", type=int, default=40, help="输出最后 N 行")
    p_alerts = sub.add_parser("alerts", help="查看结构化放票/锁座提醒记录（logs/alerts.jsonl，供 AI 轮询通知用户）")
    p_alerts.add_argument("--tail", type=int, default=10, help="输出最后 N 条提醒")
    p_alerts.add_argument("--json", action="store_true", help="以 JSON 数组输出")
    p_wait = sub.add_parser("wait-alert", help="零 Token 阻塞等待下一条新提醒，事件触发后立即打印并退出（适合唤醒本地 AI Agent）")
    p_wait.add_argument("--urgent-only", action="store_true", help="仅等待紧急放票/锁座/验证码提醒")
    p_wait.add_argument("--timeout", type=float, default=0.0, help="超时秒数（默认 0 表示一直等待）")
    p_wait.add_argument("--json", action="store_true", help="以 JSON 对象输出")
    p_wd = sub.add_parser("watchdog", help="执行一次外部看门狗健康巡检（由计划任务调用）")
    p_wd.add_argument("--dry-run", action="store_true", help="演练模式，不重启且不发送通知")
    sub.add_parser("health-report", help="立即推送一次当前监控健康巡检报告到 Bark")
    sub.add_parser("probe-login", help="只读探活一次本地猫眼登录态是否有效")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _force_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = ProjectPaths()

    if args.cmd == "cities":
        return _cmd_cities(args, paths)
    if args.cmd == "search":
        return _cmd_search(args, paths)
    if args.cmd == "shows":
        return _cmd_shows(args, paths)
    if args.cmd == "config":
        return _cmd_config(args, paths)
    if args.cmd == "test-bark":
        return _cmd_test_bark(args, paths)
    if args.cmd == "test-webhook":
        return _cmd_test_webhook(args, paths)
    if args.cmd == "test-callmebot":
        return _cmd_test_callmebot(args, paths)
    if args.cmd == "login":
        return _cmd_login(args, paths)
    if args.cmd == "resume-seats":
        return _cmd_resume_seats(args, paths)
    if args.cmd == "inspect-seat":
        return _cmd_inspect_seat(args, paths)
    if args.cmd == "watch":
        return _cmd_watch(args, paths)
    if args.cmd == "run":
        return _cmd_run(args, paths)
    if args.cmd in ("start", "stop", "status", "logs", "alerts", "wait-alert", "watchdog", "health-report", "probe-login"):
        return _cmd_daemon(args, paths)
    return 1

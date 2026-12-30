"""Read-only client for Maoyan H5 public schedule, movie, cinema, and city endpoints."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests

from .config import ProjectPaths, atomic_write_json


BASE_URL = "https://i.maoyan.com"
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
    "Mobile/15E148 Safari/604.1"
)
CITIES_CACHE_TTL_SEC = 24 * 3600


class MaoyanApiError(RuntimeError):
    """Base error for Maoyan HTTP/API calls."""


class RateLimitError(MaoyanApiError):
    """Raised when Maoyan returns HTTP 403/429 or a CAPTCHA/anti-bot challenge."""


@dataclass
class CityInfo:
    id: int
    name: str
    pinyin: str


@dataclass
class Showtime:
    cinema_id: int
    cinema_name: str
    movie_id: int
    movie_name: str
    seq_no: str
    date: str
    time: str
    hall: str
    hall_type: str
    lang: str
    enter_show_seat: int
    ticket_status: int
    ticket_status_content: str
    pre_show_tag: str
    sale_date: str
    sale_time_text: str
    vip_price: str
    duration_min: int = 0
    zero_flag: str = ""

    @property
    def seat_url(self) -> str:
        return f"{BASE_URL}/seats/{self.seq_no}"

    def jump_url(self, mode: str = "maoyan_app") -> str:
        if mode == "maoyan_app":
            return f"meituanmovie://www.meituan.com/web?url={quote(self.seat_url, safe='')}"
        if mode == "meituan_app":
            return f"imeituan://www.meituan.com/web?url={quote(self.seat_url, safe='')}"
        return self.seat_url

    @property
    def cinema_url(self) -> str:
        return f"{BASE_URL}/shows/{self.cinema_id}"

    @property
    def hall_display(self) -> str:
        parts = [p for p in (self.hall, self.hall_type, self.lang) if p]
        return " ".join(parts)

    def estimated_end_minutes(self, fallback_duration_min: int = 120) -> Optional[int]:
        """Return estimated end time in minutes from start date 00:00 (may exceed 1440)."""
        start_min = hhmm_to_minutes(self.time)
        if start_min is None:
            return None
        dur = self.duration_min if self.duration_min > 0 else fallback_duration_min
        return start_min + dur


def hhmm_to_minutes(hhmm: str) -> Optional[int]:
    """Parse 'HH:MM' into minutes since 00:00 (returns None if invalid)."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(hhmm or ""))
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _parse_duration_min(raw_dur: Any, raw_desc: Any = "") -> int:
    try:
        dur = int(raw_dur or 0)
        if dur > 0:
            return dur
    except (TypeError, ValueError):
        pass
    m = re.search(r"(\d{2,3})\s*分钟", str(raw_desc or ""))
    return int(m.group(1)) if m else 0


def _clean_vip_price(raw: Any) -> str:
    text = str(raw or "").strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return text
    return ""


def _infer_hall_type(hall: str, tp: str) -> str:
    combined = f"{hall} {tp}".upper()
    tags = []
    for kw in ("IMAX", "CINITY", "DOLBY", "杜比", "激光", "4DX", "MX4D", "LUXE", "中国巨幕", "巨幕", "VIP"):
        if kw in combined and kw not in tags:
            tags.append(kw)
    if tp and tp.strip() and tp.strip().upper() not in combined:
        tags.append(tp.strip())
    if tp and tp.strip() and tp.strip().upper() in ("2D", "3D") and tp.strip() not in tags:
        tags.append(tp.strip())
    return "/".join(tags) if tags else (tp or "")


def parse_cinema_schedule_payload(cinema_id: int, payload: Dict[str, Any]) -> List[Showtime]:
    """Parse cinemaDetail or mtrade/cinema/cinema/shows.json payload into Showtime list."""
    show_data = payload.get("showData") or payload.get("data") or {}
    if not isinstance(show_data, dict):
        return []
    resolved_cid = int(show_data.get("cinemaId") or cinema_id)
    cinema_name = str(show_data.get("cinemaName") or f"影院{resolved_cid}")
    results: List[Showtime] = []

    for movie in show_data.get("movies", []) or []:
        movie_id = int(movie.get("id", 0))
        movie_name = str(movie.get("nm", ""))
        duration_min = _parse_duration_min(movie.get("dur"), movie.get("desc"))
        for show in movie.get("shows", []) or []:
            fallback_date = str(show.get("showDate", ""))
            for slot in show.get("plist", []) or []:
                seq_no = str(slot.get("seqNo") or "").strip()
                if not seq_no:
                    continue
                hall = str(slot.get("th") or "").strip()
                tp = str(slot.get("tp") or "").strip()
                results.append(
                    Showtime(
                        cinema_id=resolved_cid,
                        cinema_name=cinema_name,
                        movie_id=movie_id,
                        movie_name=movie_name,
                        seq_no=seq_no,
                        date=str(slot.get("dt") or fallback_date),
                        time=str(slot.get("tm") or ""),
                        hall=hall,
                        hall_type=_infer_hall_type(hall, tp),
                        lang=str(slot.get("lang") or "").strip(),
                        enter_show_seat=int(slot.get("enterShowSeat", 0) or 0),
                        ticket_status=int(slot.get("ticketStatus", 0) or 0),
                        ticket_status_content=str(slot.get("ticketStatusContent") or "").strip(),
                        pre_show_tag=str(slot.get("preShowTag") or "").strip(),
                        sale_date=str(slot.get("saleDate") or "").strip(),
                        sale_time_text=str(slot.get("saleTimeText") or "").strip(),
                        vip_price=_clean_vip_price(slot.get("vipPrice")),
                        duration_min=duration_min,
                        zero_flag=str(slot.get("zeroFlag") or "").strip(),
                    )
                )
    return results


class MaoyanClient:
    """HTTP client for Maoyan public H5 endpoints."""

    def __init__(self, paths: Optional[ProjectPaths] = None, timeout: float = 12.0) -> None:
        self.paths = paths or ProjectPaths()
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": MOBILE_UA,
                "Referer": f"{BASE_URL}/",
                "Accept": "application/json, text/plain, */*",
            }
        )

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = f"{BASE_URL}{path}" if path.startswith("/") else path
        try:
            resp = self.session.request(
                method,
                url,
                params=params,
                data=data,
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise MaoyanApiError(f"Network error calling {url}: {exc}") from exc

        if resp.status_code in (403, 429):
            raise RateLimitError(f"HTTP {resp.status_code} from {url}")
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location", "")
            if any(token in location.lower() for token in ("verify", "yoda", "captcha")):
                raise RateLimitError(f"CAPTCHA redirect from {url}: {location}")
            raise MaoyanApiError(f"Unexpected redirect {resp.status_code} -> {location}")
        if not resp.ok:
            raise MaoyanApiError(f"HTTP {resp.status_code} from {url}")

        text = resp.text.strip()
        if text.startswith("<"):
            lowered = text.lower()
            if any(token in lowered for token in ("verify", "captcha", "yoda", "验证")):
                raise RateLimitError(f"HTML verification challenge returned by {url}")
            raise MaoyanApiError(f"Unexpected HTML response from {url}")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise MaoyanApiError(f"Invalid JSON from {url}: {exc}") from exc

        if isinstance(payload, dict):
            code = payload.get("code")
            custom_str = str(payload.get("customData", "") or "")
            if (
                code == 406
                or "verifyPageUrl" in custom_str
                or "verify.meituan.com" in str(payload)
            ):
                raise RateLimitError(
                    f"Anti-bot verification challenge (code={code}): {payload.get('msg', '')}"
                )
        return payload

    def get_cities(self, force_refresh: bool = False) -> List[CityInfo]:
        cache_file = self.paths.cities_cache_file
        if not force_refresh and cache_file.exists():
            age = time.time() - cache_file.stat().st_mtime
            if age < CITIES_CACHE_TTL_SEC:
                try:
                    cached = json.loads(cache_file.read_text(encoding="utf-8"))
                    return [CityInfo(**c) for c in cached]
                except (OSError, ValueError, TypeError):
                    pass

        payload = self._request_json("GET", "/dianying/cities.json")
        cities: List[CityInfo] = []
        for item in payload.get("cts", []):
            if "id" in item and "nm" in item:
                cities.append(
                    CityInfo(
                        id=int(item["id"]),
                        name=str(item["nm"]),
                        pinyin=str(item.get("py", "")),
                    )
                )
        if cities:
            atomic_write_json(cache_file, [c.__dict__ for c in cities])
        return cities

    def resolve_city(self, query: str) -> List[CityInfo]:
        q = str(query).strip()
        cities = self.get_cities()
        if q.isdigit():
            cid = int(q)
            return [c for c in cities if c.id == cid]
        q_lower = q.lower()
        exact = [c for c in cities if c.name == q or c.pinyin.lower() == q_lower]
        if exact:
            return exact
        return [
            c
            for c in cities
            if q in c.name or q_lower in c.pinyin.lower()
        ]

    def search(self, keyword: str, city_id: int = 1) -> Dict[str, List[Dict[str, Any]]]:
        payload = self._request_json(
            "GET",
            "/ajax/search",
            params={"kw": keyword, "cityId": city_id, "stype": -1},
        )
        movies = payload.get("movies", {}).get("list", []) if isinstance(payload.get("movies"), dict) else []
        cinemas = payload.get("cinemas", {}).get("list", []) if isinstance(payload.get("cinemas"), dict) else []
        return {"movies": movies, "cinemas": cinemas}

    def get_hot_movies(self, city_id: int = 1) -> List[Dict[str, Any]]:
        payload = self._request_json(
            "GET",
            "/ajax/movieOnInfoList",
            params={"ci": city_id},
        )
        return list(payload.get("movieList", []))

    def get_coming_movies(self, city_id: int = 1, limit: int = 30) -> List[Dict[str, Any]]:
        payload = self._request_json(
            "GET",
            "/ajax/comingList",
            params={"ci": city_id, "token": "", "limit": limit},
        )
        return list(payload.get("coming", []))

    def resolve_movie_id(self, keyword: str, city_id: int = 1) -> Optional[int]:
        kw = keyword.strip().lower()
        if not kw:
            return None
        for source_fn in (self.get_hot_movies, self.get_coming_movies):
            try:
                for movie in source_fn(city_id):
                    name = str(movie.get("nm", "")).lower()
                    if kw == name or kw in name:
                        return int(movie["id"])
            except MaoyanApiError:
                pass
        res = self.search(keyword, city_id=city_id)
        for movie in res.get("movies", []):
            name = str(movie.get("nm", "")).lower()
            enm = str(movie.get("enm", "")).lower()
            if kw in name or kw in enm:
                return int(movie["id"])
        return None

    def get_movie_cinemas(
        self,
        movie_id: int,
        city_id: int,
        day: str,
        limit: int = 30,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        payload = self._request_json(
            "POST",
            "/ajax/movie?forceUpdate=1",
            data={
                "movieId": movie_id,
                "day": day,
                "offset": offset,
                "limit": limit,
                "cityId": city_id,
            },
        )
        return list(payload.get("cinemas", []))

    def get_cinema_schedule(self, cinema_id: int) -> List[Showtime]:
        payload = self._request_json(
            "GET",
            "/ajax/cinemaDetail",
            params={"cinemaId": cinema_id},
        )
        return parse_cinema_schedule_payload(cinema_id, payload)

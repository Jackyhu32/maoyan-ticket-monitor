"""Pure seat-map parser and golden-zone / contiguous-seat matcher."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .config import SeatRule


AVAILABLE_STR_STATUSES = {"N", "AVAILABLE", "OPEN", "CAN_BUY", "0_AVAILABLE"}
SOLD_OR_UNAVAILABLE_STR_STATUSES = {
    "LK",
    "SOLD",
    "LOCKED",
    "UNAVAILABLE",
    "BROKEN",
    "REPAIR",
    "DISABLED",
    "OCCUPIED",
    "S",
    "X",
    "K",
}
EMPTY_AISLE_STR_STATUSES = {"", "E", "EMPTY", "NONE", "AISLE", "ROAD"}

AVAILABLE_INT_STATUSES = {1}
UNAVAILABLE_INT_STATUSES = {2, 3, 4, -1}


@dataclass
class Seat:
    row_num: int
    row_label: str
    col_index: int
    col_label: str
    seat_no: str
    available: bool
    seat_type: str = ""
    grid_region_idx: int = 0
    grid_row_idx: int = 0
    grid_col_idx: int = 0

    @property
    def display_label(self) -> str:
        r = self.row_label if self.row_label.endswith("排") else f"{self.row_label}排"
        c = self.col_label if self.col_label.endswith("座") else f"{self.col_label}座"
        return f"{r}{c}"


@dataclass
class SeatMap:
    seq_no: str
    total_rows: int
    total_cols: int
    seats: List[Seat] = field(default_factory=list)

    @property
    def available_seats(self) -> List[Seat]:
        return [s for s in self.seats if s.available]

    @property
    def available_count(self) -> int:
        return sum(1 for s in self.seats if s.available)


@dataclass
class SeatBlock:
    seats: List[Seat]
    score: float
    leaves_orphan: bool = False

    @property
    def label(self) -> str:
        return "、".join(s.display_label for s in self.seats)


@dataclass
class SeatMatchResult:
    total_available: int
    total_rows: int
    total_cols: int
    blocks: List[SeatBlock]
    signature: str

    @property
    def matched(self) -> bool:
        return len(self.blocks) > 0

    @property
    def top_labels(self) -> List[str]:
        return [b.label for b in self.blocks[:3]]


def _extract_leading_int(raw: Any, default: int) -> int:
    if isinstance(raw, int):
        return raw if raw > 0 else default
    m = re.search(r"\d+", str(raw or ""))
    if m:
        val = int(m.group(0))
        if val > 0:
            return val
    return default


def _is_seat_entry(item: Dict[str, Any]) -> Optional[bool]:
    """Return True if available, False if sold/occupied, None if empty aisle/non-seat."""
    raw_status = item.get("seatStatus")
    if raw_status is None:
        raw_status = item.get("status")
    if raw_status is None:
        raw_status = item.get("st")

    seat_no = str(item.get("seatNo") or item.get("seatId") or "").strip()
    col_id = str(item.get("columnId") or item.get("colId") or item.get("col") or "").strip()

    if isinstance(raw_status, bool):
        return raw_status
    if isinstance(raw_status, int):
        if raw_status == 0 and not seat_no and not col_id:
            return None
        if raw_status in AVAILABLE_INT_STATUSES:
            return True
        if raw_status in UNAVAILABLE_INT_STATUSES:
            return False
        if raw_status == 0 and (seat_no or col_id):
            # In some Maoyan variants status==0 means empty/aisle; check explicit flags.
            return None

    status_str = str(raw_status or "").strip().upper()
    if status_str in EMPTY_AISLE_STR_STATUSES:
        return None
    if status_str in AVAILABLE_STR_STATUSES:
        return True
    if status_str in SOLD_OR_UNAVAILABLE_STR_STATUSES:
        return False
    if status_str.isdigit():
        num = int(status_str)
        if num in AVAILABLE_INT_STATUSES:
            return True
        if num in UNAVAILABLE_INT_STATUSES:
            return False
        return None

    # Fallback: if there is a clear boolean availability marker
    if "available" in item:
        return bool(item["available"])
    return None


def _find_regions_or_rows(payload: Any) -> Tuple[List[Tuple[int, int, Dict[str, Any]]], List[Dict[str, Any]]]:
    """Locate either indexed rows (region_idx, row_idx, row_dict) or flat seat lists."""
    if not isinstance(payload, dict):
        return [], []

    # Direct known Maoyan shapes
    candidates: List[Any] = [payload]
    for key in ("seatData", "data", "result", "seat"):
        sub = payload.get(key)
        if isinstance(sub, dict):
            candidates.append(sub)
            if isinstance(sub.get("seat"), dict):
                candidates.append(sub["seat"])

    for cand in candidates:
        for reg_key in ("regions", "seatRegions"):
            regions = cand.get(reg_key)
            if isinstance(regions, list) and regions:
                rows: List[Tuple[int, int, Dict[str, Any]]] = []
                for reg_idx, reg in enumerate(regions):
                    if isinstance(reg, dict) and isinstance(reg.get("rows"), list):
                        for r_idx, r in enumerate(reg["rows"]):
                            if isinstance(r, dict):
                                rows.append((reg_idx, r_idx, r))
                if rows:
                    return rows, []
        if isinstance(cand.get("rows"), list) and cand["rows"]:
            first = cand["rows"][0]
            if isinstance(first, dict) and isinstance(first.get("seats"), list):
                return [
                    (0, r_idx, r)
                    for r_idx, r in enumerate(cand["rows"])
                    if isinstance(r, dict)
                ], []
        if isinstance(cand.get("seats"), list) and cand["seats"]:
            return [], cand["seats"]

    return [], []


def parse_seat_payload(seq_no: str, payload: Dict[str, Any]) -> SeatMap:
    """Parse Maoyan seat JSON payload into a normalized SeatMap."""
    rows, flat_seats = _find_regions_or_rows(payload)
    parsed_seats: List[Seat] = []
    max_row = 0
    max_col = 0

    if rows:
        active_row_idx = 0
        for reg_idx, grid_r_idx, row_obj in rows:
            raw_seats = row_obj.get("seats") or []
            row_id_raw = row_obj.get("rowId") or row_obj.get("rowNum") or row_obj.get("rowName") or ""
            row_parsed_any = False
            candidate_row_num = _extract_leading_int(row_id_raw, active_row_idx + 1)

            for raw_col_idx, item in enumerate(raw_seats):
                col_pos = raw_col_idx + 1
                if not isinstance(item, dict):
                    continue
                avail = _is_seat_entry(item)
                if avail is None:
                    continue
                if not row_parsed_any:
                    active_row_idx += 1
                    row_parsed_any = True
                row_num = _extract_leading_int(row_id_raw, active_row_idx)
                col_raw = item.get("columnId") or item.get("colId") or item.get("col") or col_pos
                col_num = _extract_leading_int(col_raw, col_pos)
                col_index = int(item.get("colIndex") or col_pos)
                seat_no = str(item.get("seatNo") or item.get("seatId") or f"{row_num}-{col_num}")
                row_label = str(row_id_raw).strip() or str(row_num)
                col_label = str(col_raw).strip() or str(col_num)
                parsed_seats.append(
                    Seat(
                        row_num=row_num,
                        row_label=row_label,
                        col_index=col_index,
                        col_label=col_label,
                        seat_no=seat_no,
                        available=avail,
                        seat_type=str(item.get("seatType") or item.get("type") or ""),
                        grid_region_idx=reg_idx,
                        grid_row_idx=grid_r_idx,
                        grid_col_idx=raw_col_idx,
                    )
                )
                max_row = max(max_row, row_num)
                max_col = max(max_col, col_index)
            if not row_parsed_any and str(row_id_raw).strip().isdigit():
                max_row = max(max_row, candidate_row_num)
    elif flat_seats:
        for idx, item in enumerate(flat_seats, start=1):
            if not isinstance(item, dict):
                continue
            avail = _is_seat_entry(item)
            if avail is None:
                continue
            row_raw = item.get("rowId") or item.get("row") or item.get("rowNum") or 1
            col_raw = item.get("columnId") or item.get("col") or item.get("colNum") or idx
            row_num = _extract_leading_int(row_raw, 1)
            col_index = _extract_leading_int(col_raw, idx)
            seat_no = str(item.get("seatNo") or item.get("seatId") or f"{row_num}-{col_index}")
            parsed_seats.append(
                Seat(
                    row_num=row_num,
                    row_label=str(row_raw).strip() or str(row_num),
                    col_index=col_index,
                    col_label=str(col_raw).strip() or str(col_index),
                    seat_no=seat_no,
                    available=avail,
                    seat_type=str(item.get("seatType") or item.get("type") or ""),
                )
            )
            max_row = max(max_row, row_num)
            max_col = max(max_col, col_index)

    return SeatMap(
        seq_no=str(seq_no),
        total_rows=max_row,
        total_cols=max_col,
        seats=parsed_seats,
    )


def _allowed_bounds(seat_map: SeatMap, rule: SeatRule) -> Tuple[int, int, int, int]:
    total_rows = max(1, seat_map.total_rows)
    total_cols = max(1, seat_map.total_cols)

    if rule.mode == "any":
        return 1, total_rows, 1, total_cols

    if rule.mode == "rows":
        min_r = max(1, rule.min_row if rule.min_row is not None else 1)
        max_r = min(total_rows, rule.max_row if rule.max_row is not None else total_rows)
        if min_r > max_r:
            min_r, max_r = max_r, min_r
        return min_r, max_r, 1, total_cols

    # "golden" (default) or "center_then_back" primary golden-center bounds
    r_low = max(1, math.ceil(total_rows * rule.row_ratio[0]))
    r_high = min(total_rows, math.floor(total_rows * rule.row_ratio[1]))
    if r_low > r_high:
        mid_r = max(1, round(total_rows * 0.60))
        r_low, r_high = max(1, mid_r - 1), min(total_rows, mid_r + 1)

    if rule.min_row is not None:
        r_low = max(1, rule.min_row)
        if rule.max_row is None:
            r_high = total_rows
    if rule.max_row is not None:
        r_high = min(total_rows, rule.max_row)
    if r_low > r_high:
        r_low, r_high = r_high, r_low

    c_low = max(1, math.ceil(total_cols * rule.col_ratio[0]))
    c_high = min(total_cols, math.floor(total_cols * rule.col_ratio[1]))
    if c_low > c_high:
        c_low, c_high = 1, total_cols

    return r_low, r_high, c_low, c_high


def _full_row_runs(seat_map: SeatMap) -> Dict[int, List[List[Seat]]]:
    """Group all available seats in each row into full contiguous runs (across entire hall)."""
    by_row: Dict[int, List[Seat]] = {}
    for s in seat_map.seats:
        if s.available:
            by_row.setdefault(s.row_num, []).append(s)

    row_runs: Dict[int, List[List[Seat]]] = {}
    for row_num, row_seats in by_row.items():
        row_seats.sort(key=lambda s: s.col_index)
        runs: List[List[Seat]] = []
        run: List[Seat] = []
        for s in row_seats:
            if not run or s.col_index == run[-1].col_index + 1:
                run.append(s)
            else:
                runs.append(run)
                run = [s]
        if run:
            runs.append(run)
        row_runs[row_num] = runs
    return row_runs


def _collect_blocks(
    seat_map: SeatMap,
    need: int,
    r_low: int,
    r_high: int,
    c_low: int,
    c_high: int,
    ideal_row: float,
    ideal_col: float,
) -> List[SeatBlock]:
    full_runs = _full_row_runs(seat_map)
    blocks: List[SeatBlock] = []

    for row_num, runs in full_runs.items():
        if not (r_low <= row_num <= r_high):
            continue
        for full_run in runs:
            if len(full_run) < need:
                continue
            for idx in range(0, len(full_run) - need + 1):
                window = full_run[idx : idx + need]
                if not all(c_low <= s.col_index <= c_high for s in window):
                    continue
                left_rem = idx
                right_rem = len(full_run) - (idx + need)
                leaves_orphan = (left_rem == 1) or (right_rem == 1)
                avg_row = sum(s.row_num for s in window) / need
                avg_col = sum(s.col_index for s in window) / need
                dist = math.hypot((avg_row - ideal_row) * 1.4, avg_col - ideal_col)
                blocks.append(
                    SeatBlock(
                        seats=window,
                        score=round(dist, 4),
                        leaves_orphan=leaves_orphan,
                    )
                )

    blocks.sort(
        key=lambda b: (
            b.leaves_orphan,
            b.score,
            b.seats[0].row_num,
            b.seats[0].col_index,
        )
    )
    return blocks


def find_matching_seats(seat_map: SeatMap, rule: SeatRule) -> SeatMatchResult:
    """Find contiguous seat blocks matching the rule, sorted best-center-first."""
    total_avail = seat_map.available_count
    if total_avail == 0 or seat_map.total_rows == 0:
        return SeatMatchResult(
            total_available=total_avail,
            total_rows=seat_map.total_rows,
            total_cols=seat_map.total_cols,
            blocks=[],
            signature="",
        )

    need = max(1, rule.seat_count)
    r_low, r_high, c_low, c_high = _allowed_bounds(seat_map, rule)
    ideal_row = min(float(r_high), max(float(r_low), seat_map.total_rows * 0.60))
    ideal_col = seat_map.total_cols * 0.50
    blocks = _collect_blocks(
        seat_map, need, r_low, r_high, c_low, c_high, ideal_row, ideal_col
    )

    if not blocks and rule.mode == "center_then_back":
        back_r_low = max(1, math.ceil(seat_map.total_rows * 0.55))
        back_r_high = seat_map.total_rows
        if rule.min_row is not None:
            back_r_low = max(back_r_low, rule.min_row)
        if rule.max_row is not None:
            back_r_high = min(back_r_high, rule.max_row)
        if back_r_low <= back_r_high:
            blocks = _collect_blocks(
                seat_map,
                need,
                back_r_low,
                back_r_high,
                1,
                seat_map.total_cols,
                min(float(back_r_high), max(float(back_r_low), seat_map.total_rows * 0.75)),
                ideal_col,
            )

    top_sig = "|".join(
        ",".join(s.seat_no for s in b.seats)
        for b in blocks[:3]
    )
    return SeatMatchResult(
        total_available=total_avail,
        total_rows=seat_map.total_rows,
        total_cols=seat_map.total_cols,
        blocks=blocks,
        signature=top_sig,
    )


def _slice_run(
    run: List[Seat],
    need: int,
    ideal_row: float,
    ideal_col: float,
) -> List[SeatBlock]:
    out: List[SeatBlock] = []
    for i in range(0, len(run) - need + 1):
        window = run[i : i + need]
        avg_row = sum(s.row_num for s in window) / need
        avg_col = sum(s.col_index for s in window) / need
        dist = math.hypot((avg_row - ideal_row) * 1.4, avg_col - ideal_col)
        out.append(SeatBlock(seats=window, score=round(dist, 4)))
    return out

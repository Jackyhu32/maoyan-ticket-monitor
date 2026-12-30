"""Unit tests for seat_analyzer."""

import unittest

from maoyan_monitor.config import SeatRule
from maoyan_monitor.seat_analyzer import find_matching_seats, parse_seat_payload


def _build_region_payload(total_rows: int = 10, total_cols: int = 10, sold=None, aisles=None):
    sold = set(sold or [])
    aisles = set(aisles or [])
    rows = []
    for r in range(1, total_rows + 1):
        seats = []
        for c in range(1, total_cols + 1):
            if (r, c) in aisles:
                seats.append({"rowId": str(r), "columnId": "", "seatNo": "", "seatStatus": "E"})
            elif (r, c) in sold:
                seats.append({"rowId": str(r), "columnId": str(c), "seatNo": f"{r}-{c}", "seatStatus": "LK"})
            else:
                seats.append({"rowId": str(r), "columnId": str(c), "seatNo": f"{r}-{c}", "seatStatus": "N"})
        rows.append({"rowId": str(r), "seats": seats})
    return {"seatData": {"seat": {"regions": [{"rows": rows}]}}}


class SeatAnalyzerTests(unittest.TestCase):
    def test_parse_string_and_int_statuses(self):
        payload = {
            "regions": [
                {
                    "rows": [
                        {
                            "rowId": "5排",
                            "seats": [
                                {"columnId": "1", "seatNo": "5-1", "seatStatus": 1},
                                {"columnId": "2", "seatNo": "5-2", "seatStatus": 2},
                                {"columnId": "3", "seatNo": "5-3", "seatStatus": "N"},
                                {"columnId": "4", "seatNo": "", "seatStatus": "E"},
                            ],
                        }
                    ]
                }
            ]
        }
        smap = parse_seat_payload("seq1", payload)
        self.assertEqual(smap.total_rows, 5)
        self.assertEqual(len(smap.seats), 3)
        self.assertEqual(smap.available_count, 2)

    def test_golden_zone_contiguous_two_seats_skips_sold_and_aisle(self):
        # 10x10 hall -> golden rows 4..7, cols 3..7
        # Put a sold seat in (6, 5) so (6,4)-(6,5) is broken, while (6,6)-(6,7) remains contiguous.
        # Put an aisle in (5, 5) so (5,4)-(5,6) is not contiguous!
        payload = _build_region_payload(
            10,
            10,
            sold={(6, 5)},
            aisles={(5, 5)},
        )
        smap = parse_seat_payload("seq2", payload)
        res = find_matching_seats(smap, SeatRule(mode="golden", seat_count=2))
        self.assertTrue(res.matched)
        # Ensure (5,4)+(5,6) across aisle is never paired
        labels = [b.label for b in res.blocks]
        self.assertNotIn("5排4座、5排6座", labels)
        self.assertNotIn("6排4座、6排5座", labels)
        # Row 6 col 6+7 should be valid and near center
        self.assertIn("6排6座、6排7座", labels)
        # Top choice should be near ideal row 6/7 center
        self.assertIn(res.blocks[0].seats[0].row_num, (6, 7))

    def test_small_hall_golden_clamping(self):
        payload = _build_region_payload(3, 4)
        smap = parse_seat_payload("seq3", payload)
        res = find_matching_seats(smap, SeatRule(mode="golden", seat_count=2))
        self.assertTrue(res.matched)
        self.assertEqual(res.blocks[0].seats[0].row_num, 2)

    def test_rows_mode_and_any_mode(self):
        # Make only row 2 cols 1..2 available
        sold = {(r, c) for r in range(1, 9) for c in range(1, 9)} - {(2, 1), (2, 2)}
        payload = _build_region_payload(8, 8, sold=sold)
        smap = parse_seat_payload("seq4", payload)

        golden_res = find_matching_seats(smap, SeatRule(mode="golden", seat_count=2))
        self.assertFalse(golden_res.matched)

        rows_res = find_matching_seats(smap, SeatRule(mode="rows", seat_count=2, min_row=1, max_row=3))
        self.assertTrue(rows_res.matched)
        self.assertEqual(rows_res.blocks[0].label, "2排1座、2排2座")

        any_res = find_matching_seats(smap, SeatRule(mode="any", seat_count=2))
        self.assertTrue(any_res.matched)
        self.assertEqual(any_res.total_available, 2)

    def test_center_then_back_prefers_golden_then_falls_back_to_back_rows(self):
        rule = SeatRule(mode="center_then_back", seat_count=2)

        # 1) Full hall -> prefers golden center (rows 4..7, cols 3..7)
        smap_full = parse_seat_payload("cb1", _build_region_payload(10, 10))
        res1 = find_matching_seats(smap_full, rule)
        self.assertTrue(res1.matched)
        self.assertEqual(res1.blocks[0].seats[0].row_num, 6)

        # 2) Golden center sold out, back row (9, 5..6) and front row (2, 5..6) open -> picks back row!
        all_coords = {(r, c) for r in range(1, 11) for c in range(1, 11)}
        sold_no_golden = all_coords - {(2, 5), (2, 6), (9, 5), (9, 6)}
        smap_back = parse_seat_payload("cb2", _build_region_payload(10, 10, sold=sold_no_golden))
        res2 = find_matching_seats(smap_back, rule)
        self.assertTrue(res2.matched)
        self.assertEqual(res2.blocks[0].label, "9排5座、9排6座")

        # 3) Only front rows open -> unmatched
        sold_only_front = all_coords - {(2, 5), (2, 6)}
        smap_front = parse_seat_payload("cb3", _build_region_payload(10, 10, sold=sold_only_front))
        res3 = find_matching_seats(smap_front, rule)
        self.assertFalse(res3.matched)

    def test_orphan_seat_avoidance_prefers_edges_of_four_seat_run(self):
        # 10x10 hall with ONLY row 6 cols 4..7 available (a 4-seat run)
        all_coords = {(r, c) for r in range(1, 11) for c in range(1, 11)}
        sold = all_coords - {(6, 4), (6, 5), (6, 6), (6, 7)}
        smap = parse_seat_payload("orph", _build_region_payload(10, 10, sold=sold))
        res = find_matching_seats(smap, SeatRule(mode="center_then_back", seat_count=2))
        self.assertTrue(res.matched)
        # Picking 5+6 leaves 4 and 7 as single orphan seats! Must prefer 4+5 or 6+7.
        self.assertFalse(res.blocks[0].leaves_orphan)
        self.assertIn(res.blocks[0].label, ("6排4座、6排5座", "6排6座、6排7座"))
        self.assertEqual(res.blocks[0].seats[0].grid_row_idx, 5)

    def test_min_row_enforced_in_center_then_back_and_covers_back_center_rows(self):
        # Match Dongguan IMAX GT dimensions: 13 rows x 40 cols
        rule = SeatRule(mode="center_then_back", seat_count=6, min_row=9)
        all_coords = {(r, c) for r in range(1, 14) for c in range(1, 41)}

        # 1) Rows 9..10 sold out, row 11 center open -> primary golden pass MUST cover row 11
        sold_1 = all_coords - {(11, c) for c in range(18, 24)}
        smap_1 = parse_seat_payload("dg1", _build_region_payload(13, 40, sold=sold_1))
        res_1 = find_matching_seats(smap_1, rule)
        self.assertTrue(res_1.matched)
        self.assertEqual(res_1.blocks[0].seats[0].row_num, 11)
        self.assertEqual(len(res_1.blocks[0].seats), 6)

        # 2) Rows 9..13 center sold out, row 8 center open and row 12 side open -> fallback MUST respect min_row=9
        sold_2 = all_coords - (
            {(8, c) for c in range(18, 24)} | {(12, c) for c in range(1, 7)}
        )
        smap_2 = parse_seat_payload("dg2", _build_region_payload(13, 40, sold=sold_2))
        res_2 = find_matching_seats(smap_2, rule)
        self.assertTrue(res_2.matched)
        self.assertEqual(res_2.blocks[0].seats[0].row_num, 12)
        self.assertGreaterEqual(res_2.blocks[0].seats[0].row_num, 9)

        # 3) Full hall -> matches row 9 dead-center 6 seats
        smap_3 = parse_seat_payload("dg3", _build_region_payload(13, 40))
        res_3 = find_matching_seats(smap_3, rule)
        self.assertTrue(res_3.matched)
        self.assertEqual(res_3.blocks[0].seats[0].row_num, 9)
        # Both 17..22 (avg 19.5) and 18..23 (avg 20.5) are equidistant from ideal_col=20.0; tie-breaker picks lower col
        self.assertEqual([s.col_index for s in res_3.blocks[0].seats], [17, 18, 19, 20, 21, 22])


if __name__ == "__main__":
    unittest.main()

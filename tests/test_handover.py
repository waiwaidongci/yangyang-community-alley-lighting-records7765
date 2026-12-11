"""核查交班卷：班登记去重、分格优化、窗口受理与迟到原单。"""
import itertools
import random
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import handover, workflow
from service.errors import ServiceError


class HandoverCase(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "handover.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def expect_error(self, action, body, status, code):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, body)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def seed(self, values, first=1):
        for offset, lamps in enumerate(values):
            self.call("record-shift-check", {"shift": first + offset, "lamps": lamps})


class PartitionTests(HandoverCase):
    def test_two_cell_partition_minimizes_total_then_widest(self):
        values = [3, 1, 4, 1, 5, 9, 2, 6]
        starts, cells, total, widest = handover.choose_partition(values, 2)
        # 切点在班 1 之后：第一格宽 0，第二格宽 8，总工 8，已是最小总工。
        self.assertEqual(starts, [0, 1])
        self.assertEqual(cells, [(3, 3), (1, 9)])
        self.assertEqual((total, widest), (8, 8))

    def test_tie_keeps_leftmost_cut(self):
        # 所有班同值时任何切法总工与最大余量都是 0，切点应尽量靠左。
        starts, cells, total, widest = handover.choose_partition([5] * 24, 2)
        self.assertEqual(starts, [0, 1])
        self.assertEqual((total, widest), (0, 0))
        starts3, _, _, _ = handover.choose_partition([5] * 24, 3)
        self.assertEqual(starts3, [0, 1, 2])

    def test_short_scroll_and_single_cell_paper(self):
        starts, cells, total, widest = handover.choose_partition([7], 1)
        self.assertEqual((starts, cells, total, widest), ([0], [(7, 7)], 0, 0))
        starts, cells, _, _ = handover.choose_partition([1, 5, 3], 3)
        self.assertEqual(cells, [(1, 1), (5, 5), (3, 3)])

    def test_cell_count_must_fit_shift_count(self):
        with self.assertRaises(ValueError):
            handover.choose_partition([1, 2], 3)

    def test_narrow_by_one_reports_minimum_additional_total(self):
        values = [3, 1, 4, 1, 5, 9, 2, 6]
        _, _, total, widest = handover.choose_partition(values, 2)
        extra = handover.minimum_extra_for_narrower(values, 2, total, widest)
        # 最大余量从 8 压到 7：需要把 9 与 1 分开，枚举各切格最小总工后比对。
        achievable = []
        for cut in range(1, len(values)):
            left = max(values[:cut]) - min(values[:cut])
            right = max(values[cut:]) - min(values[cut:])
            if max(left, right) <= widest - 1:
                achievable.append(left + right)
        self.assertEqual(extra, min(achievable) - total)

    def test_narrow_by_one_impossible_when_zero_width(self):
        values = [4, 4, 4]
        _, _, total, widest = handover.choose_partition(values, 2)
        self.assertEqual(widest, 0)
        self.assertIsNone(handover.minimum_extra_for_narrower(values, 2, total, widest))

    def test_narrow_by_one_impossible_when_cell_per_shift_forced(self):
        # 两班两格时每格宽 0，最大余量无法再减一根（已经是 0）。
        values = [2, 9]
        _, _, total, widest = handover.choose_partition(values, 2)
        self.assertIsNone(handover.minimum_extra_for_narrower(values, 2, total, widest))


class LedgerTests(HandoverCase):
    def test_repeated_same_shift_check_counts_once(self):
        first = self.call("record-shift-check", {"shift": 3, "lamps": 5})
        again = self.call("record-shift-check", {"shift": 3, "lamps": 5})
        self.assertTrue(first["changed"])
        self.assertEqual(again, {"shift": 3, "lamps": 5, "changed": False, "deduped": True})
        ledger = self.call("show-check-ledger", {})
        self.assertEqual(ledger["count"], 1)
        history = self.call("shift-check-history", {"shift": 3})
        self.assertEqual(len(history["entries"]), 1)
        self.assertEqual(history["current_lamps"], 5)

    def test_correction_is_attributed_to_named_shift(self):
        self.call("record-shift-check", {"shift": 3, "lamps": 5})
        self.call("record-shift-check", {"shift": 3, "lamps": 5})
        fixed = self.call("record-shift-correction", {"shift": 3, "lamps": 2})
        self.assertEqual(fixed["lamps"], 2)
        self.assertTrue(fixed["changed"])
        history = self.call("shift-check-history", {"shift": 3})
        self.assertEqual([entry["kind"] for entry in history["entries"]],
                         ["correction", "check"])
        self.assertEqual(history["entries"][0]["lamps"], 2)

    def test_singleton_error_shift_still_has_a_place_in_scroll(self):
        self.seed([4, 4, 4, 9, 4, 4])
        scroll = self.call("cut-handover-scroll", {"scroll": "roll-a"})
        covered = {shift for cell in scroll["cells"]
                   for shift in range(cell["first_shift"], cell["last_shift"] + 1)}
        self.assertEqual(covered, set(range(1, 7)))

    def test_gap_in_ledger_blocks_scroll(self):
        self.call("record-shift-check", {"shift": 1, "lamps": 3})
        self.call("record-shift-check", {"shift": 3, "lamps": 4})
        self.expect_error("cut-handover-scroll", {"scroll": "roll-a"}, 422, "ledger_gap")

    def test_empty_ledger_blocks_scroll(self):
        self.expect_error("cut-handover-scroll", {"scroll": "roll-a"}, 422, "ledger_empty")

    def test_scroll_with_custom_cell_count_on_short_paper(self):
        self.seed([2, 9, 3, 7])
        scroll = self.call("cut-handover-scroll", {"scroll": "short", "cells": 3})
        self.assertEqual(scroll["cell_count"], 3)
        self.assertEqual(scroll["shift_count"], 4)
        self.assertEqual([c["extra"] for c in scroll["cells"]],
                         [c["max_lamps"] - c["min_lamps"] for c in scroll["cells"]])

    def test_cells_parameter_cannot_exceed_shifts(self):
        self.seed([1, 2])
        self.expect_error("cut-handover-scroll", {"scroll": "bad", "cells": 3},
                          422, "cell_count_too_large")

    def test_scroll_id_is_unique_and_inactive_scroll_does_not_replace_active(self):
        self.seed([1, 2, 3])
        first = self.call("cut-handover-scroll", {"scroll": "roll-a"})
        second = self.call("cut-handover-scroll",
                           {"scroll": "roll-b", "activate": False})
        self.assertTrue(first["active"])
        self.assertFalse(second["active"])
        self.expect_error("cut-handover-scroll", {"scroll": "roll-a"}, 409, "scroll_exists")
        activated = self.call("activate-handover-scroll", {"scroll": "roll-b"})
        self.assertTrue(activated["active"])
        shown = self.call("show-handover-scroll", {})
        self.assertEqual(shown["scroll"], "roll-b")

    def test_narrow_by_one_impossible_is_spelled_out(self):
        self.seed([5, 5])
        scroll = self.call("cut-handover-scroll", {"scroll": "flat"})
        self.assertEqual(scroll["narrow_by_one"],
                         {"possible": False, "additional_total_extra": None})

    def test_cell_read_back_by_shift_number(self):
        self.seed([3, 1, 4, 1, 5, 9, 2, 6])
        self.call("cut-handover-scroll", {"scroll": "roll-a"})
        first = self.call("read-handover-cell", {"shift": 1})
        second = self.call("read-handover-cell", {"shift": 8})
        self.assertEqual((first["cell"], first["min_lamps"], first["max_lamps"]), (1, 3, 3))
        self.assertEqual((second["cell"], second["min_lamps"], second["max_lamps"]), (2, 1, 9))
        self.expect_error("read-handover-cell", {"shift": 99}, 404, "shift_outside_scroll")


class WindowTests(HandoverCase):
    def setUp(self):
        super().setUp()
        # 最优两格：班 1 单格 (3,3)，班 2-8 同格 (1,9)，总工 8、单格最大 8。
        self.seed([3, 1, 4, 1, 5, 9, 2, 6])
        self.scroll = self.call("cut-handover-scroll", {"scroll": "roll-a"})
        self.assertEqual([(c["first_shift"], c["last_shift"], c["min_lamps"], c["max_lamps"])
                          for c in self.scroll["cells"]],
                         [(1, 1, 3, 3), (2, 8, 1, 9)])
        self.assertEqual(self.scroll["narrow_by_one"],
                         {"possible": True, "additional_total_extra": 2})

    def test_whole_cell_above_threshold_dispatches(self):
        result = self.call("submit-lamp-request",
                           {"request": "req-1", "shift": 1, "threshold": 3})
        self.assertEqual(result["status"], "dispatched")
        self.assertEqual(result["decided_by"], "sheet")
        self.assertEqual(result["sheet_basis"]["cell"], 1)
        self.assertTrue(result["should_dispatch_now"])

    def test_whole_cell_below_threshold_closes(self):
        # 班 2 所在格 min=1,max=9；阈值 10 整格都没到。
        result = self.call("submit-lamp-request",
                           {"request": "req-2", "shift": 2, "threshold": 10})
        self.assertEqual(result["status"], "closed")
        self.assertFalse(result["should_dispatch_now"])

    def test_uncertain_request_waits_for_original_sheet(self):
        result = self.call("submit-lamp-request",
                           {"request": "req-3", "shift": 2, "threshold": 5})
        self.assertEqual(result["status"], "waiting")
        # 拿不准时不能给出勤准话，但窗口保留当时据哪一格受理的记录。
        self.assertFalse(result["should_dispatch_now"])
        self.assertEqual(result["sheet_basis"]["cell"], 2)
        self.assertEqual((result["sheet_basis"]["min_lamps"],
                          result["sheet_basis"]["max_lamps"]), (1, 9))

    def test_late_original_sheet_resolves_waiting_request(self):
        self.call("submit-lamp-request",
                  {"request": "req-3", "shift": 2, "threshold": 5})
        outcome = self.call("receive-original-sheet",
                            {"shift": 2, "lamps": 4})
        self.assertEqual(outcome["requests"][0]["status"], "closed")
        inspected = self.call("inspect-lamp-request", {"request": "req-3"})
        self.assertEqual(inspected["status"], "closed")
        self.assertEqual(inspected["decided_by"], "original")
        self.assertFalse(inspected["should_dispatch_now"])
        self.assertFalse(inspected["empty_run"])

    def test_original_sheet_overrules_sheet_dispatch_and_records_empty_run(self):
        # 班 1 的格 (3,3)，阈值 2 整格达线，先派人。
        request = self.call("submit-lamp-request",
                            {"request": "req-4", "shift": 1, "threshold": 2})
        self.assertEqual(request["status"], "dispatched")
        # 原单查明该班实数只有 1，没到起查根数：列入空跑，已出勤工时照记。
        self.call("receive-original-sheet", {"shift": 1, "lamps": 1})
        inspected = self.call("inspect-lamp-request", {"request": "req-4"})
        self.assertTrue(inspected["empty_run"])
        self.assertFalse(inspected["should_dispatch_now"])
        # 接班人仍能看到窗口当时据哪一格作了什么答复。
        self.assertEqual(inspected["decided_by"], "original")
        self.assertEqual(inspected["sheet_basis"],
                         {"scroll": "roll-a", "cell": 1, "min_lamps": 3, "max_lamps": 3})
        self.assertEqual(inspected["current_sheet_basis"]["scroll"], "roll-a")
        ledger = self.call("show-empty-runs", {})
        self.assertEqual([row["request"] for row in ledger["empty_runs"]], ["req-4"])
        self.assertEqual(ledger["empty_run_count"], 1)
        self.assertEqual(ledger["dispatched_hours"], 1)

    def test_dispatched_request_meeting_original_count_is_not_empty_run(self):
        self.call("submit-lamp-request",
                  {"request": "req-5", "shift": 1, "threshold": 2})
        self.call("receive-original-sheet", {"shift": 1, "lamps": 6})
        inspected = self.call("inspect-lamp-request", {"request": "req-5"})
        self.assertFalse(inspected["empty_run"])
        self.assertEqual(self.call("show-empty-runs", {})["empty_run_count"], 0)

    def test_original_value_available_before_request_takes_precedence(self):
        self.call("receive-original-sheet", {"shift": 4, "lamps": 0})
        result = self.call("submit-lamp-request",
                           {"request": "req-6", "shift": 4, "threshold": 1})
        self.assertEqual(result["decided_by"], "original")
        self.assertEqual(result["status"], "closed")
        self.assertIsNone(result["sheet_basis"])

    def test_inspect_shows_sheet_basis_and_current_duty(self):
        self.call("submit-lamp-request",
                  {"request": "req-7", "shift": 3, "threshold": 2})
        inspected = self.call("inspect-lamp-request", {"request": "req-7"})
        self.assertEqual(inspected["sheet_basis"]["scroll"], "roll-a")
        self.assertEqual(inspected["sheet_basis"]["cell"], 2)
        self.expect_error("inspect-lamp-request", {"request": "missing"}, 404, "request_unknown")

    def test_request_id_must_be_unique(self):
        payload = {"request": "dup", "shift": 1, "threshold": 1}
        self.call("submit-lamp-request", payload)
        self.expect_error("submit-lamp-request", payload, 409, "request_exists")

    def test_request_without_any_basis_is_rejected(self):
        fresh = Application(Path(self.db).with_name("blank.sqlite3"),
                            workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        with self.assertRaises(ServiceError) as caught:
            fresh.dispatch("submit-lamp-request",
                           {"request": "lonely", "shift": 1, "threshold": 1})
        self.assertEqual(caught.exception.code, "no_basis")


class BruteForcePartitionTests(unittest.TestCase):
    @staticmethod
    def brute_force(values, cell_count):
        n = len(values)
        best = None
        for cuts in itertools.combinations(range(1, n), cell_count - 1):
            bounds = (0,) + cuts + (n,)
            widths = [max(values[bounds[i]:bounds[i + 1]]) - min(values[bounds[i]:bounds[i + 1]])
                      for i in range(cell_count)]
            candidate = (sum(widths), max(widths), cuts)
            if best is None or candidate < best:
                best = candidate
        return best

    def test_dp_matches_enumeration_on_random_scrolls(self):
        rng = random.Random(20261211)
        for _ in range(300):
            n = rng.randint(1, 10)
            values = [rng.randint(0, 9) for _ in range(n)]
            cell_count = rng.randint(1, n)
            starts, cells, total, widest = handover.choose_partition(values, cell_count)
            expected_total, expected_max, expected_cuts = self.brute_force(values, cell_count)
            self.assertEqual(total, expected_total, values)
            self.assertEqual(widest, expected_max, values)
            self.assertEqual(tuple(starts[1:]), expected_cuts, values)
            # 每格回读的最小最大值与原始班数一致。
            bounds = starts + [n]
            for index in range(cell_count):
                segment = values[bounds[index]:bounds[index + 1]]
                self.assertEqual(cells[index], (min(segment), max(segment)))
            # 不存在“一头少备、另一头不多备”的替代分格（帕累托前沿）。
            for cuts in itertools.combinations(range(1, n), cell_count - 1):
                alt_bounds = (0,) + cuts + (n,)
                widths = [max(values[alt_bounds[i]:alt_bounds[i + 1]])
                          - min(values[alt_bounds[i]:alt_bounds[i + 1]])
                          for i in range(cell_count)]
                alt_total, alt_max = sum(widths), max(widths)
                self.assertFalse(
                    (alt_total < total and alt_max <= widest)
                    or (alt_max < widest and alt_total <= total),
                    (values, cuts, alt_total, alt_max, total, widest))

    def test_narrow_by_one_matches_enumeration(self):
        rng = random.Random(77)
        for _ in range(200):
            n = rng.randint(1, 9)
            values = [rng.randint(0, 9) for _ in range(n)]
            cell_count = rng.randint(1, n)
            _, _, total, widest = handover.choose_partition(values, cell_count)
            observed = handover.minimum_extra_for_narrower(values, cell_count, total, widest)
            feasible = []
            for cuts in itertools.combinations(range(1, n), cell_count - 1):
                bounds = (0,) + cuts + (n,)
                widths = [max(values[bounds[i]:bounds[i + 1]])
                          - min(values[bounds[i]:bounds[i + 1]])
                          for i in range(cell_count)]
                if max(widths) <= widest - 1:
                    feasible.append(sum(widths))
            if feasible:
                self.assertEqual(observed, min(feasible) - total)
            else:
                self.assertIsNone(observed)


class ConcurrencyTests(HandoverCase):
    def test_cutting_scroll_and_receiving_originals_never_interleave_partially(self):
        self.seed([(i * 3) % 7 for i in range(24)])

        def cut(_):
            return self.app.dispatch(
                "cut-handover-scroll",
                {"scroll": f"roll-{_}", "cells": 2, "activate": _ % 2 == 0})

        def original(index):
            shift = (index % 24) + 1
            return self.app.dispatch(
                "receive-original-sheet", {"shift": shift, "lamps": index % 5})

        with ThreadPoolExecutor(max_workers=8) as pool:
            scroll_futures = [pool.submit(cut, i) for i in range(6)]
            sheet_futures = [pool.submit(original, i) for i in range(24)]
            for future in scroll_futures + sheet_futures:
                future.result()  # 任一异常都会在此抛出。

        # 每张卷都基于提交时刻的台账完整算出，格宽与总工自洽。
        for index in range(6):
            summary = self.call("show-handover-scroll", {"scroll": f"roll-{index}"})
            self.assertEqual(sum(cell["extra"] for cell in summary["cells"]),
                             summary["total_extra"])
            self.assertEqual(max(cell["extra"] for cell in summary["cells"]),
                             summary["max_extra"])
        # 最终台账每班都有原单实数。
        ledger = self.call("show-check-ledger", {"limit": 100})
        self.assertEqual(ledger["count"], 24)

    def test_parallel_original_sheets_serialize_on_one_shift(self):
        self.seed([5] * 4)
        self.call("cut-handover-scroll", {"scroll": "roll-a"})
        for index in range(8):
            self.call("submit-lamp-request",
                      {"request": f"req-{index}", "shift": 2, "threshold": 4})
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(
                lambda value: self.app.dispatch(
                    "receive-original-sheet", {"shift": 2, "lamps": value}),
                range(8)))
        # 串行提交后台账只保留一个实数；所有申请都以该实数给出一致结论。
        current = self.call("shift-check-history", {"shift": 2, "limit": 1})
        final_lamps = current["current_lamps"]
        for index in range(8):
            inspected = self.call("inspect-lamp-request", {"request": f"req-{index}"})
            self.assertEqual(inspected["decided_by"], "original")
            self.assertEqual(inspected["should_dispatch_now"], final_lamps >= 4)
        ledger = self.call("show-empty-runs", {})
        if final_lamps < 4:
            self.assertEqual(ledger["empty_run_count"], 8)
        else:
            self.assertEqual(ledger["empty_run_count"], 0)


class PerformanceTests(HandoverCase):
    def test_cell_readback_p95_under_150_ms_over_100_opens(self):
        self.seed([(i * 7) % 11 for i in range(24)])
        self.call("cut-handover-scroll", {"scroll": "full-day"})
        latencies = []
        for round_no in range(100):
            started = time.perf_counter()
            self.call("read-handover-cell", {"shift": (round_no % 24) + 1})
            latencies.append((time.perf_counter() - started) * 1000)
        ordered = sorted(latencies)
        p95 = ordered[94]  # 第 95 次，即 95% 的开卷不超过该值。
        self.assertLess(p95, 150.0, f"p95 latency was {p95:.1f} ms")


if __name__ == "__main__":
    unittest.main()

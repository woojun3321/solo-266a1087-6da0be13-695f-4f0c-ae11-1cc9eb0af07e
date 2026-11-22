import unittest

from core import (compute_candidate_times, count_splits, first_split,
                  group_by_timestamp)


def Row(cross_ms):
    return {"cross_ms": cross_ms}


def analyze(times, start, laps, lo, hi, confirmed=None, sizes=None):
    """times 为去重时刻；sizes 为每个时刻组的读数条数（默认每组 1 条）。"""
    sizes = sizes or [1] * len(times)
    confirmed = confirmed or {}
    cands, ok = compute_candidate_times(times, start, laps, lo, hi, confirmed)
    count = (count_splits(cands, times, sizes, start, laps, lo, hi,
                          confirmed_laps=confirmed.keys(), cap=2)
             if ok else 0)
    return cands, ok, count


class GroupingTest(unittest.TestCase):
    def test_group_by_timestamp(self):
        rows = [Row(150), Row(150), Row(150), Row(300), Row(450)]
        times, groups = group_by_timestamp(rows)
        self.assertEqual(times, [150, 300, 450])
        self.assertEqual(groups, [[0, 1, 2], [3], [4]])


class CandidatesTest(unittest.TestCase):
    def test_unique_split(self):
        times = [150, 300, 450]
        cands, ok, count = analyze(times, 0, 3, 100, 200)
        self.assertTrue(ok)
        self.assertEqual(count, 1)
        self.assertEqual(cands[1], [0])
        self.assertEqual(cands[2], [1])
        self.assertEqual(cands[3], [2])
        self.assertEqual(first_split(cands, times, 0, 3, 100, 200), [0, 1, 2])

    def test_same_timestamp_group_shared_candidate(self):
        # 同一毫秒三条读数归为一个时刻组：时刻层面只有 1 个候选时刻
        times = [150, 300, 450]
        sizes = [3, 1, 1]
        cands, ok, count = analyze(times, 0, 3, 100, 200, sizes=sizes)
        self.assertTrue(ok)
        self.assertEqual(cands[1], [0])  # 时刻组只有一个，不再逐条重复
        self.assertEqual(count, 2)       # 组内 3 条任选 → 3 个分圈，cap 截断为 2

    def test_confirm_disambiguates_same_timestamp_group(self):
        # 确认组内一条读数后，该圈权重按 1 计 → 分圈唯一
        times = [150, 300, 450]
        sizes = [3, 1, 1]
        cands, ok, count = analyze(times, 0, 3, 100, 200,
                                   confirmed={1: 0}, sizes=sizes)
        self.assertTrue(ok)
        self.assertEqual(cands[1], [0])
        self.assertEqual(count, 1)

    def test_late_backup_reading_breaks_uniqueness(self):
        # 补报一条备用机读数 452（新时刻）后，第 3 圈出现两个候选时刻
        times = [150, 300, 450, 452]
        cands, ok, count = analyze(times, 0, 3, 100, 200)
        self.assertTrue(ok)
        self.assertEqual(cands[3], [2, 3])
        self.assertEqual(count, 2)

    def test_same_timestamp_backup_reading_breaks_uniqueness(self):
        # 备用机在同一毫秒补报：时刻序列仍唯一，但组内 2 条任选 → 分圈不唯一
        times = [150, 300, 450]
        sizes = [1, 1, 2]
        cands, ok, count = analyze(times, 0, 3, 100, 200, sizes=sizes)
        self.assertTrue(ok)
        self.assertEqual(cands[3], [2])
        self.assertEqual(count, 2)

    def test_window_boundaries_inclusive(self):
        times = [100, 300, 600]  # 圈时 100/200/300，范围 [100, 300]
        cands, ok, count = analyze(times, 0, 3, 100, 300)
        self.assertTrue(ok)
        self.assertEqual(count, 1)

    def test_too_fast_reading_not_candidate(self):
        times = [50, 150, 300, 450]  # 50 距起跑 < 最短圈时
        cands, ok, count = analyze(times, 0, 3, 100, 200)
        self.assertTrue(ok)
        self.assertNotIn(0, cands[1])
        self.assertEqual(count, 1)

    def test_first_lap_from_start(self):
        # 第 1 圈从起跑时刻算：起跑 1000，读数 1150 → 圈时 150
        times = [1150, 1300, 1450]
        cands, ok, count = analyze(times, 1000, 3, 100, 200)
        self.assertTrue(ok)
        self.assertEqual(count, 1)

    def test_no_split_when_gap_too_big(self):
        times = [150, 450]  # 150→450 = 300 > 200，且时刻不足以覆盖 3 圈
        cands, ok, count = analyze(times, 0, 3, 100, 200)
        self.assertFalse(ok)
        self.assertEqual(count, 0)

    def test_confirmed_inconsistent_gives_no_split(self):
        times = [150, 300, 450]
        # 把 450 确认到第 1 圈：450-0=450 超出范围
        cands, ok, count = analyze(times, 0, 3, 100, 200, confirmed={1: 2})
        self.assertFalse(ok)
        self.assertEqual(count, 0)
        self.assertEqual(cands[1], [])

    def test_confirmed_reading_propagates_constraints(self):
        # 确认第 2 圈的时刻 300 后，第 1、3 圈候选随之收窄
        times = [148, 150, 300, 450, 452]
        cands, ok, count = analyze(times, 0, 3, 100, 200, confirmed={2: 2})
        self.assertTrue(ok)
        self.assertEqual(cands[2], [2])
        self.assertEqual(cands[1], [0, 1])  # 148/150 都能接上 300
        self.assertEqual(cands[3], [3, 4])  # 450/452 都能接上 300
        self.assertEqual(count, 2)

    def test_multiplicity_product_counts_distinct_splits(self):
        # 两个时刻组各含 2 条读数：时刻序列唯一，但分圈数 = 2×2 = 4
        times = [150, 300, 450]
        sizes = [2, 2, 1]
        cands, ok = compute_candidate_times(times, 0, 3, 100, 200)
        count = count_splits(cands, times, sizes, 0, 3, 100, 200, cap=10)
        self.assertEqual(count, 4)
        # 确认第 1 圈后只剩第 2 圈组内 2 种选择
        count_conf = count_splits(cands, times, sizes, 0, 3, 100, 200,
                                  confirmed_laps={1}, cap=10)
        self.assertEqual(count_conf, 2)


if __name__ == "__main__":
    unittest.main()

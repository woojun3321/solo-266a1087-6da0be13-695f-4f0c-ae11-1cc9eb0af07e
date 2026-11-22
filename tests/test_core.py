import unittest

from core import compute_candidates, count_splits, first_split


def analyze(times, start, laps, lo, hi, confirmed=None):
    cands, ok = compute_candidates(times, start, laps, lo, hi, confirmed or {})
    count = count_splits(cands, times, start, laps, lo, hi, cap=2) if ok else 0
    return cands, ok, count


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

    def test_repeated_reads_make_ambiguous(self):
        # 同一枚芯片被连读三次：148/150/152
        times = [148, 150, 152, 300, 450]
        cands, ok, count = analyze(times, 0, 3, 100, 200)
        self.assertTrue(ok)
        self.assertEqual(cands[1], [0, 1, 2])
        self.assertEqual(count, 2)  # cap=2，表示 ≥2

    def test_confirm_disambiguates(self):
        times = [148, 150, 152, 300, 450]
        cands, ok, count = analyze(times, 0, 3, 100, 200, {1: 1})
        self.assertTrue(ok)
        self.assertEqual(cands[1], [1])
        self.assertEqual(count, 1)

    def test_late_backup_reading_breaks_uniqueness(self):
        # 补报一条备用机读数 452 后，第 3 圈出现两个候选
        times = [150, 300, 450, 452]
        cands, ok, count = analyze(times, 0, 3, 100, 200)
        self.assertTrue(ok)
        self.assertEqual(cands[3], [2, 3])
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
        times = [150, 450]  # 150→450 = 300 > 200，且读数不足以覆盖 3 圈
        cands, ok, count = analyze(times, 0, 3, 100, 200)
        self.assertFalse(ok)
        self.assertEqual(count, 0)

    def test_confirmed_inconsistent_gives_no_split(self):
        times = [150, 300, 450]
        # 把 450 确认到第 1 圈：450-0=450 超出范围
        cands, ok, count = analyze(times, 0, 3, 100, 200, {1: 2})
        self.assertFalse(ok)
        self.assertEqual(count, 0)
        self.assertEqual(cands[1], [])

    def test_confirmed_reading_propagates_constraints(self):
        # 确认第 2 圈后，第 1、3 圈候选随之收窄
        times = [148, 150, 300, 450, 452]
        cands, ok, count = analyze(times, 0, 3, 100, 200, {2: 2})
        self.assertTrue(ok)
        self.assertEqual(cands[2], [2])
        self.assertEqual(cands[1], [0, 1])  # 148/150 都能接上 300
        self.assertEqual(cands[3], [3, 4])  # 450/452 都能接上 300
        self.assertEqual(count, 2)

    def test_same_timestamp_reads(self):
        # 两台设备同一时刻各报一条：两条都是候选
        times = [150, 150, 300, 450]
        cands, ok, count = analyze(times, 0, 3, 100, 200)
        self.assertTrue(ok)
        self.assertEqual(cands[1], [0, 1])
        self.assertEqual(count, 2)


if __name__ == "__main__":
    unittest.main()

"""分圈核心计算。

给定某参赛号的全部过线读数（时刻升序）、起跑时刻、圈数与有效圈时范围，
计算每一圈"能组成完整分圈"的候选读数，以及完整分圈的数量（0 / 1 / ≥2）。

规则：
- 每圈取一条读数；
- 第 1 圈圈时 = 读数时刻 - 起跑时刻，其余圈 = 本圈读数时刻 - 上圈读数时刻；
- 圈时须落在 [min_lap_ms, max_lap_ms]（闭区间）；
- 已确认的圈次必须使用已确认的读数。
"""

from bisect import bisect_left, bisect_right


def _prev_windows(times, min_lap, max_lap):
    """对每个读数下标 r，给出可作为其"上一圈边界"的读数下标闭区间 [lo, hi]。"""
    los, his = [], []
    for t in times:
        los.append(bisect_left(times, t - max_lap))
        his.append(bisect_right(times, t - min_lap) - 1)
    return los, his


def compute_candidates(times, start_ms, lap_count, min_lap, max_lap, confirmed_idx=None):
    """计算每圈候选读数。

    times:         该参赛号全部读数的过线时刻（UTC 毫秒，升序）
    start_ms:      起跑时刻（UTC 毫秒）
    confirmed_idx: {圈次: 读数下标}，已确认的圈次
    返回 (candidates, splits_exist)：
      candidates:   {圈次(1..lap_count): [读数下标, ...]}，按时刻升序；
                    候选 = 能出现在某个"与已确认一致"的完整分圈里的读数
      splits_exist: 是否存在至少一个完整分圈
    """
    confirmed_idx = confirmed_idx or {}
    n = len(times)
    los, his = _prev_windows(times, min_lap, max_lap)
    start_ok = [(t - max_lap) <= start_ms <= (t - min_lap) for t in times]

    def allowed(lap):
        c = confirmed_idx.get(lap)
        return (c,) if c is not None else range(n)

    # 前向可达：forward[lap] = 第 lap 圈结束时可处的读数下标集合（-1 表示起跑线）
    forward = [set() for _ in range(lap_count + 1)]
    forward[0] = {-1}
    for lap in range(1, lap_count + 1):
        prev = forward[lap - 1]
        if not prev:
            continue
        prev_idx = prev - {-1}
        has_start = -1 in prev
        cur = set()
        for r in allowed(lap):
            if has_start and start_ok[r]:
                cur.add(r)
                continue
            lo, hi = los[r], his[r]
            if lo <= hi and any(p in prev_idx for p in range(lo, hi + 1)):
                cur.add(r)
        forward[lap] = cur

    # 后向可达：backward[lap] = 从第 lap 圈的该读数出发能跑完全程的读数下标集合
    backward = [set() for _ in range(lap_count + 1)]
    backward[lap_count] = set(allowed(lap_count))
    for lap in range(lap_count - 1, 0, -1):
        nxt = backward[lap + 1]
        if not nxt:
            continue
        cur = set()
        for r in allowed(lap):
            if any(los[q] <= r <= his[q] for q in nxt):
                cur.add(r)
        backward[lap] = cur

    # 起跑线能接上第 1 圈的某个后向可达读数，即存在完整分圈
    splits_exist = any(start_ok[q] for q in backward[1])
    candidates = {
        lap: sorted(forward[lap] & backward[lap], key=lambda r: (times[r], r))
        for lap in range(1, lap_count + 1)
    }
    return candidates, splits_exist


def count_splits(candidates, times, start_ms, lap_count, min_lap, max_lap, cap=2):
    """完整分圈数量，数到 cap 即停（用于区分 0 / 1 / ≥2）。

    候选集是精确的（每个候选都至少在一条完整分圈上），因此 DFS 不会走进死胡同，
    计数到 cap 为止是高效的。
    """
    count = 0
    per_lap = [candidates.get(lap, []) for lap in range(1, lap_count + 1)]

    def dfs(lap, prev_time):
        nonlocal count
        if count >= cap:
            return
        if lap > lap_count:
            count += 1
            return
        for r in per_lap[lap - 1]:
            t = times[r]
            if prev_time + min_lap <= t <= prev_time + max_lap:
                dfs(lap + 1, t)

    dfs(1, start_ms)
    return count


def first_split(candidates, times, start_ms, lap_count, min_lap, max_lap):
    """返回第一个完整分圈（读数下标列表），无则 None。"""
    per_lap = [candidates.get(lap, []) for lap in range(1, lap_count + 1)]
    chosen = []

    def dfs(lap, prev_time):
        if lap > lap_count:
            return True
        for r in per_lap[lap - 1]:
            t = times[r]
            if prev_time + min_lap <= t <= prev_time + max_lap:
                chosen.append(r)
                if dfs(lap + 1, t):
                    return True
                chosen.pop()
        return False

    return list(chosen) if dfs(1, start_ms) else None

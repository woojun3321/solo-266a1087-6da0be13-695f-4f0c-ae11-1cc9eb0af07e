"""分圈核心计算（按过线时刻归组）。

计时毯在同一毫秒可能上报多条读数（芯片连读、备用机补报）。同一过线时刻的
所有读数对判圈而言等价：圈时只取决于时刻。因此本模块先把读数按时刻归组，
所有判圈、确认校验、下载判定都在"时刻组"上进行，同一圈内同一时刻的读数
共用同一份候选计算，不再逐条重复处理。

规则：
- 每圈取一个时刻组（组内任选一条读数）；
- 第 1 圈圈时 = 时刻 - 起跑时刻，其余圈 = 本圈时刻 - 上圈时刻；
- 圈时须落在 [min_lap_ms, max_lap_ms]（闭区间）；
- 已确认的圈次固定使用已确认读数所在的时刻组（该圈只采用该读数）。

同刻不同读数号可任选时算作不同分圈：一个时刻组含 k 条可选读数时，经过
该组的分圈按 k 倍计数。
"""

from bisect import bisect_left, bisect_right


def group_by_timestamp(rows):
    """把读数行按 cross_ms 归组。

    rows: 含 cross_ms 的行（按 cross_ms、id 升序）。
    返回 (times, groups)：
      times:  去重后的时刻升序列表
      groups: 与 times 对齐，每组是原始行的下标列表（按 id 升序）
    """
    times, groups = [], []
    for i, r in enumerate(rows):
        t = r["cross_ms"]
        if times and times[-1] == t:
            groups[-1].append(i)
        else:
            times.append(t)
            groups.append([i])
    return times, groups


def _prev_windows(times, min_lap, max_lap):
    """对每个时刻下标 r，给出可作为其"上一圈边界"的时刻下标闭区间 [lo, hi]。"""
    los, his = [], []
    for t in times:
        los.append(bisect_left(times, t - max_lap))
        his.append(bisect_right(times, t - min_lap) - 1)
    return los, his


def compute_candidate_times(times, start_ms, lap_count, min_lap, max_lap,
                            confirmed_tidx=None):
    """按时刻归组计算每圈候选时刻。

    times:          去重后的过线时刻（UTC 毫秒，升序）
    start_ms:       起跑时刻（UTC 毫秒）
    confirmed_tidx: {圈次: 时刻下标}，已确认的圈次（读数所在时刻）
    返回 (candidates, splits_exist)：
      candidates:   {圈次(1..lap_count): [时刻下标, ...]}，时刻升序；
                    候选 = 能出现在某个"与已确认一致"的完整分圈里的时刻组
      splits_exist: 是否存在至少一个完整分圈（时刻序列）
    """
    confirmed_tidx = confirmed_tidx or {}
    n = len(times)
    los, his = _prev_windows(times, min_lap, max_lap)
    start_ok = [(t - max_lap) <= start_ms <= (t - min_lap) for t in times]

    def allowed(lap):
        c = confirmed_tidx.get(lap)
        return (c,) if c is not None else range(n)

    # 前向可达：forward[lap] = 第 lap 圈结束时可处的时刻下标集合（-1 表示起跑线）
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

    # 后向可达：backward[lap] = 从第 lap 圈的该时刻出发能跑完全程的时刻下标集合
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

    # 起跑线能接上第 1 圈的某个后向可达时刻，即存在完整分圈
    splits_exist = any(start_ok[q] for q in backward[1])
    candidates = {
        lap: sorted(forward[lap] & backward[lap])
        for lap in range(1, lap_count + 1)
    }
    return candidates, splits_exist


def count_splits(candidate_tidx, times, group_sizes, start_ms, lap_count,
                 min_lap, max_lap, confirmed_laps=(), cap=2):
    """完整分圈数量（同刻不同读数号任选算作不同分圈），数到 cap 即停。

    candidate_tidx: {圈次: [时刻下标]}，候选时刻组
    group_sizes:    每个时刻组可任选的读数条数（已确认圈的组按 1 条计）
    confirmed_laps: 已确认圈次集合，这些圈的权重恒为 1
    一个时刻序列对应的分圈数 = 各圈所选时刻组可选读数数之积；
    返回值用于区分 0 / 1 / ≥2。
    """
    total = 0
    confirmed_laps = set(confirmed_laps)
    per_lap = [candidate_tidx.get(lap, []) for lap in range(1, lap_count + 1)]

    def dfs(lap, prev_time, ways):
        nonlocal total
        if total >= cap:
            return
        if lap > lap_count:
            total = min(cap, total + ways)
            return
        for r in per_lap[lap - 1]:
            t = times[r]
            if prev_time + min_lap <= t <= prev_time + max_lap:
                mult = 1 if lap in confirmed_laps else group_sizes[r]
                dfs(lap + 1, t, ways * mult)
                if total >= cap:
                    return

    dfs(1, start_ms, 1)
    return total


def first_split(candidate_tidx, times, start_ms, lap_count, min_lap, max_lap):
    """返回第一个完整分圈的时刻下标列表（时刻序列），无则 None。"""
    per_lap = [candidate_tidx.get(lap, []) for lap in range(1, lap_count + 1)]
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

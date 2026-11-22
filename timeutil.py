"""时刻与时长的解析、格式化。时刻一律用 UTC 毫秒整数存储。"""

import re
from datetime import datetime, timezone

_INT_RE = re.compile(r"-?\d+")
_DURATION_RE = re.compile(r"^(?:(\d+):)?([0-5]?\d):([0-5]?\d)(?:\.(\d{1,3}))?$")


def parse_time_ms(s):
    """解析时刻：UTC 毫秒整数，或 ISO 8601（无时区时按 UTC）。返回毫秒整数。"""
    s = (s or "").strip()
    if _INT_RE.fullmatch(s):
        return int(s)
    iso = s
    if iso.endswith(("Z", "z")):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        raise ValueError(f"无法解析时刻：{s!r}（应为 UTC 毫秒或 ISO 8601）")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def parse_duration_ms(s):
    """解析时长：毫秒整数，或 "分:秒[.毫秒]" / "时:分:秒[.毫秒]"。返回毫秒整数。"""
    s = (s or "").strip()
    if _INT_RE.fullmatch(s):
        return int(s)
    m = _DURATION_RE.match(s)
    if not m:
        raise ValueError(f"无法解析时长：{s!r}（应为毫秒或 分:秒.毫秒）")
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    frac = (m.group(4) or "").ljust(3, "0")
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + (int(frac) if frac else 0)


def fmt_ts(ms):
    """毫秒时刻 → '2026-11-22 08:30:00.123 UTC'。"""
    ms = int(ms)
    dt = datetime.fromtimestamp(ms // 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S") + f".{ms % 1000:03d} UTC"


def fmt_dur(ms):
    """毫秒时长 → '1:23.456' 或 '1:02:03.456'。"""
    ms = int(ms)
    sign = "-" if ms < 0 else ""
    ms = abs(ms)
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    if hours:
        return f"{sign}{hours}:{minutes:02d}:{seconds:02d}.{millis:03d}"
    return f"{sign}{minutes}:{seconds:02d}.{millis:03d}"

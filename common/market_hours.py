"""美股交易时段判断（America/New_York，zoneinfo 自动处理夏令时/冬令时）。"""
from __future__ import annotations

from datetime import date, datetime, time as dtime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SESSIONS = {
    "regular": (dtime(9, 30), dtime(16, 0)),     # 常规交易时段
    "extended": (dtime(4, 0), dtime(20, 0)),     # 含盘前盘后
}


def us_market_status(now_utc: datetime | None, session: str = "regular", holidays: list | None = None,
                     skip_holidays: bool = True) -> tuple[bool, str]:
    """返回 (是否在交易时段, 说明)。"""
    now_utc = now_utc or datetime.now(timezone.utc)
    et = now_utc.astimezone(ET)
    tag = f"美东 {et:%Y-%m-%d %H:%M} {'夏令时' if et.dst() else '冬令时'}"
    if et.weekday() >= 5:
        return False, f"{tag}，周末休市"
    if skip_holidays and holidays:
        hs = {date.fromisoformat(str(h)) for h in holidays}
        if et.date() in hs:
            return False, f"{tag}，NYSE 节假日休市"
    start, end = SESSIONS[session]
    if start <= et.time() < end:
        return True, f"{tag}，{session} 时段内"
    return False, f"{tag}，不在 {session} 时段（{start:%H:%M}-{end:%H:%M}）"

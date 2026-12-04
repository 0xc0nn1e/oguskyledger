from datetime import date, datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))


def jst_day_utc_bounds(day_str):
    """將日本日期轉成 seen_at 用嘅 UTC 半開區間。"""
    start = datetime.combine(date.fromisoformat(day_str), datetime.min.time(), tzinfo=JST)
    start = start.astimezone(timezone.utc)
    return start.isoformat(), (start + timedelta(days=1)).isoformat()

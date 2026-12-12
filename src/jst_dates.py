from datetime import date, datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))


def jst_day_utc_bounds(day_str):
    """將日本日期轉成 seen_at 用嘅 UTC 半開區間。

    帶 6 位微秒：seen_at 係 utf8mb4_unicode_ci 字串，冇微秒嘅界線會令每日第一秒嘅 row
    判落前一日（原因睇 raw_archive.iso_bound()）。
    """
    start = datetime.combine(date.fromisoformat(day_str), datetime.min.time(), tzinfo=JST)
    start = start.astimezone(timezone.utc)
    end = start + timedelta(days=1)
    return start.isoformat(timespec='microseconds'), end.isoformat(timespec='microseconds')

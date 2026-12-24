"""班期季同日本公眾假期。全部由日期計，唔寫死任何年份。"""

from datetime import date, timedelta

_HOLIDAYS = {}      # 年 → holidays.Japan（按年 lazy 建）


def _last_sunday(year, month):
    """嗰個月最後一個星期日（month 唔可以係 12）。"""
    last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() + 1) % 7)


def season_start(day):
    """`day` 所屬 IATA 班期季嘅第一日：夏季由三月最後一個星期日起，冬季由十月最後一個星期日起。"""
    summer, winter = _last_sunday(day.year, 3), _last_sunday(day.year, 10)
    if day >= winter:
        return winter
    if day >= summer:
        return summer
    return _last_sunday(day.year - 1, 10)


def is_holiday(day):
    """係咪日本公眾假期。冇裝 `holidays` package（production 嘅 .venv 冇）就回 None：當唔知。"""
    try:
        import holidays
    except ImportError:
        return None
    if day.year not in _HOLIDAYS:
        _HOLIDAYS[day.year] = holidays.Japan(years=day.year)
    return day in _HOLIDAYS[day.year]

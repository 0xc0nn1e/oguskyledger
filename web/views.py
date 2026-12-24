"""web app views — HTML page render only。JSON 走 api/ app。

每個 page extend PlaneHistoryBaseMixin 注入 base.html JS 需要嘅 t_dict_json + lang_code。
今輪 task #19 第一輪：所有 page 都 stub TemplateView，extend base shell，純 placeholder。
詳細內容（recent contacts table / stats panels / live map / coverage radar / aircraft detail / 等）
下輪 task #19 fill：每個 page 一個 sprint，順手抽 page-specific CSS / JS 去 static/。

aircraft 用 DetailView（DRF style），其他純 TemplateView。
"""

import json
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import connection
from django.http import Http404
from django.shortcuts import redirect
from django.views.generic import TemplateView

from notifications.models import PushLog, PushRule
from tracking.services import year_review

from ._legacy_strings import STRINGS
from .models import SiteConfig

_JST = timezone(timedelta(hours=9))


def _fmt_jst(ts):
    """UTC ISO string → 'MM-DD HH:MM:SS'（JST）for push-log 顯示。"""
    try:
        return datetime.fromisoformat(ts).astimezone(_JST).strftime('%m-%d %H:%M:%S')
    except (ValueError, TypeError):
        return ts or '—'


def _receiver_latlon(request):
    """接收機（即係屋企）座標 —— **淨係畀已登入嘅 user**。

    `/map` 同 `/aircraft/<hex>/` 兩個都係公開頁，未登入嘅訪客個 HTML 唔應該
    出現屋企位置。config 入面個座標實測係 ±56m 精度，落到棟樓級別，
    唔係註解一路寫嘅「街區級」，所以唔可以就咁擺出去。
    未登入 / 冇設定就回 None，前端自己 fallback（例如 fitBounds）。
    """
    if not request.user.is_authenticated:
        return None
    rx = settings.PLANE_HISTORY.get('receiver') or {}
    lat, lon = rx.get('lat'), rx.get('lon')
    if lat is None or lon is None:
        return None
    return [lat, lon]


class PlaneHistoryBaseMixin:
    """所有 page view 行呢個 mixin 攞 nav strings + lang，注入畀 base.html inline JS。

    過渡期：由 `_legacy_strings.STRINGS`（舊 web_app.py copy 過嚟）載入。
    Task #22 換 Django gettext 之後可以剝走 mixin 同 `_legacy_strings.py`。
    """

    def get_lang(self):
        # 同 context processor 共用一條判定鏈，普通 page 同 auth page 永遠一致
        from .context_processors import resolve_lang
        return resolve_lang(self.request)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        lang = self.get_lang()
        ctx['lang_code'] = lang
        ctx['t_dict_json'] = json.dumps(STRINGS[lang], ensure_ascii=False)
        ctx['page_size'] = SiteConfig.load().page_size  # server 分頁每頁數（admin 可改）
        return ctx


class HomeView(PlaneHistoryBaseMixin, TemplateView):
    template_name = 'web/home.html'


class StatsView(PlaneHistoryBaseMixin, TemplateView):
    template_name = 'web/stats.html'


class YearReviewView(PlaneHistoryBaseMixin, TemplateView):
    """年度回顧 —— 純 client-side render：JS fetch `/api/year/<年>`（每日預先計好嘅 JSON）。

    `/year/` 冇講邊年：跳去最新一個夠資料嘅年（302，因為每年會變）；一年都未計好就照出頁，
    頁面顯示「未計好」。
    """
    template_name = 'web/year.html'

    def get(self, request, *args, year=None, **kwargs):
        years = year_review.available_years()
        if year is None and years:
            return redirect('year-review', year=year_review.default_year(self._days(years)))
        if year is not None and year not in years:
            raise Http404('year review not available')
        return super().get(request, *args, year=year, years=years, **kwargs)

    @staticmethod
    def _days(years):
        days = {}
        for year in years:
            try:
                days[year] = year_review.load_snapshot(year)['period']['days']
            except (year_review.SnapshotUnavailable, KeyError, TypeError):
                days[year] = 0      # 舊版本嘅檔：照列出嚟，但唔會揀做預設
        return days

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['year'] = kwargs.get('year')
        ctx['years_json'] = json.dumps(kwargs.get('years') or [])
        ctx['T'] = STRINGS[ctx['lang_code']]
        return ctx


class DetailsView(PlaneHistoryBaseMixin, TemplateView):
    template_name = 'web/details.html'


class MapView(PlaneHistoryBaseMixin, TemplateView):
    template_name = 'web/map.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # 屋企 marker：登入後先送座標出去，未登入個 HTML 完全冇呢個 key
        home = _receiver_latlon(self.request)
        if home:
            ctx['rx_home_json'] = json.dumps(home)
        return ctx


class AircraftDetailView(PlaneHistoryBaseMixin, TemplateView):
    """單機歷史 page — 純 client-side render。

    舊 URL `/aircraft?icao=<hex>` redirect 入 `/aircraft/<hex>/`（web/urls.py legacy）。
    本身唔做 DB query；JS 由 location.pathname 攞 ICAO，fetch `/api/aircraft` + `/api/aircraft/track`。
    """
    template_name = 'web/aircraft.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['icao'] = self.kwargs.get('icao', '').lower()
        # 路線地圖以接收機做中心。呢個座標實測 ±56m（棟樓級），而本頁係公開頁，
        # 所以同 /map 一樣閘住 —— 登入先送。未登入就冇 RX_CENTER，
        # JS 會自己 fallback fitBounds，功能唔會壞。
        home = _receiver_latlon(self.request)
        if home:
            ctx['rx_center_json'] = json.dumps(home)
        return ctx


class AboutView(PlaneHistoryBaseMixin, TemplateView):
    template_name = 'web/about.html'


class DashboardView(LoginRequiredMixin, PlaneHistoryBaseMixin, TemplateView):
    """Owner 系統儀表板 — login 後先睇到（未登入彈去 /accounts/login/）。

    本身唔做 query；JS poll `/api/dashboard`（30 秒）攞 launchd / feed / DB / chrome /
    log 狀態。資料層喺 tracking.services.queries.query_dashboard。
    """
    template_name = 'web/dashboard.html'


class PushLogView(LoginRequiredMixin, PlaneHistoryBaseMixin, TemplateView):
    """Push 通知記錄 — login 後先睇到。列最近 200 筆（最新喺上），畀人 debug
    「到底有冇 push 到」。資料寫入喺 src/ingest.py / browser_bulk_backfill.py
    嘅 push hook（src/push_rules.py log_push）。"""
    template_name = 'web/push_log.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['rows'] = [{
            't': _fmt_jst(r.pushed_at), 'label': r.label, 'callsign': r.callsign,
            'reg': r.registration, 'route': r.route, 'ok': r.ok, 'status': r.http_status,
        } for r in PushLog.objects.order_by('-id')[:200]]
        ctx['T'] = STRINGS[self.get_lang()]
        return ctx


class WatchlistView(LoginRequiredMixin, PlaneHistoryBaseMixin, TemplateView):
    """我 watch 緊嘅機 — login 後先睇到。watch = 一條 match_type=icao 嘅 push rule
    （aircraft 頁個 ⭐ 掣加），呢度 list 晒 + 每架最近一筆 pass 狀態。"""
    template_name = 'web/watchlist.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        rows = []
        with connection.cursor() as cur:
            for rule in PushRule.objects.filter(match_type='icao', enabled=True).order_by('id'):
                for icao_u in rule.prefix_list():
                    icao = icao_u.lower()
                    cur.execute('SELECT registration, operator FROM aircraft_registry_cache WHERE icao = %s', [icao])
                    reg_row = cur.fetchone()
                    cur.execute(
                        'SELECT last_seen, flight, from_airport, to_airport FROM aircraft_passes '
                        'WHERE icao = %s ORDER BY last_seen DESC LIMIT 1', [icao])
                    p = cur.fetchone()
                    route = f'{p[2]} › {p[3]}' if p and p[2] and p[3] else None
                    rows.append({
                        'icao': icao,
                        'reg': (reg_row[0] if reg_row else None) or None,
                        'operator': (reg_row[1] if reg_row else None) or None,
                        'last_pass': _fmt_jst(p[0]) if p else None,
                        'last_flight': (p[1] if p else None) or None,
                        'route': route,
                    })
        ctx['rows'] = rows
        ctx['T'] = STRINGS[self.get_lang()]
        return ctx

    def post(self, request, *args, **kwargs):
        # unwatch：由 rule 移走呢個 icao（多 icao rule 都 work；同 /api/watch off 一致）
        if request.POST.get('action') == 'unwatch':
            PushRule.unwatch_icao(request.POST.get('icao') or '')
        return redirect('watchlist')


# /push-rules/ 「系統提示」嗰幾個開關（SiteConfig 欄名 = checkbox 名）
SYSTEM_ALERT_FIELDS = ('heli_cluster_enabled', 'squawk_alert_enabled', 'first_seen_type_enabled',
                       'first_seen_airline_enabled', 'first_seen_airframe_enabled')


class PushRulesView(LoginRequiredMixin, PlaneHistoryBaseMixin, TemplateView):
    """Push 規則設定 — login 後先入到（LoginRequiredMixin 未登入彈去 /accounts/login/）。

    GET：列出 rule + on/off + 加 / 刪。POST 三個 action：
      save   — 套用 enabled checkbox（成批）
      add    — 加新 rule（label + callsign 前綴）
      delete — 刪一條 rule
    """
    template_name = 'web/push_rules.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['rules'] = list(PushRule.objects.order_by('id'))
        cfg = SiteConfig.load()   # 系統 alert on/off
        for name in SYSTEM_ALERT_FIELDS:
            ctx[name] = getattr(cfg, name)
        ctx['T'] = STRINGS[self.get_lang()]
        return ctx

    def post(self, request, *args, **kwargs):
        action = request.POST.get('action')
        if action == 'add':
            label = (request.POST.get('label') or '').strip()
            prefixes = (request.POST.get('callsign_prefixes') or '').strip().upper()
            match_type = (request.POST.get('match_type') or 'callsign').strip().lower()
            if match_type not in {'callsign', 'icao', 'registration', 'type', 'route', 'country', 'military'}:
                match_type = 'callsign'
            if label and prefixes:
                PushRule.objects.create(
                    label=label, callsign_prefixes=prefixes, match_type=match_type, enabled=True)
        elif action == 'delete':
            rid = (request.POST.get('id') or '').strip()
            if rid.isdigit():
                PushRule.objects.filter(id=int(rid)).delete()
        elif action == 'save':
            enabled_ids = {x for x in request.POST.getlist('enabled') if x.isdigit()}
            for rule in PushRule.objects.all():
                want = str(rule.id) in enabled_ids
                if rule.enabled != want:
                    rule.enabled = want
                    rule.save(update_fields=['enabled'])
        elif action == 'system':
            # 系統 alert on/off——source of truth 仍係 SiteConfig，
            # 門檻（架數 / 範圍 / 冷卻）喺 /admin/web/siteconfig/ 調，呢度淨係 on/off。
            cfg = SiteConfig.load()
            for name in SYSTEM_ALERT_FIELDS:
                setattr(cfg, name, bool(request.POST.get(name)))
            cfg.save()
        return redirect('push-rules')

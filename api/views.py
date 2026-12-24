"""DRF + plain JSON API endpoints。

Today（task #19 第一輪）：
- /api/health    real：service liveness + DB + receiver feed status
- /api/me        real：current logged-in user info
- /api/about     real：receiver status + uptime + records today
- /api/stats     stub
- /api/discover  stub
- /api/live      stub
- /api/aircraft  stub
- /api/aircraft/track  stub
- /api/coverage  stub

Stub 暫時回 200 + {todo: True}，畀 frontend 知道 endpoint 存在。下輪逐個 fill 真實 query。
"""

import re
from datetime import date, datetime, timedelta, timezone

from django.conf import settings
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from notifications.models import PushRule
from src.jst_dates import jst_day_utc_bounds
from tracking.services import forecast_cache, queries, rare_ranking, tracks
from tracking.services import year_review as year_review_service
from tracking.services.stats_cache import (
    StatsCacheUnavailable,
    get_exact_coverage,
    get_exact_coverage_all,
    get_stats_section,
)
from web.clientip import client_net
from web.models import SiteConfig


def _page_size():
    """server 分頁每頁數 —— 由 SiteConfig 單例（admin 可改）讀，server 為單一真源。"""
    return SiteConfig.load().page_size


# 淨係收 YYYY-MM-DD：date.fromisoformat() 仲會收 20261212、2026-W50-6 呢啲格式
_DAY_RE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')


def _day_param(request):
    """`?day=`：冇就用今日（JST）；唔係真嘅 YYYY-MM-DD 日子回 None（view 回 400，唔好 500）。"""
    raw = request.GET.get('day')
    if not raw:
        return datetime.now(queries.JST).strftime('%Y-%m-%d')
    if not _DAY_RE.fullmatch(raw):
        return None
    try:
        day = date.fromisoformat(raw).isoformat()
        # 0001-01-01 係真日子，但 JST 00:00 轉做 UTC 會跌出 datetime 範圍（OverflowError，以前變 500）
        jst_day_utc_bounds(day)
    except (ValueError, OverflowError):
        return None
    return day


def _is_watched(icao):
    """有冇 enabled 嘅 match_type=icao rule 涵蓋呢個 icao（watchlist 狀態）。"""
    iu = (icao or '').strip().upper()
    if not iu:
        return False
    return any(iu in r.prefix_list() for r in PushRule.objects.filter(match_type='icao', enabled=True))


# ---------- real endpoints ----------

@api_view(['GET'])
def health(request):
    """Liveness：DB 連到回 200，否則 503。Frontend healthcheck 同 launchd KeepAlive 用。"""
    payload, status_code = queries.query_health()
    return Response(payload, status=status_code)


@api_view(['GET'])
def me(request):
    """Current user info — 對應舊 /api/me。

    舊系統用 cookie session，nav.html JS 由 fetch /api/me 知道應該 show login 定 logout。
    Django built-in `request.user` 已搞掂 session，直接 read。
    """
    if request.user.is_authenticated:
        return Response({
            'username': request.user.username,
            'is_staff': request.user.is_staff,
        })
    return Response({'username': None})


@api_view(['GET'])
def about(request):
    """Receiver status + uptime + records_today — 對應舊 /api/about。"""
    return Response(queries.query_about())


@api_view(['GET'])
def dashboard(request):
    """Owner 系統儀表板資料 —— 一定要 login（會暴露 launchd / log / 系統內情）。

    DashboardView 已 LoginRequiredMixin gate；呢度再守一重（直接打 /api/dashboard
    都要 authenticated），未登入回 403。
    """
    if not request.user.is_authenticated:
        return Response({'error': 'auth_required'}, status=403)
    return Response(queries.query_dashboard())


@api_view(['GET'])
def stats(request):
    """/api/stats：只讀每小時預先計算嘅持久 cache，唔喺 request 跑慢 SQL。

    覆蓋圖有兩個版本：cache 入面 `stats.coverage`（30 日）同 `stats.coverage_all`（全歷史）
    係公開版（圓心化整）；登入咗（機主）就換做以真座標計嗰個。原因睇 queries.query_coverage()。
    """
    response = _stats_cache_response('stats')
    if response.status_code == 200 and request.user.is_authenticated:
        exact = {'coverage': get_exact_coverage(), 'coverage_all': get_exact_coverage_all()}
        exact = {key: value for key, value in exact.items() if value}
        if exact:
            response.data = {**response.data, **exact}
            # 呢份有真座標計出嚟嘅數：講明唔畀任何中途 cache（例如日後喺 Cloudflare 加 cache rule）存低
            response['Cache-Control'] = 'private, no-store'
    return response


@api_view(['GET'])
def discover(request):
    """/api/discover：只讀每小時預先計算嘅持久 cache。"""
    return _stats_cache_response('discover')


@api_view(['GET'])
def rare(request):
    """/api/rare?day=<JST 日>：每日稀客排行，只讀每小時預先計好嘅快照。"""
    day = _day_param(request)
    if day is None:
        return Response({'error': 'bad_day'}, status=400)
    try:
        payload = rare_ranking.get_day(day)
    except rare_ranking.SnapshotUnavailable:
        return Response({'error': 'rare_ranking_unavailable'}, status=503)
    except rare_ranking.RareDayOutOfRange as e:
        return Response({'error': 'out_of_range', 'available_from': e.available_from,
                         'available_to': e.available_to}, status=404)
    response = Response(payload)
    response['X-Rare-Ranking-Generated-At'] = payload['generated_at']
    return response


@api_view(['GET'])
def year_review(request, year):
    """/api/year/<年>：年度回顧，只讀每日預先計好嘅 JSON。"""
    try:
        snapshot = year_review_service.load_snapshot(year)
    except year_review_service.SnapshotUnavailable:
        return Response({'error': 'year_review_unavailable'}, status=404)
    response = Response(snapshot)
    response['X-Year-Review-Generated-At'] = snapshot.get('generated_at', '')
    return response


@api_view(['GET'])
def forecast(request):
    """/api/forecast：forecast job（`python -m forecast tick`）嘅輸出，只讀 data/ml/ 嘅 JSON。

    冇資料（job 未裝、停咗、檔過期）嗰段就係 null，一律回 200：前端見到 null 就收埋嗰個面板。
    邊啲常客未見（`health.missing`）同飛過預告（`passes`，列嘅係符合 push 規則嘅班次）登入咗先有；
    每小時流量（`traffic`）同高空風（`winds`）同 /api/stats 一樣公開（都係聚合數，冇位置）。
    估目的地（`dest`，淨係摘要）喺 `forecast.dest.publish` 開之前（影子期）都係登入咗先有。
    """
    authenticated = request.user.is_authenticated
    dest_doc, dest_published = forecast_cache.visible_dest(settings.PLANE_HISTORY, authenticated)
    response = Response({
        'health': forecast_cache.public_health(forecast_cache.get('health'), authenticated),
        'traffic': forecast_cache.get('traffic'),
        'winds': forecast_cache.get('winds'),
        'passes': forecast_cache.public_passes(forecast_cache.get('passes'), authenticated),
        'dest': forecast_cache.dest_summary(dest_doc, dest_published),
    })
    if authenticated:
        response['Cache-Control'] = 'private, no-store'
    return response


def _stats_cache_response(section):
    """讀統計快照；cache 未準備好時明確失敗，避免 web request fallback 跑慢 SQL。"""
    try:
        payload, generated_at = get_stats_section(section)
    except StatsCacheUnavailable:
        return Response({'error': 'stats_cache_unavailable'}, status=503)
    response = Response(payload)
    if generated_at:
        response['X-Stats-Cache-Generated-At'] = generated_at
    return response


@api_view(['GET'])
def live(request):
    """/api/live：即時 tar1090 aircraft.json + registry enrichment，1 秒 TTL cache。"""
    return Response(queries.query_live())


def _with_dest_estimates(request, payload, rows, icao):
    """冇航線嘅班次加估計目的地區域（`dest_est`，forecast job 計）。回 Response。

    `forecast.dest.publish` 開之前（影子期）登入咗先有；嗰陣個回應同未登入嘅唔同，講明唔畀中途 cache 存低。
    """
    authenticated = request.user.is_authenticated
    doc, published = forecast_cache.visible_dest(settings.PLANE_HISTORY, authenticated)
    added = forecast_cache.add_dest_estimates(rows, icao, doc)
    response = Response(payload)
    if added and not published:
        response['Cache-Control'] = 'private, no-store'
    return response


@api_view(['GET'])
def aircraft(request):
    """/api/aircraft?icao=<hex>：單機歷史（registry + 聚合 + daily + 第一頁通過履歷）。"""
    icao = request.GET.get('icao', '')
    payload = queries.query_aircraft(icao, page_size=_page_size())
    if payload is None:
        return Response({'error': 'no_icao'}, status=404)
    # 登入先有 watched（畀 aircraft 頁顯示 ⭐ watch 掣態；未登入唔出呢個 field）
    if request.user.is_authenticated:
        payload['watched'] = _is_watched(payload.get('icao') or icao)
    # 接收機歷史鏡像由幾時開始有：老過 raw 保留期嘅 pass，前端靠呢個知道仲有冇航跡可以畫
    payload['track_since'] = tracks.track_since(request)
    return _with_dest_estimates(request, payload, payload.get('passes') or [], icao)


@api_view(['GET'])
def aircraft_passes(request):
    """/api/aircraft/passes?icao=&page=&sort=：單機通過履歷 server 分頁（page_size 由 SiteConfig）。"""
    icao = request.GET.get('icao', '')
    payload = queries.query_aircraft_passes(
        icao,
        request.GET.get('page', 1),
        _page_size(),
        request.GET.get('sort', ''),
    )
    return _with_dest_estimates(request, payload, payload.get('rows') or [], icao)


@api_view(['POST'])
def watch(request):
    """加 / 刪一架機嘅 watchlist（= 一條 match_type=icao 嘅 push rule）。login 後先用得。

    body {icao, on, label?}：on=true 加（label 預設 registration / icao），on=false 刪
    （只刪 watch 整出嚟嘅單 icao rule，唔掂用戶自己加嘅多值 rule）。回 {watched}。
    """
    if not request.user.is_authenticated:
        return Response({'error': 'auth_required'}, status=403)
    icao = (request.data.get('icao') or '').strip().lower()
    if not icao:
        return Response({'error': 'no_icao'}, status=400)
    iu = icao.upper()
    if request.data.get('on'):
        if not _is_watched(icao):
            label = ((request.data.get('label') or '').strip() or iu)[:64]
            PushRule.objects.create(label=label, callsign_prefixes=iu, match_type='icao', enabled=True)
    else:
        PushRule.unwatch_icao(icao)
    return Response({'watched': _is_watched(icao)})


# 一個 pass 最長都係 6 個鐘左右（20 分鐘冇訊號就斷開）；12 個鐘夠晒有餘。
TRACK_MAX_SPAN = timedelta(hours=12)


class _AnonTrackThrottle(AnonRateThrottle):
    """未登入嘅軌跡查詢限速（登入咗唔限）。按訪客真 IP 計（IPv6 計成個 /64），唔係反向代理個 IP。

    軌跡本身係公開資料，但成批拉晒（幾十萬個 pass）就砌得返成個接收範圍，
    所以唔畀人無限量咁攞。次數喺 settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']。
    """

    def get_ident(self, request):
        return client_net(request)


class TrackBurstThrottle(_AnonTrackThrottle):
    scope = 'track_burst'


class TrackDailyThrottle(_AnonTrackThrottle):
    scope = 'track_daily'


def _track_range(request):
    """`from` / `to` → UTC 時間界線（aware datetime）；唔合格回 None。

    要係帶時區嘅 ISO 時間、from 唔遲過 to、相差唔過 TRACK_MAX_SPAN。以前冇限，
    一個 request 可以攞晒一架機 30 日嘅座標。
    """
    try:
        start = datetime.fromisoformat(request.GET.get('from', ''))
        end = datetime.fromisoformat(request.GET.get('to', ''))
        if start.tzinfo is None or end.tzinfo is None:
            return None
        if not timedelta(0) <= end - start <= TRACK_MAX_SPAN:
            return None
        return start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


@api_view(['GET'])
@throttle_classes([TrackBurstThrottle, TrackDailyThrottle])
def aircraft_track(request):
    """/api/aircraft/track?icao=&from=&to=：單一 pass 嘅航跡。

    回 `{points, source, step}`：`source` 係 `raw`（sightings_raw，每分鐘一點）、`heatmap`
    （接收機歷史鏡像，15 秒一點）或者 `none`；`step` 係大約幾多秒一點。邊個來源由
    `tracks.get_track` 揀，未登入用唔用得鏡像睇 `globe_history.public`。
    """
    bounds = _track_range(request)
    if bounds is None:
        return Response({'error': 'bad_range'}, status=400)
    response = Response(tracks.get_track(request.GET.get('icao', ''), *bounds, mode=tracks.track_mode(request)))
    if request.user.is_authenticated:
        # 登入先攞到嘅舊航跡：講明唔畀任何中途 cache 存低（同 /api/stats 嘅真座標版一樣）
        response['Cache-Control'] = 'private, no-store'
    return response


@api_view(['GET'])
def photo(request):
    """/api/photo?icao= → planespotters 相 metadata（server 帶自訂 UA fetch；planespotters
    擋瀏覽器 UA 所以唔可以純 client 直 fetch）。回 {photo: {src,link,photographer}|null}；
    張相本身由 browser 直接 load planespotters CDN，唔經 / 唔存喺本 server。"""
    return Response({'photo': queries.query_aircraft_photo(request.GET.get('icao', ''))})


@api_view(['GET'])
def today(request):
    """/api/today?day=<JST date>&sort=...&country=...&operator=...：home 同 details 頁用。

    回 rows + filter options（每個 dropdown）+ count。
    """
    day = _day_param(request)
    if day is None:
        return Response({'error': 'bad_day'}, status=400)
    sort = request.GET.get('sort', 'last_seen')
    filters = {k: request.GET.get(k, '') for k in
               ('country', 'operator', 'type', 'from', 'to', 'cat', 'mil')}
    rows_all = queries.query_rows(
        day, sort,
        country_filter=filters['country'],
        operator_filter=filters['operator'],
        type_filter=filters['type'],
        from_filter=filters['from'],
        to_filter=filters['to'],
        category_filter=filters['cat'],
        mil_filter=filters['mil'],
    )
    total = len(rows_all)
    page_size = _page_size()
    page_param = request.GET.get('page')
    if page_param is None:
        # 冇 page param → 回全日 row（home operator 分組 / 統計要全部，唔分頁；
        # 同分頁前舊行為一致）。details 永遠帶 page，先至 slice 一頁。
        rows, page, total_pages, page_size = rows_all, 1, 1, (total or page_size)
    else:
        total_pages = max(1, (total + page_size - 1) // page_size)
        try:
            page = min(max(1, int(page_param)), total_pages)
        except (TypeError, ValueError):
            page = 1
        offset = (page - 1) * page_size
        rows = rows_all[offset:offset + page_size]
    # 唔加 filter 嘅版本，攞返 dropdown 全部可選值；本身冇 filter 就係同一批 row，唔使再 query 一次
    all_rows = rows_all if not any(filters.values()) else queries.query_rows(day, sort)
    countries = sorted({r['country'] for r in all_rows if r['country'] != '-'})
    operators = sorted({r['operator'] for r in all_rows if r['operator'] != '-'})
    types = sorted({r['aircraft_type'] for r in all_rows if r['aircraft_type'] != '-'})
    from_airports = sorted({r['from_airport'] for r in all_rows if r['from_airport'] != '-'})
    to_airports = sorted({r['to_airport'] for r in all_rows if r['to_airport'] != '-'})
    # CAT dropdown：淨係出當日真係有嘅 group，次序跟 CATEGORY_GROUPS 定義
    present_groups = {queries.category_group(r['category']) for r in all_rows}
    categories = [g for g in queries.CATEGORY_GROUPS if g in present_groups]
    # raw 過咗 retention 嘅日子改由 aircraft_passes 砌 → 有 row 但撳入去冇航跡，
    # 前端要提示；raw_since_day 畀日曆標返邊啲日子屬於呢類。
    raw_since_day = queries.raw_retention_floor_day()
    source = 'passes' if (raw_since_day and day <= raw_since_day) else 'raw'
    return Response({
        'day': day,
        'sort': sort,
        'count': total,
        'total': total,
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'countries': countries,
        'operators': operators,
        'types': types,
        'from_airports': from_airports,
        'to_airports': to_airports,
        'categories': categories,
        'source': source,
        'raw_since_day': raw_since_day,
        'track_since_day': tracks.track_since_day(request),
        'filters': filters,
        'rows': rows,
    })


@api_view(['GET'])
def summary(request):
    """/api/summary?day=<JST date>：home page 用嘅 operator breakdown + total。"""
    day = _day_param(request)
    if day is None:
        return Response({'error': 'bad_day'}, status=400)
    return Response(queries.query_summary(day))

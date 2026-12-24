"""冇航線班次估目的地區域（筆記第 4 部分第 5 項）。純統計、純 stdlib；輸出一律係「估計」，唔寫 DB。

要估嘅係有航班式呼號（三個字母航空公司碼 + 數字）、但冇航線嘅 pass。兩個來源：

- route：VRS 其實有呢個呼號嘅航線，只係航線大圓離接收機遠過匯入門檻（`vrs_routes.MAX_KM`），
  所以冇入 `callsign_routes`。長途機成日偏離大圓（跟急流、避開某啲空域），離幾百公里照樣收到。
  航線喺 FAR_MAX_KM 內、而且呢程嘅飛行方向同航線夾（向住目的地、背住出發地）就用佢個目的地；
  再遠嘅航線，方向夾唔夾同亂配差唔多，唔用。
- track：VRS 冇呢個呼號（或者上面唔過關）。用有航線嘅班次砌一個查表——航向 16 格 × 離開接收範圍
  嘅方位 8 格 × 升／平／降 × 高度 3 級——格仔夠樣本、夠一致先估。

兩個來源都有自我檢查（`analyse()` 回嘅 `route_check`、`track_check`），唔過關就成個來源停估。
淨係輸出區域（REGIONS 嘅 key）：位置、距離、方位只喺計算入面用，唔會寫入任何輸出。
"""

import math
import re
import zlib
from collections import Counter, defaultdict

from src import vrs_routes

MODEL_VERSION = 'dest-stat-1'
METHOD = 'vrs-far-route+track-lookup'

# 區域 key 係輸出格式嘅一部分（網站用佢揀顯示名），唔好改名
REGIONS = ('tokyo', 'jp_other', 'korea', 'tw_hk_mo', 'cn', 'sea', 'na', 'oceania', 'eu_ru_me', 'other')
TOKYO = ('RJTT', 'RJAA')

WINDOW_DAYS = 28        # 睇返幾多日：raw 只留 30 日，留兩日位唔好撞正啱啱刪咗嗰段
LATE_DAYS = 90          # 事後對返：紀錄入面最近幾多日嘅估計
# pass 最後一次見到之後要靜咗咁耐先攞嚟用：`aircraft_passes` 用 20 分鐘空白分 pass
# （`src/build_passes.py` 嘅 PASS_GAP_MINUTES），未夠即係可能仲飛緊。飛到一半嘅航跡落嘅格仔
# 同飛完嘅唔同，會估錯；自我檢查量度嘅亦都係飛完嘅 pass。
SETTLE = 20 * 60
# 日結遲幾耐先做：午夜前後飛過嘅班次要等 pass 完結先估到，一過午夜就記會次次漏咗佢哋
LOG_DELAY = 3600

RADIUS_KM = 500         # 遠過呢個嘅位置當雜訊
MAX_KMH = 1500          # 兩點之間快過呢個即係跳點，成條航跡唔用
MIN_POS = 5             # 查表用嘅航跡起碼要幾多個位置
MIN_PATH_KM = 30        # …同埋起碼飛咗幾遠
MIN_MOVE_KM = 10        # 首尾相距少過呢個，航向改用飛機自己回報嗰個
CLIMB_FPM = 300         # 平均升降率過咗呢個先算升／降
LOW_FT, MID_FT = 10000, 25000

FAR_MAX_KM = 2000       # 遠航線最遠去到幾多（實測 2,200 km 以上方向一致率同亂配一樣）
ANGLE = 60              # 飛行方向同「去目的地／離開出發地」嘅方位最多差幾多度
MIN_CELL_N = 30         # 查表格仔起碼幾多個樣本
MIN_SHARE = 0.95        # …同埋起碼幾多成係同一個區域
FOLDS = 5
MIN_CHECK_N = 30        # 自我檢查起碼要有幾多個先作準
MIN_ROUTE_SHARE = 0.8   # 遠航線：方向夾嘅比例跌穿呢個就成個來源停用
MIN_PRECISION = 0.9     # 查表：一個區域留出驗證估中率跌穿呢個就唔估嗰個區域

_FLIGHT_RE = re.compile(r'^[A-Z]{3}[0-9]')


def region(code):
    """機場 ICAO 碼 → 區域 key（按 ICAO 前綴）；唔似 ICAO 碼回 None。"""
    if not isinstance(code, str) or len(code) != 4:
        return None
    first, two = code[0], code[:2]
    if code in TOKYO:
        return 'tokyo'
    if two in ('RJ', 'RO'):
        return 'jp_other'
    if two == 'RK':
        return 'korea'
    if two in ('RC', 'VH', 'VM'):
        return 'tw_hk_mo'
    if first == 'Z' and two not in ('ZK', 'ZM'):
        return 'cn'
    if two in ('RP', 'VT', 'VV', 'VL', 'VD', 'VY') or first == 'W':
        return 'sea'
    if first in ('K', 'C') or two in ('PA', 'MM'):
        return 'na'
    if two in ('PH', 'PG', 'PK', 'PT', 'PW') or first in ('Y', 'N'):
        return 'oceania'
    if first in ('E', 'L', 'U', 'O'):
        return 'eu_ru_me'
    return 'other'


def is_flight(callsign):
    """似唔似航班呼號（`CPA450`）。登記號碼（`JA123A`、`N123AB`）同空白都唔係。"""
    return isinstance(callsign, str) and bool(_FLIGHT_RE.match(callsign.strip().upper()))


def _median(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


def clean(points, rx):
    """一個 pass 嘅原始位置 → 按時間排，去走重複同接收範圍外嘅點。

    `points`：`[(ts, lat, lon, alt_ft, track_deg)]`。回 `[(ts, x_km, y_km, alt_ft, track_deg, lat, lon)]`，
    x／y 係以接收機做原點嘅東／北向距離（equirectangular，呢個範圍內誤差 1% 以下）。
    """
    east = math.cos(math.radians(rx[0])) * 111.320
    out = []
    for ts, lat, lon, alt, track in sorted(points, key=lambda p: p[0]):
        x = ((lon - rx[1] + 180) % 360 - 180) * east
        y = (lat - rx[0]) * 110.574
        if math.hypot(x, y) > RADIUS_KM:
            continue
        if out and (out[-1][1], out[-1][2]) == (x, y):
            continue        # 位置冇更新過（舊位置重複回報）
        out.append((ts, x, y, alt, track, lat, lon))
    return out


def heading(track):
    """呢程大約向邊飛（度，北 = 0、順時針）；判斷唔到回 None。

    首尾相距夠遠就用首尾連線；太短（得一兩個位置）就用飛機自己回報嘅航向，但要大致同一個方向。
    """
    if not track:
        return None
    dx, dy = track[-1][1] - track[0][1], track[-1][2] - track[0][2]
    if math.hypot(dx, dy) >= MIN_MOVE_KM:
        return math.degrees(math.atan2(dx, dy)) % 360
    reported = [math.radians(p[4]) for p in track if p[4] is not None]
    if not reported:
        return None
    north, east = sum(map(math.cos, reported)), sum(map(math.sin, reported))
    if math.hypot(north, east) < 0.5 * len(reported):
        return None         # 兜緊圈，冇一個代表到嘅方向
    return math.degrees(math.atan2(east, north)) % 360


def cell(track):
    """航跡 → 查表格仔 `(航向 16 格, 離開方位 8 格, 升平降, 高度級)`；航跡唔夠好回 None。"""
    if len(track) < MIN_POS:
        return None
    path = 0.0
    for a, b in zip(track, track[1:]):
        step = math.hypot(b[1] - a[1], b[2] - a[2])
        if step / max(b[0] - a[0], 1) * 3600 > MAX_KMH:
            return None         # 跳點
        path += step
    if path < MIN_PATH_KM:
        return None
    start, end = _median([p[3] for p in track[:3]]), _median([p[3] for p in track[-3:]])
    if start is None or end is None:
        return None
    rate = (end - start) / max((track[-1][0] - track[0][0]) / 60, 1)
    trend = 'climb' if rate > CLIMB_FPM else 'descent' if rate < -CLIMB_FPM else 'level'
    level = 'low' if end < LOW_FT else 'mid' if end < MID_FT else 'high'
    course = math.degrees(math.atan2(track[-1][1] - track[0][1], track[-1][2] - track[0][2])) % 360
    leaving = math.degrees(math.atan2(track[-1][1], track[-1][2])) % 360
    return int(course // 22.5), int(leaving // 45), trend, level


def bearing(origin, target):
    """由 origin 去 target 嘅大圓起始方位（度）。兩個都係 (lat, lon)。"""
    lat1, lon1, lat2, lon2 = map(math.radians, (*origin, *target))
    return math.degrees(math.atan2(
        math.sin(lon2 - lon1) * math.cos(lat2),
        math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(lon2 - lon1))) % 360


def apart(a, b):
    """兩個方位相差幾多度（0 至 180）。"""
    return abs((a - b + 180) % 360 - 180)


def on_route(track, origin, dest):
    """呢程嘅飛行方向同 origin → dest 呢段航線夾唔夾：向住目的地、背住出發地，各自 ANGLE 度內。

    判斷唔到航向回 None（唔當夾，亦唔當唔夾）。origin／dest 係 (lat, lon)。
    """
    course = heading(track)
    if course is None:
        return None
    here = track[len(track) // 2][5:7]
    return (apart(course, bearing(here, dest)) <= ANGLE
            and apart((course + 180) % 360, bearing(here, origin)) <= ANGLE)


def route_region(codes, airports, rx):
    """一條航線嘅目的地區域：同網站一樣揀最近接收機嗰段；機場冇座標就用最後一個機場。"""
    leg = vrs_routes.nearest_leg(codes, airports, rx)
    return region(leg[1] if leg else codes[-1])


def build_table(samples):
    """`[(格仔, 區域), …]` → `{格仔: 區域}`，淨係留夠樣本（MIN_CELL_N）同夠一致（MIN_SHARE）嘅格仔。"""
    cells = defaultdict(Counter)
    for key, label in samples:
        cells[key][label] += 1
    table = {}
    for key, votes in cells.items():
        label, top = votes.most_common(1)[0]
        total = sum(votes.values())
        if total >= MIN_CELL_N and top >= MIN_SHARE * total:
            table[key] = label
    return table


def holdout(samples):
    """留出驗證：`[(格仔, 區域, 航空公司), …]` 按航空公司分 FOLDS 份，每份都用其餘幾份砌嘅表嚟估。

    同一間公司嘅班次唔會同時喺兩邊，所以量度嘅係「未見過嘅公司」。回 `{區域: [估咗幾多, 估中幾多]}`。
    """
    folds = [[] for _ in range(FOLDS)]
    for sample in samples:
        folds[zlib.crc32(sample[2].encode()) % FOLDS].append(sample)
    scores = {}
    for k, held in enumerate(folds):
        table = build_table([sample[:2] for i, fold in enumerate(folds) if i != k for sample in fold])
        for key, label, _airline in held:
            guess = table.get(key)
            if guess is not None:
                score = scores.setdefault(guess, [0, 0])
                score[0] += 1
                score[1] += guess == label
    return scores


def trusted(scores):
    """留出驗證過關嘅區域：估過起碼 MIN_CHECK_N 次，而且 MIN_PRECISION 以上估中。「其他」冇得估。"""
    return {label for label, (n, hits) in scores.items()
            if label != 'other' and n >= MIN_CHECK_N and hits >= MIN_PRECISION * n}


def analyse(rows, near, vrs, airports, rx):
    """估晒成批 pass。

    - `rows`：`[(key, flight, routed, points)]`——`routed` 係呢個 pass 喺 DB 有冇目的地，
      `points` 係 `[(ts, lat, lon, alt_ft, track_deg)]`。
    - `near`：`callsign_routes` 嘅 `{正規化呼號: 機場碼 list}`；`vrs`：VRS 原始航線，同樣格式
      （淨係要有 `rows` 入面冇航線嗰啲呼號）。
    - `airports`：`vrs_routes.load_airports()`；`rx`：接收機 (lat, lon)。

    回 `(estimates, summary)`：`estimates` 係 `{key: (區域, 來源, 正規化呼號)}`。
    """
    legs = {}

    def leg_of(codes):
        codes = tuple(codes)
        if codes not in legs:
            legs[codes] = vrs_routes.nearest_leg(codes, airports, rx)
        return legs[codes]

    def spot(code):
        return airports[code]['lat'], airports[code]['lon']

    samples = []        # (格仔, 區域, 航空公司)：有航線嘅班次，用嚟砌表
    agreeing = []       # (key, 區域, 格仔, 呼號)：VRS 有遠航線，而且方向夾
    pending = []        # (key, 格仔, 呼號)：要靠航跡估
    targets = checked = 0
    for key, flight, routed, points in rows:
        callsign = vrs_routes.normalise_callsign(flight) if is_flight(flight) else None
        if callsign is None:
            continue
        codes = near.get(callsign)
        if codes is None and routed:
            continue            # 航線由舊 FR24 快照嚟：唔可靠，唔做樣本；有航線顯示，亦唔使估
        track = clean(points, rx)
        if codes is not None:
            leg = leg_of(codes)
            label, shape = region(leg[1] if leg else codes[-1]), cell(track)
            if label is not None and shape is not None:
                samples.append((shape, label, callsign[:3]))
            continue
        targets += 1
        leg = leg_of(vrs[callsign]) if callsign in vrs else None
        verdict = None
        if leg is not None and leg[2] <= FAR_MAX_KM:
            verdict = on_route(track, spot(leg[0]), spot(leg[1]))
        if verdict is not None:
            checked += 1
        if verdict:
            agreeing.append((key, region(leg[1]), cell(track), callsign))
        else:
            pending.append((key, cell(track), callsign))

    route_ok = checked >= MIN_CHECK_N and len(agreeing) >= MIN_ROUTE_SHARE * checked
    estimates = {}
    if route_ok:
        for key, label, shape, callsign in agreeing:
            if label not in (None, 'other'):
                estimates[key] = (label, 'route', callsign)
            if label is not None and shape is not None:
                samples.append((shape, label, callsign[:3]))
    else:
        pending += [(key, shape, callsign) for key, _label, shape, callsign in agreeing]
    scores = holdout(samples)
    usable = trusted(scores)
    table = build_table([sample[:2] for sample in samples])
    for key, shape, callsign in pending:
        label = table.get(shape)
        if label in usable:
            estimates[key] = (label, 'track', callsign)

    by_region = {}
    for label, source, _callsign in estimates.values():
        by_region.setdefault(label, {'route': 0, 'track': 0})[source] += 1
    summary = {
        'targets': targets, 'estimated': len(estimates),
        'by_source': {source: sum(counts[source] for counts in by_region.values())
                      for source in ('route', 'track')},
        'by_region': {label: by_region[label] for label in REGIONS if label in by_region},
        'route_check': {'n': checked, 'agreed': len(agreeing), 'ok': route_ok},
        'track_check': {'samples': len(samples),
                        'cells': sum(1 for label in table.values() if label in usable),
                        'regions': {label: {'n': scores[label][0], 'hits': scores[label][1],
                                            'ok': label in usable}
                                    for label in REGIONS if label in scores}},
    }
    return estimates, summary


def late_score(log, near, airports, rx, since):
    """事後對返：紀錄入面嘅估計，個呼號後來喺 `callsign_routes` 有咗航線，就當嗰條係答案。

    淨係睇 `since`（日期字串）之後嘅紀錄；每個呼號只計最近一次估計，日日飛嘅班次唔會獨大。
    回 `{'n', 'hits'}`。
    """
    latest = {}
    for record in log:
        callsign = record.get('callsign')
        if str(record.get('date') or '') >= since and callsign in near:
            latest[callsign] = record.get('region')     # 紀錄按時間排，後嚟嘅冚咗先嚟嘅
    hits = sum(1 for callsign, guess in latest.items()
               if guess == route_region(near[callsign], airports, rx))
    return {'n': len(latest), 'hits': hits}

"""補返 ingest 斷咗嗰幾分鐘（pipeline step，緊接 ingest.py 之後行）。

tar1090 自己留住最近約 8 小時嘅 aircraft.json 快照（`<base>/chunks/`，每 8 秒一個）。ingest 斷過
（MySQL 連唔到、部機熄咗 / 未登入…）之後，呢度由 data/django-ingest.log 搵返邊幾分鐘冇成功過
一輪，由快照砌返嗰一分鐘嘅 raw，照 ingest.py 嘅規則寫入 sightings_raw。build_passes 每輪都會
重砌近三日嘅 pass，所以補咗嘅 raw 同一輪就會入 pass。補嘅資料唔會觸發 push。

點解由 log 搵缺口、唔由 sightings_raw 搵：夜晚成分鐘冇飛機係常事（冇 row），由 DB 睇同「冇行到」
分唔開；ingest.py 每成功一輪都會印一行 seen_at / inserted_rows（0 都印）。

接收機嗰邊嘅格式（tar1090.sh）：
  - chunks.json：{"chunks": [...], "chunks_all": ["chunk_<封口時間，epoch 毫秒>.gz", ...,
    "current_large.gz", "current_small.gz"]}。chunks_all 係成 8 小時；current_* 係未封口嘅最新一段。
  - 每個檔係 gzip 咗嘅 {"files": [{"now": epoch 秒, "aircraft": [...]}, ...]}，一個 file 一個快照。
  - 快照入面每架機精簡成 array：[hex, alt, gs, track, lat, lon, seen_pos, type, flight, messages]
    （alt 落地係 "ground"，冇氣壓高度會用幾何高度頂上）。冇 category / squawk / rssi，所以補返嚟
    嘅 row 比正常嘅薄；raw_json 入面有 "gap_fill": true。
  - 快照淨係有最近 10 秒收過訊息嘅機；正常 ingest 係 60 秒（feed_filters.MAX_SEEN_SECONDS，實測
    28% 嘅 row 係 seen >= 10）。所以一個目標分鐘要夾埋之前 55 秒嘅快照，每架機攞最新嗰次。

config.json：`gap_fill.mode` = "off"（預設）/ "dry-run"（淨係講會補乜，唔寫 DB）/ "fill"。

array 冇欄名，寫入之前要肯定每一格真係嗰個欄：每日做一次自我檢查，將最新一個 chunk 同 DB 入面
正常 ingest 嘅 row 逐欄對數。未對過數、或者對唔上，"fill" 都唔會寫入；連續失敗 healthcheck_alert
會報（例如接收機升級改咗格式）。

輸出同錯誤訊息都唔會有接收機嘅地址或者座標。
"""

import bisect
import json
import math
import os
import re
import statistics
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:    # pipeline 行嗰陣 PYTHONPATH 係 src/；Django（healthcheck_alert、test）由 project root import
    from feed_filters import clean_alt_baro, clean_gs, is_recent
except ImportError:
    from src.feed_filters import clean_alt_baro, clean_gs, is_recent

BASE_DIR = Path(__file__).resolve().parent.parent
INGEST_LOG = BASE_DIR / 'data' / 'django-ingest.log'
STATE_PATH = BASE_DIR / 'data' / '.gap-fill-state.json'
UTC = timezone.utc

CYCLE_SECONDS = 60
# 正常每 60 秒一輪（實測 55–80 秒）；兩輪相隔超過 100 秒 = 中間最少漏咗一輪（實測漏一輪係 ~140 秒）
MIN_GAP_SECONDS = 100
# 接收機只留約 8 小時；再舊嘅唔使試
MAX_AGE_SECONDS = 8 * 3600
# 一個目標分鐘用 (目標 - 55 秒, 目標] 嘅快照，每架機攞最新嗰次（點解：睇檔頭）
LOOKBACK_SECONDS = 55
# 最新嗰個快照要喺目標之前 30 秒內，否則當接收機嗰陣都冇資料
ANCHOR_TOLERANCE = 30
# 補入去嘅時間前後呢個秒數內已經有 raw 就唔補（補過，或者嗰輪其實有行到）
DUPLICATE_WINDOW = 20
# 成個 step 嘅時間預算：過咗就停手，淨低嘅下一輪再補（pipeline 畀呢個 step 45 秒）
TIME_BUDGET_SECONDS = 25
HTTP_TIMEOUT = 8
MAX_DOWNLOAD_BYTES = 30 * 1024 * 1024
MAX_UNPACKED_BYTES = 256 * 1024 * 1024
LOG_TAIL_BYTES = 2 * 1024 * 1024
# 位置離接收機超過呢個距離 = 欄位對錯咗（實測最遠 223 km），成個快照唔要
MAX_PLAUSIBLE_KM = 900
# state 入面「等緊補」嘅日子過咗呢個時間就當無效，費事一個壞 state 永遠擋住 raw 存檔
HOLD_SECONDS = 9 * 3600

# 自我檢查：失敗頭幾次每輪再試，連續失敗夠呢個次數 healthcheck_alert 先報（一兩次係網絡打嗝），
# 之後（同埋「冇飛機、判斷唔到」嗰陣）隔 15 分鐘先再試
SELFTEST_ALERT_FAILS = 5
SELFTEST_RETRY_SECONDS = 15 * 60
SELFTEST_MAX_CHUNKS = 3
# 對數：快照同正常 ingest 嗰一輪最多差幾多秒、最少要對到幾多架次先算數、每欄幾多成對得上先算啱
CROSSCHECK_MAX_OFFSET = 5
CROSSCHECK_MIN_COMPARED = 20
CROSSCHECK_MIN_SHARE = 0.8
CROSSCHECK_KINDS = ('flight', 'alt_baro', 'gs', 'track', 'lat', 'lon')
CROSSCHECK_TOLERANCE = {'alt_baro': 1000, 'gs': 40, 'track': 30, 'lat': 0.05, 'lon': 0.05}
# 補唔到（自我檢查未過 / 接收機讀唔到）嗰陣，同一個狀況隔幾耐先再印一行
QUIET_SECONDS = 15 * 60

ARRAY_FIELDS = ('hex', 'alt_baro', 'gs', 'track', 'lat', 'lon', 'seen_pos', 'type', 'flight', 'messages')
_NAME_RE = re.compile(r'[A-Za-z0-9_.-]+')
_STAMPED_RE = re.compile(r'chunk_(\d+)\.gz')
_HEX_RE = re.compile(r'~?[0-9a-f]{6}')
_GAP_FILL_MARK = '%"gap_fill": true%'

INSERT_SQL = '''
    INSERT INTO sightings_raw (
      seen_at, receiver_name, source_name, icao, flight, category,
      alt_baro, alt_geom, gs, track, lat, lon, raw_json
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
'''


class GapFillError(RuntimeError):
    """讀唔到接收機嘅歷史快照。訊息唔可以有接收機地址。"""

    def __init__(self, message, not_found=False):
        super().__init__(message)
        self.not_found = not_found


def iso(dt):
    """同 seen_at 一樣嘅寫法：UTC、一定有 6 位微秒（睇 raw_archive.iso_bound 嘅解釋）。"""
    return dt.astimezone(UTC).isoformat(timespec='microseconds')


def iso_ts(ts):
    return iso(datetime.fromtimestamp(ts, UTC))


def _number(value):
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return value if ok else None


# ---------------------------------------------------------------- 搵缺口

def tail_lines(path, max_bytes=LOG_TAIL_BYTES):
    """讀檔尾最多 max_bytes，回完整嘅行。讀唔到回 []。"""
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    lines = data.decode('utf-8', errors='replace').splitlines()
    return lines[1:] if size > max_bytes else lines


def read_cycles(lines):
    """ingest log 嘅行 → 每一輪成功 ingest 嘅時間（排好序）。"""
    cycles = []
    for line in lines:
        if '"inserted_rows"' not in line:
            continue
        try:
            entry = json.loads(line)
            cycles.append(datetime.fromisoformat(entry['seen_at']))
        except (ValueError, KeyError, TypeError):
            continue
    return sorted(cycles)


def find_targets(cycles, now, max_age=MAX_AGE_SECONDS):
    """兩輪之間漏咗嘅每一分鐘（目標時間，最舊行先）。log 開頭之前嘅事唔知，唔當缺口。"""
    oldest = now - timedelta(seconds=max_age)
    step = timedelta(seconds=CYCLE_SECONDS)
    targets = []
    for before, after in zip(cycles, cycles[1:]):
        if (after - before).total_seconds() <= MIN_GAP_SECONDS:
            continue
        t = before + step
        while (after - t).total_seconds() > CYCLE_SECONDS / 2:
            if t >= oldest:
                targets.append(t)
            t += step
    return targets


# ---------------------------------------------------------------- state

def load_state(path=STATE_PATH):
    try:
        state = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    if not isinstance(state.get('done'), dict):
        state['done'] = {}
    if not isinstance(state.get('selftest'), dict):
        state['selftest'] = {}
    return state


def save_state(state, path=STATE_PATH):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.gap-fill-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def prune_done(state, now):
    """掉走過咗 8 小時視窗嘅紀錄（留多一個鐘做緩衝）。"""
    cutoff = iso(now - timedelta(seconds=MAX_AGE_SECONDS + 3600))
    state['done'] = {k: v for k, v in state['done'].items() if k >= cutoff}


def is_done(state, target, mode):
    """呢個目標處理過未。dry-run 記低嘅唔算：轉做 fill 之後要真係補。"""
    result = state['done'].get(iso(target))
    return result is not None and (mode == 'dry-run' or result != 'dry-run')


def days_waiting_fill(now=None, path=STATE_PATH):
    """仲有缺口等緊補嘅 UTC 日（date set）。archive_raw.py 會暫時唔匯出呢啲日子。

    補缺口同存檔通常同一輪做完，淨係補唔切 / 補唔到先會有「等緊」。state 太舊就當冇。
    """
    now = now or datetime.now(UTC)
    state = load_state(path)
    try:
        if (now - datetime.fromisoformat(state['pending_at'])).total_seconds() > HOLD_SECONDS:
            return set()
        return {datetime.fromisoformat(day).date() for day in state['pending_days']}
    except (KeyError, ValueError, TypeError):
        return set()


# ---------------------------------------------------------------- chunks

def chunk_names(index):
    """chunks.json → 檔名 list。檔名會砌入 URL，所以淨係收普通字元，唔跟 index 入面任何路徑。"""
    if not isinstance(index, dict):
        raise GapFillError('chunks.json 唔係 JSON object')
    names = index.get('chunks_all') or index.get('chunks') or []
    return [n for n in names if isinstance(n, str) and _NAME_RE.fullmatch(n) and '..' not in n]


def chunk_epoch(name):
    """chunk_<數字>.gz 個數字（封口時間）→ epoch 秒。tar1090 用毫秒；淨係得 10 位就當秒。"""
    m = _STAMPED_RE.fullmatch(name)
    if not m:
        return None
    value = int(m.group(1))
    return value / 1000 if value > 10 ** 11 else float(value)


def pick_chunks(names, start_ts, end_ts):
    """要下載邊幾個 chunk 先蓋到 [start_ts, end_ts]。

    檔名個時間係封口時間（入面係之前嗰段），但舊版未必一樣，所以前後各攞多一個。冇時間嘅檔
    （current_large / current_small：未封口嘅最新一段）每次都攞。冇任何有時間嘅檔名就全部攞。
    """
    stamped = sorted((chunk_epoch(n), n) for n in names if chunk_epoch(n) is not None)
    current = [n for n in names if chunk_epoch(n) is None]
    if not stamped:
        return current
    epochs = [e for e, _ in stamped]
    lo = max(0, bisect.bisect_left(epochs, start_ts) - 1)
    hi = min(len(stamped), bisect.bisect_right(epochs, end_ts) + 1)
    return [n for _, n in stamped[lo:hi]] + current


def gunzip(data):
    """解 gzip（可以有幾個 member），解壓後超過上限就 raise。"""
    out = []
    size = 0
    while data:
        d = zlib.decompressobj(wbits=31)
        part = d.decompress(data, MAX_UNPACKED_BYTES - size + 1)
        size += len(part)
        if size > MAX_UNPACKED_BYTES or d.unconsumed_tail:
            raise GapFillError('解壓後太大')
        out.append(part)
        if not d.eof:
            raise GapFillError('gzip 唔完整')
        data = d.unused_data
        if data[:2] != b'\x1f\x8b':      # 後面唔係另一個 member（例如補零）就完
            break
    return b''.join(out)


def load_json(data):
    """接收機回嚟嘅 bytes → JSON。.gz 檔 web server 照原樣送（Content-Encoding: gzip），睇 magic 解。"""
    try:
        if data[:2] == b'\x1f\x8b':
            data = gunzip(data)
        return json.loads(data)
    except zlib.error:
        raise GapFillError('gzip 壞咗') from None
    except ValueError:
        raise GapFillError(f'唔係 JSON（開頭 {data[:4].hex()}）') from None


def parse_chunk(data):
    """一個 chunk 檔 → [(now 秒, aircraft list), ...]，照時間排。"""
    obj = load_json(data)
    files = obj.get('files') if isinstance(obj, dict) else None
    if not isinstance(files, list):
        raise GapFillError('chunk 入面冇 files')
    snapshots = []
    for item in files:
        if not isinstance(item, dict):
            continue
        now, aircraft = item.get('now'), item.get('aircraft')
        if _number(now) is not None and isinstance(aircraft, list):
            snapshots.append((float(now), aircraft))
    snapshots.sort(key=lambda s: s[0])
    return snapshots


def aircraft_fields(entry):
    """快照入面一架機 → dict。精簡 array 就照 ARRAY_FIELDS 對返；本身係 dict 就原樣用。"""
    if isinstance(entry, dict):
        return entry
    if isinstance(entry, list) and len(entry) >= 6:
        return {key: value for key, value in zip(ARRAY_FIELDS, entry) if value is not None}
    return None


def _distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def fields_plausible(aircraft, receiver=None):
    """一個快照嘅欄位似唔似樣：hex 似 hex、每格嘅類型啱、經緯度喺接收機收得到嘅範圍。

    呢個係平嘢檢查（擋多咗 / 少咗一格、經緯度對調）；速度同航向對調呢類要靠 crosscheck。
    """
    for entry in aircraft:
        a = aircraft_fields(entry)
        if a is None:
            return False
        if not _HEX_RE.fullmatch(str(a.get('hex') or '').strip().lower()):
            return False
        alt = a.get('alt_baro')
        if alt is not None and alt != 'ground' and _number(alt) is None:
            return False
        if any(a.get(k) is not None and _number(a.get(k)) is None for k in ('gs', 'track')):
            return False
        if a.get('flight') is not None and not isinstance(a.get('flight'), str):
            return False
        lat, lon = a.get('lat'), a.get('lon')
        if lat is None and lon is None:
            continue
        if _number(lat) is None or _number(lon) is None or not -90 <= lat <= 90 or not -180 <= lon <= 180:
            return False
        if receiver and _distance_km(receiver[0], receiver[1], lat, lon) > MAX_PLAUSIBLE_KM:
            return False
    return True


def make_row(seen_at, fields, receiver_name, source_name, age=0):
    """快照入面一架機 → sightings_raw 嘅 row，規則同 ingest.py 一樣。唔寫入嘅回 None。

    age：呢架機嘅資料係 seen_at 之前幾多秒嗰個快照（夾埋舊快照嗰陣先有），記喺 raw_json。
    """
    icao = str(fields.get('hex') or '').strip().lower()
    if not icao or not is_recent(fields):
        return None
    flight = fields.get('flight')
    flight = (flight.strip() or None) if isinstance(flight, str) else None
    category = fields.get('category') if isinstance(fields.get('category'), str) else None
    raw = {**fields, 'gap_fill': True}
    if age:
        raw['gap_fill_age'] = round(age, 1)
    return (
        seen_at, receiver_name, source_name, icao, flight, category,
        clean_alt_baro(fields.get('alt_baro')), _number(fields.get('alt_geom')), clean_gs(fields.get('gs')),
        _number(fields.get('track')), _number(fields.get('lat')), _number(fields.get('lon')),
        json.dumps(raw, ensure_ascii=False),
    )


class Target:
    """一個要補嘅分鐘：收集 (目標 - LOOKBACK, 目標] 嘅快照，每架機留最新嗰次。"""

    def __init__(self, when):
        self.when = when
        self.ts = when.timestamp()
        self.anchor = None      # 用到嘅最新快照時間，補入去嘅 row 用佢做 seen_at
        self.craft = {}         # hex -> (快照時間, fields)
        self.used = 0
        self.bad = 0            # 欄位唔似樣、掉咗嘅快照

    def add(self, now_ts, aircraft, receiver=None):
        if not fields_plausible(aircraft, receiver):
            self.bad += 1
            return
        self.used += 1
        if self.anchor is None or now_ts > self.anchor:
            self.anchor = now_ts
        for entry in aircraft:
            fields = aircraft_fields(entry)
            key = str(fields.get('hex') or '').strip().lower()
            if key and (key not in self.craft or now_ts > self.craft[key][0]):
                self.craft[key] = (now_ts, fields)

    @property
    def usable(self):
        return self.anchor is not None and self.ts - self.anchor <= ANCHOR_TOLERANCE

    def rows(self, receiver_name, source_name):
        seen_at = iso_ts(self.anchor)
        rows = (make_row(seen_at, fields, receiver_name, source_name, self.anchor - now_ts)
                for now_ts, fields in self.craft.values())
        return [row for row in rows if row is not None]


def feed_targets(targets, snapshots, receiver=None):
    """將一個 chunk 嘅快照分畀啱嘅目標。targets 要照時間排。"""
    stamps = [t.ts for t in targets]
    for now_ts, aircraft in snapshots:
        i = bisect.bisect_left(stamps, now_ts)            # 第一個「目標 >= 快照」
        while i < len(targets) and targets[i].ts - now_ts < LOOKBACK_SECONDS:
            targets[i].add(now_ts, aircraft, receiver)
            i += 1


# ---------------------------------------------------------------- 網絡 / DB

def chunk_base(aircraft_json_url):
    suffix = '/data/aircraft.json'
    if not aircraft_json_url or not aircraft_json_url.endswith(suffix):
        raise GapFillError('source.aircraft_json_url 唔係 …/data/aircraft.json，砌唔到 chunks 路徑')
    return aircraft_json_url[:-len(suffix)] + '/chunks/'


def http_get(url):
    """回 body bytes。出錯 raise GapFillError，訊息淨係講類型 / 狀態碼，唔帶 URL。"""
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as resp:
            data = resp.read(MAX_DOWNLOAD_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise GapFillError(f'HTTP {e.code}', not_found=e.code == 404) from None
    except Exception as e:
        raise GapFillError(type(e).__name__) from None
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise GapFillError('檔案太大')
    return data


def has_rows_near(cur, now_ts):
    cur.execute('SELECT 1 FROM sightings_raw WHERE seen_at >= %s AND seen_at <= %s LIMIT 1',
                (iso_ts(now_ts - DUPLICATE_WINDOW), iso_ts(now_ts + DUPLICATE_WINDOW)))
    return cur.fetchone() is not None


# ---------------------------------------------------------------- 自我檢查

def _close(kind, ours, theirs):
    """快照嘅值同正常 ingest 嘅值（相隔最多幾秒）算唔算同一樣嘢。"""
    if kind == 'flight':
        return ours.strip() == theirs.strip()
    diff = abs(float(ours) - float(theirs))
    if kind == 'track':
        diff = min(diff, 360 - diff)
    return diff <= CROSSCHECK_TOLERANCE[kind]


def crosscheck(snapshots, cur):
    """將快照同 DB 入面正常 ingest 嘅 row 逐欄對數，證明 array 每一格真係嗰個欄。

    搵 chunk 時間範圍內每一輪正常 ingest，揀最近嗰個快照（差唔過幾秒），同一架機逐欄比。
    回 {'compared': 對咗幾多架次, 欄名: '對得上/有得比', …}；冇得對回 None。

    順便睇「夾埋 55 秒快照」砌出嚟嘅一分鐘同正常 ingest 嗰輪有幾似（淨係做參考，唔影響結論）：
    live_rows = 正常嗰幾輪寫咗幾多架次，union_rows = 我哋會補幾多，union_common = 兩邊都有。
    """
    if not snapshots:
        return None
    times = [s[0] for s in snapshots]
    cur.execute('SELECT DISTINCT seen_at FROM sightings_raw WHERE seen_at >= %s AND seen_at <= %s',
                (iso_ts(times[0]), iso_ts(times[-1])))
    cycles = [row[0] for row in cur.fetchall()]
    tally = {kind: [0, 0] for kind in CROSSCHECK_KINDS}
    compared = 0
    union = {'live_rows': 0, 'union_rows': 0, 'union_common': 0}
    for seen_at in cycles:
        try:
            cycle_ts = datetime.fromisoformat(seen_at).timestamp()
        except (TypeError, ValueError):
            continue
        i = bisect.bisect_left(times, cycle_ts)
        nearest = min((j for j in (i - 1, i) if 0 <= j < len(times)), key=lambda j: abs(times[j] - cycle_ts))
        if abs(times[nearest] - cycle_ts) > CROSSCHECK_MAX_OFFSET:
            continue
        ours = {}
        for entry in snapshots[nearest][1]:
            row = make_row('', aircraft_fields(entry) or {}, '', '')
            if row is not None:
                ours[row[3]] = dict(zip(CROSSCHECK_KINDS, (row[4], row[6], row[8], row[9], row[10], row[11])))
        # 補返嚟嘅 row 唔攞嚟對（同自己對一定啱）
        cur.execute('SELECT icao, flight, alt_baro, gs, track, lat, lon FROM sightings_raw '
                    'WHERE seen_at = %s AND raw_json NOT LIKE %s', (seen_at, _GAP_FILL_MARK))
        live = cur.fetchall()
        for row in live:
            mine = ours.get(row[0])
            if mine is None:
                continue
            compared += 1
            for kind, theirs in zip(CROSSCHECK_KINDS, row[1:]):
                if mine[kind] is None or theirs is None:
                    continue
                tally[kind][1] += 1
                tally[kind][0] += bool(_close(kind, mine[kind], theirs))
        if cycle_ts - times[0] >= LOOKBACK_SECONDS:         # 呢輪之前有齊 55 秒快照先比
            target = Target(datetime.fromtimestamp(cycle_ts, UTC))
            feed_targets([target], snapshots)
            if target.usable:
                built = {row[3] for row in target.rows('', '')}
                union['live_rows'] += len(live)
                union['union_rows'] += len(built)
                union['union_common'] += len(built.intersection(row[0] for row in live))
    if not compared:
        return None
    return {'compared': compared, **{kind: f'{same}/{total}' for kind, (same, total) in tally.items()}, **union}


def crosscheck_verdict(result):
    """True = 每欄都對得上；False = 有欄對唔上；None = 數據太少，判斷唔到。"""
    if not result or result['compared'] < CROSSCHECK_MIN_COMPARED:
        return None
    enough = True
    for kind in CROSSCHECK_KINDS:
        same, total = (int(x) for x in result[kind].split('/'))
        if total < 5:
            enough = False       # 呢欄有得比嘅架次太少，今次唔可以話「全部對過」
        elif same / total < CROSSCHECK_MIN_SHARE:
            return False
    return True if enough else None


def selftest(names, fetch, base, now, receiver=None, cur=None):
    """讀最新嘅封口 chunk，睇格式仲啱唔啱。回一個可以印出嚟嘅 dict（冇地址、冇座標）。

    report['ok']：True = 格式啱；False = 唔啱 / 讀唔到；None = 判斷唔到（成個 chunk 冇飛機）。
    report['crosschecked']：True = 今次同 DB 對過數兼對得上。
    """
    stamped = sorted((chunk_epoch(n), n) for n in names if chunk_epoch(n) is not None)
    unstamped = sorted(n for n in names if chunk_epoch(n) is None)
    report = {
        'chunks': len(stamped),
        'other_files': unstamped[:4] + (['…'] if len(unstamped) > 4 else []),
        'span_hours': round((stamped[-1][0] - stamped[0][0]) / 3600, 1) if len(stamped) > 1 else 0,
        'ok': None, 'crosschecked': False,
    }
    if not stamped:
        return {**report, 'ok': False, 'error': 'chunks.json 入面冇 chunk_<時間>.gz'}
    snapshots, sealed_at = [], None
    for epoch, name in reversed(stamped[-SELFTEST_MAX_CHUNKS:]):
        try:
            candidate = parse_chunk(fetch(base + name))
        except GapFillError as e:
            if e.not_found:         # 啱啱俾接收機輪走咗
                continue
            raise
        snapshots, sealed_at = candidate, epoch
        if any(aircraft for _, aircraft in snapshots):
            break
    if not any(aircraft for _, aircraft in snapshots):
        return {**report, 'note': '最新幾個 chunk 都冇飛機，判斷唔到格式'}
    times = [s[0] for s in snapshots]
    entries = [e for _, aircraft in snapshots for e in aircraft]
    plausible = sum(fields_plausible(aircraft, receiver) for _, aircraft in snapshots)
    report.update({
        'snapshots': len(snapshots),
        'interval_s': round(statistics.median(b - a for a, b in zip(times, times[1:])), 1) if len(times) > 1 else None,
        'newest_age_s': round(now.timestamp() - times[-1]),
        'name_minus_last_s': round(sealed_at - times[-1], 1),
        'aircraft_max': max(len(aircraft) for _, aircraft in snapshots),
        'entry_shapes': sorted({f'array[{len(e)}]' if isinstance(e, list) else type(e).__name__
                                for e in entries})[:6],
        'plausible': f'{plausible}/{len(snapshots)}',
    })
    if plausible < 0.9 * len(snapshots):
        return {**report, 'ok': False, 'error': '欄位唔似預期（hex / 類型 / 經緯度對唔上）'}
    checked = crosscheck(snapshots, cur) if cur is not None else None
    verdict = crosscheck_verdict(checked)
    report['crosscheck'] = checked
    if verdict is False:
        return {**report, 'ok': False, 'error': '同 DB 入面正常 ingest 嘅數對唔上（欄位次序變咗？）'}
    return {**report, 'ok': True, 'crosschecked': verdict is True}


def selftest_problem(state):
    """畀 healthcheck_alert：自我檢查連續失敗夠次數就回問題描述。"""
    result = state.get('selftest') or {}
    if result.get('ok') is not False or (result.get('fails') or 0) < SELFTEST_ALERT_FAILS:
        return None
    return f"補缺口用嘅接收機歷史快照讀唔到 / 格式唔啱（{str(result.get('error') or '?')[:80]}）· ingest 斷咗嘅分鐘補唔返"


def _selftest_due(state, now):
    """今日未成功做過就要做；失敗 / 判斷唔到嘅重試節奏睇 SELFTEST_* 常數。"""
    test = state['selftest']
    if test.get('ok') is True and test.get('day') == now.date().isoformat():
        return False
    failing_fast = test.get('ok') is False and (test.get('fails') or 0) < SELFTEST_ALERT_FAILS
    try:
        waited = (now - datetime.fromisoformat(state['selftest_tried_at'])).total_seconds()
    except (KeyError, ValueError, TypeError):
        return True
    return waited >= (CYCLE_SECONDS / 2 if failing_fast else SELFTEST_RETRY_SECONDS)


def can_fill(state):
    """fill 模式真係寫入嘅條件：最近一次自我檢查過咗，兼且曾經同 DB 對過數。"""
    return state['selftest'].get('ok') is True and bool(state.get('crosschecked_at'))


def status_line(config, state):
    """畀 src/healthcheck.py 印嘅一行。"""
    mode = (config.get('gap_fill') or {}).get('mode') or 'off'
    if mode not in ('dry-run', 'fill'):
        return '補缺口: 未開（config gap_fill.mode）'
    test = state.get('selftest') or {}
    if test.get('ok') is True:
        checked = f"自我檢查 OK（{test.get('day')}）"
    elif test.get('ok') is False:
        checked = f"自我檢查失敗 {test.get('fails')} 次：{str(test.get('error'))[:60]}"
    else:
        checked = '自我檢查未有結論'
    if mode == 'fill' and not can_fill(state):
        checked += '，未同 DB 對過數所以暫時唔寫入'
    counts = {}
    for result in state.get('done', {}).values():
        counts[result] = counts.get(result, 0) + 1
    labels = {'filled': '補咗', 'existing': '本身有', 'missing': '接收機冇', 'rejected': '格式唔啱', 'dry-run': '試行'}
    recent = '、'.join(f'{labels.get(k, k)} {v}' for k, v in sorted(counts.items())) or '冇缺口'
    waiting = f"，等緊補 {len(state['pending_days'])} 日" if state.get('pending_days') else ''
    tag = '警告' if selftest_problem(state) else 'OK'
    return f'補缺口: {tag} {mode}，{checked}；近 8 小時：{recent}（每項 = 一分鐘）{waiting}'


# ---------------------------------------------------------------- 主流程

def run(config, now=None, fetch=http_get, connect_db=None, log_path=INGEST_LOG, state_path=STATE_PATH,
        clock=time.monotonic, out=print):
    """做一輪。冇嘢做就靜靜哋返回 None；有做嘢就印 JSON 行兼回個 summary。"""
    mode = (config.get('gap_fill') or {}).get('mode') or 'off'
    if mode not in ('dry-run', 'fill'):
        return None
    now = now or datetime.now(UTC)
    started = clock()
    state = load_state(state_path)
    prune_done(state, now)

    todo = [t for t in find_targets(read_cycles(tail_lines(log_path)), now) if not is_done(state, t, mode)]
    test_due = _selftest_due(state, now)
    if not todo and not test_due:
        if 'pending_days' in state or 'quiet' in state:
            for key in ('pending_days', 'pending_at', 'quiet'):
                state.pop(key, None)
            save_state(state, state_path)
        return None

    rx = config.get('receiver') or {}
    receiver = (rx['lat'], rx['lon']) if _number(rx.get('lat')) is not None and _number(rx.get('lon')) is not None else None
    summary = {'event': 'gap_fill', 'mode': mode, 'at': iso(now), 'targets': len(todo), 'filled': 0, 'rows': 0,
               'existing': 0, 'missing': 0, 'rejected': 0, 'errors': 0}

    def emit(line):
        out(json.dumps(line, ensure_ascii=False), flush=True)

    conn = None
    try:
        names, base, blocked = None, None, None
        try:
            base = chunk_base((config.get('source') or {}).get('aircraft_json_url'))
            names = chunk_names(load_json(fetch(base + 'chunks.json')))
        except GapFillError as e:
            blocked = f'chunks.json：{e}'
            _record_selftest(state, now, {'ok': False, 'error': blocked}, emit)

        if names is not None and test_due:
            conn = connect_db() if connect_db else None
            try:
                report = selftest(names, fetch, base, now, receiver, conn.cursor() if conn else None)
            except GapFillError as e:
                report = {'ok': False, 'error': str(e)}
            _record_selftest(state, now, report, emit)

        if todo:
            if blocked is None and mode == 'fill' and not can_fill(state):
                blocked = '自我檢查未過（或者未同 DB 對過數），唔寫入'
            if blocked is None:
                if conn is None and connect_db:
                    conn = connect_db()
                _fill(config, mode, todo, names, base, fetch, conn, receiver, state, summary, started, clock)
            else:
                summary['blocked'] = blocked
            left = [t for t in todo if not is_done(state, t, mode)]
            summary.update(pending=len(left), first=iso(todo[0]), last=iso(todo[-1]))
            if left and mode == 'fill':
                state['pending_days'] = sorted({t.date().isoformat() for t in left})
                state['pending_at'] = iso(now)
            else:
                state.pop('pending_days', None)
                state.pop('pending_at', None)
            if _worth_printing(state, summary, now):
                emit(summary)
    finally:
        if conn is not None:
            conn.close()
        save_state(state, state_path)
    return summary


def _record_selftest(state, now, report, emit):
    """記低自我檢查結果。判斷唔到（ok None）唔改上次嘅結論，淨係記低試過。"""
    previous = state['selftest']
    state['selftest_tried_at'] = iso(now)
    if report.get('ok') is None:
        if previous.get('note') != report.get('note'):
            emit({'event': 'gap_fill_selftest', 'at': iso(now), **report})
        previous['note'] = report.get('note')
        return
    if report['ok']:
        state['selftest'] = {**report, 'day': now.date().isoformat(), 'at': iso(now), 'fails': 0}
        if report.get('crosschecked'):
            state['crosschecked_at'] = iso(now)
        emit({'event': 'gap_fill_selftest', 'at': iso(now), **report})
        return
    fails = (previous.get('fails') or 0) + 1 if previous.get('ok') is False else 1
    state['selftest'] = {**report, 'at': iso(now), 'fails': fails}
    if fails == 1 or fails == SELFTEST_ALERT_FAILS or previous.get('error') != report.get('error'):
        emit({'event': 'gap_fill_selftest', 'at': iso(now), 'fails': fails, **report})


def _worth_printing(state, summary, now):
    """有進展一定印；原地踏步（補唔到）就同一個狀況隔 QUIET_SECONDS 先再印，費事每分鐘洗版。"""
    progressed = summary['filled'] + summary['existing'] + summary['missing'] + summary['rejected']
    signature = [summary['targets'], summary.get('blocked'), summary['errors']]
    quiet = state.get('quiet') or {}
    try:
        recent = (now - datetime.fromisoformat(quiet['at'])).total_seconds() < QUIET_SECONDS
    except (KeyError, ValueError, TypeError):
        recent = False
    if not progressed and recent and quiet.get('signature') == signature:
        return False
    if progressed:
        state.pop('quiet', None)
    else:
        state['quiet'] = {'at': iso(now), 'signature': signature}
    return True


def _fill(config, mode, todo, names, base, fetch, conn, receiver, state, summary, started, clock):
    targets = [Target(t) for t in todo]
    # 逐個目標揀要用嘅 chunk：兩個缺口隔幾個鐘嘅話，中間嗰啲唔使下載
    needs = [pick_chunks(names, target.ts - LOOKBACK_SECONDS, target.ts) for target in targets]
    wanted = list(dict.fromkeys(name for group in needs for name in group))
    unread = set()           # 讀唔到 / 未輪到讀嘅 chunk：用到佢哋嘅目標今輪唔處理
    for name in wanted:
        if clock() - started > TIME_BUDGET_SECONDS:
            unread.add(name)
            continue
        try:
            feed_targets(targets, parse_chunk(fetch(base + name)), receiver)
        except GapFillError as e:
            if e.not_found:      # 俾接收機輪走咗：嗰段真係冇晒，唔係讀唔到
                continue
            summary['errors'] += 1
            unread.add(name)
    summary['chunks'] = len(wanted)

    receiver_name = (config.get('receiver') or {}).get('name') or ''
    source_name = (config.get('source') or {}).get('name') or ''
    final = mode == 'fill'
    detail = []
    cur = conn.cursor() if conn is not None else None
    for target, group in zip(targets, needs):
        if clock() - started > TIME_BUDGET_SECONDS:
            break
        if unread.intersection(group):
            continue                         # 資料未齊：下一輪成個目標再嚟，唔好補一半
        key = iso(target.when)
        if not target.usable:
            # 有快照但欄位唔似樣 → 唔寫；乜都冇 → 接收機嗰陣都冇資料
            result = 'rejected' if target.bad else 'missing'
        else:
            rows = target.rows(receiver_name, source_name)
            if cur is not None and has_rows_near(cur, target.anchor):
                result = 'existing'
            else:
                if final:
                    if rows:
                        cur.executemany(INSERT_SQL, rows)
                    conn.commit()
                result = 'filled'
                summary['rows'] += len(rows)
            detail.append({'target': key, 'seen_at': iso_ts(target.anchor), 'snapshots': target.used,
                           'rows': len(rows), 'result': result})
        summary[result] += 1
        state['done'][key] = result if final else 'dry-run'
    if not final:
        summary['detail'] = detail[:20]


def main():
    config = json.loads((BASE_DIR / 'src' / 'config.json').read_text(encoding='utf-8'))
    from db import connect
    run(config, connect_db=connect)


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        # 補缺口係錦上添花：出事印一行交返非 0，pipeline 當 lenient step 照行落去。
        # 淨係自己嘅 GapFillError 先印內容（保證冇地址）；其他 exception 嘅訊息可能帶住 URL。
        detail = f': {e}' if isinstance(e, GapFillError) else ''
        print(f'gap_fill ERROR: {type(e).__name__}{detail}', file=sys.stderr)
        sys.exit(1)

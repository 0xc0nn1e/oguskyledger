"""接收機 `globe_history` heatmap 嘅本機鏡像：路徑、狀態檔、讀取（冇 Django import）。

佈局同接收機一樣，檔案內容原封不動（gzip）：

    data/globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf   NN = 00–47，一個 UTC 半小時一個檔
    data/globe_history/mirror-state.json               檔案系統推唔到嘅嘢（邊啲 slot 接收機本身冇）
    data/globe_history/.sync.lock                      防兩個 sync 同時跑

檔案系統係唯一真源：一個 slot「搞掂」= 檔案存在，或者喺狀態檔嘅 `absent`／`bad` 入面。
檔案一寫入就唔會再改（`write_slot` 見到已有檔就唔寫），所以讀嗰邊唔使鎖。
抄檔嗰邊喺 `globe_sync.py`，解碼喺 `globe_heatmap.py`。
"""

import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tracking.services import globe_heatmap

MIRROR_DIR = Path(__file__).resolve().parents[2] / 'data' / 'globe_history'
STATE_NAME = 'mirror-state.json'
STATE_VERSION = 1
LOCK_NAME = '.sync.lock'
SLOTS_PER_DAY = 48
SLOT = timedelta(minutes=30)
SETTLE = timedelta(minutes=10)        # slot 完結後等幾耐先去攞（接收機係完結後幾秒一次過寫好）
ABSENT_AFTER = timedelta(hours=36)    # 404 要過咗呢個時間先當「接收機本身冇」，之前當「未出」
UTC = timezone.utc
_SLOT_FILE = re.compile(r'^(\d\d)\.bin\.ttf$')
_DAY_GLOB = '[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]/heatmap'


def _root(root):
    return Path(root) if root is not None else MIRROR_DIR


# ---------------------------------------------------------------- 路徑 / slot

def day_dir(day, root=None):
    return _root(root) / f'{day:%Y}' / f'{day:%m}' / f'{day:%d}' / 'heatmap'


def slot_path(day, slot, root=None):
    return day_dir(day, root) / f'{slot:02d}.bin.ttf'


def slot_start(day, slot):
    """slot 開始時間（UTC aware）。"""
    return datetime(day.year, day.month, day.day, tzinfo=UTC) + slot * SLOT


def slot_of(dt):
    """一個時間屬於邊日（UTC）邊個 slot。"""
    dt = dt.astimezone(UTC)
    return dt.date(), (dt.hour * 60 + dt.minute) // 30


def have_slots(day, root=None):
    """嗰日已經有檔嘅 slot（set of int）；淨係認 `NN.bin.ttf`。"""
    try:
        names = os.listdir(day_dir(day, root))
    except OSError:
        return set()
    found = set()
    for name in names:
        m = _SLOT_FILE.match(name)
        if m and int(m.group(1)) < SLOTS_PER_DAY:
            found.add(int(m.group(1)))
    return found


def mirror_days(root=None):
    """有最少一個檔嘅日子，由舊到新。"""
    days = []
    for path in _root(root).glob(_DAY_GLOB):
        try:
            day = datetime(int(path.parts[-4]), int(path.parts[-3]), int(path.parts[-2])).date()
        except ValueError:
            continue
        if have_slots(day, root):
            days.append(day)
    return sorted(days)


def day_signature(day, root=None):
    """嗰日啲檔嘅指紋 `[檔數, 總 byte, 最新 mtime_ns]`：衍生資料（覆蓋圖、年度回顧）靠佢知要唔要重算。"""
    count = size = newest = 0
    for slot in sorted(have_slots(day, root)):
        try:
            st = slot_path(day, slot, root).stat()
        except OSError:
            continue
        count += 1
        size += st.st_size
        newest = max(newest, st.st_mtime_ns)
    return [count, size, newest]


# ---------------------------------------------------------------- 狀態檔

def empty_state():
    return {'version': STATE_VERSION, 'absent': {}, 'bad': {}}


def load_state(root=None):
    """讀狀態檔；唔見／壞咗／版本唔啱就當空（最多係再問一次接收機邊啲 slot 冇）。"""
    try:
        state = json.loads((_root(root) / STATE_NAME).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return empty_state()
    if (not isinstance(state, dict) or state.get('version') != STATE_VERSION
            or not isinstance(state.get('absent'), dict) or not isinstance(state.get('bad'), dict)):
        return empty_state()
    return state


def save_state(state, root=None):
    """原子寫入（同目錄暫存檔 + fsync + `os.replace`）。"""
    base = _root(root)
    base.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=base, prefix='.mirror-state-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(state, fh, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, base / STATE_NAME)
    finally:
        _unlink_quietly(tmp)


def _unlink_quietly(path):
    """暫存檔善後：`os.replace` 成功之後佢已經唔喺度，所以唔見咗唔當錯。"""
    try:
        os.unlink(path)
    except OSError:
        pass


def settled_slots(state, day, include_bad=True):
    """嗰日唔使再去攞嘅 slot：接收機本身冇（`absent`），或者攞到但唔合格（`bad`）。"""
    key = day.isoformat()
    out = set()
    for slot in state['absent'].get(key) or ():
        if isinstance(slot, int):
            out.add(slot)
    if include_bad:
        for slot in state['bad'].get(key) or {}:
            if str(slot).isdigit():
                out.add(int(slot))
    return out


def write_slot(day, slot, body, root=None):
    """將一個 slot 嘅 gzip bytes 寫入鏡像；已經有檔就唔寫（永遠唔覆寫）。回檔案路徑。"""
    final = slot_path(day, slot, root)
    if final.exists():
        return final
    final.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=final.parent, prefix=f'.{slot:02d}-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, final)
    finally:
        _unlink_quietly(tmp)
    return final


def cleanup_tmp(root=None):
    """清走上次寫到一半留低嘅暫存檔（要攞住 sync lock 先好 call）。回清咗幾多個。"""
    removed = 0
    base = _root(root)
    for path in list(base.glob(f'{_DAY_GLOB}/.*.tmp')) + list(base.glob('.mirror-state-*.tmp')):
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def plan_slots(now, start_date, state, root=None, retry_bad=False):
    """要去接收機攞嘅 `(day, slot)`：由新到舊逐日，一日入面由細到大。

    淨係計完結咗最少 `SETTLE` 嘅 slot；已經有檔、或者記低咗 `absent`／`bad` 嘅唔再攞
    （`retry_bad` 會再試 `bad`）。唔會早過 `start_date`。
    """
    limit = now.astimezone(UTC) - SETTLE
    limit = limit.replace(minute=limit.minute - limit.minute % 30, second=0, microsecond=0)
    day = limit.date()
    while day >= start_date:
        skip = have_slots(day, root) | settled_slots(state, day, include_bad=not retry_bad)
        for slot in range(SLOTS_PER_DAY):
            if slot_start(day, slot) + SLOT > limit:
                break
            if slot not in skip:
                yield day, slot
        day -= timedelta(days=1)


def complete_days(root=None, state=None):
    """48 格全部搞掂（有檔，或者接收機本身冇）而且最少有一個檔嘅日子，由舊到新。"""
    if state is None:
        state = load_state(root)
    done = []
    for day in mirror_days(root):
        if len(have_slots(day, root) | settled_slots(state, day)) >= SLOTS_PER_DAY:
            done.append(day)
    return done


def mirror_extent(root=None):
    """鏡像而家覆蓋嘅範圍：`(最早一日, 最新一個檔嘅完結時間, 日數, 檔數)`；冇檔就 `(None, None, 0, 0)`。"""
    days = mirror_days(root)
    if not days:
        return None, None, 0, 0
    files = sum(len(have_slots(day, root)) for day in days)
    newest_end = slot_start(days[-1], max(have_slots(days[-1], root))) + SLOT
    return days[0], newest_end, len(days), files


def mirror_problem(state, now, max_lag_hours):
    """鏡像落後太多就回問題描述（healthcheck 用），正常回 None。"""
    hint = '查 django-maintenance.log 嘅 globe_history'
    try:
        newest = datetime.fromisoformat(state.get('newest_end') or '')
    except ValueError:
        return f'接收機歷史鏡像未有任何檔 · {hint}'
    lag_hours = (now - newest).total_seconds() / 3600
    if lag_hours <= max_lag_hours:
        return None
    return f'接收機歷史鏡像落後 {lag_hours:.0f} 小時（最新 {newest:%Y-%m-%d %H:%M} UTC）· {hint}'


_FIRST_DAY_CACHE = {}


def first_day(root=None):
    """鏡像最早一日（`date`）；未有鏡像回 None。

    由狀態檔讀（sync 每次完結都會寫），同一個 process 入面狀態檔 mtime 冇變就唔再讀：web 每個 request 都會問。
    """
    path = _root(root) / STATE_NAME
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return None
    cached = _FIRST_DAY_CACHE.get(str(path))
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]
    try:
        value = datetime.strptime(load_state(root).get('first_day') or '', '%Y-%m-%d').date()
    except ValueError:
        value = None
    _FIRST_DAY_CACHE[str(path)] = (mtime_ns, value)
    return value


# ---------------------------------------------------------------- 讀取

def read_slot(day, slot, root=None):
    """一個 slot 解壓後嘅 bytes；冇檔（或者讀唔到）回 None；檔壞咗 raise `HeatmapFormatError`。"""
    try:
        body = slot_path(day, slot, root).read_bytes()
    except OSError:
        return None
    return globe_heatmap.gunzip(body)


def slots_between(start, end):
    """同 `[start, end]` 有交集嘅 slot，順時間。"""
    day, slot = slot_of(start)
    cur = slot_start(day, slot)
    end = end.astimezone(UTC)
    out = []
    while cur <= end:
        out.append(slot_of(cur))
        cur += SLOT
    return out


def _iso(ts):
    """同 `sightings_raw.seen_at` 一樣嘅寫法：32 個字、6 位微秒、`+00:00`。"""
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec='microseconds')


def track(icao, start, end, root=None):
    """一架機喺 `[start, end]` 嘅位置點（15 秒一格）同讀取情況。

    回 `(points, info)`：points 係 `[{'ts', 'alt', 'gs', 'lat', 'lon'}]`（同 `query_aircraft_track`
    一樣嘅形狀，順時間）；info 係 `{'slots': 窗口有幾多個 slot, 'files': 當中幾多個有檔}`。
    壞檔當冇檔，唔會 raise。
    """
    slots = slots_between(start, end)
    info = {'slots': len(slots), 'files': 0}
    points = []
    want = globe_heatmap.hex_key(icao)
    if want is None:
        return points, info
    low, high = start.timestamp(), end.timestamp()
    for day, slot in slots:
        try:
            raw = read_slot(day, slot, root)
        except globe_heatmap.HeatmapFormatError:
            raw = None
        if raw is None:
            continue
        info['files'] += 1
        for ts, _key, lat, lon, alt_ft, gs_kt, _ground, _kind in globe_heatmap.positions(raw, want):
            if low <= ts <= high:
                points.append({'ts': ts, 'alt': alt_ft, 'gs': gs_kt, 'lat': lat, 'lon': lon})
    points.sort(key=lambda p: p['ts'])
    for p in points:
        p['ts'] = _iso(p['ts'])
    return points, info


def day_raws(day, root=None):
    """嗰日每個有檔嘅 slot 解壓後嘅 bytes，順 slot 次序；壞檔跳過。"""
    for slot in sorted(have_slots(day, root)):
        try:
            raw = read_slot(day, slot, root)
        except globe_heatmap.HeatmapFormatError:
            continue
        if raw is not None:
            yield raw


def iter_positions(start, end, root=None):
    """`[start, end]` 入面所有飛機嘅位置（批量用）；tuple 同 `globe_heatmap.positions()` 一樣。"""
    low, high = start.timestamp(), end.timestamp()
    for day, slot in slots_between(start, end):
        try:
            raw = read_slot(day, slot, root)
        except globe_heatmap.HeatmapFormatError:
            continue
        if raw is None:
            continue
        for row in globe_heatmap.positions(raw):
            if low <= row[0] <= high:
                yield row

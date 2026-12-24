"""接收機（readsb）`globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf` 嘅解碼。

純函數、淨係用 stdlib、冇 Django import：web、management command 同 `analysis/` 都用得。

格式（對過 readsb `globe_index.c` 嘅 `handleHeatmap`）：gzip 包住一串 16 byte little-endian 記錄
`int32 hex, int32 lat, int32 lon, int16 alt, int16 gs`，一個檔 = 一個 UTC 半小時。

1. **Index**：檔頭每個時間片一筆（`hex` = 嗰個時間片標記喺檔入面第幾筆，其餘欄係 0）。
   第一個標記之前嘅筆全部係 index，唔係位置。
2. **時間片標記**：`hex == MAGIC`；`lat`／`lon` = 時間片開始（epoch 毫秒）嘅高／低 32 bit；`alt` = 間隔毫秒。
3. **Info 筆**：`lat >= INFO_FLAG`；`lat` 低 16 bit = squawk 嘅十進位數字，跟住 8 byte 係 callsign。
4. **位置筆**：`hex` 低 24 bit = ICAO 地址、bit 24 = 非 ICAO 地址（DB 入面 `~` 開頭）、bit 27–31 = 地址類型；
   `lat`／`lon` = 度 × 1e6；`alt` = 高度 ÷ 25 ft（-123 = 地面、-124 = 冇高度）；`gs` = 節 × 10（-1 = 無效）。

每架機每個時間片最多一筆位置，所以時間解像度就係時間片（呢部接收機係 15 秒）。高度通常係氣壓高度，
氣壓高度無效嗰陣 readsb 會用幾何高度，喺檔入面分唔到邊種。
"""

import struct
import zlib

RECORD = struct.Struct('<iiihh')
ENTRY_SIZE = RECORD.size
MAGIC = 0x0E7F7C9D
INFO_FLAG = 1 << 30
ADDR_MASK = 0xFFFFFF
NON_ICAO = 1 << 24
KEY_MASK = NON_ICAO | ADDR_MASK
ALT_GROUND, ALT_UNKNOWN, GS_INVALID, ALT_STEP_FT = -123, -124, -1, 25
SLOT_SECONDS = 1800
# 一個檔解壓後正常係 15–25 KB；封頂防止壞檔／惡意檔食晒記憶體
MAX_RAW_BYTES = 32 * 1024 * 1024
GZIP_MAGIC = b'\x1f\x8b'
_HEX_DIGITS = frozenset('0123456789abcdef')


class HeatmapFormatError(ValueError):
    """唔係合格嘅 heatmap 檔（gzip 壞咗、長度唔啱、時間片唔屬於嗰個半小時）。"""


def inflate(data):
    """解壓 gzip（zlib 會驗埋 CRC 同長度）；唔完整、壞咗或者解壓後太大就 raise。"""
    out = []
    total = 0
    rest = bytes(data)
    if not rest:
        raise HeatmapFormatError('空檔')
    try:
        while rest:
            d = zlib.decompressobj(wbits=31)
            chunk = d.decompress(rest, MAX_RAW_BYTES - total + 1)
            total += len(chunk)
            if total > MAX_RAW_BYTES:
                raise HeatmapFormatError('解壓後太大')
            if not d.eof:
                raise HeatmapFormatError('gzip 唔完整')
            out.append(chunk)
            rest = d.unused_data
    except zlib.error:
        raise HeatmapFormatError('gzip 壞咗') from None
    return b''.join(out)


def gunzip(data):
    """解壓一個 heatmap 檔，回未壓縮 bytes；長度要係 16 嘅倍數。"""
    raw = inflate(data)
    check_length(raw)
    return raw


def check_length(raw):
    if len(raw) < ENTRY_SIZE or len(raw) % ENTRY_SIZE:
        raise HeatmapFormatError(f'長度 {len(raw)} 唔係 {ENTRY_SIZE} 嘅倍數')


def hex_key(icao):
    """'abc123' → 0xabc123；'~abc123' → NON_ICAO | 0xabc123；唔啱格式回 None。"""
    text = (icao or '').strip().lower()
    flag = 0
    if text.startswith('~'):
        flag, text = NON_ICAO, text[1:]
    if len(text) != 6 or not _HEX_DIGITS.issuperset(text):
        return None
    return flag | int(text, 16)


def icao_str(key):
    """`hex_key` 嘅反向：同 DB `icao` 欄一樣嘅寫法（細楷，非 ICAO 地址帶 `~`）。"""
    return ('~' if key & NON_ICAO else '') + f'{key & ADDR_MASK:06x}'


def _marker_ts(lat, lon):
    return (((lat & 0xFFFFFFFF) << 32) | (lon & 0xFFFFFFFF)) / 1000.0


def positions(raw, want=None):
    """逐個位置出 `(ts, key, lat, lon, alt_ft, gs_kt, ground, addrtype)`，順檔案次序（即係順時間）。

    ts：時間片開始（epoch 秒）；key：`hex_key` 嗰種整數；alt_ft／gs_kt 冇就 None；
    want 有畀就淨係出嗰架機。座標超出範圍嘅筆會跳過。
    """
    ts = None
    for hx, lat, lon, alt, gs in RECORD.iter_unpack(raw):
        if hx == MAGIC:
            ts = _marker_ts(lat, lon)
            continue
        if ts is None or lat >= INFO_FLAG:
            continue
        key = hx & KEY_MASK
        if want is not None and key != want:
            continue
        if not (-90_000_000 <= lat <= 90_000_000 and -180_000_000 <= lon <= 180_000_000):
            continue
        ground = alt == ALT_GROUND
        alt_ft = None if ground or alt == ALT_UNKNOWN else alt * ALT_STEP_FT
        yield (ts, key, lat / 1e6, lon / 1e6, alt_ft, None if gs == GS_INVALID else gs / 10.0,
               ground, (hx >> 27) & 0x1F)


def callsigns(raw, want=None):
    """逐個 info 筆出 `(ts, key, callsign, squawk)`；callsign 去走 NUL 同空格，可以係空字串。"""
    ts = None
    for offset in range(0, len(raw) - ENTRY_SIZE + 1, ENTRY_SIZE):
        hx, lat, lon, _alt, _gs = RECORD.unpack_from(raw, offset)
        if hx == MAGIC:
            ts = _marker_ts(lat, lon)
            continue
        if ts is None or lat < INFO_FLAG:
            continue
        key = hx & KEY_MASK
        if want is not None and key != want:
            continue
        text = raw[offset + 8:offset + 16].split(b'\0', 1)[0].decode('ascii', 'replace').strip()
        yield ts, key, text, f'{(lat - INFO_FLAG) & 0xFFFF:04d}'


def summary(raw):
    """成個檔嘅統計（probe 同驗證用）；唔 raise，index 對唔上只會計入 `index_errors`。"""
    check_length(raw)
    entries = len(raw) // ENTRY_SIZE
    index = []
    slices = positions_n = infos = 0
    first_ts = last_ts = interval_ms = None
    aircraft = set()
    addrtypes = {}
    seen_marker = False
    for hx, lat, lon, alt, _gs in RECORD.iter_unpack(raw):
        if hx == MAGIC:
            seen_marker = True
            slices += 1
            last_ts = _marker_ts(lat, lon)
            if first_ts is None:
                first_ts, interval_ms = last_ts, alt
        elif not seen_marker:
            index.append(hx)
        elif lat >= INFO_FLAG:
            infos += 1
        else:
            positions_n += 1
            aircraft.add(hx & KEY_MASK)
            kind = (hx >> 27) & 0x1F
            addrtypes[kind] = addrtypes.get(kind, 0) + 1
    index_errors = 0
    for pos in index:
        if not 0 <= pos < entries or RECORD.unpack_from(raw, pos * ENTRY_SIZE)[0] != MAGIC:
            index_errors += 1
    return {
        'entries': entries, 'index': len(index), 'index_errors': index_errors, 'slices': slices,
        'positions': positions_n, 'infos': infos, 'aircraft': len(aircraft),
        'first_ts': first_ts, 'last_ts': last_ts, 'interval_ms': interval_ms,
        'addrtypes': {str(k): v for k, v in sorted(addrtypes.items())},
    }


def check_slot(raw, slot_start_ts):
    """驗個檔真係屬於由 slot_start_ts 開始嗰個半小時；回 `summary()`，唔啱就 raise。

    要最少有一個時間片，而且頭尾嘅時間片都喺嗰半小時入面（前後各放寬 60 秒）。
    """
    info = summary(raw)
    if not info['slices']:
        raise HeatmapFormatError('冇時間片標記')
    low, high = slot_start_ts - 60, slot_start_ts + SLOT_SECONDS + 60
    if not (low <= info['first_ts'] < slot_start_ts + SLOT_SECONDS and low <= info['last_ts'] < high):
        raise HeatmapFormatError('時間片唔屬於呢個半小時')
    return info

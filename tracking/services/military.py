"""**美軍**機判定 —— 純 stdlib，**唔好 import Django**。

## 範圍：只認美軍，唔係「所有軍機」

呢度只覆蓋美軍 hex 區段。其他國家嘅軍方同民航共用同一個國家 hex 段
（例如日本 840000–87FFFF 入面自衛隊同 JA 民航機混住），淨靠 hex 分唔到，
要夾埋 registration 格式先得 —— 未做。本 DB 實測就有 2 架非美軍軍機
（荷蘭空軍 480c46、澳洲空軍 7cfa93）唔會被呢個判定認到。

**所以所有 UI label 都要明寫「美軍」而唔可以講「軍機」** —— 講泛稱就等於
話嗰 2 架係民航。想擴大範圍就要先攞到其他國家嘅實據再加入下面個表。

呢個 module 係「邊架機算軍機」嘅唯一真源，四個地方共用：
  - `tracking/services/queries.py`（/details filter、/stats panel）
  - `src/push_rules.py`（push 規則，legacy stdlib script，唔起 Django）
  - `static/js/map.js`（地圖 marker；JS 冇得 import Python，見嗰邊註解）
所以呢度唔可以有 Django import —— legacy script 靠 sys.path 直接 import 呢個檔。

## 點解用 ICAO hex 區段而唔係 operator / callsign

喺呢個 DB 實測（2026-08，2,232 個 pass / 278 架）：
  - hex 區段內：operator 非空嘅全部係 "United States - Air Force"（69 架），
    **零個民航**；其餘 operator 空白。即係準確度接近 100%。
  - 區段外用 operator 撈：只撈到 2 架，而且都唔係美軍（荷蘭、澳洲空軍）。
    即係漏網率極低。
  - Callsign 印證：KANTO / CNV / RCH / BLCAT / NINJA / MOJO / TREK / TAMA…
    全部係駐日美軍呼號；仲有 `@@@@`、`0000` 呢啲垃圾 callsign。
Operator 靠 enrichment，成日空白；callsign 會變、又有垃圾值。hex 係機身固定
分配，最穩陣，而且唔使查 registry（push 熱路徑慳一次 DB round-trip）。
"""

# 已知軍用 ICAO 24-bit 區段。key 會出現喺 UI 同 push 規則值度，改名要一齊改。
# 只放有實據嘅：美軍區段係公開分配（A00000–AFFFFF 係美國，尾段畀軍方），
# 而且喺本 DB 驗證過零誤中。其他國家（例如自衛隊）同民航共用 hex 段，
# 淨靠 hex 分唔到，要夾埋 registration 格式先得 —— 未做，唔好亂加。
MILITARY_HEX_RANGES = {
    'US': (0xADF7C8, 0xAFFFFF),
}


def military_tag(icao):
    """回軍方代號（例如 'US'），唔係軍機就回 None。

    icao 收 hex string（大細楷都得）。壞值一律當唔係軍機，唔好拋錯 ——
    呢個 function 行喺 ingest push 熱路徑同每個 map marker 上面。
    """
    if not icao:
        return None
    try:
        n = int(str(icao).strip(), 16)
    except (TypeError, ValueError):
        return None
    for tag, (lo, hi) in MILITARY_HEX_RANGES.items():
        if lo <= n <= hi:
            return tag
    return None


def is_military(icao):
    return military_tag(icao) is not None


def sql_military_condition(col='icao'):
    """回一段 SQL 條件（唔帶參數），畀 query 直接夾落 WHERE。

    用 CONV(col,16,10) 而唔係 string 比較：icao 存 hex string，
    字典序同數值序唔一致（例如 'ae' > 'adf7c8' 但長度唔同會出事）。
    區段值由上面個 dict 生成，唔會同 Python 側行為脫節。
    """
    parts = [f'(CONV({col},16,10) BETWEEN {lo} AND {hi})'
             for lo, hi in MILITARY_HEX_RANGES.values()]
    return '(' + ' OR '.join(parts) + ')'

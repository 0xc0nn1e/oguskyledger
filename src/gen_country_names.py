"""由 VRS standing-data（CC0）重新產生 src/country_names.py 入面嘅 COUNTRIES 同 ICAO_BLOCKS。

用法（-I：唔好由資料目錄載入 code）：
  python -I src/gen_country_names.py <vrs clone 根目錄> > /tmp/tables.py
再將輸出嘅兩個表貼返入 src/country_names.py（「以下兩個表由 … 產生」嗰段），跑 test。

clone 要有 code-blocks/schema-01 同 countries/schema-01。data/vrs-standing-data/ 係 sparse checkout，
預設冇呢兩個路徑，要另外 clone 或者用 `git sparse-checkout add code-blocks countries` 加返。
中文名攞自而家嘅 country_names.COUNTRIES：VRS 出咗新嘅 ISO 碼就會停低講缺邊個，補咗中文名先再行。
"""
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from country_names import COUNTRIES  # noqa: E402

# VRS 特別碼：XA = ICAO 自用位址、ZZ = 未分配／未知 → 唔使存，搵唔到就係「未知」
UNKNOWN_ISO2 = {'XA', 'ZZ'}

root = Path(sys.argv[1])
zh = {iso: names[1] for iso, names in COUNTRIES.items()}

names = {}
with (root / 'countries/schema-01/countries.csv').open(encoding='utf-8-sig', newline='') as f:
    for r in csv.DictReader(f):
        names[r['ISO'].strip()] = r['Name'].strip()

rows = set()
with (root / 'code-blocks/schema-01/code-blocks.csv').open(encoding='utf-8-sig', newline='') as f:
    for r in csv.DictReader(f):
        rows.add((int(r['Start'], 16), int(r['Finish'], 16), r['CountryISO2'].strip()))


def container(b, pool):
    """包住 b 嘅最細一格（唔計自己）。"""
    best = None
    for s, e, iso in pool:
        if (s, e) != (b[0], b[1]) and s <= b[0] and b[1] <= e:
            if best is None or (e - s) < (best[1] - best[0]):
                best = (s, e, iso)
    return best


# 1) 同外層同一個國家嘅細格冇用（VRS 用嚟分軍／民），刪走
keep = [b for b in rows if (c := container(b, rows)) is None or c[2] != b[2]]
# 2) 未知同 ICAO 自用唔使存
keep = [b for b in keep if b[2] not in UNKNOWN_ISO2]
# 3) 本 DB 實測修正：0x789000–0x789FFF 入面有登記號嘅機全部係 B-H/K/L（香港），VRS 呢段寫 CN
keep.append((0x789000, 0x789FFF, 'HK'))
keep = sorted(set(keep), key=lambda x: (x[1] - x[0], x[0]))   # 細範圍行先：第一個中就係最細嗰格

missing = sorted({b[2] for b in keep} - set(zh))
if missing:
    sys.exit(f'COUNTRIES 缺中文名：{missing}')

out = []
out.append('# --- 以下兩個表由 gen_country_names.py 產生（VRS standing-data，CC0），唔好人手改 ---')
out.append('# ISO2 → (VRS 英文名, 繁體中文名)')
out.append('COUNTRIES = {')
for iso in sorted(zh):
    out.append(f'    {iso!r}: ({names.get(iso, COUNTRIES[iso][0])!r}, {zh[iso]!r}),')
out.append('}')
out.append('')
out.append('# ICAO 24-bit 位址區段 (start, end, ISO2)，按範圍由細到大排：第一個包住個位址嘅就係答案')
out.append('ICAO_BLOCKS = (')
line = '   '
for s, e, iso in keep:
    item = f' (0x{s:06X}, 0x{e:06X}, {iso!r}),'
    if len(line) + len(item) > 110:
        out.append(line)
        line = '   '
    line += item
out.append(line)
out.append(')')
print('\n'.join(out))
print(f'# rows: {len(keep)}', file=sys.stderr)

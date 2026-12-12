"""離線分析共用：路徑、read-only DB、接收機座標、投影、JST、畫圖設定。

用 .venv-analysis 跑（production .venv 冇 pandas / scikit-learn）：
    .venv-analysis/bin/python analysis/<script>.py

輸出全部寫入 data/analysis/（data/ 已經喺 .gitignore），唔會入 git。
接收機座標只喺記憶體用：唔 print、唔寫入任何輸出，圖一律用相對 km。
"""

import json
import sys
from datetime import timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

OUT = ROOT / 'data' / 'analysis'
FIG = OUT / 'figures'
EXTERNAL = OUT / 'external'
RAW_DIR = OUT / 'raw'
PASSES_PATH = OUT / 'passes.parquet'

JST = timezone(timedelta(hours=9))
UTC = timezone.utc

# 每日 pass 數異常低嘅日子（2026-12-12 實測：低過中位數 1,780 嘅 60%）。
# reception.py 會用模型重新判定；其他分析做趨勢前可以先用呢個遮走。
KNOWN_LOW_DAYS = (
    ['2026-04-10', '2026-04-11', '2026-04-26', '2026-05-27', '2026-05-28', '2026-05-31',
     '2026-06-03', '2026-09-21', '2026-10-18']
    + [f'2026-10-{d}' for d in range(28, 32)] + ['2026-11-01', '2026-11-02']
    + [f'2026-11-{d:02d}' for d in range(8, 13)]
)


# ---------------------------------------------------------------- DB

def connect_ro():
    """MySQL 連線，成個 session 設做 read-only：分析 script 寫唔到 DB。"""
    from db import connect
    conn = connect()
    with conn.cursor() as cur:
        cur.execute('SET SESSION TRANSACTION READ ONLY')
    return conn


def query_df(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params or ())
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
    return pd.DataFrame(rows, columns=cols)


# ---------------------------------------------------------------- 接收機同投影

def receiver():
    """(lat, lon)，由 src/config.json 讀。唔好 print 或者寫入輸出。"""
    cfg = json.loads((SRC / 'config.json').read_text(encoding='utf-8'))
    rx = cfg.get('receiver') or {}
    return float(rx['lat']), float(rx['lon'])


def to_local_km(lat, lon, origin=None):
    """經緯度 → 以接收機為原點嘅 (east_km, north_km)。400 km 內 equirectangular 誤差 < 1%。"""
    lat0, lon0 = origin or receiver()
    lat = np.asarray(lat, dtype=float)
    lon = np.asarray(lon, dtype=float)
    x = (lon - lon0) * np.cos(np.radians(lat0)) * 111.320
    y = (lat - lat0) * 110.574
    return x, y


def dist_bearing(lat, lon, origin=None):
    """由接收機睇出去嘅大圓距離（km）同方位（度，北=0、順時針）。"""
    lat0, lon0 = origin or receiver()
    p1, p2 = np.radians(lat0), np.radians(np.asarray(lat, dtype=float))
    dl = np.radians(np.asarray(lon, dtype=float) - lon0)
    a = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    dist = 2 * 6371.0 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))
    brg = np.degrees(np.arctan2(np.sin(dl) * np.cos(p2),
                                np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(dl)))
    return dist, (brg + 360) % 360


def gc_distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dl = np.radians(np.asarray(lon2) - np.asarray(lon1))
    a = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * 6371.0 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))


# ---------------------------------------------------------------- 讀 extract.py 嘅輸出

def load_passes():
    if not PASSES_PATH.exists():
        raise SystemExit('未有 passes.parquet：先跑 analysis/extract.py')
    return pd.read_parquet(PASSES_PATH)


def load_raw(columns=None, months=None):
    files = sorted(RAW_DIR.glob('*.parquet'))
    if months:
        files = [f for f in files if f.stem in set(months)]
    if not files:
        raise SystemExit('未有 raw parquet：先跑 analysis/extract.py')
    return pd.concat([pd.read_parquet(f, columns=columns) for f in files], ignore_index=True)


# ---------------------------------------------------------------- 畫圖（dataviz skill 嘅 reference palette）

SERIES = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647']
SEQ = {100: '#cce3fd', 150: '#b6d5f8', 200: '#9dc8f7', 250: '#84b9f3', 300: '#6aabf1',
       350: '#519ced', 400: '#338ced', 450: '#257de0', 500: '#2370cd', 550: '#1b64be',
       600: '#1757ac', 650: '#0f4a96', 700: '#0e3d7e'}
DIVERGING_NEG, DIVERGING_MID, DIVERGING_POS = '#257de0', '#efefef', '#ec4647'
STATUS = {'good': '#0aac23', 'warning': '#fbb315', 'serious': '#f18a59', 'critical': '#dc3c3d'}
INK, INK2 = '#191919', '#666666'
GRID, AXIS = '#e7e7e7', '#c2c2c2'
MUTED = '#b4b4b4'  # emphasis 圖入面「其餘」嘅灰


def setup_matplotlib():
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        'font.family': ['PingFang HK', 'Heiti TC', 'Arial Unicode MS', 'sans-serif'],
        'font.size': 10,
        'axes.titlesize': 12,
        'axes.titleweight': 'semibold',
        'axes.titlelocation': 'left',
        'axes.titlecolor': INK,
        'axes.labelcolor': INK2,
        'axes.edgecolor': AXIS,
        'axes.linewidth': 1,
        'axes.grid': True,
        'axes.axisbelow': True,
        'axes.spines.top': False,
        'axes.spines.right': False,
        'axes.prop_cycle': matplotlib.cycler(color=SERIES),
        'grid.color': GRID,
        'grid.linewidth': 1,
        'grid.linestyle': '-',
        'xtick.color': INK2,
        'ytick.color': INK2,
        'xtick.major.size': 0,
        'ytick.major.size': 0,
        'lines.linewidth': 2,
        'lines.solid_capstyle': 'round',
        'lines.solid_joinstyle': 'round',
        'legend.frameon': False,
        'legend.labelcolor': INK2,
        'figure.facecolor': 'white',
        'axes.facecolor': 'white',
        'figure.dpi': 110,
        'savefig.dpi': 160,
        'savefig.bbox': 'tight',
        'axes.unicode_minus': False,
    })
    return plt


def note(ax, text, y=-0.18):
    """圖底嘅 caveat，用 secondary ink。"""
    ax.text(0, y, text, transform=ax.transAxes, fontsize=8.5, color=INK2, va='top', ha='left')


def save_fig(fig, topic, name, table=None):
    """寫 PNG；table（DataFrame）就寫同名 CSV 做 table view。回 PNG 路徑。"""
    d = FIG / topic
    d.mkdir(parents=True, exist_ok=True)
    path = d / f'{name}.png'
    fig.savefig(path)
    if table is not None:
        table.to_csv(d / f'{name}.csv', index=False, encoding='utf-8')
    import matplotlib.pyplot as plt
    plt.close(fig)
    return path


def write_json(name, obj):
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / name
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=str), encoding='utf-8')
    return path

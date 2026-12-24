import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta

from db import connect, dict_cursor

BASE_DIR = Path(__file__).resolve().parent.parent
JST = timezone(timedelta(hours=9))


def fmt_ts(ts):
    if not ts:
        return '-'
    dt = datetime.fromisoformat(ts)
    return dt.astimezone(JST).strftime('%Y-%m-%d %H:%M:%S JST')

print('plane-history healthcheck')
print('=' * 60)

# Django 遷移後 supervisor 已拆做獨立 launchd job（maintenance 每日 04:30 先行一次）
LAUNCHD_JOBS = ['backfill', 'forecast', 'healthcheck', 'ingest', 'maintenance', 'stats-cache', 'web']

# uid 攞唔到都唔好炸死成個 healthcheck，後面 DB / log 檢查照行
try:
    uid = subprocess.check_output(['id', '-u']).decode().strip()
except Exception as e:
    uid = None
    print(f'launchd: ERROR 攞唔到 uid（{e}），跳過 launchd 檢查')

for job in (LAUNCHD_JOBS if uid is not None else []):
    label = f'com.connie.plane-history.{job}'
    try:
        out = subprocess.check_output([
            'launchctl', 'print', f'gui/{uid}/{label}'
        ], stderr=subprocess.STDOUT).decode()
        state_line = next((line.strip() for line in out.splitlines() if 'state =' in line), 'state = unknown')
        exit_line = next((line.strip() for line in out.splitlines() if 'last exit code =' in line), 'last exit code = unknown')
        print(f'launchd[{job}]: {state_line} | {exit_line}')
    except Exception as e:
        print(f'launchd[{job}]: ERROR {e}')

# chromium headless 數量——browser_bulk_backfill 漏 page 嗰陣 renderer 會堆積
# （試過堆到 59 個食成 5.6GB RAM），正常一次 run 大約 6-12 個
try:
    ps_out = subprocess.check_output(['ps', '-axo', 'rss=,comm='], text=True)
    chrome_rss = [int(line.split(None, 1)[0]) for line in ps_out.splitlines()
                  if 'chrome-headless-shell' in line]
    n_chrome = len(chrome_rss)
    rss_mb = sum(chrome_rss) / 1024
    if n_chrome > 20:
        print(f'chromium: 警告 {n_chrome} 個 process（{rss_mb:.0f} MB）——疑似 renderer 堆積，檢查 browser_bulk_backfill')
    else:
        print(f'chromium: OK {n_chrome} 個 process（{rss_mb:.0f} MB）')
except Exception as e:
    print(f'chromium: ERROR {e}')

try:
    conn = connect()
    cur = dict_cursor(conn)
    cur.execute('SELECT COUNT(*) AS c FROM sightings_raw')
    raw_count = cur.fetchone()['c']
    cur.execute('SELECT COUNT(*) AS c FROM aircraft_passes')
    pass_count = cur.fetchone()['c']
    cur.execute('SELECT MAX(seen_at) AS ts FROM sightings_raw')
    last_seen = cur.fetchone()['ts']
    cur.execute('SELECT MAX(last_seen) AS ts FROM aircraft_passes')
    last_pass = cur.fetchone()['ts']
    # 國家名應該全部係中文（src/country_names.py）；淨係得 ASCII 即係有個名對照表未有
    cur.execute("SELECT COUNT(*) AS c FROM aircraft_registry_cache WHERE country REGEXP '^[ -~]+$'")
    english_countries = cur.fetchone()['c']
    conn.close()
    print('db: OK (mysql)')
    print(f'raw rows: {raw_count}')
    print(f'passes: {pass_count}')
    print(f'last sample: {fmt_ts(last_seen)}')
    print(f'最新 pass: {fmt_ts(last_pass)}')
    if english_countries:
        print(f'國家名: 警告 有 {english_countries} 架機嘅國家名唔係中文'
              '（manage.py normalise_countries 睇得到係邊啲）')
    else:
        print('國家名: OK 全部中文')
except Exception as e:
    print(f'db: ERROR {e}')

# raw 存檔（src/raw_archive.py）：prune 唔會刪未存檔嘅日子，所以未存檔日數一路升
# = 存檔壞咗，raw 會喺 MySQL 積。UTC 每日 00:10 前尋日未出係正常，所以 1 日都當 OK。
try:
    from raw_archive import archive_status, oldest_seen_at
    conn = connect()
    try:
        st = archive_status(oldest_seen_at(conn), datetime.now(timezone.utc))
    finally:
        conn.close()
    tag = 'OK' if st['pending'] <= 1 else '警告'
    print(f"raw 存檔: {tag} {st['files']} 日（{st['bytes'] / 1048576:.1f} MiB，"
          f"{st['first'] or '-'} 至 {st['latest'] or '-'} UTC），未存檔 {st['pending']} 日")
except Exception as e:
    print(f'raw 存檔: ERROR {e}')

# 統計 cache（每小時由 stats-cache job 重算）同磁碟空間；警報門檻喺 healthcheck_alert
try:
    import json
    snapshot = json.loads((BASE_DIR / 'data' / 'stats-cache.json').read_text(encoding='utf-8'))
    age_min = (datetime.now(timezone.utc) - datetime.fromisoformat(snapshot['generated_at'])).total_seconds() / 60
    print(f"統計 cache: {'OK' if age_min <= 180 else '警告'} v{snapshot.get('version')}，{age_min:.0f} 分鐘前更新")
except Exception as e:
    print(f'統計 cache: ERROR {e}')
try:
    import shutil
    usage = shutil.disk_usage(BASE_DIR / 'data')
    print(f"磁碟: {'OK' if usage.free >= 20e9 else '警告'} 剩 {usage.free / 1e9:.1f} GB（共 {usage.total / 1e9:.0f} GB）")
except Exception as e:
    print(f'磁碟: ERROR {e}')

# 補缺口（src/gap_fill.py）：由接收機嘅歷史快照補返 ingest 斷咗嗰幾分鐘
try:
    import gap_fill
    print(gap_fill.status_line(json.loads((BASE_DIR / 'src' / 'config.json').read_text(encoding='utf-8')),
                               gap_fill.load_state()))
except Exception as e:
    print(f'補缺口: ERROR {type(e).__name__}')

# 接收健康度（forecast job 每 5 分鐘寫 data/ml/health.json；規則喺 forecast/health.py）
try:
    health = json.loads((BASE_DIR / 'data' / 'ml' / 'health.json').read_text(encoding='utf-8'))
    generated = datetime.fromisoformat(health['generated_at'].replace('Z', '+00:00'))
    age_min = (datetime.now(timezone.utc) - generated).total_seconds() / 60
    score = '—' if health.get('score') is None else f"{health['score'] * 100:.0f}%"
    tag = '警告' if age_min > 20 or health.get('level') == 'degraded' else 'OK'
    print(f"接收健康度: {tag} {health.get('state')}，分數 {score}（應見 {health.get('expected', '—')} "
          f"見到 {health.get('seen', '—')}），{age_min:.0f} 分鐘前更新")
except FileNotFoundError:
    print('接收健康度: 未有 data/ml/health.json（forecast job 未裝或者未行過）')
except Exception as e:
    print(f'接收健康度: ERROR {type(e).__name__}')

# django-web.log 係 gunicorn stdout，設計上長期 0 byte，唔擺入嚟以免似 false alarm；
# web 嘅實際 log 係 access / error。每個 job 嘅 *.err（launchd StandardErrorPath）
# 全部要睇——management command 起唔到身 / traceback 係落呢度，唔係 *.log
for name in ['data/django-ingest.log', 'data/django-backfill.log',
              'data/django-healthcheck.log', 'data/browser_bulk_backfill.log',
              'data/django-stats-cache.log', 'data/django-maintenance.log',
              'data/django-access.log', 'data/django-error.log', 'data/django-app.log',
              'data/forecast.log', 'data/forecast.err',
              'data/django-ingest.err', 'data/django-backfill.err',
              'data/django-healthcheck.err', 'data/django-stats-cache.err',
              'data/django-maintenance.err', 'data/django-web.err']:
    p = BASE_DIR / name
    if p.exists():
        mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=JST).strftime('%Y-%m-%d %H:%M:%S JST')
        print(f'log: {name} ({p.stat().st_size} bytes, 最後寫入 {mtime})')
    elif name == 'data/django-app.log':
        print(f'log: {name} 未有（網站未出過 warning / error 就唔會有呢個檔）')
    else:
        print(f'log: {name} missing')

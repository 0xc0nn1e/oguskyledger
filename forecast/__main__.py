"""`python -m forecast <指令>`：launchd 跑 `tick`；`backtest`、`status` 係人手用。"""

import argparse
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

from forecast import backtest, health, runtime, tasks

JST = timezone(timedelta(hours=9))
TICK_TIMEOUT = 120      # 秒；正常一轉幾秒內（每日第一轉要建基線，第一次行要重播歷史）
STALE_AFTER = 20 * 60   # status：health.json 舊過咁多就標明


def _parse_time(text):
    """ISO 時間；冇時區就當 JST。"""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=JST)
    return moment.timestamp()


def _tick(args):
    signal.alarm(TICK_TIMEOUT)      # 卡死就自殺，下一轉 launchd 會再開
    only = set(args.only.split(',')) if args.only else None
    return 1 if tasks.run_tick(now=_parse_time(args.now) if args.now else None,
                               ml_dir=args.out, only=only) else 0


def _backtest(args):
    first, last = health.day_from_name(args.first), health.day_from_name(args.last)
    if last < first:
        raise SystemExit('--to 要喺 --from 之後')
    conn = runtime.connect_ro()
    try:
        passes = tasks.fetch_passes(conn, first - tasks.WARMUP_DAYS - 1)
    finally:
        conn.close()
    step = args.step * health.MIN
    print('\n'.join(backtest.report(backtest.run(passes, first, last, step), step)))
    return 0


def _status(args):
    doc = runtime.read_json((args.out and f'{args.out}/health.json') or runtime.ML_DIR / 'health.json')
    if not doc:
        print('未有 health.json（job 未行過？）')
        return 1
    age = time.time() - runtime.parse_ts(doc['generated_at'].replace('Z', '+00:00'))
    score = '—' if doc.get('score') is None else f"{doc['score'] * 100:.0f}%"
    print(f"接收健康度 {doc['state']}（level {doc['level']}）· 分數 {score} · "
          f"應見 {doc.get('expected', '—')} 見到 {doc.get('seen', '—')}（窗 {doc.get('window_min', '—')} 分鐘）· "
          f"流量比 {doc.get('volume_ratio', '—')} · {age / 60:.0f} 分鐘前更新"
          + ('（已過期）' if age > STALE_AFTER else ''))
    if doc['alert']['active']:
        print('警報：' + (doc['alert']['message'] or ''))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m forecast', description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    tick = sub.add_parser('tick', help='跑一次：讀 pass、計、寫 data/ml/')
    tick.add_argument('--now', help='當而家係呢個時間（ISO；冇時區當 JST）。試舊資料用')
    tick.add_argument('--out', help='寫去呢個目錄（預設 data/ml）')
    tick.add_argument('--only', help='淨係跑呢幾樣，逗號分隔（例：health）')
    tick.set_defaults(run=_tick)

    bt = sub.add_parser('backtest', help='用歷史 pass 重播健康度規則（只讀，乜都唔寫）')
    bt.add_argument('--from', dest='first', required=True, metavar='YYYY-MM-DD')
    bt.add_argument('--to', dest='last', required=True, metavar='YYYY-MM-DD')
    bt.add_argument('--step', type=int, default=5, help='幾多分鐘一個 tick（預設 5，同 launchd 一樣）')
    bt.set_defaults(run=_backtest)

    status = sub.add_parser('status', help='印而家嘅 health.json 摘要')
    status.add_argument('--out', help='讀呢個目錄（預設 data/ml）')
    status.set_defaults(run=_status)

    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == '__main__':
    sys.exit(main())

import argparse
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import connect
from feed_filters import check_feed_fresh, clean_alt_baro, clean_gs, is_recent
from notifier import send_push
from push_rules import (PUSH_MAX_ATTEMPTS_PER_DAY, ensure_push_log, ensure_push_rules,
                        load_enabled_rules, log_push, matched_rule, push_message, push_state,
                        reg_wait_over, route_text, rules_need_registry)
from vrs_routes import normalise_callsign

_STARTED = time.monotonic()

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG = json.loads((BASE_DIR / 'src' / 'config.json').read_text())

RECEIVER_NAME = CONFIG['receiver']['name']
SOURCE_NAME = CONFIG['source']['name']
SOURCE_URL = CONFIG['source']['aircraft_json_url']

# ingest_pipeline 俾呢個 script 30 秒，過咗就成個 process 殺死。所有 push 要喺
# PUSH_DEADLINE_SECONDS（由 process 開始計）之前收工；趕唔切嘅留返下一輪 ——
# dedup state 未寫，下一輪自然會再試。
PUSH_DEADLINE_SECONDS = 20
PUSH_TIMEOUT_SECONDS = 8

JST = timezone(timedelta(hours=9))

REGISTRY_SQL = (
    "SELECT registration, aircraft_type, operator_country, "
    "hke_notified_at, hke_push_failed_at, hke_push_fail_count "
    "FROM aircraft_registry_cache WHERE icao = %s"
)


def fetch_aircraft():
    with urllib.request.urlopen(SOURCE_URL, timeout=10) as resp:
        return json.loads(resp.read().decode('utf-8'))


def jst_today_utc_range():
    now_jst = datetime.now(JST)
    start_jst = now_jst.replace(hour=0, minute=0, second=0, microsecond=0)
    end_jst = start_jst + timedelta(days=1)
    return (start_jst.astimezone(timezone.utc).isoformat(),
            end_jst.astimezone(timezone.utc).isoformat())


def jst_day_start(now_dt):
    """今日 JST 00:00 嘅 UTC ISO 字串。帶 6 位微秒先可以同 seen_at 比（見 raw_archive.iso_bound）。"""
    start = now_dt.astimezone(JST).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat(timespec='microseconds')


def log_event(event, **fields):
    print(json.dumps({'event': event, **fields}, ensure_ascii=False), flush=True)


def flight_route(cur, flight):
    """呢程機嘅起訖機場：callsign → callsign_routes（VRS standing-data，同 build_passes 一樣）。

    唔用 aircraft_registry_cache.from_airport / to_airport：嗰兩欄係機身級、2026-05 前嘅 FR24 值，
    同一架機飛邊程都係同一個答案（對過 30 日 push_log，有一半以上航線唔啱或者冇）。
    VRS 冇嗰個 callsign 就寧願唔寫航線。
    """
    key = normalise_callsign(flight)
    if not key:
        return None, None
    cur.execute("SELECT from_airport, to_airport FROM callsign_routes WHERE callsign = %s", (key,))
    row = cur.fetchone()
    return (row[0] or None, row[1] or None) if row else (None, None)


def first_seen_today(cur, icao, day_start):
    cur.execute("SELECT MIN(seen_at) FROM sightings_raw WHERE icao = %s AND seen_at >= %s",
                (icao, day_start))
    row = cur.fetchone()
    return row[0] if row else None


def push_matches(conn, seen, now_dt, push_secret):
    """今輪見到嘅機 match push_rules（/push-rules/ 頁設定）→ 送 push。

    一定要喺 raw 已經 commit 之後先行。每送完一個 push 即刻 commit 佢嘅 dedup state
    同 push_log：之後就算成個 step 俾 pipeline 殺死，都唔會重複推已經送咗嗰個。
    Dedup：aircraft_registry_cache.hke_notified_at，每架機每個 JST 日一次（同 backfill 一致）。
    """
    ensure_push_rules(conn)
    ensure_push_log(conn)
    rules = load_enabled_rules(conn)
    if not rules:
        return

    cur = conn.cursor()
    now = now_dt.isoformat()
    day_start = jst_day_start(now_dt)
    # callsign / icao / military 平路免查 registry；type / registration / route / country 要補查先 match
    need_registry = rules_need_registry(rules)
    cur.execute("SHOW TABLES LIKE 'callsign_routes'")   # 未 migrate 就當冇航線
    has_routes = cur.fetchone() is not None

    for icao, flight in seen:
        fields = {'callsign': flight, 'icao': icao}
        rule = matched_rule(fields, rules)
        if rule is None and not need_registry:
            continue

        cur.execute(REGISTRY_SQL, (icao,))
        reg_row = cur.fetchone()
        from_airport, to_airport = flight_route(cur, flight) if has_routes else (None, None)
        if rule is None:
            if reg_row:
                fields.update({'registration': reg_row[0], 'type': reg_row[1], 'country': reg_row[2]})
            fields.update({'from': from_airport, 'to': to_airport})
            rule = matched_rule(fields, rules)
            if rule is None:
                continue

        label = rule[0]
        registration = (reg_row[0] or None) if reg_row else None
        if not registration:
            # 冇登記號碼：軍機規則即刻用 hex push（軍機好少補到登記）；其他規則等 REG_WAIT_SECONDS，
            # 仲未補到都用 hex push —— 以前係一直等，接收機資料庫冇嗰架機就永遠唔通知。
            # registry 一定要有 row（enrich_registry 喺架機第一輪 pipeline 就會補），
            # 否則 hke_notified_at 寫唔落，冇 dedup 就會每分鐘 push 一次。
            use_hex = reg_row is not None and (
                rule[1] == 'military' or reg_wait_over(first_seen_today(cur, icao, day_start), now_dt))
            if not use_hex:
                log_event('push_hke_wait_reg', icao=icao, flight=flight)
                continue

        notified_today, fails_today, retry_in = push_state(now_dt, reg_row[3], reg_row[4], reg_row[5])
        if notified_today or fails_today >= PUSH_MAX_ATTEMPTS_PER_DAY or retry_in > 0:
            continue
        if time.monotonic() - _STARTED > PUSH_DEADLINE_SECONDS - PUSH_TIMEOUT_SECONDS:
            log_event('push_hke_deferred', icao=icao, flight=flight)
            continue

        # 格式同冇 callsign / registration 嘅處理：見 push_message()
        msg = push_message(label, flight, icao, registration, from_airport, to_airport)
        status = send_push(push_secret, msg, timeout=PUSH_TIMEOUT_SECONDS)
        log_push(cur, now, icao, flight, registration, label,
                 route_text(from_airport, to_airport), status)
        # 送到（2xx）先寫 hke_notified_at；送唔到就記低失敗，隔耐啲再試（push_rules.RETRY_BACKOFF_SECONDS）
        if status and 200 <= status < 300:
            cur.execute(
                "UPDATE aircraft_registry_cache SET hke_notified_at = %s, hke_push_failed_at = NULL, "
                "hke_push_fail_count = 0 WHERE icao = %s",
                (now, icao),
            )
            log_event('push_hke_confirm', icao=icao, flight=flight, registration=registration,
                      from_airport=from_airport, to_airport=to_airport, status=status)
        else:
            cur.execute(
                "UPDATE aircraft_registry_cache SET hke_push_failed_at = %s, hke_push_fail_count = %s "
                "WHERE icao = %s",
                (now, fails_today + 1, icao),
            )
            log_event('push_hke_failed', icao=icao, flight=flight, registration=registration,
                      status=status, attempt=fails_today + 1, max_retry=PUSH_MAX_ATTEMPTS_PER_DAY)
        conn.commit()


def ingest_once():
    payload = fetch_aircraft()
    now_dt = datetime.now(timezone.utc)
    # 接收機 JSON 凍結咗（試過幾個鐘）就成輪唔寫入：main() 印 ERROR、exit 1，同接收機死咗一樣
    check_feed_fresh(payload, now_dt.timestamp())
    now = now_dt.isoformat()
    aircraft = payload.get('aircraft', [])

    conn = connect()
    try:
        cur = conn.cursor()

        inserted = 0
        skipped_stale = 0
        seen = []   # 今輪寫咗入 raw 嘅 (icao, flight)，raw commit 之後攞嚟 match push rule

        for a in aircraft:
            icao = (a.get('hex') or '').strip().lower()
            if not icao:
                continue
            # 超過一分鐘冇收到訊息：已經飛走、仲留喺 JSON 嘅機，唔寫入亦唔 push
            if not is_recent(a):
                skipped_stale += 1
                continue

            flight = (a.get('flight') or '').strip() or None
            category = a.get('category')
            # 高度（落地係 "ground"）同速度超出物理合理範圍當 glitch 存 NULL，唔好污染
            # max / peak 統計；raw_json 照存原值。範圍睇 feed_filters.py。
            alt_baro = clean_alt_baro(a.get('alt_baro'))
            gs = clean_gs(a.get('gs'))

            cur.execute(
                '''
                INSERT INTO sightings_raw (
                  seen_at, receiver_name, source_name, icao, flight, category,
                  alt_baro, alt_geom, gs, track, lat, lon, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ''',
                (
                    now,
                    RECEIVER_NAME,
                    SOURCE_NAME,
                    icao,
                    flight,
                    category,
                    alt_baro,
                    a.get('alt_geom'),
                    gs,
                    a.get('track'),
                    a.get('lat'),
                    a.get('lon'),
                    json.dumps(a, ensure_ascii=False),
                ),
            )
            inserted += 1
            seen.append((icao, flight))

        # raw 先落地。以前 push 喺同一個未 commit 嘅 transaction 入面送：push 慢到成個 step
        # 俾 pipeline 殺死嘅話，呢分鐘嘅 raw 同「已通知」記號一齊 rollback，下一輪又再推多次。
        conn.commit()
        print(json.dumps({
            'seen_at': now,
            'receiver': RECEIVER_NAME,
            'source': SOURCE_NAME,
            'fetched_aircraft': len(aircraft),
            'inserted_rows': inserted,
            'skipped_stale': skipped_stale,
        }, ensure_ascii=False), flush=True)

        push_secret = CONFIG.get('push', {}).get('secret')
        if push_secret:
            try:
                push_matches(conn, seen, now_dt, push_secret)
            except Exception as e:
                # raw 已經落地：push 出事唔好令成個 step 報錯，否則 pipeline 後面
                # （enrich / build_passes）成輪唔行。記低就算，下一輪再試。
                log_event('push_error', error=repr(e))
                print(f'PUSH ERROR: {e!r}', file=sys.stderr)
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--once', action='store_true', help='Run once')
    args = parser.parse_args()

    if args.once:
        ingest_once()
    else:
        ingest_once()


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print(f'ERROR: {e}', file=sys.stderr)
        sys.exit(1)

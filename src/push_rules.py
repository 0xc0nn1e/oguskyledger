"""Push 規則 helper — src/ingest.py 同 src/browser_bulk_backfill.py 共用。

push_rules 表正路由 Django migration（notifications app）同 init_db.py 建 + seed。
ensure_push_rules() 淨係 CREATE TABLE IF NOT EXISTS（+ 補 match_type 欄），**唔 seed**
——seed（預設 HK Express）係 one-time setup 嘅事，唔放喺呢個每 cycle 又俾 ingest +
backfill 兩個 job 並發 call 嘅 hot path：
  (a) 兩個 process 同時見到「冇表」會 double-seed（競態）；
  (b) 用戶刪晒 rule 之後又會翻生。

Rule = (label, match_type, [值...])。match_type 話 match 邊個欄：
  callsign / icao / registration / type → startswith（code-like 前綴）
  route（比 from 同 to）/ country → substring（contains）
  military → 唔比欄位，而係用 ICAO hex 區段判定；值係軍方代號（例如 US）或者 ANY
callsign / icao / military 由 live feed 直接攞到（平路）；其餘要 aircraft_registry_cache enrichment。
"""

import os
import sys
from datetime import datetime, timedelta, timezone

# 美軍判定同 /details filter、/stats 共用同一份真源（只認美軍，見嗰個 module）。呢個 script 係 legacy stdlib
# 唔起 Django，但 tracking/services/military.py 本身零 Django import，
# 而 tracking/ 同 tracking/services/ 兩個 __init__.py 都係空，所以直接加 project
# root 落 sys.path 就 import 得，唔會拉起成個 Django。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from tracking.services.military import military_tag  # noqa: E402


# 平路 match_type：唔使查 registry，live feed 直接有
_CHEAP_TYPES = {'callsign', 'icao', 'military'}
# substring（contains）match 嘅 type；其餘用 startswith
_SUBSTR_TYPES = {'route', 'country'}

JST = timezone(timedelta(hours=9))

# 中咗 rule 但未補到登記號碼：由今日第一次見到架機計，等咁耐都仲未有就用 hex 照 push。
# 新機嘅登記通常幾分鐘內補到；補唔到嘅（接收機資料庫冇嗰架機）以前係永遠唔 push。
# 約 3 分鐘，少 10 秒係因為 ingest 每 60 秒一輪、時間有少少飄。
REG_WAIT_SECONDS = 170
# push 失敗之後隔幾耐先再試（秒）：約 1、2、5、10 分鐘，之後每 30 分鐘。
# 以前係「一日衰 3 次就收工」：push server 壞 3 分鐘，嗰架機成日都唔會再通知。
RETRY_BACKOFF_SECONDS = (50, 110, 290, 590, 1790)
# 每架機每日最多試幾多次（防止 server 長期拒收仲不停送）
PUSH_MAX_ATTEMPTS_PER_DAY = 8


def ensure_push_rules(conn):
    cur = conn.cursor()
    cur.execute(
        """CREATE TABLE IF NOT EXISTS push_rules (
          id INT AUTO_INCREMENT PRIMARY KEY,
          label VARCHAR(64) NOT NULL,
          callsign_prefixes VARCHAR(128) NOT NULL,
          match_type VARCHAR(16) NOT NULL DEFAULT 'callsign',
          enabled TINYINT(1) NOT NULL DEFAULT 1
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"""
    )
    # 舊 DB 補 match_type 欄（migration / init_db 以外嘅防禦；並發 ALTER 撞欄當已加）
    cur.execute(
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'push_rules' AND COLUMN_NAME = 'match_type'"
    )
    if cur.fetchone()[0] == 0:
        try:
            cur.execute("ALTER TABLE push_rules ADD COLUMN match_type VARCHAR(16) NOT NULL DEFAULT 'callsign'")
        except Exception:
            pass
    conn.commit()


def ensure_push_log(conn):
    """push_log（每次 push 寫一筆，畀 /push-log/ 頁睇）。CREATE IF NOT EXISTS，
    無 seed、並發安全（同 init_db / notifications migration 三路都會建）。"""
    cur = conn.cursor()
    cur.execute(
        """CREATE TABLE IF NOT EXISTS push_log (
          id INT AUTO_INCREMENT PRIMARY KEY,
          pushed_at VARCHAR(40) NOT NULL,
          icao VARCHAR(16),
          callsign VARCHAR(32),
          registration VARCHAR(32),
          label VARCHAR(64),
          route VARCHAR(128),
          http_status INT,
          ok TINYINT(1) NOT NULL DEFAULT 0,
          KEY idx_push_log_pushed_at (pushed_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"""
    )
    conn.commit()


def log_push(cur, pushed_at, icao, callsign, registration, label, route, http_status):
    """寫一筆 push 記錄（成敗都寫，ok = 2xx）。唔 commit——交返 caller 同 dedup state 一齊 commit。"""
    cur.execute(
        "INSERT INTO push_log (pushed_at, icao, callsign, registration, label, route, http_status, ok) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (pushed_at, icao, callsign, registration, label, route, http_status,
         1 if (http_status and 200 <= http_status < 300) else 0),
    )


def _parse_ts(value):
    """ISO 字串 → aware datetime；壞值回 None。冇時區當 UTC（我哋一律寫 UTC）。"""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _jst_day(dt):
    return dt.astimezone(JST).strftime('%Y-%m-%d')


def push_state(now_dt, notified_at, failed_at, fail_count):
    """由 registry 三個 hke_* 欄睇而家可唔可以 push。

    回 `(今日 JST 已經 push 咗, 今日失敗次數, 仲要等幾多秒先再試)`。
    成功同失敗都係按 JST 日計，跨日自動 reset。
    """
    today = _jst_day(now_dt)
    notified = _parse_ts(notified_at)
    notified_today = notified is not None and _jst_day(notified) == today
    failed = _parse_ts(failed_at)
    fails_today = 0
    if failed is not None and _jst_day(failed) == today:
        try:
            fails_today = max(0, int(fail_count or 0))
        except (TypeError, ValueError):
            fails_today = 0
    retry_in = 0.0
    if fails_today:
        wait = RETRY_BACKOFF_SECONDS[min(fails_today, len(RETRY_BACKOFF_SECONDS)) - 1]
        retry_in = max(0.0, wait - (now_dt - failed).total_seconds())
    return notified_today, fails_today, retry_in


def reg_wait_over(first_seen_at, now_dt):
    """今日第一次見到架機（`sightings_raw.seen_at`）到而家，夠唔夠 REG_WAIT_SECONDS。"""
    first = _parse_ts(first_seen_at)
    return first is not None and (now_dt - first).total_seconds() >= REG_WAIT_SECONDS


def route_text(from_airport, to_airport):
    """push_log.route 同 push message 用嘅航線字串；兩邊都冇回 None。"""
    if from_airport and to_airport:
        return f"{from_airport}>{to_airport}"
    return from_airport or to_airport or None


def push_label(callsign, icao):
    """Push message 用嘅識別字：有 callsign 用 callsign，冇就用 ICAO hex（大楷）。

    **一定要行呢個 helper，唔好直接 callsign.strip()。** 軍機成日唔廣播 callsign ——
    實測 sightings_raw 入面美軍記錄 3,560 條有 1,767 條（近半）flight 係 NULL，
    而 ingest.py 明確會將空 callsign 設成 None。直接 .strip() 就係 AttributeError，
    會拖冧成個 ingest cycle；用 f-string 直插又會 push 出「confirm: None」。
    Fallback 用 hex 同地圖個 nameOf()（flight || hex.toUpperCase()）一致。
    """
    cs = (callsign or '').strip()
    return cs if cs else (icao or '').strip().upper()


def push_message(label, callsign, icao, registration, from_airport, to_airport):
    """Push 內容，例如「HK Express confirm: HKE625 | B-LEL | Tokyo (HND)>Hong Kong (HKG)」+ FR24 link。

    冇 registration（軍機規則，或者等咗 REG_WAIT_SECONDS 都補唔到）就用 hex 認，唔加 FR24 link（FR24 要 registration）；
    冇 callsign 時第一格已經係 hex（push_label），唔再重覆。
    """
    flight_label = push_label(callsign, icao)
    hex_label = (icao or '').strip().upper()
    ident = registration or (hex_label if flight_label != hex_label else None)
    route = route_text(from_airport, to_airport)
    parts = [f"{label} confirm: {flight_label}"] + ([ident] if ident else []) + ([route] if route else [])
    msg = " | ".join(parts)
    if registration:
        msg += f"\nhttps://www.flightradar24.com/data/aircraft/{registration.lower()}"
    return msg


def load_enabled_rules(conn):
    """回 [(label, match_type, [值, ...]), ...]，只係 enabled 嗰啲。"""
    cur = conn.cursor()
    cur.execute("SELECT label, match_type, callsign_prefixes FROM push_rules WHERE enabled = 1 ORDER BY id")
    out = []
    for label, match_type, values in cur.fetchall():
        vlist = [v.strip().upper() for v in (values or '').split(',') if v.strip()]
        if vlist:
            out.append((label, (match_type or 'callsign'), vlist))
    return out


def rules_need_registry(rules):
    """有冇 rule 要查 aircraft_registry_cache 先 match 到（即非 callsign / icao）。"""
    return any(mt not in _CHEAP_TYPES for _, mt, _ in rules)


def matched_rule(fields, rules):
    """fields = {callsign, icao, registration, type, from, to, country}。

    中邊條 enabled rule 就回成條 rule (label, match_type, values)，冇就 None。route 比 from 同 to 兩個。
    """
    for rule in rules:
        label, match_type, values = rule
        if match_type == 'military':
            # 唔係比欄位，而係由 icao hex 區段判定。值 = 軍方代號（US）或者 ANY。
            tag = military_tag(fields.get('icao'))
            if tag and ('ANY' in values or tag in values):
                return rule
            continue
        cands = [fields.get('from'), fields.get('to')] if match_type == 'route' else [fields.get(match_type)]
        substr = match_type in _SUBSTR_TYPES
        for c in cands:
            if not c:
                continue
            cu = str(c).strip().upper()
            if (any(v in cu for v in values) if substr else any(cu.startswith(v) for v in values)):
                return rule
    return None


def match_rule(fields, rules):
    """同 matched_rule()，但淨係回 label。"""
    rule = matched_rule(fields, rules)
    return rule[0] if rule else None

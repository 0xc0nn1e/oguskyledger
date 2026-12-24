"""push.connie.hk 通知（HMAC-SHA256 簽名）。

簽名 = base64(HMAC-SHA256(secret, f'{ts}.{nonce}.{body}'))，body 係 compact JSON `{"msg": ...}`
（ensure_ascii=False）。同舊版 `openssl dgst -hmac` + curl 送出嘅簽名同 body 一個 byte 都唔變，
server 唔使改。改用 Python hmac + urllib 係因為舊版要將 secret 放入 openssl 嘅 argv，`ps` 人人睇得到。
"""

import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
import uuid

PUSH_URL = 'https://push.connie.hk/push'
# 防 push server hang 死 caller（healthcheck_alert 等 launchd job 係 serial，一 hang 成個 job 冇得郁）
TIMEOUT = 15
# 唔讀系統 proxy 設定，同舊版 curl 一樣直連；macOS 讀系統 proxy 要經 _scproxy，
# 喺 fork 咗未 exec 嘅 process（例如 gunicorn worker）入面會 crash
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# Python 預設 User-Agent（Python-urllib/x.y）成日俾 CDN 當 bot 擋，用個中性名
_USER_AGENT = 'push-client/1.0'


def sign(secret, ts, nonce, body_json):
    payload = f'{ts}.{nonce}.{body_json}'.encode('utf-8')
    digest = hmac.new(secret.encode('utf-8'), payload, hashlib.sha256).digest()
    return base64.b64encode(digest).decode('ascii')


def build_request(secret, msg, ts=None, nonce=None):
    ts = ts or str(int(time.time()))
    nonce = nonce or str(uuid.uuid4())
    body_json = json.dumps({'msg': msg}, ensure_ascii=False, separators=(',', ':'))
    return urllib.request.Request(
        PUSH_URL, data=body_json.encode('utf-8'), method='POST',
        headers={'Content-Type': 'application/json', 'User-Agent': _USER_AGENT,
                 'X-Timestamp': ts, 'X-Nonce': nonce,
                 'X-Signature': sign(secret, ts, nonce, body_json)},
    )


def send_push(secret, msg, timeout=TIMEOUT):
    """送一個 push，回 HTTP status；網絡出事回 None（同舊版一樣，caller 當失敗重試）。

    `timeout`：ingest.py 成個 step 得 30 秒，會傳個短啲嘅數；其他 caller 用預設。
    """
    try:
        with _OPENER.open(build_request(secret, msg), timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        print(f'Push notification failed: {e}', flush=True)
        return None

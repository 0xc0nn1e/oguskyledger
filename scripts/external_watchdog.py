#!/usr/bin/env python3
"""外部監察：喺**另一部機**（例如 NAS）定時打 plane-history 嘅 /api/health，冇回應就通知。

點解要有：`healthcheck_alert` 同網站喺同一部機，部機死咗、冇人登入、斷咗網，佢自己出唔到聲。
呢個 script 成個獨立（淨係用 Python 3 嘅 stdlib；特登唔用 f-string 等新語法，等舊啲嘅 Python 3 都行到，
喺 3.9 同 3.14 試過），抄呢一個檔去另一部機就用得，唔使成個 repo。

用法（cron 或者 NAS 嘅工作排程，每 5 分鐘一次）：

  python3 external_watchdog.py --url mac=http://<部機嘅位址>:8765/api/health \\
      --push-secret-file /path/to/push-secret --state-file /path/to/watchdog-state.json

- `--url 名=網址` 可以寫幾個（例如一個直接打部機、一個打公開網址），各自計。
- 當正常：HTTP 200，而且 JSON 入面 `status` 係 `ok`。
- 連續 `--fail-after` 次（預設 2）唔正常先通知，之後每 `--repeat-hours`（預設 6）再提一次；好返通知一次。
  通知送唔到，下次行再試。
- 通知有兩條路，最少要揀一條，可以兩條都用：
  - `--push-secret-file`：同 src/notifier.py 一樣嘅 HMAC push。secret 放喺一個淨係自己讀到嘅檔
    （chmod 600），唔好寫喺指令度。注意：push server 如果同呢部機喺同一部機或者同一個網絡，
    部機死咗或者成屋斷網嗰陣一樣送唔到，嗰陣要靠下面嗰條路。
  - `--notify-command`：行一個本機指令，通知文字做最後一個 argument（例如 NAS 自己嘅通知工具）。
- `--dry-run`：照查、照印，但唔通知亦唔改 state 檔（裝之前試用）。
- 每次行印一行 JSON；正常都係 exit 0，淨係參數錯先非 0。
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

PUSH_URL = 'https://push.connie.hk/push'   # 同 src/notifier.py 嘅 PUSH_URL 一樣（有 test 守住）
TIMEOUT = 15
USER_AGENT = 'plane-history-watchdog/1.0'
PUSH_USER_AGENT = 'push-client/1.0'        # 同 src/notifier.py 一樣：呢個名已知過到 push server 前面嘅 CDN
# 唔讀系統 proxy 設定：監察要直連
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def check(url, timeout=TIMEOUT, opener=None):
    """打一次，回 (正常？, 簡短原因)。"""
    opener = opener or _OPENER
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.status
            body = response.read(65536)
    except urllib.error.HTTPError as e:
        return False, 'HTTP {}'.format(e.code)
    except Exception as e:   # 連唔到、DNS、timeout、TLS：全部都係「冇回應」
        return False, '連唔到（{}）'.format(type(e).__name__)
    if status != 200:
        return False, 'HTTP {}'.format(status)
    try:
        state = json.loads(body.decode('utf-8')).get('status')
    except (ValueError, AttributeError):
        return False, '回應唔係 JSON'
    if state != 'ok':
        return False, 'status={}'.format(state)
    return True, 'ok'


def clock(ts):
    return time.strftime('%m-%d %H:%M', time.localtime(ts))


def step(state, ok, detail, now, name, fail_after=2, repeat_hours=6.0):
    """由上次嘅 state 同今次嘅結果，計 (送到通知之後嘅 state, 送唔到嘅 state, 通知文字或者 None)。

    state：`fails`（連續幾多次唔正常）、`down_since`（由幾時開始）、`alerted_at`（上次通知幾時）。
    通知送唔到就用第二個 state，下次行會再試。
    """
    fails = int(state.get('fails') or 0)
    down_since = state.get('down_since')
    alerted_at = state.get('alerted_at')
    if ok:
        clear = {'fails': 0, 'down_since': None, 'alerted_at': None}
        if alerted_at is None:
            return clear, clear, None
        minutes = max(0, int(round((now - (down_since or alerted_at)) / 60)))
        message = 'plane-history 外部監察：{} 回復正常（停咗約 {} 分鐘）'.format(name, minutes)
        # 送唔到：留住 alerted_at，下次仲係正常嘅話再試送「回復」
        return clear, {'fails': 0, 'down_since': down_since, 'alerted_at': alerted_at}, message
    fails += 1
    down_since = down_since or now
    pending = {'fails': fails, 'down_since': down_since, 'alerted_at': alerted_at}
    due = alerted_at is None or now - alerted_at >= repeat_hours * 3600
    if fails < fail_after or not due:
        return pending, pending, None
    message = 'ALERT · plane-history 外部監察：{} 連續 {} 次冇回應（{}），由 {} 開始'.format(
        name, fails, detail, clock(down_since))
    return {'fails': fails, 'down_since': down_since, 'alerted_at': now}, pending, message


def sign(secret, ts, nonce, body_json):
    """同 src/notifier.sign 一樣：base64(HMAC-SHA256(secret, 'ts.nonce.body'))，三樣嘢用點連埋。"""
    payload = '{}.{}.{}'.format(ts, nonce, body_json).encode('utf-8')
    digest = hmac.new(secret.encode('utf-8'), payload, hashlib.sha256).digest()
    return base64.b64encode(digest).decode('ascii')


def send_push(secret, message, url=PUSH_URL, timeout=TIMEOUT, opener=None):
    """送一個 push，2xx 先當送到。"""
    opener = opener or _OPENER
    ts, nonce = str(int(time.time())), str(uuid.uuid4())
    body = json.dumps({'msg': message}, ensure_ascii=False, separators=(',', ':'))
    request = urllib.request.Request(
        url, data=body.encode('utf-8'), method='POST',
        headers={'Content-Type': 'application/json', 'User-Agent': PUSH_USER_AGENT, 'X-Timestamp': ts,
                 'X-Nonce': nonce, 'X-Signature': sign(secret, ts, nonce, body)})
    try:
        with opener.open(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except Exception:
        return False


def run_command(command, message, timeout=30, run=subprocess.run):
    """行本機嘅通知指令，通知文字做最後一個 argument；rc 0 先當送到。"""
    try:
        return run(shlex.split(command) + [message], timeout=timeout).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def read_secret(path):
    with open(path, encoding='utf-8') as f:
        secret = f.read().strip()
    if not secret:
        raise ValueError('push secret 檔係空嘅')
    return secret


def load_state(path):
    try:
        with open(path, encoding='utf-8') as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(path, state):
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=folder, prefix='.watchdog-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def parse_target(text):
    name, sep, url = text.partition('=')
    if not sep or not name.strip() or not url.startswith(('http://', 'https://')):
        raise argparse.ArgumentTypeError('要寫成 名=http(s)://…/api/health：{}'.format(text))
    return name.strip(), url


def run_once(targets, state, notify, now, fail_after, repeat_hours, checker=None):
    """查一轉。回 (新 state, 每個 target 嘅結果)。notify(message) 回 True 先當送到；None = 唔通知。"""
    checker = checker or check
    results = []
    new_state = {}
    for name, url in targets:
        ok, detail = checker(url)
        sent_state, unsent_state, message = step(state.get(name) or {}, ok, detail, now, name,
                                                 fail_after, repeat_hours)
        item = {'name': name, 'ok': ok, 'detail': detail}
        if message is None:
            new_state[name] = sent_state
        elif notify is None:
            item['message'] = message
            new_state[name] = unsent_state
        else:
            item['message'] = message
            item['sent'] = bool(notify(message))
            new_state[name] = sent_state if item['sent'] else unsent_state
        results.append(item)
    return new_state, results


def main(argv=None):
    parser = argparse.ArgumentParser(description='喺另一部機定時打 /api/health，冇回應就通知。')
    parser.add_argument('--url', dest='targets', action='append', type=parse_target, required=True,
                        metavar='名=網址', help='要查嘅 /api/health，可以寫幾個')
    parser.add_argument('--state-file', default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                             'external_watchdog.state.json'))
    parser.add_argument('--fail-after', type=int, default=2, help='連續幾多次唔正常先通知（預設 2）')
    parser.add_argument('--repeat-hours', type=float, default=6.0, help='持續唔正常，隔幾耐再提（預設 6）')
    parser.add_argument('--push-secret-file', help='HMAC push 嘅 secret 檔（chmod 600）')
    parser.add_argument('--push-url', default=PUSH_URL)
    parser.add_argument('--notify-command', help='本機通知指令；通知文字做最後一個 argument')
    parser.add_argument('--dry-run', action='store_true', help='唔通知、唔改 state 檔')
    args = parser.parse_args(argv)
    if args.fail_after < 1 or args.repeat_hours <= 0:
        parser.error('--fail-after 要 1 或以上，--repeat-hours 要大過 0')
    if len({name for name, _ in args.targets}) != len(args.targets):
        parser.error('--url 嘅名唔可以重複')
    notify = None
    if not args.dry_run:
        if not (args.push_secret_file or args.notify_command):
            parser.error('要有 --push-secret-file 或者 --notify-command（或者用 --dry-run 試）')
        try:
            secret = read_secret(args.push_secret_file) if args.push_secret_file else None
        except (OSError, ValueError) as e:
            parser.error('讀唔到 push secret：{}'.format(e))

        def notify(message):
            sent = False
            if secret:
                sent = send_push(secret, message, args.push_url) or sent
            if args.notify_command:
                sent = run_command(args.notify_command, message) or sent
            return sent

    state, results = run_once(args.targets, load_state(args.state_file), notify, time.time(),
                              args.fail_after, args.repeat_hours)
    if not args.dry_run:
        save_state(args.state_file, state)
    print(json.dumps({'at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'dry_run': args.dry_run,
                      'results': results}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())

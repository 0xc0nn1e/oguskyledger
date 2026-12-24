"""gunicorn 設定 —— launchd `com.connie.plane-history.web` 用（plist 用 --config 指住呢個檔）。

改完呢個檔：`launchctl kickstart -k gui/$(id -u)/com.connie.plane-history.web`。
"""

from pathlib import Path

_DATA = Path(__file__).resolve().parent / 'data'

# LAN 都可達（反向代理喺另一部機）；公網一定經代理入嚟
bind = '0.0.0.0:8765'

# gthread：每個 worker 幾條 thread。以前係 2 個 sync worker —— 一個 request 等緊接收機
# （/api/live，最多 8 秒）或者 planespotters（/api/photo，5 秒）嘅時候成個 worker 塞住，
# 兩個都塞住全站就冇反應。thread 之間共用 process，記憶體同以前差唔多。
workers = 2
worker_class = 'gthread'
threads = 4

# 明寫 timeout（gunicorn default 都係 30 秒）。sync 年代有 request hang 足 30 秒，worker 俾
# arbiter SIGKILL（error log 會先出 [CRITICAL] WORKER TIMEOUT）；gthread 之下 hang 住嘅係
# thread，worker 照樣報到，所以呢個數而家主要管「成個 worker 死咗」。
timeout = 30

accesslog = str(_DATA / 'django-access.log')
errorlog = str(_DATA / 'django-error.log')

# 尾兩欄 = %(D)s 處理時間（微秒）同 %(p)s worker pid，同 error log 嘅 WORKER TIMEOUT (pid:N)
# 對得返 —— healthcheck_alert 個提示都係叫人睇「尾二欄」，加欄位要加喺佢哋前面。
# %(h)s 永遠係反向代理嘅 IP，真正訪客要睇代理轉交嘅 header：
#   cf-connecting-ip（Cloudflare 見到嘅訪客 IP）、x-forwarded-for（成條代理鏈）、
#   x-forwarded-proto（訪客用 http 定 https）。直連（LAN / 本機）三個都係 "-"。
access_log_format = (
    '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" '
    '"%({cf-connecting-ip}i)s" "%({x-forwarded-for}i)s" %({x-forwarded-proto}i)s %({cf-visitor}i)s '
    '%(D)s %(p)s'
)

# gunicorn 26 預設會開一個控制用 unix socket（~/.gunicorn/gunicorn.ctl，畀 gunicornc 用）。
# 呢度用 launchd + signal 管，用唔著；而且同一個用戶再開第二個 gunicorn（例如試機）會搶走條路徑。
control_socket_disable = True

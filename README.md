# 尾久 SKYLEDGER · TOKYO

**繁體中文** · [日本語](README.ja.md) · [English](README.en.md)

喺東京・尾久屋企接收機收到嘅飛機資料，記錄 + 可視化嘅個人 project。屋企裝嘅 ADS-B 接收機攞飛機資料，存落 MySQL 做歷史；Django + DRF + gunicorn 後端 API + Web dashboard 可視化，HKE 航班入區仲會即時 push 通知。

https://flight.connie.hk/

# 技術棧
- 前端
 HTML · CSS · vanilla JS · Three.js · Leaflet（都 self-host vendor，零第三方可執行 JS）
- 後端
Python 3.14 · Django 5 · DRF · gunicorn
- 資料庫
MySQL · PyMySQL
- 接收機
Raspberry Pi · dump1090 / readsb / tar1090
- 部署
macOS launchd · gunicorn · whitenoise
- 通知
push.connie.hk (HMAC)


本地 ADS-B 飛機經過記錄器（receiver mode）+ Django web stack。

## screenshot
*FrontPage*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_01_resize.png)

*Map*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_02_resize.png)

*rawdata*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_03_resize.png)


*stats*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_04_resize.png)

## 功能

- 每 60 秒抓取 tar1090 `aircraft.json`
- 自動補 `registration / country / aircraft_type`：VRS standing-data 有嘅機即刻補，其餘每 3 分鐘開接收機頁面查
- `operator` 會由兩條路徑補完
  - 先用 flight prefix 推斷（例如 `HKE`）
  - 再用 callsign 頭三個字母查 `callsign_operators`（由自己嘅歷史 + VRS standing-data 砌，每日更新）。FR24 由 2026-05 起查唔到，預設唔再查（`fr24.enabled`）
- ingest 斷過（DB 連唔到、部機未登入…）會由接收機自己留住嘅約 8 小時快照補返嗰幾分鐘（`gap_fill.mode`，預設關）
- 接收機自己嘅位置歷史（readsb `globe_history` 嘅 heatmap 檔，每 15 秒一次位置）每晚原封不動抄一份落 `data/globe_history/`（`globe_history.enabled`，預設關），唔使再靠接收機嗰部機留住唯一一份
- Web dashboard（SKYLEDGER 雷達主題）多頁：
  - `/`：首頁，recent contacts + 今日 operator group + 4 個 stat tile（PEAK ALT 撳得入嗰架最高高度機）
  - `/details`：歷史飛機接觸搜尋 / filter（公司・機型・**類別 CAT**・航線・國家・高度）+ sort。CAT 係 ADS-B emitter category 分組（飛機 / 直升機 / 滑翔機 / 氣球 / 跳傘 / 超輕型 / 無人機 / 太空飛行器 / 地面車輛 / 障礙物 / 未分類）。舊過「仲留住嘅最舊 raw」嗰日（正常情況即係 30 日 retention 之外）會自動改由 `aircraft_passes` 砌 row，所以舊日子一樣查得返；但 `sightings_raw` 完全空嘅時候攞唔到 floor，就唔會 fallback
  - `/stats`：7 日每日班次、近 24 小時逐鐘 histogram、**近 30 日 weekday × hour heatmap**、TOP 10（機型 / 公司 / 出發 / 目的地 / **ICAO** 7 日 + 全 DB）、peak altitude、busiest hour；**紀錄榜**（歷來最快 / 停留最耐嗰個 pass / 最繁忙一日）、**全年日曆 heatmap**（每日 pass 數，~53 週）、**航向羅盤**（近 7 日 track 16 方位分佈）、**接收範圍覆蓋圖**（16 個方位各自最遠收到幾遠；可以揀近 30 日，或者由接收機歷史鏡像計嘅全歷史）、**最快 TOP 10**、**對地速度分佈 histogram**；**長窗口段**：累計 unique ICAO 發現曲線、最高高度分佈 histogram、罕見機 list（只見過 1–2 次嘅 ICAO）。頁頂顯示快照更新時間。每日 / 逐鐘圖只計**完整時段**（histogram 由尋日倒數 7 日、24h 只顯示 24 個完整鐘），避免半截時段睇落似跌到零。`/discover` 舊 URL 301 redirect 入嚟
  - `/map`：即時地圖，tar1090 live 位置，FR24 式平滑移動，click 出詳細 popup（`/api/live` 有 1 秒 TTL cache，N 個 client 共用同一 fetch）
  - `/aircraft/<hex>/`：單機歷史（聚合統計、每日出現、**SVG 速度·高度 dual-axis profile chart**、每個 pass 嘅路線地圖同 ▶ 重播、經過記錄含 per-pass FROM / TO + **速度範圍**、planespotters 相片、enrichment 資料新鮮度 badge）—— 喺 `/`、`/details`、`/map` 撳機入。舊 `/aircraft?icao=` URL 自動 redirect
  - `/about`：接收機狀態 + uptime + records today + feed health
  - `/api/health`：monitoring endpoint（DB ok 回 200、死回 503）
- ICAO 前面 sprinkle category emoji：🚁 直升機（A7）、🪁 滑翔機（B1）、🎈 氣球 / UAV（B2/B6）、🚗 地面車（C\*）；客機留白避免 noise
- 三套 i18n（繁中 / 日 / 英）：Django gettext + .po + JavaScriptCatalog（`/about/` 完整 swap，其他 page 過渡期仍用 legacy STRINGS dict）
- Django 內建 auth + custom login template（`/accounts/login/`；舊 `/login` 301 redirect）
- 可以改用 Ignite（自己架設嘅 OpenID Connect 登入服務）登入：`src/config.json` 嘅 `ignite` 填齊之後，登入頁得返一個「用 Ignite 登入」掣，密碼同雙重認證喺 Ignite 嗰邊入，呢度唔再驗本機密碼（`/admin/` 都係），淨係指定角色（預設 `admin`）嘅帳戶入得；設定睇下面 `ignite` 嗰項
- 登入保護（本機密碼登入；經 Ignite 登入就由 Ignite 嗰邊擋）：同一個 IP 15 分鐘內錯 10 次、同一個用戶名 1 個鐘內錯 20 次就暫時鎖（`manage.py unlock_login` 即刻解）；經反向代理嘅 http 可以 301 去 https、https 發出嘅 cookie 加 `Secure`、可以開 HSTS（`src/config.json` → `django`）
- 私隱：未登入見到嘅覆蓋圖用化整咗嘅圓心（0.05° 格，唔係接收機真座標）；`/api/aircraft/track` 一次最多攞 12 個鐘，未登入按訪客 IP 限速
- 凡係接收站收得到嘅 aircraft，都當作「屋企收到」
- Push 規則（`/push-rules/`，login 後可改）：按 callsign / icao / registration / type / route / country 前綴 match，中咗 + 已 enrich 就送 push（每機每日一次 dedup）；等約 3 分鐘都補唔到登記就用 hex 照送，送唔到會隔 1、2、5、10、30 分鐘再試（每機每日最多 8 次）。預設 HKE / Hong Kong Express（`HKE confirm: <flight no> | <reg> | <from>>HKG`）
- **直升機群集事故 alert**：偵測到多架直升機喺細範圍聚集（通常代表附近有事故 / 災害，報道機 + 警消直升機會聚埋）→ `/map` 即時警示橫額 + 範圍圈 + member 高亮，同時送 push（冇開住 map 都收到）。門檻（架數 / 半徑 / 冷卻）喺 `/admin/web/siteconfig/` 可調、`push_log` 做 cooldown dedup；on/off 喺 `/push-rules/` 「系統提示」section
- **緊急 squawk push**：有機連續兩輪（約一分鐘）都係 7500 / 7600 / 7700 就 push，冇開住 map 都收到（地圖照舊有標記）。同一架機同一個 code 6 個鐘內只推一次；on/off 同樣喺 `/push-rules/` 「系統提示」
- **「第一次見」push**：第一次收到某款機型、某個航空公司代號（callsign 頭三個字母）或者某架機就 push，一架機一個，例如「★ 第一次見（新航空公司、新註冊號）· PEX32G | VQ-BXG | FA8X | Pelican Express | 百慕達」。三樣各有開關（`/push-rules/` 「系統提示」）：新機型同新航空公司預設開，新註冊號每日有幾架所以預設關。記錄喺 `first_seen` 表（舊資料用 `manage.py seed_first_seen` 起好）；callsign 打錯（架機本身係第二間公司）唔當新航空公司
- **每日稀客排行**：首頁有「今日稀客」榜（`/api/rare`，最近 14 日都揀得），按「架機、機型、航空公司、註冊地之前有幾多日見過」計稀有度，越少見分數越高；新機型、新航空公司一定排頭。每個鐘由 `refresh_stats_cache` 預先計好（`tracking/services/rare_ranking.py`），web 只讀 `data/rare-ranking.json`
- **年度回顧**：`/year/<年>/`（`/year/` 會跳去最新一年）一頁睇晒全年：班次、唔同嘅機、機型、航空公司、註冊地嘅總數；最繁忙嗰日、最多唔同機嗰日、最高、最快、停留最耐、最遠距離；每月班次、全年日曆、最常見同最稀有嘅機／機型／航空公司、航線同註冊地 TOP 10、時段分佈、美軍機。每日由 `daily_maintenance` 預先計好（`tracking/services/year_review.py`），web 只讀 `data/year-review/<年>.json`。最遠距離由 `data/raw-archive/` 同接收機歷史鏡像（`data/globe_history/`，有嘅話）嘅位置計，同公開版覆蓋圖一樣只用化整到 0.05° 格嘅位置，出到去係整數 km，唔出方向同座標
- **Feed watchdog**：每 15 分鐘 check 一次 `MAX(sightings_raw.seen_at)`，超過 1 小時冇 update 就 push alert message 講 DB / tar1090 邊個死咗；同一個 job 仲會睇 pass 落後、備份、raw 存檔、統計 cache、磁碟空間、backfill job、網站 500 / 登入俾鎖、補缺口自我檢查（睇下面 `healthcheck_alert`）。部機自己死咗就出唔到聲，所以另外有 `scripts/external_watchdog.py`，擺喺第二部機定時打 `/api/health`（睇下面「外部監察」）
- **接收健康度**：`/stats` 頂嘅面板顯示「呢段時間應該見到嘅常客，實際見到幾多」同 24 小時走勢。常客＝最近 14 個參考日入面見過 10 日以上嘅呼號（收得差或者斷線合共超過 3 個鐘嘅「壞日」唔做參考，基線唔會跟住縮）；比例跌穿 60%、兼尾 60 分鐘嘅流量都少過平時八成，持續 45 分鐘先算「收訊差」，補返 feed watchdog 睇唔到嘅「row 照入但收得差」（天線、饋線、接收機軟件）。純統計，由獨立嘅 forecast job 每 5 分鐘計（`forecast/`，唔 import Django），web 只讀 `data/ml/health.json`。預設唔推送：`forecast.reception_alert` 開咗先會 push（00:00–07:00 JST 唔推；feed 成個斷咗就交返畀 feed watchdog，唔會兩條規則各嗌一次）
- **就嚟飛過預告**（登入先見）：`/stats` 健康度面板下面，列出符合已啟用 callsign 推送規則嘅班次，由 3 小時前到 20 小時後：預計幾時飛過（± 範圍）、已飛過（早咗定遲咗幾多）定係過咗範圍都未見；預計範圍撞正接收斷線就標明「冇得知」，唔當班機遲。預計時間＝同一個呼號、同一個班期季、近 28 日飛過時刻嘅中位數，範圍＝± max(8 分鐘, 2.75 × MAD)，班次有出現嘅話大約八成落入範圍；近 14 日出現率低過七成嘅班次唔出。同一架機來回飛嘅班次，前一程（近 28 日有六成以上係同一個呼號）飛完之後，會按佢早咗定遲咗幾多調整（0.6 倍）。純統計，只用呢部接收機自己見過嘅嘢；每日記低預測對實際，面板有近 28 日同逐班嘅準確度。暫時只係清單，冇提前推送
- **每小時流量預測**：`/stats`「近 24 小時」柱狀圖下面嘅面板，今日每個鐘嘅實際班次（柱）疊住預測（階梯線）同預測範圍（淺色帶），標題右邊個掣可以切去聽日。預測＝最近 4 個同一個星期幾（日本公眾假期當星期日；假期由 `holidays` package 按年計，唔寫死）嘅同一個鐘嘅中位數，最多睇返 6 星期，「壞日」同斷線嘅鐘唔做參考；範圍係嗰幾日最低至最高再放闊一成。離線試過 gradient boosting，每個鐘只係準多大約一架次，所以淨係出統計版。forecast job 每日記低預測對實際（`data/ml/traffic-log.jsonl`），面板底寫明近 28 日每個鐘平均差幾多、幾多成鐘數落喺範圍內
- **高空風**：`/stats` 嘅面板，由飛機自己回報嘅風（接收機解出嚟嘅 `ws`／`wd`）砌出各高度嘅風速同風向：每 2,000 ft 一層，橫條係風速、箭嘴指住風吹去嘅方向，20,000 ft 以上最強嗰層標做急流；隔籬係近 28 日每日急流強度。係觀測唔係預報：每層取東西、南北分量嘅中位數，最少要 20 個觀測、5 架機先出，轉緊彎嘅機唔計；日頭用近 6 小時，夜晚機少會自動放大到 12 或者 24 小時。離線同探空比過，誤差約 13 kt
- **冇航線班次估目的地**（暗跑：登入先見，`forecast.dest.publish` 開咗先公開）：有航班呼號但冇航線嘅班次，單機頁嘅通過履歷會喺目的地欄用「≈ 區域」（斜體）標出估計嘅目的地**區域**（例如「≈ 北美」），`/stats` 有面板列出近 28 日每個區域估咗幾多班同自我檢查嘅結果。只估區域，唔估機場；估計永遠唔會寫入 DB，亦唔會當真航線顯示。兩個來源，都係純統計：① VRS 其實有呢個呼號嘅航線，只係航線離接收機遠過匯入門檻（400 km）——航線喺 2,000 km 內、而且呢程嘅飛行方向同航線夾（向住目的地、背住出發地，各 60° 內）就用；② VRS 冇嘅，用有航線嘅班次砌一個查表（航向 × 離開接收範圍嘅方位 × 升／平／降 × 高度），格仔起碼 30 個樣本、95% 以上去同一個區域先估，而且嗰個區域要喺留出驗證（成間航空公司抽起）估中九成以上先用。自我檢查唔過關嘅來源會自己停估。只估飛完嘅 pass（最後一次見到之後過咗 20 分鐘；飛到一半嘅航跡會估錯），估計一個鐘重建一次，所以一程飛完之後大約 20–80 分鐘先有
- 寫入 MySQL
- macOS launchd 自動執行

## 資料來源

- tar1090 JSON endpoint: `http://192.168.x.x:8080/data/aircraft.json`
- tar1090 aircraft page: `http://192.168.x.x:8080/?icao=<HEX>`
- Receiver: `192.168.x.x`

## 設定

```bash
cp src/config.example.json src/config.json
# 改 src/config.json：source.aircraft_json_url（真 tar1090 URL）、
#                     mysql.password、push.secret、
#                     django.secret_key（用下面 command 隨機生成）、
#                     django.debug、django.allowed_hosts
.venv/bin/python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```

其餘設定 `src/config.example.json` 有齊預設值，用得著先改：

- `django.trusted_proxies` + `django.client_ip_header`：反向代理嘅 IP，同佢轉交訪客 IP 嘅 header（Cloudflare 係 `CF-Connecting-IP`）。登入次數限制同 API 限速靠呢兩個分訪客；冇設就一律用 `REMOTE_ADDR`
- `django.secure_proxy_header`：邊個 header、咩值代表訪客用 https（預設 `X-Forwarded-Proto: https`）
- `django.https_redirect` / `django.hsts_seconds`：經代理入嚟嘅 http 轉去 https、HSTS 秒數。預設關；header 設錯會令所有人不停 redirect，核對過 access log 先開
- `ignite`（預設全部留空 = 用本機密碼登入）：`issuer`（Ignite 嘅網址）、`client_id`、`client_secret`、`redirect_uri`（`https://your-domain.example.com/auth/callback`，要同喺 Ignite 登記嗰個一模一樣）四項填齊先開；`allowed_roles`（預設 `["admin"]`）係邊啲 Ignite 角色入得嚟——呢個網站登入咗就等於擁有人（見到接收機座標、改得推送規則），唔好隨便加 `user`。喺 Ignite 登記 client：`ignite create-client --name your-domain.example.com --redirect-uri https://your-domain.example.com/auth/callback --scope role --allowed-role admin`，`client_secret` 只會顯示一次。改完要重啟 web；`manage.py check` 會講設定填咗一半或者 `redirect_uri` 對唔上。第一次經 Ignite 登入會自動開一個冇密碼嘅 Django user（用 `sub` 認人，username 係 `ignite-<sub>`，`admin` 角色係 staff + superuser）；登出只係完咗呢個網站嘅 session；登入一定要用登記咗嗰個網址（用 LAN IP 直接開嘅話頁面會指返去）。清空呢幾項再重啟就變返本機密碼登入（原本嘅本機帳戶一直喺 DB）
- `fr24.enabled`：開返 FR24 查詢（預設關）
- `gap_fill.mode`：`off`（預設）/ `dry-run`（淨係講會補乜，唔寫 DB）/ `fill`
- `globe_history`：接收機 heatmap 歷史嘅本機鏡像。`enabled`（預設 `false`）開咗每晚先會抄；`base_url` 留空 = 由 `source.aircraft_json_url` 推（`…/globe_history/`）；`start_date` 係向後補到邊日為止；`rate_per_sec`（預設 3，硬上限 5）同 `max_requests`（預設一晚 3000 個，0 = 唔限）係對接收機嘅限速；`alert` 開咗之後連續兩晚冇抄到新檔會 push；`track_source` 係 `/aircraft/<icao>/` 畫航跡用邊個來源（`auto` 預設：鏡像齊就用鏡像嘅 15 秒位置；`fallback`：raw 清走咗先用；`off`：唔用）；`public`（預設 `false`）開咗之後未登入先睇到鏡像嘅航跡
- `forecast.enabled`（預設 `false`）：裝好 forecast job 之後開，`healthcheck_alert` 先會睇個 job 有冇停（`data/ml/health.json` 超過一個鐘冇更新就 push）。`forecast.reception_alert`（預設 `false`）：開咗之後接收健康度轉做「收訊差」會 push、回復嗰陣再報一次；未開即係影子模式，job 照計照記（`data/ml/health-YYYY-MM.jsonl` 嘅 `would_alert`），淨係唔推送。`forecast.dest.publish`（預設 `false`）：估計目的地公開未。未開即係暗跑：job 照計，登入咗先見到（`/stats` 面板同單機頁嘅「≈」）；開咗之後所有訪客都見到。改完要重啟 web
- `backup.external_marker` / `backup.external_max_age_hours`：部機以外嘅備份（睇下面「備份」）
- `backup.drill_max_age_days`（預設 100，0 = 唔提）/ `backup.drill_image`（預設 `mysql:8.4`）：有備份但幾耐冇做還原演習就提、演習用邊個 MySQL image（睇下面「備份」）

MySQL 用 repo 入面嘅 `compose.yaml`（MySQL 8.4，container `plane-history-mysql-1`，只聽 `127.0.0.1:3308`，重開機後自己起返）。密碼檔放喺唔入 git 嘅 `secrets/`：

```bash
mkdir -m 700 secrets
# mysql_password 要同 src/config.json 嘅 mysql.password 一樣
python3 -c "import json; print(json.load(open('src/config.json'))['mysql']['password'], end='')" > secrets/mysql_password
openssl rand -base64 32 > secrets/mysql_root_password
docker compose up -d
```

## Quick start

```bash
# 1. venv + Django
brew install python@3.14
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

# 2. fake-initial（連返舊 MySQL table 但唔重 create）
.venv/bin/python manage.py migrate --fake-initial
.venv/bin/python manage.py createsuperuser   # 用 Ignite 登入就唔使開本機帳戶（睇 `ignite` 設定）

# 3. 試跑 pipeline
.venv/bin/python manage.py ingest_pipeline
.venv/bin/python manage.py browser_bulk_backfill
.venv/bin/python manage.py healthcheck_alert
.venv/bin/python manage.py refresh_stats_cache
```

## 自動執行（launchd · 6 個 plist，另加可選嘅 forecast）

```bash
cp com.connie.plane-history.{web,ingest,backfill,healthcheck,stats-cache,maintenance}.plist ~/Library/LaunchAgents/
for L in web ingest backfill healthcheck stats-cache maintenance; do
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.connie.plane-history.$L.plist
done
```

| Plist | 內容 | Schedule |
|---|---|---|
| `.web` | gunicorn `:8765`（`0.0.0.0` bind，LAN 可達；設定喺 `gunicorn.conf.py`：2 個 gthread worker × 4 thread） | KeepAlive |
| `.ingest` | `manage.py ingest_pipeline` 8 step sequential | StartInterval=60 |
| `.backfill` | `manage.py browser_bulk_backfill` | StartInterval=180 |
| `.healthcheck` | `manage.py healthcheck_alert` | StartInterval=900 |
| `.stats-cache` | 預先計算 `/api/stats` + `/api/discover` 持久快照同每日稀客排行（`/api/rare`） | StartInterval=3600 |
| `.maintenance` | `manage.py daily_maintenance`：log rotation + MySQL 備份 + VRS 航線／航空公司名更新 + 接收機歷史鏡像 + 年度回顧 | 每日 04:30 |
| `.forecast`（可選） | `.venv-analysis/bin/python -m forecast tick`：接收健康度、飛過預告、每小時流量預測、高空風、估目的地（唔經 Django，DB 連線只讀） | StartInterval=300 |

`.forecast` 用離線分析嗰個 venv（`uv venv .venv-analysis && uv pip install -p .venv-analysis -r analysis/requirements.txt`），唔使掂 production 嘅 `.venv`。plist 同其他 interval job 一樣寫法：`ProgramArguments` 係 `.venv-analysis/bin/python`、`-m`、`forecast`、`tick`，`StartInterval` 300，stdout / stderr 去 `data/forecast.log` / `data/forecast.err`。裝好之後將 `forecast.enabled` 設做 `true`。

`ingest_pipeline` 入面 sequence：

1. `manage.py ingest`（subprocess wrap `src/ingest.py --once`）
2. `src/gap_fill.py`（容錯，rc 非零繼續）：由 `data/django-ingest.log` 搵返邊幾分鐘冇成功過一輪，用接收機嘅歷史快照補返（`gap_fill.mode`，預設關）。補嘅 row `raw_json` 有 `"gap_fill": true`，唔會觸發 push；每日自己同正常 ingest 嘅 row 對一次數，對唔上就唔寫
3. `manage.py enrich_registry`
4. `manage.py backfill_reg_browser`（容錯，rc 非零繼續）
5. `manage.py enrich_operator`
6. `manage.py build_passes`
7. `src/archive_raw.py`（容錯，rc 非零繼續）：將已完結嘅 UTC 日 `sightings_raw` 存檔做 `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz`（每輪最多 3 日）
8. `src/prune_raw.py`（容錯，rc 非零繼續）：清 30 日前嘅 `sightings_raw`，但唔會刪未存檔嘅日子

跑完 8 步之後仲會做三個即時提示，都獨立於上面 step：緊急 squawk push（睇返啱啱寫入嘅 raw，`tracking/services/squawk_alert.py`）、「第一次見」push（`tracking/services/first_seen.py`）同直升機群集 alert（`query_live` 即時快照 → detect → cooldown dedup → push）。

`browser_bulk_backfill.py` 會補：
- `registration`
- `country`
- `aircraft_type`（例如 `A21N`, `B77W`）
- `operator`（要 `fr24.enabled`，預設關）

規則：
- `registration / country / aircraft_type` 由接收機頁面補。查極都查唔齊嘅機愈隔愈耐先再查：頭兩次照試，之後隔 30 分鐘，再之後每 6 個鐘（`data/.reg-lookup-attempts.json`）
- `operator` 淨係 FR24 先補到；FR24 預設關，所以而家航空公司名靠 `enrich_operator`
- country 一律寫中文：對照表喺 `src/country_names.py`（206 個國家／地區），已有嘅中文唔會俾覆蓋；按登記號碼前綴分得出香港、澳門、開曼群島呢類地區

## 主要 management command

- `manage.py ingest`：抓 tar1090 `aircraft.json` 寫入 `sightings_raw`，並在 callsign HKE/UO 廣播 + registry 已 enrich registration 時送 push 通知到 `push.connie.hk`。寫入前檢查（`src/feed_filters.py`）：`aircraft.json` 嘅 `now` 同本機差超過 120 秒（接收機 JSON 凍結）就成輪唔寫入、exit 1；超過 60 秒冇訊息嘅機唔寫；高度、速度超出合理範圍（速度 > 800 kt）存 NULL，`raw_json` 照存原值
- `manage.py ingest_pipeline`：8 step sequence（上面 list）+ 緊急 squawk / 第一次見 / 直升機群集 push
- `manage.py enrich_registry`：新機入 registry；VRS standing-data 有嗰架機就即刻填登記 / 機型，冇就用 ICAO 前綴估國家
- `manage.py backfill_reg_browser`：browser-based REG backfill（quick source）
- `manage.py browser_bulk_backfill`：Playwright bulk backfill，掃缺 `registration / country / aircraft_type / operator` 嘅 ICAO，自動寫回 DB；補完後如果係 HKE / Hong Kong Express 同 callsign 廣播咗，會送 `HKE confirm` push（一日一次）。script 失敗會回非 0（launchd last exit code 睇得到）
- `manage.py enrich_operator`：按 flight prefix 補 operator / operator_country，冇就查 `callsign_operators`；唔會覆蓋已有嘅 operator
- `manage.py build_passes`：用 20 分鐘 gap 聚合 passes；同時用 `callsign_routes`（VRS）同 `aircraft_route_snapshots`（FR24）揾返 per-pass FROM / TO
- `manage.py healthcheck_alert`：feed watchdog，超過 1 小時冇 update 推 alert + 講 DB vs tar1090 邊度死。另外各自獨立監察（各有自己 dedup）：pass 落後 raw 超過一小時、chromium process 堆積、gunicorn worker timeout、備份過期（`backup.dir` / `backup.external_marker`，兩樣都冇設定就每星期提一次）、有備份但太耐冇做還原演習（`backup.drill_max_age_days`，每星期提一次）、raw 存檔落後超過 1 日、統計 cache 超過 3 小時冇更新、磁碟空間（部機同 MySQL container）、backfill job 30 分鐘冇一轉行得完、`data/django-app.log` 有新嘅 500 或者登入俾鎖、補缺口自我檢查連續失敗、接收機歷史鏡像連續兩晚冇抄到新檔（`globe_history.alert`，預設關）、forecast job 停咗（`forecast.enabled`）、接收健康度轉「收訊差」同回復（`forecast.reception_alert`，預設關）
- `manage.py refresh_stats_cache`：背景預先計算 `/api/stats` 同 `/api/discover` 嘅持久 JSON 快照，原子寫入 `data/stats-cache.json`（計唔到就保留舊檔）；跟住計最近 14 日嘅稀客排行，寫入 `data/rare-ranking.json`。兩樣各自獨立，一樣失敗唔阻另一樣；`--only stats` / `--only rare` 淨係做一樣
- `manage.py daily_maintenance`：`data/` 入面超過 50 MB 嘅 `*.log` / `*.err` 改名做 `.1`，下一次先壓做 `.1.gz`（每個留 3 代；gunicorn 嘅 access / error log 改名後會叫佢重開），再做 MySQL 備份（見下面「備份」），跟住由 VRS 更新 `callsign_routes` 同 `callsign_operators`，再抄接收機嘅 heatmap 歷史（`sync_globe_history`），最後重算年度回顧。`--only rotate` / `--only backup` / `--only vrs` / `--only globe` / `--only year` 淨係做其中一樣
- `manage.py sync_globe_history`：將接收機 `globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf`（一個 UTC 半小時一個檔）抄落 `data/globe_history/`。由新到舊，逐個檔驗完（gzip、記錄長度、時間屬於嗰個半小時）先落地，落咗地嘅檔永遠唔覆寫；可以隨時中斷再續，接收機本身冇嘅 slot 記喺 `mirror-state.json`，唔會再問。`globe_history.enabled` 未開就只印 `globe_history_skipped`（`--force` 照做）。`--max-requests 0` 一次過補晒歷史（約 12,800 個請求、每秒 3 個約 70 分鐘；每次最多跑 30 分鐘，再跑會接住做）；`--probe` 唯讀檢查接收機嘅檔啱唔啱預期；`--verify-db` 將鏡像一個 slot 同 `sightings_raw` 對數；`--retry-bad` 再試之前唔合格嘅 slot。抄完會將新齊嘅日子（48 個 slot 都搞掂）計入全歷史覆蓋圖 `data/coverage-history.json`，`--no-sync` 淨係做呢步、唔掂網絡。格式睇 `tracking/services/globe_heatmap.py`
- `manage.py refresh_year_review`：計年度回顧，寫入 `data/year-review/<年>.json`（由資料最早嗰年計到今年；今年計到尋日）。一年過咗之後，翌年 1 月 8 日起嗰年就定稿，唔再每日重算；補咗舊資料想重算就加 `--force`。`--year 2026` 淨係計一年
- `.venv-analysis/bin/python -m forecast tick`：forecast job 跑一次（launchd 每 5 分鐘）：由 `aircraft_passes` 計接收健康度、每小時流量預測同飛過預告（要讀 `push_rules` 同 `callsign_routes`）、由 `sightings_raw` 計高空風，另外一個鐘一次估冇航線班次嘅目的地區域（讀 `callsign_routes`、`sightings_raw` 近 28 日嘅位置、`data/vrs-standing-data/` 同 `config.json` 嘅接收機位置；未設位置或者未有 VRS 資料就自己跳過），寫入 `data/ml/`。DB 連線設做 read-only；第一次行會自己重播最近 60 日標返邊啲係「壞日」，停咗幾日再開會一次過補返。`--now 2026-12-23T12:00`（當而家係嗰個時間，試舊資料用）、`--out <目錄>`（寫去第二度）、`--only health,traffic`（淨係跑呢幾樣）
- `.venv-analysis/bin/python -m forecast backtest --from YYYY-MM-DD --to YYYY-MM-DD`：用歷史 pass 重播健康度規則，印會響幾多次、邊啲係壞日，同舊規則（60 分鐘冇 pass）比較。只讀，乜都唔寫；`--step 15` 改 tick 間隔（預設 5 分鐘）
- `.venv-analysis/bin/python -m forecast status`：印而家 `health.json` 嘅摘要
- `manage.py import_vrs_routes`：sparse clone／更新 [VRS standing-data](https://github.com/vradarserver/standing-data)（CC0）去 `data/vrs-standing-data/`，重建 `callsign_routes`：只留經過接收機 400 km 內嘅航線，多段航線揀最近接收機嗰段，名用「城市 (IATA)」（城市名跟 FR24 舊資料嘅寫法）。同一次會重建 `callsign_operators`（callsign 代號 → 航空公司名，揀名規則睇 `src/vrs_lookup.py`）。`--backfill-passes` 將 VRS 有航線嘅舊 pass 改用 VRS（改之前原值寫入 `data/route-backfill-*.jsonl.gz`），`--backfill-operators` 補冇航空公司名嘅舊 pass（原值寫入 `data/operator-backfill-*.jsonl.gz`），`--no-fetch` 唔上網，`--dry-run` 淨係數
- `manage.py normalise_countries`：將 `aircraft_registry_cache` 同 `aircraft_passes` 嘅國家名統一做中文（對照表 `src/country_names.py`）。預設淨係預覽，`--apply` 先寫；改之前原值寫入 `data/country-fix-*.jsonl.gz`。冇登記嘅機唔會由 ICAO 區段估國家（多數係雜訊或者應答機設錯）
- `manage.py seed_first_seen`：由 `aircraft_passes` 同 registry 起好 `first_seen` 表（每架機／每款機型／每個航空公司代號第一次見嘅記錄，「第一次見」push 靠佢知道乜嘢係新）。預設淨係預覽，`--apply` 先寫；可以重複跑，只補未有嘅
- `manage.py restore_raw_archive`：將 `data/raw-archive/` 嘅日檔讀返入 `sightings_raw`（由備份還原 DB 之後用，見下面「備份」）。淨係補 MySQL 一行都冇嘅日子，預設淨係睇保留期（30 日）入面嘅；預設淨係預覽，`--apply` 先寫。`--from` / `--to` 揀 UTC 日，`--new-ids` 由 MySQL 派新 id（存檔入面嘅 id 撞咗現有 row 先要），`--include-expired` 連過咗保留期嘅都寫（pipeline 下一轉 prune 會刪返，臨時分析先用）
- `manage.py restore_drill`：還原演習（見下面「備份」）：將備份還原入一個用完即棄嘅 MySQL container 再驗，唔掂現有嘅 DB；`--dump` / `--tail` 指定備份檔，`--raw-days` 驗 raw 存檔最新幾多日。結果寫入 `data/restore-drill.json`
- `manage.py unlock_login`：清走登入失敗計數，即刻解鎖（本機密碼登入先用到）

過渡期：management command 全部 thin wrapper（`tracking/services/runner.py` → `subprocess.run`），裡面跑舊 `src/*.py` 嘅 logic。第二期可以慢慢 refactor 入 `tracking/services/` + `enrichment/services/` 做 import 模式。

舊 `src/*.py` 仲喺 working tree，做 rollback safety net。14 日穩定後可以 archive 入 `src/_archived/`。

## Logs / DB

- `data/django-{web,ingest,backfill,healthcheck,stats-cache,maintenance}.{log,err}`：6 個 launchd job 各自 stdout / stderr
- `data/forecast.log` / `data/forecast.err`：forecast job 嘅 stdout（一行一個 JSON：每個 tick 一行，另外有 `baselines_built`、`day_closed`、`traffic_built`、`winds_daily`、`passes_built`、`dest_built`、`task_failed`）/ stderr
- `data/django-access.log` / `data/django-error.log`：gunicorn。access log 每行尾段係代理轉交嘅訪客 header（`cf-connecting-ip`、`x-forwarded-for`、`x-forwarded-proto`、`cf-visitor`）、處理時間（微秒）同 worker pid
- `data/django-app.log`：Django 自己嘅警告 / 錯誤（500 嘅 traceback、CSRF 失敗、登入鎖），一行一個 JSON
- `data/ingest.log` / `data/browser_bulk_backfill.log`：舊 script 直接寫嘅 detailed log
- 舊 log：`*.log.1`（啱啱改名）同 `*.log.1.gz` … `*.log.3.gz`（`daily_maintenance` 壓縮，`.1.gz` 最新）
- `data/.healthcheck_state.json`：feed watchdog 嘅 dedup state（last_alert_at + last_alerted）
- `data/stats-cache.json`：`/api/stats` + `/api/discover` 嘅每小時統計快照（`refresh_stats_cache` 寫，web request 只讀）
- `data/rare-ranking.json`：最近 14 日嘅每日稀客排行（`refresh_stats_cache` 寫，`/api/rare` 只讀）
- `data/year-review/<年>.json`：年度回顧（`daily_maintenance` 寫，`/api/year/<年>` 只讀）；同目錄嘅 `range-cache.json` 係逐日最遠距離嘅內部 cache，唔會 serve
- `data/login-throttle/`：登入失敗計數（檔案 cache，gunicorn 幾個 worker 共用；本機密碼登入先用到）
- `data/.gap-fill-state.json` / `data/.reg-lookup-attempts.json`：補缺口同接收機頁面查詢嘅狀態
- `data/restore-drill.json`：上次還原演習嘅結果（`restore_drill` 寫，`healthcheck_alert` 讀）
- `data/globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf`：接收機 heatmap 歷史嘅鏡像（`sync_globe_history` 寫，內容同接收機嗰邊一樣；全年約 150 MB）；同目錄嘅 `mirror-state.json` 記低接收機本身冇嘅 slot 同上次抄嘅結果
- `data/coverage-history.json`：全歷史覆蓋圖嘅逐日聚合（每日每個方位最遠幾遠；`sync_globe_history` 寫，`refresh_stats_cache` 讀，唔會 serve）。單獨一個跳點唔計，要同一架機前後兩點或者第二架機佐證。舊日子係用計嗰陣 `receiver.lat` / `lon` 計嘅：改咗座標想重計，將個檔改名再行 `manage.py sync_globe_history --no-sync`
- `data/ml/`：forecast job 嘅輸出，只有佢寫。`health.json`（接收健康度，`/api/forecast` 讀）、`state.json`（狀態機同當日累積）、`baselines.json`（尋日同今日嘅常客表、今日嘅流量參考，每日第一個 tick 重建）、`days.jsonl`（每日結算：收訊差同斷線各幾耐、係咪壞日，只加唔改）、`health-YYYY-MM.jsonl`（每個 tick 一行，連 `would_alert`）、`traffic.json`（今日同聽日每個鐘嘅流量預測同範圍，今日已過嘅鐘連實際數，`/api/forecast` 讀）、`traffic-base.json`（預測本身，每日第一個 tick 重建）、`traffic-log.jsonl`（每日一行預測對實際，只加唔改）、`winds.json`（而家各高度嘅風同急流，`/api/forecast` 讀）、`winds-daily.jsonl`（每日一行急流強度，只加唔改）、`pass-forecast.json`（符合推送規則嘅班次預告同而家嘅狀態，`/api/forecast` 讀）、`pass-base.json`（尋日、今日、聽日全部常客嘅預計時刻同前一程表，每日第一個 tick 重建）、`pass-log.jsonl`（每個預告一行預測對實際，記到前日為止，只加唔改；第一次行會補返近 28 日，新加嘅規則由加嗰日起先記）、`dest.json`（近 28 日冇航線班次嘅估計目的地區域同自我檢查結果，一個鐘重建一次；`/api/forecast` 讀摘要，`/api/aircraft` 逐行讀估計）、`dest-log.jsonl`（每個估計一行：日期、pass、呼號、區域、來源，記到尋日為止，每日午夜（JST）過後一個鐘先結，等跨午夜嘅班次飛完；只加唔改；第一次行會補返近 28 日並標 `seeded`；日後個呼號喺 `callsign_routes` 有咗航線就攞嚟對返）。全部輸出都冇位置、距離同方位
- MySQL：`127.0.0.1:3308`（`compose.yaml` 嘅 `plane-history-mysql-1`，資料喺 Docker volume `plane-history_mysql-data`），DB `plane_history`（connection info 喺 `src/config.json` 入面）

## 備份

`daily_maintenance` 每日 04:30 做三樣，各自獨立（一樣失敗照做其餘，最後先報錯）：

1. 將 `data/raw-archive/` 未有嘅日檔抄去 `backup.dir/raw-archive/`。唔使 DB，DB 死咗嗰日照樣抄到；備份度嘅日檔永遠唔刪
2. 主 dump `plane_history-<UTC 時間>.sql.gz`：用 `docker exec … mysqldump --single-transaction` 備份 `plane_history` DB，`sightings_raw` 除外（MySQL 只留 30 日，長期 raw 喺 `data/raw-archive/`）
3. raw tail `plane_history-<同一個時間>.raw-tail.sql.gz`：`sightings_raw` 嘅表結構，加未存檔嗰幾日（通常得今日）嘅 row；有主 dump 先做

三樣加埋先係完整嘅還原。主 dump 留最新 14 份（`backup.keep`），raw tail 跟主 dump 一齊留、一齊刪。

- 啟用：喺外置碟 / NAS 開個目錄，填入 `src/config.json` → `backup.dir`；`backup.container` 係 MySQL 嘅 Docker container 名（用 `compose.yaml` 就係 `plane-history-mysql-1`）。`dir` 留空 = 未啟用，`daily_maintenance` 只會印 `backup_skipped`
- 目錄唔存在就當失敗，**唔會自動建立**：碟冇掛嗰陣唔會靜靜雞寫落系統碟
- 密碼經環境變數 `MYSQL_PWD` 帶入 container，唔會出現喺 `ps` 睇到嘅 argv；備份檔權限 0600（入面有 `auth_user` 密碼 hash 同 session）
- 先寫暫存檔，驗過 mysqldump 尾行 `Dump completed` 同 gzip CRC 先改做正式檔名，唔會留低半截備份
- `healthcheck_alert`：`backup.dir` 有填嘅話，目錄唔見、未有備份或者最新一份超過 36 小時都會 push（24 小時 dedup）
- 部機以外嘅備份（例如另一個 script 每日推上 NAS）：將佢每次成功先寫嘅標記檔路徑填入 `backup.external_marker`，標記檔超過 `backup.external_max_age_hours`（預設 30）冇更新、或者搵唔到，`healthcheck_alert` 就會 push。`backup.dir` 同 `backup.external_marker` 都係空 = 資料得呢部機一份，每星期提一次
- 手動備份：`.venv/bin/python manage.py daily_maintenance --only backup`
- 還原演習：`.venv/bin/python manage.py restore_drill`。備份有冇用要還原過先知：開一個用完即棄嘅 MySQL container（名 `plane-history-restore-drill-<隨機>`，只聽 `127.0.0.1` 一個隨機 port，限 768 MB／一個 CPU，image 係 `backup.drill_image`，本機冇都唔會自動下載），將備份灌入去，驗表齊唔齊、主要嘅表有冇 row、最新嘅 pass 幾時、raw 存檔最新兩日寫唔寫得返入去，驗完即刪，**唔掂現有嘅 DB**。冇指定就用 `backup.dir` 最新嗰份；`backup.dir` 冇設定就即場 dump 一份嚟試（驗到流程同 dump 格式，驗唔到放喺第二度嗰份備份）。放喺 NAS 嘅備份：攞一個檔落嚟，`restore_drill --dump <檔>`（其他 mysqldump 出嘅成個 DB 都得；呢個 project 嘅主 dump 就加 `--tail <raw tail>`）。結果寫入 `data/restore-drill.json`；有備份但未做過、上次失敗、或者超過 `backup.drill_max_age_days`（預設 100）日冇做，`healthcheck_alert` 每星期提一次
- 還原：先 `launchctl bootout` ingest / backfill job，再順序跑下面三步。主 dump 會 DROP 再重建備份入面嘅表；raw tail 會 DROP 再重建 `sightings_raw`，所以一定要喺 `restore_raw_archive` **之前**灌；`restore_raw_archive` 將保留期（30 日）入面、MySQL 一行都冇嘅日子由 `data/raw-archive/` 讀返入去（預設淨係預覽，`--apply` 先寫）。全新嘅 MySQL 唔使另外跑 `src/init_db.py`。連部機個碟都冇咗嘅話，先將 `backup.dir/raw-archive/` 抄返去 `data/raw-archive/`

```bash
read -rs MYSQL_PWD && export MYSQL_PWD
for f in plane_history-YYYYMMDDTHHMMSSZ.sql.gz plane_history-YYYYMMDDTHHMMSSZ.raw-tail.sql.gz; do
  gunzip -c "<backup.dir>/$f" | docker exec -i -e MYSQL_PWD <container> mysql -u plane_history plane_history
done
.venv/bin/python manage.py restore_raw_archive --apply
```

## 外部監察

`healthcheck_alert` 同網站喺同一部機：部機死咗、重開機之後未登入（launchd job 要登入先行）或者斷咗網，佢自己出唔到聲。`scripts/external_watchdog.py` 係一個獨立 script（淨係用 Python 3 嘅 stdlib，唔使成個 repo），抄去另一部機（例如 NAS），用 cron／工作排程每 5 分鐘行一次：

```bash
python3 external_watchdog.py --url mac=http://192.168.x.x:8765/api/health \
    --push-secret-file /path/to/push-secret --state-file /path/to/watchdog-state.json
```

- `--url 名=網址` 可以寫幾個（例如一個直接打部機、一個打公開網址），各自計；HTTP 200 而且 `status` 係 `ok` 先當正常（即係網站同 DB 都起到；接收機停咗由部機自己嘅 `healthcheck_alert` 報）。網址用嘅 host 要喺 `django.allowed_hosts` 入面
- 連續 2 次（`--fail-after`）唔正常先通知，之後每 6 個鐘（`--repeat-hours`）再提一次，好返通知一次；通知送唔到，下次行再試
- 通知有兩條路，最少揀一條：`--push-secret-file`（同呢個 project 一樣嘅 HMAC push，secret 放喺 `chmod 600` 嘅檔）、`--notify-command`（行一個本機指令，通知文字做最後一個 argument，例如 NAS 自己嘅通知工具）。push server 如果同部機喺同一部機或者同一個網絡，部機死咗或者成屋斷網嗰陣 push 一樣送唔到，嗰陣要靠第二條路
- `--dry-run`：照查照印，唔通知亦唔改 state 檔，裝之前試用

## Web UI

`web.plist` 啟動 gunicorn `:8765`（bind `0.0.0.0`，LAN 都可達；worker / log 格式喺 `gunicorn.conf.py`）。直接開 `http://127.0.0.1:8765/` 或者 LAN `http://192.168.x.x:8765/`。

頁面：`/`（首頁）、`/details`（搜尋 / filter / sort）、`/stats`（統計 + 長窗口發現）、`/year/<年>/`（年度回顧）、`/map`（即時地圖）、`/aircraft/<hex>/`（單機歷史）、`/about`（關於 / 系統健康）、`/admin/`（Django admin，readonly tracking / editable registry cache）。三語切換（繁中 / 日 / 英）。

JSON API：
- `/api/stats`：每小時快照嘅統計數據（7 日 / 24h histogram、heatmap、top 10、紀錄榜、日曆、羅盤、速度分佈、peak alt、busiest hour）
- `/api/discover`：同一份每小時快照嘅 discovery curve、rare finds、altitude 分佈、全 DB top 10 ICAO（`/stats` 頁同時 fetch 呢條同 `/api/stats`）
- 兩條都**淨係讀** `data/stats-cache.json`，唔會喺 request 入面跑慢 SQL；快照未生成 / 版本唔啱就回 503 `stats_cache_unavailable`，成功會帶 `X-Stats-Cache-Generated-At` header（前端攞嚟顯示快照時間）
- `/api/stats` 嘅覆蓋圖（`coverage` 係近 30 日，`coverage_all` 係全歷史；未有接收機歷史鏡像嗰陣 `coverage_all` 係 `null`）未登入攞到公開版（圓心化整到 0.05° 格），登入咗先係用接收機真座標計嗰份
- `/api/rare?day=YYYY-MM-DD`：某個 JST 日嘅稀客排行（頭 20 架，連分數、badge、每樣之前見過幾多日），**淨係讀** `data/rare-ranking.json`。快照未生成回 503 `rare_ranking_unavailable`；日子早過最舊嗰日或者遲過今日回 404 `out_of_range`（連 `available_from` / `available_to`）；範圍內但未計好就 `pending: true`。成功會帶 `X-Rare-Ranking-Generated-At` header
- `/api/year/<年>`：嗰年嘅年度回顧，**淨係讀** `data/year-review/<年>.json`。未計好回 404 `year_review_unavailable`；成功會帶 `X-Year-Review-Generated-At` header。`final: true` 即係嗰年已經定稿
- `/api/forecast`：forecast job 嘅輸出：`health`（接收健康度：狀態、分數、應見／見到幾多常客、流量比、門檻、24 小時走勢）、`traffic`（今日同聽日每個鐘嘅流量預測同範圍、今日實際數、近 28 日準確度）、`winds`（各高度嘅風速、風向同氣溫，急流，近 28 日每日急流強度）同 `passes`（符合推送規則嘅班次預告：預計時刻同範圍、狀態、前一程調整、航線、近 28 日準確度），另外有 `dest`（冇航線班次估目的地嘅摘要：近 28 日要估幾多班、估到幾多、每個區域同來源各幾多、兩個來源嘅自我檢查、事後對返）。**淨係讀** `data/ml/` 嘅 JSON；job 未裝、停咗，或者個檔太耐冇更新（`health` 同 `passes` 20 分鐘，`dest` 26 個鐘，其餘 60 分鐘），嗰段就係 `null`，`/stats` 對應嘅面板會自己收埋。未見到嘅常客名單（`missing`）同成段 `passes`（睇得出用戶留意緊邊啲班次）登入咗先有；`dest` 喺 `forecast.dest.publish` 開之前都係登入咗先有
- `/api/live`：tar1090 即時飛機（地圖用，含 registry enrichment，1 秒 TTL cache）
- `/api/aircraft?icao=`：單機歷史（registry + passes 聚合，含 per-pass FROM / TO）。冇航線而又估到目的地區域嘅 pass 行會多一個 `dest_est`（`{region, source}`，`/api/aircraft/passes` 一樣），同 `to_airport` 分開；`forecast.dest.publish` 開之前登入咗先有
- `/api/aircraft/track?icao=&from=&to=`：單一 pass 嘅航跡（畫 alt + gs profile chart、路線地圖同重播用）。回 `{points, source, step}`：`source` 係 `raw`（`sightings_raw`，每分鐘一點，只留 30 日）、`heatmap`（接收機歷史鏡像，15 秒一點；raw 入面冇座標嘅樣本照留）或者 `none`。鏡像嘅航跡要登入先有（`globe_history.public` 開咗先對未登入開放）。`from` / `to` 必填、要帶時區、最長 12 個鐘；未登入按訪客 IP 限速（60 次／分鐘、2000 次／日）
- `/api/today?day=&sort=&country=&operator=&type=&cat=&from=&to=`：home + details 頁用，rows + filter dropdown options（`cat` = ADS-B emitter category 分組）
- `/api/summary?day=`：home 頁 operator breakdown + total aircraft count
- `/api/about`：接收機 / feed 狀態
- `/api/me`：current user info（nav 用嚟揀 login / account 顯示）
- `/api/health`：健康檢查（200 / 503）

## 測試 / lint

```bash
.venv/bin/python manage.py test    # 全部係 SimpleTestCase，唔會起 test database
uvx ruff check .                   # 規則喺 ruff.toml
```

GitHub Actions（`.github/workflows/ci.yml`）每次 push / PR 都會跑呢兩樣，config 用 `src/config.example.json`。

## 備註

- `samples` = 今日同一 ICAO 在 `sightings_raw` 入面出現嘅 row 數
- `passes` = 以 20 分鐘 gap 聚合後嘅經過次數
- 航線：`aircraft_passes.from_airport / to_airport` 係每程航線。`build_passes` 先用 callsign 喺 `callsign_routes`（VRS standing-data，`daily_maintenance` 每日更新）揾，冇先用 `aircraft_route_snapshots`：每次 `browser_bulk_backfill` 由 FR24 攞到 from/to，而 10 分鐘內仲收到嗰架機嘅 callsign，先記低一條 `(icao, flight, from, to, observed_at)`（舊 snapshot 冇呢個限制，約四成配錯 callsign）。`build_passes` 只重算最近 3 日，所以 VRS 更新唔會改到舊 pass。`/details` 同 `/stats` 嘅出發地／目的地用每程航線（一日幾程就用最後一程），冇先用 registry（架機最後一次 FR24 查到嗰程）
- Raw retention：`sightings_raw` 只留 30 日（`src/prune_raw.py`，pipeline 最後一步），`aircraft_passes` 永久留。所以 map track / profile chart 只回溯得 30 日（登入後，再早嘅 pass 會改用接收機歷史鏡像嘅 15 秒位置畫，睇 `globe_history`），但 `/details` 同統計嘅舊日子照樣有（老過 retention floor 嘅日子由 passes 砌 row）。個 floor 係 `MIN(sightings_raw.seen_at)` 度出，所以 raw 表空嘅話（未 ingest 過 / 啱啱清空）就冇 floor、亦唔會 fallback
- Raw 存檔：`src/archive_raw.py` 將每個已完結嘅 UTC 日 raw 寫成 `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz`（每行一條 row，`raw_json` 係 object，每日約 1 MB），永久留，俾離線分析用。`prune_raw.py` 唔會刪未存檔嘅日子，存檔壞咗 raw 只會喺 MySQL 積，`python3 src/healthcheck.py` 會顯示未存檔日數
- `/api/live` 用 module-level dict cache（process-local，restart 即清，無需 Redis）
- `/api/stats` + `/api/discover` 用 file-backed 快照（`data/stats-cache.json`），gunicorn 讀之前用 mtime 判斷要唔要 reload，寫入用 `os.replace()` 原子取代，唔會讀到寫一半嘅 JSON
- REG bulk backfill 依賴 Python `playwright` + `chromium`（venv 入面裝晒）
- 前端 Three.js + Leaflet self-host 喺 `static/vendor/`（`base.html` importmap 把 `three` 指過去、Leaflet 用 `{% static %}`），auth 頁零第三方可執行 JS，連 vendored LICENSE（THREE MIT / Leaflet BSD-2）。Radar 背景而家係 `base.html` default `radar_bg`，login / 後台頁都有。地圖 tiles（Esri World Dark Gray）+ planespotters 相維持外部（圖片、非可執行）
- `push.connie.hk` 使用 HMAC header 驗證，Python notifier 用 `openssl + curl` 兼容現有 shell 簽名流程
- Feed watchdog 兩次 alert 之間 dedup 6 小時，避免重複轟炸；recovery（feed 返來）會 send 一次 `✓ recovered` confirm
- `/coverage` 同 `/api/coverage` 已 cut（意義不明），舊 URL 301 redirect 入 `/`
- i18n：`/about/` 用 gettext + `.po`，其他 page 仍用 `web/_legacy_strings.py` 嘅 STRINGS dict（過渡期），cookie set `django_language` 同 legacy `lang` 兩個並存

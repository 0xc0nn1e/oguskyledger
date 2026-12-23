# 尾久 SKYLEDGER · TOKYO

[繁體中文](README.md) · **日本語** · [English](README.en.md)

東京・尾久の自宅受信機で取得した航空機データを記録・可視化する個人開発プロジェクトです。
自宅に設置した ADS-B 受信機から航空機データを取得し、MySQL に履歴を保存。Django + DRF + gunicorn によるバックエンド API と Web ダッシュボードで可視化、HKE 便がエリアに入ったらリアルタイムで push 通知も送信します。

https://flight.connie.hk/

# 技術スタック
- フロントエンド
 HTML · CSS · vanilla JS · Three.js · Leaflet（すべて self-host vendor、サードパーティの実行可能 JS ゼロ）
- バックエンド
Python 3.14 · Django 5 · DRF · gunicorn
- データベース
MySQL · PyMySQL
- 受信機
Raspberry Pi · dump1090 / readsb / tar1090
- デプロイ
macOS launchd · gunicorn · whitenoise
- 通知
push.connie.hk (HMAC)


ローカル ADS-B 航空機通過レコーダー（receiver mode）+ Django web stack。

## screenshot
*FrontPage*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_01_resize.png)

*Map*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_02_resize.png)

*rawdata*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_03_resize.png)


*stats*

![Demo screenshot](https://flight.connie.hk/static/img/screenshot_04_resize.png)

## 機能

- 60 秒ごとに tar1090 `aircraft.json` を取得
- 3 分ごとに `registration / country / aircraft_type` を自動補完
- `operator` は 2 つの経路で補完
  - まず flight prefix から推定（例：`HKE`）
  - さらに条件に合う aircraft は FR24 aircraft page で実際の operator を補完
- Web ダッシュボード（SKYLEDGER レーダーテーマ）複数ページ：
  - `/`：トップ、recent contacts + 当日の operator group + 4 つの stat tile（PEAK ALT から最高高度の機体へジャンプ可）
  - `/details`：過去の航空機コンタクト検索 / filter（会社・機種・**カテゴリ CAT**・路線・国・高度）+ sort。CAT は ADS-B emitter category のグループ（飛行機 / ヘリ / グライダー / 気球 / パラシュート / 超軽量機 / ドローン / 宇宙機 / 地上車両 / 障害物 / 未分類）。「残っている最古の raw」の日より古い日付（通常は 30 日 retention の外）は自動的に `aircraft_passes` から row を組み立てるので、古い日も同じように検索できる。ただし `sightings_raw` が空だと floor が取れず、fallback は働かない
  - `/stats`：7 日間の便数、直近 24 時間の毎時 histogram、**直近 30 日 weekday × hour heatmap**、TOP 10（機種 / 会社 / 出発 / 目的地 / **ICAO** 7 日 + 全 DB）、peak altitude、busiest hour；**記録・歴代ベスト**（最速 / 最長滞在の pass / 最も忙しかった日）、**通年カレンダー heatmap**（日別 pass 数、約 53 週）、**進行方位コンパス**（直近 7 日の track を 16 方位に分布）、**最速 TOP 10**、**対地速度の分布 histogram**；**ロングウィンドウ**：累計 unique ICAO 発見曲線、最高高度分布 histogram、レア機リスト（1〜2 回だけの ICAO）。ページ上部に snapshot の更新時刻を表示。日別 / 毎時グラフは**完了した期間のみ**（histogram は昨日から 7 日、24h は完了した 24 時間分）を表示し、途中の期間がゼロに落ちたように見えるのを回避。`/discover` 旧 URL は 301 redirect
  - `/map`：リアルタイム地図、tar1090 live 位置、FR24 風スムーズ移動、click で詳細 popup（`/api/live` は 1 秒 TTL cache、複数 client が同一 fetch を共有）
  - `/aircraft/<hex>/`：単機の履歴（集計統計、日別出現、**SVG 速度・高度 dual-axis profile chart**、通過記録に per-pass FROM / TO + **速度レンジ**、planespotters 写真、enrichment データ鮮度 badge）—— `/`、`/details`、`/map` から機体をクリックして遷移。旧 `/aircraft?icao=` URL は自動 redirect
  - `/about`：受信機ステータス + uptime + records today + feed health
  - `/api/health`：monitoring endpoint（DB ok で 200、死んだら 503）
- ICAO の前に category emoji：🚁 ヘリ（A7）、🪁 グライダー（B1）、🎈 気球 / UAV（B2/B6）、🚗 地上車両（C\*）；旅客機は noise を避けるため空白
- 3 言語 i18n（繁体中文 / 日本語 / 英語）：Django gettext + .po + JavaScriptCatalog（`/about/` は完全 swap、他ページは過渡期で legacy STRINGS dict）
- Django 内蔵 auth + custom login template（`/accounts/login/`；旧 `/login` は 301 redirect）
- 受信局が受信できた aircraft はすべて「自宅で受信」とみなす
- Push ルール（`/push-rules/`、login 後に編集可）：callsign / icao / registration / type / route / country の prefix で match、ヒット + enrich 済みで push 送信（機体ごと 1 日 1 回 dedup）。デフォルトは HKE / Hong Kong Express（`HKE confirm: <flight no> | <reg> | <from>>HKG`）
- **ヘリ集結による事故 alert**：複数のヘリが狭い範囲に集結（通常は近くで事故 / 災害、報道機 + 警察・消防のヘリが集まる）→ `/map` にリアルタイム警告バナー + 範囲円 + member ハイライト、同時に push 送信（map を開いていなくても届く）。しきい値（機数 / 半径 / クールダウン）は `/admin/web/siteconfig/` で調整、`push_log` で cooldown dedup；on/off は `/push-rules/` の「システム通知」section
- **Feed watchdog**：15 分ごとに `MAX(sightings_raw.seen_at)` を check、1 時間以上 update が無ければ DB / tar1090 のどちらが落ちたか push alert
- MySQL に書き込み
- macOS launchd で自動実行

## データソース

- tar1090 JSON endpoint: `http://192.168.x.x:8080/data/aircraft.json`
- tar1090 aircraft page: `http://192.168.x.x:8080/?icao=<HEX>`
- Receiver: `192.168.x.x`

## 設定

```bash
cp src/config.example.json src/config.json
# src/config.json を編集：source.aircraft_json_url（実際の tar1090 URL）、
#                     mysql.password、push.secret、
#                     django.secret_key（下のコマンドでランダム生成）、
#                     django.debug、django.allowed_hosts
.venv/bin/python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```

MySQL は repo の `compose.yaml` で起動する（MySQL 8.4、container `plane-history-mysql-1`、`127.0.0.1:3308` のみで待ち受け、再起動後は自動で立ち上がる）。パスワードファイルは git に入れない `secrets/` に置く：

```bash
mkdir -m 700 secrets
# mysql_password は src/config.json の mysql.password と同じ値にする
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

# 2. fake-initial（既存の MySQL table に接続するが再 create しない）
.venv/bin/python manage.py migrate --fake-initial
.venv/bin/python manage.py createsuperuser

# 3. pipeline を試走
.venv/bin/python manage.py ingest_pipeline
.venv/bin/python manage.py browser_bulk_backfill
.venv/bin/python manage.py healthcheck_alert
.venv/bin/python manage.py refresh_stats_cache
```

## 自動実行（launchd · 6 つの plist）

```bash
cp com.connie.plane-history.{web,ingest,backfill,healthcheck,stats-cache,maintenance}.plist ~/Library/LaunchAgents/
for L in web ingest backfill healthcheck stats-cache maintenance; do
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.connie.plane-history.$L.plist
done
```

| Plist | 内容 | Schedule |
|---|---|---|
| `.web` | gunicorn `:8765`（`0.0.0.0` bind、LAN から到達可） | KeepAlive |
| `.ingest` | `manage.py ingest_pipeline` 7 step sequential | StartInterval=60 |
| `.backfill` | `manage.py browser_bulk_backfill` | StartInterval=180 |
| `.healthcheck` | `manage.py healthcheck_alert` | StartInterval=900 |
| `.stats-cache` | `/api/stats` + `/api/discover` の永続 snapshot を事前計算 | StartInterval=3600 |
| `.maintenance` | `manage.py daily_maintenance`：log rotation + MySQL バックアップ + VRS 航路更新 | 毎日 04:30 |

`ingest_pipeline` 内の sequence：

1. `manage.py ingest`（`src/ingest.py --once` を subprocess wrap）
2. `manage.py enrich_registry`
3. `manage.py backfill_reg_browser`（耐障害、rc 非ゼロでも継続）
4. `manage.py enrich_operator`
5. `manage.py build_passes`
6. `src/archive_raw.py`（耐障害、rc 非ゼロでも継続）：終わった UTC 日の `sightings_raw` を `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz` に保存（1 回最大 3 日）
7. `src/prune_raw.py`（耐障害、rc 非ゼロでも継続）：30 日より古い `sightings_raw` を削除。ただし未保存の日は削除しない

7 step の後にヘリ集結 alert（`query_live` のリアルタイム snapshot → detect → cooldown dedup → push）を実行。上の step とは独立。

`browser_bulk_backfill.py` が補完：
- `registration`
- `country`
- `aircraft_type`（例：`A21N`, `B77W`）
- `operator`

ルール：
- `registration / country / aircraft_type` を優先補完
- `operator` は条件に合う aircraft を FR24 aircraft page で補完
- country はできる限り中国語化（例：`台灣`, `新加坡`, `加拿大`, `盧森堡`, `馬來西亞`）

## 主要 management command

- `manage.py ingest`：tar1090 `aircraft.json` を取得して `sightings_raw` に書き込み、callsign HKE/UO ブロードキャスト + registry が registration を enrich 済みのとき `push.connie.hk` へ push 通知。書き込み前のチェック（`src/feed_filters.py`）：`aircraft.json` の `now` がローカル時刻と 120 秒以上ずれていれば（受信機 JSON の凍結）その回は書き込まず exit 1、60 秒以上メッセージの無い機体は書かない、高度・速度が妥当な範囲外（速度 > 800 kt）なら NULL で保存し、`raw_json` は元の値のまま
- `manage.py ingest_pipeline`：7 step sequence（上記リスト）+ ヘリ集結 push
- `manage.py enrich_registry`：prefix/country fallback enrichment
- `manage.py backfill_reg_browser`：browser ベースの REG backfill（quick source）
- `manage.py browser_bulk_backfill`：Playwright bulk backfill、`registration / country / aircraft_type / operator` 欠けの ICAO を掃いて DB に書き戻し、補完後 HKE / Hong Kong Express かつ callsign ブロードキャスト済みなら `HKE confirm` push（1 日 1 回）
- `manage.py enrich_operator`：flight prefix で operator / operator_country を補完（browser / FR24 が補った operator を空値で上書きしない）
- `manage.py build_passes`：20 分 gap で passes 集計；同時に `callsign_routes`（VRS）と `aircraft_route_snapshots`（FR24）で per-pass FROM / TO を復元
- `manage.py healthcheck_alert`：feed watchdog、1 時間以上 update 無しで alert + DB vs tar1090 のどちらが落ちたか。`backup.dir` 設定時はバックアップが古くなっていないかも確認。raw アーカイブが 1 日以上遅れた場合も alert
- `manage.py refresh_stats_cache`：`/api/stats` と `/api/discover` の永続 JSON snapshot をバックグラウンドで事前計算し、`data/stats-cache.json` へアトミックに書き込み（計算失敗時は旧ファイルを保持）
- `manage.py daily_maintenance`：`data/` 内で 50 MB を超えた `*.log` / `*.err` を `.1` にリネームし、次回の実行で `.1.gz` に圧縮（各 3 世代保持。gunicorn の access / error log はリネーム後に開き直させる）、続けて MySQL バックアップ（下記「バックアップ」）、最後に VRS から `callsign_routes` を更新。`--only rotate` / `--only backup` / `--only vrs` でどれか一つだけ実行
- `manage.py import_vrs_routes`：[VRS standing-data](https://github.com/vradarserver/standing-data)（CC0）を `data/vrs-standing-data/` に sparse clone／更新し、`callsign_routes` を再構築：受信機から 400 km 以内を通る航路だけを残し、複数区間の航路は受信機に一番近い区間を選び、空港名は「都市 (IATA)」（都市名は FR24 の旧データの表記に合わせる）。`--backfill-passes` で VRS に航路がある過去の pass を VRS に置き換え（元の値は先に `data/route-backfill-*.jsonl.gz` へ書き出す）、`--no-fetch` はネットに出ない、`--dry-run` は件数を数えるだけ

過渡期：management command はすべて thin wrapper（`tracking/services/runner.py` → `subprocess.run`）で、中身は旧 `src/*.py` の logic を実行。第二期で `tracking/services/` + `enrichment/services/` に import 方式へ徐々に refactor 予定。

旧 `src/*.py` は working tree に残し、rollback safety net とする。14 日安定後に `src/_archived/` へ archive 可能。

## Logs / DB

- `data/django-{web,ingest,backfill,healthcheck,stats-cache,maintenance}.{log,err}`：6 つの launchd job それぞれの stdout / stderr
- `data/ingest.log` / `data/browser_bulk_backfill.log`：旧 script が直接書く detailed log
- 古い log：`*.log.1`（リネーム直後）と `*.log.1.gz` … `*.log.3.gz`（`daily_maintenance` が圧縮、`.1.gz` が最新）
- `data/.healthcheck_state.json`：feed watchdog の dedup state（last_alert_at + last_alerted）
- `data/stats-cache.json`：`/api/stats` + `/api/discover` の毎時統計 snapshot（`refresh_stats_cache` が書き、web request は読むだけ）
- MySQL：`127.0.0.1:3308`（`compose.yaml` の `plane-history-mysql-1`、データは Docker volume `plane-history_mysql-data`）、DB `plane_history`（connection info は `src/config.json`）

## バックアップ

`daily_maintenance` が毎日 04:30 に `docker exec … mysqldump --single-transaction` で `plane_history` DB をバックアップし（`sightings_raw` は除外：MySQL には 30 日分しか残らず、長期の raw は `data/raw-archive/` にある）、gzip して `backup.dir` に書き込む。ついでに `data/raw-archive/` の日別ファイルのうちまだ無いものを `backup.dir/raw-archive/` へコピー。DB バックアップは最新 14 個を保持（`backup.keep`）、raw アーカイブは削除しない。

- 有効化：外付けディスク / NAS にディレクトリを作り、`src/config.json` → `backup.dir` に設定。`backup.container` は MySQL の Docker container 名（repo の `compose.yaml` なら `plane-history-mysql-1`）。`dir` が空なら無効で、`daily_maintenance` は `backup_skipped` を出すだけ
- ディレクトリが無ければ失敗扱いで、**自動作成はしない**：ディスク未接続時に黙ってシステムディスクへ書かないため
- パスワードは環境変数 `MYSQL_PWD` で container に渡し、`ps` で見える argv には出ない。バックアップファイルは 0600（`auth_user` のパスワードハッシュと session を含む）
- まず一時ファイルに書き、mysqldump 末尾の `Dump completed` と gzip CRC を確認してから正式なファイル名にするので、書きかけのバックアップは残らない
- `healthcheck_alert`：`backup.dir` 設定時、ディレクトリが無い・バックアップがまだ無い・最新が 36 時間以上前のいずれかで push（24 時間 dedup）
- 手動バックアップ：`.venv/bin/python manage.py daily_maintenance --only backup`
- 復元：先に ingest / backfill job を `launchctl bootout` してから以下を実行（バックアップ内の table を DROP して作り直す。`sightings_raw` はそのまま）：

```bash
read -rs MYSQL_PWD && export MYSQL_PWD
gunzip -c <backup.dir>/plane_history-YYYYMMDDTHHMMSSZ.sql.gz \
  | docker exec -i -e MYSQL_PWD <container> mysql -u plane_history plane_history
```

## Web UI

`web.plist` が gunicorn `:8765` を起動（`0.0.0.0` bind、LAN からも到達可）。`http://127.0.0.1:8765/` または LAN `http://192.168.x.x:8765/` を開く。

ページ：`/`（トップ）、`/details`（検索 / filter / sort）、`/stats`（統計 + ロングウィンドウ発見）、`/map`（リアルタイム地図）、`/aircraft/<hex>/`（単機履歴）、`/about`（About / システム健康）、`/admin/`（Django admin、readonly tracking / editable registry cache）。3 言語切替（繁体中文 / 日本語 / 英語）。

JSON API：
- `/api/stats`：毎時 snapshot の統計データ（7 日 / 24h histogram、heatmap、top 10、記録、カレンダー、コンパス、速度分布、peak alt、busiest hour）
- `/api/discover`：同じ毎時 snapshot の discovery curve、rare finds、altitude 分布、全 DB top 10 ICAO（`/stats` ページはこれと `/api/stats` を同時 fetch）
- 両方とも `data/stats-cache.json` を**読むだけ**で、request 内で重い SQL は走らせない。snapshot 未生成 / バージョン不一致なら 503 `stats_cache_unavailable`、成功時は `X-Stats-Cache-Generated-At` header 付き（フロントが snapshot 時刻表示に使用）
- `/api/live`：tar1090 リアルタイム機体（地図用、registry enrichment 含む、1 秒 TTL cache）
- `/api/aircraft?icao=`：単機履歴（registry + passes 集計、per-pass FROM / TO 含む）
- `/api/aircraft/track?icao=&from=&to=`：単一 pass の sightings_raw 軌跡（alt + gs profile chart 用）
- `/api/today?day=&sort=&country=&operator=&type=&cat=&from=&to=`：home + details ページ用、rows + filter dropdown options（`cat` = ADS-B emitter category グループ）
- `/api/summary?day=`：home ページ operator breakdown + total aircraft count
- `/api/about`：受信機 / feed ステータス
- `/api/me`：current user info（nav で login / account 表示の判定）
- `/api/health`：ヘルスチェック（200 / 503）

## 備考

- `samples` = 当日同一 ICAO が `sightings_raw` に出現した row 数
- `passes` = 20 分 gap で集計した通過回数
- 航路：`aircraft_passes.from_airport / to_airport` は便ごとの航路。`build_passes` はまず callsign で `callsign_routes`（VRS standing-data、`daily_maintenance` が毎日更新）を引き、無ければ `aircraft_route_snapshots` を使う：`browser_bulk_backfill` は FR24 の from/to を取得し、その機体の callsign を 10 分以内に受信していた場合だけ `(icao, flight, from, to, observed_at)` を記録（以前の snapshot にはこの条件が無く、約 4 割が別の callsign と組み合わさっていた）。`build_passes` は直近 3 日しか再計算しないので、VRS の更新で過去の pass は変わらない。`/details` と `/stats` の出発地／目的地は便ごとの航路（1 日に複数便あれば最後の便）を使い、無ければ registry（機体について FR24 で最後に見えた航路）
- Raw retention：`sightings_raw` は 30 日だけ保持（`src/prune_raw.py`、pipeline 最終 step）、`aircraft_passes` は永久保存。よって map track / profile chart は 30 日まで遡れるが、`/details` や統計は古い日付でも表示可（retention floor より古い日は passes から row を組み立て）。floor は `MIN(sightings_raw.seen_at)` から求めるので、raw table が空（未 ingest / 直後に全削除）なら floor 無し = fallback も無し
- Raw アーカイブ：`src/archive_raw.py` が終わった UTC 日ごとに raw を `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz` に書き出す（1 行 1 row、`raw_json` は object、1 日約 1 MB）。永久保存でオフライン分析用。`prune_raw.py` は未保存の日を削除しないので、アーカイブが壊れても raw が MySQL に溜まるだけ。未保存の日数は `python3 src/healthcheck.py` で確認
- `/api/live` は module-level dict cache（process-local、restart で即クリア、Redis 不要）
- `/api/stats` + `/api/discover` は file-backed snapshot（`data/stats-cache.json`）。gunicorn は読む前に mtime で reload 要否を判定、書き込みは `os.replace()` でアトミック置換なので書きかけ JSON を読むことはない
- REG bulk backfill は Python `playwright` + `chromium` に依存（venv に install 済み）
- フロントエンドの Three.js + Leaflet は `static/vendor/` に self-host（`base.html` importmap で `three` を vendor に向け、Leaflet は `{% static %}`）、auth ページはサードパーティ実行可能 JS ゼロ、vendored LICENSE も同梱（THREE MIT / Leaflet BSD-2）。Radar 背景は `base.html` default `radar_bg` に統一、login / 管理ページにも表示。地図 tiles（Esri World Dark Gray）+ planespotters 写真は外部のまま（画像、非実行）
- `push.connie.hk` は HMAC header 認証、Python notifier は `openssl + curl` で既存 shell 署名フローと互換
- Feed watchdog は alert 間で 6 時間 dedup、重複連投を回避；recovery（feed 復帰）時に `✓ recovered` confirm を 1 回送信
- `/coverage` と `/api/coverage` は cut（意味不明）、旧 URL は `/` に 301 redirect
- i18n：`/about/` は gettext + `.po`、他ページは `web/_legacy_strings.py` の STRINGS dict（過渡期）、cookie は `django_language` と legacy `lang` の両方を併存

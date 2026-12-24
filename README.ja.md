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
- `registration / country / aircraft_type` を自動補完：VRS standing-data にある機体はすぐ補完、それ以外は 3 分ごとに受信機のページで照会
- `operator` は 2 つの経路で補完
  - まず flight prefix から推定（例：`HKE`）
  - 次に callsign の先頭 3 文字で `callsign_operators` を引く（このサイト自身の履歴 + VRS standing-data から作成、毎日更新）。FR24 は 2026-05 から照会できなくなったため、デフォルトでは照会しない（`fr24.enabled`）
- ingest が止まっていた間（DB に接続できない、マシンが未ログイン…）の数分は、受信機自身が保持している約 8 時間分の snapshot から埋め戻す（`gap_fill.mode`、デフォルトは off）
- 受信機自身の位置履歴（readsb `globe_history` の heatmap ファイル、15 秒ごとの位置）を毎晩そのまま `data/globe_history/` にコピーする（`globe_history.enabled`、デフォルトは off）。受信機側にしか無かった履歴の控えになる
- Web ダッシュボード（SKYLEDGER レーダーテーマ）複数ページ：
  - `/`：トップ、recent contacts + 当日の operator group + 4 つの stat tile（PEAK ALT から最高高度の機体へジャンプ可）
  - `/details`：過去の航空機コンタクト検索 / filter（会社・機種・**カテゴリ CAT**・路線・国・高度）+ sort。CAT は ADS-B emitter category のグループ（飛行機 / ヘリ / グライダー / 気球 / パラシュート / 超軽量機 / ドローン / 宇宙機 / 地上車両 / 障害物 / 未分類）。「残っている最古の raw」の日より古い日付（通常は 30 日 retention の外）は自動的に `aircraft_passes` から row を組み立てるので、古い日も同じように検索できる。ただし `sightings_raw` が空だと floor が取れず、fallback は働かない
  - `/stats`：7 日間の便数、直近 24 時間の毎時 histogram、**直近 30 日 weekday × hour heatmap**、TOP 10（機種 / 会社 / 出発 / 目的地 / **ICAO** 7 日 + 全 DB）、peak altitude、busiest hour；**記録・歴代ベスト**（最速 / 最長滞在の pass / 最も忙しかった日）、**通年カレンダー heatmap**（日別 pass 数、約 53 週）、**進行方位コンパス**（直近 7 日の track を 16 方位に分布）、**受信範囲チャート**（16 方位それぞれの最遠受信距離。直近 30 日と、受信機履歴ミラーから計算した全期間を切り替え可能）、**最速 TOP 10**、**対地速度の分布 histogram**；**ロングウィンドウ**：累計 unique ICAO 発見曲線、最高高度分布 histogram、レア機リスト（1〜2 回だけの ICAO）。ページ上部に snapshot の更新時刻を表示。日別 / 毎時グラフは**完了した期間のみ**（histogram は昨日から 7 日、24h は完了した 24 時間分）を表示し、途中の期間がゼロに落ちたように見えるのを回避。`/discover` 旧 URL は 301 redirect
  - `/map`：リアルタイム地図、tar1090 live 位置、FR24 風スムーズ移動、click で詳細 popup（`/api/live` は 1 秒 TTL cache、複数 client が同一 fetch を共有）
  - `/aircraft/<hex>/`：単機の履歴（集計統計、日別出現、**SVG 速度・高度 dual-axis profile chart**、pass ごとのルートマップと ▶ 再生、通過記録に per-pass FROM / TO + **速度レンジ**、planespotters 写真、enrichment データ鮮度 badge）—— `/`、`/details`、`/map` から機体をクリックして遷移。旧 `/aircraft?icao=` URL は自動 redirect
  - `/about`：受信機ステータス + uptime + records today + feed health
  - `/api/health`：monitoring endpoint（DB ok で 200、死んだら 503）
- ICAO の前に category emoji：🚁 ヘリ（A7）、🪁 グライダー（B1）、🎈 気球 / UAV（B2/B6）、🚗 地上車両（C\*）；旅客機は noise を避けるため空白
- 3 言語 i18n（繁体中文 / 日本語 / 英語）：Django gettext + .po + JavaScriptCatalog（`/about/` は完全 swap、他ページは過渡期で legacy STRINGS dict）
- Django 内蔵 auth + custom login template（`/accounts/login/`；旧 `/login` は 301 redirect）
- ログイン保護：同じ IP から 15 分以内に 10 回、同じユーザー名で 1 時間以内に 20 回間違えると一時的にロック（`manage.py unlock_login` ですぐ解除）。リバースプロキシ経由の http は https へ 301 redirect でき、https で発行する cookie には `Secure` を付け、HSTS も有効にできる（`src/config.json` → `django`）
- プライバシー：未ログインで見えるカバレッジ図は丸めた中心（0.05° グリッド、受信機の実座標ではない）で描く。`/api/aircraft/track` は 1 回につき最長 12 時間まで、未ログインは訪問者 IP ごとにレート制限
- 受信局が受信できた aircraft はすべて「自宅で受信」とみなす
- Push ルール（`/push-rules/`、login 後に編集可）：callsign / icao / registration / type / route / country の prefix で match、ヒット + enrich 済みで push 送信（機体ごと 1 日 1 回 dedup）。約 3 分待っても登録記号が補完できなければ hex のまま送信し、送信に失敗したら約 1・2・5・10 分後、その後は 30 分ごとに再試行（機体ごと 1 日最大 8 回）。デフォルトは HKE / Hong Kong Express（`HKE confirm: <flight no> | <reg> | <from>>HKG`）
- **ヘリ集結による事故 alert**：複数のヘリが狭い範囲に集結（通常は近くで事故 / 災害、報道機 + 警察・消防のヘリが集まる）→ `/map` にリアルタイム警告バナー + 範囲円 + member ハイライト、同時に push 送信（map を開いていなくても届く）。しきい値（機数 / 半径 / クールダウン）は `/admin/web/siteconfig/` で調整、`push_log` で cooldown dedup；on/off は `/push-rules/` の「システム通知」section
- **緊急スコーク push**：機体が 2 回続けて（約 1 分）7500 / 7600 / 7700 を出していれば push を送信。map を開いていなくても届く（地図の表示は従来どおり）。同じ機体・同じコードは 6 時間に 1 回まで。on/off は同じく `/push-rules/` の「システム通知」
- **「初飛来」push**：機種・航空会社コード（コールサイン先頭 3 文字）・機体を初めて受信したときに 1 機につき 1 通送信。例：「★ 第一次見（新航空公司、新註冊號）· PEX32G | VQ-BXG | FA8X | Pelican Express | 百慕達」。3 種類それぞれにスイッチあり（`/push-rules/` の「システム通知」）：新機種と新しい航空会社は初期設定オン、新しい登録番号は 1 日に数機あるため初期設定オフ。記録は `first_seen` テーブル（過去分は `manage.py seed_first_seen` で作成）。コールサインの打ち間違い（機体がすでに別の会社のもの）は新しい航空会社として扱わない
- **毎日の珍客ランキング**：トップページに「本日の珍客」リスト（`/api/rare`、直近 14 日分を選択可）。機体・機種・航空会社・登録国が過去に何日見られたかで珍しさを採点し、少ないほど高得点。新機種・新しい航空会社は必ず上位に来る。`refresh_stats_cache` が毎時事前計算し（`tracking/services/rare_ranking.py`）、web は `data/rare-ranking.json` を読むだけ
- **年間まとめ**：`/year/<年>/`（`/year/` は最新の年へ移動）で 1 年分を 1 ページに集約：便数・機体数・機種・運航会社・登録国の合計、最も忙しかった日、機体数が最多の日、最高高度・最速・最長滞在・最遠距離、月別の便数、年間カレンダー、よく来る機体と珍しい機体／機種／運航会社、路線と登録国の TOP 10、時間帯別、米軍機。`daily_maintenance` が毎日事前計算し（`tracking/services/year_review.py`）、web は `data/year-review/<年>.json` を読むだけ。最遠距離は `data/raw-archive/` と受信機履歴ミラー（`data/globe_history/`、ある場合）の位置から計算し、公開版カバレッジ図と同じく 0.05° グリッドに丸めた位置だけを使う。公開するのは整数 km のみで、方位も座標も出さない
- **Feed watchdog**：15 分ごとに `MAX(sightings_raw.seen_at)` を check、1 時間以上 update が無ければ DB / tar1090 のどちらが落ちたか push alert。同じ job で pass の遅れ、バックアップ、raw アーカイブ、統計 cache、ディスク容量、backfill job、サイトの 500 / ログインロック、ギャップ補完のセルフチェックも監視（下の `healthcheck_alert` を参照）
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

その他の設定は `src/config.example.json` にデフォルト値があるので、必要なときだけ変更する：

- `django.trusted_proxies` + `django.client_ip_header`：リバースプロキシの IP と、訪問者 IP を渡してくる header（Cloudflare なら `CF-Connecting-IP`）。ログイン回数制限と API のレート制限が訪問者を見分けるのに使う。未設定なら常に `REMOTE_ADDR`
- `django.secure_proxy_header`：どの header のどの値が「訪問者は https」を意味するか（デフォルトは `X-Forwarded-Proto: https`）
- `django.https_redirect` / `django.hsts_seconds`：プロキシ経由の http を https へ転送、HSTS の秒数。デフォルトは off。header の設定を誤ると全員が redirect ループになるので、access log で header を確認してから有効にする
- `fr24.enabled`：FR24 の照会を再び有効にする（デフォルトは off）
- `gap_fill.mode`：`off`（デフォルト）/ `dry-run`（何を補完するか報告するだけで DB には書かない）/ `fill`
- `globe_history`：受信機の heatmap 履歴のローカルミラー。`enabled`（デフォルト `false`）を有効にするまでコピーしない。`base_url` が空なら `source.aircraft_json_url` から導出（`…/globe_history/`）。`start_date` はどこまで遡って補完するか。`rate_per_sec`（デフォルト 3、上限 5）と `max_requests`（デフォルトは一晩 3000 件、0 = 無制限）は受信機へのリクエスト制限。`alert` を有効にすると、二晩続けて新しいファイルが取れない場合に push する。`track_source` は `/aircraft/<icao>/` の航跡をどこから描くか（`auto`（デフォルト）：その pass のミラーが揃っていればミラーの 15 秒位置、`fallback`：raw が削除済みの場合のみ、`off`：使わない）。`public`（デフォルト `false`）を有効にすると未ログインでもミラーの航跡が見える
- `backup.external_marker` / `backup.external_max_age_hours`：このマシン以外で取るバックアップ（下記「バックアップ」）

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
| `.web` | gunicorn `:8765`（`0.0.0.0` bind、LAN から到達可。設定は `gunicorn.conf.py`：gthread worker 2 個 × 4 thread） | KeepAlive |
| `.ingest` | `manage.py ingest_pipeline` 8 step sequential | StartInterval=60 |
| `.backfill` | `manage.py browser_bulk_backfill` | StartInterval=180 |
| `.healthcheck` | `manage.py healthcheck_alert` | StartInterval=900 |
| `.stats-cache` | `/api/stats` + `/api/discover` の永続 snapshot と毎日の珍客ランキング（`/api/rare`）を事前計算 | StartInterval=3600 |
| `.maintenance` | `manage.py daily_maintenance`：log rotation + MySQL バックアップ + VRS 航路／航空会社名の更新 + 受信機履歴のミラー + 年間まとめ | 毎日 04:30 |

`ingest_pipeline` 内の sequence：

1. `manage.py ingest`（`src/ingest.py --once` を subprocess wrap）
2. `src/gap_fill.py`（耐障害、rc 非ゼロでも継続）：`data/django-ingest.log` から成功した回の無い分を探し、受信機の snapshot 履歴から埋め戻す（`gap_fill.mode`、デフォルトは off）。埋め戻した row は `raw_json` に `"gap_fill": true` が入り、push は発生しない。1 日 1 回、通常の ingest で入った row と項目ごとに突き合わせ、一致しなければ書き込まない
3. `manage.py enrich_registry`
4. `manage.py backfill_reg_browser`（耐障害、rc 非ゼロでも継続）
5. `manage.py enrich_operator`
6. `manage.py build_passes`
7. `src/archive_raw.py`（耐障害、rc 非ゼロでも継続）：終わった UTC 日の `sightings_raw` を `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz` に保存（1 回最大 3 日）
8. `src/prune_raw.py`（耐障害、rc 非ゼロでも継続）：30 日より古い `sightings_raw` を削除。ただし未保存の日は削除しない

8 step の後に、上の step とは独立した 3 つのリアルタイム通知を実行：緊急スコーク push（直前に書き込んだ raw を確認、`tracking/services/squawk_alert.py`）、「初飛来」push（`tracking/services/first_seen.py`）、ヘリ集結 alert（`query_live` のリアルタイム snapshot → detect → cooldown dedup → push）。

`browser_bulk_backfill.py` が補完：
- `registration`
- `country`
- `aircraft_type`（例：`A21N`, `B77W`）
- `operator`（`fr24.enabled` が必要、デフォルトは off）

ルール：
- `registration / country / aircraft_type` は受信機のページから補完。何度照会しても揃わない機体は間隔を空けていく：最初の 2 回は続けて試し、3 回目は 30 分後、その後は 6 時間ごと（`data/.reg-lookup-attempts.json`）
- `operator` は FR24 でしか補完できない。FR24 はデフォルトで off なので、航空会社名は現在 `enrich_operator` が補う
- country は必ず中国語で保存：対照表は `src/country_names.py`（206 の国／地域）。既にある中国語名は上書きしない。登録記号の prefix から香港・マカオ・ケイマン諸島などの地域を区別する

## 主要 management command

- `manage.py ingest`：tar1090 `aircraft.json` を取得して `sightings_raw` に書き込み、callsign HKE/UO ブロードキャスト + registry が registration を enrich 済みのとき `push.connie.hk` へ push 通知。書き込み前のチェック（`src/feed_filters.py`）：`aircraft.json` の `now` がローカル時刻と 120 秒以上ずれていれば（受信機 JSON の凍結）その回は書き込まず exit 1、60 秒以上メッセージの無い機体は書かない、高度・速度が妥当な範囲外（速度 > 800 kt）なら NULL で保存し、`raw_json` は元の値のまま
- `manage.py ingest_pipeline`：8 step sequence（上記リスト）+ 緊急スコーク / 初飛来 / ヘリ集結 push
- `manage.py enrich_registry`：新しい機体を registry に追加。VRS standing-data にその機体があれば登録記号 / 機種をすぐ補完し、無ければ ICAO prefix から国を推定
- `manage.py backfill_reg_browser`：browser ベースの REG backfill（quick source）
- `manage.py browser_bulk_backfill`：Playwright bulk backfill、`registration / country / aircraft_type / operator` 欠けの ICAO を掃いて DB に書き戻し、補完後 HKE / Hong Kong Express かつ callsign ブロードキャスト済みなら `HKE confirm` push（1 日 1 回）。script が失敗したら非ゼロで終了する（launchd の last exit code で分かる）
- `manage.py enrich_operator`：flight prefix で operator / operator_country を補完し、無ければ `callsign_operators` を引く。既にある operator は上書きしない
- `manage.py build_passes`：20 分 gap で passes 集計；同時に `callsign_routes`（VRS）と `aircraft_route_snapshots`（FR24）で per-pass FROM / TO を復元
- `manage.py healthcheck_alert`：feed watchdog、1 時間以上 update 無しで alert + DB vs tar1090 のどちらが落ちたか。そのほか個別に監視（それぞれ独自の dedup）：pass が raw より 1 時間以上遅れている、chromium process の溜まり、gunicorn worker timeout、バックアップの期限切れ（`backup.dir` / `backup.external_marker`。どちらも未設定なら週 1 回通知）、raw アーカイブの 1 日以上の遅れ、統計 cache が 3 時間以上更新されない、ディスク容量（マシンと MySQL container 内）、backfill job が 30 分間 1 回も完走しない、`data/django-app.log` に新しい 500 やログインロック、ギャップ補完セルフチェックの連続失敗、受信機履歴のミラーが二晩続けて新しいファイルを取れていない（`globe_history.alert`、デフォルトは off）
- `manage.py refresh_stats_cache`：`/api/stats` と `/api/discover` の永続 JSON snapshot をバックグラウンドで事前計算し、`data/stats-cache.json` へアトミックに書き込み（計算失敗時は旧ファイルを保持）。続けて直近 14 日分の珍客ランキングを計算し `data/rare-ranking.json` へ書き込む。2 つは独立しており、片方が失敗してももう片方は更新される。`--only stats` / `--only rare` で片方だけ実行
- `manage.py daily_maintenance`：`data/` 内で 50 MB を超えた `*.log` / `*.err` を `.1` にリネームし、次回の実行で `.1.gz` に圧縮（各 3 世代保持。gunicorn の access / error log はリネーム後に開き直させる）、続けて MySQL バックアップ（下記「バックアップ」）、続けて VRS から `callsign_routes` と `callsign_operators` を更新、続けて受信機の heatmap 履歴をコピー（`sync_globe_history`）、最後に年間まとめを再計算。`--only rotate` / `--only backup` / `--only vrs` / `--only globe` / `--only year` でどれか一つだけ実行
- `manage.py sync_globe_history`：受信機の `globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf`（UTC の 30 分ごとに 1 ファイル）を `data/globe_history/` にコピーする。新しい順に取得し、ファイルごとに検証（gzip、レコード長、時刻がその 30 分に収まること）してから保存、保存済みのファイルは決して上書きしない。いつ中断しても再開でき、受信機側に無い slot は `mirror-state.json` に記録して再取得しない。`globe_history.enabled` が off なら `globe_history_skipped` を出すだけ（`--force` で実行）。`--max-requests 0` で履歴を一度に補完（約 12,800 リクエスト、毎秒 3 件で約 70 分。1 回の実行は最長 30 分で止まり、次回が続きから再開）。`--probe` は受信機のファイルが想定どおりかを読み取りのみで確認、`--verify-db` はミラーの 1 slot を `sightings_raw` と突き合わせ、`--retry-bad` は検証に失敗した slot を再試行。実行後、そろった日（48 slot すべて確定）を全期間カバレッジ用の `data/coverage-history.json` に追加する。`--no-sync` はこの処理だけを行い、ネットワークには触れない。形式は `tracking/services/globe_heatmap.py` を参照
- `manage.py refresh_year_review`：年間まとめを計算して `data/year-review/<年>.json` に書き込む（データのある最初の年から今年まで。今年は前日分まで）。年が終わると翌年 1 月 8 日以降はその年を確定とし、毎日の再計算をやめる。過去データを補完した後に再計算したいときは `--force`。`--year 2026` で 1 年分だけ計算
- `manage.py import_vrs_routes`：[VRS standing-data](https://github.com/vradarserver/standing-data)（CC0）を `data/vrs-standing-data/` に sparse clone／更新し、`callsign_routes` を再構築：受信機から 400 km 以内を通る航路だけを残し、複数区間の航路は受信機に一番近い区間を選び、空港名は「都市 (IATA)」（都市名は FR24 の旧データの表記に合わせる）。同じ実行で `callsign_operators`（callsign の符号 → 航空会社名。名前の選び方は `src/vrs_lookup.py`）も再構築する。`--backfill-passes` で VRS に航路がある過去の pass を VRS に置き換え（元の値は先に `data/route-backfill-*.jsonl.gz` へ書き出す）、`--backfill-operators` で航空会社名の無い過去の pass を補完（元の値は `data/operator-backfill-*.jsonl.gz` へ）、`--no-fetch` はネットに出ない、`--dry-run` は件数を数えるだけ
- `manage.py normalise_countries`：`aircraft_registry_cache` と `aircraft_passes` の国名を中国語に統一（対照表は `src/country_names.py`）。デフォルトはプレビューのみで、`--apply` で書き込む。変更前の値は先に `data/country-fix-*.jsonl.gz` へ書き出す。登録記号の無い機体は ICAO ブロックから国を推定しない（ほとんどがノイズか設定ミスのトランスポンダ）
- `manage.py seed_first_seen`：`aircraft_passes` と registry から `first_seen` テーブルを作成（機体・機種・航空会社コードごとの初受信記録。「初飛来」push が何が新しいかを判断するのに使う）。既定はプレビューのみ、`--apply` で書き込み。何度実行しても不足分だけ追加
- `manage.py unlock_login`：ログイン失敗の回数をクリアし、すぐロックを解除

過渡期：management command はすべて thin wrapper（`tracking/services/runner.py` → `subprocess.run`）で、中身は旧 `src/*.py` の logic を実行。第二期で `tracking/services/` + `enrichment/services/` に import 方式へ徐々に refactor 予定。

旧 `src/*.py` は working tree に残し、rollback safety net とする。14 日安定後に `src/_archived/` へ archive 可能。

## Logs / DB

- `data/django-{web,ingest,backfill,healthcheck,stats-cache,maintenance}.{log,err}`：6 つの launchd job それぞれの stdout / stderr
- `data/django-access.log` / `data/django-error.log`：gunicorn。access log の各行の末尾は、プロキシが渡してくる訪問者の header（`cf-connecting-ip`、`x-forwarded-for`、`x-forwarded-proto`、`cf-visitor`）、処理時間（マイクロ秒）、worker pid
- `data/django-app.log`：Django 自身の警告 / エラー（500 の traceback、CSRF 失敗、ログインロック）、1 行 1 JSON
- `data/ingest.log` / `data/browser_bulk_backfill.log`：旧 script が直接書く detailed log
- 古い log：`*.log.1`（リネーム直後）と `*.log.1.gz` … `*.log.3.gz`（`daily_maintenance` が圧縮、`.1.gz` が最新）
- `data/.healthcheck_state.json`：feed watchdog の dedup state（last_alert_at + last_alerted）
- `data/stats-cache.json`：`/api/stats` + `/api/discover` の毎時統計 snapshot（`refresh_stats_cache` が書き、web request は読むだけ）
- `data/rare-ranking.json`：直近 14 日分の毎日の珍客ランキング（`refresh_stats_cache` が書き、`/api/rare` は読むだけ）
- `data/year-review/<年>.json`：年間まとめ（`daily_maintenance` が書き、`/api/year/<年>` は読むだけ）。同じディレクトリの `range-cache.json` は日ごとの最遠距離の内部 cache で、配信しない
- `data/login-throttle/`：ログイン失敗の回数（ファイル cache、gunicorn の worker 間で共有）
- `data/.gap-fill-state.json` / `data/.reg-lookup-attempts.json`：ギャップ補完と受信機ページ照会の状態
- `data/globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf`：受信機の heatmap 履歴のミラー（`sync_globe_history` が書き、内容は受信機側と同一。年間約 150 MB）。同じディレクトリの `mirror-state.json` は受信機側に無い slot と前回の実行結果を記録する
- `data/coverage-history.json`：全期間カバレッジ図の日別集計（各日・各方位の最遠距離。`sync_globe_history` が書き、`refresh_stats_cache` が読む。配信はしない）。単独の飛び点は数えない（同じ機体の連続 2 点、または 2 機目による裏付けが必要）。過去の日は計算時の `receiver.lat` / `lon` のまま。座標を変えて再計算したいときは、このファイルを改名してから `manage.py sync_globe_history --no-sync` を実行する
- MySQL：`127.0.0.1:3308`（`compose.yaml` の `plane-history-mysql-1`、データは Docker volume `plane-history_mysql-data`）、DB `plane_history`（connection info は `src/config.json`）

## バックアップ

`daily_maintenance` が毎日 04:30 に `docker exec … mysqldump --single-transaction` で `plane_history` DB をバックアップし（`sightings_raw` は除外：MySQL には 30 日分しか残らず、長期の raw は `data/raw-archive/` にある）、gzip して `backup.dir` に書き込む。ついでに `data/raw-archive/` の日別ファイルのうちまだ無いものを `backup.dir/raw-archive/` へコピー。DB バックアップは最新 14 個を保持（`backup.keep`）、raw アーカイブは削除しない。

- 有効化：外付けディスク / NAS にディレクトリを作り、`src/config.json` → `backup.dir` に設定。`backup.container` は MySQL の Docker container 名（repo の `compose.yaml` なら `plane-history-mysql-1`）。`dir` が空なら無効で、`daily_maintenance` は `backup_skipped` を出すだけ
- ディレクトリが無ければ失敗扱いで、**自動作成はしない**：ディスク未接続時に黙ってシステムディスクへ書かないため
- パスワードは環境変数 `MYSQL_PWD` で container に渡し、`ps` で見える argv には出ない。バックアップファイルは 0600（`auth_user` のパスワードハッシュと session を含む）
- まず一時ファイルに書き、mysqldump 末尾の `Dump completed` と gzip CRC を確認してから正式なファイル名にするので、書きかけのバックアップは残らない
- `healthcheck_alert`：`backup.dir` 設定時、ディレクトリが無い・バックアップがまだ無い・最新が 36 時間以上前のいずれかで push（24 時間 dedup）
- このマシン以外で取るバックアップ（例：別の script が毎日 NAS へ送る）：その script が成功するたびに書くマーカーファイルのパスを `backup.external_marker` に設定する。マーカーが見つからない、または `backup.external_max_age_hours`（デフォルト 30）より古いと `healthcheck_alert` が push する。`backup.dir` と `backup.external_marker` が両方とも空ならデータはこのマシンにしか無いので、週 1 回通知する
- 手動バックアップ：`.venv/bin/python manage.py daily_maintenance --only backup`
- 復元：先に ingest / backfill job を `launchctl bootout` してから以下を実行（バックアップ内の table を DROP して作り直す。`sightings_raw` はそのまま）：

```bash
read -rs MYSQL_PWD && export MYSQL_PWD
gunzip -c <backup.dir>/plane_history-YYYYMMDDTHHMMSSZ.sql.gz \
  | docker exec -i -e MYSQL_PWD <container> mysql -u plane_history plane_history
```

## Web UI

`web.plist` が gunicorn `:8765` を起動（`0.0.0.0` bind、LAN からも到達可。worker / log 形式は `gunicorn.conf.py`）。`http://127.0.0.1:8765/` または LAN `http://192.168.x.x:8765/` を開く。

ページ：`/`（トップ）、`/details`（検索 / filter / sort）、`/stats`（統計 + ロングウィンドウ発見）、`/year/<年>/`（年間まとめ）、`/map`（リアルタイム地図）、`/aircraft/<hex>/`（単機履歴）、`/about`（About / システム健康）、`/admin/`（Django admin、readonly tracking / editable registry cache）。3 言語切替（繁体中文 / 日本語 / 英語）。

JSON API：
- `/api/stats`：毎時 snapshot の統計データ（7 日 / 24h histogram、heatmap、top 10、記録、カレンダー、コンパス、速度分布、peak alt、busiest hour）
- `/api/discover`：同じ毎時 snapshot の discovery curve、rare finds、altitude 分布、全 DB top 10 ICAO（`/stats` ページはこれと `/api/stats` を同時 fetch）
- 両方とも `data/stats-cache.json` を**読むだけ**で、request 内で重い SQL は走らせない。snapshot 未生成 / バージョン不一致なら 503 `stats_cache_unavailable`、成功時は `X-Stats-Cache-Generated-At` header 付き（フロントが snapshot 時刻表示に使用）
- `/api/stats` のカバレッジ図（`coverage` は直近 30 日、`coverage_all` は全期間。受信機履歴ミラーが無い間は `coverage_all` は `null`）は、未ログインには公開版（中心を 0.05° グリッドに丸めたもの）を返し、受信機の実座標で計算したものはログイン時のみ
- `/api/rare?day=YYYY-MM-DD`：指定した JST 日の珍客ランキング（上位 20 機、スコア・バッジ・各項目が過去に見られた日数つき）。`data/rare-ranking.json` を**読むだけ**。snapshot 未生成なら 503 `rare_ranking_unavailable`、最古の日より前または今日より後の日付は 404 `out_of_range`（`available_from` / `available_to` つき）、範囲内で未計算の日は `pending: true`。成功時は `X-Rare-Ranking-Generated-At` header を付ける
- `/api/year/<年>`：その年の年間まとめ。`data/year-review/<年>.json` を**読むだけ**。未計算なら 404 `year_review_unavailable`、成功時は `X-Year-Review-Generated-At` header を付ける。`final: true` はその年が確定済みという意味
- `/api/live`：tar1090 リアルタイム機体（地図用、registry enrichment 含む、1 秒 TTL cache）
- `/api/aircraft?icao=`：単機履歴（registry + passes 集計、per-pass FROM / TO 含む）
- `/api/aircraft/track?icao=&from=&to=`：単一 pass の航跡（alt + gs profile chart、ルートマップ、再生用）。`{points, source, step}` を返す：`source` は `raw`（`sightings_raw`、1 分ごと、30 日保持）、`heatmap`（受信機履歴のミラー、15 秒ごと。位置の無い raw サンプルは残す）、または `none`。ミラーの航跡はログインが必要（`globe_history.public` を有効にすると未ログインにも公開）。`from` / `to` は必須で、タイムゾーン付き、最長 12 時間。未ログインは訪問者 IP ごとにレート制限（60 回／分、2000 回／日）
- `/api/today?day=&sort=&country=&operator=&type=&cat=&from=&to=`：home + details ページ用、rows + filter dropdown options（`cat` = ADS-B emitter category グループ）
- `/api/summary?day=`：home ページ operator breakdown + total aircraft count
- `/api/about`：受信機 / feed ステータス
- `/api/me`：current user info（nav で login / account 表示の判定）
- `/api/health`：ヘルスチェック（200 / 503）

## テスト / lint

```bash
.venv/bin/python manage.py test    # すべて SimpleTestCase、test database は作らない
uvx ruff check .                   # ルールは ruff.toml
```

GitHub Actions（`.github/workflows/ci.yml`）が push / PR のたびにこの 2 つを実行する。config は `src/config.example.json` を使う。

## 備考

- `samples` = 当日同一 ICAO が `sightings_raw` に出現した row 数
- `passes` = 20 分 gap で集計した通過回数
- 航路：`aircraft_passes.from_airport / to_airport` は便ごとの航路。`build_passes` はまず callsign で `callsign_routes`（VRS standing-data、`daily_maintenance` が毎日更新）を引き、無ければ `aircraft_route_snapshots` を使う：`browser_bulk_backfill` は FR24 の from/to を取得し、その機体の callsign を 10 分以内に受信していた場合だけ `(icao, flight, from, to, observed_at)` を記録（以前の snapshot にはこの条件が無く、約 4 割が別の callsign と組み合わさっていた）。`build_passes` は直近 3 日しか再計算しないので、VRS の更新で過去の pass は変わらない。`/details` と `/stats` の出発地／目的地は便ごとの航路（1 日に複数便あれば最後の便）を使い、無ければ registry（機体について FR24 で最後に見えた航路）
- Raw retention：`sightings_raw` は 30 日だけ保持（`src/prune_raw.py`、pipeline 最終 step）、`aircraft_passes` は永久保存。よって map track / profile chart は 30 日まで遡れるが（ログイン時、それより古い pass は受信機履歴ミラーの 15 秒位置から描く。`globe_history` を参照）、`/details` や統計は古い日付でも表示可（retention floor より古い日は passes から row を組み立て）。floor は `MIN(sightings_raw.seen_at)` から求めるので、raw table が空（未 ingest / 直後に全削除）なら floor 無し = fallback も無し
- Raw アーカイブ：`src/archive_raw.py` が終わった UTC 日ごとに raw を `data/raw-archive/sightings-YYYY-MM-DD.jsonl.gz` に書き出す（1 行 1 row、`raw_json` は object、1 日約 1 MB）。永久保存でオフライン分析用。`prune_raw.py` は未保存の日を削除しないので、アーカイブが壊れても raw が MySQL に溜まるだけ。未保存の日数は `python3 src/healthcheck.py` で確認
- `/api/live` は module-level dict cache（process-local、restart で即クリア、Redis 不要）
- `/api/stats` + `/api/discover` は file-backed snapshot（`data/stats-cache.json`）。gunicorn は読む前に mtime で reload 要否を判定、書き込みは `os.replace()` でアトミック置換なので書きかけ JSON を読むことはない
- REG bulk backfill は Python `playwright` + `chromium` に依存（venv に install 済み）
- フロントエンドの Three.js + Leaflet は `static/vendor/` に self-host（`base.html` importmap で `three` を vendor に向け、Leaflet は `{% static %}`）、auth ページはサードパーティ実行可能 JS ゼロ、vendored LICENSE も同梱（THREE MIT / Leaflet BSD-2）。Radar 背景は `base.html` default `radar_bg` に統一、login / 管理ページにも表示。地図 tiles（Esri World Dark Gray）+ planespotters 写真は外部のまま（画像、非実行）
- `push.connie.hk` は HMAC header 認証、Python notifier は `openssl + curl` で既存 shell 署名フローと互換
- Feed watchdog は alert 間で 6 時間 dedup、重複連投を回避；recovery（feed 復帰）時に `✓ recovered` confirm を 1 回送信
- `/coverage` と `/api/coverage` は cut（意味不明）、旧 URL は `/` に 301 redirect
- i18n：`/about/` は gettext + `.po`、他ページは `web/_legacy_strings.py` の STRINGS dict（過渡期）、cookie は `django_language` と legacy `lang` の両方を併存

"""預測同健康度 job（筆記第 4 部分）：由 launchd 定時跑 `python -m forecast tick`。

同網站分開：呢個 package 完全唔 import Django，淨係唯讀 MySQL，計完寫細 JSON 落
`data/ml/`；Django 嗰邊（`tracking/services/forecast_cache.py`）只係讀檔，做法同
`data/stats-cache.json` 一樣。基線全部係純統計、純 stdlib（加 PyMySQL）。
"""

# 輸出 JSON 嘅格式版本；改咗欄位意思就加一，Django 嗰邊見到唔啱就當冇資料。
SCHEMA = 1

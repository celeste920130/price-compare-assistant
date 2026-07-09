# 競品比價助手

上傳蝦皮 / momo 商品截圖 → Gemini Vision 自動辨識 → 比價表 → 匯出 CSV

## 環境需求

- Python 3.11+
- Google AI Studio API Key（免費，從 https://aistudio.google.com/app/apikey 取得）

## 安裝與啟動

```bash
# 1. 進入專案目錄
cd price-compare

# 2. 建立虛擬環境
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate

# 3. 安裝套件
pip install -r requirements.txt
playwright install chromium   # 首次安裝 Playwright 瀏覽器

# 4. 設定環境變數
cp .env.example .env
# 用任意編輯器開啟 .env，填入 GOOGLE_API_KEY

# 5. 啟動 server
uvicorn main:app --reload --port 8000
```

瀏覽器開啟 http://localhost:8000/docs 可用 Swagger UI 測試上傳。

## 切換 Gemini 模型

編輯 `.env` 的 `MODEL_NAME` 即可，重啟 server 生效：

| 模型 | 適用情境 | 費用 |
|------|---------|------|
| `gemini-3.1-flash-lite` | **預設**。型號、價格辨識正確率夠高時 | 最便宜 |
| `gemini-3.5-flash` | 型號常讀錯、截圖文字模糊時改用 | 中等 |

若呼叫後 server log 出現 `404 模型已下線`，程式會自動列出這把 key 目前可用的 flash 模型，照著更新 `MODEL_NAME` 即可。

> **注意**：自行抓取 momo 屬服務條款灰色地帶，請務必壓低頻率（SEARCH_MIN_DELAY/SEARCH_MAX_DELAY）並僅供內部分析用途。

## Phase 1 測試（curl）

```bash
# 健康檢查（會顯示目前使用的模型名稱）
curl http://localhost:8000/health

# 上傳一張截圖
curl -X POST http://localhost:8000/extract \
  -F "files=@/path/to/shopee_screenshot.png"

# 同時上傳多張（蝦皮 + momo 混在一起都可以）
# 注意：多張圖每張間隔 7 秒（可調 REQUEST_INTERVAL_SECONDS）
curl -X POST http://localhost:8000/extract \
  -F "files=@shopee_m18.png" \
  -F "files=@momo_m18.png"

# SSE 串流版本（Phase 2 前端用，可即時看到每張進度）
curl -N -X POST http://localhost:8000/extract/stream \
  -F "files=@shopee_m18.png" \
  -F "files=@momo_m18.png"
```

## 自動搜尋測試（Playwright）

```bash
# CLI 快速測試（看結果 JSON）
python test_search.py --keyword "M18FID3"

# 有頭模式（可看到瀏覽器）+ 同時存截圖
python test_search.py --keyword "M12FID2" --visible --save-screenshot

# 透過 API 搜尋（需先啟動 server）
curl -X POST http://localhost:8000/search/momo \
  -H "Content-Type: application/json" \
  -d '{"keyword": "M18FID3", "save": true}'
```

## 環境變數說明

| 變數 | 必填 | 預設值 | 說明 |
|------|------|--------|------|
| `GOOGLE_API_KEY` | ✅ | — | Google AI Studio API 金鑰 |
| `MODEL_NAME` | | `gemini-3.1-flash-lite` | Gemini 模型名稱，見上方切換說明 |
| `REQUEST_INTERVAL_SECONDS` | | `7` | 多張截圖間隔秒數，避免觸發 429 |
| `PLAYWRIGHT_HEADLESS` | | `true` | `false` 可顯示瀏覽器視窗（除錯用）|
| `PLAYWRIGHT_USER_DATA_DIR` | | `./browser_data` | 瀏覽器 session / cookie 目錄 |
| `SEARCH_MIN_DELAY` | | `5` | 搜尋等待最小秒數 |
| `SEARCH_MAX_DELAY` | | `12` | 搜尋等待最大秒數 |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Phase 3 | — | Google service account JSON 路徑 |
| `GOOGLE_SHEET_ID` | Phase 3 | — | 目標 Google Sheet spreadsheet ID |

## 專案結構

```
price-compare/
├── main.py          # FastAPI app（所有 endpoint）
├── extractor.py     # Gemini vision 呼叫、圖片壓縮、429 backoff
├── searcher.py      # Playwright momo 搜尋 + 截圖 + match_confidence
├── database.py      # SQLite 儲存與查詢
├── index.html       # 前端 UI
├── test_search.py   # CLI 測試工具
├── requirements.txt
├── .env.example
└── README.md
```

Phase 3 會新增：
- `sheets.py` — Google Sheets 同步
- `/export/sheets` endpoint

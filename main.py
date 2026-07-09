"""
競品比價助手 - FastAPI 後端
Phase 1：/extract、/extract/stream
Phase 2：/records、/compare、/export/csv、/ (前端)
Phase 2+：/search/momo（Playwright 自動搜尋）
"""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

_TZ = ZoneInfo("Asia/Taipei")
from typing import Any

from google import genai
from dotenv import load_dotenv
from fastapi import Body, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse

from database import (
    clear_all_extractions,
    delete_extraction,
    get_all_extractions,
    get_compare_csv,
    get_compare_table,
    init_db,
    save_extractions,
    update_extraction,
    get_watchlist,
    add_watchlist,
    delete_watchlist_item,
    toggle_watchlist_item,
    touch_watchlist_run,
    get_all_settings,
    get_setting,
    set_settings,
)
from extractor import MODEL_NAME, REQUEST_INTERVAL_SECONDS, extract_from_image
from notifier import notify, send_slack, send_email
from searcher import search_momo_and_extract

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

ALLOWED_MIME = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_FILE_SIZE = 20 * 1024 * 1024  # 20MB
SCHEDULE_HOUR = int(os.getenv("SCHEDULE_HOUR", "9"))


async def _run_batch_and_notify(client) -> dict:
    """搜尋所有啟用的監控清單，儲存結果並發送通知。"""
    items = [w for w in get_watchlist() if w["enabled"]]
    errors = 0
    for i, w in enumerate(items):
        if i > 0:
            await asyncio.sleep(REQUEST_INTERVAL_SECONDS)
        try:
            results = await search_momo_and_extract(client, w["keyword"])
            good = [r for r in results if not r.get("parse_error")]
            if good:
                save_extractions(good)
            errors += sum(1 for r in results if r.get("parse_error"))
            touch_watchlist_run(w["id"])
        except Exception as e:
            logger.error("批次搜尋失敗（%s）：%s", w["keyword"], e)
            errors += 1

    sent = 0
    try:
        compare = get_compare_table()
        sent = await asyncio.to_thread(
            notify, compare,
            get_setting("slack_webhook"),
            get_setting("notify_email"),
            float(get_setting("notify_threshold", "0")),
        )
    except Exception as e:
        logger.error("通知失敗：%s", e)

    return {"total": len(items), "errors": errors, "notified": sent}


async def _scheduler_loop(app: FastAPI):
    last_run_date = None
    while True:
        await asyncio.sleep(60)
        now = datetime.now(_TZ)
        today = now.date()
        if now.hour == SCHEDULE_HOUR and last_run_date != today:
            last_run_date = today
            logger.info("排程執行：每日批次搜尋（%02d:00）", SCHEDULE_HOUR)
            await _run_batch_and_notify(app.state.gemini_client)


@asynccontextmanager
async def lifespan(app: FastAPI):
    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("環境變數 GOOGLE_API_KEY 未設定，請參考 .env.example")
    init_db()
    app.state.gemini_client = genai.Client(api_key=api_key)
    scheduler = asyncio.create_task(_scheduler_loop(app))
    logger.info("啟動完成（MODEL_NAME=%s，排程=%02d:00）", MODEL_NAME, SCHEDULE_HOUR)
    yield
    scheduler.cancel()


app = FastAPI(title="競品比價助手", version="0.2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── 工具函式 ───────────────────────────────────────────────────────────────

def _validate(upload_ct: str, image_bytes: bytes) -> str | None:
    """回傳錯誤訊息；None 代表驗證通過"""
    if upload_ct not in ALLOWED_MIME:
        return f"不支援的檔案類型：{upload_ct}，請上傳 JPG/PNG/WebP"
    if len(image_bytes) > MAX_FILE_SIZE:
        return f"檔案過大（{len(image_bytes) // 1024 // 1024}MB），上限 20MB"
    return None


def _err_record(filename: str, notes: str) -> dict:
    return {
        "parse_error": True, "source_file": filename, "notes": notes,
        "platform": "unknown", "brand": "", "model_id": "", "model_id_normalized": "",
        "variant": "", "variant_key": "",
        "full_title": "", "price": None, "currency": "TWD",
        "specs": "", "is_official": False, "confidence": 0, "raw_response": "",
    }


# ── 靜態頁面 ───────────────────────────────────────────────────────────────

@app.get("/", include_in_schema=False)
async def index():
    return FileResponse("index.html")


# ── 健康檢查 ───────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL_NAME}


# ── 辨識 Endpoint ──────────────────────────────────────────────────────────

@app.post("/extract")
async def extract(files: list[UploadFile] = File(...)):
    """批次辨識，全部完成後一次回傳"""
    if not files:
        raise HTTPException(status_code=400, detail="請上傳至少一張圖片")

    client = app.state.gemini_client
    results, total = [], len(files)

    for i, upload in enumerate(files):
        image_bytes = await upload.read()
        filename = upload.filename or "unknown"
        err = _validate(upload.content_type or "", image_bytes)
        if err:
            results.append(_err_record(filename, err))
            continue
        if i > 0:
            await asyncio.sleep(REQUEST_INTERVAL_SECONDS)
        logger.info("處理中 %d/%d：%s（%d KB）", i + 1, total, filename, len(image_bytes) // 1024)
        # extract_from_image 回傳 list[dict]（一張圖可能含多個規格版本）
        items = await asyncio.to_thread(extract_from_image, client, image_bytes, filename)
        results.extend(items)

    errors = sum(1 for r in results if r.get("parse_error"))
    logger.info("辨識完成：%d 張圖 → %d 筆資料，%d 筆有錯誤", total, len(results), errors)
    return {"results": results, "total": len(results), "errors": errors}


@app.post("/extract/stream")
async def extract_stream(files: list[UploadFile] = File(...)):
    """
    SSE 串流辨識，每張處理完即推送進度事件。

    事件類型：
      progress — {"type":"progress","current":N,"total":M,"filename":"..."}
      result   — {"type":"result","index":N,"data":{...}}
      done     — {"type":"done","total":M,"errors":K,"results":[...]}
    """
    if not files:
        raise HTTPException(status_code=400, detail="請上傳至少一張圖片")

    file_data: list[tuple[str, str, bytes]] = []
    for upload in files:
        image_bytes = await upload.read()
        file_data.append((upload.filename or "unknown", upload.content_type or "", image_bytes))

    client = app.state.gemini_client

    async def generate():
        total = len(file_data)
        results, errors = [], 0

        for i, (filename, ct, image_bytes) in enumerate(file_data):
            yield f"data: {json.dumps({'type':'progress','current':i+1,'total':total,'filename':filename}, ensure_ascii=False)}\n\n"

            if i > 0:
                await asyncio.sleep(REQUEST_INTERVAL_SECONDS)

            err = _validate(ct, image_bytes)
            if err:
                items = [_err_record(filename, err)]
                errors += 1
            else:
                logger.info("串流處理中 %d/%d：%s", i + 1, total, filename)
                # 回傳 list（一張圖可能含多個規格版本）
                items = await asyncio.to_thread(extract_from_image, client, image_bytes, filename)
                errors += sum(1 for it in items if it.get("parse_error"))

            results.extend(items)
            yield f"data: {json.dumps({'type':'result','index':i,'items':items,'count':len(items)}, ensure_ascii=False)}\n\n"

        yield f"data: {json.dumps({'type':'done','total':total,'errors':errors,'results':results}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── 資料庫 CRUD ────────────────────────────────────────────────────────────

@app.post("/records/batch")
async def save_records_batch(records: list[dict[str, Any]] = Body(...)):
    """將 /extract 或 /extract/stream 的辨識結果批次存入 SQLite"""
    ids = save_extractions(records)
    return {"saved": len(ids), "ids": ids}


@app.get("/records")
async def get_records():
    return get_all_extractions()


@app.put("/records/{record_id}")
async def update_record(record_id: int, data: dict[str, Any] = Body(...)):
    ok = update_extraction(record_id, data)
    if not ok:
        raise HTTPException(status_code=400, detail="無可更新的欄位")
    return {"updated": True}


@app.delete("/records/{record_id}")
async def delete_record(record_id: int):
    delete_extraction(record_id)
    return {"deleted": True}


@app.delete("/records")
async def clear_records():
    clear_all_extractions()
    return {"cleared": True}


# ── 比價 & 匯出 ────────────────────────────────────────────────────────────

@app.get("/compare")
async def compare():
    return get_compare_table()


@app.get("/export/csv")
async def export_csv():
    csv_content = get_compare_csv()
    return Response(
        content=csv_content.encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8-sig",
        headers={"Content-Disposition": "attachment; filename=\"price_compare.csv\""},
    )


# ── 自動搜尋 ───────────────────────────────────────────────────────────────

@app.post("/search/momo")
async def search_momo(body: dict[str, Any] = Body(...)):
    """
    用 Playwright 搜尋 momo，截圖後送 Gemini 擷取。
    Body: { "keyword": "M18FID3", "save": true }
    save=true 時將結果存入 SQLite。
    """
    keyword = (body.get("keyword") or "").strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="請提供 keyword")

    client = app.state.gemini_client
    try:
        items = await search_momo_and_extract(client, keyword)
    except Exception as e:
        logger.error("search_momo 失敗：%s", e)
        raise HTTPException(status_code=500, detail=str(e))

    errors = sum(1 for it in items if it.get("parse_error"))

    if body.get("save") and items:
        ids = save_extractions([it for it in items if not it.get("parse_error")])
        logger.info("已儲存 %d 筆到 DB（關鍵字：%s）", len(ids), keyword)
    else:
        ids = []

    return {
        "keyword": keyword,
        "results": items,
        "total": len(items),
        "errors": errors,
        "saved_ids": ids,
    }


# ── 監控清單 ───────────────────────────────────────────────────────────────

@app.get("/watchlist")
async def get_watchlist_endpoint():
    return get_watchlist()


@app.post("/watchlist")
async def add_watchlist_endpoint(body: dict[str, Any] = Body(...)):
    keyword = (body.get("keyword") or "").strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="請提供 keyword")
    item_id = add_watchlist(keyword, (body.get("label") or "").strip())
    return {"id": item_id, "keyword": keyword}


@app.delete("/watchlist/{item_id}")
async def delete_watchlist_endpoint(item_id: int):
    delete_watchlist_item(item_id)
    return {"deleted": True}


@app.patch("/watchlist/{item_id}/toggle")
async def toggle_watchlist_endpoint(item_id: int):
    enabled = toggle_watchlist_item(item_id)
    return {"enabled": enabled}


@app.post("/search/momo/batch/stream")
async def batch_search_stream():
    """SSE 串流：批次搜尋所有啟用的監控清單關鍵字"""
    client = app.state.gemini_client

    async def generate():
        items = [w for w in get_watchlist() if w["enabled"]]
        total = len(items)

        if not items:
            yield f"data: {json.dumps({'type':'done','total':0,'errors':0,'notified':0}, ensure_ascii=False)}\n\n"
            return

        yield f"data: {json.dumps({'type':'start','total':total}, ensure_ascii=False)}\n\n"

        errors = 0
        for i, w in enumerate(items):
            yield f"data: {json.dumps({'type':'progress','current':i+1,'total':total,'keyword':w['keyword']}, ensure_ascii=False)}\n\n"
            if i > 0:
                await asyncio.sleep(REQUEST_INTERVAL_SECONDS)
            try:
                results = await search_momo_and_extract(client, w["keyword"])
                good = [r for r in results if not r.get("parse_error")]
                if good:
                    save_extractions(good)
                touch_watchlist_run(w["id"])
                item_err = sum(1 for r in results if r.get("parse_error"))
                errors += item_err
                yield f"data: {json.dumps({'type':'result','keyword':w['keyword'],'count':len(results),'saved':len(good),'errors':item_err}, ensure_ascii=False)}\n\n"
            except Exception as e:
                logger.error("批次搜尋失敗（%s）：%s", w["keyword"], e)
                errors += 1
                yield f"data: {json.dumps({'type':'result','keyword':w['keyword'],'count':0,'saved':0,'errors':1,'error':str(e)}, ensure_ascii=False)}\n\n"

        sent = 0
        try:
            compare = get_compare_table()
            sent = await asyncio.to_thread(
                notify, compare,
                get_setting("slack_webhook"),
                get_setting("notify_email"),
                float(get_setting("notify_threshold", "0")),
            )
        except Exception as e:
            logger.error("通知失敗：%s", e)

        yield f"data: {json.dumps({'type':'done','total':total,'errors':errors,'notified':sent}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── 設定 ───────────────────────────────────────────────────────────────────

@app.get("/settings")
async def get_settings_endpoint():
    settings = get_all_settings()
    smtp_ok = all([os.getenv("SMTP_HOST"), os.getenv("SMTP_USER"), os.getenv("SMTP_PASS")])
    return {**settings, "smtp_configured": smtp_ok, "schedule_hour": SCHEDULE_HOUR}


@app.put("/settings")
async def update_settings_endpoint(data: dict[str, Any] = Body(...)):
    allowed = {"slack_webhook", "notify_email", "notify_threshold"}
    set_settings({k: v for k, v in data.items() if k in allowed})
    return {"updated": True}


@app.post("/notify/test")
async def test_notify_endpoint():
    settings = get_all_settings()
    webhook = settings.get("slack_webhook", "")
    to_email = settings.get("notify_email", "")
    if not webhook and not to_email:
        raise HTTPException(status_code=400, detail="請先在設定頁填入 Slack Webhook 或通知 Email")
    msg = "【競品比價助手】測試通知，設定成功！"
    results: dict[str, bool] = {}
    if webhook:
        results["slack"] = await asyncio.to_thread(send_slack, webhook, msg)
    if to_email:
        results["email"] = await asyncio.to_thread(send_email, to_email, "【比價助手】測試通知", msg)
    return results

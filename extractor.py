"""
Gemini vision 圖片辨識模組
每張圖可能回傳多筆（同型號的多個規格版本），統一回傳 list[dict]
"""

import json
import logging
import os
import re
import time
from io import BytesIO

from google import genai
from google.genai import errors as genai_errors
from PIL import Image

logger = logging.getLogger(__name__)

# ── 設定值 ─────────────────────────────────────────────────────────────────
MODEL_NAME = os.getenv("MODEL_NAME", "gemini-3.1-flash-lite")
REQUEST_INTERVAL_SECONDS = float(os.getenv("REQUEST_INTERVAL_SECONDS", "7"))
MAX_RETRIES = 3

# ── 圖片壓縮 ───────────────────────────────────────────────────────────────
MAX_LONG_SIDE = 1600
JPEG_QUALITY = 85

EXTRACT_PROMPT = """你是電商商品資訊辨識專家。請從這張截圖中擷取商品規格與價格資訊。

【重要】回傳純 JSON 陣列（即使只有一筆也要用 []），不要任何說明文字、不要 markdown code block。

━━━ 第一步：判斷規格呈現方式，決定擷取幾筆 ━━━

▌類型 A：「價格表格型」（momo 常見）
  判斷條件：頁面有一個清單或表格，每個規格旁邊都直接標示了各自獨立的價格數字。
  做法：把每一行（規格 + 對應價格）各自擷取為一筆，回傳多元素陣列。

▌類型 B：「按鈕選擇型」（蝦皮常見）
  判斷條件：頁面有多個規格按鈕可以點選，但頁面上只顯示「目前選中」那個規格的價格。
            其他未選中的按鈕文字旁邊「沒有」各自的價格數字。
  做法：只擷取當前被選中（高亮、橘框、紅框、粗體等）的那一個規格 + 頁面顯示的那個價格，
        回傳只含一筆的陣列。絕對不可把其他未選中按鈕的名稱套用同一個價格。

▌類型 C：無規格選項
  做法：回傳只含一筆的陣列，variant 與 variant_key 填空字串。

━━━ 每筆資料格式（所有欄位必填）━━━

{
  "platform": "蝦皮" 或 "momo" 或 "Amazon" 或 "unknown",
  "brand": "品牌名稱",
  "model_id": "原始型號，例如 M12FID2、M18 FID3",
  "model_id_normalized": "去除所有空格與非英數字符並轉大寫，例如 M12FID2、M18FID3",
  "variant": "此規格的完整描述，例如 雙2.5電池含充電器、裸機版、單2.0電池",
  "variant_key": "標準化規格代碼（見下方規則，用於跨平台配對）",
  "full_title": "完整商品標題（含型號與規格）",
  "price": 數字（去掉 NT$、$、逗號；取此規格的特價/現售價，非原價）,
  "currency": "TWD",
  "specs": "產品本體規格，例如 12V 無刷 衝擊起子機",
  "is_official": true 或 false（有「公司貨」「台灣公司貨」「原廠」才填 true）,
  "confidence": 0 到 1 的小數（辨識整體信心度）,
  "notes": "辨識不確定之處，若都確定填空字串"
}

━━━ variant_key 標準化規則（嚴格遵守，用於跨平台配對）━━━

- 裸機 / 無電池 / 無箱 / tool only               → "裸機"
- 含 1 顆 N.N AH 電池（含高輸出/紅鋰等）         → "單N.N"   例：單2.0、單5.0
- 含 2 顆相同 AH 電池                            → "雙N.N"   例：雙2.0、雙5.0
- 含 2 顆不同 AH 電池                            → "N.N+M.M" 較小放前 例：2.5+5.0
- 套裝但無法判斷電池規格                          → "套裝"
- 無電池資訊、也非裸機                            → ""（空字串）

━━━ 其他辨識規則 ━━━

1. model_id 是最重要欄位，通常英數混合（M12FID2、M18FID3、HD18 等）
2. model_id_normalized：去除所有空格與非英數字符，全部轉大寫
3. price：取「現在可購買的特價」，原價劃線不算
4. platform：從 logo / UI 風格判斷，不確定填 unknown 並降低 confidence
   - 蝦皮：橘色 logo、蝦皮購物字樣
   - momo：紅色 momo logo
   - Amazon：亞馬遜 smile logo、"加入購物車" 黃色按鈕、amazon.co.jp / amazon.com / amazon.com.tw"""


def compress_image(image_bytes: bytes) -> Image.Image:
    img = Image.open(BytesIO(image_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    w, h = img.size
    long_side = max(w, h)
    if long_side > MAX_LONG_SIDE:
        scale = MAX_LONG_SIDE / long_side
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    return img


def _parse_json(text: str) -> list[dict]:
    """
    解析 Gemini 回傳的 JSON，回傳 list[dict]。
    單一 dict 自動包裝成 list；自動去除 markdown wrapper。
    """
    def _load(s: str) -> list[dict]:
        parsed = json.loads(s.strip())
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            return [parsed]
        raise ValueError("回傳格式既不是 list 也不是 dict")

    try:
        return _load(text)
    except (json.JSONDecodeError, ValueError):
        pass

    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.MULTILINE)
    cleaned = re.sub(r"\s*```$", "", cleaned.strip(), flags=re.MULTILINE)
    try:
        return _load(cleaned)
    except (json.JSONDecodeError, ValueError):
        raise ValueError(f"無法解析 JSON，原始回應：{text[:500]}")


def _list_available_flash_models(client: genai.Client) -> list[str]:
    try:
        return [
            m.name for m in client.models.list()
            if "flash" in m.name.lower()
            and "generateContent" in (m.supported_actions or [])
        ]
    except Exception as e:
        logger.error("無法取得模型清單：%s", e)
        return []


def _call_gemini_with_backoff(client: genai.Client, pil_image: Image.Image, filename: str) -> str:
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=[EXTRACT_PROMPT, pil_image],
            )
            return response.text
        except genai_errors.ClientError as e:
            err = str(e)
            if "404" in err or "NOT_FOUND" in err:
                available = _list_available_flash_models(client)
                if available:
                    logger.error(
                        "模型 '%s' 已下線（404）。可用 flash 模型（請更新 .env MODEL_NAME）：\n%s",
                        MODEL_NAME, "\n".join(f"  - {m}" for m in available),
                    )
                raise
            elif "429" in err or "RESOURCE_EXHAUSTED" in err:
                if attempt < MAX_RETRIES:
                    wait = 15 * (2 ** attempt)
                    logger.warning("429 速率限制，第 %d/%d 次 retry，等 %ds。檔案：%s",
                                   attempt + 1, MAX_RETRIES, wait, filename)
                    time.sleep(wait)
                    continue
                raise
            raise
    raise RuntimeError(f"超過最大重試次數（{MAX_RETRIES}）")


def extract_from_image(client: genai.Client, image_bytes: bytes, filename: str) -> list[dict]:
    """
    辨識單張圖片，回傳 list[dict]。
    一張圖可能含多個規格版本，每個規格獨立一筆。
    """
    pil_image = compress_image(image_bytes)

    try:
        raw_text = _call_gemini_with_backoff(client, pil_image, filename)
    except genai_errors.ClientError as e:
        err = str(e)
        if "404" in err or "NOT_FOUND" in err:
            return [_error_result(filename, f"模型 '{MODEL_NAME}' 不存在（404），請更新 .env MODEL_NAME，詳見 server log")]
        if "429" in err or "RESOURCE_EXHAUSTED" in err:
            return [_error_result(filename, "Gemini API 速率限制（429），重試仍失敗")]
        return [_error_result(filename, f"Gemini API 錯誤：{e}")]

    try:
        items = _parse_json(raw_text)
        for item in items:
            item["source_file"] = filename
        logger.info("辨識完成：%s → %d 個規格", filename, len(items))
        return items
    except ValueError:
        logger.warning("第一次 JSON 解析失敗，retry。檔案：%s", filename)

    # Retry
    try:
        raw_text = _call_gemini_with_backoff(client, pil_image, filename)
        items = _parse_json(raw_text)
        for item in items:
            item["source_file"] = filename
        return items
    except (ValueError, genai_errors.ClientError) as e:
        raw = raw_text if isinstance(e, ValueError) else ""
        logger.error("Retry 後仍失敗。檔案：%s，錯誤：%s", filename, e)
        return [_error_result(filename, "JSON 解析失敗，請手動填寫", raw_response=raw)]


def _error_result(filename: str, notes: str, raw_response: str = "") -> dict:
    return {
        "parse_error": True, "raw_response": raw_response, "source_file": filename,
        "platform": "unknown", "brand": "", "model_id": "", "model_id_normalized": "",
        "variant": "", "variant_key": "",
        "full_title": "", "price": None, "currency": "TWD",
        "specs": "", "is_official": False, "confidence": 0, "notes": notes,
    }

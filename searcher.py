"""
Playwright momo 自動搜尋模組
搜尋關鍵字 → 點進第一個商品 → 截商品詳情頁 → 送 Gemini 擷取 → 回傳含 match_confidence 的 list[dict]
"""

import asyncio
import logging
import os
import random
import re
import time

from playwright.async_api import async_playwright, Page, BrowserContext

from extractor import extract_from_image

logger = logging.getLogger(__name__)

# ── 設定值（可由環境變數覆寫）─────────────────────────────────────────────────
PLAYWRIGHT_HEADLESS   = os.getenv("PLAYWRIGHT_HEADLESS", "true").lower() != "false"
PLAYWRIGHT_USER_DATA  = os.getenv("PLAYWRIGHT_USER_DATA_DIR", "./browser_data")
SEARCH_MIN_DELAY      = float(os.getenv("SEARCH_MIN_DELAY", "5"))
SEARCH_MAX_DELAY      = float(os.getenv("SEARCH_MAX_DELAY", "12"))

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
MOMO_SEARCH_URL = "https://www.momoshop.com.tw/search/searchShop.jsp?keyword={keyword}&searchType=1"

# 搜尋結果頁：找第一個商品的「主連結」selector，精確指向商品名稱 <a> 避免抓到圖片連結
_CARD_LINK_SELECTORS = [
    "li.goodsTag .prdName a",
    "li.goodsTag h3 a",
    "li.goodsTag .goodsName a",
    "li.goodsTag a.goodsUrl",
    ".goods-list li .name a",
    ".listArea li .name a",
]

# 商品詳情頁：等這些元素出現才代表價格資訊已渲染完成
_PRICE_READY_SELECTORS = [
    ".price",
    "[class*='price']",
    ".productPrice",
    "#priceDiv",
    ".salePrice",
]

# 商品詳情頁：截圖目標 selector（依優先順序嘗試）
_DETAIL_SELECTORS = [
    "#rightInfo",
    ".productInfo",
    ".productInfoArea",
    "#mainBody .productInfoArea",
    ".goods-detail",
    ".productRight",
]

# 反爬蟲 / 封鎖頁面的特徵文字
_BLOCK_SIGNALS = [
    "access denied", "403 forbidden", "robot", "captcha",
    "請稍後再試", "系統忙碌", "異常存取",
]


async def _random_delay():
    delay = random.uniform(SEARCH_MIN_DELAY, SEARCH_MAX_DELAY)
    logger.debug("等待 %.1f 秒", delay)
    await asyncio.sleep(delay)


async def _check_blocked(page: Page) -> bool:
    content = (await page.content()).lower()
    return any(sig in content for sig in _BLOCK_SIGNALS)


async def _take_momo_screenshot(keyword: str) -> tuple[bytes, str]:
    """
    搜尋 keyword → 點進第一個商品詳情頁 → 截圖商品資訊區塊。
    回傳 (image_bytes, filename)。
    """
    search_url = MOMO_SEARCH_URL.format(keyword=keyword)
    filename = f"momo_{re.sub(r'[^A-Za-z0-9_-]', '_', keyword)}_{int(time.time())}.png"

    async with async_playwright() as pw:
        context: BrowserContext = await pw.chromium.launch_persistent_context(
            user_data_dir=PLAYWRIGHT_USER_DATA,
            headless=PLAYWRIGHT_HEADLESS,
            viewport={"width": 1280, "height": 900},
            user_agent=_UA,
            locale="zh-TW",
        )
        page = await context.new_page()

        try:
            # ── Step 1：搜尋結果頁 ─────────────────────────────────────────
            logger.info("開啟 momo 搜尋：%s", search_url)
            await page.goto(search_url, wait_until="domcontentloaded", timeout=30_000)
            await _random_delay()

            if await _check_blocked(page):
                raise RuntimeError(f"momo 封鎖頁面，請稍後再試。關鍵字：{keyword}")

            # B2 fix：用精確 selector 只抓商品名稱連結，避免抓到圖片或廣告的 href
            product_url: str | None = None
            for sel in _CARD_LINK_SELECTORS:
                try:
                    await page.wait_for_selector(sel, timeout=6_000)
                    # 取第一個符合的元素的 href
                    el = page.locator(sel).first
                    href = await el.get_attribute("href")
                    if href and ("goodsDetail" in href or "/dp/" in href or href.startswith("http")):
                        product_url = href if href.startswith("http") else "https://www.momoshop.com.tw" + href
                        logger.info("找到商品連結（%s）：%s", sel, product_url)
                        break
                except Exception:
                    continue

            # fallback：任何含 goodsDetail 的連結
            if not product_url:
                try:
                    el = page.locator("a[href*='goodsDetail']").first
                    href = await el.get_attribute("href")
                    if href:
                        product_url = href if href.startswith("http") else "https://www.momoshop.com.tw" + href
                        logger.info("fallback 找到商品連結：%s", product_url)
                except Exception:
                    pass

            if not product_url:
                logger.warning("找不到商品連結，改截搜尋結果全頁")
                return await page.screenshot(full_page=False), filename

            # ── Step 2：商品詳情頁 ─────────────────────────────────────────
            # B1 fix：先等 domcontentloaded，再等價格元素渲染完成，而非只等 DOM
            await page.goto(product_url, wait_until="domcontentloaded", timeout=40_000)

            if await _check_blocked(page):
                raise RuntimeError(f"momo 商品頁封鎖，請稍後再試。URL：{product_url}")

            # 等價格元素出現（JS 動態渲染），最多等 12 秒
            price_ready = False
            for price_sel in _PRICE_READY_SELECTORS:
                try:
                    await page.wait_for_selector(price_sel, timeout=12_000)
                    price_ready = True
                    logger.debug("價格元素已出現（%s）", price_sel)
                    break
                except Exception:
                    continue

            if not price_ready:
                logger.warning("等待價格元素逾時，仍繼續截圖")
            else:
                await asyncio.sleep(1)  # 等其他規格按鈕也渲染完

            # 截商品資訊區塊
            for sel in _DETAIL_SELECTORS:
                try:
                    el = page.locator(sel).first
                    if await el.count() > 0:
                        await el.wait_for(state="visible", timeout=5_000)
                        screenshot_bytes = await el.screenshot()
                        logger.info("截取商品詳情區塊（%s）", sel)
                        return screenshot_bytes, filename
                except Exception:
                    continue

            # 所有 selector 都失敗 → 截全頁
            logger.warning("找不到詳情區塊，改截全頁")
            return await page.screenshot(full_page=False), filename

        finally:
            await context.close()


def _compute_match_confidence(item: dict, keyword: str) -> float:
    """
    計算擷取結果與搜尋關鍵字的相符度（0~1）。
    以 model_id_normalized 做字元層級比對。
    """
    if item.get("parse_error"):
        return 0.0

    kw_norm  = re.sub(r"[^A-Za-z0-9]", "", keyword).upper()
    mid_norm = (item.get("model_id_normalized") or "").upper()

    if not kw_norm or not mid_norm:
        return item.get("confidence", 0.5)

    # 完全包含
    if kw_norm in mid_norm or mid_norm in kw_norm:
        return min(1.0, item.get("confidence", 1.0))

    # 最長公共子序列長度 / 關鍵字長度
    longer  = max(len(kw_norm), len(mid_norm))
    shorter = min(len(kw_norm), len(mid_norm))
    common  = sum(1 for c in shorter * " " if c in longer * " ")  # 粗略估算

    # 字元交集比例
    set_kw  = set(kw_norm)
    set_mid = set(mid_norm)
    overlap = len(set_kw & set_mid) / max(len(set_kw | set_mid), 1)
    base_conf = item.get("confidence", 0.5)
    return round(overlap * base_conf, 3)


async def search_momo_and_extract(
    gemini_client,
    keyword: str,
) -> list[dict]:
    """
    對 momo 搜尋 keyword，截圖後送 Gemini 擷取。
    每筆結果附加 match_confidence（與搜尋關鍵字的相符度）。
    回傳 list[dict]，parse_error 筆可能混在其中。
    """
    try:
        image_bytes, filename = await _take_momo_screenshot(keyword)
    except RuntimeError as e:
        logger.error("截圖失敗：%s", e)
        return [{
            "parse_error": True, "source_file": "", "notes": str(e),
            "platform": "momo", "brand": "", "model_id": "", "model_id_normalized": "",
            "variant": "", "variant_key": "", "full_title": "", "price": None,
            "currency": "TWD", "specs": "", "is_official": False, "confidence": 0,
            "raw_response": "", "match_confidence": 0.0,
        }]

    # Gemini 辨識（在 thread 中執行以避免阻塞 event loop）
    items = await asyncio.to_thread(extract_from_image, gemini_client, image_bytes, filename)

    for item in items:
        item["match_confidence"] = _compute_match_confidence(item, keyword)
        item["search_keyword"]   = keyword

    logger.info("搜尋「%s」→ %d 筆", keyword, len(items))
    return items

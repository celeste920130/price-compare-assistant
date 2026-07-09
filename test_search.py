"""
CLI 測試工具：Playwright momo 搜尋 + Gemini 擷取

用法：
  python test_search.py --keyword "M18FID3"
  python test_search.py --keyword "M12FID2" --visible        # 有頭模式看瀏覽器
  python test_search.py --keyword "M18B5" --save-screenshot  # 同時存截圖到 ./screenshots/
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from google import genai

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)


async def main():
    parser = argparse.ArgumentParser(description="momo 搜尋 + Gemini 擷取 CLI 測試")
    parser.add_argument("--keyword",         required=True, help="搜尋關鍵字，例如 M18FID3")
    parser.add_argument("--visible",         action="store_true", help="顯示瀏覽器視窗（非 headless）")
    parser.add_argument("--save-screenshot", action="store_true", help="截圖存到 ./screenshots/ 目錄")
    args = parser.parse_args()

    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        print("錯誤：請在 .env 設定 GOOGLE_API_KEY", file=sys.stderr)
        sys.exit(1)

    # 動態設定 headless
    if args.visible:
        os.environ["PLAYWRIGHT_HEADLESS"] = "false"

    # 截圖存檔 monkey-patch
    screenshot_cache: dict[str, bytes] = {}
    if args.save_screenshot:
        import searcher as _searcher
        _orig = _searcher._take_momo_screenshot

        async def _patched(keyword: str):
            result = await _orig(keyword)
            screenshot_cache["bytes"] = result[0]
            screenshot_cache["filename"] = result[1]
            return result

        _searcher._take_momo_screenshot = _patched

    from searcher import search_momo_and_extract

    client = genai.Client(api_key=api_key)

    print(f"\n搜尋關鍵字：{args.keyword}")
    print("─" * 60)

    results = await search_momo_and_extract(client, args.keyword)

    if args.save_screenshot and "bytes" in screenshot_cache:
        Path("screenshots").mkdir(exist_ok=True)
        fname = screenshot_cache["filename"]
        out_path = Path("screenshots") / fname
        out_path.write_bytes(screenshot_cache["bytes"])
        print(f"截圖已存：{out_path}\n")

    for i, item in enumerate(results, 1):
        if item.get("parse_error"):
            print(f"[{i}] ❌ 解析失敗：{item.get('notes')}")
            continue
        print(
            f"[{i}] {item.get('platform','?'):6s} | "
            f"{item.get('model_id','?'):12s} | "
            f"{item.get('variant_key') or '—':10s} | "
            f"NT${item.get('price'):>8} | "
            f"match={item.get('match_confidence',0):.2f} | "
            f"{item.get('full_title','')[:40]}"
        )

    print("\n─" * 60)
    print("完整 JSON：")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())

"""
通知模組：Slack Webhook + SMTP Email
"""
import http.client
import json
import logging
import os
import smtplib
import urllib.parse
from email.mime.text import MIMEText

logger = logging.getLogger(__name__)


def send_slack(webhook_url: str, text: str) -> bool:
    if not webhook_url:
        return False
    try:
        parsed = urllib.parse.urlparse(webhook_url)
        is_https = parsed.scheme == "https"
        host = parsed.netloc
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        payload = json.dumps({"text": text}).encode()
        headers = {"Content-Type": "application/json", "Content-Length": str(len(payload))}

        # 手動處理 redirect（跟隨最多 3 次）
        for _ in range(3):
            conn = http.client.HTTPSConnection(host, timeout=10) if is_https \
                   else http.client.HTTPConnection(host, timeout=10)
            conn.request("POST", path, body=payload, headers=headers)
            resp = conn.getresponse()
            resp.read()
            if resp.status in (301, 302, 307, 308):
                location = resp.getheader("Location", "")
                parsed = urllib.parse.urlparse(location)
                host = parsed.netloc or host
                path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                is_https = parsed.scheme == "https" if parsed.scheme else is_https
                continue
            if resp.status == 200:
                logger.info("Slack 通知已送出")
                return True
            logger.error("Slack 回應非 200：%s", resp.status)
            return False
        logger.error("Slack redirect 超過上限")
        return False
    except Exception as e:
        logger.error("Slack 通知失敗：%s", e)
        return False


def send_email(to_email: str, subject: str, body: str) -> bool:
    host = os.getenv("SMTP_HOST", "")
    port = int(os.getenv("SMTP_PORT", "465"))
    user = os.getenv("SMTP_USER", "")
    pw   = os.getenv("SMTP_PASS", "")
    if not all([host, user, pw, to_email]):
        logger.warning("Email 設定不完整，略過（需在 .env 設 SMTP_HOST/PORT/USER/PASS）")
        return False
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = user
        msg["To"] = to_email
        with smtplib.SMTP_SSL(host, port) as s:
            s.login(user, pw)
            s.sendmail(user, [to_email], msg.as_string())
        logger.info("Email 通知已送至 %s", to_email)
        return True
    except Exception as e:
        logger.error("Email 通知失敗：%s", e)
        return False


def build_report(compare_rows: list[dict], threshold: float = 0) -> tuple[str, list[dict]]:
    """找出需補貼超過門檻的品項，產出報告文字。"""
    alerts = [
        r for r in compare_rows
        if r.get("subsidy_needed") is not None
        and r["subsidy_needed"] > threshold
        and r.get("shopee_price") is not None
        and r.get("momo_price") is not None
    ]
    if not alerts:
        return "", []
    lines = ["【競品比價助手】蝦皮需補貼通知\n"]
    for r in alerts:
        vk = r.get("variant_key") or r.get("variant") or ""
        lines.append(
            f"• {r['model_id_normalized']} {vk}\n"
            f"  蝦皮 NT${r['shopee_price']:,.0f} vs momo NT${r['momo_price']:,.0f}"
            f"  → 補 NT${r['subsidy_needed']:,.0f}"
        )
    return "\n".join(lines), alerts


def notify(
    compare_rows: list[dict],
    slack_webhook: str = "",
    to_email: str = "",
    threshold: float = 0,
) -> int:
    """發送通知，回傳成功發送的管道數（0 表示無差價或未設定）。"""
    msg, alerts = build_report(compare_rows, threshold)
    if not alerts:
        return 0
    sent = 0
    if slack_webhook and send_slack(slack_webhook, msg):
        sent += 1
    if to_email and send_email(to_email, "【比價助手】蝦皮需補貼通知", msg):
        sent += 1
    return sent

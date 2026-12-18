import os
import requests

def send_telegram(message: str) -> None:
    token = os.environ.get("TG_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message[:3800], "disable_web_page_preview": True},
            timeout=8,
        )
    except Exception:
        pass

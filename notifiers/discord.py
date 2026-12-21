import re
import threading
import time

from bs4 import BeautifulSoup
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_JAPANESE_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")

_thread_local = threading.local()
_cache_lock = threading.Lock()
_rate_lock = threading.Lock()

_translation_cache = {}
_jpy_to_inr_rate_cache = None


def _get_session():
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        _thread_local.session = session
    return session


def translate_title(text):
    if not text or not text.strip():
        return None

    text = text.strip()

    # Skip network calls when there are no Japanese/CJK characters to translate
    if not _JAPANESE_RE.search(text):
        return text

    with _cache_lock:
        if text in _translation_cache:
            return _translation_cache[text]

    session = _get_session()
    translated = None

    # 1. Primary: Google Translate JSON endpoint (fast, no HTML parsing)
    try:
        resp = session.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "ja", "tl": "en", "dt": "t", "q": text},
            timeout=5,
            verify=False,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list) and data and isinstance(data[0], list):
                candidate = "".join(
                    part[0] for part in data[0] if isinstance(part, list) and part and part[0]
                ).strip()
                if candidate:
                    translated = candidate
    except Exception:
        pass

    # 2. Fallback: Google Translate mobile endpoint
    if not translated or translated.strip().lower() == text.lower():
        try:
            resp = session.get(
                "https://translate.google.com/m",
                params={"sl": "ja", "tl": "en", "q": text},
                timeout=5,
                verify=False,
            )
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                elem = soup.find("div", {"class": "result-container"}) or soup.find("div", {"class": "t0"})
                if elem:
                    candidate = elem.get_text(strip=True)
                    if candidate:
                        translated = candidate
        except Exception:
            pass

    # 3. Fallback: MyMemory API
    if not translated or translated.strip().lower() == text.lower():
        try:
            resp = session.get(
                "https://api.mymemory.translated.net/get",
                params={"q": text, "langpair": "ja-JP|en-US"},
                timeout=5,
                verify=False,
            )
            if resp.status_code == 200:
                data = resp.json()
                candidate = (data.get("responseData") or {}).get("translatedText")
                if candidate and candidate.strip():
                    translated = candidate.strip()
        except Exception:
            pass

    if translated and translated.strip():
        result = translated.strip()
        with _cache_lock:
            _translation_cache[text] = result
        return result

    return None


def get_jpy_to_inr_rate():
    global _jpy_to_inr_rate_cache
    if _jpy_to_inr_rate_cache is not None:
        return _jpy_to_inr_rate_cache
    with _rate_lock:
        if _jpy_to_inr_rate_cache is not None:
            return _jpy_to_inr_rate_cache
        session = _get_session()
        try:
            try:
                r = session.get("https://open.er-api.com/v6/latest/JPY", timeout=5)
            except requests.exceptions.SSLError:
                r = session.get("https://open.er-api.com/v6/latest/JPY", timeout=5, verify=False)
            if r.status_code == 200:
                data = r.json()
                rate = data["rates"]["INR"]
                _jpy_to_inr_rate_cache = rate
                return rate
        except Exception as e:
            print(f"[!] Failed to fetch JPY to INR exchange rate: {e}")
    return 0.55  # Fallback exchange rate


def _post_webhook(webhook_url, payload):
    session = _get_session()
    for attempt in range(3):
        r = session.post(webhook_url, json=payload, timeout=15)
        if r.status_code == 429 and attempt < 2:
            retry_after = 1.0
            try:
                retry_after = float(r.json().get("retry_after", 1.0))
            except Exception:
                header_val = r.headers.get("Retry-After")
                if header_val:
                    try:
                        retry_after = float(header_val)
                    except ValueError:
                        pass
            time.sleep(min(max(retry_after, 0.25), 5.0))
            continue
        r.raise_for_status()
        return


def notify(webhook_config, item, price_tiers=None):
    # 1. Resolve target webhook
    webhook_url = None

    # Defaults for price tiers
    deals_limit = 3000
    premium_start = 10000
    if price_tiers:
        deals_limit = price_tiers.get("deals_limit", 3000)
        premium_start = price_tiers.get("premium_start", 10000)

    status = item.get("status", "on_sale")
    price = item.get("price", 0)
    old_price = item.get("old_price")
    category = item.get("category", "Individual Bey")
    condition = item.get("condition", "")
    shipping = item.get("shipping", "")

    if isinstance(webhook_config, dict):
        if item.get("source") == "amazon" and webhook_config.get("amazon"):
            webhook_url = webhook_config.get("amazon")
        elif status == "sold":
            webhook_url = webhook_config.get("sold") or webhook_config.get("default")
        else:
            if price is not None and price <= deals_limit:
                webhook_url = webhook_config.get("deals")
            elif price is not None and price >= premium_start:
                webhook_url = webhook_config.get("premium")
            elif price is not None:
                webhook_url = webhook_config.get("mid_range")
            else:
                webhook_url = webhook_config.get("default")

            # Fall back to default
            if not webhook_url:
                webhook_url = webhook_config.get("default")
    else:
        # It's a single string (legacy)
        webhook_url = webhook_config

    if not webhook_url or webhook_url.startswith("YOUR_DISCORD_WEBHOOK"):
        print(f"[!] No valid webhook URL configured for status={status}, price={price}. Skipping.")
        return

    # 2. Build rich embed
    original_title = item["title"]
    translated_title = translate_title(original_title)
    event_type = item.get("event_type")
    availability = item.get("availability")

    display_title = translated_title or original_title
    if event_type == "restock":
        stock_change = item.get("stock_change")
        if stock_change:
            display_title = f"📦 RESTOCKED ({stock_change}): {display_title}"
        else:
            display_title = f"📦 RESTOCKED: {display_title}"
        embed_color = 3066993  # 0x2ECC71 (Green)
    elif event_type == "back_in_stock":
        stock_change = item.get("stock_change")
        if stock_change:
            display_title = f"🟢 BACK IN STOCK ({stock_change}): {display_title}"
        else:
            display_title = f"🟢 BACK IN STOCK: {display_title}"
        embed_color = 3066993  # 0x2ECC71 (Green)
    elif event_type == "pre_order":
        display_title = f"📦 PRE-ORDER OPEN: {display_title}"
        embed_color = 10181046  # 0x9B59B6 (Purple)
    elif status == "sold":
        display_title = f"🔴 SOLD / OUT OF STOCK: {display_title}"
        embed_color = 15158332  # 0xE74C3C (Red)
    elif old_price is not None:
        display_title = f"📉 PRICE DROP: {display_title}"
        embed_color = 15105570  # 0xE67E22 (Orange)
    else:
        if price and price <= deals_limit:
            embed_color = 3066993  # 0x2ECC71 (Green)
        elif price and price >= premium_start:
            embed_color = 10181046  # 0x9B59B6 (Purple)
        else:
            embed_color = 3447003  # 0x3498DB (Blue)

    inr_rate = get_jpy_to_inr_rate()

    if old_price is not None and price and price > 0:
        inr_price = int(price * inr_rate)
        old_inr_price = int(old_price * inr_rate)
        drop_percent = int((old_price - price) / old_price * 100)
        price_value = (
            f"~~¥{old_price:,}~~ ➡️ **¥{price:,}** (-{drop_percent}%)\n"
            f"~~₹{old_inr_price:,}~~ ➡️ **₹{inr_price:,}**"
        )
        fields = [{"name": "Price Drop", "value": price_value, "inline": True}]
    elif price and price > 0:
        inr_price = int(price * inr_rate)
        fields = [{"name": "Price", "value": f"¥{price:,} (~₹{inr_price:,})", "inline": True}]
    else:
        fields = [{"name": "Price", "value": "Check Store", "inline": True}]

    if item.get("stock_change"):
        fields.append({"name": "Restock Update", "value": item["stock_change"], "inline": True})
    if availability:
        fields.append({"name": "Availability", "value": availability, "inline": True})
    if condition:
        fields.append({"name": "Condition", "value": condition, "inline": True})
    if shipping:
        fields.append({"name": "Shipping", "value": shipping, "inline": True})
    if category:
        fields.append({"name": "Category", "value": category, "inline": True})

    if translated_title and translated_title.strip().lower() != original_title.strip().lower():
        fields.append({"name": "Original Title (JP)", "value": original_title, "inline": False})

    payload = {
        "embeds": [{
            "title": display_title,
            "url": item["url"],
            "color": embed_color,
            "image": {"url": item["image"]} if item.get("image") else None,
            "fields": fields,
            "footer": {
                "text": f"ID: {item['id']}"
            }
        }]
    }

    try:
        _post_webhook(webhook_url, payload)
    except Exception as e:
        print(f"[!] Failed to send Discord notification to {webhook_url}: {e}")
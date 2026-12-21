from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import sys
import threading
import time
import urllib3
from bs4 import BeautifulSoup
import requests

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "sec-fetch-user": "?1"
}

AMAZON_COOKIES_LIST = [
    {"name": "i18n-prefs", "value": "JPY", "domain": ".amazon.co.jp", "path": "/"},
    {"name": "lc-acbjp", "value": "ja_JP", "domain": ".amazon.co.jp", "path": "/"},
    {"name": "sp-cdn", "value": "L5Z9:JP", "domain": ".amazon.co.jp", "path": "/"},
]
AMAZON_COOKIES_DICT = {"i18n-prefs": "JPY", "lc-acbjp": "ja_JP", "sp-cdn": "L5Z9:JP"}

BLOCKED_RESOURCE_TYPES = {"image", "stylesheet", "font", "media"}
BROWSER_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-infobars",
    "--ignore-certificate-errors",
]

ASIN_REGEX = re.compile(r"(?:/dp/|/gp/product/|/d/|/asin/)([A-Z0-9]{10})", re.IGNORECASE)
ASIN_FULL_RE = re.compile(r"[A-Z0-9]{10}", re.IGNORECASE)
NON_DIGIT_RE = re.compile(r"[^\d]")
QTY_JP_RE = re.compile(r"残り\s*(\d+)\s*点")
QTY_EN_RE = re.compile(r"Only\s+(\d+)\s+left", re.IGNORECASE)
PREORDER_DATE_RE = re.compile(r"(\d+月\d+日)発売予定")

OUT_OF_STOCK_KEYWORDS = [
    "currently unavailable",
    "一時的に在庫切れ",
    "在庫切れ",
    "この商品は現在お取り扱いできません",
    "お取り扱いできません"
]
OUT_OF_STOCK_KEYWORDS_LOWER = tuple(kw.lower() for kw in OUT_OF_STOCK_KEYWORDS)


class _PlaywrightSession:
    """Lazily initializes and reuses a single Chromium browser/context."""

    def __init__(self):
        self._playwright = None
        self._browser = None
        self._context = None
        self._unavailable = False

    def _ensure_context(self):
        if self._context is not None:
            return self._context
        if self._unavailable:
            return None

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self._unavailable = True
            print("  [!] Playwright not installed. Skipping Playwright Amazon fetches.")
            return None

        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=True, args=BROWSER_ARGS)
        self._context = self._browser.new_context(
            user_agent=HEADERS["User-Agent"],
            locale="ja-JP",
            viewport={"width": 1280, "height": 720},
            extra_http_headers={
                "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
                "upgrade-insecure-requests": "1",
            },
        )
        self._context.add_cookies(AMAZON_COOKIES_LIST)
        self._context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")

        def _route_handler(route):
            if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
                route.abort()
            else:
                route.continue_()

        self._context.route("**/*", _route_handler)
        return self._context

    def new_page(self):
        context = self._ensure_context()
        if context is None:
            return None
        return context.new_page()

    def close(self):
        for resource in (self._context, self._browser):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
        self._context = None
        self._browser = None
        self._playwright = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def _is_captcha_html(html_lower):
    return (
        "captcha" in html_lower
        or "robot check" in html_lower
        or "api-services-support" in html_lower
    )


def extract_asin(url_or_id):
    if not url_or_id:
        return None
    if ASIN_FULL_RE.fullmatch(url_or_id):
        return url_or_id.upper()
    match = ASIN_REGEX.search(url_or_id)
    if match:
        return match.group(1).upper()
    return None


def _parse_search_soup(soup):
    cards = soup.select("div[data-asin]")
    products = []
    seen_asins = set()

    # Standard Amazon Search Result Cards
    for card in cards:
        asin = card.get("data-asin", "").strip().upper()
        if not asin or len(asin) != 10 or asin in seen_asins:
            continue

        h2 = card.find("h2")
        title = h2.get_text(strip=True) if h2 else ""
        if not title:
            continue

        # Image
        img = card.select_one("img.s-image")
        image_url = img.get("src", "") if img else ""

        # Price
        price = None
        p_elem = (
            card.select_one(".priceToPay span.a-price-whole")
            or card.select_one(".a-price .a-offscreen")
            or card.select_one("span.a-price-whole")
        )
        if p_elem:
            clean = NON_DIGIT_RE.sub("", p_elem.get_text(strip=True))
            if clean:
                val = int(clean)
                if val > 0:
                    price = val

        # Availability & Stock status
        card_text = card.get_text(separator=" ", strip=True)
        card_text_lower = card_text.lower()
        status = "on_sale"
        availability = "✅ In Stock"
        stock_qty = None

        is_preorder = "発売予定日" in card_text or "予約" in card_text
        is_explicit_oos = any(kw in card_text_lower for kw in OUT_OF_STOCK_KEYWORDS_LOWER)
        qty_match = QTY_JP_RE.search(card_text) or QTY_EN_RE.search(card_text)

        if is_preorder:
            match = PREORDER_DATE_RE.search(card_text)
            date_str = f" ({match.group(1)})" if match else ""
            availability = f"📦 Pre-order{date_str}"
            status = "on_sale"
            stock_qty = None
        elif is_explicit_oos or (price is None and not is_preorder):
            availability = "❌ Out of Stock"
            status = "sold"
            stock_qty = 0
        elif qty_match:
            stock_qty = int(qty_match.group(1))
            availability = f"⚠️ Only {stock_qty} left"
            status = "on_sale"
        else:
            availability = "✅ In Stock"
            status = "on_sale"
            stock_qty = None

        canonical_url = f"https://www.amazon.co.jp/dp/{asin}"

        products.append({
            "id": f"amz_{asin}",
            "title": title,
            "url": canonical_url,
            "image": image_url,
            "price": price,
            "status": status,
            "availability": availability,
            "stock_qty": stock_qty,
            "condition": "🆕 Brand New (Amazon)",
            "shipping": "🚚 Prime / Amazon JP",
            "seller_id": "Amazon.co.jp",
            "is_auction": False,
            "category": "Amazon Beyblade X",
            "source": "amazon"
        })
        seen_asins.add(asin)

    return products, len(cards)


def parse_search_or_store_page(html):
    soup = BeautifulSoup(html, "html.parser")
    products, _ = _parse_search_soup(soup)
    return products


def fetch_amazon_search_query(url, label="", pw_session=None):
    print(f"[Amazon] Fetching store/search: {label or url}...")

    own_session = pw_session is None
    session_mgr = _PlaywrightSession() if own_session else pw_session

    try:
        for attempt in range(1, 3):
            page = None
            try:
                page = session_mgr.new_page()
                if page is None:
                    return []

                response = page.goto(url, wait_until="domcontentloaded", timeout=25000)
                status_code = response.status if response else "Unknown"

                try:
                    page.wait_for_selector('div[data-asin]:not([data-asin=""])', timeout=8000)
                except Exception:
                    pass

                html = page.content()
                final_url = page.url
                page_title = page.title()

                html_lower = html.lower()
                is_captcha = _is_captcha_html(html_lower)
                soup = BeautifulSoup(html, "html.parser")
                items, card_count = _parse_search_soup(soup)

                print(f"  [DEBUG Attempt {attempt}] Status: {status_code} | Title: '{page_title}' | HTML: {len(html)} bytes | URL: {final_url}")
                print(f"  [DEBUG Attempt {attempt}] data-asin cards found: {card_count} | CAPTCHA/Bot check: {is_captcha}")

                if items:
                    print(f"  [+] Discovered {len(items)} products from {label or url}")
                    return items

                if is_captcha:
                    print(f"  [!] Amazon CAPTCHA/bot check triggered on attempt {attempt}.")
                try:
                    with open("debug_amazon.html", "w", encoding="utf-8") as f:
                        f.write(html)
                    print(f"  [DEBUG] Saved raw response to debug_amazon.html ({len(html)} bytes)")
                except Exception:
                    pass

                if attempt < 2:
                    print("  [*] Retrying with backoff...")
                    time.sleep(2)
            except Exception as e:
                print(f"  [!] Attempt {attempt} error for {url}: {e}")
                if attempt < 2:
                    print("  [*] Retrying with backoff...")
                    time.sleep(2)
            finally:
                if page is not None:
                    try:
                        page.close()
                    except Exception:
                        pass
    finally:
        if own_session:
            session_mgr.close()

    print(f"  [-] Failed to extract products from {url}")
    return []


def _parse_single_product_html(html, asin):
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")

    title_elem = soup.find(id="productTitle")
    title = title_elem.get_text(strip=True) if title_elem else ""
    if not title:
        return None

    img_elem = soup.find(id="landingImage") or soup.select_one("#imgTagWrapperId img") or soup.select_one("#main-image")
    image_url = img_elem.get("data-old-hires") or img_elem.get("src") or "" if img_elem else ""

    price = None
    main_containers = [
        soup.find(id="corePriceDisplay_desktop_feature_div"),
        soup.find(id="corePrice_feature_div"),
        soup.find(id="apex_desktop"),
        soup.find(id="desktop_buybox"),
        soup.find(id="buybox"),
        soup.find(id="centerCol")
    ]
    price_selectors = [
        ".priceToPay span.a-price-whole",
        ".priceToPay .a-offscreen",
        ".a-price.apexPriceToPay .a-offscreen",
        "#priceblock_ourprice",
        "#priceblock_dealprice",
        ".a-price .a-offscreen",
        "span.a-price-whole",
        "#olp-upd-new .a-price .a-offscreen",
        "#buybox-see-all-buying-choices a"
    ]
    for container in main_containers:
        if not container:
            continue
        for bad in container.select(".a-carousel, [id*='sp_detail'], [id*='similarities'], [id*='recs'], .sp_offerVertical, .tabular-buybox"):
            bad.decompose()
        for sel in price_selectors:
            for p_elem in container.select(sel):
                price_text = p_elem.get_text(strip=True)
                clean_num = NON_DIGIT_RE.sub("", price_text)
                if clean_num:
                    val = int(clean_num)
                    if val > 0:
                        price = val
                        break
            if price is not None:
                break
        if price is not None:
            break

    avail_elem = soup.find(id="availability")
    avail_text = avail_elem.get_text(strip=True) if avail_elem else ""
    avail_text_lower = avail_text.lower()
    out_of_stock_div = soup.find(id="outOfStock")

    is_preorder = "発売予定日" in avail_text or "予約" in avail_text
    is_explicit_oos = bool(out_of_stock_div) or any(kw in avail_text_lower for kw in OUT_OF_STOCK_KEYWORDS_LOWER)
    qty_match = QTY_JP_RE.search(avail_text) or QTY_EN_RE.search(avail_text)

    if is_preorder:
        match = PREORDER_DATE_RE.search(avail_text)
        date_str = f" ({match.group(1)})" if match else ""
        availability = f"📦 Pre-order{date_str}"
        status = "on_sale"
        stock_qty = None
    elif is_explicit_oos or (price is None and not is_preorder):
        availability = "❌ Out of Stock"
        status = "sold"
        stock_qty = 0
    elif qty_match:
        stock_qty = int(qty_match.group(1))
        availability = f"⚠️ Only {stock_qty} left"
        status = "on_sale"
    else:
        availability = "✅ In Stock"
        status = "on_sale"
        stock_qty = None

    seller = "Amazon.co.jp"
    merchant_elem = soup.find(id="merchant-info")
    if merchant_elem:
        m_text = merchant_elem.get_text(strip=True)
        if m_text:
            seller = m_text[:50]

    return {
        "id": f"amz_{asin}",
        "title": title,
        "url": f"https://www.amazon.co.jp/dp/{asin}",
        "image": image_url,
        "price": price,
        "status": status,
        "availability": availability,
        "stock_qty": stock_qty,
        "condition": "🆕 Brand New (Amazon)",
        "shipping": "🚚 Prime / Amazon JP",
        "seller_id": seller,
        "is_auction": False,
        "category": "Amazon Beyblade X",
        "source": "amazon"
    }


def _fetch_single_amazon_http(asin, session=None):
    url = f"https://www.amazon.co.jp/dp/{asin}"
    http = session or requests.Session()
    own_http = session is None
    try:
        r = http.get(url, headers=HEADERS, cookies=AMAZON_COOKIES_DICT, verify=False, timeout=15)
        if r.status_code == 200 and not _is_captcha_html(r.text.lower()):
            parsed = _parse_single_product_html(r.text, asin)
            if parsed and parsed.get("title"):
                return parsed
    except Exception:
        pass
    finally:
        if own_http:
            http.close()
    return None


def _fetch_single_amazon_playwright(asin, pw_session):
    url = f"https://www.amazon.co.jp/dp/{asin}"
    page = None
    try:
        page = pw_session.new_page()
        if page is None:
            return None
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        try:
            page.wait_for_selector("#productTitle", timeout=8000)
        except Exception:
            pass
        html = page.content()
        parsed = _parse_single_product_html(html, asin)
        if parsed and parsed.get("title"):
            return parsed
    except Exception as e:
        print(f"  [!] Playwright fallback failed for {url}: {e}")
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass
    return None


def fetch_single_amazon_product(url_or_asin, session=None, pw_session=None):
    asin = extract_asin(url_or_asin)
    if not asin:
        return None

    parsed = _fetch_single_amazon_http(asin, session=session)
    if parsed:
        return parsed

    own_pw = pw_session is None
    session_mgr = _PlaywrightSession() if own_pw else pw_session
    try:
        return _fetch_single_amazon_playwright(asin, session_mgr)
    finally:
        if own_pw:
            session_mgr.close()


def fetch_amazon_listings(config_path="config.json", config=None):
    if config is None:
        if not os.path.exists(config_path):
            return []
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:
            print(f"[!] Error loading config in amazon_source: {e}")
            return []
    else:
        cfg = config

    searches = cfg.get("amazon_searches", [])
    watchlist = cfg.get("amazon_watchlist", [])

    if not searches and not watchlist:
        return []

    print("\n" + "=" * 60)
    print(f"Checking Amazon queries (searches: {len(searches)}, watchlist: {len(watchlist)})...")
    print("=" * 60)

    seen_ids = set()
    all_items = []

    with _PlaywrightSession() as pw_session:
        # 1. Process store / search queries using a single reused Chromium instance
        for idx, entry in enumerate(searches):
            if isinstance(entry, dict):
                url = entry.get("url", "")
                label = entry.get("label", "")
            else:
                url = str(entry)
                label = ""

            if not url:
                continue

            items = fetch_amazon_search_query(url, label=label, pw_session=pw_session)
            for it in items:
                if it["id"] not in seen_ids:
                    seen_ids.add(it["id"])
                    all_items.append(it)
            if idx < len(searches) - 1:
                time.sleep(0.5)

        # 2. Process individual watchlist items (concurrent HTTP first, shared Playwright fallback)
        watchlist_asins = []
        for entry in watchlist:
            url = entry.get("url", "") if isinstance(entry, dict) else str(entry)
            asin = extract_asin(url)
            if asin and f"amz_{asin}" not in seen_ids and asin not in watchlist_asins:
                watchlist_asins.append(asin)

        if watchlist_asins:
            fallback_asins = []
            if len(watchlist_asins) == 1:
                asin = watchlist_asins[0]
                with requests.Session() as http_session:
                    item = _fetch_single_amazon_http(asin, session=http_session)
                if item:
                    seen_ids.add(item["id"])
                    all_items.append(item)
                else:
                    fallback_asins.append(asin)
            else:
                local_state = threading.local()
                created_sessions = []
                sessions_lock = threading.Lock()

                def _fetch_with_thread_session(target_asin):
                    sess = getattr(local_state, "session", None)
                    if sess is None:
                        sess = requests.Session()
                        local_state.session = sess
                        with sessions_lock:
                            created_sessions.append(sess)
                    return _fetch_single_amazon_http(target_asin, session=sess)

                max_workers = min(4, len(watchlist_asins))
                try:
                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        future_to_asin = {
                            pool.submit(_fetch_with_thread_session, asin): asin
                            for asin in watchlist_asins
                        }
                        for future in as_completed(future_to_asin):
                            asin = future_to_asin[future]
                            item = future.result()
                            if item:
                                seen_ids.add(item["id"])
                                all_items.append(item)
                            else:
                                fallback_asins.append(asin)
                finally:
                    for sess in created_sessions:
                        sess.close()

            for asin in fallback_asins:
                item = _fetch_single_amazon_playwright(asin, pw_session)
                if item:
                    seen_ids.add(item["id"])
                    all_items.append(item)

    print(f"[+] Total unique Amazon products found: {len(all_items)}")
    print("=" * 60)
    return all_items


if __name__ == "__main__":
    items = fetch_amazon_listings()
    print(f"\nFetched {len(items)} items from Amazon.")
    for it in items[:10]:
        print(f"  [{it['id']}] {it['title'][:40]} | ¥{it['price']} | {it['availability']} | Status: {it['status']}")

import asyncio
import json
import re

import httpx
from mercapi import Mercapi
from mercapi.mercapi import Item, map_to_class
from mercapi.requests import SearchRequestData

# Multiple search queries to cast a wider net.  Each query is run
# independently and results are merged & deduplicated by item ID.
#
# Why multiple queries?
#   - Brand filter excluded listings where sellers didn't tag TAKARA TOMY.
#   - Category filter excluded mis-categorised listings.
#   - A single keyword missed related product lines (e.g. Super Control).
SEARCH_QUERIES = [
    {
        # Broad "Metal Fight Beyblade" search — NO category/brand restriction
        # so we catch mis-categorised or unbranded listings.
        "keyword": "メタルファイトベイブレード",
        "categories": [],
        "brands": [],
    },
    {
        # "Metal Fight" within spinning-tops category, without brand filter.
        # Catches items that only say "メタルファイト" without "ベイブレード"
        # in the title, while the category keeps results relevant.
        "keyword": "メタルファイト",
        "categories": [10817],  # こま (spinning tops)
        "brands": [],
    },
    {
        # Related product lines like the Super Control Beyblade RC toys,
        # which don't include "メタルファイト" in their title.
        "keyword": "スーパーコントロールベイブレード",
        "categories": [],
        "brands": [],
    },
]

MAX_PAGES = 3  # per query — ~120 items per page -> up to ~360 items per query

BULK_RE = re.compile(r"まとめ売り|セット|大量")
STADIUM_RE = re.compile(r"スタジアム|ベイスタジアム")
LAUNCHER_RE = re.compile(r"ランチャー|グリップ|ワインダー")

CONDITION_MAP = {
    1: "🆕 Brand New/Unused",
    2: "✨ Like New",
    3: "📦 Excellent",
    4: "📦 Very Good",
    5: "📦 Fair",
    6: "⚠️ Junk/Poor",
}

SHIPPING_MAP = {
    1: "🚚 Free Shipping",
    2: "📦 Buyer Pays",
}


def _find_next_page_token(results):
    # Different mercapi versions have exposed this under slightly different
    # names, so check a few possibilities defensively rather than assuming one.
    meta = getattr(results, "meta", None)
    if meta is None:
        return None
    for attr in ("next_page_token", "nextPageToken", "page_token", "pageToken"):
        token = getattr(meta, attr, None)
        if token:
            return token
    return None


def _on_sale_status_filter():
    # Try to find the "on sale only" status enum value defensively, since we
    # can't confirm the exact member name without a live environment.
    status_enum = getattr(SearchRequestData, "Status", None)
    if status_enum is None:
        return []
    for attr in ("ON_SALE", "STATUS_ON_SALE", "SELLING"):
        val = getattr(status_enum, attr, None)
        if val is not None:
            return [val]
    return []


def _load_filter_auctions_config():
    try:
        with open("config.json", "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg.get("filter_auctions", True)
    except Exception:
        return True


def resolve_condition(condition_id):
    return CONDITION_MAP.get(condition_id, "📦 Used")


def resolve_shipping(shipping_payer_id):
    return SHIPPING_MAP.get(shipping_payer_id, "")


def auto_categorize(title):
    if BULK_RE.search(title):
        return "Bulk Lot"
    if STADIUM_RE.search(title):
        return "Stadium"
    if LAUNCHER_RE.search(title):
        return "Launcher"
    return "Individual Bey"


def check_is_auction(item):
    item_type = getattr(item, "item_type", "") or ""
    is_no_price = getattr(item, "is_no_price", False)
    title = getattr(item, "name", "") or ""
    if "auction" in item_type.lower():
        return True
    if is_no_price:
        return True
    if "オークション" in title:
        return True
    return False


def parse_item(item):
    item_id = getattr(item, "id_", None) or getattr(item, "id", None)
    title = getattr(item, "name", "")

    # Resolve condition
    cond_id = getattr(item, "item_condition_id", None)
    if cond_id is None:
        cond_obj = getattr(item, "item_condition", None)
        if cond_obj is not None:
            cond_id = getattr(cond_obj, "id_", None)

    # Resolve shipping
    ship_id = getattr(item, "shipping_payer_id", None)
    if ship_id is None:
        ship_obj = getattr(item, "shipping_payer", None)
        if ship_obj is not None:
            ship_id = getattr(ship_obj, "id_", None)

    # Resolve status
    status = getattr(item, "status", None)
    status_str = str(status).lower() if status is not None else "on_sale"
    normalized_status = "sold" if ("sold" in status_str or "trading" in status_str) else "on_sale"

    # Price
    price = getattr(item, "price", 0)

    # Image
    image = ""
    thumbnails = getattr(item, "thumbnails", [])
    if thumbnails:
        image = thumbnails[0]
    else:
        photos = getattr(item, "photos", [])
        if photos:
            image = photos[0]

    # Seller
    seller_id = getattr(item, "seller_id", None)
    if seller_id is None:
        seller_obj = getattr(item, "seller", None)
        if seller_obj is not None:
            seller_id = getattr(seller_obj, "id_", None) or getattr(seller_obj, "id", None)

    return {
        "id": item_id,
        "title": title,
        "url": f"https://jp.mercari.com/item/{item_id}",
        "image": image,
        "price": price,
        "status": normalized_status,
        "condition": resolve_condition(cond_id),
        "shipping": resolve_shipping(ship_id),
        "seller_id": seller_id,
        "is_auction": check_is_auction(item),
        "category": auto_categorize(title)
    }


async def _create_mercapi_client(max_connections=30):
    m = Mercapi()
    old_client = m._client
    m._client = httpx.AsyncClient(
        verify=False,
        timeout=httpx.Timeout(20.0, connect=10.0),
        limits=httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=min(20, max_connections),
        ),
    )
    try:
        await old_client.aclose()
    except Exception:
        pass
    return m


async def _run_single_query(m, query, status_filter, filter_auctions, known_ids=None):
    """Run one search query across up to MAX_PAGES pages, stopping early when a page is fully known."""
    keyword = query["keyword"]
    categories = query.get("categories", [])
    brands = query.get("brands", [])

    items = []
    page_token = None
    pages_fetched = 0

    for page_num in range(1, MAX_PAGES + 1):
        search_kwargs = dict(
            sort_by=SearchRequestData.SortBy.SORT_CREATED_TIME,
            sort_order=SearchRequestData.SortOrder.ORDER_DESC,
            status=status_filter,
            page_token=page_token,
        )
        if categories:
            search_kwargs["categories"] = categories
        if brands:
            search_kwargs["brands"] = brands

        results = await m.search(keyword, **search_kwargs)
        pages_fetched = page_num

        page_items = results.items
        unseen_on_page = 0

        for item in page_items:
            parsed = parse_item(item)
            if known_ids is None or parsed["id"] not in known_ids:
                unseen_on_page += 1

            if parsed["status"] == "sold":
                continue

            if filter_auctions and parsed["is_auction"]:
                continue

            items.append(parsed)

        if known_ids is not None and page_items and unseen_on_page == 0:
            break

        page_token = _find_next_page_token(results)
        if not page_token or not page_items:
            break

    return items, pages_fetched


async def _fetch(filter_auctions=None, known_ids=None):
    if filter_auctions is None:
        filter_auctions = _load_filter_auctions_config()

    m = await _create_mercapi_client(max_connections=15)
    status_filter = _on_sale_status_filter()

    async with m._client:
        tasks = [
            _run_single_query(m, query, status_filter, filter_auctions, known_ids=known_ids)
            for query in SEARCH_QUERIES
        ]
        query_results = await asyncio.gather(*tasks, return_exceptions=True)

    seen_ids = set()
    all_items = []

    for idx, (query, result) in enumerate(zip(SEARCH_QUERIES, query_results), 1):
        keyword = query["keyword"]
        categories = query.get("categories", [])
        brands = query.get("brands", [])
        print(f"\n[Query {idx}/{len(SEARCH_QUERIES)}] "
              f"keyword={keyword}  categories={categories}  brands={brands}")

        if isinstance(result, Exception):
            print(f"  [!] Query failed: {result}")
            continue

        query_items, pages_fetched = result
        new_count = 0
        for item in query_items:
            if item["id"] not in seen_ids:
                seen_ids.add(item["id"])
                all_items.append(item)
                new_count += 1

        print(f"  [+] {len(query_items)} results across {pages_fetched} page(s), {new_count} new (after dedup)")

    return all_items


def fetch_listings(filter_auctions=None, known_ids=None):
    print("=" * 60)
    print("Starting fetch...")
    print(f"Running {len(SEARCH_QUERIES)} search queries concurrently")
    print("=" * 60)

    try:
        items = asyncio.run(_fetch(filter_auctions=filter_auctions, known_ids=known_ids))
    except Exception as e:
        print(f"[!] Request failed: {e}")
        return []

    print(f"\n[+] Got {len(items)} unique listings total")
    print("=" * 60)

    return items


async def fetch_items_status_async(item_ids, concurrency=20):
    m = await _create_mercapi_client(max_connections=max(20, concurrency + 5))
    semaphore = asyncio.Semaphore(concurrency)

    async def fetch_one(item_id):
        async with semaphore:
            for attempt in range(2):
                try:
                    res = await m._client.send(m._item(item_id))
                    if res.status_code == 404:
                        return {"id": item_id, "status": "removed", "title": ""}
                    if res.status_code == 429 or 500 <= res.status_code < 600:
                        if attempt == 0:
                            retry_after = res.headers.get("Retry-After")
                            try:
                                delay = min(float(retry_after), 5.0) if retry_after else 0.75
                            except ValueError:
                                delay = 0.75
                            await asyncio.sleep(delay)
                            continue
                        return {"id": item_id, "status": "error", "title": ""}
                    if res.status_code != 200:
                        return {"id": item_id, "status": "error", "title": ""}

                    body = res.json()
                    if "data" not in body:
                        # Invisible / deleted item response
                        return {"id": item_id, "status": "removed", "title": ""}

                    item = map_to_class(body["data"], Item)
                    return parse_item(item)
                except (httpx.TimeoutException, httpx.NetworkError) as e:
                    if attempt == 0:
                        await asyncio.sleep(0.5)
                        continue
                    print(f"[!] Failed to fetch item {item_id}: {e}")
                    return {"id": item_id, "status": "error", "title": ""}
                except Exception as e:
                    print(f"[!] Failed to fetch item {item_id}: {e}")
                    return {"id": item_id, "status": "error", "title": ""}
            return {"id": item_id, "status": "error", "title": ""}

    async with m._client:
        tasks = [fetch_one(item_id) for item_id in item_ids]
        return await asyncio.gather(*tasks)


def fetch_items_status(item_ids, concurrency=20):
    if not item_ids:
        return []
    try:
        return asyncio.run(fetch_items_status_async(item_ids, concurrency=concurrency))
    except Exception as e:
        print(f"[!] Failed to fetch items status: {e}")
        return []


if __name__ == "__main__":
    fetch_listings()
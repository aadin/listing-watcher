from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
import subprocess
import sys
import time

sys.stdout.reconfigure(encoding='utf-8')

# Auto-install missing packages on server (fast spec check without eager imports)
package_imports = {
    "requests": "requests",
    "mercapi": "mercapi",
    "beautifulsoup4": "bs4",
    "deep-translator": "deep_translator",
    "playwright": "playwright"
}
for pkg, mod in package_imports.items():
    if importlib.util.find_spec(mod) is None:
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", pkg])
        except Exception:
            pass

from sources.mercari_source import fetch_listings, fetch_items_status
from sources.amazon_source import fetch_amazon_listings
from notifiers.discord import notify, get_jpy_to_inr_rate


def enrich_item_metadata(target_dict, source_item, current_time):
    fields = ("condition", "shipping", "category", "image", "url", "seller_id", "title", "availability", "stock_qty")
    updated = False
    for f in fields:
        if f in source_item and source_item[f] != target_dict.get(f):
            target_dict[f] = source_item[f]
            updated = True
    if "price_history" not in target_dict and target_dict.get("price") is not None:
        target_dict["price_history"] = [{
            "price": target_dict["price"],
            "timestamp": target_dict.get("last_checked", current_time)
        }]
        updated = True
    return updated


def save_seen_atomic(seen_data, path="seen.json"):
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(seen_data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)


def dispatch_notifications(pending_items, webhooks_cfg, price_tiers):
    if not pending_items:
        return
    if len(pending_items) == 1:
        notify(webhooks_cfg, pending_items[0], price_tiers=price_tiers)
        return
    max_workers = min(4, len(pending_items))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(notify, webhooks_cfg, item, price_tiers)
            for item in pending_items
        ]
        for fut in futures:
            try:
                fut.result()
            except Exception as e:
                print(f"[!] Notification dispatch error: {e}")


def process_listings(new_items, seen, current_time, pending_notifications):
    changed = False
    for item in new_items:
        item_id = item["id"]
        if item_id not in seen:
            price_val = item.get("price")
            seen[item_id] = {
                "status": item.get("status", "on_sale"),
                "price": price_val,
                "title": item["title"],
                "condition": item.get("condition", ""),
                "shipping": item.get("shipping", ""),
                "category": item.get("category", ""),
                "availability": item.get("availability", ""),
                "stock_qty": item.get("stock_qty"),
                "image": item.get("image", ""),
                "url": item.get("url", f"https://jp.mercari.com/item/{item_id}"),
                "seller_id": item.get("seller_id"),
                "price_history": [{"price": price_val, "timestamp": current_time}] if price_val else [],
                "last_checked": current_time
            }
            changed = True
            pending_notifications.append(dict(item))
        else:
            old_details = seen[item_id]
            old_status = old_details.get("status")
            new_status = item.get("status")
            old_stock = old_details.get("stock_qty")
            new_stock = item.get("stock_qty")
            old_price = old_details.get("price")
            new_price = item.get("price")
            old_avail = old_details.get("availability", "")
            new_avail = item.get("availability", "")

            # 1. Check for RESTOCK / BACK IN STOCK (0 -> >0 or out-of-stock/unavailable -> available)
            is_back_in_stock = False
            if new_status == "on_sale" and ((new_price is not None and new_price > 0) or "Pre-order" in new_avail):
                if old_status in ("sold", "removed") or old_avail == "❌ Out of Stock" or old_stock == 0:
                    is_back_in_stock = True
                elif (old_price is None or old_price == 0) and not ("Pre-order" in old_avail):
                    is_back_in_stock = True

            # 2. Check for STOCK INCREASE (restock while already on sale)
            is_stock_increase = False
            stock_change_desc = None
            if old_status == "on_sale" and new_status == "on_sale" and not is_back_in_stock:
                if (
                    isinstance(old_stock, int)
                    and isinstance(new_stock, int)
                    and old_stock > 0
                    and new_stock > old_stock
                ):
                    diff = new_stock - old_stock
                    is_stock_increase = True
                    stock_change_desc = f"{old_stock} left ➡️ {new_stock} left (+{diff})"
                elif (
                    isinstance(old_stock, int)
                    and old_stock > 0
                    and new_stock is None
                    and ("In Stock" in new_avail or "在庫あり" in new_avail)
                ):
                    is_stock_increase = True
                    stock_change_desc = f"{old_stock} left ➡️ In Stock"

            if enrich_item_metadata(old_details, item, current_time):
                changed = True

            if is_back_in_stock:
                print(f"[!] Item {item_id} restocked / back in stock: {item['title']}")
                seen[item_id]["status"] = "on_sale"
                if "Pre-order" in new_avail:
                    item["event_type"] = "pre_order"
                else:
                    item["event_type"] = "back_in_stock"
                    if new_stock:
                        item["stock_change"] = f"{new_stock} left in stock"
                    elif "In Stock" in new_avail:
                        item["stock_change"] = "In Stock"

                if new_price and new_price > 0:
                    seen[item_id]["price"] = new_price
                    seen[item_id].setdefault("price_history", []).append({
                        "price": new_price,
                        "timestamp": current_time
                    })
                seen[item_id]["last_checked"] = current_time
                pending_notifications.append(dict(item))
                changed = True

            elif is_stock_increase:
                print(f"[!] Stock increased for item {item_id}: {stock_change_desc} ({item['title']})")
                item["event_type"] = "restock"
                item["stock_change"] = stock_change_desc
                if new_price and new_price > 0:
                    seen[item_id]["price"] = new_price
                    if old_price != new_price:
                        seen[item_id].setdefault("price_history", []).append({
                            "price": new_price,
                            "timestamp": current_time
                        })
                seen[item_id]["last_checked"] = current_time
                pending_notifications.append(dict(item))
                changed = True

            elif old_status == "on_sale" and new_status == "sold":
                print(f"[!] Item {item_id} sold/out of stock: {item['title']}")
                item["event_type"] = "sold"
                pending_notifications.append(dict(item))
                seen[item_id]["status"] = "sold"
                seen[item_id]["stock_qty"] = 0
                seen[item_id]["last_checked"] = current_time
                changed = True

            elif old_status == "on_sale" and new_status == "on_sale":
                if old_price and new_price and old_price > 0 and new_price > 0:
                    if new_price < old_price:
                        print(f"[!] Price drop for item {item_id}: ¥{old_price} -> ¥{new_price} ({item['title']})")
                        item["old_price"] = old_price
                        pending_notifications.append(dict(item))
                        seen[item_id]["price"] = new_price
                        seen[item_id]["last_checked"] = current_time
                        seen[item_id].setdefault("price_history", []).append({"price": new_price, "timestamp": current_time})
                        changed = True
                    elif new_price > old_price:
                        seen[item_id]["price"] = new_price
                        seen[item_id]["last_checked"] = current_time
                        seen[item_id].setdefault("price_history", []).append({"price": new_price, "timestamp": current_time})
                        changed = True
                    else:
                        if seen[item_id].get("last_checked") != current_time:
                            seen[item_id]["last_checked"] = current_time
                            changed = True
                else:
                    if seen[item_id].get("last_checked") != current_time:
                        seen[item_id]["last_checked"] = current_time
                        changed = True
    return changed


def main():
    start_time = time.perf_counter()

    # Load config once
    with open("config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)

    # Resolve webhooks config
    webhooks_cfg = cfg.get("webhooks", {})
    if not isinstance(webhooks_cfg, dict):
        webhooks_cfg = {"default": webhooks_cfg} if webhooks_cfg else {}

    env_vars = {
        "default": "DISCORD_WEBHOOK",
        "sold": "DISCORD_WEBHOOK_SOLD",
        "deals": "DISCORD_WEBHOOK_DEALS",
        "mid_range": "DISCORD_WEBHOOK_MID_RANGE",
        "premium": "DISCORD_WEBHOOK_PREMIUM",
        "amazon": "DISCORD_WEBHOOK_AMAZON"
    }
    for key, env_name in env_vars.items():
        env_val = os.getenv(env_name)
        if env_val:
            webhooks_cfg[key] = env_val

    if not webhooks_cfg.get("default"):
        webhooks_cfg["default"] = cfg.get("webhook")

    # Load previously seen items and upgrade format if list
    seen = {}
    if os.path.exists("seen.json"):
        try:
            with open("seen.json", "r", encoding="utf-8") as f:
                raw_seen = json.load(f)
            if isinstance(raw_seen, list):
                seen = {item_id: {"status": "on_sale"} for item_id in raw_seen}
            elif isinstance(raw_seen, dict):
                seen = raw_seen
        except Exception as e:
            print(f"[!] Error loading seen.json, starting fresh: {e}")

    changed = False
    price_tiers = cfg.get("price_tiers", {})
    filter_auctions = cfg.get("filter_auctions", True)
    known_ids = set(seen.keys())
    pending_notifications = []

    # 1. Fetch Mercari search, Amazon listings, and FX rate concurrently
    print("\nFetching new listings (Mercari + Amazon in parallel)...")
    with ThreadPoolExecutor(max_workers=3) as pool:
        mercari_future = pool.submit(
            fetch_listings,
            filter_auctions=filter_auctions,
            known_ids=known_ids,
        )
        amazon_future = pool.submit(fetch_amazon_listings, config=cfg)
        fx_future = pool.submit(get_jpy_to_inr_rate)

        mercari_items = mercari_future.result() or []
        mercari_search_ids = {it["id"] for it in mercari_items}

        # Select active Mercari items not just seen in search so status check overlaps Amazon fetch
        active_items = [
            (item_id, details) for item_id, details in seen.items()
            if details.get("status") == "on_sale"
            and not item_id.startswith("amz_")
            and item_id not in mercari_search_ids
        ]
        active_items.sort(key=lambda x: x[1].get("last_checked", 0))
        active_ids_to_check = [item_id for item_id, _ in active_items[:300]]

        status_future = None
        if active_ids_to_check:
            print(f"\nChecking status of {len(active_ids_to_check)} active items...")
            status_future = pool.submit(fetch_items_status, active_ids_to_check)

        amazon_items = amazon_future.result() or []
        status_updates = status_future.result() if status_future is not None else []
        fx_future.result()

    current_time = int(time.time())

    # Process new/updated listings from search
    new_items = mercari_items + amazon_items
    if process_listings(new_items, seen, current_time, pending_notifications):
        changed = True

    # Process status checks for previously active Mercari items
    for updated_item in status_updates:
        item_id = updated_item["id"]
        old_details = seen.get(item_id)
        if old_details is None:
            continue

        # Skip items that failed to fetch so they get retried in future runs
        if updated_item.get("status") == "error":
            continue

        if old_details.get("last_checked") != current_time:
            old_details["last_checked"] = current_time
            changed = True
        if enrich_item_metadata(old_details, updated_item, current_time):
            changed = True

        if updated_item["status"] == "sold" and old_details.get("status") == "on_sale":
            print(f"[!] Item {item_id} sold: {updated_item['title']}")
            pending_notifications.append(dict(updated_item))
            old_details["status"] = "sold"
            changed = True
        elif updated_item["status"] == "removed" and old_details.get("status") == "on_sale":
            print(f"[#] Item {item_id} was removed/deleted.")
            old_details["status"] = "removed"
            changed = True
        elif updated_item["status"] == "on_sale" and old_details.get("status") == "on_sale":
            old_price = old_details.get("price")
            new_price = updated_item.get("price")
            if old_price is not None and new_price is not None:
                if new_price < old_price:
                    print(f"[!] Price drop for item {item_id}: ¥{old_price} -> ¥{new_price} ({updated_item['title']})")
                    updated_item["old_price"] = old_price
                    pending_notifications.append(dict(updated_item))
                    old_details["price"] = new_price
                    old_details.setdefault("price_history", []).append({"price": new_price, "timestamp": current_time})
                    changed = True
                elif new_price > old_price:
                    print(f"[#] Price increased for item {item_id}: ¥{old_price} -> ¥{new_price} ({updated_item['title']})")
                    old_details["price"] = new_price
                    old_details.setdefault("price_history", []).append({"price": new_price, "timestamp": current_time})
                    changed = True

    # 3. Prune old sold/removed entries older than 7 days
    seven_days_ago = int(time.time()) - (7 * 86400)
    to_prune = [
        item_id for item_id, details in seen.items()
        if details.get("status") in ("sold", "removed") and details.get("last_checked", 0) < seven_days_ago
    ]
    if to_prune:
        print(f"\nPruning {len(to_prune)} old sold/removed items (>7 days old)...")
        for item_id in to_prune:
            del seen[item_id]
        changed = True

    # Dispatch notifications concurrently
    if pending_notifications:
        print(f"\nSending {len(pending_notifications)} notification(s)...")
        dispatch_notifications(pending_notifications, webhooks_cfg, price_tiers)

    # Save updated seen state atomically
    if changed:
        save_seen_atomic(seen, "seen.json")

    elapsed = time.perf_counter() - start_time
    print(f"\nDone in {elapsed:.2f}s")


if __name__ == "__main__":
    main()
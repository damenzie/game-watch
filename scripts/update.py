#!/usr/bin/env python3
"""Game Watch updater (standard library only). Writes docs/data.json.
Every source is wrapped so one failing endpoint never breaks the run."""
import json, os, re, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS, STATE = ROOT / "docs", ROOT / "state"
UA = "GameWatch/1.0 (personal tracker)"
SIGLS = {  # Game Pass catalogue lists (unofficial; IDs recalled from community docs)
    "console": "f6f1f99f-9b49-4ccd-b3bf-4d9767a77f5e",
    "pc": "fdd9e2a7-0fee-49f6-ad69-4354098401ff",
}
STORES = {"1": "Steam", "7": "GOG", "25": "Epic"}


def get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def jget(url):
    return json.loads(get(url))


def load(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as e:
        print(f"[warn] could not read {path} (invalid JSON? check commas and quotes): {e}", file=sys.stderr)
        return default


def safe(name, fn, default):
    try:
        return fn()
    except Exception as e:
        print(f"[warn] {name} failed: {e}", file=sys.stderr)
        return default


# ---------- Epic ----------
def epic():
    d = jget("https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
             "?locale=en-GB&country=GB&allowCountries=GB")
    out = {"now": [], "upcoming": []}
    for e in d["data"]["Catalog"]["searchStore"]["elements"]:
        promos = e.get("promotions") or {}
        slug = (e.get("productSlug") or e.get("urlSlug")
                or next((m.get("pageSlug") for m in e.get("offerMappings") or [] if m.get("pageSlug")), None))
        item = {"title": e.get("title"),
                "url": f"https://store.epicgames.com/en-US/p/{slug}" if slug else "https://store.epicgames.com/en-US/free-games"}
        for key, bucket in (("promotionalOffers", "now"), ("upcomingPromotionalOffers", "upcoming")):
            for grp in promos.get(key) or []:
                for o in grp.get("promotionalOffers", []):
                    if (o.get("discountSetting") or {}).get("discountPercentage") == 0:
                        out[bucket].append({**item, "starts": o.get("startDate"), "ends": o.get("endDate")})
    return out


# ---------- Steam ----------
def steam():
    d = jget("https://store.steampowered.com/api/featuredcategories?cc=gb&l=english")
    return [{"id": i["id"], "title": i["name"], "pct": i.get("discount_percent"),
             "was": i.get("original_price"), "now": i.get("final_price"),
             "url": f"https://store.steampowered.com/app/{i['id']}"}
            for i in (d.get("specials") or {}).get("items", [])]


def steam_price(title):
    d = jget("https://store.steampowered.com/api/storesearch/?" +
             urllib.parse.urlencode({"term": title, "cc": "gb", "l": "english"}))
    items = [i for i in d.get("items", []) if i.get("price")]
    if not items:
        return None
    best = next((i for i in items if title.lower() in i["name"].lower()), items[0])
    p = best["price"]
    was, now = p.get("initial"), p.get("final")
    pct = round(100 * (1 - now / was)) if was and now is not None else 0
    return {"match": best["name"], "was": was, "now": now, "pct": pct,
            "url": f"https://store.steampowered.com/app/{best['id']}"}


def cheapshark(title):
    d = jget("https://www.cheapshark.com/api/1.0/deals?" +
             urllib.parse.urlencode({"title": title, "storeID": ",".join(STORES), "pageSize": 15}))
    best = {}
    for x in d:
        if title.lower() not in x.get("title", "").lower():
            continue
        s = STORES.get(x["storeID"])
        if s and (s not in best or float(x["salePrice"]) < float(best[s]["sale"])):
            best[s] = {"store": s, "sale": x["salePrice"], "normal": x["normalPrice"],
                       "savings": round(float(x["savings"])),
                       "url": "https://www.cheapshark.com/redirect?dealID=" + x["dealID"]}
    return list(best.values())


def wish(title):
    return {"title": title,
            "steam": safe(f"steam price {title}", lambda: steam_price(title), None),
            "deals_usd": safe(f"cheapshark {title}", lambda: cheapshark(title), [])}


# ---------- Steam wishlist (needs a public profile, "Game details" set to public) ----------
def steam_wishlist(steamid):
    d = jget("https://api.steampowered.com/IWishlistService/GetWishlist/v1/?" +
             urllib.parse.urlencode({"steamid": steamid}))
    ids = [i["appid"] for i in d["response"].get("items", [])]
    return steam_items(ids)


def steam_items(ids):
    out = []
    for n in range(0, len(ids), 100):
        inp = {"ids": [{"appid": a} for a in ids[n:n + 100]],
               "context": {"language": "english", "country_code": "GB"}, "data_request": {}}
        d = jget("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?input_json=" +
                 urllib.parse.quote(json.dumps(inp)))
        for it in d["response"].get("store_items", []):
            b = it.get("best_purchase_option") or {}
            def cents(k):
                try:
                    return int(b.get(k))
                except (TypeError, ValueError):
                    return None
            out.append({"id": it.get("appid"), "title": it.get("name"), "pct": b.get("discount_pct") or 0,
                        "now": cents("final_price_in_cents"), "was": cents("original_price_in_cents"),
                        "url": f"https://store.steampowered.com/app/{it.get('appid')}"})
    return sorted(out, key=lambda x: -x["pct"])


# ---------- Game Pass ----------
def catalogue_ids():
    ids = set()
    for sig in SIGLS.values():
        d = jget(f"https://catalog.gamepass.com/sigls/v2?id={sig}&language=en-GB&market=GB")
        ids.update(x["id"].upper() for x in d if isinstance(x, dict) and "id" in x)
    return ids


def fill_titles(ids, cache):
    need = [i for i in ids if i not in cache]
    for n in range(0, len(need), 20):
        d = jget("https://displaycatalog.mp.microsoft.com/v7.0/products?" + urllib.parse.urlencode(
            {"bigIds": ",".join(need[n:n + 20]), "market": "GB", "languages": "en-GB",
             "MS-CV": "DGU1mcuYo0WMMp+F.1"}))
        for p in d.get("Products", []):
            cache[p["ProductId"].upper()] = p["LocalizedProperties"][0]["ProductTitle"]
        time.sleep(0.4)


def diff_ids(old_ids, new_ids):
    """Returns (arrived, departed, ok). First run (no baseline) or a suspicious
    shrink (API glitch) reports nothing."""
    if not old_ids:
        return [], [], False
    old, new = set(old_ids), set(new_ids)
    if len(new) < 0.5 * len(old):
        return [], [], False
    return sorted(new - old), sorted(old - new), True


def xbox_wire():
    root = ET.fromstring(get("https://news.xbox.com/en-us/feed/"))
    ns = {"c": "http://purl.org/rss/1.0/modules/content/"}
    posts, leaving = [], []
    for it in root.iter("item"):
        t = it.findtext("title") or ""
        if not re.search(r"game pass", t, re.I) or not re.search(r"coming|leaving|joins|wave", t, re.I):
            continue
        posts.append({"title": t, "url": it.findtext("link"), "date": it.findtext("pubDate")})
        html = it.findtext("c:encoded", namespaces=ns) or ""
        m = re.search(r"(?is)<h\d[^>]*>[^<]*leaving[^<]*</h\d>(.*?)(?=<h\d|$)", html)
        if m and not leaving:
            for li in re.findall(r"(?is)<li[^>]*>(.*?)</li>", m.group(1)):
                txt = re.sub(r"<[^>]+>", "", li).strip()
                if txt:
                    leaving.append(txt)
    return {"announcements": posts[:6], "leaving_parsed": leaving[:30]}


def gamepass(now, prev):
    st = load(STATE / "gamepass.json", {"ids": [], "titles": {}, "history": []})
    ids = catalogue_ids()
    arrived, departed, ok = diff_ids(st["ids"], ids)
    fill_titles(set(arrived) | set(departed), st["titles"])
    today = now.date().isoformat()
    for kind, lst in (("arrived", arrived), ("departed", departed)):
        for i in lst:
            st["history"].append({"kind": kind, "date": today, "title": st["titles"].get(i, i)})
    cutoff = (now - timedelta(days=45)).date().isoformat()
    st["history"] = [h for h in st["history"] if h["date"] >= cutoff]
    st["ids"] = sorted(ids)
    (STATE / "gamepass.json").write_text(json.dumps(st), encoding="utf-8")
    return {"catalogue_size": len(ids), "baseline_only": not ok,
            "arrived": [h for h in st["history"] if h["kind"] == "arrived"],
            "departed": [h for h in st["history"] if h["kind"] == "departed"]}


# ---------- notifications ----------
def notify(msgs):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic or not msgs:
        return
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data="\n".join(msgs).encode("utf-8"),
                                 headers={"Title": "Game Watch", "User-Agent": UA})
    safe("ntfy", lambda: urllib.request.urlopen(req, timeout=20).read(), None)


def build_messages(prev, data, cfg):
    msgs = []
    old_free = {g["title"] for g in (prev.get("epic") or {}).get("now", [])}
    msgs += [f"Free on Epic: {g['title']}" for g in data["epic"]["now"] if g["title"] not in old_free]
    old_sale = {w["title"] for w in prev.get("wishlist", []) if (w.get("steam") or {}).get("pct", 0) >= cfg["min_discount"]}
    for w in data["wishlist"]:
        s = w.get("steam") or {}
        if s.get("pct", 0) >= cfg["min_discount"] and w["title"] not in old_sale:
            msgs.append(f"{w['title']} is {s['pct']}% off on Steam (£{s['now'] / 100:.2f})")
    old_wl = {w["title"] for w in prev.get("steam_wishlist", []) if w["pct"] >= cfg["min_discount"]}
    for w in data.get("steam_wishlist", []):
        if w["pct"] >= cfg["min_discount"] and w["title"] not in old_wl and w["now"] is not None:
            msgs.append(f"Wishlist: {w['title']} is {w['pct']}% off (£{w['now'] / 100:.2f})")
    watch = [t.lower() for t in cfg["titles"]]
    gp, old_gp = data["gamepass"], prev.get("gamepass") or {}
    for kind in ("arrived", "departed"):
        seen = {h["title"] for h in old_gp.get(kind, [])}
        for h in gp.get(kind, []):
            if h["title"] not in seen and any(t in h["title"].lower() for t in watch):
                msgs.append(f"Game Pass {kind}: {h['title']}")
    return msgs


def main():
    DOCS.mkdir(exist_ok=True)
    STATE.mkdir(exist_ok=True)
    cfg = {"titles": [], "min_discount": 30, "steam_id": "", **load(ROOT / "watchlist.json", {})}
    prev = load(DOCS / "data.json", {})
    now = datetime.now(timezone.utc)
    data = {"updated": now.isoformat(timespec="seconds"), "min_discount": cfg["min_discount"]}
    data["epic"] = safe("epic", epic, prev.get("epic", {"now": [], "upcoming": []}))
    data["steam"] = sorted(safe("steam", steam, prev.get("steam", [])), key=lambda x: -(x["pct"] or 0))[:40]
    data["wishlist"] = [wish(t) for t in cfg["titles"]]
    sid = str(cfg.get("steam_id") or "").strip()
    wl, status = [], "no steam_id found in watchlist.json"
    if sid:
        try:
            wl = steam_wishlist(sid)
            status = f"ok: {len(wl)} items" if wl else "ok but 0 items: is the profile AND Game details set to Public?"
        except Exception as e:
            wl = prev.get("steam_wishlist", [])
            status = f"error: {e}"
            print(f"[warn] steam wishlist failed: {e}", file=sys.stderr)
    print("steam wishlist:", status)
    data["steam_wishlist"], data["steam_wishlist_status"] = wl, status
    gp_default = prev.get("gamepass", {"arrived": [], "departed": []})
    data["gamepass"] = safe("gamepass", lambda: gamepass(now, prev), gp_default)
    wire = safe("xbox wire", xbox_wire, {"announcements": [], "leaving_parsed": []})
    data["gamepass"].update(wire)
    (DOCS / "data.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    notify(build_messages(prev, data, cfg))
    print("done", data["updated"])


if __name__ == "__main__":
    main()

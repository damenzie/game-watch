#!/usr/bin/env python3
"""Game Watch updater (standard library only). Writes docs/data.json.
Every source is wrapped so one failing endpoint never breaks the run."""
import html as htmllib
import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request, zoneinfo
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS, STATE = ROOT / "docs", ROOT / "state"
UA = "GameWatch/1.0 (personal tracker)"
SCHEMA = 3
SIGLS = {  # Game Pass catalogue lists (unofficial; IDs recalled from community docs)
    "console": "f6f1f99f-9b49-4ccd-b3bf-4d9767a77f5e",
    "pc": "fdd9e2a7-0fee-49f6-ad69-4354098401ff",
}
STORES = {"1": "Steam", "7": "GOG", "25": "Epic", "11": "Humble"}  # CheapShark store IDs
CS = "https://www.cheapshark.com/api/1.0/"
CSC = {"ids": {}, "lows": {}, "today": "", "cutoff": "", "week": ""}  # cached CheapShark lookups
_last, _blocked = [0.0], [False]
GC, RC, IC, _gen_budget = {}, {}, {}, [100]  # genre cache (permanent) and a per-run lookup budget


BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/124.0 Safari/537.36", "Accept": "application/json", "Referer": "https://www.humblebundle.com/store"}


def get(url, timeout=30, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def jget(url, headers=None):
    return json.loads(get(url, headers=headers))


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


# ---------- GOG and Humble (their own storefront APIs, so no CheapShark rate limits) ----------
def gog_deals():
    out, seen = [], set()
    for page in (1, 2, 3):
        d = jget("https://catalog.gog.com/v1/catalog?" + urllib.parse.urlencode({
            "limit": 48, "order": "desc:trending", "discounted": "eq:true", "productType": "in:game,pack",
            "page": page, "countryCode": "GB", "locale": "en-GB", "currencyCode": "GBP"}))
        for p in d.get("products", []):
            pr = p.get("price") or {}
            try:
                now = round(float(pr["finalMoney"]["amount"]) * 100)
                was = round(float(pr["baseMoney"]["amount"]) * 100)
            except (KeyError, TypeError, ValueError):
                continue
            if not was or now >= was or p.get("title") in seen:
                continue
            seen.add(p.get("title"))
            try:
                score = {"pct": round(float(p["reviewsRating"]) * 20), "n": None}
            except (KeyError, TypeError, ValueError):
                score = None
            out.append({"id": p.get("id"), "score": score, "title": p.get("title"), "savings": round(100 * (1 - now / was)), "now": now, "was": was,
                        "genres": [(g.get("name") if isinstance(g, dict) else str(g)) for g in (p.get("genres") or [])][:3],
                        "url": p.get("storeLink") or "https://www.gog.com/en/game/" + str(p.get("slug", ""))})
    if not out:
        raise RuntimeError("no priced products parsed from the GOG catalogue")
    return sorted(out, key=lambda x: -x["savings"])[:40]


def humble_deals():
    out = []
    for page in (0, 1):
        d = jget("https://www.humblebundle.com/store/api/search?" + urllib.parse.urlencode(
            {"sort": "bestselling", "filter": "onsale", "request": 1, "page": page}), headers=BROWSER)
        for r in d.get("results", []):
            try:
                cp, fp = r["current_price"], r["full_price"]
                sale, normal = float(cp["amount"]), float(fp["amount"])
            except (KeyError, TypeError, ValueError):
                continue
            if normal > 0 and sale < normal and r.get("human_name") not in {o["title"] for o in out}:
                out.append({"title": r.get("human_name"), "savings": round(100 * (1 - sale / normal)),
                            "sale": f"{sale:.2f}", "normal": f"{normal:.2f}", "cur": cp.get("currency", "USD"),
                            "url": "https://www.humblebundle.com/store/" + str(r.get("machine_name", ""))})
    if not out:
        raise RuntimeError("no priced products parsed from the Humble store")
    return sorted(out, key=lambda x: -x["savings"])[:40]


def itad_shop_deals(words, fallback_id):
    """Discounted games for one shop from IsThereAnyDeal (needs ITAD_API_KEY). Prices come back in GBP."""
    if not itad_on():
        return []
    shop = fallback_id
    try:
        for sh in itad("service/shops/v1", country="GB"):
            t = sh.get("title", "").lower()
            if all(w in t for w in words):
                shop = sh["id"]
                break
    except Exception as e:
        print(f"[warn] ITAD shop lookup failed, assuming id {shop}: {e}", file=sys.stderr)
    d = itad("deals/v2", country="GB", shops=shop, limit=200)
    out = []
    for it in d.get("list", []):
        x = it.get("deal") or it
        try:
            now, was = int(x["price"]["amountInt"]), int(x["regular"]["amountInt"])
        except (KeyError, TypeError, ValueError):
            continue
        cut = x.get("cut") or (round(100 * (1 - now / was)) if was else 0)
        if was > 0 and now < was and cut >= 20:
            out.append({"title": it.get("title"), "savings": cut, "now": now, "was": was,
                        "url": x.get("url") or "https://store.epicgames.com/"})
    if not out:
        raise RuntimeError(f"no deals parsed from the ITAD response for {' '.join(words)}")
    return sorted(out, key=lambda v: -v["savings"])[:40]


def itad_humble():
    return itad_shop_deals(("humble", "store"), 37)


def itad_epic():
    return itad_shop_deals(("epic",), 16)


def epic_via_cheapshark():
    return store_deals(store_id("Epic"))


def first_ok(name, *fns, default):
    for fn in fns:
        try:
            r = fn()
            if r:
                return r
        except Exception as e:
            print(f"[warn] {name} via {fn.__name__} failed: {e}", file=sys.stderr)
    return default


# ---------- CheapShark (rate limited: throttled, retried, cached, and skipped once it blocks us) ----------
def cs_get(path, **params):
    if _blocked[0]:
        raise RuntimeError("CheapShark skipped for the rest of this run (rate limited)")
    url = CS + path + "?" + urllib.parse.urlencode(params)
    for wait in (0, 12):
        time.sleep(wait)
        gap = 1.3 - (time.time() - _last[0])
        if gap > 0:
            time.sleep(gap)
        _last[0] = time.time()
        try:
            return jget(url)
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
    _blocked[0] = True
    raise RuntimeError("HTTP 429 from CheapShark after retries; skipping it for the rest of this run")


def store_id(name):
    return next((k for k, v in STORES.items() if v == name), None)


def store_deals(sid):
    d = cs_get("deals", storeID=sid, onSale=1, pageSize=60, sortBy="Deal Rating")
    out = [{"title": x["title"], "sale": x["salePrice"], "normal": x["normalPrice"],
            "savings": round(float(x["savings"])),
            "url": CS.replace("api/1.0/", "redirect?dealID=") + x["dealID"]}
           for x in d if float(x.get("savings", 0)) >= 20]
    return out[:40]


def gog_via_cheapshark():
    return store_deals(store_id("GOG"))


def humble_via_cheapshark():
    return store_deals(store_id("Humble"))


def cheapshark(title):
    d = cs_get("deals", title=title, storeID=",".join(STORES), pageSize=15)
    best, gid = {}, None
    for x in d:
        if title.lower() not in x.get("title", "").lower():
            continue
        gid = gid or x.get("gameID")
        s = STORES.get(x["storeID"])
        if s and (s not in best or float(x["salePrice"]) < float(best[s]["sale"])):
            best[s] = {"store": s, "sale": x["salePrice"], "normal": x["normalPrice"],
                       "savings": round(float(x["savings"])),
                       "url": CS.replace("api/1.0/", "redirect?dealID=") + x["dealID"]}
    return list(best.values()), gid


def low_flag(game_id):
    """Compares the cheapest current deal with CheapShark's lowest price ever (both USD)."""
    g = cs_get("games", id=game_id)
    ever = float(g["cheapestPriceEver"]["price"])
    cur = min(float(x["price"]) for x in g["deals"])
    flag = "low" if cur <= ever + 0.01 else "near" if cur <= ever * 1.15 else None
    return {"flag": flag, "ever": ever, "now": cur}


def low_for(key, get_gid):
    """Fresh flag when possible; otherwise a cached one up to 3 days old."""
    ent = CSC["lows"].get(key)
    try:
        gid = get_gid()
        if gid:
            low = low_flag(gid)
            CSC["lows"][key] = {"low": low, "day": CSC["today"]}
            return low
    except Exception as e:
        if not _blocked[0]:
            print(f"[warn] price history {key} failed: {e}", file=sys.stderr)
    if ent and ent.get("day", "") >= CSC["cutoff"]:
        return ent["low"]
    return None


def game_id_for_steam(appid):
    k = str(appid)
    if k not in CSC["ids"]:
        d = cs_get("games", steamAppID=appid)
        CSC["ids"][k] = d[0]["gameID"] if d else None
    return CSC["ids"][k]


def fx():
    return jget("https://api.frankfurter.app/latest?from=USD&to=GBP")["rates"]["GBP"]


def wish(title):
    deals, gid = ([], None) if itad_on() else safe(f"cheapshark {title}", lambda: cheapshark(title), ([], None))
    return {"title": title,
            "steam": safe(f"steam price {title}", lambda: steam_price(title), None),
            "deals_usd": deals,
            "low": low_for("t:" + title.lower(), lambda: gid)}


# ---------- Steam wishlist (needs a public profile, "Game details" set to public) ----------
def steam_wishlist(steamid):
    d = jget("https://api.steampowered.com/IWishlistService/GetWishlist/v1/?" +
             urllib.parse.urlencode({"steamid": steamid}))
    items = steam_items([i["appid"] for i in d["response"].get("items", [])])
    for it in [i for i in items if i["pct"] > 0][:15]:  # price history only for the biggest discounts
        if not itad_on():
            it["low"] = low_for(f"s{it['id']}", lambda: game_id_for_steam(it["id"]))
    return items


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


# ---------- IsThereAnyDeal (optional ITAD_API_KEY): pound prices, all-time lows, free-to-keep ----------
ITAD = "https://api.isthereanydeal.com/"


def itad_on():
    return bool(os.environ.get("ITAD_API_KEY", "").strip())


def itad(path, body=None, **params):
    params["key"] = os.environ.get("ITAD_API_KEY", "").strip()
    url = ITAD + path + "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdr = {"User-Agent": UA, **({"Content-Type": "application/json"} if data else {})}
    for attempt in (0, 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=hdr), timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt:
                raise
            time.sleep(min(int(e.headers.get("Retry-After") or 5), 30))


def itad_ids_for_apps(appids):
    need = [a for a in appids if f"app:{a}" not in IC]
    if need:
        try:
            res = itad("lookup/id/shop/61/v1", body=[f"app/{a}" for a in need])
            for a in need:
                IC[f"app:{a}"] = res.get(f"app/{a}")
        except Exception as e:
            print(f"[warn] ITAD batch lookup failed ({e}); trying one by one", file=sys.stderr)
            for a in need[:40]:
                try:
                    r = itad("games/lookup/v1", appid=a)
                    IC[f"app:{a}"] = (r.get("game") or {}).get("id") if r.get("found") else None
                except Exception:
                    break
    return {a: IC.get(f"app:{a}") for a in appids}


def itad_ids_for_titles(titles):
    need = [t for t in titles if "t:" + t.lower() not in IC]
    if need:
        res = itad("lookup/id/title/v1", body=need)
        for t in need:
            IC["t:" + t.lower()] = res.get(t)
    return {t: IC.get("t:" + t.lower()) for t in titles}


def itad_overview(ids):
    out, ids = {}, [i for i in dict.fromkeys(ids) if i]
    for n in range(0, len(ids), 100):
        for p in itad("games/overview/v2", body=ids[n:n + 100], country="GB").get("prices", []):
            out[p["id"]] = p
    return out


def itad_low(p):
    cur = ((p.get("current") or {}).get("price") or {}).get("amountInt")
    low = ((p.get("lowest") or {}).get("price") or {}).get("amountInt")
    if cur is None or not low:
        return None
    return {"flag": "low" if cur <= low else "near" if cur <= low * 1.15 else None, "ever": low, "now": cur, "src": "itad"}


def apply_itad(data):
    """Replaces the CheapShark price-history flags with ITAD ones (in pounds) when a key is set."""
    if not itad_on():
        return
    wl = [i for i in data.get("steam_wishlist", []) if i.get("pct")][:40]
    ids = itad_ids_for_apps([i["id"] for i in wl])
    titles = [w["title"] for w in data["wishlist"]]
    tid = itad_ids_for_titles(titles) if titles else {}
    ov = itad_overview(list(ids.values()) + list(tid.values()))
    for i in wl:
        if ov.get(ids.get(i["id"])):
            i["low"] = itad_low(ov[ids[i["id"]]])
    for w in data["wishlist"]:
        p = ov.get(tid.get(w["title"]))
        if p:
            w["low"] = itad_low(p)
            cur = p.get("current") or {}
            if cur.get("price"):
                w["best"] = {"shop": (cur.get("shop") or {}).get("name"), "now": cur["price"].get("amountInt"),
                             "was": (cur.get("regular") or {}).get("amountInt"), "cut": cur.get("cut"), "url": cur.get("url")}


def itad_free():
    if not itad_on():
        return []
    d = itad("deals/v2", body={"country": "GB", "limit": 100, "filter": {"cut": {"min": 100, "max": 100}}})
    out = []
    for it in d.get("list", []):
        x = it.get("deal") or {}
        if it.get("type") in ("game", None):
            out.append({"store": (x.get("shop") or {}).get("name", "?"), "title": it.get("title"),
                        "url": x.get("url") or "https://isthereanydeal.com/", "ends": x.get("expiry")})
    return out[:25]


def steam_free():
    """Steam games temporarily discounted 100% (free to keep)."""
    d = jget("https://store.steampowered.com/search/results/?" + urllib.parse.urlencode(
        {"query": "", "start": 0, "count": 50, "specials": 1, "maxprice": "free", "infinite": 1, "cc": "gb", "l": "english"}))
    out = []
    for m in re.finditer(r'(?is)<a [^>]*data-ds-appid="(\d+)"[^>]*>(.*?)</a>', d.get("results_html", "")):
        inner = m.group(2)
        t = re.search(r'<span class="title">(.*?)</span>', inner, re.S)
        if t and re.search(r'discount_pct">\s*-100%', inner):
            out.append({"store": "Steam", "app": int(m.group(1)), "title": htmllib.unescape(t.group(1)).strip(),
                        "url": f"https://store.steampowered.com/app/{m.group(1)}"})
    return out


def free_list(epic_now):
    seen, res = {g["title"].lower() for g in epic_now}, []
    for x in safe("steam free", steam_free, []) + safe("itad free", itad_free, []):
        if x["title"] and x["title"].lower() not in seen:
            seen.add(x["title"].lower())
            res.append(x)
    return res[:25]


# ---------- Reviews and ownership ----------
def steam_reviews(appids):
    """Percent positive and count from the Steam store: one batch call, then a small cached per-game fallback."""
    out, ids = {}, list(dict.fromkeys(a for a in appids if a))
    for n in range(0, len(ids), 100):
        inp = {"ids": [{"appid": a} for a in ids[n:n + 100]],
               "context": {"language": "english", "country_code": "GB"}, "data_request": {"include_reviews": True}}
        d = jget("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?input_json=" +
                 urllib.parse.quote(json.dumps(inp)))
        for it in d["response"].get("store_items", []):
            r = it.get("reviews") or {}
            sm = r.get("summary_filtered") or r.get("summary_unfiltered_purchasers") or r.get("summary_unfiltered") or {}
            if sm.get("percent_positive") is not None:
                out[it["appid"]] = {"pct": int(sm["percent_positive"]), "n": int(sm.get("review_count") or 0)}
    budget = 25
    for a in [i for i in ids if i not in out]:
        c = RC.get(str(a))
        if c and c.get("day", "") >= CSC["week"]:
            if c.get("pct") is not None:
                out[a] = {"pct": c["pct"], "n": c["n"]}
            continue
        if budget <= 0:
            continue
        budget -= 1
        time.sleep(0.4)
        try:
            q = jget(f"https://store.steampowered.com/appreviews/{a}?json=1&language=all&purchase_type=all&num_per_page=0").get("query_summary") or {}
        except Exception:
            continue
        pos, neg = q.get("total_positive", 0), q.get("total_negative", 0)
        pct = round(100 * pos / (pos + neg)) if pos + neg >= 10 else None
        RC[str(a)] = {"pct": pct, "n": pos + neg, "day": CSC["today"]}
        if pct is not None:
            out[a] = {"pct": pct, "n": pos + neg}
    return out


def owned_appids(steamid):
    key = os.environ.get("STEAM_API_KEY", "").strip()
    if not key or not steamid:
        return None
    d = jget("https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?" + urllib.parse.urlencode(
        {"key": key, "steamid": steamid, "include_played_free_games": 0, "format": "json"}))
    return {g["appid"] for g in d["response"].get("games", [])}


def add_scores_owned(data, owned):
    groups = [(data["steam"], True), (data.get("steam_wishlist", []), True), (data["gog"], False),
              (data["humble"], False), (data.get("epic_deals", []), False), (data["epic"]["now"], False), (data.get("free", []), False)]

    def app_of(it, has_app):
        return it.get("app") or (it.get("id") if has_app else None)
    scores = safe("steam reviews", lambda: steam_reviews([app_of(i, h) for g, h in groups for i in g]), {})
    for g, h in groups:
        for it in g:
            a = app_of(it, h)
            if a in scores:
                it["score"] = scores[a]
            if owned is not None and a in owned:
                it["owned"] = True


# ---------- Genres (Steam store data; cached forever so each game is looked up once) ----------
SKIP_GENRES = {"early access", "free to play"}


def steam_genres(appid):
    k = f"app:{appid}"
    if k not in GC:
        if _gen_budget[0] <= 0:
            return None
        _gen_budget[0] -= 1
        time.sleep(0.4)
        d = jget(f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=genres&l=english")
        info = d.get(str(appid)) or {}
        gs = [g["description"] for g in (info.get("data") or {}).get("genres", [])] if info.get("success") else []
        GC[k] = [g for g in gs if g.lower() not in SKIP_GENRES][:3]
    return GC[k]


def steam_appid_for(title):
    k = "t:" + norm(title)
    if k not in GC:
        if _gen_budget[0] <= 0:
            return None
        _gen_budget[0] -= 1
        time.sleep(0.4)
        d = jget("https://store.steampowered.com/api/storesearch/?" +
                 urllib.parse.urlencode({"term": title, "cc": "gb", "l": "english"}))
        hit = next((i for i in d.get("items", []) if norm(i.get("name")) == norm(title)), None)
        GC[k] = hit["id"] if hit else None
    return GC[k]


def genres_for(title, appid=None, own=None):
    if own:
        return own
    appid = appid or steam_appid_for(title)
    return (steam_genres(appid) or []) if appid else []


def add_genres(data):
    groups = [(data["epic"]["now"], False), (data["epic"]["upcoming"], False), (data.get("free", []), False),
              (data["steam"], True), (data.get("steam_wishlist", []), True), (data["gog"], False), (data["humble"], False), (data.get("epic_deals", []), False)]
    fails = 0
    for items, has_app in groups:
        for it in items:
            if fails >= 5:
                return
            if has_app and "pct" in it and not it["pct"]:
                continue  # wishlist games that are not on sale
            try:
                appid = it.get("app") or (it.get("id") if has_app else None) or steam_appid_for(it["title"])
                if appid and not has_app:
                    it["app"] = appid
                if not it.get("genres"):
                    it["genres"] = (steam_genres(appid) or []) if appid else []
            except Exception as e:
                fails += 1
                print(f"[warn] genre lookup for {it['title']} failed: {e}", file=sys.stderr)


# ---------- Game Pass ----------
def catalogue():
    ids = {}
    for plat, sig in SIGLS.items():
        d = jget(f"https://catalog.gamepass.com/sigls/v2?id={sig}&language=en-GB&market=GB")
        for x in d:
            if isinstance(x, dict) and "id" in x:
                ids.setdefault(x["id"].upper(), set()).add(plat)
    return ids


def fill_titles(ids, cache):
    need = [i for i in ids if i not in cache]
    for n in range(0, len(need), 20):
        try:
            d = jget("https://displaycatalog.mp.microsoft.com/v7.0/products?" + urllib.parse.urlencode(
                {"bigIds": ",".join(need[n:n + 20]), "market": "GB", "languages": "en-GB",
                 "MS-CV": "DGU1mcuYo0WMMp+F.1"}))
            for p in d.get("Products", []):
                cache[p["ProductId"].upper()] = p["LocalizedProperties"][0]["ProductTitle"]
        except Exception as e:
            print(f"[warn] title batch failed: {e}", file=sys.stderr)
        time.sleep(0.4)


def norm(t):
    t = (t or "").lower().replace("&", "and")
    t = re.sub(r"[™®©]", "", t)
    t = re.sub(r"\b(standard|deluxe|definitive|complete|ultimate|game of the year|goty|remastered|anniversary)?\s*edition\b", "", t)
    return re.sub(r"^the ", "", re.sub(r"[^a-z0-9]+", " ", t).strip())


def wishlist_matches(cat, titles_cache, wanted):
    by = {}
    for i, plats in cat.items():
        t = titles_cache.get(i)
        if t:
            by.setdefault(norm(t), (t, set()))[1].update(plats)
    out = []
    for w in dict.fromkeys(wanted):
        hit = by.get(norm(w))
        if hit:
            out.append({"title": w, "gp": hit[0], "plat": sorted(hit[1])})
    return out


def diff_ids(old_ids, new_ids):
    """Returns (arrived, departed, ok). First run (no baseline) or a suspicious
    shrink (API glitch) reports nothing."""
    if not old_ids:
        return [], [], False
    old, new = set(old_ids), set(new_ids)
    if len(new) < 0.5 * len(old):
        return [], [], False
    return sorted(new - old), sorted(old - new), True


MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                      "August", "September", "October", "November", "December"], 1)}
PLAT = r"(?:Cloud|Console|PC|Handheld|Xbox)"
TITLE_RE = re.compile(r"^(?P<t>.+?)\s+\((?P<p>[^()]*" + PLAT + r"[^()]*)\)(?:\s*[–-]\s*(?P<d>[A-Z][a-z]+ \d{1,2}))?\s*$")
FEEDS = ["https://news.xbox.com/en-us/xbox-game-pass/feed/", "https://news.xbox.com/en-us/feed/"]


def html_lines(h):
    """HTML to plain lines; headings become '## ...' and list items '• ...'."""
    h = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", h)
    h = re.sub(r"(?i)<h[1-6][^>]*>", "\n## ", h)
    h = re.sub(r"(?i)<li[^>]*>", "\n• ", h)
    h = re.sub(r"(?i)</(p|li|h[1-6]|div|ul|ol|tr)>|<br\s*/?>", "\n", h)
    h = htmllib.unescape(re.sub(r"<[^>]+>", "", h)).replace("\xa0", " ")
    return [re.sub(r"\s+", " ", ln).strip() for ln in h.split("\n") if ln.strip()]


def md_iso(text, ref):
    m = re.match(r"([A-Z][a-z]+)\.? (\d{1,2})\b", (text or "").strip())
    mon = MONTHS.get(m.group(1)) if m else None
    if not mon:
        return None
    year = ref.year + (1 if mon + 6 < ref.month else -1 if mon - 6 > ref.month else 0)
    try:
        return date(year, mon, int(m.group(2))).isoformat()
    except ValueError:
        return None


def tiers(text):
    names = (("Ultimate", "Ultimate"), ("Premium", "Premium"), ("PC Game Pass", "PC"), ("Standard", "Standard"), ("Essential", "Essential"))
    return " · ".join(n for k, n in names if k in text)


def parse_wire_post(lines, ref):
    leaving, arriving, section, cur, last = [], [], None, None, None
    for ln in lines:
        if ln.startswith("## "):
            h = ln[3:].lower()
            section = "leaving" if "leaving" in h else "coming" if ("coming soon" in h or "available today" in h) else None
            cur = last = None
        elif section == "leaving":
            if re.match(r"^[A-Z][a-z]+ \d{1,2}$", ln):
                cur = md_iso(ln, ref)
            elif ln.startswith("• ") and cur:
                t = re.sub(r"\s*\((?:[^()]*" + PLAT + r"[^()]*)\)\s*$", "", ln[2:]).strip()
                leaving.append({"date": cur, "title": t})
        elif section == "coming":
            m = TITLE_RE.match(ln)
            if m:
                last = {"date": md_iso(m.group("d"), ref) if m.group("d") else ref.isoformat(),
                        "title": m.group("t").strip(), "tier": ""}
                arriving.append(last)
            elif last and not last["tier"] and "Game Pass" in ln:
                last["tier"] = tiers(ln)
    return leaving, arriving


def xbox_wire():
    ns = {"c": "http://purl.org/rss/1.0/modules/content/"}
    posts, leaving, arriving, seen = [], [], [], set()
    for feed in FEEDS:
        try:
            root = ET.fromstring(get(feed))
        except Exception as e:
            print(f"[warn] Xbox Wire feed {feed} failed: {e}", file=sys.stderr)
            continue
        for it in root.iter("item"):
            t, link = it.findtext("title") or "", it.findtext("link")
            if link in seen or not re.search(r"game pass", t, re.I) or not re.search(r"coming|leaving|joins|wave|available", t, re.I):
                continue
            seen.add(link)
            try:
                ref = parsedate_to_datetime(it.findtext("pubDate")).date()
            except Exception:
                ref = date.today()
            posts.append({"title": t, "url": link, "date": it.findtext("pubDate")})
            if len(posts) <= 3:
                lv, ar = parse_wire_post(html_lines(it.findtext("c:encoded", namespaces=ns) or ""), ref)
                if not lv and not ar and link:
                    try:
                        lv, ar = parse_wire_post(html_lines(get(link)), ref)
                    except Exception as e:
                        print(f"[warn] Xbox Wire post fetch failed: {e}", file=sys.stderr)
                leaving += lv
                arriving += ar
        if posts:
            break
    ded = lambda lst: sorted({(x["date"], x["title"].lower()): x for x in lst}.values(), key=lambda x: x["date"])
    return {"announcements": posts[:6], "leaving": ded(leaving), "arriving": ded(arriving), "leaving_parsed": []}


RNG = re.compile(r"(?P<m1>[A-Z][a-z]+) (?P<d1>\d{1,2})(?:, (?P<y1>\d{4}))? - (?:(?P<m2>[A-Z][a-z]+) )?(?P<d2>\d{1,2}), (?P<y2>\d{4})")


def pt_iso(y, m, d):
    """10am US Pacific (when Steam events start and end) as a UTC timestamp."""
    return datetime(y, m, d, 10, 0, tzinfo=zoneinfo.ZoneInfo("America/Los_Angeles")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def steam_events():
    """Seasonal sales, themed fests and Next Fest dates from Steamworks' public events page."""
    html = get("https://partner.steamgames.com/doc/marketing/upcoming_events")
    floor = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []

    def add(name, a, b):
        if b >= floor:
            out.extend([[f"Steam {name} starts", a, "starts", ""], [f"Steam {name} ends", b, "ends", ""]])
    for ln in html_lines(html):
        m = re.match(r"^## (.+?) \| (.+)$", ln)
        if not m or "TBD" in m.group(2) or "CANCEL" in ln.upper() or not re.search(r"Sale|Next Fest", m.group(1)):
            continue
        r = RNG.search(m.group(2))
        m1, m2 = (MONTHS.get(r.group("m1")), MONTHS.get(r.group("m2") or r.group("m1"))) if r else (None, None)
        if r and m1 and m2:
            y2 = int(r.group("y2"))
            y1 = int(r.group("y1") or (y2 - 1 if m1 > m2 else y2))
            add(m.group(1).strip(), pt_iso(y1, m1, int(r.group("d1"))), pt_iso(y2, m2, int(r.group("d2"))))
    mon3, year = {k[:3]: v for k, v in MONTHS.items()}, None
    for m in re.finditer(r"(?is)<h2[^>]*>(.*?)</h2>|<tr[^>]*>(.*?)</tr>", html):
        if m.group(1) is not None:
            y = re.search(r"(\d{4}) Fests", re.sub(r"<[^>]+>", "", m.group(1)))
            year = int(y.group(1)) if y else year
        elif year:
            cells = re.findall(r"(?is)<td[^>]*>(.*?)</td>", m.group(2))
            dates = re.findall(r"([A-Z][a-z]{2}) (\d{1,2})", re.sub(r"<[^>]+>", " ", cells[0])) if len(cells) >= 2 else []
            name = htmllib.unescape(re.sub(r"<[^>]+>", "", cells[1])).strip() if len(cells) >= 2 else ""
            if len(dates) == 2 and name and dates[0][0] in mon3 and dates[1][0] in mon3:
                y1 = year
                y2 = year + (1 if mon3[dates[1][0]] < mon3[dates[0][0]] else 0)
                add(name, pt_iso(y1, mon3[dates[0][0]], int(dates[0][1])), pt_iso(y2, mon3[dates[1][0]], int(dates[1][1])))
    return sorted(out, key=lambda e: e[1])


def gamepass(now, wanted):
    st = load(STATE / "gamepass.json", {"ids": [], "titles": {}, "history": []})
    cat = catalogue()
    ids = set(cat)
    arrived, departed, ok = diff_ids(st["ids"], ids)
    fill_titles(ids, st["titles"])  # cached, so only new games cost a request
    today = now.date().isoformat()
    for kind, lst in (("arrived", arrived), ("departed", departed)):
        for i in lst:
            st["history"].append({"kind": kind, "date": today, "title": st["titles"].get(i, i)})
    cutoff = (now - timedelta(days=45)).date().isoformat()
    st["history"] = [h for h in st["history"] if h["date"] >= cutoff]
    st["ids"] = sorted(ids)
    (STATE / "gamepass.json").write_text(json.dumps(st), encoding="utf-8")
    return {"catalogue_size": len(ids), "baseline_only": not ok,
            "wishlist_matches": wishlist_matches(cat, st["titles"], wanted),
            "arrived": [h for h in st["history"] if h["kind"] == "arrived"],
            "departed": [h for h in st["history"] if h["kind"] == "departed"]}


# ---------- notifications ----------
def notify(msgs, title="Game Watch"):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic or not msgs:
        return
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data="\n".join(msgs).encode("utf-8"),
                                 headers={"Title": title, "User-Agent": UA})
    safe("ntfy", lambda: urllib.request.urlopen(req, timeout=20).read(), None)


def digest_lines(data, manual, today):
    def soon(iso, lo, hi):
        try:
            return lo <= (date.fromisoformat(str(iso)[:10]) - today).days <= hi
        except ValueError:
            return False
    pretty = lambda iso: date.fromisoformat(iso[:10]).strftime("%d %b").lstrip("0")
    gp = data.get("gamepass", {})
    leave = sorted({(x["date"], x["title"]) for x in gp.get("leaving", [])} | {(r[0], r[1]) for r in manual.get("leaving", [])})
    arrive = sorted({(x["date"], x["title"]) for x in gp.get("arriving", [])} | {(r[0], r[1]) for r in manual.get("arriving", [])})
    deals = sorted([w for w in data.get("steam_wishlist", []) if w.get("pct") and not w.get("owned") and w.get("now") is not None],
                   key=lambda w: -w["pct"])[:5]
    events = sorted([e for e in (data.get("events") or []) + manual.get("events", []) if soon(e[1], 0, 14)], key=lambda e: e[1])
    free = [g["title"] for g in data["epic"]["now"]] + [f"{g['title']} ({g['store']})" for g in data.get("free", [])]
    lines = []
    if [x for x in leave if soon(x[0], 0, 14)]:
        lines += ["Leaving Game Pass (next 14 days):"] + [f"- {t} ({pretty(d)})" for d, t in leave if soon(d, 0, 14)]
    if [x for x in arrive if soon(x[0], 0, 7)]:
        lines += ["Arriving this week:"] + [f"- {t} ({pretty(d)})" for d, t in arrive if soon(d, 0, 7)]
    if deals:
        lines += ["Best wishlist deals:"] + [f"- {w['title']} -{w['pct']}% (£{w['now'] / 100:.2f})" + (" 🔥 all-time low" if (w.get("low") or {}).get("flag") == "low" else "") for w in deals]
    if free:
        lines += ["Free to keep right now:"] + [f"- {t}" for t in free[:6]]
    if events:
        lines += ["Sales coming up:"] + [f"- {e[0]} ({pretty(e[1])})" for e in events[:6]]
    return lines or ["A quiet week: nothing leaving, arriving or on sale from your lists."]


def maybe_digest(data, cfg, now):
    if not os.environ.get("NTFY_TOPIC") or now.weekday() != 6:  # Sundays only (UTC)
        return
    st = load(STATE / "digest.json", {})
    if st.get("sent") == now.date().isoformat():
        return
    notify(digest_lines(data, load(DOCS / "manual.json", {}), now.date()), title="Game Watch weekly")
    (STATE / "digest.json").write_text(json.dumps({"sent": now.date().isoformat()}), encoding="utf-8")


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
    if prev.get("schema", 1) >= 3:
        old_f = {g["title"] for g in prev.get("free", [])}
        msgs += [f"Free to keep on {g['store']}: {g['title']}" for g in data.get("free", []) if g["title"] not in old_f]
    if prev.get("schema", 1) >= 2:  # skip the new alert kinds on the first run after upgrading
        old_low = {w["title"] for w in prev.get("steam_wishlist", []) if (w.get("low") or {}).get("flag") == "low"}
        old_low |= {w["title"] for w in prev.get("wishlist", []) if (w.get("low") or {}).get("flag") == "low"}
        for w in data.get("steam_wishlist", []) + data.get("wishlist", []):
            if (w.get("low") or {}).get("flag") == "low" and w["title"] not in old_low:
                msgs.append(f"All-time low: {w['title']}")
        old_m = {m["title"] for m in old_gp.get("wishlist_matches", [])}
        msgs += [f"On Game Pass now: {m['title']}" for m in gp.get("wishlist_matches", []) if m["title"] not in old_m]
    return msgs


def main():
    DOCS.mkdir(exist_ok=True)
    STATE.mkdir(exist_ok=True)
    cfg = {"titles": [], "min_discount": 30, "steam_id": "", **load(ROOT / "watchlist.json", {})}
    prev = load(DOCS / "data.json", {})
    now = datetime.now(timezone.utc)
    CSC["ids"], CSC["lows"] = {}, {}
    CSC.update(load(STATE / "cheapshark.json", {}))
    CSC["today"] = now.date().isoformat()
    CSC["cutoff"] = (now - timedelta(days=3)).date().isoformat()
    CSC["week"] = (now - timedelta(days=7)).date().isoformat()
    for cache, name in ((GC, "genres"), (RC, "reviews"), (IC, "itad_ids")):
        cache.update(load(STATE / f"{name}.json", {}))
    data = {"schema": SCHEMA, "updated": now.isoformat(timespec="seconds"), "min_discount": cfg["min_discount"]}
    data["epic"] = safe("epic", epic, prev.get("epic", {"now": [], "upcoming": []}))
    data["steam"] = sorted(safe("steam", steam, prev.get("steam", [])), key=lambda x: -(x["pct"] or 0))[:40]
    data["gog"] = first_ok("gog deals", gog_deals, gog_via_cheapshark, default=prev.get("gog", []))
    data["events"] = safe("steam events", steam_events, prev.get("events", []))
    data["free"] = free_list(data["epic"]["now"])
    data["epic_deals"] = first_ok("epic deals", itad_epic, epic_via_cheapshark, default=prev.get("epic_deals", []))
    data["humble"] = first_ok("humble deals", itad_humble, humble_deals, humble_via_cheapshark, default=prev.get("humble", []))
    data["usd_gbp"] = safe("exchange rate", fx, prev.get("usd_gbp"))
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
    wanted = [w["title"] for w in wl] + list(cfg["titles"])
    add_genres(data)
    safe("itad lows", lambda: apply_itad(data), None)
    owned = safe("steam owned games", lambda: owned_appids(sid), None)
    add_scores_owned(data, owned)
    for cache, name in ((GC, "genres"), (RC, "reviews"), (IC, "itad_ids")):
        (STATE / f"{name}.json").write_text(json.dumps(cache), encoding="utf-8")
    data["gamepass"] = safe("gamepass", lambda: gamepass(now, wanted),
                            prev.get("gamepass", {"arrived": [], "departed": []}))
    old_gp = prev.get("gamepass", {})
    wire = safe("xbox wire", xbox_wire, {"announcements": old_gp.get("announcements", []), "leaving": [], "arriving": [], "leaving_parsed": []})
    keep = (now - timedelta(days=3)).date().isoformat()
    for k in ("leaving", "arriving"):  # carry forward unexpired entries so a parse miss never empties the lists
        merged = {(x["date"], x["title"].lower()): x for x in old_gp.get(k, []) if x["date"] >= keep}
        merged.update({(x["date"], x["title"].lower()): x for x in wire[k]})
        wire[k] = sorted(merged.values(), key=lambda x: x["date"])
    data["gamepass"].update(wire)
    (STATE / "cheapshark.json").write_text(json.dumps({"ids": CSC["ids"], "lows": CSC["lows"]}), encoding="utf-8")
    (DOCS / "data.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    notify(build_messages(prev, data, cfg))
    safe("weekly digest", lambda: maybe_digest(data, cfg, now), None)
    print("done", data["updated"])


if __name__ == "__main__":
    main()

"""Сборщик рынка CS2 для Skinfolio.

Запускается GitHub Actions каждые 2 часа. Берёт цены всего рынка Skinport,
курсы валют и каталог предметов, и складывает компактные файлы в data/:

  latest.json.gz      текущие цены + агрегаты Skinport за 24ч/7д/30д/90д (USD, медианы)
  catalog.json.gz     иконка, цвет редкости и категория каждого предмета
  intraday.json.gz    цены за последние 48 часов с шагом 2 часа (ликвидные предметы)
  daily/YYYY-MM.json.gz  одна цена в день на предмет (история для графиков)
  index.json          индексы рынка (общий и по категориям), цепной метод
  meta.json           время обновления и версия формата

Цены — медианы реальных продаж, а не средние: средние ломают редкие паттерны
и наклейки (у AK-47 Redline FT среднее за 30 дней $43 при медиане $24).
"""
import gzip, hashlib, io, json, os, sys, time, datetime as dt
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
UA = {"User-Agent": "skinfolio-collector/1.0 (+https://github.com/Beedzhev/skinfolio-data)",
      "Accept-Encoding": "br, gzip"}
CURRENCIES = ["USD", "EUR", "GEL", "RUB", "UAH", "KZT", "TRY", "GBP", "PLN", "CNY", "BYN", "AMD", "AZN", "UZS"]
FORMAT = 2
SOURCES = ["sp", "mc", "wx"]   # Skinport, Market.CSGO, Waxpeer; "c" — консенсус
STEP = 2 * 3600          # шаг внутридневных снимков
INTRADAY_KEEP = 48 * 3600


def r2(x):
    return None if x is None else round(float(x), 2)


def get_json(url, tries=4):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, headers=UA, timeout=90)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as e:  # сеть, таймаут
            last = repr(e)
        time.sleep(20 * (i + 1))
    raise RuntimeError(f"{url} -> {last}")


def load_gz(path, default):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_gz(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
    with open(path, "wb") as f:
        # mtime=0 — одинаковые данные дают одинаковый файл, git не плодит пустые коммиты
        with gzip.GzipFile(fileobj=f, mode="wb", mtime=0, compresslevel=9) as g:
            g.write(raw)


def current_price(h24, d7, v24, v7, mn, sug):
    """Текущая цена Skinport.

    Медиана за сутки — только если сделок за сутки достаточно (≥5): у редких
    предметов 1–2 продажи за день легко дают выброс (нож Fade FN: $1994 по двум
    сделкам при медиане недели $1558 и лотах $1540–1615 на других площадках).
    Иначе медиана недели, иначе — самый дешёвый лот.
    """
    if h24 is not None and v24 >= 5:
        return h24
    if d7 is not None and v7 >= 3:
        if mn is not None and v7 < 10:
            return min(d7, mn)
        return d7
    for x in (mn, d7, h24, sug):
        if x is not None:
            return x
    return None


def consensus(vals):
    """Консенсус площадок: медиана доступных цен (при двух — меньшая, она реалистичнее для продажи)."""
    v = sorted(x for x in vals if x is not None and x > 0)
    if not v:
        return None
    if len(v) == 2:
        return v[0]
    return v[len(v) // 2]


def category(name, cat_entry):
    if cat_entry:
        cid = cat_entry.get("id", "")
        cname = (cat_entry.get("category") or {}).get("name") if isinstance(cat_entry.get("category"), dict) else None
        if cname == "Knives": return "knife"
        if cname == "Gloves": return "gloves"
        if cname in ("Rifles", "Pistols", "SMGs", "Heavy"): return {"Rifles": "rifle", "Pistols": "pistol", "SMGs": "smg", "Heavy": "heavy"}[cname]
        for pre, c in (("crate", "case"), ("sticker_slab", "charm"), ("sticker", "sticker"), ("agent", "agent"),
                       ("keychain", "charm"), ("music_kit", "music"), ("patch", "patch"), ("graffiti", "graffiti"),
                       ("key", "key"), ("collectible", "collectible")):
            if cid.startswith(pre + "-"):
                return c
    n = name
    if n.startswith("★"): return "gloves" if ("Gloves" in n or "Wraps" in n) else "knife"
    if n.endswith(" Case") or "Capsule" in n or n.endswith(" Package"): return "case"
    if n.startswith("Sticker |"): return "sticker"
    if n.startswith("Charm |"): return "charm"
    if "Music Kit" in n: return "music"
    if n.startswith("Patch |"): return "patch"
    return "other"


WEARS = ["Factory New", "Minimal Wear", "Field-Tested", "Well-Worn", "Battle-Scarred"]


def build_catalog(names):
    url = "https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/all.json"
    allc = get_json(url)
    idx = {}
    for v in allc.values():
        for key in ("market_hash_name", "name"):
            n = v.get(key)
            if n and n not in idx:
                idx[n] = v
    import re
    pat = re.compile(r" \((%s)\)$" % "|".join(WEARS))
    P = "/economy/image/"
    out = {}
    for n in names:
        v = idx.get(n)
        if v is None:
            b = re.sub(r"^(★ )?(StatTrak™ |Souvenir )?", "", n)
            b = pat.sub("", b)
            v = idx.get(b) or idx.get("★ " + b)
        img = (v or {}).get("image") or ""
        icon = img.split(P, 1)[1] if P in img else ""
        rar = (v or {}).get("rarity") or {}
        out[n] = [icon, (rar.get("color") or "").lstrip("#"), category(n, v), rar.get("name") or ""]
    return out


def snap_series(path, prices, slot, now):
    d = load_gz(path, {"ts": [], "items": {}})
    if not d["ts"] or d["ts"][-1] != slot:
        d["ts"].append(slot)
        for a in d["items"].values():
            a.append(None)
    k = len(d["ts"]) - 1
    for n, p in prices.items():
        d["items"].setdefault(n, [None] * len(d["ts"]))[k] = p
    cut = len(d["ts"]) - sum(1 for t in d["ts"] if t > now - INTRADAY_KEEP)
    if cut > 0:
        d["ts"] = d["ts"][cut:]
        d["items"] = {n: a[cut:] for n, a in d["items"].items()}
    d["items"] = {n: a for n, a in d["items"].items() if any(x is not None for x in a)}
    save_gz(path, d)


def daily(path, prices, today):
    m = load_gz(path, {"days": [], "items": {}})
    if not m["days"] or m["days"][-1] != today:
        m["days"].append(today)
        for a in m["items"].values():
            a.append(None)
    k = len(m["days"]) - 1
    for n, p in prices.items():
        m["items"].setdefault(n, [None] * len(m["days"]))[k] = p
    save_gz(path, m)


def chain_index(state, prices, cats, agg_seed, now):
    """Цепной индекс: каждое новое значение = прошлое × (Σ цен сейчас / Σ тех же предметов в прошлый раз)."""
    groups = ["all", "knife", "gloves", "rifle", "pistol", "case", "sticker", "agent"]
    prev = state.get("prev", {})
    series = state.get("series", {g: [] for g in groups})
    for g in groups:
        s = series.setdefault(g, [])
        members = [n for n, p in prices.items() if p is not None and (g == "all" or cats.get(n) == g)]
        if not s:
            # Первая точка продолжает кривую агрегатов Skinport (90д = 1000).
            base = agg_seed.get(g)
            if base:
                for off, val in base:
                    s.append([now - off, val])
            else:
                s.append([now, 1000.0])
            continue
        both = [n for n in members if prev.get(n)]
        if len(both) < 5:
            continue
        ratio = sum(prices[n] for n in both) / sum(prev[n] for n in both)
        s.append([now, round(s[-1][1] * ratio, 2)])
        if len(s) > 6000:
            del s[: len(s) - 6000]
    state["prev"] = {n: p for n, p in prices.items() if p is not None}
    state["series"] = series
    return state


def main():
    now = int(time.time())
    slot = now - now % STEP
    today = dt.datetime.utcfromtimestamp(now).strftime("%Y-%m-%d")
    print("Skinport items…", flush=True)
    items = get_json("https://api.skinport.com/v1/items?app_id=730&currency=USD&tradable=0")
    print(" ", len(items), flush=True)
    time.sleep(3)
    print("Skinport sales history…", flush=True)
    hist = get_json("https://api.skinport.com/v1/sales/history?app_id=730&currency=USD")
    print(" ", len(hist), flush=True)
    HM = {h["market_hash_name"]: h for h in hist}
    MC, WX = {}, {}
    try:
        print("Market.CSGO…", flush=True)
        for it in get_json("https://market.csgo.com/api/v2/prices/USD.json").get("items", []):
            MC[it["market_hash_name"]] = (r2(float(it["price"])), int(it.get("volume") or 0))
    except Exception as e:
        print("Market.CSGO failed:", e)
    try:
        print("Waxpeer…", flush=True)
        for it in get_json("https://api.waxpeer.com/v1/prices?game=csgo&minified=1").get("items", []):
            if it.get("min"):
                WX[it["name"]] = (r2(it["min"] / 1000), int(it.get("count") or 0))
    except Exception as e:
        print("Waxpeer failed:", e)
    print("  mc", len(MC), "wx", len(WX), flush=True)
    IM = {i["market_hash_name"]: i for i in items}

    print("FX…", flush=True)
    try:
        fxj = get_json("https://open.er-api.com/v6/latest/USD")
        fx = {c: fxj["rates"][c] for c in CURRENCIES if c in fxj["rates"]}
    except Exception as e:
        print("FX failed:", e)
        old = load_gz(os.path.join(DATA, "latest.json.gz"), {})
        fx = old.get("fx", {"USD": 1.0})

    def med(h, k):
        x = (h or {}).get(k) or {}
        return r2(x.get("median")), int(x.get("volume") or 0)

    latest = {}
    for n in set(IM) | set(HM) | set(MC) | set(WX):
        h, i = HM.get(n), IM.get(n, {})
        h24, v24 = med(h, "last_24_hours")
        d7, v7 = med(h, "last_7_days")
        d30, v30 = med(h, "last_30_days")
        d90, v90 = med(h, "last_90_days")
        mn, sug, q = r2(i.get("min_price")), r2(i.get("suggested_price")), int(i.get("quantity") or 0)
        sp = current_price(h24, d7, v24, v7, mn, sug) if (h or i) else None
        mc, mcv = MC.get(n, (None, 0))
        wx, wxc = WX.get(n, (None, 0))
        c = consensus([sp, mc, wx])
        if c is None:
            continue
        latest[n] = [c, sp, mc, wx, h24, d7, d30, d90, v24, v7, v30, mn, q, mcv, wxc]
    print("priced items:", len(latest), flush=True)

    # Каталог обновляем раз в сутки (он большой и меняется редко) или если появились новые предметы.
    cat_path = os.path.join(DATA, "catalog.json.gz")
    catalog = load_gz(cat_path, {})
    new_names = [n for n in latest if n not in catalog]
    if not catalog or len(new_names) > 0 and (now // 3600) % 24 == 0 or len(new_names) > 200:
        print("catalog rebuild, new:", len(new_names), flush=True)
        catalog = build_catalog(sorted(latest))
        save_gz(cat_path, catalog)
    cats = {n: (catalog.get(n) or ["", "", category(n, None), ""])[2] for n in latest}

    save_gz(os.path.join(DATA, "latest.json.gz"), {"v": FORMAT, "ts": now, "fx": fx,
            "cols": ["c", "sp", "mc", "wx", "h24", "d7", "d30", "d90", "v24", "v7", "v30", "sp_min", "sp_qty", "mc_vol", "wx_cnt"],
            "sources": {"c": "Консенсус", "sp": "Skinport", "mc": "Market.CSGO", "wx": "Waxpeer"}, "items": latest})

    # Внутридневные снимки — только ликвидные предметы, чтобы файл был лёгким.
    liquid = {n: r[0] for n, r in latest.items() if (r[10] or 0) >= 5 or r[13] >= 20 or r[14] >= 20}
    for col, src in ((0, "c"), (1, "sp"), (2, "mc"), (3, "wx")):
        snap_series(os.path.join(DATA, f"intraday.{src}.json.gz"), {n: latest[n][col] for n in liquid if latest[n][col] is not None}, slot, now)
        daily(os.path.join(DATA, "daily", today[:7] + f".{src}.json.gz"), {n: r[col] for n, r in latest.items() if r[col] is not None}, today)
    ip = os.path.join(DATA, "intraday.json.gz")
    intra = load_gz(ip, {"ts": [], "items": {}})
    if not intra["ts"] or intra["ts"][-1] != slot:
        intra["ts"].append(slot)
        for n, arr in intra["items"].items():
            arr.append(liquid.get(n))
        for n, p in liquid.items():
            if n not in intra["items"]:
                intra["items"][n] = [None] * (len(intra["ts"]) - 1) + [p]
    else:
        for n, p in liquid.items():
            arr = intra["items"].setdefault(n, [None] * len(intra["ts"]))
            arr[-1] = p
    keep = sum(1 for t in intra["ts"] if t > now - INTRADAY_KEEP)
    cut = len(intra["ts"]) - keep
    if cut > 0:
        intra["ts"] = intra["ts"][cut:]
        intra["items"] = {n: a[cut:] for n, a in intra["items"].items()}
    intra["items"] = {n: a for n, a in intra["items"].items() if any(x is not None for x in a)}
    save_gz(ip, intra)

    # Дневная история: последняя цена дня, по месяцу на файл.
    mp = os.path.join(DATA, "daily", today[:7] + ".json.gz")
    month = load_gz(mp, {"days": [], "items": {}})
    if not month["days"] or month["days"][-1] != today:
        month["days"].append(today)
        for n, arr in month["items"].items():
            arr.append(None)
    di = len(month["days"]) - 1
    for n, r in latest.items():
        arr = month["items"].setdefault(n, [None] * len(month["days"]))
        arr[di] = r[0]
    save_gz(mp, month)

    # Индексы рынка.
    agg_seed = {}
    base_set = [n for n, r in latest.items() if (r[10] or 0) >= 20 and all(r[k] is not None for k in (4, 5, 6, 7))]
    for g in ["all", "knife", "gloves", "rifle", "pistol", "case", "sticker", "agent"]:
        b = [n for n in base_set if g == "all" or cats.get(n) == g]
        if len(b) < 5:
            continue
        s = lambda k: sum(latest[n][k] for n in b)
        d90 = s(7)
        agg_seed[g] = [[90 * 86400, 1000.0], [30 * 86400, round(s(6) / d90 * 1000, 2)],
                       [7 * 86400, round(s(5) / d90 * 1000, 2)], [0, round(s(1) / d90 * 1000, 2)]]
    sp = os.path.join(DATA, "index_state.json.gz")
    state = load_gz(sp, {})
    # Формула текущей цены поменялась (v2): старый цепной ряд несопоставим — начинаем заново от агрегатов.
    if state.get("method") != 2:
        state = {"method": 2}
    idx_prices = {n: latest[n][1] for n in base_set}
    state = chain_index(state, idx_prices, cats, agg_seed, now)
    save_gz(sp, state)
    with open(os.path.join(DATA, "index.json"), "w") as f:
        json.dump({"v": FORMAT, "ts": now, "series": state["series"], "agg": agg_seed,
                   "basket": {g: sum(1 for n in base_set if g == "all" or cats.get(n) == g) for g in agg_seed}},
                  f, separators=(",", ":"))

    with open(os.path.join(DATA, "meta.json"), "w") as f:
        json.dump({"v": FORMAT, "ts": now, "items": len(latest), "liquid": len(liquid),
                   "sources": {"sp": len(IM), "mc": len(MC), "wx": len(WX)},
                   "months": sorted({x[:7] for x in os.listdir(os.path.join(DATA, "daily"))})}, f)

    # Иконки для веб-прототипа (страница прототипа не может грузить картинки со Steam).
    icons(catalog)
    print("done", flush=True)


def icons(catalog):
    lst = os.path.join(ROOT, "collector", "proto_icons.json")
    if not os.path.exists(lst):
        return
    from PIL import Image
    out = os.path.join(ROOT, "icons")
    os.makedirs(out, exist_ok=True)
    for n in json.load(open(lst)):
        fn = os.path.join(out, hashlib.md5(n.encode()).hexdigest()[:12] + ".webp")
        if os.path.exists(fn):
            continue
        icon = (catalog.get(n) or [""])[0]
        if not icon:
            continue
        try:
            r = requests.get(f"https://community.akamai.steamstatic.com/economy/image/{icon}/256fx192f", headers=UA, timeout=60)
            im = Image.open(io.BytesIO(r.content)).convert("RGBA")
            im.thumbnail((192, 144))
            im.save(fn, "WEBP", quality=72)
        except Exception as e:
            print("icon fail", n, e)


if __name__ == "__main__":
    main()

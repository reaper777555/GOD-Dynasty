"""Local Majestic RP enrichment (official specs, bodykits, state faction kits, vinyls, clothes photos/PGO, items, realty)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .marketplace_archive import market_item_id

ENRICHMENT_PATH = Path("data/market/majestic_enrichment.json")
MARKET_CACHE_PATH = Path("data/market/majestic_api_cache.json")

_CACHE_MTIME: float = -1.0
_CACHE_DATA: dict[str, Any] = {}
_PRICES_MTIME: float = -1.0
_PRICES_BY_SERVER: dict[str, dict[tuple[int, int, int, int, int], dict[str, Any]]] = {}
_PRICES_BY_GDT: dict[str, dict[tuple[int, int, int], dict[str, Any]]] = {}

_NORM_RE = re.compile(r"[^a-zа-я0-9]+")
_SPACE_RE = re.compile(r"\s+")
_PARENS_RE = re.compile(r"\([^)]*\)")
_NUM_RE = re.compile(r"(?:№|#)\s*(\d+)")
_RAW_CLOTHES_TITLE_RE = re.compile(r"^#\d+-\d+$")
_ALLOWED_CDN = (
    "https://cdn.majestic-files.net/public/master/static/",
    "https://cdn-world.majestic-files.net/public/master/static/",
    "https://cdn-eu.majestic-files.net/public/master/static/",
)

FACTION_ORDER = ("LSPD", "FIB", "LSCSD", "SANG", "GOV", "EMS", "WN")

# Exact GTA V (is_prop, component) -> official wiki clothes type slug
_COMP_TO_WIKI_TYPE: dict[tuple[int, int], str] = {
    (0, 1): "mask",
    (0, 3): "gloves",
    (0, 4): "legs",
    (0, 5): "bag",
    (0, 6): "shoes",
    (0, 7): "accessory",
    (0, 8): "undershirt",
    (0, 9): "armor",
    (0, 10): "decal",
    (0, 11): "top",
    (1, 0): "head",
    (1, 1): "glasses",
    (1, 2): "ear",
    (1, 6): "watch",
    (1, 7): "bracelet",
}
_WIKI_TYPE_TO_COMP: dict[str, tuple[int, int]] = {v: k for k, v in _COMP_TO_WIKI_TYPE.items()}

_CLOTHES_TYPE_RU: dict[str, str] = {
    "top": "Верх",
    "legs": "Штаны",
    "mask": "Маски",
    "shoes": "Обувь",
    "bag": "Сумки",
    "head": "Головное",
    "glasses": "Очки",
    "accessory": "Аксессуары",
    "undershirt": "Нижний слой",
    "gloves": "Перчатки / торс",
    "ear": "Уши",
    "decal": "Декали",
    "watch": "Часы",
    "bracelet": "Браслеты",
    "armor": "Броня",
}

_ITEM_STAT_RU: dict[str, str] = {
    "food": "Еда",
    "water": "Вода",
    "health": "Здоровье",
    "armor": "Броня",
    "stamina": "Выносливость",
    "damage": "Урон",
    "ammo": "Патроны",
}

_ITEM_PROP_RU: list[tuple[str, str, str]] = [
    ("usable", "Можно использовать", "good"),
    ("fastSlot", "Быстрый слот", "info"),
    ("takeable", "Можно передать", "good"),
    ("canSeize", "Изымается гос.", "warn"),
    ("dropOnDeath", "Выпадает при смерти", "danger"),
    ("dropOnQuit", "Исчезает при выходе", "danger"),
]

_SOURCE_RU: dict[str, str] = {
    "gunshop": "Оружейный магазин",
    "itemshop": "Магазин 24/7",
    "gasstation": "АЗС",
    "fishing": "Рыбалка",
    "hunting": "Охота",
    "farm": "Ферма",
    "craft": "Крафт",
    "кейс: mclcase 2026": "Кейс MCL 2026",
    "кейс: summer 2022": "Кейс «Летний пропуск 2022»",
    "кейс: summerextra 2026": "Кейс «Летний экстра 2026»",
    "кейс: winter 2027": "Кейс «Зимний пропуск 2027»",
}


def _clean_sources(raw_list: list[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for s in raw_list:
        txt = str(s or "").strip()
        if not txt:
            continue
        mapped = _SOURCE_RU.get(txt.lower(), txt)
        if mapped not in seen:
            seen.add(mapped)
            out.append(mapped)
    return out


def _norm(text: str | None) -> str:
    return _SPACE_RE.sub(" ", _NORM_RE.sub(" ", str(text or "").lower())).strip()


def _strip_parens(text: str | None) -> str:
    return _norm(_PARENS_RE.sub(" ", str(text or "")))


def _safe_img(url: str | None) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    if u.startswith("/api/marketplace/media?") or u.startswith("/"):
        return u
    if u.startswith(_ALLOWED_CDN):
        return u
    return ""


def _fmt_weight(weight: Any) -> str:
    if weight is None or weight == "":
        return ""
    try:
        w = float(weight)
    except (TypeError, ValueError):
        return str(weight)
    if w <= 0:
        return ""
    # Official wiki stores weight in grams (e.g. 1 = 1 г, 330 = 330 г, 1500 = 1.5 кг)
    if w >= 1000:
        kg = w / 1000.0
        return f"{kg:.2f}".rstrip("0").rstrip(".") + " кг"
    if w >= 1:
        return (f"{int(w)} г") if float(int(w)) == w else (f"{w:.1f} г")
    return f"{w:.3f}".rstrip("0").rstrip(".") + " кг"


def _load() -> dict[str, Any]:
    global _CACHE_MTIME, _CACHE_DATA
    try:
        st = ENRICHMENT_PATH.stat()
    except OSError:
        return {}
    if st.st_mtime != _CACHE_MTIME or not _CACHE_DATA:
        try:
            _CACHE_DATA = json.loads(ENRICHMENT_PATH.read_text(encoding="utf-8"))
            _CACHE_MTIME = st.st_mtime
        except (OSError, ValueError):
            return _CACHE_DATA
    return _CACHE_DATA


def _ensure_clothes_prices_loaded() -> None:
    global _PRICES_MTIME, _PRICES_BY_SERVER, _PRICES_BY_GDT
    try:
        st = MARKET_CACHE_PATH.stat()
    except OSError:
        return
    if st.st_mtime == _PRICES_MTIME and _PRICES_BY_SERVER:
        return
    try:
        raw = json.loads(MARKET_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    items = raw.get("items") if isinstance(raw, dict) else None
    if not isinstance(items, dict):
        return
    by_srv: dict[str, dict[tuple[int, int, int, int, int], dict[str, Any]]] = {}
    by_gdt: dict[str, dict[tuple[int, int, int], dict[str, Any]]] = {}
    prefix = "ru:/v1/ext/marketplace/clothes/"
    for k, entry in items.items():
        if not k.startswith(prefix) or not isinstance(entry, dict):
            continue
        srv = k[len(prefix):].upper()
        stats = ((entry.get("payload") or {}).get("result") or {}).get("clothesStatistics") or []
        if not isinstance(stats, list):
            continue
        smap: dict[tuple[int, int, int, int, int], dict[str, Any]] = {}
        gmap: dict[tuple[int, int, int], dict[str, Any]] = {}
        for row in stats:
            if not isinstance(row, dict):
                continue
            try:
                comp = int(row["component"])
                draw = int(row["drawable"])
                tex = int(row["texture"])
                gen = int(row["gender"])
                prop = int(row.get("isProp") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            rec = {
                "min_price": row.get("minPrice"),
                "avg_price": row.get("averagePrice"),
                "max_price": row.get("maxPrice"),
                "sold_count": row.get("soldCount"),
                "item_name": str(row.get("itemName") or "").strip(),
            }
            smap[(comp, draw, tex, gen, prop)] = rec
            gmap.setdefault((gen, draw, tex), rec)
        by_srv[srv] = smap
        by_gdt[srv] = gmap
    _PRICES_BY_SERVER = by_srv
    _PRICES_BY_GDT = by_gdt
    _PRICES_MTIME = st.st_mtime


def _lookup_clothes_variant_price(
    server_id: str,
    comp: int | None,
    drawable: int | None,
    texture: int | None,
    gender: int | None,
    is_prop: int | None,
) -> dict[str, Any] | None:
    if not server_id or drawable is None or texture is None or gender is None:
        return None
    _ensure_clothes_prices_loaded()
    srv = server_id.upper()
    if comp is not None:
        hit = (_PRICES_BY_SERVER.get(srv) or {}).get((comp, drawable, texture, gender, is_prop or 0))
        if hit:
            return hit
    return (_PRICES_BY_GDT.get(srv) or {}).get((gender, drawable, texture))


def _resolve_vehicle_model(card_or_detail: dict[str, Any], db: dict[str, Any], raw_key: str = "") -> str:
    vehicles = db.get("vehicles") or {}
    by_title = db.get("vehicles_by_title") or {}
    candidates: list[str] = []

    if raw_key:
        candidates.append(raw_key.strip().lower())
    for key in ("market_key", "model"):
        val = str(card_or_detail.get(key) or "").strip().lower()
        if val:
            candidates.append(val)

    summary = card_or_detail.get("summary")
    if isinstance(summary, dict):
        mk = str(summary.get("market_key") or "").strip().lower()
        if mk:
            candidates.append(mk)

    rel = card_or_detail.get("related_entities")
    if isinstance(rel, dict):
        ident = rel.get("identity")
        if isinstance(ident, list) and len(ident) >= 2 and ident[0] == "vehicles":
            candidates.append(str(ident[1]).strip().lower())

    for f in (card_or_detail.get("facts") or []):
        if isinstance(f, dict) and f.get("label") in ("Код", "ID спавна"):
            v = str(f.get("value") or "").strip().lower()
            if v:
                candidates.append(v)

    for c in candidates:
        if c in vehicles or c in (db.get("modkits_by_model") or {}) or c in (db.get("fraction_kits_by_model") or {}) or c in (db.get("vinyls_by_model") or {}):
            return c

    titles: list[str] = []
    if card_or_detail.get("title"):
        titles.append(str(card_or_detail["title"]))
    if isinstance(summary, dict) and summary.get("title"):
        titles.append(str(summary["title"]))
    for t in titles:
        nk = _norm(t)
        if nk in by_title:
            return by_title[nk]
    return candidates[0] if candidates else ""


def _parse_clothes_key(mk: str) -> tuple[int | None, int | None, int | None, int | None, int | None]:
    """Parse 'component:drawable:texture:gender:is_prop'."""
    if not mk or mk.count(":") < 3:
        return None, None, None, None, None
    parts = mk.split(":")
    try:
        comp = int(parts[0])
        drawable = int(parts[1])
        tex = int(parts[2])
        gender = int(parts[3])
        is_prop = int(parts[4]) if len(parts) > 4 else 0
        return comp, drawable, tex, gender, is_prop
    except ValueError:
        return None, None, None, None, None


def _pick_texture(fam: dict[str, Any], tex_hint: int | None) -> dict[str, Any] | None:
    textures = fam.get("textures") or []
    if not textures:
        return None
    if tex_hint is not None:
        for t in textures:
            if t.get("idx") == tex_hint:
                return t
    # Prefer a texture with an image
    for t in textures:
        if t.get("imageUrl"):
            return t
    return textures[0]


def _missing_clothes_key(summary: dict, db: dict, server_id: str) -> str:
    """Match a bare #component-drawable only if the full texture ID also matches."""
    title = str(summary.get("title") or "").strip()
    if (not server_id.startswith("RU") or summary.get("market_key") or summary.get("image")
            or not _RAW_CLOTHES_TITLE_RE.fullmatch(title)):
        return ""
    component, drawable = title[1:].split("-")
    families = db.get("clothes_families") or {}
    for (prop, comp), category in _COMP_TO_WIKI_TYPE.items():
        if str(comp) != component:
            continue
        for gender in (0, 1):
            family = families.get(f"{gender}:{category}:{drawable}") or {}
            for texture in family.get("textures") or []:
                idx = texture.get("idx")
                if not isinstance(idx, int) or not _safe_img(texture.get("imageUrl")):
                    continue
                key = f"{comp}:{drawable}:{idx}:{gender}:{prop}"
                if market_item_id("clothes", key) == summary.get("id"):
                    return key
    return ""


def _resolve_clothes_entry(
    card_or_detail: dict[str, Any], db: dict[str, Any], raw_key: str = ""
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (texture_match, family_entry) for a clothes card or detail."""
    families = db.get("clothes_families") or {}
    by_title = db.get("clothes_by_title") or {}
    by_base = db.get("clothes_by_base_title") or {}
    summary = card_or_detail.get("summary") if isinstance(card_or_detail.get("summary"), dict) else card_or_detail

    mk = str(raw_key or summary.get("market_key") or card_or_detail.get("market_key") or "").strip()
    comp_hint, drawable_hint, tex_hint, gender_hint, is_prop_hint = _parse_clothes_key(mk)

    # 1. Exact family lookup via (gender, wiki_type, drawable) — 100% deterministic!
    if comp_hint is not None and drawable_hint is not None and gender_hint is not None:
        wtype = _COMP_TO_WIKI_TYPE.get((is_prop_hint or 0, comp_hint))
        if wtype:
            fk = f"{gender_hint}:{wtype}:{drawable_hint}"
            fam = families.get(fk)
            if fam:
                tx = _pick_texture(fam, tex_hint)
                if tx:
                    return tx, fam

    # 2. Exact title lookup
    title = str(summary.get("title") or card_or_detail.get("title") or "").strip()
    nk = _norm(title)
    for table, key in ((by_title, nk), (by_base, _strip_parens(title)), (by_title, _strip_parens(title))):
        if not key:
            continue
        matches = table.get(key) or []
        if not matches:
            continue
        best = None
        if drawable_hint is not None:
            for m in matches:
                if m.get("drawable") == drawable_hint and (gender_hint is None or m.get("gender") == gender_hint):
                    best = m
                    break
        if best is None and gender_hint is not None:
            for m in matches:
                if m.get("gender") == gender_hint:
                    best = m
                    break
        if best is None:
            best = matches[0]
        fam = families.get(best["fam"])
        if fam:
            tx = _pick_texture(fam, best.get("idx")) or best
            return tx, fam

    # 3. Fallback scan by drawable + gender (when wiki type slug differed)
    if drawable_hint is not None and gender_hint is not None:
        prefix = f"{gender_hint}:"
        suffix = f":{drawable_hint}"
        for fk, fam in families.items():
            if fk.startswith(prefix) and fk.endswith(suffix):
                tx = _pick_texture(fam, tex_hint)
                if tx:
                    return tx, fam

    # 4. Last fallback: scan opposite gender with exact type+drawable (unisex items)
    if comp_hint is not None and drawable_hint is not None and gender_hint is not None:
        wtype = _COMP_TO_WIKI_TYPE.get((is_prop_hint or 0, comp_hint))
        if wtype:
            other_gender = 1 - gender_hint
            fam = families.get(f"{other_gender}:{wtype}:{drawable_hint}")
            if fam:
                tx = _pick_texture(fam, tex_hint)
                if tx:
                    return tx, fam

    return None, None


def _resolve_item_entry(
    card_or_detail: dict[str, Any], db: dict[str, Any], raw_key: str = ""
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (official_item, local_item_facts)."""
    by_id = db.get("items_by_id") or {}
    by_title = db.get("items_by_title") or {}
    local_facts = db.get("local_item_facts") or {}
    summary = card_or_detail.get("summary") if isinstance(card_or_detail.get("summary"), dict) else card_or_detail

    gid = str(raw_key or summary.get("market_key") or card_or_detail.get("market_key") or "").strip()
    if not gid:
        for f in (card_or_detail.get("facts") or []):
            if isinstance(f, dict) and f.get("label") in ("ID", "ID предмета"):
                gid = str(f.get("value") or "").strip()
                break

    off = by_id.get(gid) if gid else None
    if off is None:
        title = str(summary.get("title") or card_or_detail.get("title") or "").strip()
        off = by_title.get(_norm(title))
        if off is None and title:
            off = by_title.get(_strip_parens(title))
    loc = local_facts.get(gid) if gid else None
    return off, loc


def _resolve_realty_entry(
    card_or_detail: dict[str, Any], kind: str, db: dict[str, Any], raw_key: str = ""
) -> dict[str, Any] | None:
    realty = db.get("realty_by_key") or {}
    summary = card_or_detail.get("summary") if isinstance(card_or_detail.get("summary"), dict) else card_or_detail
    num = str(raw_key or summary.get("market_key") or card_or_detail.get("market_key") or "").strip()
    if not num:
        title = str(summary.get("title") or card_or_detail.get("title") or "")
        m = _NUM_RE.search(title)
        if m:
            num = m.group(1)
    if not num:
        return None
    return realty.get(f"{kind}:{num}")


def is_vehicle_for_state(card: dict[str, Any]) -> bool:
    db = _load()
    if not db:
        return False
    model = _resolve_vehicle_model(card, db)
    if not model:
        return False
    return bool((db.get("fraction_kits_by_model") or {}).get(model))


def state_vehicle_models_count() -> int:
    db = _load()
    return len(db.get("fraction_kits_by_model") or {})


def enrich_card(card: dict[str, Any], kind: str, *, raw_key: str = "", server_id: str = "") -> dict[str, Any]:
    db = _load()
    if not db or not isinstance(card, dict):
        return card

    if kind == "vehicles":
        model = _resolve_vehicle_model(card, db, raw_key=raw_key)
        if not model:
            return card
        vrec = (db.get("vehicles") or {}).get(model)
        modkits = (db.get("modkits_by_model") or {}).get(model) or []
        fkits = (db.get("fraction_kits_by_model") or {}).get(model) or []
        vinyls = (db.get("vinyls_by_model") or {}).get(model) or []

        if not card.get("image") and vrec and vrec.get("imageUrl"):
            img = _safe_img(vrec["imageUrl"])
            if img:
                card["image"] = img
                card["has_product_image"] = True

        vspecs = card.get("vehicle_specs")
        if not isinstance(vspecs, dict):
            vspecs = {}
            card["vehicle_specs"] = vspecs
        if vrec:
            if not vspecs.get("government_price") and vrec.get("price"):
                vspecs["government_price"] = vrec["price"]
            if not vspecs.get("mc_price") and vrec.get("mcPrice"):
                vspecs["mc_price"] = vrec["mcPrice"]
            if not vspecs.get("scrap_price") and vrec.get("sellPrice"):
                vspecs["scrap_price"] = vrec["sellPrice"]
            if not vspecs.get("speed_ft") and vrec.get("maxSpeedFT"):
                vspecs["speed_ft"] = vrec["maxSpeedFT"]
            if not vspecs.get("speed") and vrec.get("maxSpeed"):
                vspecs["speed"] = vrec["maxSpeed"]
            if not vspecs.get("trunk") and vrec.get("trunkCapacity") is not None:
                vspecs["trunk"] = vrec["trunkCapacity"]
            if not vspecs.get("fuel") and vrec.get("fuelType"):
                vspecs["fuel"] = vrec["fuelType"]
            if vrec.get("fuelCapacity"):
                vspecs["fuel_capacity"] = vrec["fuelCapacity"]
            if vrec.get("hasDriftChip"):
                vspecs["has_drift_chip"] = True
            if vrec.get("hasNitro"):
                vspecs["has_nitro"] = True
            if vrec.get("vehicleClass"):
                vspecs["vehicle_class"] = vrec["vehicleClass"]

        factions = []
        seen_f = set()
        for fk in fkits:
            code = str(fk.get("code") or "").upper()
            if code and code not in seen_f:
                seen_f.add(code)
                factions.append(code)
        factions.sort(key=lambda c: FACTION_ORDER.index(c) if c in FACTION_ORDER else 99)

        card_previews = []
        for mk in modkits:
            img_u = _safe_img(mk.get("imageUrl"))
            if img_u:
                card_previews.append({
                    "name": mk.get("name") or "Обвес",
                    "image": img_u,
                    "kind": "modkit",
                    "price_mc": mk.get("price_mc"),
                })
        for fk in fkits:
            img_u = _safe_img(fk.get("imageUrl"))
            if img_u:
                card_previews.append({
                    "name": fk.get("code") or "Госка",
                    "image": img_u,
                    "kind": "fraction",
                    "price_mc": fk.get("price_mc"),
                })

        card["kits_meta"] = {
            "model": model,
            "stock_image": _safe_img(vrec.get("imageUrl")) if vrec else (card.get("image") or ""),
            "for_state": len(fkits) > 0,
            "state_factions": factions,
            "modkits_count": len(modkits),
            "fraction_kits_count": len(fkits),
            "vinyls_count": len(vinyls),
            "has_drift_chip": bool(vrec.get("hasDriftChip")) if vrec else False,
            "has_nitro": bool(vrec.get("hasNitro")) if vrec else False,
            "is_tradable": vrec.get("isTradable") if vrec else None,
            "previews": card_previews,
        }
        return card

    if kind == "clothes":
        raw_key = raw_key or _missing_clothes_key(card, db, server_id)
        tx, fam = _resolve_clothes_entry(card, db, raw_key=raw_key)
        if tx or fam:
            tx_img = _safe_img((tx or {}).get("imageUrl"))
            if not tx_img and fam:
                for cand in (fam.get("textures") or []):
                    tx_img = _safe_img(cand.get("imageUrl"))
                    if tx_img:
                        break
            if not card.get("image") and tx_img:
                card["image"] = tx_img
                card["has_product_image"] = True
            # Replace raw "#4-82" placeholder titles with official name if available
            cur_title = str(card.get("title") or "").strip()
            if _RAW_CLOTHES_TITLE_RE.match(cur_title) and tx and tx.get("name"):
                card["title"] = str(tx["name"]).strip()

            fam_type = (fam or {}).get("type") or ""
            gender_num = (fam or {}).get("gender")
            drawable_num = (fam or {}).get("drawable")
            comp_k, draw_k, tex_k, gen_k, prop_k = _parse_clothes_key(str(raw_key or card.get("market_key") or ""))
            if comp_k is None and fam_type in _WIKI_TYPE_TO_COMP:
                prop_k, comp_k = _WIKI_TYPE_TO_COMP[fam_type]
            if draw_k is None:
                draw_k = drawable_num
            if gen_k is None:
                gen_k = gender_num
            active_tex = tex_k if tex_k is not None else (tx.get("idx") if tx else None)

            textures = (fam or {}).get("textures") or []
            # Order so the card's own active texture is ALWAYS first (index 0)
            ordered_textures = list(textures)
            if active_tex is not None:
                ordered_textures.sort(key=lambda t: (0 if t.get("idx") == active_tex else 1, t.get("idx", 0)))

            previews = []
            seen_p = set()
            for t in ordered_textures:
                img_u = _safe_img(t.get("imageUrl"))
                if not img_u or img_u in seen_p:
                    continue
                seen_p.add(img_u)
                t_idx = t.get("idx", 0)
                t_nm = str(t.get("name") or f"Цвет #{t_idx}").strip()
                mp = _lookup_clothes_variant_price(server_id, comp_k, draw_k, t_idx, gen_k, prop_k)
                entry_p: dict[str, Any] = {
                    "name": (mp["item_name"] if (mp and mp.get("item_name")) else t_nm),
                    "image": img_u,
                    "state_allowed": t.get("isStateAllowed"),
                    "idx": t_idx,
                }
                if mp:
                    entry_p["min_price"] = mp.get("min_price")
                    entry_p["avg_price"] = mp.get("avg_price")
                    entry_p["max_price"] = mp.get("max_price")
                    entry_p["sold_count"] = mp.get("sold_count")
                previews.append(entry_p)
                if len(previews) >= 10:
                    break

            card["clothes_meta"] = {
                "state_allowed": (tx or {}).get("isStateAllowed"),
                "variants_count": len(textures),
                "price": (fam or {}).get("price"),
                "price_type": (fam or {}).get("priceType") or "",
                "type": fam_type,
                "category_label": _CLOTHES_TYPE_RU.get(fam_type, ""),
                "gender": "Мужская" if gender_num == 0 else ("Женская" if gender_num == 1 else ""),
                "previews": previews,
            }
        return card

    if kind == "items":
        off, loc = _resolve_item_entry(card, db, raw_key=raw_key)
        if off or loc:
            if not card.get("image") and off and off.get("imageUrl"):
                img = _safe_img(off["imageUrl"])
                if img:
                    card["image"] = img
                    card["has_product_image"] = True
            size_str = ""
            if off and off.get("width") and off.get("height"):
                size_str = f"{off['width']} × {off['height']}"
            elif loc and loc.get("size"):
                size_str = loc["size"]
            weight_str = _fmt_weight(off.get("weight")) if (off and off.get("weight")) else ((loc or {}).get("weight_label") or "")
            props = (off or {}).get("properties") or {}
            desc = (off or {}).get("description") or ""
            card["items_meta"] = {
                "type": (off or {}).get("type") or "",
                "type_name": (off or {}).get("typeName") or "",
                "size": size_str,
                "weight_label": weight_str,
                "max_stack": (off or {}).get("maxStack"),
                "usable": bool(props.get("usable")),
                "fast_slot": bool(props.get("fastSlot")),
                "can_seize": bool(props.get("canSeize")),
                "drop_on_death": bool(props.get("dropOnDeath")),
                "short_desc": (desc[:110] + "…") if len(desc) > 112 else desc,
            }
        return card

    if kind in ("houses", "apartments", "warehouses", "offices"):
        rm = _resolve_realty_entry(card, kind, db, raw_key=raw_key)
        if rm:
            card["realty_meta"] = rm
        return card

    return card


def enrich_detail(detail: dict[str, Any], kind: str, *, server_id: str = "") -> dict[str, Any]:
    db = _load()
    if not db or not isinstance(detail, dict):
        return detail

    summary = detail.get("summary") if isinstance(detail.get("summary"), dict) else {}

    # Strip ugly ISO timestamps from facts
    if isinstance(detail.get("facts"), list):
        detail["facts"] = [
            f for f in detail["facts"]
            if not (isinstance(f, dict) and f.get("label") in ("Обновлено", "Prop", "Drawable", "Компонент", "Текстура"))
        ]

    if kind == "vehicles":
        model = _resolve_vehicle_model(detail, db)
        if not model:
            return detail
        vrec = (db.get("vehicles") or {}).get(model)
        raw_modkits = (db.get("modkits_by_model") or {}).get(model) or []
        raw_fkits = (db.get("fraction_kits_by_model") or {}).get(model) or []
        raw_vinyls = (db.get("vinyls_by_model") or {}).get(model) or []

        modkits = []
        for mk in raw_modkits:
            modkits.append({
                "id": mk.get("id"),
                "name": mk.get("name") or "Обвес",
                "image": _safe_img(mk.get("imageUrl")),
                "price_mc": mk.get("price_mc"),
                "sources": mk.get("sources") or [],
                "release": mk.get("release") or "",
            })

        fkits = []
        factions = []
        seen_f = set()
        for fk in raw_fkits:
            code = str(fk.get("code") or "GOV").upper()
            if code not in seen_f:
                seen_f.add(code)
                factions.append(code)
            fkits.append({
                "id": fk.get("id"),
                "code": code,
                "name": fk.get("name") or f"Служебный комплект {code}",
                "image": _safe_img(fk.get("imageUrl")),
                "price_mc": fk.get("price_mc"),
                "install_price": fk.get("install_price"),
            })
        fkits.sort(key=lambda x: FACTION_ORDER.index(x["code"]) if x["code"] in FACTION_ORDER else 99)
        factions.sort(key=lambda c: FACTION_ORDER.index(c) if c in FACTION_ORDER else 99)

        def _card_variant(u: str) -> str:
            u = _safe_img(u)
            if not u:
                return ""
            if u.startswith("/api/marketplace/media?") and "variant=card" not in u:
                return u + "&variant=card"
            return u

        vinyls = []
        seen_v_titles: set[str] = set()
        by_id: dict[Any, dict] = {}
        for vlist in (db.get("vinyls_by_model") or {}).values():
            for vitem in vlist:
                vid = vitem.get("id")
                if vid is not None and vid not in by_id:
                    by_id[vid] = vitem

        rel_obj = detail.get("related_entities")
        rel_vinyls = rel_obj.get("vinyls") if isinstance(rel_obj, dict) and isinstance(rel_obj.get("vinyls"), list) else []
        for rv in rel_vinyls:
            if not isinstance(rv, dict):
                continue
            rt = str(rv.get("title") or "").strip()
            if not rt or _norm(rt) in seen_v_titles:
                continue
            seen_v_titles.add(_norm(rt))
            sid = str(rv.get("source_id") or "").strip()
            matched = by_id.get(rv.get("id"))
            car_imgs = [_card_variant(u) for u in ((matched or {}).get("images") or []) if _card_variant(u)]
            cdn_icon = f"https://cdn.majestic-files.net/public/master/static/img/seasonPass/genDetails/{sid}.png" if sid.isdigit() else ""
            all_imgs = list(car_imgs)
            if cdn_icon and cdn_icon not in all_imgs:
                all_imgs.append(cdn_icon)
            vinyls.append({
                "id": rv.get("id"),
                "title": rt,
                "origin": (matched or {}).get("origin") or "",
                "image": car_imgs[0] if car_imgs else cdn_icon,
                "icon": cdn_icon,
                "images": all_imgs,
                "compatible_count": (matched or {}).get("compatible_count") or 0,
            })

        for vn in raw_vinyls:
            title_v = str(vn.get("title") or "Винил").strip()
            if _norm(title_v) in seen_v_titles:
                continue
            seen_v_titles.add(_norm(title_v))
            car_imgs = [_card_variant(u) for u in (vn.get("images") or []) if _card_variant(u)]
            vinyls.append({
                "id": vn.get("id"),
                "title": title_v,
                "origin": vn.get("origin") or "",
                "image": car_imgs[0] if car_imgs else "",
                "icon": "",
                "images": car_imgs,
                "compatible_count": vn.get("compatible_count") or 0,
            })

        stock_image = ""
        if vrec and vrec.get("imageUrl"):
            stock_image = _safe_img(vrec["imageUrl"])
        if stock_image and not summary.get("image"):
            summary["image"] = stock_image
            summary["has_product_image"] = True
        if stock_image and not detail.get("images"):
            detail["images"] = [{"id": f"official-{model}", "url": stock_image}]

        for_state = len(fkits) > 0
        official_specs = {}
        if vrec:
            official_specs = {
                "brand": vrec.get("brand") or "",
                "game_name": vrec.get("name") or "",
                "irl_name": vrec.get("irlName") or "",
                "vehicle_class": vrec.get("vehicleClass") or "",
                "fuel_type": vrec.get("fuelType") or "",
                "fuel_capacity": vrec.get("fuelCapacity"),
                "trunk_capacity": vrec.get("trunkCapacity"),
                "max_speed": vrec.get("maxSpeed"),
                "max_speed_ft": vrec.get("maxSpeedFT"),
                "acceleration_100": vrec.get("accelerationTo100"),
                "gov_price": vrec.get("price"),
                "mc_price": vrec.get("mcPrice"),
                "scrap_price": vrec.get("sellPrice"),
                "is_tradable": vrec.get("isTradable"),
                "has_drift_chip": bool(vrec.get("hasDriftChip")),
                "has_nitro": bool(vrec.get("hasNitro")),
                "sources": vrec.get("sources") or [],
            }

        detail["enrichment"] = {
            "kind": "vehicles",
            "model": model,
            "stock_image": stock_image or summary.get("image") or "",
            "for_state": for_state,
            "state_factions": factions,
            "state_summary": (
                f"Подходит для госки ({', '.join(factions)}): установка в служебном автосервисе, сирена, мегафон, хранение фракционных предметов."
                if for_state
                else "Не подходит для госки: служебные фракционные обвесы для этой модели не предусмотрены."
            ),
            "modkits": modkits,
            "fraction_kits": fkits,
            "vinyls": vinyls,
            "official_specs": official_specs,
        }
        return detail

    if kind == "clothes":
        raw_key = _missing_clothes_key(summary, db, server_id)
        tx, fam = _resolve_clothes_entry(detail, db, raw_key=raw_key)
        tx_img = _safe_img((tx or {}).get("imageUrl"))
        if not tx_img and fam:
            for cand in (fam.get("textures") or []):
                tx_img = _safe_img(cand.get("imageUrl"))
                if tx_img:
                    break
        if tx_img and not summary.get("image"):
            summary["image"] = tx_img
            summary["has_product_image"] = True
        if tx_img and not detail.get("images"):
            detail["images"] = [{"id": "official-clothes", "url": tx_img}]
        if _RAW_CLOTHES_TITLE_RE.match(str(summary.get("title") or "").strip()) and tx and tx.get("name"):
            summary["title"] = str(tx["name"]).strip()
        if fam:
            fam_type = fam.get("type") or ""
            comp_k, draw_k, tex_k, gen_k, prop_k = _parse_clothes_key(str(raw_key or summary.get("market_key") or ""))
            if comp_k is None and fam_type in _WIKI_TYPE_TO_COMP:
                prop_k, comp_k = _WIKI_TYPE_TO_COMP[fam_type]
            if draw_k is None:
                draw_k = fam.get("drawable")
            if gen_k is None:
                gen_k = fam.get("gender")

            variants = []
            for t in (fam.get("textures") or []):
                t_idx = t.get("idx", 0)
                mp = _lookup_clothes_variant_price(server_id, comp_k, draw_k, t_idx, gen_k, prop_k)
                v_entry: dict[str, Any] = {
                    "idx": t_idx,
                    "name": (mp["item_name"] if (mp and mp.get("item_name")) else (t.get("name") or f"Вариант #{t_idx}")),
                    "image": _safe_img(t.get("imageUrl")),
                    "state_allowed": t.get("isStateAllowed"),
                }
                if mp:
                    v_entry["min_price"] = mp.get("min_price")
                    v_entry["avg_price"] = mp.get("avg_price")
                    v_entry["max_price"] = mp.get("max_price")
                    v_entry["sold_count"] = mp.get("sold_count")
                variants.append(v_entry)
            allowed = tx.get("isStateAllowed") if tx else None
            detail["enrichment"] = {
                "kind": "clothes",
                "state_allowed": allowed,
                "state_summary": (
                    "Разрешена для сотрудников госструктур (ПГО)"
                    if allowed is True
                    else ("Не подходит для формы госструктур" if allowed is False else "")
                ),
                "price": fam.get("price"),
                "price_type": fam.get("priceType") or "",
                "price_description": fam.get("priceDescription") or "",
                "type": fam_type,
                "category_label": _CLOTHES_TYPE_RU.get(fam_type, fam_type),
                "gender": "Мужская" if fam.get("gender") == 0 else "Женская",
                "variants": variants,
                "selected_idx": tx.get("idx", 0) if tx else 0,
            }
        return detail

    if kind == "items":
        off, loc = _resolve_item_entry(detail, db)
        if off or loc:
            if off and off.get("imageUrl") and not summary.get("image"):
                img = _safe_img(off["imageUrl"])
                if img:
                    summary["image"] = img
                    summary["has_product_image"] = True
                    if not detail.get("images"):
                        detail["images"] = [{"id": "official-item", "url": img}]
            size_str = ""
            if off and off.get("width") and off.get("height"):
                size_str = f"{off['width']} × {off['height']}"
            elif loc and loc.get("size"):
                size_str = loc["size"]
            weight_str = _fmt_weight(off.get("weight")) if (off and off.get("weight")) else ((loc or {}).get("weight_label") or "")

            stats_list = []
            for sk, sv in ((off or {}).get("stats") or {}).items():
                if sv is not None and sv != 0:
                    lbl = _ITEM_STAT_RU.get(sk, sk)
                    val_str = f"+{sv}" if isinstance(sv, (int, float)) and sv > 0 else str(sv)
                    stats_list.append({"label": lbl, "value": val_str})

            props_raw = (off or {}).get("properties") or {}
            props_list = []
            for pk, plbl, ptone in _ITEM_PROP_RU:
                if props_raw.get(pk) is True:
                    props_list.append({"label": plbl, "tone": ptone})

            detail["enrichment"] = {
                "kind": "items",
                "game_id": (off or {}).get("gameId"),
                "type": (off or {}).get("type") or "",
                "type_name": (off or {}).get("typeName") or "",
                "description": (off or {}).get("description") or "",
                "size": size_str,
                "weight_label": weight_str,
                "max_stack": (off or {}).get("maxStack"),
                "strength_level": (off or {}).get("strengthLevel") or "",
                "stats": stats_list,
                "buffs": (off or {}).get("buffs") or [],
                "properties": props_list,
                "sources": _clean_sources((off or {}).get("sources") or []),
                "has_marketplace": (off or {}).get("hasMarketplace"),
            }
        return detail

    if kind in ("houses", "apartments", "warehouses", "offices"):
        rm = _resolve_realty_entry(detail, kind, db)
        if rm:
            detail["enrichment"] = {
                "kind": kind,
                "realty_meta": rm,
            }
        return detail

    return detail

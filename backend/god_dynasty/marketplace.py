from __future__ import annotations

from .community_settings import MARKET_ORIGIN, MARKET_HOST, PUBLIC_ORIGIN

import asyncio
import json
import math
import re
import time
from collections import OrderedDict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from io import BytesIO
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar
from PIL import Image

from . import marketplace_archive as _archive
from . import marketplace_enrichment as _enrich


# The marketplace needs a compatible read-only feed configured by its operator.
MIKI_ORIGIN = MARKET_ORIGIN
MAP_TILE_ORIGIN = MARKET_ORIGIN
MAJESTIC_KINDS = frozenset({"vehicles", "items", "houses", "apartments", "warehouses", "offices", "clothes"})
RUSSIA_ONLINE_KINDS = frozenset({"vehicles", "items", "clothes"})
MARKET_SERVER = re.compile(r"RU(?:[1-9]|1[0-9])|RO[1-3]")
MARKET_ITEM_ID = re.compile(r"market-([a-z]+)-[0-9a-f]{20}")
REFERENCE_ITEM_ID = re.compile(r"[1-9][0-9]{0,15}")
CLOTHING_ITEM_ID = re.compile(r"clothing-(0|[1-9][0-9]{0,6})-([01])-(0|[1-9][0-9]{0,2})(?:-([a-z][a-z0-9_]{0,31}))?")
REFERENCE_SECTIONS = frozenset({
    "transport", "tuning", "items", "clothes", "cases", "realty_homes_apartments", "realty_offices_warehouses",
    "realty_businesses", "realty_atms", "realty_yacht",
})
MARKET_SORTS = frozenset({
    "sold_desc", "count_desc", "min_asc", "min_desc", "avg_asc", "avg_desc", "liquidity_desc", "spread_desc",
    "name", "speed_ft_desc", "seats_desc", "trunk_desc", "tuning_desc",
})
REFERENCE_SORTS = frozenset({"section", "price_asc", "price_desc", "speed_desc", "tuning_desc", "seats_desc", "trunk_desc", "rarity", "title"})
SHARED_FILTERS = frozenset({
    "price_min", "price_max", "priced_only", "type", "fuel", "origin", "gender", "speed_ft_min", "seats_min", "trunk_min",
})
MARKET_FILTERS = SHARED_FILTERS | {
    "sold_min", "sold_max", "count_min", "count_max", "only_sold", "hide_outliers", "segment", "signal", "component",
    "drawable", "texture", "is_prop", "clothes_cat", "number",
}
REFERENCE_FILTERS = SHARED_FILTERS | {
    "brand", "tuning_view", "element", "compatibility", "speed_min", "category", "rarity", "available", "garage", "has_map",
}
COMMON_FIELDS = frozenset({"ok", "project_id", "project", "server_id", "snapshot", "data_source", "catalog_cache"})
CATALOG_FIELDS = COMMON_FIELDS | {
    "kind", "view", "items", "catalog_total", "section_counts", "pagination", "total", "market_index",
    "servers", "server", "market_kinds", "facets", "active_facets", "market_snapshot", "market_summary",
    "market_period", "quality",
    "current_source", "reference_source", "coverage", "filters", "source_section_unavailable",
}
SERVERS_FIELDS = COMMON_FIELDS | {
    "meta_ok", "cached", "checked_at", "data_updated_at", "data_age_seconds", "data_delayed", "source",
    "default_server_id", "selected_server_id", "selected_server", "servers", "projects", "project_totals", "totals",
}
DETAIL_FIELDS = frozenset({
    "summary", "reference_source", "official_reference", "images", "specs", "facts", "description", "tuning", "paint",
    "market_stats", "case_rewards", "case_overview", "tuning_guide", "realty", "yacht", "map", "live_market",
    "server_market", "related_entities", "stats", "price_history", "history",
    "id", "project_id", "model", "route_enabled", "route_state", "media_urls_enabled", "media_urls_state", "title",
    "clothing_variants", "case_model", "current_source_reference", "typed_reference_fields", "numeric_capabilities",
})
ITEM_FIELDS = frozenset({
    "id", "catalog_id", "seo_url", "detail_available", "section", "section_title", "title", "description", "image",
    "image_count", "has_product_image", "badge", "price_caption", "project_id", "project_name", "media_source",
    "images_preview", "stats", "price", "live_market", "compare", "vehicle_specs", "market_metrics", "reference_only",
    "reference_scope", "catalog_price", "market_key", "market_label",
    "url", "vehicle", "typed_reference_fields", "numeric_capabilities", "current_source_brief", "card_variants", "map",
    "case_reference", "canonical_path_state", "media_state", "declared_image_count", "runtime_imported", "route_enabled",
})
SUGGEST_FIELDS = frozenset({
    "id", "value", "title", "label", "image", "kind", "section", "url", "source", "summary", "hint", "category", "price",
    "freshness", "current_source_brief", "project_id", "reference_only", "route_enabled", "media_urls_enabled", "seo_url",
    "route_state", "canonical_path_state", "media_urls_state",
})
PRIVATE_FIELDS = frozenset({
    "watch", "watchlist", "user_id", "userId", "discord_user_id", "discord_id", "email", "token", "api_key", "cookie",
    "session", "sid", "owner_media_native_id",
})
URL_FIELDS = frozenset({
    "image", "image_url", "logo_url", "project_logo_url", "url", "source_url", "seo_url", "src", "thumbnail", "thumbnail_url",
    "preview_url", "icon", "icon_url", "background_image", "warning_image", "warning_icon", "battlepass_image",
    "allowed_icon", "forbidden_icon",
})
PUBLIC_HOSTS = frozenset({MARKET_HOST, "majestic-rp.ru", "wiki.majestic-rp.ru", "files.fletcher-wiki.com", "fletcher-wiki.com"})
MEDIA_PATH = re.compile(
    r"/(?:api/majestic/media/[a-f0-9]{20,64}|api/majestic/official-media/[a-z0-9_-]{1,40}/[a-zA-Z0-9_.~-]{1,180}"
    r"|api/majestic/owner-media/[a-f0-9]{64}"
    r"|static/majestic/(?:[a-zA-Z0-9_-]+/){0,5}[a-zA-Z0-9_-]+\.(?:svg|webp|png|avif|jpe?g|gif)|static/majestic-coin\.svg)"
)
MEDIA_VERSION = re.compile(r"[a-zA-Z0-9_.-]{1,40}")
MAP_TILE_PATH = re.compile(r"/api/map/tiles/vector/[0-8]/(0|[1-9][0-9]{0,2})/(0|[1-9][0-9]{0,2})\.png")
CARD_MEDIA_PREFIXES = ("/api/majestic/media/", "/api/majestic/official-media/")
MEDIA_TYPES = frozenset({"image/svg+xml", "image/png", "image/webp", "image/avif", "image/jpeg", "image/gif"})
MAX_RESPONSE_BYTES = 1_250_000
STALE_READ_SECONDS = 600
WARM_READ_WAIT_SECONDS = 0.3
MAX_MEDIA_BYTES = 12_000_000
MEDIA_CACHE_BYTES = 96 * 1024 * 1024
MEDIA_CACHE_ENTRIES = 1200
MEDIA_FRESH_SECONDS = 6 * 60 * 60
MEDIA_STALE_SECONDS = 7 * 24 * 60 * 60
MEDIA_FETCH_CONCURRENCY = 16
MEDIA_MAX_PENDING = 128
MEDIA_UPSTREAM_MINUTE_LIMIT = 1200
MEDIA_RETRY_LIMIT = 300
MEDIA_RETRY_DEFAULT = 30
MOSCOW = ZoneInfo("Europe/Moscow")
MARKET_DATE_LABEL = re.compile(r"(\d{2})\.(\d{2}) (\d{2}):(\d{2})")


class MarketplaceUnavailable(RuntimeError):
    pass


class MarketplaceMediaUnavailable(MarketplaceUnavailable):
    def __init__(self, retry_after: int = 10) -> None:
        super().__init__("Источник изображений Marketplace временно недоступен.")
        self.retry_after = retry_after


class _MediaRateLimited(MarketplaceMediaUnavailable):
    pass


class MarketplaceNotFound(LookupError):
    pass


class MarketplaceBadQuery(ValueError):
    def __init__(self, message: str, *, unsupported_keys: tuple[str, ...] = (), status: int = 400) -> None:
        super().__init__(message)
        self.status = status
        self.unsupported_keys = unsupported_keys


@dataclass(frozen=True, slots=True)
class _Snapshot:
    data: dict
    retrieved_at: str
    retrieved_monotonic: float

    def usable_during_refresh(self, now: float) -> bool:
        return (now - self.retrieved_monotonic < STALE_READ_SECONDS
                and self.data.get("source_section_unavailable") is not True)


@dataclass(frozen=True, slots=True)
class MarketplaceMedia:
    body: bytes
    content_type: str


@dataclass(frozen=True, slots=True)
class _MediaSnapshot:
    image: MarketplaceMedia
    received_at: float


def _media_retry_delay(value: str | None) -> int:
    if not value:
        return MEDIA_RETRY_DEFAULT
    try:
        seconds = int(value)
    except ValueError:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=UTC)
            seconds = math.ceil((target - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return MEDIA_RETRY_DEFAULT
    return min(MEDIA_RETRY_LIMIT, max(1, seconds))


def _query_server(query: Mapping[str, str]) -> str:
    project = str(query.get("project") or "").strip().lower()
    if project not in {"", "majestic", "russiaonline"}:
        raise MarketplaceBadQuery("Выберите проект Majestic RP или Россия Онлайн.")
    server = str(query.get("server_id") or ("RO1" if project == "russiaonline" else "RU15")).strip().upper()
    if not MARKET_SERVER.fullmatch(server):
        raise MarketplaceBadQuery("Выберите сервер Majestic RP или Россия Онлайн.")
    if project and project != _project_for_server(server):
        raise MarketplaceBadQuery("Сервер не относится к выбранному проекту.")
    return server


def _project_for_server(server: str) -> str:
    return "russiaonline" if server.startswith("RO") else "majestic"


def _query_view(query: Mapping[str, str]) -> str:
    view = str(query.get("view") or "market").strip().lower()
    if view not in {"market", "catalog"}:
        raise MarketplaceBadQuery("Выберите рынок или справочник.")
    return view


def _query_section(query: Mapping[str, str]) -> str:
    selected = str(query.get("section") or "").strip().lower()
    if selected and selected not in REFERENCE_SECTIONS:
        raise MarketplaceBadQuery("Выберите раздел справочника.")
    return selected


def _clothing_id(value: str) -> re.Match[str] | None:
    selected = CLOTHING_ITEM_ID.fullmatch(value)
    return selected if selected is not None and int(selected[3]) < 256 else None


def is_reference_item_id(item_id: str) -> bool:
    return bool((REFERENCE_ITEM_ID.fullmatch(item_id) and int(item_id) <= 2**53 - 1) or _clothing_id(item_id))


def _query_kind(query: Mapping[str, str], server: str, *, default: str = "vehicles") -> str:
    kind = str(query.get("kind") or default).strip().lower()
    allowed = RUSSIA_ONLINE_KINDS if server.startswith("RO") else MAJESTIC_KINDS
    if kind and kind not in allowed:
        raise MarketplaceBadQuery("Эта категория недоступна на выбранном сервере.")
    return kind


def _supported_media_path(path: str) -> bool:
    tile = MAP_TILE_PATH.fullmatch(path)
    return bool(MEDIA_PATH.fullmatch(path) or (tile and max(int(tile[1]), int(tile[2])) <= 512))


def _media_origin(path: str) -> str:
    return MAP_TILE_ORIGIN if path.startswith("/api/map/tiles/") or path in _archive.SOURCES else MIKI_ORIGIN


def _restore_photos(card: dict, server: str, kind: str, detail: dict | None = None) -> None:
    """Fill only empty Majestic slots, by stable item identity, never by display name."""
    item_id = str(card.get("id") or "")
    if (not server.startswith("RU") or not item_id.startswith(f"market-{kind}-")
            or card.get("image") or card.get("images_preview") or (detail and detail.get("images"))):
        return
    paths = _archive.PHOTOS.get(item_id)
    if not paths:
        return
    urls = ["/api/marketplace/media?" + urlencode({"path": path}) for path in paths]
    card.update(image=urls[0], images_preview=urls[:4], image_count=len(urls),
                has_product_image=True, media_source="archive")
    if detail is not None:
        detail["images"] = [{"id": f"{item_id}-{i}", "url": url} for i, url in enumerate(urls)]


def _archive_photo(body: bytes) -> MarketplaceMedia:
    # Some JPEGs are served as application/octet-stream. Only return a decoded,
    # bounded single-frame raster and derive its MIME from the actual format.
    formats = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
    try:
        with Image.open(BytesIO(body), formats=tuple(formats)) as image:
            if image.width * image.height > 16_000_000 or getattr(image, "is_animated", False):
                raise ValueError("Unsupported archive dimensions or frame count")
            image.load()
            return MarketplaceMedia(body, formats[image.format])
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise MarketplaceUnavailable("Некорректная фотография Marketplace.") from exc


def _public_url(value: str) -> str:
    if not value or len(value) > 1000 or "\\" in value or any(ord(ch) < 32 for ch in value):
        return ""
    try:
        parsed = urlsplit(value)
        public_miki_path = (
            _supported_media_path(parsed.path) or parsed.path == "/majestic"
            or parsed.path.startswith("/majestic/")
        )
        if not parsed.netloc and not parsed.scheme and public_miki_path:
            return MIKI_ORIGIN + value
        if (parsed.scheme == "https" and parsed.hostname in PUBLIC_HOSTS and not parsed.username
                and not parsed.password and parsed.port in (None, 443)
                and (parsed.hostname != MARKET_HOST or public_miki_path)):
            return value
    except ValueError:
        pass
    return ""


_MAJESTIC_VEHICLE_PHOTO = re.compile(
    r"https://cdn-world\.majestic-files\.net/public/master/static/img/vehicles/[a-z0-9]{1,80}\.png"
)


def _media_url(value: str) -> str:
    if _MAJESTIC_VEHICLE_PHOTO.fullmatch(value):
        return value
    url = _public_url(value)
    if not url:
        return ""
    parsed = urlsplit(url)
    if parsed.hostname != MARKET_HOST or not _supported_media_path(parsed.path):
        return url
    params = {"path": parsed.path}
    source_query = parse_qs(parsed.query)
    version = source_query.get("v", [""])[0]
    if MEDIA_VERSION.fullmatch(version):
        params["v"] = version
    if parsed.path.startswith(CARD_MEDIA_PREFIXES) and source_query.get("variant") == ["card"]:
        params["variant"] = "card"
    return "/api/marketplace/media?" + urlencode(params)


def _public_value(value, *, key: str = ""):
    if isinstance(value, dict):
        return {
            name: _public_value(nested, key=name) for name, nested in value.items()
            if not name.startswith("_") and name not in PRIVATE_FIELDS
        }
    if isinstance(value, list):
        item_key = "image" if key in {"images", "images_preview", "gallery"} else ""
        return [_public_value(item, key=item_key) for item in value]
    if isinstance(value, str) and key in URL_FIELDS:
        return _media_url(value)
    return value


def _fields(value, allowed: frozenset[str]) -> dict:
    if not isinstance(value, dict):
        return {}
    fields = {name: _public_value(item, key=name) for name, item in value.items() if name in allowed}
    servers = fields.get("servers")
    if isinstance(servers, list):
        fields["servers"] = [
            server for server in servers
            if isinstance(server, dict) and MARKET_SERVER.fullmatch(str(server.get("id") or "").strip().upper())
        ]
    return fields


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _market_source_time(value, label, now: datetime) -> tuple[datetime | None, bool]:
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            timestamp = None
        if timestamp is not None and timestamp.tzinfo is not None:
            return timestamp.astimezone(UTC), False
    match = MARKET_DATE_LABEL.fullmatch(label) if isinstance(label, str) else None
    if match is None:
        return None, False
    day, month, hour, minute = (int(part) for part in match.groups())
    moscow_year = now.astimezone(MOSCOW).year
    for year in (moscow_year, moscow_year - 1):
        try:
            candidate = datetime(year, month, day, hour, minute, tzinfo=MOSCOW)
        except ValueError:
            continue
        if candidate <= now + timedelta(minutes=5):
            return candidate.astimezone(UTC), True
    return None, False


def _validate_response(path: str, params: dict[str, str], data: dict, *, item_lookup: bool) -> None:
    server = params["server_id"]
    expected_project = _project_for_server(server)
    if item_lookup:
        item_id = path.rsplit("/", 1)[-1]
        summary = _object(_object(data.get("item")).get("summary"))
        returned_id = str(summary.get("id") or "")
        requested_clothing = _clothing_id(item_id)
        returned_clothing = _clothing_id(returned_id)
        valid_variant = (
            requested_clothing is not None and requested_clothing[4] is None and returned_clothing is not None
            and requested_clothing.groups()[:3] == returned_clothing.groups()[:3]
        )
        valid = data.get("server_id") == server and (returned_id == item_id or valid_variant)
    elif path == "/api/majestic/servers":
        valid = data.get("selected_server_id") == server and isinstance(data.get("servers"), list)
    elif path == "/api/majestic/catalog/suggest":
        valid = data.get("project_id") == expected_project and isinstance(data.get("items"), list)
    else:
        valid = (data.get("server_id") == server and data.get("view", "market") == params["view"]
                 and (params["view"] == "catalog" or data.get("kind") == params["kind"])
                 and isinstance(data.get("items"), list) and isinstance(data.get("pagination"), dict))
    if not valid or data.get("project_id", expected_project) != expected_project:
        raise MarketplaceUnavailable("Источник Marketplace вернул неполные данные для выбранного сервера.")


class MarketplaceService:
    """Read-only connector for the legacy Majestic / Russia Online market."""

    def __init__(self, session: ClientSession | None = None) -> None:
        if session is not None and not isinstance(session.cookie_jar, DummyCookieJar):
            raise ValueError("Marketplace requires a dedicated cookie-free HTTP session")
        self._session = session
        self._cache: OrderedDict[tuple, _Snapshot] = OrderedDict()
        self._retry_at: dict[tuple, float] = {}
        self._inflight: dict[tuple, asyncio.Task[_Snapshot]] = {}
        self._parallel_reads = asyncio.Semaphore(6)
        self._parallel_media = asyncio.Semaphore(MEDIA_FETCH_CONCURRENCY)
        self._archive_decodes = asyncio.Semaphore(2)
        self._media_cache: OrderedDict[tuple[str, str, str], _MediaSnapshot] = OrderedDict()
        self._media_cache_size = 0
        self._media_inflight: dict[tuple[str, str, str], asyncio.Task[MarketplaceMedia]] = {}
        self._media_failures: OrderedDict[tuple[str, str, str], tuple[float, bool]] = OrderedDict()
        self._media_throttled_until: dict[str, float] = {}
        self._media_admissions: dict[str, deque[float]] = {
            kind: deque() for kind in ("media", "official-media", "owner-media", "map")
        }

    async def close(self) -> None:
        pending = (*self._inflight.values(), *self._media_inflight.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._inflight.clear()
        self._media_inflight.clear()

    async def catalog(self, query: Mapping[str, str]) -> dict:
        server = _query_server(query)
        view = _query_view(query)
        if view == "market":
            selection = {"kind": _query_kind(query, server)}
            sorts, default_sort = MARKET_SORTS, "sold_desc"
        else:
            selection = {"section": _query_section(query)}
            sorts, default_sort = REFERENCE_SORTS, "section"
        filters = MARKET_FILTERS if view == "market" else REFERENCE_FILTERS
        for_state = str(query.get("for_state") or "").strip().lower()
        if for_state not in {"", "yes", "no"}:
            raise MarketplaceBadQuery("Некорректный фильтр для госки.")
        sort = str(query.get("sort") or default_sort).strip().lower()
        if sort not in sorts:
            raise MarketplaceBadQuery("Выберите доступную сортировку для этого режима.")
        try:
            page = int(query.get("page") or "1")
            per_page = int(query.get("per_page") or "24")
            if not 1 <= page <= 2500 or not 1 <= per_page <= 96:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise MarketplaceBadQuery("Недопустимый номер страницы или размер выдачи.") from exc
        params = {
            "server_id": server, "view": view, **selection, "page": str(page),
            "per_page": str(per_page), "sort": sort, "q": str(query.get("q") or "").strip()[:160],
        }
        for name in filters:
            value = str(query.get(name) or "").strip()[:300]
            if value:
                params[name] = value

        # Server-side state-faction filtering for vehicles & clothes (PGO)
        if view == "market" and selection.get("kind") in {"vehicles", "clothes"} and for_state in {"yes", "no"}:
            kind_scan = selection["kind"]
            base_params = dict(params)
            base_params["per_page"] = "96"
            matched_items: list[dict] = []
            first_snap: _Snapshot | None = None
            any_stale = False
            max_scan_pages = (8 if for_state == "yes" else 3) if kind_scan == "vehicles" else 6
            want = for_state == "yes"
            for scan_p in range(1, max_scan_pages + 1):
                base_params["page"] = str(scan_p)
                snap, st = await self._read("/api/majestic/catalog", base_params, ttl=90)
                if first_snap is None:
                    first_snap = snap
                any_stale = any_stale or st
                raw_batch = snap.data.get("items") or []
                for raw_item in raw_batch:
                    raw_key = str(_object(_object(raw_item.get("live_market")).get("watch")).get("key") or "")
                    card = _enrich.enrich_card(_fields(raw_item, ITEM_FIELDS), kind_scan, raw_key=raw_key, server_id=server)
                    _restore_photos(card, server, kind_scan)
                    if kind_scan == "vehicles":
                        ok_state = bool(_object(card.get("kits_meta")).get("for_state")) == want
                    else:
                        ok_state = _object(card.get("clothes_meta")).get("state_allowed") is want
                    if ok_state:
                        matched_items.append(card)
                if len(raw_batch) < 96:
                    break
            assert first_snap is not None
            total_matched = len(matched_items)
            pages_cnt = max(1, (total_matched + per_page - 1) // per_page)
            start = (page - 1) * per_page
            data = _fields(first_snap.data, CATALOG_FIELDS - {"items"})
            data["items"] = matched_items[start:start + per_page]
            data["total"] = total_matched
            data["pagination"] = {"page": page, "per_page": per_page, "pages": pages_cnt, "total": total_matched}
            data["state_filter"] = for_state
            if kind_scan == "vehicles":
                data["state_vehicles_total"] = _enrich.state_vehicle_models_count()
            return self._with_metadata(data, first_snap, any_stale)

        snapshot, stale = await self._read("/api/majestic/catalog", params, ttl=35 if view == "market" else 120)
        data = _fields(snapshot.data, CATALOG_FIELDS - {"items"})
        kind_for_enrich = selection.get("kind") if view == "market" else ""
        enriched_cards = []
        for raw_item in snapshot.data["items"]:
            raw_key = str(_object(_object(raw_item.get("live_market")).get("watch")).get("key") or "")
            card = _enrich.enrich_card(_fields(raw_item, ITEM_FIELDS), kind_for_enrich or "", raw_key=raw_key, server_id=server)
            _restore_photos(card, server, kind_for_enrich)
            enriched_cards.append(card)
        data["items"] = enriched_cards
        if kind_for_enrich == "vehicles":
            data["state_vehicles_total"] = _enrich.state_vehicle_models_count()
        return self._with_metadata(data, snapshot, stale)

    async def servers(self, query: Mapping[str, str]) -> dict:
        server = _query_server(query)
        snapshot, stale = await self._read("/api/majestic/servers", {"server_id": server}, ttl=20)
        data = _fields(snapshot.data, SERVERS_FIELDS)
        return self._with_metadata(data, snapshot, stale)

    async def suggest(self, query: Mapping[str, str]) -> dict:
        server = _query_server(query)
        view = _query_view(query)
        kind = _query_kind(query, server, default="") if view == "market" else ""
        section = _query_section(query) if view == "catalog" else ""
        search = str(query.get("q") or "").strip()[:80]
        if not search:
            return {"ok": True, "items": []}
        # Upstream filters category by a legacy query link. Its current SEO
        # links omit that query, so use the returned stable market item IDs.
        params = {"server_id": server, "q": search, "view": view}
        if section:
            params["section"] = section
        snapshot, stale = await self._read("/api/majestic/catalog/suggest", params, ttl=25 if view == "market" else 60)
        data = _fields(snapshot.data, COMMON_FIELDS)
        suggestions = []
        for row in snapshot.data["items"]:
            item_id = str(_object(row).get("id") or "")
            match = MARKET_ITEM_ID.fullmatch(item_id)
            valid = is_reference_item_id(item_id) if view == "catalog" else match is not None and (not kind or match.group(1) == kind)
            if valid:
                suggestion = _fields(row, SUGGEST_FIELDS)
                if view == "market" and match:
                    _restore_photos(suggestion, server, match.group(1))
                suggestions.append(suggestion)
        data["items"] = suggestions
        return self._with_metadata(data, snapshot, stale)

    async def item(self, item_id: str, query: Mapping[str, str]) -> dict:
        server = _query_server(query)
        view = _query_view(query)
        if view == "market":
            match = MARKET_ITEM_ID.fullmatch(item_id)
            if match is None:
                raise MarketplaceNotFound("Карточка Marketplace не найдена.")
            _query_kind({"kind": match.group(1)}, server)
        elif not is_reference_item_id(item_id) or (server.startswith("RO") and _clothing_id(item_id) is not None):
            raise MarketplaceNotFound("Карточка Marketplace не найдена.")
        params = {"server_id": server, "view": view}
        snapshot, stale = await self._read(
            f"/api/majestic/catalog/{item_id}", params, ttl=45 if view == "market" else 120, item_lookup=True,
        )
        data = _fields(snapshot.data, COMMON_FIELDS | {"servers", "server", "reference_source", "current_source"})
        data["view"] = view
        source_item = snapshot.data["item"]
        details = _fields(source_item, DETAIL_FIELDS - {"summary"})
        details["summary"] = _fields(source_item["summary"], ITEM_FIELDS)
        m_id = MARKET_ITEM_ID.fullmatch(item_id)
        detail_kind = m_id.group(1) if m_id else (
            "clothes" if _clothing_id(item_id) is not None else str(details["summary"].get("section") or "").replace("market_", "")
        )
        details = _enrich.enrich_detail(details, detail_kind, server_id=server)
        if view == "market":
            _restore_photos(details["summary"], server, detail_kind, details)
        data["item"] = details
        return self._with_metadata(data, snapshot, stale)

    async def media(self, path: str, version: str = "", variant: str = "") -> MarketplaceMedia:
        """Return a public image from fixed origins and an allow-list of paths."""
        if ((not _supported_media_path(path) and path not in _archive.SOURCES)
                or (path in _archive.SOURCES and version)
                or any(part in {".", ".."} for part in path.split("/"))
                or (version and not MEDIA_VERSION.fullmatch(version))
                or (variant and (variant != "card" or not path.startswith(CARD_MEDIA_PREFIXES)))):
            raise MarketplaceNotFound("Изображение Marketplace не найдено.")
        key = (path, version, variant)
        now = time.monotonic()
        retry_at = self._media_throttled_until.get(_media_origin(path), 0)
        cached = self._media_cache.get(key)
        if cached is not None:
            if now - cached.received_at >= MEDIA_STALE_SECONDS:
                self._discard_media(key)
                cached = None
            else:
                self._media_cache.move_to_end(key)
                if now - cached.received_at < MEDIA_FRESH_SECONDS:
                    return cached.image
        failure = self._media_failures.get(key)
        if failure is not None:
            deadline, missing = failure
            if now < deadline:
                if missing:
                    raise MarketplaceNotFound("Изображение Marketplace не найдено.")
                if cached is not None:
                    return cached.image
                raise MarketplaceMediaUnavailable(math.ceil(deadline - now))
            self._media_failures.pop(key, None)
        if now < retry_at:
            if cached is not None:
                return cached.image
            raise MarketplaceMediaUnavailable(math.ceil(retry_at - now))
        pending = self._media_inflight.get(key)
        if pending is None:
            if len(self._media_inflight) >= MEDIA_MAX_PENDING:
                if cached is not None:
                    return cached.image
                raise MarketplaceMediaUnavailable()
            pending = asyncio.create_task(self._refresh_media(key))
            pending.add_done_callback(self._observe_refresh)
            self._media_inflight[key] = pending
        try:
            return await asyncio.shield(pending)
        except MarketplaceUnavailable:
            if cached is not None and time.monotonic() - cached.received_at < MEDIA_STALE_SECONDS:
                return cached.image
            raise

    def _discard_media(self, key: tuple[str, str, str]) -> None:
        previous = self._media_cache.pop(key, None)
        if previous is not None:
            self._media_cache_size -= len(previous.image.body)

    def _remember_media_failure(self, key: tuple[str, str, str], *, missing: bool) -> None:
        self._media_failures[key] = (time.monotonic() + (60 if missing else 8), missing)
        self._media_failures.move_to_end(key)
        if len(self._media_failures) > MEDIA_CACHE_ENTRIES:
            self._media_failures.popitem(last=False)

    def _reserve_media_request(self, path: str) -> None:
        if path.startswith("/api/map/tiles/") or path in _archive.SOURCES:
            admitted = self._media_admissions["map"]
        elif path.startswith("/api/majestic/"):
            admitted = self._media_admissions[path.split("/", 4)[3]]
        else:
            return  # The source serves static logos outside the media rate bucket.
        now = time.monotonic()
        while admitted and admitted[0] <= now - 60:
            admitted.popleft()
        if len(admitted) >= MEDIA_UPSTREAM_MINUTE_LIMIT:
            raise MarketplaceMediaUnavailable(math.ceil(admitted[0] + 60 - now))
        admitted.append(now)

    async def _refresh_media(self, key: tuple[str, str, str]) -> MarketplaceMedia:
        origin = _media_origin(key[0])
        try:
            async with asyncio.timeout(9), self._parallel_media:
                # Pending keys may have waited for a request that just hit the shared limit.
                remaining = self._media_throttled_until.get(origin, 0) - time.monotonic()
                if remaining > 0:
                    raise MarketplaceMediaUnavailable(math.ceil(remaining))
                self._reserve_media_request(key[0])
                try:
                    if self._session is not None:
                        image = await self._fetch_media(self._session, *key)
                    else:
                        async with ClientSession(cookie_jar=DummyCookieJar(), trust_env=False) as session:
                            image = await self._fetch_media(session, *key)
                except _MediaRateLimited as exc:
                    self._media_throttled_until[origin] = max(
                        self._media_throttled_until.get(origin, 0), time.monotonic() + exc.retry_after,
                    )
                    raise
            self._discard_media(key)
            size = len(image.body)
            if size <= MEDIA_CACHE_BYTES:
                while self._media_cache and (
                    self._media_cache_size + size > MEDIA_CACHE_BYTES or len(self._media_cache) >= MEDIA_CACHE_ENTRIES
                ):
                    self._discard_media(next(iter(self._media_cache)))
                self._media_cache[key] = _MediaSnapshot(image, time.monotonic())
                self._media_cache_size += size
            return image
        except MarketplaceNotFound:
            self._discard_media(key)
            self._remember_media_failure(key, missing=True)
            raise
        except MarketplaceMediaUnavailable:
            raise
        except (MarketplaceUnavailable, ClientError, TimeoutError) as exc:
            self._remember_media_failure(key, missing=False)
            raise MarketplaceMediaUnavailable() from exc
        finally:
            self._media_inflight.pop(key, None)

    async def _fetch_media(self, session: ClientSession, path: str, version: str, variant: str) -> MarketplaceMedia:
        params = {key: value for key, value in (("v", version), ("variant", variant)) if value}
        origin = _media_origin(path)
        archive_path = _archive.SOURCES.get(path)
        headers = {"Accept": "image/*", "User-Agent": "GOD Dynasty Marketplace"}
        if not MARKET_ORIGIN:
            raise MarketplaceUnavailable("Укажите источник маркета.")
        if archive_path:
            path = archive_path
        elif path.startswith("/api/map/tiles/"):
            path = "/map/vector/" + path.removeprefix("/api/map/tiles/vector/")
        async with session.get(
            origin + path, params=params, allow_redirects=False,
            headers=headers,
            timeout=ClientTimeout(total=8, connect=3),
        ) as response:
            if response.status == 429:
                raise _MediaRateLimited(_media_retry_delay(response.headers.get("Retry-After")))
            if response.status == 404:
                raise MarketplaceNotFound("Изображение Marketplace не найдено.")
            if archive_path and response.status == 200 and response.content_type in {
                "application/octet-stream", "image/jpeg", "image/png", "image/webp",
            }:
                body = await MarketplaceService._bounded_body(response, MAX_MEDIA_BYTES)
                async with self._archive_decodes:
                    return await asyncio.to_thread(_archive_photo, bytes(body))
            if archive_path or response.status != 200 or response.content_type not in MEDIA_TYPES:
                raise MarketplaceUnavailable("Источник изображений Marketplace временно недоступен.")
            body = await MarketplaceService._bounded_body(response, MAX_MEDIA_BYTES)
            if not body:
                raise MarketplaceUnavailable("Источник вернул пустое изображение Marketplace.")
            return MarketplaceMedia(bytes(body), response.content_type)

    @staticmethod
    def _with_metadata(data: dict, snapshot: _Snapshot, stale: bool) -> dict:
        cache = _object(data.get("catalog_cache"))
        period = _object(data.get("market_period"))
        item = _object(data.get("item"))
        live = _object(item.get("live_market"))
        source_label = period.get("last_updated_label") or cache.get("source_updated_label") or live.get("lastUpdatedLabel")
        source_status = str(cache.get("status") or "").strip().lower()
        now = datetime.now(UTC)
        source_updated, estimated = _market_source_time(data.get("data_updated_at") or live.get("lastUpdated"), source_label, now)
        source_delayed = bool(data.get("data_delayed") or _object(data.get("quality")).get("data_delayed"))
        is_stale = stale or source_delayed or source_status in {"stale", "degraded"} or source_status.startswith("stale_")
        data_source = data.get("data_source")
        if isinstance(data_source, dict):
            data_source["independent_notice"] = "GOD Dynasty"
        if isinstance(data.get("servers"), list):
            cleaned_servers = []
            for srv in data["servers"]:
                if not isinstance(srv, dict):
                    continue
                sid = str(srv.get("id") or "").upper()
                if sid.startswith("RO"):
                    continue
                if re.fullmatch(r"RU(?:[1-9]|1[0-9])", sid):
                    srv["logo_url"] = f"/server-logos/majestic-{sid.lower()}.svg"
                cleaned_servers.append(srv)
            data["servers"] = cleaned_servers
        if isinstance(data.get("projects"), list):
            data["projects"] = [
                proj for proj in data["projects"]
                if not (isinstance(proj, dict) and str(proj.get("id") or "").lower() == "russiaonline")
            ]
        if isinstance(item, dict):
            item.pop("reference_source", None)
            sm = item.get("server_market")
            if isinstance(sm, dict) and isinstance(sm.get("rows"), list):
                cleaned_rows = []
                for row in sm["rows"]:
                    if not isinstance(row, dict):
                        continue
                    rsid = str(row.get("server_id") or "").upper()
                    if rsid.startswith("RO"):
                        continue
                    if re.fullmatch(r"RU(?:[1-9]|1[0-9])", rsid):
                        row["logo_url"] = f"/server-logos/majestic-{rsid.lower()}.svg"
                    cleaned_rows.append(row)
                sm["rows"] = cleaned_rows

        def _fix_seo_url(obj: dict) -> None:
            raw_url = str(obj.get("seo_url") or "")
            item_id = str(obj.get("id") or "")
            if raw_url.startswith(MIKI_ORIGIN + "/majestic/") and item_id:
                match = MARKET_ITEM_ID.fullmatch(item_id)
                kind_part = match.group(1) if match else str(data.get("kind") or "vehicles")
                obj["seo_url"] = f"{PUBLIC_ORIGIN}/marketplace/{kind_part}/{item_id}"

        if isinstance(data.get("items"), list):
            for entry in data["items"]:
                if isinstance(entry, dict):
                    _fix_seo_url(entry)
        if isinstance(item.get("summary"), dict):
            _fix_seo_url(item["summary"])

        data["metadata"] = {
            "source": "GOD Dynasty",
            "primary_source": _object(data.get("data_source")).get("name") or "Majestic RP",
            "collab": {"god_majestic": PUBLIC_ORIGIN + "/marketplace"},
            "retrieved_at": snapshot.retrieved_at,
            "source_updated_at": source_updated.isoformat() if source_updated is not None else None,
            "source_updated_at_estimated": estimated,
            "source_updated_label": source_label,
            "source_age_seconds": max(0, int((now - source_updated).total_seconds())) if source_updated is not None else None,
            "source_cache_status": source_status or None,
            "source_cache_age_label": period.get("cache_age_label") or live.get("cache_age_label"),
            "stale": is_stale,
            "capabilities": {
                "recently_added": False,
                "current_listings": False,
                "price_history": bool(item.get("price_history")),
            },
        }
        return data

    async def _read(self, path: str, params: dict[str, str], *, ttl: int, item_lookup: bool = False) -> tuple[_Snapshot, bool]:
        key = (path, tuple(sorted(params.items())))
        previous = self._cache.get(key)
        now = time.monotonic()
        fallback = previous if previous is not None and previous.usable_during_refresh(now) else None
        if previous is not None:
            self._cache.move_to_end(key)
            if now - previous.retrieved_monotonic < ttl:
                return previous, False
            if fallback is not None and now < self._retry_at.get(key, 0):
                return fallback, True
        pending = self._inflight.get(key)
        if pending is None:
            if len(self._inflight) >= 24:
                if fallback is not None:
                    return fallback, True
                raise MarketplaceUnavailable("Источник занят. Попробуйте ещё раз через несколько секунд.")
            pending = asyncio.create_task(self._refresh(key, path, params, item_lookup))
            pending.add_done_callback(self._observe_refresh)
            self._inflight[key] = pending
        # Item lookups still check the source for a confirmed removal at refresh time.
        if fallback is not None and not item_lookup:
            finished, _ = await asyncio.wait({pending}, timeout=WARM_READ_WAIT_SECONDS)
            if not finished and fallback.usable_during_refresh(time.monotonic()):
                return fallback, True
        try:
            return await asyncio.shield(pending), False
        except MarketplaceUnavailable:
            if fallback is not None and fallback.usable_during_refresh(time.monotonic()):
                return fallback, True
            raise

    @staticmethod
    def _observe_refresh(task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()

    async def _refresh(self, key: tuple, path: str, params: dict[str, str], item_lookup: bool) -> _Snapshot:
        try:
            async with asyncio.timeout(9), self._parallel_reads:
                if self._session is None:
                    async with ClientSession(cookie_jar=DummyCookieJar(), trust_env=False) as session:
                        data = await self._fetch(session, path, params, item_lookup)
                else:
                    data = await self._fetch(self._session, path, params, item_lookup)
            _validate_response(path, params, data, item_lookup=item_lookup)
            snapshot = _Snapshot(data, datetime.now(UTC).isoformat(), time.monotonic())
            self._cache[key] = snapshot
            self._cache.move_to_end(key)
            self._retry_at.pop(key, None)
            if len(self._cache) > 48:
                evicted, _ = self._cache.popitem(last=False)
                self._retry_at.pop(evicted, None)
            return snapshot
        except (MarketplaceNotFound, MarketplaceBadQuery):
            self._cache.pop(key, None)
            self._retry_at.pop(key, None)
            raise
        except (MarketplaceUnavailable, ClientError, TimeoutError, UnicodeDecodeError, ValueError) as exc:
            previous = self._cache.get(key)
            now = time.monotonic()
            if previous is not None and previous.usable_during_refresh(now):
                self._retry_at[key] = now + 6
            if isinstance(exc, MarketplaceUnavailable):
                raise
            raise MarketplaceUnavailable("Источник Marketplace временно недоступен.") from exc
        finally:
            self._inflight.pop(key, None)

    async def _fetch(self, session: ClientSession, path: str, params: dict[str, str], item_lookup: bool) -> dict:
        headers = {"Accept": "application/json", "User-Agent": "GOD Dynasty Marketplace"}
        origin = MIKI_ORIGIN
        if not origin:
            raise MarketplaceUnavailable("Укажите источник маркета.")
        async with session.get(
            origin + path, params=params, allow_redirects=False,
            headers=headers,
            timeout=ClientTimeout(total=8, connect=3),
        ) as response:
            if response.status == 404 and item_lookup:
                raise MarketplaceNotFound("Карточка Marketplace не найдена.")
            if response.status == 400:
                raise MarketplaceBadQuery("Источник отклонил фильтры Marketplace.")
            if response.status == 422:
                keys = await MarketplaceService._unsupported_source_keys(response, params)
                raise MarketplaceBadQuery(
                    "В источнике нет сопоставимых данных для выбранных фильтров. Измените или сбросьте их.",
                    unsupported_keys=keys, status=422,
                )
            if response.status == 503 and path == "/api/majestic/catalog":
                empty_section = await MarketplaceService._known_empty_reference_section(response, params)
                if empty_section is not None:
                    return empty_section
            if response.status != 200 or response.content_type != "application/json":
                raise MarketplaceUnavailable("Источник Marketplace временно недоступен.")
            body = await MarketplaceService._bounded_body(response, MAX_RESPONSE_BYTES)
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise MarketplaceUnavailable("Источник вернул неполный ответ Marketplace.")
        data.pop("source_section_unavailable", None)
        return data

    @staticmethod
    async def _unsupported_source_keys(response, params: dict[str, str]) -> tuple[str, ...]:
        if response.content_type != "application/json":
            return ()
        try:
            result = _object(json.loads(await MarketplaceService._bounded_body(response, 32_768)))
        except (MarketplaceUnavailable, ValueError):
            return ()
        keys = _object(result.get("error")).get("unsupported_keys")
        return tuple(dict.fromkeys(key for key in keys if isinstance(key, str) and key in params)) if isinstance(keys, list) else ()

    @staticmethod
    async def _known_empty_reference_section(response, params: dict[str, str]) -> dict | None:
        server, section = params["server_id"], params.get("section")
        if (params.get("view") != "catalog" or _project_for_server(server) != "russiaonline"
                or section not in REFERENCE_SECTIONS or section == "transport"
                or response.content_type != "application/json"):
            return None
        try:
            source = _object(json.loads(await MarketplaceService._bounded_body(response, 32_768)))
        except (MarketplaceUnavailable, ValueError):
            return None
        if (source.get("ok") is not False or source.get("code") != "project_section_unavailable"
                or source.get("project_id") != "russiaonline" or source.get("server_id") != server
                or source.get("items") != [] or source.get("section", section) != section
                or source.get("view", "catalog") != "catalog"):
            return None
        return {
            "ok": True, "view": "catalog", "server_id": server, "project_id": "russiaonline",
            "items": [], "total": 0, "source_section_unavailable": True,
            "pagination": {"page": 1, "per_page": int(params["per_page"]), "pages": 1, "total": 0},
        }

    @staticmethod
    async def _bounded_body(response, limit: int) -> bytearray:
        if response.content_length is not None and response.content_length > limit:
            raise MarketplaceUnavailable("Ответ источника Marketplace слишком большой.")
        body = bytearray()
        async for chunk in response.content.iter_chunked(32768):
            if len(body) + len(chunk) > limit:
                raise MarketplaceUnavailable("Ответ источника Marketplace слишком большой.")
            body.extend(chunk)
        return body

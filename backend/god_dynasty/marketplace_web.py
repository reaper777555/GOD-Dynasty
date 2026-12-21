"""Public, read-only GOD Marketplace routes."""

import csv
from io import StringIO
from pathlib import Path

from aiohttp import web

from .marketplace import (
    MarketplaceBadQuery,
    MarketplaceMediaUnavailable,
    MarketplaceNotFound,
    MarketplaceService,
    MarketplaceUnavailable,
)
from .marketplace_seo import install_marketplace_seo


def _csv_text(value: object) -> str:
    text = str(value if value is not None else "")
    if text[:1] in {"\t", "\r", "\n"} or text.lstrip()[:1] in {"=", "+", "-", "@"}:
        return "'" + text
    return text


def install_marketplace(
    app: web.Application,
    *,
    frontend_dist: Path,
    public_base_url: str,
    index_enabled: bool = True,
    marketplace: MarketplaceService | None = None,
) -> None:
    service = marketplace if marketplace is not None else MarketplaceService()

    async def catalog(request: web.Request) -> dict:
        return await service.catalog(request.query)

    async def servers(request: web.Request) -> dict:
        return await service.servers(request.query)

    async def suggest(request: web.Request) -> dict:
        return await service.suggest(request.query)

    async def item(request: web.Request) -> dict:
        return await service.item(request.match_info["item_id"], request.query)

    def json_read(handler):
        async def respond(request: web.Request) -> web.Response:
            try:
                result = await handler(request)
            except MarketplaceBadQuery as exc:
                error = {"ok": False, "error": str(exc)}
                if exc.status == 422:
                    error.update(code="unsupported_source_query", unsupported_keys=list(exc.unsupported_keys), retryable=False)
                return web.json_response(error, status=exc.status, headers={"Cache-Control": "no-store"})
            except MarketplaceNotFound as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=404)
            except MarketplaceUnavailable as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=503, headers={"Retry-After": "10"})
            stale = result.get("metadata", {}).get("stale", False)
            return web.json_response(result, headers={"Cache-Control": "no-store" if stale else "public, max-age=20"})
        return respond

    async def media(request: web.Request) -> web.Response:
        try:
            image = await service.media(request.query.get("path", ""), request.query.get("v", ""), request.query.get("variant", ""))
        except (MarketplaceBadQuery, MarketplaceNotFound):
            raise web.HTTPNotFound() from None
        except MarketplaceMediaUnavailable as exc:
            raise web.HTTPServiceUnavailable(headers={"Retry-After": str(exc.retry_after)}) from None
        except MarketplaceUnavailable:
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "10"}) from None
        return web.Response(
            body=image.body, content_type=image.content_type,
            headers={
                "Cache-Control": "public, max-age=86400",
                "Content-Security-Policy": "sandbox; default-src 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def export_page(request: web.Request) -> web.Response:
        try:
            result = await catalog(request)
        except MarketplaceBadQuery as exc:
            return web.Response(text=str(exc), status=exc.status, headers={"Cache-Control": "no-store"})
        except MarketplaceUnavailable:
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "10"}) from None
        output = StringIO(newline="")
        rows = csv.writer(output)
        rows.writerow(("Название", "Раздел", "Цена", "Продано за период", "Количество на сервере"))
        for record in result["items"]:
            price = record.get("price") or {}
            market = record.get("live_market") or {}
            rows.writerow(_csv_text(value) for value in (
                record.get("title"), record.get("section_title"), market.get("averagePriceLabel") or price.get("label"),
                market.get("soldCountLabel"), market.get("totalCountLabel"),
            ))
        return web.Response(
            body=output.getvalue().encode("utf-8-sig"), content_type="text/csv", charset="utf-8",
            headers={"Content-Disposition": 'attachment; filename="god-marketplace-page.csv"', "Cache-Control": "no-store"},
        )

    for suffix, handler in (
        ("catalog", catalog), ("servers", servers), ("suggest", suggest), ("items/{item_id}", item),
    ):
        app.router.add_get(f"/api/marketplace/{suffix}", json_read(handler))
    app.router.add_get("/api/marketplace/media", media)
    app.router.add_get("/api/marketplace/export.csv", export_page)
    install_marketplace_seo(
        app, marketplace=service, frontend_dist=frontend_dist,
        public_base_url=public_base_url, index_enabled=index_enabled,
    )

    async def close_marketplace(_: web.Application) -> None:
        await service.close()

    app.on_cleanup.append(close_marketplace)

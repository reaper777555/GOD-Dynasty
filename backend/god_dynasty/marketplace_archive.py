"""Optional mapping for a self-hosted media catalog. No upstream inventory is bundled."""

from hashlib import sha256

PREFIX = "/api/majestic/archive/"
SOURCES: dict[str, str] = {}
PHOTOS: dict[str, tuple[str, ...]] = {}


def market_item_id(kind: str, key: str) -> str:
    # Same stable identity as MIKI majestic_market_item_token.
    digest = sha256(f"{kind}\x1f{key}".encode()).hexdigest()[:20]
    return f"market-{kind}-{digest}"


def _add(kind: str, key: str, path: str) -> None:
    item_id = market_item_id(kind, key)
    photos = PHOTOS.get(item_id, ())
    media = f"{PREFIX}{kind}/{key}/{len(photos)}"
    SOURCES[media] = path
    PHOTOS[item_id] = (*photos, media)

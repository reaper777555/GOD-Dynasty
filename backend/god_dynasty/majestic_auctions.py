"""Read the official Phoenix auctions observed by the isolated browser."""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

if __package__:
    from .majestic_family import (
        SNAPSHOT_STALE_AFTER, InvalidMajesticSnapshot, _integer, _object, _stamp, read_capture_envelope,
    )
else:
    from majestic_family import (
        SNAPSHOT_STALE_AFTER, InvalidMajesticSnapshot, _integer, _object, _stamp, read_capture_envelope,
    )


AUCTIONS_FILE_NAME = "auctions.json"
AUCTIONS_SERVER_ID = "RU15"
MAX_LOTS = 250
DETAIL_MAX_AGE = timedelta(minutes=15)
LOT_ID = re.compile(r"[0-9a-f]{24}")
_OBSERVED_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z")
LOT_TYPES = frozenset({"vehicle", "realEstate", "business", "atm"})
LOT_IMAGE = re.compile(
    r"https://cdn\.majestic-files\.net/public/master/static/img/(?:"
    r"vehicles/[A-Za-z0-9_-]{1,96}\.png|"
    r"property/(?:(?:houses|apartments)/exteriors/|warehouses/|offices/)[0-9]{1,12}\.jpg|"
    r"playermenu/property/[a-z_]{1,40}/[0-9]{1,12}\.jpg)"
)
DETAIL_LABELS = frozenset({
    "Стартовая ставка", "Шаг ставки", "Участники", "Статус", "Начало", "Окончание", "Номер",
    "Пробег", "Топливо", "Автосалон", "Гос. цена", "Утилизация", "Вместимость",
    "Грузоподъёмность", "ID", "Жильцы", "Гаражи", "Мастерская", "Гараж", "Кухня", "Кладовая",
    "Победитель",
})


def _text(value: object, maximum: int) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= maximum or value != " ".join(value.split())
            or value != unicodedata.normalize("NFC", value)
            or any(unicodedata.category(character).startswith("C") for character in value)):
        raise InvalidMajesticSnapshot("invalid auction display text")
    return value


def _time(value: object) -> datetime:
    if not isinstance(value, str) or not _OBSERVED_AT.fullmatch(value):
        raise InvalidMajesticSnapshot("invalid auction timestamp")
    return _stamp(value)


def _detail(raw: object, *, observed: datetime, now: datetime) -> dict[str, Any]:
    detail = _object(raw)
    if detail.keys() != {"observed_at", "fields", "bids", "bids_status"}:
        raise InvalidMajesticSnapshot("invalid auction details")
    detail_at = _time(detail["observed_at"])
    if not observed - DETAIL_MAX_AGE <= detail_at <= min(observed + timedelta(seconds=30), now + timedelta(seconds=30)):
        raise InvalidMajesticSnapshot("auction detail is outside the observation window")
    fields = detail["fields"]
    if not isinstance(fields, list) or not 1 <= len(fields) <= len(DETAIL_LABELS):
        raise InvalidMajesticSnapshot("invalid auction field count")
    seen = set()
    for entry in fields:
        field = _object(entry)
        label = _text(field.get("label"), 40)
        if field.keys() != {"label", "value"} or label not in DETAIL_LABELS or label in seen:
            raise InvalidMajesticSnapshot("unknown auction field")
        seen.add(label)
        if label in {"Начало", "Окончание"}:
            _time(field["value"])
        else:
            _text(field["value"], 128)
    if not {"Начало", "Окончание", "Статус", "Стартовая ставка", "Шаг ставки", "Участники"} <= seen:
        raise InvalidMajesticSnapshot("incomplete auction detail fields")
    bids = detail["bids"]
    if (detail["bids_status"] not in ("ready", "unavailable") or not isinstance(bids, list)
            or len(bids) > 25 or (bids and detail["bids_status"] == "unavailable")):
        raise InvalidMajesticSnapshot("invalid auction bid history")
    previous = None
    for entry in bids:
        bid = _object(entry)
        if bid.keys() != {"time", "amount_minor_units", "participant", "kind"}:
            raise InvalidMajesticSnapshot("invalid auction bid")
        when = _time(bid["time"])
        if when > detail_at + timedelta(minutes=2) or (previous is not None and when > previous):
            raise InvalidMajesticSnapshot("inconsistent auction bid time")
        previous = when
        if bid["kind"] == "bid":
            _integer(bid["amount_minor_units"], minimum=0)
            if bid["participant"] is not None:
                _text(bid["participant"], 112)
        elif (bid["kind"] not in ("extended", "end") or bid["participant"] is not None
                or bid["amount_minor_units"] is not None):
            raise InvalidMajesticSnapshot("invalid auction event")
    return detail


def validated_auctions_capture(payload: object, *, now: datetime) -> tuple[dict[str, Any], datetime]:
    frame = _object(payload)
    if (frame.keys() != {"schema_version", "action", "capture"}
            or type(frame["schema_version"]) is not int or frame["schema_version"] != 1
            or frame["action"] != "auctions"):
        raise InvalidMajesticSnapshot("invalid auctions envelope")
    capture = _object(frame["capture"])
    if (capture.keys() != {"schema_version", "source", "server_id", "observed_at", "data"}
            or type(capture["schema_version"]) is not int or capture["schema_version"] != 1
            or capture["source"] != "majestic_auctions_dom" or capture["server_id"] != AUCTIONS_SERVER_ID):
        raise InvalidMajesticSnapshot("invalid auctions source")
    observed = _time(capture["observed_at"])
    if observed > now + timedelta(seconds=30):
        raise InvalidMajesticSnapshot("auction observation is in the future")
    data = _object(capture["data"])
    if (data.keys() != {"complete", "lots"} or type(data["complete"]) is not bool
            or not isinstance(data["lots"], list) or len(data["lots"]) > MAX_LOTS
            or (not data["lots"] and not data["complete"])):
        raise InvalidMajesticSnapshot("unconfirmed auctions coverage")

    seen = set()
    fields = {"id", "title", "type", "class_name", "price_minor_units", "image_url", "expires_in_seconds"}
    for row in data["lots"]:
        lot = _object(row)
        if lot.keys() not in (fields, fields | {"detail"}):
            raise InvalidMajesticSnapshot("invalid auction lot fields")
        lot_id = lot["id"]
        if not isinstance(lot_id, str) or not LOT_ID.fullmatch(lot_id) or lot_id in seen:
            raise InvalidMajesticSnapshot("invalid or duplicate auction lot ID")
        seen.add(lot_id)
        _text(lot["title"], 160)
        if not isinstance(lot["type"], str) or lot["type"] not in LOT_TYPES:
            raise InvalidMajesticSnapshot("invalid auction category")
        if lot["class_name"] is not None:
            _text(lot["class_name"], 80)
        _integer(lot["price_minor_units"], minimum=0)
        if lot["expires_in_seconds"] is not None:
            _integer(lot["expires_in_seconds"], minimum=0, maximum=31_536_000)
        image = lot["image_url"]
        if image is not None and (not isinstance(image, str) or not LOT_IMAGE.fullmatch(image)):
            raise InvalidMajesticSnapshot("invalid auction image")
        if "detail" in lot:
            _detail(lot["detail"], observed=observed, now=now)
    return frame, observed


def read_current_auctions(path: Path, *, now: datetime | None = None) -> dict[str, Any]:
    now = datetime.now(UTC) if now is None else now
    empty = {"observed_at": None, "complete": False, "lots": []}
    try:
        canonical, observed = validated_auctions_capture(read_capture_envelope(path), now=now)
    except FileNotFoundError:
        return {"status": "awaiting_capture", **empty}
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {"status": "unavailable", **empty}
    capture = canonical["capture"]
    return {
        "status": "stale" if now - observed > SNAPSHOT_STALE_AFTER else "ready",
        "observed_at": capture["observed_at"],
        **capture["data"],
    }

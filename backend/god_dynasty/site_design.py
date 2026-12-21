"""Versioned public appearance settings, stored separately from access rules."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from .db import Database

SETTING_KEY = "site_design"
DASHBOARD_BLOCKS = ("profile", "metrics", "shortcuts", "activity", "raffle")
DEFAULT_DESIGN = {
    "accent": "burgundy",
    "seasonal": "auto",
    "dashboard_order": list(DASHBOARD_BLOCKS),
    "onboarding_hint": True,
}


class SiteDesignConflict(ValueError):
    """The published revision changed or no previous design exists."""


def validate_design(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != DEFAULT_DESIGN.keys():
        raise ValueError("Укажите все настройки оформления.")
    if value["accent"] not in ("burgundy", "gold", "blue"):
        raise ValueError("Выберите цвет из списка.")
    if value["seasonal"] not in ("auto", "winter", "off"):
        raise ValueError("Выберите сезонное оформление из списка.")
    blocks = value["dashboard_order"]
    if (
        not isinstance(blocks, list)
        or len(blocks) != len(DASHBOARD_BLOCKS)
        or any(not isinstance(block, str) for block in blocks)
        or set(blocks) != set(DASHBOARD_BLOCKS)
    ):
        raise ValueError("Каждый блок обзора должен быть указан один раз.")
    if not isinstance(value["onboarding_hint"], bool):
        raise ValueError("Укажите, показывать ли подсказки при вступлении.")
    return dict(value)


def _load(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {"design": DEFAULT_DESIGN, "revision": 0, "previous": None}
    return json.loads(raw)


def public_design(state: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "design": state["design"], "revision": state["revision"]}


async def read_design(database: Database) -> dict[str, Any]:
    return _load(await database.fetchval(
        "SELECT value_json FROM service_settings WHERE setting_key = ?", (SETTING_KEY,),
    ))


async def publish_design(
    database: Database, *, owner_id: str, revision: int, design: dict[str, Any] | None,
) -> dict[str, Any]:
    async with database.transaction() as connection:
        async with connection.execute(
            "SELECT value_json FROM service_settings WHERE setting_key = ?", (SETTING_KEY,),
        ) as cursor:
            row = await cursor.fetchone()
        current = _load(row["value_json"] if row else None)
        if current["revision"] != revision:
            raise SiteDesignConflict("Оформление уже обновилось. Откройте опубликованную версию заново.")
        if design is None:
            design = current["previous"]
            if design is None:
                raise SiteDesignConflict("Предыдущая версия оформления пока отсутствует.")
        if design == current["design"]:
            return current
        state = {"design": design, "revision": revision + 1, "previous": current["design"]}
        await connection.execute(
            """
            INSERT INTO service_settings(setting_key, value_json, updated_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
                value_json = excluded.value_json, updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (SETTING_KEY, json.dumps(state), int(owner_id), datetime.now(UTC).isoformat()),
        )
        return state

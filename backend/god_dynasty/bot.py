from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import inspect
import json
import logging
import math
import re
import signal
import sqlite3
import uuid
from collections import deque
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any, Awaitable, Callable, Iterable, Literal, Mapping, Protocol, Sequence
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image, UnidentifiedImageError

from .audit import sanitize_audit_detail
from .application_drafts import ApplicationDraftStore
from .application_draft_ui import (
    ApplicationDraftInteractions,
    DraftAlreadyActiveError,
    GODApplicationDraftSession,
    open_application_draft,
    prepare_application_screenshot,
)
from .admission_panel import PANEL_CHANNEL_ID, PANEL_ID, check_pin
from .applications import (
    ACTIVE_STATUSES, DISCORD_DEPARTURE_REASON, DISCORD_DEPARTURE_REASON_CODE, FINAL_STATUSES, SELF_REVIEW_DENIED,
    ApplicationConflictError, ApplicationDecisionPermissionError, ApplicationError, ApplicationRetryError, ApplicationRoleReviewRequired,
    InvalidApplicationTransition,
)
from .capture_access_discord import grant_capture_access
from .application_delivery import (
    NOTICE_DECISIONS, NOTICE_RECEIPT_STATES, NOTICE_RETRY_ACTION, application_delivery_step,
    candidate_notice_details, notice_retry_key, original_application_notice, record_application_delivery_step,
)
from .application_interview import interview_voice_allowed
from .community_channels import configured_name, optional_id
from .community_log import CommunityLog, LEGACY_LOGGER_ID
from .community_welcome import send_member_welcome
from .config import (
    DEFAULT_APPLICATIONS_CATEGORY_ID,
    DEFAULT_AUDIT_CHANNEL_ID,
    DEFAULT_DEPUTY_ROLE_ID,
    DEFAULT_LEADER_ROLE_ID,
    DEFAULT_NEWS_CHANNEL_ID,
    DEFAULT_RECRUITER_ROLE_ID,
    DEFAULT_SENIOR_ROLE_ID,
    Settings,
)
from .db import Database, retry_sqlite_lock, sqlite_lock_contention as _sqlite_lock_contention
from .discord_access import can_decide_application, can_review_restricted_return, discard_missing_dm, site_role_ids
from .discord_ui import (
    APPLICATION_MARKER_PREFIX,
    AUDIT_EVENT_MARKER_PREFIX,
    SYSTEM_PANEL_MARKERS,
    ApplicationDraft,
    ApplicationEntryView,
    ApplicationReturnEntryView,
    ApplicationInterviewSelectView,
    ApplicationReviewView,
    BonusCheckoutView,
    BonusQuote,
    BonusesPanelView,
    RafflePanelView,
    StatusPanelView,
    application_log_embed,
    application_log_view,
    application_review_embed,
    application_submission_log_marker,
    application_submission_receipt,
    application_status_embed,
    audit_delivery_fragment,
    audit_event_embed,
    set_panel_footer,
    bonus_balance_embed,
    bonus_quote_embed,
    leaderboard_embed,
    link_panel_view,
    order_embed,
    parse_application_id,
    parse_application_review_version,
    profile_embed,
    shop_embed,
    staff_alert_embed,
    system_panel_embed,
)
from .economy import (
    EconomyError, EconomyMemberNotEligible, IdempotencyConflict, InsufficientBalance, InsufficientStock,
    ShopItem, ShopItemNotFound, ShopItemUnavailable, ShopPriceChanged, ShopQuoteRequired,
)
from .knowledge import KNOWLEDGE_TOPIC, KnowledgeService
from .knowledge_discord import publish_knowledge_card
from .majestic_roster_link_evidence import (
    RosterLinkConflict, RosterLinkEvidenceUnavailable, RosterSnapshotPending, read_roster_evidence, require_roster_character,
)
from .member_identity import MemberIdentityConflict
from .member_identity_recovery_discord import recovery_prompt
from .member_identity_transfer import IdentityTransferRequired
from .member_transfer_review import manual_review
from .member_return import (
    ReturnCase, ReturnCaseConflict, joined_key, load_open_return, observe_family_memberships, observe_return_presence,
    require_current_return_application, same_discord_visit, visit_matches,
)
from .member_return_discord import (
    checked_discord_member, observe_discord_presence, queue_family_role_loss_check, recheck_family_role_losses,
    reconcile_missing_discord_memberships, record_checked_discord_departure, record_checked_family_role_loss,
)
from .member_return_staff import (
    ReturnReviewAccessDenied, assign_return_reviews, has_return_reviews_to_route, require_return_staff_action,
    return_staff_restriction,
)
from .guest_nicknames import GuestNicknameCog, GuestNicknameMembershipChanged
from .outbox import (
    APPLICATION_INTERVIEW_RECOVERY_TOPIC, APPLICATION_INTERVIEW_REQUEST_TOPIC, APPLICATION_TICKET_DELIVERY_INVALID,
    CAPTURE_REPLAY_NOTICE_TOPIC, COMMUNITY_LOG_TOPIC, FAMILY_REPORT_RESEND_TOPIC, FAMILY_REPORT_TODAY_TOPIC,
    GATHERING_CAPTURE_PING_TOPIC, GATHERING_CAPTURE_TOPICS,
    FAMILY_REPORT_TOPIC, MAJESTIC_DEPARTURE_NOTICE_TOPIC, MAJESTIC_DEPARTURE_TOPIC, MAJESTIC_EVENT_TOPIC,
    MAJESTIC_PRESENCE_TOPIC, MANUAL_ROLE_GRANT_TOPIC, OVERLAY_TAG_TOPIC, SUPPORT_FEEDBACK_ROLE_TOPIC, SUPPORT_NOTICE_TOPIC,
)
from .gathering_reminders import GATHERING_REMINDER_TOPIC
from .text_shutdown_spool import SavedTextEvents, TextActivityEvent, TextShutdownSpool, TextShutdownSpoolError
from .voice_shutdown_spool import VoiceIntervalEvent, VoiceParticipantSnapshot, VoiceShutdownSpool, voice_interval_id


LOG = logging.getLogger("god_dynasty.discord")
GATEWAY_INTENTS_VALUE = 643
APPLICATIONS_CATEGORY_NAME = configured_name("GOD_APPLICATIONS_CATEGORY_NAME", "・📋 | GOD APPLICATIONS")
OUTBOX_MARKER_PREFIX = "GOD_OUTBOX_ID="
_OUTBOX_RECEIPT_RETRY_DELAYS = (0.05, 0.20)
_ACTIVITY_WRITE_RETRY_DELAYS = (0.05, 0.20)
_TEXT_ACTIVITY_RETRY_LIMIT = 4096
_TEXT_ACTIVITY_RETRY_BATCH = 256
_OUTBOX_DELIVERY_SECONDS = 90
# A manual report may spend up to 15 seconds on each of 20 recipients.
_OUTBOX_REPORT_DELIVERY_SECONDS = 360
_OUTBOX_MAINTENANCE_SECONDS = 12
_APPLICATION_TICKET_IMMEDIATE_DELIVERY_SECONDS = 8
APPLICATION_CANDIDATE_EVENT_MARKER_PREFIX = "GOD_APPLICATION_EVENT_ID="
APPLICATION_TICKET_TOPIC = re.compile(
    re.escape(APPLICATION_MARKER_PREFIX)
    + r"(?P<application_id>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12});APPLICANT_ID=(?P<applicant_id>[1-9][0-9]{0,19})"
)
STATUS_MARKER = SYSTEM_PANEL_MARKERS["status"]
NEWS_MARKER_PREFIX = "GOD_NEWS_ID="
NEWS_CHANNEL_ID = DEFAULT_NEWS_CHANNEL_ID
APPLICATION_ENTRY_CHANNEL_ID = PANEL_CHANNEL_ID
LEAVE_CHANNEL_ID = optional_id("GOD_LEAVE_CHANNEL_ID")
MAX_APPLICATION_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_APPLICATION_IMAGE_PIXELS = 40_000_000
HARMLESS_READ_AUDIT_ACTIONS = frozenset(
    {
        "activity_profile_view",
        "activity_ranking_view",
        "bonus_balance_view",
        "bonus_catalog_view",
        "raffle_tickets_view",
        "system_status_view",
        "application_status_view",
    }
)


@dataclass(frozen=True, slots=True)
class ChannelBlueprint:
    key: str
    name: str
    visibility: str


APPROVED_CHANNELS: tuple[ChannelBlueprint, ...] = (
    ChannelBlueprint("shop", configured_name("GOD_SHOP_CHANNEL_NAME", "🎁┃бонусы"), "member_readonly"),
    ChannelBlueprint("raffle", configured_name("GOD_GIVEAWAY_CHANNEL_NAME", "🎁┃розыгрыши"), "member_readonly"),
    ChannelBlueprint("applications", configured_name("GOD_APPLICATIONS_CHANNEL_NAME", "📝┃заявки-god"), "staff_readonly"),
    ChannelBlueprint("orders", configured_name("GOD_ORDERS_CHANNEL_NAME", "📦┃выдача-наград"), "staff"),
    ChannelBlueprint("audit", configured_name("GOD_AUDIT_CHANNEL_NAME", "🧾┃god-аудит"), "leadership_readonly"),
    ChannelBlueprint("status", configured_name("GOD_STATUS_CHANNEL_NAME", "📡┃статус-серверов"), "member_readonly"),
)

APPROVED_CHANNEL_IDS: Mapping[str, int | None] = {
    "shop": optional_id("GOD_SHOP_CHANNEL_ID"),
    "raffle": optional_id("GOD_GIVEAWAY_CHANNEL_ID"),
    "applications": optional_id("GOD_APPLICATIONS_CHANNEL_ID"),
    "orders": optional_id("GOD_ORDERS_CHANNEL_ID"),
    "audit": optional_id("GOD_AUDIT_CHANNEL_ID"),
    "status": optional_id("GOD_STATUS_CHANNEL_ID"),
}

if len(APPROVED_CHANNELS) != 6 or len({item.name for item in APPROVED_CHANNELS}) != 6:
    raise ValueError("GOD system channels must have distinct names")
_system_destinations = [
    value for value in (*APPROVED_CHANNEL_IDS.values(), APPLICATION_ENTRY_CHANNEL_ID, LEAVE_CHANNEL_ID,
                        optional_id("GOD_NEWS_CHANNEL_ID"))
    if value is not None
]
if len(_system_destinations) != len(set(_system_destinations)):
    raise ValueError("GOD system, admission, leave and news channels must have distinct IDs")


class SystemStatusProvider(Protocol):
    """Read-only callback boundary for independently measured component health."""

    async def snapshot(self) -> Mapping[str, object]: ...


def build_intents(*, server_audit: bool = False, report_presence: bool = False,
                  automod_receipts: bool = False, scoped_moderation: bool = False) -> discord.Intents:
    """Request message text only when a configured feature needs it."""

    intents = discord.Intents.none()
    intents.guilds = True
    intents.members = True
    intents.voice_states = True
    intents.guild_messages = True
    intents.moderation = server_audit
    intents.presences = report_presence
    intents.auto_moderation_execution = automod_receipts
    intents.message_content = scoped_moderation
    expected = GATEWAY_INTENTS_VALUE + (4 if server_audit else 0) + (256 if report_presence else 0)
    expected += (1 << 21) if automod_receipts else 0
    expected += (1 << 15) if scoped_moderation else 0
    if intents.value != expected:
        raise RuntimeError("Discord intents drifted from the reviewed guild bitfield")
    return intents


def _as_mapping(value: object) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: getattr(value, item.name) for item in fields(value)}
    if hasattr(value, "__dict__"):
        return vars(value)
    return {}


def _get(value: object, *names: str, default: Any = None) -> Any:
    source = _as_mapping(value)
    for name in names:
        if name in source:
            return source[name]
        try:
            return value[name]  # type: ignore[index]
        except (KeyError, IndexError, TypeError):
            pass
        if hasattr(value, name):
            return getattr(value, name)
    return default


def _serialize(value: object) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {key: _serialize(item) for key, item in asdict(value).items()}
    if isinstance(value, Mapping):
        return {str(key): _serialize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_serialize(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _role_ids(member: object) -> frozenset[int]:
    return frozenset(int(role.id) for role in (getattr(member, "roles", ()) or ()) if getattr(role, "id", None))


def _safe_error(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}".replace("\n", " ").strip()
    return text[:1000]


class _DiscordRoleReadbackUnavailable(RuntimeError):
    pass


class _DiscordGuildDeliveryUnavailable(RuntimeError):
    pass


class _ApplicationDecisionAccessDenied(PermissionError):
    pass


class _ApplicationDecisionAccessUnavailable(RuntimeError):
    pass


class _ApplicationReviewSourceUnavailable(PermissionError):
    pass


class _ApplicationTicketDeliveryInvalid(ValueError):
    """The committed application delivery cannot be applied to this destination."""


class _ApplicationCandidateNoticeUnavailable(ConnectionError):
    """The application is saved but its private acknowledgement needs another attempt."""


_APPLICATION_REVIEW_CHANGED = "Заявка изменилась. Откройте актуальную карточку и повторите действие."
_APPLICATION_MEMBER_LOOKUP_SECONDS = 8.0


def _application_ticket_delivery_open(application: object | None) -> bool:
    return (_get(application, "status") in ACTIVE_STATUSES and not _get(application, "closed_at")
            and not _get(application, "redacted_at"))


def _application_review_nonce(application_id: str) -> str:
    return "app-" + hashlib.sha256(application_id.encode()).hexdigest()[:21]


def _transient_approval_failure(exc: Exception) -> bool:
    if isinstance(exc, discord.HTTPException):
        return exc.status == 429 or 500 <= exc.status < 600
    if isinstance(exc, sqlite3.OperationalError):
        return _sqlite_lock_contention(exc)
    if isinstance(exc, aiohttp.ClientSSLError):
        return False
    return isinstance(exc, (
        discord.RateLimited, aiohttp.ClientConnectionError, ConnectionError, TimeoutError, _DiscordRoleReadbackUnavailable,
        _ApplicationDecisionAccessUnavailable,
    ))


async def _persist_outbox_receipt(write: Callable[..., Awaitable[object]], *args, **kwargs) -> None:
    await retry_sqlite_lock(write, *args, retry_delays=_OUTBOX_RECEIPT_RETRY_DELAYS, **kwargs)


def _is_supported_image(filename: str, content_type: str | None, payload: bytes) -> bool:
    suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    declared = str(content_type or "").lower().split(";", 1)[0].strip()
    if suffix not in IMAGE_EXTENSIONS or not payload:
        return False
    allowed = {
        "PNG": ({".png"}, {"image/png"}),
        "JPEG": ({".jpg", ".jpeg"}, {"image/jpeg", "image/jpg"}),
        "WEBP": ({".webp"}, {"image/webp"}),
    }
    try:
        with Image.open(io.BytesIO(payload)) as image:
            image_format = str(image.format or "").upper()
            width, height = image.size
            rule = allowed.get(image_format)
            if (
                rule is None
                or suffix not in rule[0]
                or declared not in rule[1]
                or width <= 0
                or height <= 0
                or width * height > MAX_APPLICATION_IMAGE_PIXELS
            ):
                return False
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return False
    return True


def _safe_https_url(value: object, *, allowed_host: str | None = None) -> str:
    candidate = str(value or "").strip()
    if not candidate or len(candidate) > 2048 or any(
        character.isspace() or ord(character) < 32 for character in candidate
    ):
        raise ValueError("URL is missing or malformed")
    parsed = urlsplit(candidate)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("URL must be an absolute HTTPS URL without credentials")
    if allowed_host is not None and parsed.hostname.lower() != allowed_host.lower():
        raise ValueError("URL host is outside the configured GOD site")
    return candidate


def _news_embed(payload: Mapping[str, Any], *, public_base_url: str) -> discord.Embed:
    title = str(payload.get("title") or "").strip()
    if not title:
        raise ValueError("news title is required")
    base_host = urlsplit(str(public_base_url)).hostname
    canonical_value = payload.get("canonical_url") or payload.get("url")
    if not canonical_value:
        slug = str(payload.get("slug") or "").strip().strip("/")
        if slug:
            canonical_value = f"{str(public_base_url).rstrip('/')}/news/{slug}"
    canonical_url = _safe_https_url(canonical_value, allowed_host=base_host)
    summary = str(payload.get("summary") or payload.get("excerpt") or "").strip()
    embed = discord.Embed(
        title=title[:256],
        url=canonical_url,
        description=summary[:4096] or None,
        colour=discord.Colour.dark_red(),
    )
    author = payload.get("author") or payload.get("author_name")
    if isinstance(author, Mapping):
        author = author.get("name") or author.get("display_name")
    published_at = (
        payload.get("published_at")
        or payload.get("date")
        or payload.get("updated_at")
    )
    embed.set_author(name=(str(author or "").strip() or "GOD Dynasty")[:256])
    if str(published_at or "").strip():
        embed.add_field(
            name="Дата", value=str(published_at).strip()[:1024], inline=True
        )
    embed.add_field(name="Читать", value=f"[Открыть на сайте]({canonical_url})", inline=False)
    cover = payload.get("cover_url") or payload.get("image_url")
    if isinstance(payload.get("cover"), Mapping):
        cover = payload["cover"].get("url") or cover
    if cover:
        cover_value = str(cover).strip()
        if cover_value.startswith("/"):
            cover_value = urljoin(f"{str(public_base_url).rstrip('/')}/", cover_value)
        embed.set_image(url=_safe_https_url(cover_value))
    return embed


_STATUS_LABELS: Mapping[str, tuple[str, str]] = {
    "online": ("🟢", "работает"),
    "degraded": ("🟡", "нестабильно"),
    "offline": ("🔴", "недоступен"),
    "disabled": ("⚪", "выключен"),
    "shadow": ("🟣", "теневой режим"),
    "unknown": ("⚫", "неизвестно"),
}


def _normalize_status(value: object) -> str:
    candidate = str(value or "").strip().lower()
    return candidate if candidate in _STATUS_LABELS else "unknown"


def _system_status_embed(
    snapshot: Mapping[str, object], *, now: datetime, server_list_url: str | None = None
) -> discord.Embed:
    game_servers = snapshot.get("game_servers")
    game_servers = game_servers if isinstance(game_servers, Mapping) else {}

    def count(value: object) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if parsed >= 0 else None

    def number(value: object) -> str:
        parsed = count(value)
        return f"{parsed:,}".replace(",", " ") if parsed is not None else "—"

    total_players = count(game_servers.get("players"))
    online_servers = count(game_servers.get("online_servers"))
    total_servers = count(game_servers.get("servers"))
    server_ratio = (
        f"{online_servers}/{total_servers} серверов"
        if online_servers is not None and total_servers is not None
        else "Данные обновляются"
    )
    summary = (
        f"**{number(total_players)} игроков онлайн** · {server_ratio}"
        if total_players is not None else server_ratio
    )
    queue = count(game_servers.get("queued_players"))
    if queue is not None:
        summary += f" · очередь **{number(queue)}**"
    projects = game_servers.get("projects")
    if not isinstance(projects, Sequence) or isinstance(
        projects, (str, bytes, bytearray)
    ):
        projects = ()
    by_project = {
        str(row.get("id") or "").strip().lower(): row
        for row in projects
        if isinstance(row, Mapping)
    }
    items = game_servers.get("items")
    rows = [item for item in items if isinstance(item, Mapping)] if isinstance(items, list) else []
    sections = [summary]
    for project_id, project_name in (
        ("majestic", "Majestic RP"),
        ("russiaonline", "Россия Онлайн"),
    ):
        row = by_project.get(project_id, {})
        project_online = count(row.get("online_servers"))
        project_servers = count(row.get("servers"))
        ratio = (
            f"{project_online}/{project_servers} серверов"
            if project_online is not None and project_servers is not None
            else "серверы проверяются"
        )
        lines = [f"**{project_name}** · {number(row.get('players'))} игроков · {ratio}"]
        for server in rows:
            if server.get("project_id") != project_id:
                continue
            sid = str(server.get("id") or "")
            name = discord.utils.escape_markdown(
                discord.utils.escape_mentions(str(server.get("name") or sid)[:48])
            )
            label = f"**{sid} · {name}**"
            status = server.get("status")
            if status == "online":
                server_queue = count(server.get("queued_players"))
                detail = f"{number(server.get('players'))} игроков" if server.get("players") is not None else "онлайн"
                if server_queue:
                    detail += f" · очередь {number(server_queue)}"
                lines.append(f"🟢 {label} · {detail}")
            else:
                unavailable = {
                    "maintenance": "🟡 Техработы",
                    "offline": "🔴 Недоступен",
                }.get(str(status), "⚫ Нет данных")
                icon, detail = unavailable.split(" ", 1)
                lines.append(f"{icon} {label} · {detail}")
        sections.append("\n".join(lines))
    description = "\n\n".join(sections)
    if len(description) > 4000:
        description = description[:3900].rsplit("\n", 1)[0] + "\nПолный список — по ссылке в заголовке."
    embed = discord.Embed(
        title="Онлайн серверов",
        description=description,
        url=server_list_url,
        colour=discord.Colour.dark_red(),
    )
    try:
        snapshot_time = datetime.fromisoformat(str(game_servers.get("updated_at") or ""))
    except ValueError:
        snapshot_time = now
    if snapshot_time.tzinfo is None:
        snapshot_time = snapshot_time.replace(tzinfo=UTC)
    local_now = snapshot_time.astimezone(ZoneInfo("Europe/Moscow"))
    delay = " · данные задерживаются" if game_servers.get("data_delayed") is True else ""
    set_panel_footer(
        embed, STATUS_MARKER, f"Обновлено {local_now:%d.%m.%Y %H:%M} МСК{delay}"
    )
    return embed


@dataclass(frozen=True, slots=True)
class DiscordAccessPolicy:
    member_role_id: int
    recruiter_role_ids: frozenset[int]
    leadership_role_ids: frozenset[int]
    superadmin_user_ids: frozenset[int]

    @classmethod
    def from_settings(cls, settings: Settings) -> "DiscordAccessPolicy":
        configured_staff = frozenset(int(value) for value in settings.staff_role_ids)
        recruiter_roles = frozenset(
            int(value)
            for value in getattr(settings, "recruiter_role_ids", frozenset({DEFAULT_RECRUITER_ROLE_ID}))
        )
        leadership_roles = frozenset(
            int(value)
            for value in getattr(
                settings,
                "leadership_role_ids",
                frozenset({DEFAULT_SENIOR_ROLE_ID, DEFAULT_DEPUTY_ROLE_ID, DEFAULT_LEADER_ROLE_ID}),
            )
        )
        # The fallback values live in config.py. Intersecting prevents a stale
        # default from granting access when the configured staff allow-list changed.
        return cls(
            member_role_id=int(settings.member_role_id),
            recruiter_role_ids=recruiter_roles & configured_staff,
            leadership_role_ids=leadership_roles & configured_staff,
            superadmin_user_ids=frozenset(int(value) for value in settings.superadmin_user_ids),
        )

    def is_member(self, actor: object) -> bool:
        return self.member_role_id in _role_ids(actor)

    def is_reviewer(self, actor: object) -> bool:
        actor_id = int(getattr(actor, "id", 0) or 0)
        return actor_id in self.superadmin_user_ids or bool(
            _role_ids(actor) & (self.recruiter_role_ids | self.leadership_role_ids)
        )

    def is_leadership(self, actor: object) -> bool:
        actor_id = int(getattr(actor, "id", 0) or 0)
        return actor_id in self.superadmin_user_ids or bool(_role_ids(actor) & self.leadership_role_ids)


class BotServiceAdapter(Protocol):
    async def record_text_message(self, event: TextActivityEvent) -> bool: ...

    async def record_voice_interval(self, event: VoiceIntervalEvent) -> int: ...

    async def profile(self, user_id: int, activity_date: date) -> object: ...

    async def leaderboard(self, activity_date: date, *, limit: int) -> Sequence[object]: ...

    async def rankings(
        self,
        *,
        period: Literal["7d", "30d", "all"],
        end_date: date,
        limit: int,
    ) -> Sequence[object]: ...

    async def shop(self, user_id: int) -> tuple[Sequence[object], int]: ...

    async def shop_quote(self, item_id: str) -> ShopItem | None: ...

    async def place_order(
        self,
        user_id: int,
        item_id: str,
        quantity: int,
        *,
        eligible: bool,
        idempotency_key: str,
        expected_unit_price: int,
    ) -> object: ...

    async def get_shop_order(self, order_id: str) -> object | None: ...

    async def raffle_snapshot(self, user_id: int, at_date: date) -> object: ...

    async def draw_raffle(self, draw_date: date) -> object: ...

    async def enqueue_staff_alert(
        self,
        *,
        alert_type: str,
        aggregate_id: str,
        payload: Mapping[str, Any],
        dedupe_key: str,
    ) -> object: ...

    async def enqueue_stale_application_reminders(self, *, now: datetime) -> int: ...

    async def submit_application(self, draft: ApplicationDraft) -> object: ...

    async def get_application(self, application_id: str) -> object | None: ...

    async def prior_application_submissions(self, application_id: str) -> Sequence[object]: ...

    async def latest_application_for_user(self, user_id: int) -> object | None: ...

    async def claim_application(self, application_id: str, actor_id: int) -> object: ...

    async def transition_application(
        self,
        application_id: str,
        status: str,
        actor_id: int,
        *,
        reason: str = "",
        role_grant_receipt: str | None = None,
        expected_version: int | None = None,
    ) -> object: ...

    async def settle_day(self, activity_date: date) -> Sequence[object]: ...

    async def issue_daily_ticket(self, user_id: int, activity_date: date, *, eligible: bool) -> object: ...

    async def finish_activity_closure(self, activity_date: date) -> None: ...

    async def claim_outbox(self, *, limit: int) -> Sequence[object]: ...

    async def mark_outbox_sent(self, message: object) -> object: ...

    async def mark_outbox_failed(self, message: object, error: str) -> object: ...

    async def requeue_stale_outbox(self) -> int: ...

    async def news_delivery_is_current(self, slug: str, version: int, *, published: bool) -> bool: ...

    async def get_news_delivery_receipt(self, slug: str) -> object | None: ...

    async def save_news_delivery_receipt(
        self,
        slug: str,
        *,
        channel_id: int,
        message_id: int,
        version: int,
    ) -> object: ...

    async def delete_news_delivery_receipt(self, slug: str) -> object: ...

    async def append_audit_event(
        self,
        *,
        actor_user_id: int | str | None,
        action: str,
        target_type: str,
        target_id: str,
        detail: Mapping[str, Any] | None = None,
    ) -> str: ...

    async def pending_audit_events(
        self, *, limit: int, application_events: bool = False
    ) -> Sequence[object]: ...

    async def get_audit_delivery_receipt(self, event_id: str) -> object | None: ...

    async def save_audit_delivery_receipt(
        self, event_id: str, *, channel_id: int, message_id: int
    ) -> object: ...


class CoreServicesAdapter:
    """Thin adapter around the domain services; fakes can replace this class in tests."""

    def __init__(
        self,
        *,
        activity: object,
        economy: object,
        raffle: object,
        applications: object,
        outbox: object,
        database: object | None = None,
        draft_store: ApplicationDraftStore | None = None,
    ) -> None:
        self.activity = activity
        self.economy = economy
        self.raffle = raffle
        self.applications = applications
        self.outbox = outbox
        self.database = database
        self.application_drafts = draft_store

    async def record_text_message(self, event: TextActivityEvent) -> bool:
        return bool(await retry_sqlite_lock(
            self.activity.record_text_message, retry_delays=_ACTIVITY_WRITE_RETRY_DELAYS, **asdict(event),
        ))

    async def credit_live_activity(self, *, user_id: int | None = None) -> None:
        credit = getattr(self.activity, "credit_live_activity", None)
        if callable(credit):
            await retry_sqlite_lock(credit, user_id=user_id, retry_delays=_ACTIVITY_WRITE_RETRY_DELAYS)

    async def record_voice_interval(self, event: VoiceIntervalEvent) -> int:
        from .activity import VoiceParticipant

        participants = [VoiceParticipant(**asdict(item)) for item in event.participants]
        return int(
            await self.activity.record_voice_interval(
                interval_id=event.interval_id,
                channel_id=event.channel_id,
                category_id=event.category_id,
                started_at=event.started_at,
                ended_at=event.ended_at,
                participants=participants,
            )
        )

    async def profile(self, user_id: int, activity_date: date) -> object:
        rows, points, wallet = await asyncio.gather(
            self.activity.preview_day(activity_date, user_id=user_id),
            self.economy.points_balance(str(user_id)),
            self.economy.wallet_balance(str(user_id)),
        )
        result = _serialize(rows[0]) if rows else {}
        if not isinstance(result, dict):
            result = {}
        result.update(
            {
                "points": points,
                "wallet": wallet,
                "messages": result.get("text_messages", 0),
                "voice_minutes": int(result.get("voice_seconds", 0) or 0) // 60,
                "daily_points": result.get("total_score", 0),
            }
        )
        return result

    async def leaderboard(self, activity_date: date, *, limit: int) -> Sequence[object]:
        rows = await self.activity.leaderboard(activity_date, limit=limit)
        return [
            {**(_serialize(row) or {}), "points": int(_get(row, "total_score", default=0) or 0)}
            for row in rows
        ]

    async def rankings(
        self,
        *,
        period: Literal["7d", "30d", "all"],
        end_date: date,
        limit: int,
    ) -> Sequence[object]:
        rows = await self.activity.rankings(period=period, as_of=end_date, limit=limit)
        return [
            {**(_serialize(row) or {}), "points": int(_get(row, "total_score", default=0) or 0)}
            for row in rows
        ]

    async def shop(self, user_id: int) -> tuple[Sequence[object], int]:
        items, wallet = await asyncio.gather(
            self.economy.list_shop(), self.economy.wallet_balance(str(user_id))
        )
        return items, int(wallet)

    async def shop_quote(self, item_id: str) -> ShopItem | None:
        return await self.economy.get_shop_item(item_id)

    async def place_order(
        self,
        user_id: int,
        item_id: str,
        quantity: int,
        *,
        eligible: bool,
        idempotency_key: str,
        expected_unit_price: int,
    ) -> object:
        purchase = {
            "quantity": quantity,
            "eligible": eligible,
            "idempotency_key": idempotency_key,
            "expected_unit_price": expected_unit_price,
        }
        credit = getattr(self.activity, "credit_live_activity", None)
        if not eligible or self.database is None or not callable(credit):
            return await self.economy.buy(str(user_id), item_id, **purchase)
        decline: EconomyError
        async with self.database.transaction() as connection:
            if await self.economy.purchase_receipt(user_id, idempotency_key, connection=connection) is None:
                await credit(user_id=user_id, connection=connection)
            try:
                return await self.economy.buy(str(user_id), item_id, connection=connection, **purchase)
            except (ShopPriceChanged, ShopQuoteRequired, ShopItemNotFound, ShopItemUnavailable,
                    InsufficientBalance, InsufficientStock) as error:
                # The transaction must commit the shop's terminal decline receipt.
                decline = error
        raise decline

    async def get_shop_order(self, order_id: str) -> object | None:
        return await self.economy.get_order(order_id)

    async def raffle_snapshot(self, user_id: int, at_date: date) -> object:
        week_start = at_date - timedelta(days=at_date.weekday())
        draw = await self.raffle.get_draw(week_start)
        counts = await self._raffle_counts(user_id, at_date)
        result = _serialize(draw) if draw is not None else {}
        return {**(result if isinstance(result, dict) else {}), **counts}

    async def _raffle_counts(self, user_id: int, at_date: date) -> dict[str, int]:
        if self.database is None:
            return {"tickets": 0, "total_tickets": 0}
        week_start = (at_date - timedelta(days=at_date.weekday())).isoformat()
        mine, total = await asyncio.gather(
            self.database.fetchone(
                "SELECT COUNT(*) AS count FROM raffle_tickets WHERE user_id = ? AND week_key = ?",
                (str(user_id), week_start),
            ),
            self.database.fetchone(
                "SELECT COUNT(*) AS count FROM raffle_tickets WHERE week_key = ?", (week_start,)
            ),
        )
        return {
            "tickets": int(_get(mine, "count", default=0) or 0),
            "total_tickets": int(_get(total, "count", default=0) or 0),
        }

    async def draw_raffle(self, draw_date: date) -> object:
        # The raffle domain reads the immutable weekly prize configuration.
        return await self.raffle.draw_sunday(draw_date)

    async def enqueue_staff_alert(
        self,
        *,
        alert_type: str,
        aggregate_id: str,
        payload: Mapping[str, Any],
        dedupe_key: str,
    ) -> object:
        return await self.outbox.enqueue(
            "staff.alert",
            alert_type,
            aggregate_id,
            payload,
            dedupe_key=dedupe_key,
        )

    async def enqueue_stale_application_reminders(self, *, now: datetime) -> int:
        if self.database is None:
            raise RuntimeError("application reminders require the database adapter")
        cutoff = (now.astimezone(UTC) - timedelta(hours=12)).isoformat().replace(
            "+00:00", "Z"
        )
        rows = await self.database.fetchall(
            """
            SELECT application_id, applicant_user_id, submitted_at
            FROM applications
            WHERE status = 'new' AND submitted_at <= ?
            ORDER BY submitted_at, application_id
            """,
            (cutoff,),
        )
        for row in rows:
            application_id = str(_get(row, "application_id", default=""))
            await self.outbox.enqueue(
                "staff.alert",
                "application",
                application_id,
                {
                    "reason": "application_unclaimed_12h",
                    "application_id": application_id,
                    "applicant_user_id": int(
                        _get(row, "applicant_user_id", default=0) or 0
                    ),
                    "submitted_at": str(_get(row, "submitted_at", default="")),
                },
                dedupe_key=f"application:{application_id}:12h-reminder",
            )
        return len(rows)

    async def submit_application(self, draft: ApplicationDraft) -> object:
        personal_data = {
            "guild_id": draft.guild_id,
            "answers": dict(draft.answers),
            "started_at": draft.started_at.isoformat(),
        }
        if draft.image_bytes:
            personal_data["image"] = {
                "filename": draft.image_name,
                "content_type": draft.image_content_type,
                "size": len(draft.image_bytes),
                "sha256": hashlib.sha256(draft.image_bytes).hexdigest(),
                "base64": base64.b64encode(draft.image_bytes).decode("ascii"),
            }
        elif draft.image_path:
            personal_data["image"] = {
                "filename": draft.image_name,
                "content_type": draft.image_content_type,
                "size": int(draft.image_size or 0),
            }
        try:
            draft_id = getattr(draft, "discord_draft_id", None)
            if draft_id:
                return await self.applications.submit(
                    draft.owner_id, personal_data,
                    discord_draft_id=draft_id, discord_draft_guild_id=draft.guild_id,
                    return_case_id=draft.return_case_id, return_joined_at=draft.return_joined_at,
                )
            return await self.applications.submit(draft.owner_id, personal_data)
        finally:
            draft.image_bytes = b""

    async def next_application_submission_at(self, user_id: int) -> datetime | None:
        return await self.applications.next_submission_at(user_id)

    async def get_application(self, application_id: str) -> object | None:
        method = getattr(self.applications, "get", None) or getattr(
            self.applications, "get_application", None
        )
        if method is None:
            raise RuntimeError("application adapter has no get method")
        try:
            return await method(application_id, include_personal=True)
        except TypeError:
            return await method(application_id)

    async def prior_application_submissions(self, application_id: str) -> Sequence[object]:
        return await self.applications.prior_submissions(application_id)

    async def latest_application_for_user(self, user_id: int) -> object | None:
        if self.database is None:
            raise RuntimeError("application status requires the database adapter")
        row = await self.database.fetchone(
            """
            SELECT application_id FROM applications
            WHERE applicant_user_id = ? ORDER BY submitted_at DESC, rowid DESC LIMIT 1
            """,
            (int(user_id),),
        )
        if row is None:
            return None
        application_id = str(_get(row, "application_id", default=""))
        method = getattr(self.applications, "get", None) or getattr(
            self.applications, "get_application", None
        )
        if method is None:
            raise RuntimeError("application adapter has no get method")
        try:
            return await method(application_id, include_personal=False)
        except TypeError:
            return await method(application_id)

    async def claim_application(
        self, application_id: str, actor_id: int, *, allow_restricted_return_decision: bool = False,
    ) -> object:
        return await self.applications.claim(
            application_id, actor_id, allow_return_review=True,
            allow_restricted_return_decision=allow_restricted_return_decision,
        )

    async def transition_application(
        self,
        application_id: str,
        status: str,
        actor_id: int,
        *,
        reason: str = "",
        role_grant_receipt: str | None = None,
        expected_version: int | None = None,
        allow_restricted_return_decision: bool | None = None,
    ) -> object:
        return_permissions = {} if allow_restricted_return_decision is None else {
            "allow_return_review": True, "allow_restricted_return_decision": allow_restricted_return_decision,
        }
        return await self.applications.transition(
            application_id,
            status,
            actor_user_id=actor_id,
            public_reason=reason or None,
            role_grant_receipt=role_grant_receipt,
            expected_version=expected_version,
            **return_permissions,
        )

    async def pending_activity_closure_date(self, through: date) -> date | None:
        return await self.activity.pending_closure_date(through)

    async def settle_day(self, activity_date: date) -> Sequence[object]:
        return await self.activity.settle_day(activity_date, scheduled=True)

    async def issue_daily_ticket(self, user_id: int, activity_date: date, *, eligible: bool) -> object:
        return await self.raffle.issue_daily_ticket(
            str(user_id), activity_date, eligible=eligible
        )

    async def finish_activity_closure(self, activity_date: date) -> None:
        day = activity_date.isoformat()
        await self.activity.database.execute(
            "DELETE FROM activity_pending_closures WHERE activity_date=? "
            "AND EXISTS (SELECT 1 FROM activity_settlements WHERE activity_date=?)",
            (day, day),
        )

    async def claim_outbox(self, *, limit: int) -> Sequence[object]:
        return await self.outbox.claim_batch(limit=limit)

    async def claim_capture_outbox(self, *, limit: int) -> Sequence[object]:
        return await self.outbox.claim_batch(limit=limit, capture_only=True)

    async def mark_outbox_sent(self, message: object) -> object:
        return await self.outbox.mark_sent(
            str(_get(message, "message_id")), str(_get(message, "lock_token"))
        )

    async def mark_outbox_failed(self, message: object, error: str) -> object:
        return await self.outbox.mark_failed(
            str(_get(message, "message_id")), str(_get(message, "lock_token")), error
        )

    async def requeue_stale_outbox(self) -> int:
        return int(await self.outbox.requeue_stale())

    async def news_delivery_is_current(self, slug: str, version: int, *, published: bool) -> bool:
        if self.database is None:
            raise RuntimeError("news publication store is unavailable")
        current = await self.database.fetchone(
            "SELECT status, version FROM project_news WHERE slug = ?", (slug,),
        )
        if current is None:
            return False
        if published:
            return current["status"] == "published" and current["version"] == version
        # Editing an unpublished draft advances its version without queuing another removal.
        return current["status"] == "draft" and current["version"] >= version

    async def get_news_delivery_receipt(self, slug: str) -> object | None:
        if self.database is None:
            return None
        return await self.database.fetchone(
            """
            SELECT slug, discord_channel_id, discord_message_id, delivered_version
            FROM news_delivery_receipts WHERE slug = ?
            """,
            (slug,),
        )

    async def save_news_delivery_receipt(
        self,
        slug: str,
        *,
        channel_id: int,
        message_id: int,
        version: int,
    ) -> object:
        if self.database is None:
            return None
        if not slug or min(channel_id, message_id, version) <= 0:
            raise ValueError("news delivery receipt fields are invalid")
        now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        return await self.database.execute(
            """
            INSERT INTO news_delivery_receipts(
                slug, discord_channel_id, discord_message_id, delivered_version, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                discord_channel_id = excluded.discord_channel_id,
                discord_message_id = excluded.discord_message_id,
                delivered_version = excluded.delivered_version,
                updated_at = excluded.updated_at
            WHERE excluded.delivered_version >= news_delivery_receipts.delivered_version
            """,
            (slug, channel_id, message_id, version, now),
        )

    async def delete_news_delivery_receipt(self, slug: str) -> object:
        if self.database is None:
            return None
        return await self.database.execute(
            "DELETE FROM news_delivery_receipts WHERE slug = ?", (slug,)
        )

    async def append_audit_event(
        self,
        *,
        actor_user_id: int | str | None,
        action: str,
        target_type: str,
        target_id: str,
        detail: Mapping[str, Any] | None = None,
    ) -> str:
        if self.database is None:
            raise RuntimeError("audit database is unavailable")
        event_id = uuid.uuid4().hex
        created_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        safe_detail = sanitize_audit_detail(dict(detail or {}))
        await self.database.execute(
            """
            INSERT INTO web_audit_events(
                event_id, actor_user_id, action, target_type, target_id,
                detail_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                None if actor_user_id is None else str(actor_user_id),
                str(action)[:80],
                str(target_type)[:80],
                str(target_id)[:160],
                json.dumps(safe_detail, ensure_ascii=False, separators=(",", ":")),
                created_at,
            ),
        )
        return event_id

    async def pending_audit_events(
        self, *, limit: int, application_events: bool = False
    ) -> Sequence[object]:
        if self.database is None:
            return []
        rows = await self.database.fetchall(
            """
            SELECT e.event_id, e.actor_user_id, e.action, e.target_type,
                   e.target_id, e.detail_json, e.created_at,
                   a.application_id AS stored_application_id, a.applicant_user_id,
                   a.submitted_at AS application_submitted_at
            FROM web_audit_events AS e
            LEFT JOIN discord_audit_delivery_receipts AS r
              ON r.event_id = e.event_id
            LEFT JOIN applications AS a
              ON e.target_type = 'application' AND a.application_id = e.target_id
            WHERE r.event_id IS NULL AND e.action <> 'application_view'
              AND (e.target_type = 'application') = ?
            ORDER BY e.created_at ASC, e.event_id ASC
            LIMIT ?
            """,
            (int(application_events), max(1, min(int(limit), 100))),
        )
        events: list[dict[str, Any]] = []
        for row in rows:
            event = dict(row)
            try:
                detail = json.loads(str(event.pop("detail_json") or "{}"))
            except (TypeError, json.JSONDecodeError):
                detail = {}
            event["detail"] = sanitize_audit_detail(detail)
            events.append(event)
        return events

    async def get_audit_delivery_receipt(self, event_id: str) -> object | None:
        if self.database is None:
            return None
        return await self.database.fetchone(
            """
            SELECT event_id, discord_channel_id, discord_message_id, delivered_at
            FROM discord_audit_delivery_receipts WHERE event_id = ?
            """,
            (event_id,),
        )

    async def save_audit_delivery_receipt(
        self, event_id: str, *, channel_id: int, message_id: int
    ) -> object:
        if self.database is None:
            raise RuntimeError("audit database is unavailable")
        if not event_id or min(int(channel_id), int(message_id)) <= 0:
            raise ValueError("audit delivery receipt fields are invalid")
        delivered_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        return await self.database.execute(
            """
            INSERT OR IGNORE INTO discord_audit_delivery_receipts(
                event_id, discord_channel_id, discord_message_id, delivered_at
            ) VALUES (?, ?, ?, ?)
            """,
            (event_id, int(channel_id), int(message_id), delivered_at),
        )


@dataclass(slots=True)
class _VoiceSession:
    channel_id: int
    category_id: int | None
    started_at: datetime
    participants: dict[int, VoiceParticipantSnapshot]


class VoiceStateTracker:
    """Turns Discord voice state changes into stable, idempotent intervals."""

    _WRITE_RETRY_DELAYS = (0.05, 0.20)

    def __init__(self, bot: "GodDynastyBot") -> None:
        self.bot = bot
        self.sessions: dict[int, _VoiceSession] = {}
        self._lock = asyncio.Lock()
        self._writer_lock = asyncio.Lock()
        self._pending: deque[VoiceIntervalEvent] = deque()
        self._recorded_count = 0
        self._family_role_observed_at: dict[int, datetime] = {}
        database = getattr(bot.services, "database", None)
        self._shutdown_spool = (
            VoiceShutdownSpool(database.path, int(bot.settings.guild_id)) if isinstance(database, Database) else None
        )
        self._shutdown_recovered = self._shutdown_spool is None
        self._frozen = False

    async def _replay_shutdown(self) -> None:
        spool = self._shutdown_spool
        while spool is not None and not self._shutdown_recovered:
            saved = await asyncio.to_thread(spool.load)
            if saved is None:
                self._shutdown_recovered = True
                return
            for event in saved.intervals:
                await retry_sqlite_lock(self.bot.services.record_voice_interval, event, retry_delays=self._WRITE_RETRY_DELAYS)
            if await asyncio.to_thread(spool.acknowledge, saved):
                self._shutdown_recovered = True
                LOG.info("GOD replayed %d saved voice intervals", len(saved.intervals))

    async def recover_before_settlement(self) -> None:
        if not self._shutdown_recovered:
            async with self._writer_lock:
                await self._replay_shutdown()

    async def _persist_through(self, queued_count: int) -> None:
        async with self._writer_lock:
            await self._replay_shutdown()
            while self._recorded_count < queued_count:
                # Keep the head until a write returns. After an ambiguous commit,
                # the same interval id makes retry safe for every participant.
                await retry_sqlite_lock(
                    self.bot.services.record_voice_interval, self._pending[0], retry_delays=self._WRITE_RETRY_DELAYS,
                )
                self._pending.popleft()
                self._recorded_count += 1

    def _allowed_channel_ids(self) -> frozenset[int]:
        configured = getattr(self.bot, "voice_activity_channel_ids", None)
        if configured is None:
            configured = getattr(self.bot.settings, "voice_activity_channel_ids", frozenset())
        return frozenset(int(value) for value in configured)

    @staticmethod
    def _closed_interval(
        session: _VoiceSession, ended_at: datetime
    ) -> VoiceIntervalEvent | None:
        # Voice storage is second-granular. Discord can emit multiple state
        # changes inside one second, so do not hand an interval that collapses
        # to identical epochs to ActivityService (it correctly rejects it).
        if int(ended_at.timestamp()) <= int(session.started_at.timestamp()):
            return None
        return VoiceIntervalEvent(
            interval_id=voice_interval_id(session.channel_id, session.started_at, ended_at),
            channel_id=session.channel_id,
            category_id=session.category_id,
            started_at=session.started_at,
            ended_at=ended_at,
            participants=tuple(session.participants.values()),
        )

    def _participant(
        self, member: object, state: object, channel: object
    ) -> VoiceParticipantSnapshot:
        channel_id = int(getattr(channel, "id", 0) or 0)
        category_id = getattr(channel, "category_id", None)
        guild = getattr(member, "guild", None)
        guild_afk_channel = getattr(guild, "afk_channel", None)
        guild_afk_id = int(getattr(guild_afk_channel, "id", 0) or 0)
        configured_afk_id = int(self.bot.settings.afk_channel_id or 0)
        known_afk_ids = {value for value in (guild_afk_id, configured_afk_id) if value}
        channel_name = str(getattr(channel, "name", "") or "").casefold()
        # The guild setting is authoritative. Name fallback is deliberately
        # conservative when neither Discord nor config exposes an AFK id.
        is_afk = channel_id in known_afk_ids or (
            not known_afk_ids and ("afk" in channel_name or "афк" in channel_name)
        )
        return VoiceParticipantSnapshot(
            user_id=int(getattr(member, "id", 0) or 0),
            has_family_role=self.bot.access.is_member(member),
            is_bot=bool(getattr(member, "bot", False)),
            is_afk=is_afk,
            is_waiting=channel_id in self.bot.settings.waiting_channel_ids,
            is_interview=(
                channel_id in self.bot.settings.interview_channel_ids
                or (category_id is not None and category_id in self.bot.settings.interview_category_ids)
            ),
            self_muted=bool(getattr(state, "self_mute", False)),
            self_deafened=bool(getattr(state, "self_deaf", False)),
            server_muted=bool(getattr(state, "mute", False)),
            server_deafened=bool(getattr(state, "deaf", False)),
        )

    async def bootstrap(self, guild: object, *, now: datetime | None = None) -> None:
        timestamp = now or datetime.now(UTC)
        allowed_channels = self._allowed_channel_ids()
        async with self._lock:
            if self._frozen:
                return
            self.sessions.clear()
            self._family_role_observed_at.clear()
            for channel in getattr(guild, "voice_channels", ()) or ():
                if int(getattr(channel, "id", 0) or 0) not in allowed_channels:
                    continue
                participants: dict[int, VoiceParticipantSnapshot] = {}
                for member in getattr(channel, "members", ()) or ():
                    state = getattr(member, "voice", None)
                    if state is not None:
                        participants[int(member.id)] = self._participant(member, state, channel)
                        self._family_role_observed_at[int(member.id)] = timestamp
                self.sessions[int(channel.id)] = _VoiceSession(
                    channel_id=int(channel.id),
                    category_id=getattr(channel, "category_id", None),
                    started_at=timestamp,
                    participants=participants,
                )

    async def observe_family_role(
        self, member: object, *, now: datetime, request_started_at: datetime | None = None,
    ) -> None:
        """Split the tracked voice interval at an authoritative family role observation."""
        member_id = int(getattr(member, "id", 0) or 0)
        async with self._lock:
            observed_at = self._family_role_observed_at.get(member_id)
            if observed_at is None or now < observed_at:
                return
            if request_started_at is not None and observed_at >= request_started_at:
                # A Gateway observation or an entry into voice supersedes the in-flight REST read.
                return
            has_family_role = self.bot.access.is_member(member)
            self._family_role_observed_at[member_id] = now
            for session in self.sessions.values():
                participant = session.participants.get(member_id)
                if participant is None or participant.has_family_role == has_family_role:
                    continue
                boundary = max(now, session.started_at)
                event = self._closed_interval(session, boundary)
                if event is not None:
                    self._pending.append(event)
                session.started_at = boundary
                session.participants[member_id] = replace(participant, has_family_role=has_family_role)

    async def update(
        self,
        member: object,
        before: object,
        after: object,
        *,
        now: datetime | None = None,
    ) -> list[VoiceIntervalEvent]:
        before_channel = getattr(before, "channel", None)
        after_channel = getattr(after, "channel", None)
        affected = {
            int(channel.id)
            for channel in (before_channel, after_channel)
            if channel is not None
            and getattr(channel, "id", None)
            and int(channel.id) in self._allowed_channel_ids()
        }
        if not affected:
            return []
        closed: list[VoiceIntervalEvent] = []
        async with self._lock:
            if self._frozen:
                return []
            # Capture processing time only after acquiring the lock. Otherwise
            # an update queued behind bootstrap can carry a timestamp older
            # than the session bootstrap just created.
            timestamp = now or datetime.now(UTC)
            next_participants: dict[int, dict[int, VoiceParticipantSnapshot]] = {}
            metadata: dict[int, int | None] = {}
            boundaries: dict[int, datetime] = {}
            for channel_id in affected:
                session = self.sessions.get(channel_id)
                next_participants[channel_id] = dict(session.participants) if session else {}
                metadata[channel_id] = session.category_id if session else None
                boundary = (
                    max(timestamp, session.started_at) if session is not None else timestamp
                )
                boundaries[channel_id] = boundary
                if session is not None:
                    event = self._closed_interval(session, boundary)
                    if event is not None:
                        closed.append(event)
            member_id = int(getattr(member, "id", 0) or 0)
            previous = None
            if before_channel is not None and int(before_channel.id) in affected:
                previous = next_participants[int(before_channel.id)].pop(member_id, None)
                metadata[int(before_channel.id)] = getattr(before_channel, "category_id", None)
            if after_channel is not None and int(after_channel.id) in affected:
                participants = next_participants[int(after_channel.id)]
                tracked = previous or participants.get(member_id)
                participant = self._participant(member, after, after_channel)
                if tracked is not None:
                    # A voice event can carry older cached roles than a verified role read.
                    participant = replace(participant, has_family_role=tracked.has_family_role)
                participants[member_id] = participant
                self._family_role_observed_at.setdefault(member_id, timestamp)
                metadata[int(after_channel.id)] = getattr(after_channel, "category_id", None)
            else:
                self._family_role_observed_at.pop(member_id, None)
            self._pending.extend(closed)
            for channel_id in affected:
                self.sessions[channel_id] = _VoiceSession(
                    channel_id=channel_id,
                    category_id=metadata[channel_id],
                    started_at=boundaries[channel_id],
                    participants=next_participants[channel_id],
                )
            queued_count = self._recorded_count + len(self._pending)
        await self._persist_through(queued_count)
        return closed

    async def checkpoint(self, *, now: datetime | None = None) -> list[VoiceIntervalEvent]:
        """Persist open intervals while keeping every live session active."""
        events: list[VoiceIntervalEvent] = []
        async with self._lock:
            if self._frozen:
                raise RuntimeError("GOD voice activity is shutting down")
            timestamp = now or datetime.now(UTC)
            for channel_id, session in tuple(self.sessions.items()):
                boundary = max(timestamp, session.started_at)
                event = self._closed_interval(session, boundary)
                if event is not None:
                    events.append(event)
                    self._pending.append(event)
                self.sessions[channel_id] = _VoiceSession(
                    channel_id=session.channel_id,
                    category_id=session.category_id,
                    started_at=boundary,
                    participants=dict(session.participants),
                )
            queued_count = self._recorded_count + len(self._pending)
        await self._persist_through(queued_count)
        return events

    async def flush(self, *, now: datetime | None = None) -> list[VoiceIntervalEvent]:
        async with self._lock:
            self._frozen = True
            timestamp = now or datetime.now(UTC)
            events = [
                event
                for session in self.sessions.values()
                if (event := self._closed_interval(session, timestamp)) is not None
            ]
            self._pending.extend(events)
            self.sessions.clear()
            self._family_role_observed_at.clear()
            queued_count = self._recorded_count + len(self._pending)
            pending = tuple(self._pending)
        # Persist even the in-flight head before waiting for SQLite. A slow
        # commit can consume the entire service stop timeout.
        spool = self._shutdown_spool
        saved = None
        if spool is not None and pending:
            try:
                saved = await asyncio.to_thread(spool.preserve, pending)
            except (OSError, RuntimeError):
                LOG.error("GOD could not save %d pending voice intervals during shutdown", len(pending))
        await self._persist_through(queued_count)
        if spool is not None and saved is not None:
            await asyncio.to_thread(spool.acknowledge, saved)
        return events


@dataclass(frozen=True, slots=True)
class BootstrapPlanItem:
    target: str
    action: str
    detail: str


def _bound_system_channel(guild: discord.Guild, blueprint: ChannelBlueprint) -> discord.TextChannel | None:
    channel_id = APPROVED_CHANNEL_IDS[blueprint.key]
    if channel_id is None:
        return None
    if blueprint.key == "raffle":
        from .giveaways_discord import GIVEAWAY_CHANNEL_NAMES

        names = GIVEAWAY_CHANNEL_NAMES
    else:
        names = {blueprint.name}
    # A name alone never selects a destination. Ambiguous names also block setup.
    matches = [channel for channel in guild.channels if channel.id == channel_id or channel.name in names]
    if len(matches) != 1:
        return None
    channel = matches[0]
    if (channel.id != channel_id or channel.name not in names or channel.guild.id != guild.id
            or not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text):
        return None
    return channel


def plan_channel_bootstrap(guild: discord.Guild) -> list[BootstrapPlanItem]:
    """Describe existing destinations only. Never infer IDs or create channels."""
    plan: list[BootstrapPlanItem] = []
    for blueprint in APPROVED_CHANNELS:
        if APPROVED_CHANNEL_IDS[blueprint.key] is None:
            action = "skip"
        elif _bound_system_channel(guild, blueprint) is not None:
            action = "reuse"
        else:
            action = "conflict"
        plan.append(BootstrapPlanItem(blueprint.key, action, blueprint.name))
    return plan


class GodDynastyBot(commands.Bot):
    def __init__(
        self,
        settings: Settings,
        services: BotServiceAdapter,
        *,
        access: DiscordAccessPolicy | None = None,
        status_provider: SystemStatusProvider
        | Callable[[], Awaitable[Mapping[str, object]] | Mapping[str, object]]
        | None = None,
    ) -> None:
        moderation_enabled = bool(
            not settings.shadow_mode and getattr(settings, "operations_channel_id", None)
            and (getattr(settings, "moderation_all_channels", False) or getattr(settings, "moderation_channel_ids", ()))
        )
        media_enabled = bool(not settings.shadow_mode and (
            getattr(settings, "capture_replays_channel_id", None) or getattr(settings, "marathon_channel_id", None)
        ))
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=build_intents(
                server_audit=bool(settings.community_log_channel_id and not settings.shadow_mode),
                report_presence=bool(getattr(settings, "report_presence_enabled", False) and not settings.shadow_mode),
                automod_receipts=bool(moderation_enabled and getattr(settings, "moderation_rule_ids", ())),
                scoped_moderation=bool(
                    getattr(settings, "moderation_warn_on_text", False) and moderation_enabled
                    or media_enabled
                ),
            ),
            help_command=None,
        )
        self.settings = settings
        self.services = services
        self.access = access or DiscordAccessPolicy.from_settings(settings)
        self.status_provider = status_provider
        self.guild_object = discord.Object(id=int(settings.guild_id))
        self.review_view = ApplicationReviewView(self, guild_id=settings.guild_id)
        self.legacy_review_view = ApplicationReviewView(self, public_base_url=settings.public_base_url, legacy=True)
        self._application_ticket_delivery_lock = asyncio.Lock()
        self._application_acceptance_locks = tuple(asyncio.Lock() for _ in range(64))
        self._family_departure_after_user_id = 0
        self.application_entry_view = ApplicationEntryView(
            self, capture_access=self.capture_access_enabled,
        )
        self.bonuses_view = BonusesPanelView(self)
        self.raffle_view = RafflePanelView(self)
        self.status_view = StatusPanelView(self)
        self.voice_tracker = VoiceStateTracker(self)
        self.assistant = None
        self.workspace_model = None
        self.moderation_desk = None
        self.event_timeline = None
        self._cog_added = False
        self._last_daily_day: date | None = None
        self._pending_text_activity: dict[int, dict[str, TextActivityEvent]] = {}
        self._pending_text_activity_count = 0
        self._text_activity_in_flight: dict[int, TextActivityEvent] = {}
        database = getattr(services, "database", None) if not settings.shadow_mode else None
        self._text_activity_spool = (
            TextShutdownSpool(database.path, int(settings.guild_id)) if isinstance(database, Database) else None
        )
        self._saved_text_activity: SavedTextEvents | None = None
        self._saved_text_activity_pending: set[str] = set()
        self._text_activity_restored = self._text_activity_spool is None
        if self._text_activity_spool is not None:
            try:
                self._restore_text_activity(self._text_activity_spool.load())
            except (OSError, TextShutdownSpoolError) as error:
                LOG.error("GOD deferred text activity journal is unavailable (%s)", type(error).__name__)
        self._next_outbox_reclaim = 0.0
        self._next_audit_progress = 0.0
        self._last_audit_delivery = None
        self._audit_destinations_ready = False
        self._last_raffle_week: date | None = None
        self._closing = False
        self._status_session_ws: object | None = None
        self._panel_update_lock = asyncio.Lock()
        self._interview_kick_dm_until: dict[int, float] = {}
        self._application_command_mention = "`/заявка`"
        if not self.text_activity_channel_ids:
            LOG.warning("GOD_TEXT_ACTIVITY_CHANNEL_IDS is empty; text activity is disabled")
        if not self.voice_activity_channel_ids:
            LOG.warning("GOD_VOICE_ACTIVITY_CHANNEL_IDS is empty; voice activity is disabled")

    @property
    def diagnostic_only(self) -> bool:
        """True when Discord may be observed but no persistent writes are allowed."""

        return bool(getattr(self.settings, "shadow_mode", False))

    @property
    def capture_access_enabled(self) -> bool:
        return not self.diagnostic_only and bool(
            APPLICATION_ENTRY_CHANNEL_ID and PANEL_ID and getattr(self.settings, "capt_role_id", None)
            and len(getattr(self.settings, "capt_voice_channel_ids", ())) == 2
        )

    @property
    def text_activity_channel_ids(self) -> frozenset[int]:
        return frozenset(
            int(value)
            for value in getattr(self.settings, "text_activity_channel_ids", frozenset())
        )

    @property
    def voice_activity_channel_ids(self) -> frozenset[int]:
        return frozenset(
            int(value)
            for value in getattr(self.settings, "voice_activity_channel_ids", frozenset())
        )

    @property
    def news_channel_id(self) -> int:
        return int(getattr(self.settings, "news_channel_id", NEWS_CHANNEL_ID))

    async def setup_hook(self) -> None:
        if self.diagnostic_only:
            # Shadow is a strict read-only admission mode. Do not register views
            # or commands that could accept stale interactions, sync application
            # commands, touch outbox state, or start any writer loop.
            LOG.warning(
                "GOD Discord bot started in read-only diagnostic mode; "
                "commands, persistent views, and writer workers are disabled"
            )
            return
        draft_interactions = ApplicationDraftInteractions(
            guild_id=self.settings.guild_id,
            store=getattr(self.services, "application_drafts", None),
            submit_callback=self._submit_application_draft_session,
            recruiter_validator=self._validate_application_recruiter,
            public_base_url=self.settings.public_base_url,
            recover_receipt=self._recover_application_draft_receipt,
        )
        self.add_listener(draft_interactions.handle, "on_interaction")
        self.add_listener(self.review_view.handle_unavailable_modal, "on_interaction")
        self.add_listener(self.review_view.handle_unavailable_interview, "on_interaction")
        self.add_view(self.legacy_review_view)
        self.add_view(self.review_view)
        if APPLICATION_ENTRY_CHANNEL_ID and PANEL_ID:
            self.add_view(self.application_entry_view, message_id=PANEL_ID)
        self.add_view(self.bonuses_view)
        self.add_view(self.raffle_view)
        self.add_view(self.status_view)
        if not self._cog_added:
            await self.add_cog(GodDynastyCommands(self), guilds=[self.guild_object])
            await self._setup_god_workspace()
            if self.settings.community_log_channel_id:
                if not isinstance(self.services, CoreServicesAdapter):
                    raise RuntimeError("community logs require the durable outbox")
                await self.add_cog(CommunityLog(
                    self,
                    outbox=self.services.outbox,
                    logo_url=self._site_url("/god-plus-logo.jpg"),
                    guild_id=self.settings.guild_id,
                    channel_id=self.settings.community_log_channel_id,
                    family_role_id=self.settings.member_role_id,
                    reader_ids=self.access.leadership_role_ids | self.access.superadmin_user_ids,
                    categories=frozenset({"members", "voice", "audit", "messages", "interactions"}),
                    legacy_logger_id=LEGACY_LOGGER_ID,
                    timeline=self.event_timeline,
                    excluded_channel_ids=(
                        self.settings.applications_category_id,
                        self.settings.applications_channel_id,
                        self.settings.application_log_channel_id or 0,
                        self.settings.audit_channel_id,
                        self.settings.majestic_family_log_channel_id or 0,
                        self.settings.capture_replays_channel_id or 0,
                    ),
                ))
            if isinstance(self.services, CoreServicesAdapter) and self.services.database is not None:
                from .discord_access import DiscordAccessChanges
                from .family_report_discord import FamilyReportCog
                from .family_leave import LeaveStore
                from .family_leave_discord import LeaveCog
                from .family_reports import FamilyReports
                from .gatherings_discord import GatheringDiscord
                from .giveaways import GiveawayService
                from .giveaways_discord import GiveawayDiscord
                from .manual_role_grant_discord import ManualRoleGrantNotices

                await self.add_cog(DiscordAccessChanges(self.services.database, self.settings))
                await self.add_cog(ManualRoleGrantNotices(
                    self, guild_id=self.settings.guild_id, recipient_id=self.settings.superadmin_user_id,
                    database=self.services.database, outbox=self.services.outbox,
                ))
                await self.add_cog(GatheringDiscord(self, self.settings, self.services.database))
                await self.add_cog(LeaveCog(
                    self, LeaveStore(self.services.database, self.settings), self.settings, LEAVE_CHANNEL_ID,
                ))
                await self.add_cog(GiveawayDiscord(
                    self, self.settings, self.services.database,
                    GiveawayService(self.services.database, self.services.outbox),
                    default_channel_id=APPROVED_CHANNEL_IDS["raffle"],
                ))
                await self.add_cog(FamilyReportCog(
                    self,
                    FamilyReports(self.services.database, self.services.applications.cipher, timezone=self.settings.timezone),
                    self.services.activity,
                    guild_id=self.settings.guild_id,
                    family_role_id=self.settings.member_role_id,
                    recruiter_role_id=self.settings.recruiter_role_id,
                    birthday_channel_id=self.settings.birthday_channel_id,
                    birthday_calendar_url=self._site_url("/birthdays") if self.settings.birthday_channel_id else None,
                    voice_ids=self.voice_activity_channel_ids,
                    presence_enabled=self.settings.report_presence_enabled,
                ))
                if self.settings.family_roster_channel_id or self.settings.family_blacklist_channel_id:
                    from .family_roster import FamilyRosterCog

                    await self.add_cog(FamilyRosterCog(
                        self, self.services.database, self.services.applications.cipher, self.settings,
                    ))
                from .member_identity_discord import MemberIdentityCog

                await self.add_cog(MemberIdentityCog(
                    self, self.services.applications.identities, self.settings,
                ), guilds=[self.guild_object])
                await self.add_cog(GuestNicknameCog(
                    self, guild_id=self.settings.guild_id, family_role_id=self.settings.member_role_id,
                    guest_role_id=self.settings.guest_nickname_role_id,
                ))
                majestic_channel_id = self.settings.majestic_family_log_channel_id
                if majestic_channel_id is not None and self.settings.majestic_family_snapshot_path is not None:
                    from .majestic_discord import MajesticFamilyLog
                    from .majestic_journal import MajesticJournalStore

                    await self.add_cog(MajesticFamilyLog(
                        self, self.settings, MajesticJournalStore(
                            self.services.database, self.services.applications.cipher,
                            outbox=self.services.outbox,
                            destination=(self.settings.guild_id, majestic_channel_id),
                        ),
                        identities=self.services.applications.identities,
                    ))
                if self.settings.majestic_family_snapshot_path is not None:
                    from .majestic_departure import MajesticFamilyDeparture
                    from .majestic_history import MajesticHistoryStore
                    from .majestic_presence import MajesticPresenceCog, MajesticPresenceStore
                    from .majestic_roster_link_discord import MajesticRosterLinkCog
                    from .majestic_roster_links import RosterLinkStore
                    from .member_identity import MemberIdentityStore

                    await self.add_cog(MajesticRosterLinkCog(
                        self, self.settings, RosterLinkStore(
                            self.services.database, self.settings, self.services.applications.identities, self.services.outbox,
                        ),
                    ))
                    await self.add_cog(MajesticPresenceCog(
                        self, self.settings, MajesticPresenceStore(
                            self.services.database, self.services.applications.cipher, self.services.outbox,
                        ),
                    ))
                    await self.add_cog(MajesticFamilyDeparture(
                        self, self.settings, self.services.database,
                        MemberIdentityStore(self.services.database, self.services.applications.cipher,
                                                   application_guild_id=self.services.applications.identity_guild_id),
                        MajesticHistoryStore(self.services.database, self.services.applications.cipher),
                        self.services.outbox,
                    ))
                    from .majestic_departure_review_discord import DepartureReviewDiscord

                    await self.add_cog(DepartureReviewDiscord(
                        self, self.settings, self.services.database, self.services.outbox,
                    ), guilds=[self.guild_object])
                    if self.settings.majestic_roster_roles_mode != "disabled":
                        from .majestic_roster_roles import MajesticRosterRoles

                        await self.add_cog(MajesticRosterRoles(
                            self, self.settings, self.services.database, self.services.applications.identities,
                        ))
                if self.settings.capture_replays_channel_id is not None:
                    from .capture_replay_discord import CaptureReplayDiscord
                    from .capture_replays import CaptureReplayStore
                    from .majestic_family_members import MEMBERS_FILE_NAME

                    snapshot = self.settings.majestic_family_snapshot_path
                    await self.add_cog(CaptureReplayDiscord(
                        self,
                        self.services.database,
                        CaptureReplayStore(
                            self.services.database, self.services.applications.cipher, self.services.outbox,
                            snapshot.with_name(MEMBERS_FILE_NAME) if snapshot else None,
                            source_timezone=self.settings.majestic_collector_timezone,
                            public_origin=self.settings.public_base_url,
                        ),
                    ))
                if self.settings.capture_results_channel_id is not None:
                    from .capture_results_discord import CaptureResultsDiscord

                    await self.add_cog(CaptureResultsDiscord(self, self.settings, self.services.database))
                if (marathon_channel_id := getattr(self.settings, "marathon_channel_id", None)) is not None:
                    from .god_marathon import GodMarathon
                    from .god_marathon_discord import GodMarathonDiscord
                    from .operation_marathon import OperationMarathon
                    from .operation_marathon_discord import OperationMarathonDiscord

                    marathon = GodMarathonDiscord(
                        self,
                        GodMarathon(self.services.database, self.settings.guild_id, self.services.activity),
                        guild_id=self.settings.guild_id,
                        channel_id=marathon_channel_id,
                        family_role_id=self.settings.member_role_id,
                    )
                    await self.add_cog(marathon)
                    await self.add_cog(OperationMarathonDiscord(
                        marathon, OperationMarathon(
                            self.services.database, self.settings.guild_id, marathon_channel_id,
                            self.services.applications.cipher,
                        ),
                    ))
                    LOG.info("GOD marathon listener registered for channel %s", marathon_channel_id)
            self._cog_added = True
        # This is intentionally guild-only; no global sync is performed.
        synced_commands = await self.tree.sync(guild=self.guild_object)
        application_command = next(
            (command for command in synced_commands if command.name == "заявка"), None
        )
        if application_command is not None:
            self._application_command_mention = str(
                getattr(application_command, "mention", self._application_command_mention)
            )
        try:
            await self.services.requeue_stale_outbox()
        except sqlite3.OperationalError as error:
            if not _sqlite_lock_contention(error):
                raise
            LOG.warning("GOD startup outbox recovery deferred until the worker is ready")
        if not self.outbox_worker.is_running():
            self.outbox_worker.start()
        if isinstance(self.services, CoreServicesAdapter) and not self.capture_outbox_worker.is_running():
            self.capture_outbox_worker.start()
        if not self.daily_worker.is_running():
            self.daily_worker.start()
        if not self.application_reminder_worker.is_running():
            self.application_reminder_worker.start()
        if not self.application_departure_worker.is_running():
            self.application_departure_worker.start()
        if (isinstance(self.services, CoreServicesAdapter) and self.services.database is not None
                and not self.family_departure_worker.is_running()):
            self.family_departure_worker.start()
        if not self.application_ticket_cleanup_worker.is_running():
            self.application_ticket_cleanup_worker.start()
        if not self.system_status_worker.is_running():
            self.system_status_worker.start()
        if not self.audit_delivery_worker.is_running():
            self.audit_delivery_worker.start()

    async def _setup_god_workspace(self) -> None:
        from .assistant import LocalModel
        from .assistant_discord import AssistantDiscord
        from .event_timeline import EventTimeline

        settings = self.settings
        model = None
        if getattr(settings, "assistant_model_url", None):
            try:
                model = LocalModel(settings.assistant_model_url, settings.assistant_model_name)
            except ValueError:
                LOG.warning("GOD model excluded by invalid local endpoint configuration")
        self.workspace_model = model
        if getattr(settings, "assistant_channel_id", None) is not None:
            self.assistant = AssistantDiscord(self, channel_id=settings.assistant_channel_id,
                                             rules_path=settings.assistant_corpus_path, model=model,
                                             mention_channel_ids=getattr(settings, "assistant_mention_channel_ids", ()))
            self.add_view(self.assistant.panel_view)
        if not isinstance(self.services, CoreServicesAdapter) or self.services.database is None:
            return
        database = self.services.database
        self.event_timeline = EventTimeline(database)
        if getattr(settings, "operations_channel_id", None) is None:
            return

        from .family_reports import FamilyReports
        from .moderation import ModerationDesk
        from .operations import OperationsService
        from .operations_discord import OperationsDashboardCog

        if getattr(settings, "moderation_all_channels", False) or getattr(settings, "moderation_channel_ids", ()):
            self.moderation_desk = ModerationDesk(
                self, database, self.event_timeline, staff_channel_id=settings.operations_channel_id,
                watched_channels=settings.moderation_channel_ids, rule_ids=settings.moderation_rule_ids,
                watch_all_channels=getattr(settings, "moderation_all_channels", False),
                model=model, warn_on_text=settings.moderation_warn_on_text,
            )
            recovered = await self.moderation_desk.recover_interrupted_actions()
            if recovered:
                LOG.info("GOD moderation actions recovered for manual review: %s", recovered)
        facts = OperationsService(
            database, guild_id=settings.guild_id, activity=self.services.activity,
            reports=FamilyReports(database, self.services.applications.cipher, timezone=settings.timezone),
            timeline=self.event_timeline,
        )
        await self.add_cog(OperationsDashboardCog(
            self, channel_id=settings.operations_channel_id, facts=facts, model=model,
            open_moderation=self.moderation_desk.open if self.moderation_desk else None,
            can_review_channel=self.moderation_desk.can_review_channel if self.moderation_desk else None,
        ))

    async def ensure_assistant_panel(self, guild: discord.Guild) -> None:
        if self.assistant is None:
            return
        channel = guild.get_channel(self.assistant.channel_id)
        if not isinstance(channel, discord.TextChannel) or guild.me is None:
            return
        permissions = channel.permissions_for(guild.me)
        if not all((permissions.view_channel, permissions.read_message_history, permissions.send_messages,
                    permissions.embed_links, permissions.manage_messages)):
            LOG.warning("GOD assistant panel channel is unavailable")
            return
        marker = "god-assistant:v1"
        embed = self.assistant.panel_embed()
        embed.set_footer(text="GOD Dynasty", icon_url=f"{self._site_url('/god-plus-logo.jpg')}#{audit_delivery_fragment(marker)}")
        await self._upsert_panel_message(channel, marker=marker, embed=embed, view=self.assistant.panel_view)

    async def on_disconnect(self) -> None:
        self._status_session_ws = None

    async def on_resumed(self) -> None:
        self._status_session_ws = self.ws

    async def on_ready(self) -> None:
        self._status_session_ws = self.ws
        guild = self.get_guild(int(self.settings.guild_id))
        if guild is None:
            LOG.error("configured guild is unavailable", extra={"guild_id": self.settings.guild_id})
            return
        try:
            await self.voice_tracker.bootstrap(guild)
        except Exception:
            LOG.exception("failed to reconcile GOD voice activity")
        if not self.diagnostic_only:
            reconcilers = (
                ("system panels", self.ensure_system_panels),
                ("application entry panel", self.ensure_application_entry_panel),
                ("assistant panel", self.ensure_assistant_panel),
                ("active application controls", self.ensure_active_case_controls),
                ("interview voice access", self.ensure_interview_voice_access),
            )
            for surface, reconciler in reconcilers:
                try:
                    await reconciler(guild)
                except Exception:
                    LOG.exception("failed to reconcile GOD %s", surface)
        LOG.info("GOD Discord bot ready", extra={"guild_id": guild.id, "user_id": getattr(self.user, "id", None)})

    async def ensure_active_case_controls(self, guild: discord.Guild) -> None:
        if not isinstance(self.services, CoreServicesAdapter):
            return
        channels = [channel for channel in guild.text_channels
                    if channel.category_id == self.settings.applications_category_id
                    and APPLICATION_TICKET_TOPIC.fullmatch(channel.topic or "")]
        wanted_ids = {child.custom_id for child in self.review_view.children}
        for channel in sorted(channels, key=lambda item: item.id, reverse=True):
            app_id = channel.topic.removeprefix(APPLICATION_MARKER_PREFIX).split(";", 1)[0]
            try:
                async with asyncio.timeout(8), self._application_ticket_delivery_lock:
                    application = await self.services.applications.get(app_id)
                    if application is None or application.status not in ACTIVE_STATUSES or application.redacted_at:
                        continue
                    ticket = await self._verified_application_ticket(guild, application, expected_channel_id=channel.id)
                    if ticket is None:
                        continue
                    card = await self._find_application_review_message(ticket, app_id, history_limit=20)
                    if card is None:
                        continue
                    controls = [child for row in card.components for child in row.children]
                    has_duplicate_image = bool(getattr(card, "attachments", None)) and any(
                        getattr(getattr(embed, "image", None), "url", None)
                        for embed in getattr(card, "embeds", ())
                    )
                    if (len(controls) != len(wanted_ids)
                            or {getattr(child, "custom_id", None) for child in controls} != wanted_ids
                            or parse_application_review_version(card) != application.version or has_duplicate_image):
                        embed = await self._application_review_card(application)
                        current = await self.services.applications.get(app_id)
                        if (current is not None and current.status in ACTIVE_STATUSES and not current.redacted_at
                                and current.applicant_user_id == application.applicant_user_id
                                and current.version == application.version):
                            await card.edit(embed=embed, view=self.review_view, allowed_mentions=discord.AllowedMentions.none())
                        else:
                            continue
                    await retry_sqlite_lock(
                        self.services.applications.record_discord_ticket,
                        app_id, application.applicant_user_id, guild.id, ticket.id,
                        retry_delays=_OUTBOX_RECEIPT_RETRY_DELAYS,
                    )
            except (discord.HTTPException, OSError, RuntimeError, sqlite3.Error, PermissionError) as error:
                LOG.warning("GOD application controls check deferred for channel %s (%s)", channel.id, type(error).__name__)

    async def on_message(self, message: discord.Message) -> None:
        if self.diagnostic_only or self._closing:
            return
        guild = message.guild
        author = message.author
        if guild is None or guild.id != self.settings.guild_id:
            return
        if int(message.channel.id) in self.text_activity_channel_ids:
            event = TextActivityEvent(
                event_id=str(message.id),
                user_id=int(author.id),
                channel_id=int(message.channel.id),
                occurred_at=message.created_at,
                has_family_role=self.access.is_member(author),
                is_bot=bool(author.bot),
                is_webhook=message.webhook_id is not None,
            )
            try:
                if await self._record_text_activity(event):
                    await self._credit_live_activity(user_id=event.user_id)
            except Exception:
                LOG.exception("failed to record text activity", extra={"message_id": message.id})
        if self.moderation_desk is not None and await self.moderation_desk.on_message(message):
            return
        if self.assistant is not None:
            await self.assistant.on_message(message)

    async def _record_text_activity(self, event: TextActivityEvent) -> bool:
        if self._closing:
            return False
        if not event.has_family_role or event.is_bot or event.is_webhook:
            return await self.services.record_text_message(event)
        user_id = event.user_id
        if (
            not self._text_activity_restored
            or user_id in self._text_activity_in_flight
            or user_id in self._pending_text_activity
        ):
            self._defer_text_activity(event)
            return False
        self._text_activity_in_flight[user_id] = event
        try:
            scored = await self.services.record_text_message(event)
        except asyncio.CancelledError:
            if not self._closing:
                self._defer_text_activity(event)
            raise
        except sqlite3.OperationalError as error:
            if not _sqlite_lock_contention(error):
                raise
            if not self._pending_text_activity_count:
                LOG.warning("GOD text activity postponed until the next checkpoint")
            self._defer_text_activity(event)
            return False
        finally:
            del self._text_activity_in_flight[user_id]
        # Brief same-author overlap should still earn live credit when the writer is available.
        if user_id in self._pending_text_activity:
            return await self._retry_pending_text_activity(user_id=user_id) or scored
        return scored

    def _defer_text_activity(self, event: TextActivityEvent) -> None:
        pending = self._pending_text_activity.get(event.user_id, {})
        if event.event_id in pending or self._pending_text_activity_count >= _TEXT_ACTIVITY_RETRY_LIMIT:
            return
        self._pending_text_activity[event.user_id] = pending
        pending[event.event_id] = event
        self._pending_text_activity_count += 1
        if self._pending_text_activity_count == _TEXT_ACTIVITY_RETRY_LIMIT:
            LOG.error("GOD text activity retry buffer is full; further deferred events may be discarded")

    def _restore_text_activity(self, saved: SavedTextEvents | None) -> None:
        if saved is not None:
            for event in saved.events:
                queue = self._pending_text_activity.setdefault(event.user_id, {})
                if event.event_id not in queue:
                    self._pending_text_activity_count += 1
                queue[event.event_id] = event
            self._saved_text_activity_pending = {event.event_id for event in saved.events}
        self._saved_text_activity = saved
        self._text_activity_restored = True

    async def _retry_pending_text_activity(self, *, user_id: int | None = None) -> bool:
        if self._closing:
            return False
        spool = self._text_activity_spool
        if spool is not None and not self._text_activity_restored:
            try:
                saved = await asyncio.to_thread(spool.load)
            except (OSError, TextShutdownSpoolError) as error:
                LOG.error("GOD deferred text activity journal is unavailable (%s)", type(error).__name__)
                return False
            if self._closing:
                return False
            if not self._text_activity_restored:
                self._restore_text_activity(saved)
        pending = self._pending_text_activity
        queues = pending.values() if user_id is None else (pending.get(user_id, {}),)
        batch = sorted(
            (event for queue in queues for event in queue.values()),
            key=lambda event: (event.occurred_at, event.event_id),
        )
        scored = False
        blocked_authors: set[int] = set()
        for event in batch[:_TEXT_ACTIVITY_RETRY_BATCH]:
            if self._closing:
                return scored
            queue = pending.get(event.user_id, {})
            if event.event_id not in queue or event.user_id in blocked_authors:
                continue
            if event.user_id in self._text_activity_in_flight:
                # A skipped earlier event must keep its position while other authors are replayed.
                blocked_authors.add(event.user_id)
                continue
            self._text_activity_in_flight[event.user_id] = event
            try:
                scored = await self.services.record_text_message(event) or scored
            except sqlite3.OperationalError as error:
                if not _sqlite_lock_contention(error):
                    LOG.exception("GOD deferred text activity write failed")
                return scored
            except (ValueError, sqlite3.IntegrityError):
                LOG.exception("GOD deferred text activity rejected")
                if event.event_id in self._saved_text_activity_pending:
                    return scored
            except Exception:
                LOG.exception("GOD deferred text activity write failed")
                return scored
            finally:
                del self._text_activity_in_flight[event.user_id]
            del queue[event.event_id]
            self._pending_text_activity_count -= 1
            self._saved_text_activity_pending.discard(event.event_id)
            if not queue:
                del pending[event.user_id]
        saved = self._saved_text_activity
        if spool is not None and saved is not None and not self._saved_text_activity_pending and not self._closing:
            try:
                if await asyncio.to_thread(spool.acknowledge, saved):
                    self._saved_text_activity = None
            except (OSError, TextShutdownSpoolError) as error:
                LOG.error("GOD deferred text activity journal could not be acknowledged (%s)", type(error).__name__)
        return scored

    def _text_activity_waits_through(self, activity_date: date, timezone: ZoneInfo) -> bool:
        return not self._text_activity_restored or any(
            event.occurred_at.astimezone(timezone).date() <= activity_date
            for event in self._text_activity_in_flight.values()
        ) or any(
            event.occurred_at.astimezone(timezone).date() <= activity_date
            for queue in self._pending_text_activity.values() for event in queue.values()
        )

    async def on_automod_action(self, action: discord.AutoModAction) -> None:
        if self.moderation_desk is not None:
            await self.moderation_desk.on_automod(action)

    async def observe_voice_family_role(
        self, member: discord.Member, *, now: datetime | None = None, request_started_at: datetime | None = None,
    ) -> None:
        if not self.diagnostic_only and member.guild.id == self.settings.guild_id:
            await self.voice_tracker.observe_family_role(
                member, now=now or discord.utils.utcnow(), request_started_at=request_started_at,
            )

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if (isinstance(self.services, CoreServicesAdapter) and not self.diagnostic_only
                and not self.settings.shadow_mode and after.guild.id == self.settings.guild_id and not after.bot):
            had_role = self.settings.member_role_id in _role_ids(before)
            has_role = self.settings.member_role_id in _role_ids(after)
            if had_role != has_role:
                try:
                    if has_role and self.services.database is not None:
                        await observe_discord_presence(self.services.database, after, self.settings.member_role_id)
                    elif not has_role:
                        guild = self.get_guild(after.guild.id)
                        if guild is not None and not guild.unavailable:
                            current = await checked_discord_member(guild, after.id)
                            fresh_visit = joined_key(getattr(current, "joined_at", None))
                            event_visit = joined_key(getattr(after, "joined_at", None))
                            same_visit = same_discord_visit(fresh_visit, event_visit)
                            if current is not None and self.settings.member_role_id not in _role_ids(current):
                                if same_visit and self.services.database is not None:
                                    observed_at = datetime.now(UTC)
                                    if not await record_checked_family_role_loss(
                                        self.services.database, guild, current, self.settings.member_role_id, observed_at,
                                    ):
                                        await queue_family_role_loss_check(
                                            self.services.database, guild.id, current.id, getattr(current, "joined_at", None), observed_at,
                                        )
                except (discord.HTTPException, OSError, sqlite3.Error, TimeoutError, ValueError):
                    LOG.warning("GOD return role observation will be rechecked", exc_info=True)
        if self.access.is_member(before) != self.access.is_member(after):
            await self.observe_voice_family_role(after)

    async def on_member_join(self, member: discord.Member) -> None:
        if self.diagnostic_only or member.guild.id != self.settings.guild_id:
            return
        if (isinstance(self.services, CoreServicesAdapter) and self.services.database is not None
                and not self.settings.shadow_mode):
            try:
                await observe_discord_presence(self.services.database, member, self.settings.member_role_id)
            except (OSError, sqlite3.Error):
                LOG.warning("GOD return membership observation will be rechecked", exc_info=True)
        channel_id = self.settings.welcome_channel_id
        if channel_id is None:
            return
        try:
            await send_member_welcome(
                member,
                channel_id=channel_id,
                application_channel_id=APPLICATION_ENTRY_CHANNEL_ID,
                public_base_url=self.settings.public_base_url,
            )
        except discord.HTTPException:
            LOG.warning("Discord rejected GOD welcome delivery", extra={"member_id": member.id})

    async def on_raw_member_remove(self, event: discord.RawMemberRemoveEvent) -> None:
        if event.guild_id != self.settings.guild_id or event.user.bot:
            return
        if isinstance(self.services, CoreServicesAdapter) and not self.diagnostic_only and not self.settings.shadow_mode:
            try:
                guild = self.get_guild(event.guild_id)
                if guild is not None and not guild.unavailable:
                    current = await checked_discord_member(guild, event.user.id)
                    if current is None:
                        if self.services.database is not None:
                            await record_checked_discord_departure(
                                self.services.database, guild, event.user, self.settings.member_role_id, now=datetime.now(UTC),
                            )
                    elif self.services.database is not None:
                        await observe_discord_presence(self.services.database, current, self.settings.member_role_id)
            except (discord.HTTPException, OSError, sqlite3.Error, TimeoutError, ValueError):
                LOG.warning("GOD return departure observation will be rechecked", exc_info=True)
        try:
            await self.run_application_departure_tick(applicant_user_id=event.user.id)
        except Exception:
            LOG.exception("GOD candidate departure will be rechecked")

    async def run_application_departure_tick(self, *, applicant_user_id: int | None = None) -> int:
        if self.diagnostic_only or self.user is None or not isinstance(self.services, CoreServicesAdapter):
            return 0
        guild = self.get_guild(self.settings.guild_id)
        if guild is None or guild.unavailable or guild.id != self.settings.guild_id:
            return 0

        applications = self.services.applications
        dispatched = set()
        return_visits = {}
        if applicant_user_id is None:
            pending = await applications.pending_discord_candidates()
            dispatched = await applications.dispatched_application_ids()
            if self.services.database is not None and not self.settings.shadow_mode:
                await recheck_family_role_losses(
                    self.services.database, guild, self.settings.member_role_id, now=datetime.now(UTC),
                )
            if self.services.database is not None and not self.settings.shadow_mode and getattr(guild, "chunked", False):
                await observe_family_memberships(
                    self.services.database, guild.id, [
                        (member.id, member.joined_at, self.settings.member_role_id in _role_ids(member))
                        for member in guild.members if not member.bot and member.joined_at is not None
                    ], now=datetime.now(UTC),
                )
        else:
            # A leave event can arrive while that same application is being submitted.
            async with self._application_ticket_delivery_lock:
                pending = await applications.pending_discord_candidates(applicant_user_id)
        if pending and self.services.database is not None:
            return_visits = {row["application_id"]: row for row in await self.services.database.fetchall(
                """SELECT l.application_id,l.joined_at,EXISTS (
                        SELECT 1 FROM member_return_exit_evidence later
                        WHERE later.guild_id=old.guild_id AND later.user_id=old.user_id AND later.case_id>old.case_id
                          AND later.exit_at=old.closed_at AND later.exit_at>old.returned_at
                          AND later.kind IN ('majestic_departure','majestic_expulsion')
                   ) AS game_exit FROM member_return_applications l
                   JOIN applications a USING (application_id) JOIN member_return_cases old USING (case_id)
                   WHERE a.status IN ('new','in_review','interview','needs_info','accepted_pending_role')"""
            )}
        closed = 0
        for application_id, candidate_id in pending:
            async with self._application_acceptance_lock(application_id):
                return_visit = return_visits.get(application_id)
                if return_visit is not None and return_visit["game_exit"]:
                    async with self._application_ticket_delivery_lock:
                        if await applications.close_discord_departure(
                            application_id, applicant_user_id=candidate_id, actor_user_id=self.user.id,
                            confirmed_game_departure=True,
                        ):
                            closed += 1
                    continue
                rejoined_at = None
                membership_ended_without_role = True
                try:
                    member = await checked_discord_member(guild, candidate_id)
                except (discord.HTTPException, OSError, TimeoutError, ValueError):
                    LOG.warning("GOD candidate membership check will be retried")
                    continue
                if member is not None:
                    # A dispatch's recorded membership can also prove a rejoin after a bot outage.
                    joined = joined_key(member.joined_at)
                    if return_visit is not None and joined is not None and joined <= return_visit["joined_at"]:
                        continue
                    if (applicant_user_id is None and application_id not in dispatched and return_visit is None
                            or joined is None):
                        continue
                    rejoined_at = member.joined_at
                    membership_ended_without_role = (
                        return_visit is not None or self.access.member_role_id not in _role_ids(member)
                    )
                # Finish private ticket creation before queueing its closure.
                async with self._application_ticket_delivery_lock:
                    if await applications.close_discord_departure(
                        application_id, applicant_user_id=candidate_id, actor_user_id=self.user.id,
                        submitted_before=rejoined_at, membership_ended_without_role=membership_ended_without_role,
                        require_previous_dispatch=(
                            applicant_user_id is None and rejoined_at is not None and application_id not in return_visits
                        ),
                    ):
                        closed += 1
        return closed

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self.diagnostic_only:
            return
        if member.guild.id != self.settings.guild_id:
            return
        try:
            closed = await self.voice_tracker.update(member, before, after)
        except Exception:
            LOG.exception("failed to record voice interval", extra={"member_id": member.id})
        else:
            if before.channel is not None and self.access.is_member(member) and any(
                interval.channel_id == before.channel.id for interval in closed
            ):
                await self._credit_live_activity(user_id=member.id)
        if (
            after.channel is not None
            and before.channel != after.channel
            and self._is_interview_voice_channel(after.channel)
            and self._is_blocked_from_interview_voice(member)
        ):
            if await self._enforce_interview_voice_member(member, after.channel):
                return
        if self.event_timeline is not None and not member.bot and before.channel != after.channel:
            await self._record_interview_voice(member, before.channel, after.channel)

    def _is_interview_voice_channel(self, channel: object) -> bool:
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            return False
        guild = getattr(channel, "guild", None)
        if guild is None or int(guild.id) != int(self.settings.guild_id):
            return False
        return interview_voice_allowed(
            self.settings,
            int(channel.id),
            str(getattr(channel, "name", "") or ""),
            getattr(channel, "category_id", None),
        )

    def _is_blocked_from_interview_voice(self, member: discord.Member) -> bool:
        if getattr(member, "bot", False):
            return False
        if self.access.is_reviewer(member):
            return False
        return self.access.is_member(member)

    async def _enforce_interview_voice_member(
        self,
        member: discord.Member,
        channel: discord.abc.GuildChannel,
    ) -> bool:
        if self.diagnostic_only or not self._is_blocked_from_interview_voice(member):
            return False
        try:
            await member.move_to(
                None,
                reason="Каналы обзвона доступны только кандидатам, рекрутерам и руководству",
            )
        except (discord.Forbidden, discord.HTTPException) as error:
            LOG.warning(
                "failed to disconnect family member from interview voice",
                extra={"member_id": member.id, "channel_id": channel.id, "error": type(error).__name__},
            )
            return False
        LOG.info(
            "removed family member from interview voice",
            extra={"member_id": member.id, "channel_id": channel.id},
        )
        now = perf_counter()
        if len(self._interview_kick_dm_until) > 500:
            self._interview_kick_dm_until = {
                uid: ts for uid, ts in self._interview_kick_dm_until.items() if ts > now
            }
        if self._interview_kick_dm_until.get(int(member.id), 0.0) <= now:
            self._interview_kick_dm_until[int(member.id)] = now + 60.0
            try:
                await member.send(
                    "В каналы обзвона могут заходить только кандидаты, рекрутеры и руководство.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
        return True

    async def ensure_interview_voice_access(self, guild: discord.Guild) -> None:
        if self.diagnostic_only or int(guild.id) != int(self.settings.guild_id):
            return
        family_role = guild.get_role(int(self.access.member_role_id))
        reviewer_roles = [
            role
            for role_id in sorted(self.access.recruiter_role_ids | self.access.leadership_role_ids)
            if (role := guild.get_role(int(role_id))) is not None
        ]
        channels = [
            channel
            for channel in (*getattr(guild, "voice_channels", ()), *getattr(guild, "stage_channels", ()))
            if self._is_interview_voice_channel(channel)
        ]
        for channel in channels:
            if family_role is not None:
                family_overwrite = channel.overwrites_for(family_role)
                if family_overwrite.connect is not False:
                    family_overwrite.connect = False
                    try:
                        await channel.set_permissions(
                            family_role,
                            overwrite=family_overwrite,
                            reason="GOD interview voice access: block family role",
                        )
                    except (discord.Forbidden, discord.HTTPException) as error:
                        LOG.warning(
                            "failed to deny family connect on interview voice",
                            extra={"channel_id": channel.id, "role_id": family_role.id, "error": type(error).__name__},
                        )
            for role in reviewer_roles:
                staff_overwrite = channel.overwrites_for(role)
                if staff_overwrite.connect is not True:
                    staff_overwrite.connect = True
                    try:
                        await channel.set_permissions(
                            role,
                            overwrite=staff_overwrite,
                            reason="GOD interview voice access: allow recruiters and leadership",
                        )
                    except (discord.Forbidden, discord.HTTPException) as error:
                        LOG.warning(
                            "failed to allow reviewer connect on interview voice",
                            extra={"channel_id": channel.id, "role_id": role.id, "error": type(error).__name__},
                        )
            for member in list(getattr(channel, "members", ())):
                if self._is_blocked_from_interview_voice(member):
                    await self._enforce_interview_voice_member(member, channel)

    async def _record_interview_voice(self, member: discord.Member,
                                      before: discord.abc.GuildChannel | None,
                                      after: discord.abc.GuildChannel | None) -> None:
        timeline = self.event_timeline
        if timeline is None:
            return
        now = discord.utils.utcnow()
        try:
            for channel, kind in ((before, "interview_left"), (after, "interview_joined")):
                if channel is None or (channel.id not in self.settings.interview_channel_ids
                                       and channel.category_id not in self.settings.interview_category_ids):
                    continue
                session = await timeline.active_interview(member.guild.id, member.id, channel.id, as_of=now)
                if session is not None:
                    await timeline.record(
                        guild_id=member.guild.id, source="interview",
                        source_id=f"{session['interview_id']}:{kind}:{int(now.timestamp())}", kind=kind,
                        occurred_at=now, subject_user_id=member.id, application_id=session["application_id"],
                        channel_id=channel.id, facts={"interview_id": session["interview_id"]},
                    )
        except Exception:
            LOG.exception("failed to correlate GOD interview attendance")

    def god_logo_path(self) -> Path:
        return Path(
            getattr(
                self.settings,
                "god_logo_path",
                Path(__file__).resolve().parents[2]
                / "frontend"
                / "dist"
                / "god-plus-logo.jpg",
            )
        )

    async def allow_system_panel_interaction(
        self, interaction: discord.Interaction
    ) -> bool:
        if self.diagnostic_only:
            return False
        if interaction.guild_id != self.settings.guild_id:
            await self._respond(
                interaction,
                "Эта панель работает только на сервере GOD Dynasty.",
                ephemeral=True,
            )
            return False
        return True

    async def _latest_application_for_user(self, user_id: int) -> object | None:
        method = getattr(self.services, "latest_application_for_user", None)
        if method is None:
            raise RuntimeError("application status lookup is unavailable")
        return await _maybe_await(method(int(user_id)))

    async def join_capture(self, interaction: discord.Interaction) -> None:
        if not self.capture_access_enabled or not self._admission_interaction(interaction):
            await self._respond(interaction, "Откройте действующий закреп с заявками.", ephemeral=True)
            return
        await grant_capture_access(interaction, self.settings, entry_channel_id=APPLICATION_ENTRY_CHANNEL_ID)

    def _admission_interaction(self, interaction: discord.Interaction) -> bool:
        if (not PANEL_ID or not APPLICATION_ENTRY_CHANNEL_ID or interaction.guild_id != self.settings.guild_id
                or interaction.channel_id != APPLICATION_ENTRY_CHANNEL_ID or interaction.message is None
                or self.user is None):
            return False
        try:
            check_pin(interaction.message, self.user.id, capture_access=self.capture_access_enabled)
        except RuntimeError:
            return False
        return True

    async def _fresh_application_member(self, interaction: discord.Interaction) -> tuple[discord.Member, str]:
        if interaction.guild is None:
            raise ReturnCaseConflict("Откройте анкету на сервере GOD Dynasty.")
        user_id = int(interaction.user.id)
        try:
            member = await interaction.guild.fetch_member(user_id)
        except discord.NotFound as exc:
            raise ReturnCaseConflict("Войдите на сервер GOD Dynasty, чтобы отправить заявку.") from exc
        except discord.HTTPException as exc:
            raise ReturnCaseConflict("Не удалось подтвердить вход в Discord. Попробуйте чуть позже.") from exc
        current_join = joined_key(member.joined_at)
        if member.id != user_id or current_join is None or member.pending:
            raise ReturnCaseConflict("Завершите вступление на сервер GOD Dynasty и откройте анкету снова.")
        return member, current_join

    async def _current_candidate_return(self, interaction: discord.Interaction) -> ReturnCase | None:
        if not isinstance(self.services, CoreServicesAdapter) or self.services.database is None:
            return None
        database = self.services.database
        guild_id, user_id = self.settings.guild_id, int(interaction.user.id)
        case = await load_open_return(database, guild_id, user_id)
        if case is None:
            return None
        member, current_join = await self._fresh_application_member(interaction)
        if await visit_matches(database, case, current_join):
            return case
        case = await observe_return_presence(
            database, guild_id, user_id, member.joined_at, now=datetime.now(UTC),
            family_role=self.access.is_member(member),
        )
        if case is None or not await visit_matches(database, case, current_join):
            LOG.warning("GOD return visit mismatch after fresh Discord check")
            raise ReturnCaseConflict("Вход в Discord не совпал с проверкой возврата. Откройте анкету заново. "
                                     "Если ошибка повторится, обратитесь к руководству GOD.")
        return case

    async def start_application_entry(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None:
        action = "application_start"
        if self.diagnostic_only:
            return
        if source == "discord_button" and not self._admission_interaction(interaction):
            await self._respond(interaction, "Откройте закреп с заявками или команду /заявка.", ephemeral=True)
            return
        if interaction.guild_id != self.settings.guild_id:
            await self._respond(
                interaction, "Заявка доступна только на сервере GOD Dynasty.", ephemeral=True
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            return_case = await self._current_candidate_return(interaction)
        except ReturnCaseConflict as exc:
            await self._respond(interaction, str(exc), ephemeral=True)
            return
        except sqlite3.Error:
            LOG.exception("GOD candidate return lookup failed")
            await self._respond(interaction, "Статус заявки сейчас недоступен. Попробуйте чуть позже.", ephemeral=True)
            return
        if return_case is None and self.access.is_member(interaction.user):
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=action,
                target_type="application",
                target_id="new",
                result="denied",
                source=source,
                detail={"reason": "already_member"},
            )
            await self._respond(
                interaction, "У вас уже есть основная роль GOD.", ephemeral=True
            )
            return
        try:
            latest = await self._latest_application_for_user(interaction.user.id)
            latest_status = str(_get(latest, "status", default="") or "")
            check_retry = getattr(self.services, "next_application_submission_at", None)
            retry_at = (
                await check_retry(interaction.user.id)
                if latest_status not in ACTIVE_STATUSES and callable(check_retry) else None
            )
        except Exception as exc:
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=action,
                target_type="application",
                target_id="new",
                result="failure",
                source=source,
                detail={"error_type": type(exc).__name__},
            )
            await self._respond(
                interaction, "Система заявок сейчас недоступна. Попробуйте позже.", ephemeral=True
            )
            return
        if latest is not None and latest_status in ACTIVE_STATUSES:
            if return_case is not None and _get(latest, "application_id", "id") != return_case.application_id:
                await self._respond(interaction, "Бот завершает предыдущую заявку. Попробуйте чуть позже.", ephemeral=True)
                return
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=action,
                target_type="application",
                target_id=str(_get(latest, "application_id", "id", default="current")),
                result="existing",
                source=source,
            )
            await self._respond(
                interaction, embed=application_status_embed(latest), ephemeral=True
            )
            return
        if retry_at is not None:
            await self._respond(interaction, self._application_retry_message(retry_at), ephemeral=True)
            return
        try:
            return_fields = {}
            if return_case is not None:
                return_fields = await self.services.applications.return_identity_fields(
                    self.settings.guild_id, int(interaction.user.id),
                )
            await open_application_draft(
                interaction,
                submit_callback=self._submit_application_draft_session,
                recruiter_validator=self._validate_application_recruiter,
                timeout=900,
                project_label="GOD Dynasty",
                public_base_url=self.settings.public_base_url,
                store=getattr(self.services, "application_drafts", None),
                deferred=True,
                return_case_id=return_case.case_id if return_case is not None else None,
                return_joined_at=return_case.current_joined_at if return_case is not None else None,
                initial_fields=return_fields,
            )
        except DraftAlreadyActiveError:
            await self._respond(
                interaction,
                "Заявка отправляется. Дождитесь ответа бота.",
                ephemeral=True,
            )
        except ReturnCaseConflict as exc:
            await self._respond(interaction, str(exc), ephemeral=True)
        except (sqlite3.Error, ValueError):
            LOG.exception("GOD application draft load failed")
            await self._respond(interaction, "Черновик пока недоступен. Попробуйте ещё раз чуть позже.", ephemeral=True)

    @staticmethod
    def _application_retry_message(retry_at: datetime) -> str:
        local = retry_at.astimezone(ZoneInfo("Europe/Moscow"))
        return f"Новую заявку можно подать {local:%d.%m.%Y в %H:%M} МСК."

    async def _validate_application_recruiter(
        self,
        interaction: discord.Interaction,
        selected: discord.abc.User,
    ) -> str | None:
        guild = interaction.guild
        if guild is None:
            return "Участника можно выбрать только на сервере."
        if int(selected.id) == int(interaction.user.id):
            return "Нельзя указать самого себя как пригласившего."
        if bool(getattr(selected, "bot", False)):
            return "Бота нельзя указать как пригласившего."
        member = selected if isinstance(selected, discord.Member) else guild.get_member(int(selected.id))
        if member is None:
            with contextlib.suppress(discord.HTTPException):
                member = await guild.fetch_member(int(selected.id))
        if not isinstance(member, discord.Member):
            return "Выбранный пользователь больше не состоит на сервере."
        if not (self.access.is_member(member) or self.access.is_reviewer(member)):
            return "Выберите действующего участника или рекрутера GOD."
        return None

    async def _submit_application_draft_session(
        self,
        interaction: discord.Interaction,
        session: GODApplicationDraftSession,
    ) -> None:
        if self.diagnostic_only:
            return
        if interaction.user.id != session.owner_id or interaction.guild_id != self.settings.guild_id:
            await self._respond(interaction, "Недопустимый контекст анкеты.", ephemeral=True)
            return
        if interaction.message is not None and not interaction.response.is_done():
            await interaction.response.defer()
        if await self._recover_application_draft_receipt(interaction, session.owner_id, session.draft_id, session=session):
            return
        return_case_id = getattr(session, "return_case_id", None)
        joined_at = None
        try:
            if return_case_id is not None:
                return_case = await self._current_candidate_return(interaction)
                if (return_case is None or return_case.case_id != return_case_id
                        or return_case.current_joined_at != session.return_joined_at):
                    raise ReturnCaseConflict("Случай возвращения изменился. Откройте актуальную анкету.")
                joined_at = return_case.current_joined_at
            elif session.draft_id is not None and isinstance(self.services, CoreServicesAdapter):
                member, joined_at = await self._fresh_application_member(interaction)
                if self.access.is_member(member):
                    raise ReturnCaseConflict("У вас уже есть основная роль GOD.")
        except ReturnCaseConflict as exc:
            session.submitting = False
            await self._respond(interaction, str(exc), ephemeral=True)
            return
        except sqlite3.Error:
            session.submitting = False
            await self._respond(interaction, "Не удалось проверить заявку. Попробуйте чуть позже.", ephemeral=True)
            return
        data = session.data
        birthday = (
            f"{int(data.birthday_day):02d}.{int(data.birthday_month):02d}"
            if data.birthday_day and data.birthday_month
            else ""
        )
        answers = {
            "character_name": data.character_name,
            "static_id": data.static_id,
            "age": str(data.age or ""),
            "source": data.source,
            "irl_name": data.irl_name,
            "birthday": birthday,
            "birthday_day": str(data.birthday_day or ""),
            "birthday_month": str(data.birthday_month or ""),
            "city": data.city,
            "about": data.about,
            "family_games": data.family_games,
            "join_reason": data.join_reason,
            "recruiter_id": str(data.recruiter_id or ""),
            "recruiter_label": data.recruiter_label,
        }
        if data.character_first_name and data.character_surname:
            answers.update(character_first_name=data.character_first_name, character_surname=data.character_surname)
        image_name = data.screenshot_name
        image_type = data.screenshot_content_type
        image_path = data.screenshot_path
        image_size = int(data.screenshot_size or 0)
        image_bytes = b""
        if image_size > 0:
            try:
                if session.draft_id is not None:
                    image_bytes = await session.read_screenshot() or b""
                    if not image_bytes:
                        raise ValueError("draft screenshot is unavailable")
                    image_path = ""
                    image_size = len(image_bytes)
                elif image_size > MAX_APPLICATION_IMAGE_BYTES or image_type == "image/gif":
                    image_bytes, image_type = await prepare_application_screenshot(
                        image_path, maximum_bytes=MAX_APPLICATION_IMAGE_BYTES,
                    )
                    image_name = "screenshot.webp"
                    image_path = ""
                    image_size = len(image_bytes)
                else:
                    image_bytes = Path(image_path).read_bytes()
            except (OSError, sqlite3.Error, ValueError):
                if await self._recover_application_draft_receipt(
                    interaction, session.owner_id, session.draft_id, session=session,
                ):
                    return
                session.error = "Не удалось подготовить скриншот. Загрузите его повторно."
                session.submitting = False
                await session.refresh(interaction, deferred=interaction.response.is_done())
                return
        draft = ApplicationDraft(
            owner_id=session.owner_id,
            guild_id=int(interaction.guild_id or 0),
            image_name=image_name,
            image_content_type=image_type,
            image_path=image_path,
            image_size=image_size,
            image_bytes=image_bytes,
            answers=answers,
            discord_draft_id=session.draft_id,
            return_case_id=return_case_id,
            return_joined_at=joined_at,
        )
        ticket = await self.finalize_application(interaction, draft)
        if draft.submitted:
            session.release()
            if interaction.message is not None:
                receipt = application_submission_receipt(
                    public_base_url=self.settings.public_base_url,
                    ticket_url=ticket.jump_url if ticket is not None else None,
                )
                with contextlib.suppress(discord.HTTPException):
                    await interaction.edit_original_response(view=receipt)
        else:
            session.submitting = False

    async def _recover_application_draft_receipt(
        self, interaction: discord.Interaction, owner_id: int, draft_id: str | None,
        *, session: GODApplicationDraftSession | None = None,
    ) -> bool:
        if (draft_id is None or interaction.guild_id != self.settings.guild_id or interaction.user.id != owner_id
                or not isinstance(self.services, CoreServicesAdapter)):
            return False
        try:
            application = await self.services.applications.get_discord_submission(
                self.settings.guild_id, owner_id, draft_id,
            )
        except sqlite3.Error:
            if session is not None:
                session.submitting = False
            await self._respond(
                interaction, "Не удалось проверить отправку. Попробуйте ещё раз чуть позже.", ephemeral=True,
            )
            return True
        if application is None:
            return False
        status = application_status_embed(application)
        if interaction.message is not None:
            receipt = application_submission_receipt(
                public_base_url=self.settings.public_base_url, ticket_url=None, recovered_status=status,
            )
            try:
                await interaction.edit_original_response(view=receipt)
            except discord.HTTPException:
                pass
            else:
                if session is not None:
                    session.release()
                return True
        try:
            await self._respond(interaction, embed=status, ephemeral=True)
        except discord.HTTPException:
            if session is not None:
                session.submitting = False
        else:
            if session is not None:
                session.release()
        return True

    async def show_application_status(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None:
        action = "application_status_view"
        if self.diagnostic_only:
            return
        if interaction.guild_id != self.settings.guild_id:
            await self._respond(
                interaction, "Статус доступен только на сервере GOD Dynasty.", ephemeral=True
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            return_case = await self._current_candidate_return(interaction)
            application = await self._latest_application_for_user(interaction.user.id)
            target_id = str(_get(application, "application_id", "id", default="none"))
            status = str(_get(application, "status", default="") or "")
            needs_return = return_case is not None and return_case.application_id != target_id
            check_retry = getattr(self.services, "next_application_submission_at", None)
            retry_at = (
                await check_retry(interaction.user.id)
                if needs_return and status not in ACTIVE_STATUSES and callable(check_retry) else None
            )
        except ReturnCaseConflict as exc:
            await self._respond(interaction, str(exc), ephemeral=True)
            return
        except Exception as exc:
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=action,
                target_type="application",
                target_id="latest",
                result="failure",
                source=source,
                detail={"error_type": type(exc).__name__},
            )
            await self._respond(
                interaction, "Статус сейчас недоступен. Попробуйте позже.", ephemeral=True
            )
            return
        if needs_return:
            if status in ACTIVE_STATUSES:
                await self._respond(interaction, "Бот завершает предыдущую заявку. Попробуйте чуть позже.", ephemeral=True)
            elif retry_at is not None:
                await self._respond(interaction, self._application_retry_message(retry_at), ephemeral=True)
            else:
                await self._respond(
                    interaction, "Заполните новую анкету, чтобы вернуться в GOD Dynasty.",
                    view=ApplicationReturnEntryView(self), ephemeral=True,
                )
            return
        await self._append_action_audit(
            actor_user_id=interaction.user.id,
            action=action,
            target_type="application",
            target_id=target_id,
            result="success",
            source=source,
        )
        retry_notice = None
        if status in {"rejected", "check_refused", "withdrawn"} and callable(check_retry):
            if return_case is None and self.access.is_member(interaction.user):
                retry_notice = "У вас уже есть основная роль GOD."
            else:
                try:
                    retry_at = await check_retry(interaction.user.id)
                except (ApplicationError, sqlite3.Error, ValueError) as exc:
                    LOG.warning("GOD application retry status unavailable (%s)", type(exc).__name__)
                    retry_notice = "Срок повторной подачи пока недоступен. Проверьте позже через «Подать заявку»."
                else:
                    retry_notice = (self._application_retry_message(retry_at) if retry_at is not None
                                    else "Можно открыть новую анкету через «Подать заявку».")
        await self._respond(
            interaction, embed=application_status_embed(application, retry_notice=retry_notice), ephemeral=True
        )

    async def _append_action_audit(
        self,
        *,
        actor_user_id: int | str | None,
        action: str,
        target_type: str,
        target_id: str,
        result: str,
        source: str,
        detail: Mapping[str, Any] | None = None,
    ) -> str | None:
        if self.diagnostic_only:
            return None
        if result == "success" and action in HARMLESS_READ_AUDIT_ACTIONS:
            return None
        method = getattr(self.services, "append_audit_event", None)
        if method is None:
            return None
        safe_detail = dict(detail or {})
        safe_detail.update({"result": result, "source": source})
        try:
            return str(
                await _maybe_await(
                    method(
                        actor_user_id=actor_user_id,
                        action=action,
                        target_type=target_type,
                        target_id=target_id,
                        detail=safe_detail,
                    )
                )
            )
        except Exception:
            # The domain action has already completed (or failed). Audit delivery
            # is isolated so it can never roll back or expose that action.
            LOG.exception("failed to persist GOD audit event", extra={"action": action})
            return None

    async def _member_panel_gate(
        self,
        interaction: discord.Interaction,
        *,
        action: str,
        source: str,
    ) -> bool:
        if self.diagnostic_only:
            return False
        allowed = (
            interaction.guild_id == self.settings.guild_id
            and self.access.is_member(interaction.user)
        )
        if allowed:
            return True
        await self._append_action_audit(
            actor_user_id=getattr(interaction.user, "id", None),
            action=action,
            target_type="member_panel",
            target_id=str(getattr(interaction.user, "id", "unknown")),
            result="denied",
            source=source,
        )
        await self._respond(
            interaction,
            "Действие доступно только участникам с ролью GOD.",
            ephemeral=True,
        )
        return False

    def _settled_activity_day(self) -> date:
        return datetime.now(ZoneInfo(self.settings.timezone)).date() - timedelta(days=1)

    async def show_member_profile(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None:
        action = "activity_profile_view"
        if not await self._member_panel_gate(interaction, action=action, source=source):
            return
        try:
            snapshot = await self.services.profile(
                interaction.user.id, datetime.now(ZoneInfo(self.settings.timezone)).date()
            )
        except Exception as exc:
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=action,
                target_type="member_profile",
                target_id=str(interaction.user.id),
                result="failure",
                source=source,
                detail={"error_type": type(exc).__name__},
            )
            await self._respond(
                interaction, "Профиль сейчас недоступен. Попробуйте позже.", ephemeral=True
            )
            return
        await self._append_action_audit(
            actor_user_id=interaction.user.id,
            action=action,
            target_type="member_profile",
            target_id=str(interaction.user.id),
            result="success",
            source=source,
        )
        await self._respond(
            interaction,
            embed=profile_embed(interaction.user, snapshot),
            ephemeral=True,
        )

    async def show_member_ranking(
        self,
        interaction: discord.Interaction,
        *,
        period: str,
        source: str = "discord_button",
    ) -> None:
        action = "activity_ranking_view"
        if period not in {"7d", "30d", "all"}:
            await self._respond(interaction, "Недопустимый период рейтинга.", ephemeral=True)
            return
        if not await self._member_panel_gate(interaction, action=action, source=source):
            return
        try:
            rows = await self.services.rankings(
                period=period, end_date=self._settled_activity_day(), limit=20
            )
        except Exception as exc:
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=action,
                target_type="leaderboard",
                target_id=period,
                result="failure",
                source=source,
                detail={"error_type": type(exc).__name__},
            )
            await self._respond(
                interaction, "Рейтинг сейчас недоступен. Попробуйте позже.", ephemeral=True
            )
            return
        await self._append_action_audit(
            actor_user_id=interaction.user.id,
            action=action,
            target_type="leaderboard",
            target_id=period,
            result="success",
            source=source,
        )
        label = {"7d": "7 дней", "30d": "30 дней", "all": "всё время"}[period]
        await self._respond(
            interaction,
            embed=leaderboard_embed(rows, title=f"Топ GOD • {label}"),
            ephemeral=True,
        )

    async def show_bonus_balance(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None:
        action = "bonus_balance_view"
        if not await self._member_panel_gate(interaction, action=action, source=source):
            return
        try:
            items, wallet = await self.services.shop(interaction.user.id)
        except Exception as exc:
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=action,
                target_type="bonus_balance",
                target_id=str(interaction.user.id),
                result="failure",
                source=source,
                detail={"error_type": type(exc).__name__},
            )
            await self._respond(
                interaction, "Баланс сейчас недоступен. Попробуйте позже.", ephemeral=True
            )
            return
        await self._append_action_audit(
            actor_user_id=interaction.user.id,
            action=action,
            target_type="bonus_balance",
            target_id=str(interaction.user.id),
            result="success",
            source=source,
        )
        await self._respond(
            interaction,
            embed=bonus_balance_embed(wallet=int(wallet), catalog_size=len(items)),
            ephemeral=True,
        )

    async def show_bonus_catalog(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None:
        action = "bonus_catalog_view"
        if not await self._member_panel_gate(interaction, action=action, source=source):
            return
        try:
            items, wallet = await self.services.shop(interaction.user.id)
        except Exception as exc:
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=action,
                target_type="bonus_catalog",
                target_id="active",
                result="failure",
                source=source,
                detail={"error_type": type(exc).__name__},
            )
            await self._respond(
                interaction, "Каталог сейчас недоступен. Попробуйте позже.", ephemeral=True
            )
            return
        await self._append_action_audit(
            actor_user_id=interaction.user.id,
            action=action,
            target_type="bonus_catalog",
            target_id="active",
            result="success",
            source=source,
        )
        await self._respond(
            interaction, embed=shop_embed(items, wallet=int(wallet)), ephemeral=True
        )

    async def exchange_bonus(
        self,
        interaction: discord.Interaction,
        *,
        item_code: str,
        quantity_text: str,
        source: str = "discord_button",
    ) -> None:
        if self.diagnostic_only:
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        if not await self._member_panel_gate(interaction, action="bonus_exchange", source=source):
            return
        item_id = str(item_code or "").strip()
        raw_quantity = str(quantity_text or "").strip()
        if not item_id or len(item_id) > 64 or any(ord(char) < 0x20 for char in item_id):
            await self._respond(interaction, "Укажите корректный код бонуса.", ephemeral=True)
            return
        if (not raw_quantity.isascii() or not raw_quantity.isdigit() or len(raw_quantity) > 2
                or not 1 <= int(raw_quantity) <= 10):
            await self._respond(interaction, "Количество должно быть от 1 до 10.", ephemeral=True)
            return
        quantity = int(raw_quantity)
        try:
            async with asyncio.timeout(8):
                item = await self.services.shop_quote(item_id)
        except (EconomyError, sqlite3.Error, OSError, TimeoutError) as exc:
            LOG.warning("GOD bonus quote unavailable (%s)", type(exc).__name__)
            await self._respond(interaction, "Каталог сейчас недоступен. Попробуйте позже.", ephemeral=True)
            return
        if item is None or not item.active:
            await self._respond(interaction, "Этот бонус недоступен. Проверьте код в каталоге.", ephemeral=True)
            return
        if item.stock is not None and item.stock < quantity:
            await self._respond(interaction, "Столько бонусов сейчас нет в наличии.", ephemeral=True)
            return
        quote = BonusQuote(
            guild_id=self.settings.guild_id, owner_id=interaction.user.id, item_id=item.item_id,
            item_name=item.name, quantity=quantity, unit_price=item.price,
            idempotency_key=f"discord-interaction:{interaction.id}", source=source,
        )
        await interaction.edit_original_response(
            embed=bonus_quote_embed(quote), view=BonusCheckoutView(self, quote),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def confirm_bonus_checkout(
        self, interaction: discord.Interaction, checkout: BonusCheckoutView,
    ) -> None:
        quote = checkout.quote
        guild = interaction.guild
        if (self.diagnostic_only or guild is None or guild.id != self.settings.guild_id
                or quote.guild_id != guild.id or quote.owner_id != interaction.user.id):
            await self._respond(interaction, "Откройте своё подтверждение покупки на сервере GOD.", ephemeral=True)
            return
        if not interaction.response.is_done():
            await interaction.response.defer()
        if checkout.order is not None:
            await self._respond(interaction, embed=order_embed(checkout.order), ephemeral=True)
            return
        if checkout.closed:
            await self._respond(interaction, "Откройте новое подтверждение покупки.", ephemeral=True)
            return
        if checkout.processing:
            await self._respond(interaction, "Проверяем уже отправленный запрос. Дождитесь ответа.", ephemeral=True)
            return

        checkout.processing = True
        try:
            await self._apply_bonus_checkout(interaction, checkout, guild)
        finally:
            checkout.processing = False

    async def _apply_bonus_checkout(
        self, interaction: discord.Interaction, checkout: BonusCheckoutView, guild: discord.Guild,
    ) -> None:
        quote = checkout.quote
        submitted = False

        async def place_order() -> object:
            nonlocal submitted
            try:
                async with asyncio.timeout(8):
                    member = await guild.fetch_member(quote.owner_id)
            except discord.NotFound as exc:
                if exc.code != 10007:  # Unknown Member
                    raise
                raise EconomyMemberNotEligible("Discord member no longer exists") from exc
            if (member.id != quote.owner_id or member.guild.id != guild.id or member.bot
                    or not self.access.is_member(member)):
                raise EconomyMemberNotEligible("purchase requires a current GOD family role")
            submitted = True
            return await self.services.place_order(
                quote.owner_id, quote.item_id, quote.quantity, eligible=True,
                idempotency_key=quote.idempotency_key, expected_unit_price=quote.unit_price,
            )

        try:
            async with asyncio.timeout(20):
                order = await retry_sqlite_lock(place_order, retry_delays=(0.25, 0.75, 1.5))
            if not _get(order, "order_id", "id"):
                raise RuntimeError("bonus checkout has no committed order receipt")
            checkout.order = order
        except EconomyError as exc:
            checkout.closed = True
            if isinstance(exc, EconomyMemberNotEligible) and checkout.outcome_unverified:
                feedback = "Роль семьи GOD больше не активна. Статус предыдущего запроса можно проверить в заказах кабинета."
            else:
                feedback = self._bonus_checkout_rejection(exc)
        except Exception as exc:
            LOG.warning("GOD bonus checkout not confirmed (%s)", type(exc).__name__)
            checkout.outcome_unverified = checkout.outcome_unverified or submitted
            checkout.confirm.label = "Проверить или повторить"
            feedback = ("Результат покупки пока не подтверждён. Нажмите «Проверить или повторить» в этой карточке."
                        if checkout.outcome_unverified else "Не удалось проверить роль GOD. Повторите через эту карточку.")
        else:
            checkout.closed = True
            feedback = None
            await self._append_action_audit(
                actor_user_id=quote.owner_id, action="bonus_exchange", target_type="shop_item", target_id=quote.item_id,
                result="success", source=quote.source, detail={"quantity": quote.quantity},
            )
        embed = None
        if checkout.order is not None:
            embed = order_embed(checkout.order)
        elif not checkout.closed:
            embed = bonus_quote_embed(quote, outcome_unverified=checkout.outcome_unverified)
        try:
            await interaction.edit_original_response(
                content=feedback, embed=embed, view=None if checkout.closed else checkout,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, TimeoutError) as exc:
            LOG.warning("GOD bonus checkout card update deferred (%s)", type(exc).__name__)
            try:
                await self._respond(interaction, feedback, embed=embed, ephemeral=True)
            except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, TimeoutError) as exc:
                LOG.warning("GOD bonus checkout followup deferred (%s)", type(exc).__name__)

    @staticmethod
    def _bonus_checkout_rejection(error: EconomyError) -> str:
        if isinstance(error, ShopPriceChanged):
            price = f"{error.unit_price:,}".replace(",", " ")
            return f"Цена изменилась. Цена при проверке — {price} баллов за один. Откройте новое подтверждение покупки."
        if isinstance(error, EconomyMemberNotEligible):
            return "Для покупки нужна действующая роль семьи GOD."
        if isinstance(error, InsufficientStock):
            return "Столько бонусов больше нет в наличии. Проверьте каталог."
        if isinstance(error, InsufficientBalance):
            return "В кошельке не хватает баллов для этой покупки."
        if isinstance(error, (ShopItemNotFound, ShopItemUnavailable)):
            return "Этот бонус больше недоступен. Проверьте каталог."
        if isinstance(error, IdempotencyConflict):
            return "Не удалось сверить покупку. Проверьте список заказов в кабинете GOD."
        return "Проверьте код и количество бонусов, затем откройте новую карточку."

    async def show_raffle_tickets(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None:
        if not await self._member_panel_gate(interaction, action="giveaway_help", source=source):
            return
        await self._respond(
            interaction, "Нажми «Участвовать» под карточкой розыгрыша. Время подведения итогов указано в карточке.",
            ephemeral=True,
        )

    async def show_private_status(
        self, interaction: discord.Interaction, *, source: str = "discord_button"
    ) -> None:
        action = "system_status_view"
        if not await self._member_panel_gate(interaction, action=action, source=source):
            return
        try:
            snapshot = await self._status_snapshot()
        except Exception as exc:
            snapshot = {}
            result = "failure"
            detail: Mapping[str, Any] = {"error_type": type(exc).__name__}
        else:
            result = "success"
            detail = {}
        await self._append_action_audit(
            actor_user_id=interaction.user.id,
            action=action,
            target_type="system_status",
            target_id="current",
            result=result,
            source=source,
            detail=detail,
        )
        await self._respond(
            interaction,
            embed=_system_status_embed(
                snapshot, now=datetime.now(UTC), server_list_url=self._site_url("/#game-servers")
            ),
            ephemeral=True,
        )

    def _site_url(self, path: str) -> str:
        base = str(getattr(self.settings, "public_base_url", "")).rstrip("/") + "/"
        url = urljoin(base, path.lstrip("/"))
        return _safe_https_url(url, allowed_host=urlsplit(base).hostname)

    async def _find_marker_messages(
        self, channel: discord.TextChannel, marker: str
    ) -> list[discord.Message]:
        return [
            candidate async for candidate in channel.history(limit=100)
            if self._has_panel_marker(candidate, marker)
        ]

    def _has_panel_marker(self, candidate: discord.Message, marker: str) -> bool:
        if candidate.author.id != getattr(self.user, "id", None):
            return False
        fragment = f"#{audit_delivery_fragment(marker)}"
        return any(
            marker in str(getattr(embed.footer, "text", "") or "")
            or str(getattr(embed.footer, "icon_url", "") or "").endswith(fragment)
            for embed in candidate.embeds
        )

    async def _upsert_panel_message(
        self,
        channel: discord.TextChannel,
        *,
        marker: str,
        embed: discord.Embed,
        view: discord.ui.View | None,
        attachment_path: Path | None = None,
        legacy_markers: Sequence[str] = (),
        recover_from_pins: bool = False,
    ) -> discord.Message:
        matches_by_id: dict[int, discord.Message] = {}
        accepted_markers = (marker, *legacy_markers)
        for accepted_marker in accepted_markers:
            for candidate in await self._find_marker_messages(channel, accepted_marker):
                matches_by_id[int(candidate.id)] = candidate
        if recover_from_pins and callable(getattr(channel, "pins", None)):
            async for candidate in channel.pins(limit=None):
                if any(self._has_panel_marker(candidate, m) for m in accepted_markers):
                    matches_by_id[int(candidate.id)] = candidate
        matches = sorted(matches_by_id.values(), key=lambda item: int(item.id), reverse=True)
        existing = matches[-1] if matches else None  # preserve the oldest canonical panel
        for duplicate in matches[:-1]:
            try:
                await duplicate.delete(reason=f"duplicate GOD panel {marker}")
            except TypeError:
                await duplicate.delete()
        file: discord.File | None = None
        if attachment_path is not None:
            if not attachment_path.is_file():
                raise RuntimeError("original GOD logo is missing")
            file = discord.File(attachment_path, filename="god-plus-logo.jpg")
        try:
            if existing is None:
                kwargs: dict[str, Any] = {
                    "embed": embed,
                    "view": view,
                    "allowed_mentions": discord.AllowedMentions.none(),
                }
                if file is not None:
                    kwargs["file"] = file
                message = await channel.send(**kwargs)
            else:
                kwargs = {
                    "embed": embed,
                    "view": view,
                    "allowed_mentions": discord.AllowedMentions.none(),
                }
                if file is not None:
                    kwargs["attachments"] = [file]
                edited = await existing.edit(**kwargs)
                message = edited or existing
        finally:
            if file is not None:
                file.close()
        if not bool(getattr(message, "pinned", False)):
            try:
                await message.pin(reason=f"GOD system panel {marker}")
            except TypeError:
                await message.pin()
        return message

    def _system_panel_view(self, key: str) -> discord.ui.View | None:
        if key == "shop":
            return self.bonuses_view
        if key == "raffle":
            return None
        if key == "applications":
            return None
        if key == "orders":
            return link_panel_view(
                label="Открыть выдачу", url=self._site_url("/staff/orders")
            )
        if key == "audit":
            return link_panel_view(
                label="Открыть аудит", url=self._site_url("/staff/audit")
            )
        if key == "status":
            return self.status_view
        raise ValueError(f"unknown GOD panel key: {key}")

    async def _ensure_system_panel(self, guild: discord.Guild, key: str) -> bool:
        if self.diagnostic_only:
            return False
        blueprint = next((item for item in APPROVED_CHANNELS if item.key == key), None)
        if blueprint is None:
            raise ValueError(f"unknown GOD channel blueprint: {key}")
        channel = self._configured_system_channel(guild, key)
        if channel is None:
            return False
        self._verify_panel_channel(guild, key, channel)
        if key == "status":
            try:
                snapshot = await self._status_snapshot()
            except Exception:
                snapshot = {}
            embed = _system_status_embed(
                snapshot, now=datetime.now(UTC), server_list_url=self._site_url("/#game-servers")
            )
        else:
            embed = system_panel_embed(key)
        async with self._panel_update_lock:
            self._verify_panel_channel(guild, key, channel)
            await self._upsert_panel_message(
                channel,
                marker=SYSTEM_PANEL_MARKERS[key],
                embed=embed,
                view=self._system_panel_view(key),
                recover_from_pins=True,
            )
        return True

    async def ensure_system_panels(self, guild: discord.Guild) -> dict[str, bool]:
        if self.diagnostic_only:
            return {}
        results: dict[str, bool] = {}
        for blueprint in APPROVED_CHANNELS:
            try:
                results[blueprint.key] = await self._ensure_system_panel(
                    guild, blueprint.key
                )
            except Exception:
                results[blueprint.key] = False
                LOG.exception(
                    "failed to reconcile GOD system panel",
                    extra={"panel_key": blueprint.key},
                )
        return results

    async def ensure_application_entry_panel(self, guild: discord.Guild) -> bool:
        if (self.diagnostic_only or guild.id != self.settings.guild_id or self.user is None
                or not APPLICATION_ENTRY_CHANNEL_ID or not PANEL_ID):
            return False
        channel = guild.get_channel(APPLICATION_ENTRY_CHANNEL_ID)
        if (not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id
                or channel.id != APPLICATION_ENTRY_CHANNEL_ID):
            return False
        # The pinned admission message is managed in place. A V2 message
        # has no footer, so the generic embed upsert would create a duplicate.
        message = await channel.fetch_message(PANEL_ID)
        check_pin(message, self.user.id, capture_access=self.capture_access_enabled)
        return True

    def _application_category(self, guild: discord.Guild) -> discord.CategoryChannel | None:
        category_id = int(
            getattr(
                self.settings,
                "applications_category_id",
                DEFAULT_APPLICATIONS_CATEGORY_ID,
            )
        )
        category = guild.get_channel(category_id)
        if (guild.id != self.settings.guild_id or not isinstance(category, discord.CategoryChannel)
                or category.guild.id != guild.id or category.id != category_id
                or category.name != APPLICATIONS_CATEGORY_NAME):
            return None
        return category

    @staticmethod
    def _channel_permission(channel: object, subject: object, name: str) -> bool:
        resolver = getattr(channel, "permissions_for", None)
        if not callable(resolver):
            raise RuntimeError("Discord permission resolution is unavailable")
        permissions = resolver(subject)
        return bool(getattr(permissions, name, False))

    @staticmethod
    def _require_private_default_view_deny(
        guild: discord.Guild, channel: discord.TextChannel | discord.CategoryChannel
    ) -> None:
        default_role_id = int(guild.default_role.id)
        if not any(
            int(target.id) == default_role_id and overwrite.view_channel is False
            for target, overwrite in channel.overwrites.items()
        ):
            raise PermissionError("private Discord destination requires an explicit @everyone View Channel deny")

    def _verify_private_application_channel(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel | discord.CategoryChannel,
        *,
        applicant: discord.Member | None = None,
        bound_applicant_id: int | None = None,
    ) -> None:
        self._require_private_default_view_deny(guild, channel)
        if self._channel_permission(channel, guild.default_role, "view_channel"):
            raise PermissionError("application channel is visible to @everyone")
        family_role = guild.get_role(int(self.access.member_role_id))
        if family_role is None:
            raise RuntimeError("configured family role is missing")
        if self._channel_permission(channel, family_role, "view_channel"):
            raise PermissionError("application channel is visible to the family role")
        for role_id in self.access.recruiter_role_ids | self.access.leadership_role_ids:
            role = guild.get_role(int(role_id))
            if role is None or not self._channel_permission(channel, role, "view_channel"):
                raise PermissionError(f"application staff role cannot view channel: {role_id}")
        if applicant is not None and not self._channel_permission(
            channel, applicant, "view_channel"
        ):
            raise PermissionError("application ticket is not visible to the applicant")
        allowed_ids = {
            int(guild.id),
            int(getattr(guild.me, "id", 0) or 0),
            *self.access.recruiter_role_ids,
            *self.access.leadership_role_ids,
            *self.access.superadmin_user_ids,
        }
        if applicant is not None:
            allowed_ids.add(int(applicant.id))
        elif bound_applicant_id is not None:
            allowed_ids.add(bound_applicant_id)
        for target, overwrite in getattr(channel, "overwrites", {}).items():
            if getattr(overwrite, "view_channel", None) is True and int(target.id) not in allowed_ids:
                raise PermissionError("unexpected principal can view private application channel")

    async def run_application_ticket_cleanup_tick(self) -> int:
        if self.diagnostic_only or not isinstance(self.services, CoreServicesAdapter) or self.services.database is None:
            return 0
        guild = self.get_guild(self.settings.guild_id)
        if guild is None or guild.unavailable:
            return 0
        active = self._application_category(guild)
        if not isinstance(active, discord.CategoryChannel):
            return 0

        tickets: dict[str, list[tuple[discord.TextChannel, int]]] = {}
        for channel in guild.text_channels:
            if channel.category_id != active.id:
                continue
            match = APPLICATION_TICKET_TOPIC.fullmatch(channel.topic or "")
            if match is not None:
                tickets.setdefault(match["application_id"], []).append((channel, int(match["applicant_id"])))
        candidates = {application_id: channels[0] for application_id, channels in tickets.items() if len(channels) == 1}
        if not candidates:
            return 0

        # A current terminal staff card also proves delivery while the same
        # status job is waiting to retry the independent candidate DM.
        candidate_ids = json.dumps(list(candidates))
        rows = await self.services.database.fetchall(
            """
            SELECT a.application_id, a.applicant_user_id, a.version,
                   MAX(receipt.status = 'sent') AS delivered, a.closed_at,
                   NULL AS ticket_channel_id, NULL AS journal_event_id, NULL AS journal_message_id
            FROM applications AS a JOIN json_each(?) AS candidate ON candidate.value = a.application_id
            JOIN outbox AS receipt ON receipt.aggregate_id = a.application_id
                AND receipt.aggregate_type = 'application' AND receipt.topic = 'application.status_changed'
            WHERE a.status IN ('accepted', 'rejected', 'withdrawn')
              AND a.closed_at IS NOT NULL AND a.closure_reason IS NULL
              AND CASE WHEN json_valid(receipt.payload_json) THEN
                json_extract(receipt.payload_json, '$.status') = COALESCE(a.resolution, a.status)
                AND (receipt.status = 'sent' OR (
                  receipt.status IN ('pending', 'dead') AND a.redacted_at IS NULL
                  AND receipt.lock_token IS NULL AND receipt.locked_at IS NULL AND receipt.sent_at IS NULL
                  AND receipt.dedupe_key = 'application:' || a.application_id || ':v' || a.version
                  AND json_extract(receipt.payload_json, '$.application_id') = a.application_id
                  AND json_type(receipt.payload_json, '$.applicant_user_id') = 'integer'
                  AND json_extract(receipt.payload_json, '$.applicant_user_id') = a.applicant_user_id
                ))
              ELSE 0 END
            GROUP BY a.application_id, a.applicant_user_id, a.version
            UNION ALL
            SELECT a.application_id, a.applicant_user_id, a.version, 1, a.closed_at,
                   ticket.discord_channel_id, event.event_id, journal.discord_message_id
            FROM applications AS a JOIN json_each(?) AS candidate ON candidate.value = a.application_id
            JOIN outbox AS receipt ON receipt.aggregate_id = a.application_id
                AND receipt.aggregate_type = 'application' AND receipt.topic = 'application.status_changed'
                AND receipt.dedupe_key = 'application:' || a.application_id || ':v' || a.version
            JOIN application_ticket_receipts AS ticket ON ticket.application_id = a.application_id AND ticket.guild_id = ?
            JOIN application_events AS event ON event.application_id = a.application_id
                AND event.event_type = 'status_changed' AND event.to_status = 'withdrawn' AND event.created_at = a.closed_at
            JOIN web_audit_events AS audit ON audit.event_id = event.event_id AND audit.target_id = a.application_id
                AND audit.target_type = 'application' AND audit.action = 'application_status_changed'
            JOIN discord_audit_delivery_receipts AS journal ON journal.event_id = event.event_id
                AND journal.discord_channel_id = ? AND journal.discord_message_id > 0
            WHERE a.status = 'withdrawn' AND a.closure_reason = ? AND a.redacted_at IS NULL
              AND receipt.status = 'sent' AND receipt.sent_at IS NOT NULL
              AND CASE WHEN json_valid(receipt.payload_json) THEN
                json_extract(receipt.payload_json, '$.application_id') = a.application_id
                AND json_type(receipt.payload_json, '$.applicant_user_id') = 'integer'
                AND json_extract(receipt.payload_json, '$.applicant_user_id') = a.applicant_user_id
                AND json_extract(receipt.payload_json, '$.status') = a.status
                AND json_extract(receipt.payload_json, '$.reason_code') = a.closure_reason
                AND json_type(receipt.payload_json, '$.delete_discord_ticket') = 'true'
              ELSE 0 END
              AND CASE WHEN json_valid(audit.detail_json) THEN
                json_extract(audit.detail_json, '$.reason') = a.closure_reason
                AND json_extract(audit.detail_json, '$.status') = a.status
              ELSE 0 END
            ORDER BY closed_at, application_id
            """,
            (candidate_ids, candidate_ids, guild.id, getattr(self.settings, "application_log_channel_id", None),
             DISCORD_DEPARTURE_REASON_CODE),
        )
        if not rows:
            return 0

        live_active = await guild.fetch_channel(active.id)
        if not isinstance(live_active, discord.CategoryChannel) or live_active.name != active.name:
            raise PermissionError("GOD application category failed live verification")
        self._verify_private_application_channel(guild, live_active)

        closed = 0
        for row in rows:
            ticket, applicant_id = candidates[row["application_id"]]
            departed = row["journal_event_id"] is not None
            if applicant_id != row["applicant_user_id"] or (departed and ticket.id != row["ticket_channel_id"]):
                continue
            try:
                async with asyncio.timeout(12), self._application_ticket_delivery_lock:
                    current = await guild.fetch_channel(ticket.id)
                    expected_topic = f"{APPLICATION_MARKER_PREFIX}{row['application_id']};APPLICANT_ID={applicant_id}"
                    if (not isinstance(current, discord.TextChannel) or current.category_id != live_active.id
                            or current.topic != expected_topic):
                        continue
                    self._verify_private_application_channel(guild, current, bound_applicant_id=applicant_id)
                    overwrites = current.overwrites
                    targets = [target for target in overwrites if target.id == applicant_id and (
                        isinstance(target, discord.Member)
                        or isinstance(target, discord.Object) and target.type is discord.User
                    )]
                    if targets and (len(targets) != 1 or overwrites[targets[0]].view_channel is not True):
                        raise PermissionError("GOD application ticket has an inconsistent applicant override")
                    require_card_version = departed or not row["delivered"]
                    if not targets or require_card_version:
                        card = await self._find_application_review_message(current, row["application_id"])
                        if (card is None or getattr(card, "components", ())
                                or (require_card_version and parse_application_review_version(card) != row["version"])):
                            raise PermissionError("GOD closed ticket has no verified terminal card")
                    if departed:
                        await self._verify_departure_cleanup_log(guild, row["journal_event_id"], row["journal_message_id"])
                        if not await self.services.database.fetchval(
                            """SELECT 1 FROM applications a JOIN application_ticket_receipts r USING(application_id)
                               WHERE a.application_id=? AND a.applicant_user_id=? AND a.version=?
                                 AND a.closed_at=? AND a.closure_reason=? AND a.redacted_at IS NULL
                                 AND r.guild_id=? AND r.discord_channel_id=?""",
                            (row["application_id"], applicant_id, row["version"], row["closed_at"],
                             DISCORD_DEPARTURE_REASON_CODE, guild.id, current.id),
                        ):
                            continue
                    await current.delete(reason=f"GOD application closed: {row['application_id']}")
                    await record_application_delivery_step(
                        self.services.database, guild.id, row["application_id"], row["version"], "channel", "closed",
                    )
                    closed += 1
            except discord.NotFound:
                continue
            except (discord.HTTPException, discord.RateLimited, OSError, RuntimeError) as exc:
                LOG.warning("GOD application ticket cleanup deferred for channel %s (%s)", ticket.id, type(exc).__name__)
        if closed:
            LOG.info("GOD application tickets closed: %s", closed)
        return closed

    async def _verify_departure_cleanup_log(self, guild: discord.Guild, event_id: str, message_id: int) -> None:
        channel = self._verified_application_log_channel(
            guild, fetched_channel=await guild.fetch_channel(self.settings.application_log_channel_id),
        )
        if channel is None:
            raise PermissionError("GOD application log is not configured")
        message = await channel.fetch_message(message_id)
        marker = f"{AUDIT_EVENT_MARKER_PREFIX}{event_id}"
        fragment = f"#{audit_delivery_fragment(marker)}"
        if (message.author.id != getattr(self.user, "id", None) or message.webhook_id is not None
                or not any(str(embed.footer.icon_url or "").endswith(fragment) for embed in message.embeds)):
            raise PermissionError("GOD departure audit message did not match its saved receipt")

    async def _confirm_missing_application_tickets(self, guild: discord.Guild) -> None:
        # Reconcile a delete confirmed by Discord when the database write was interrupted.
        database = self.services.database
        rows = await database.fetchall(
            """SELECT a.application_id,a.version,r.discord_channel_id
               FROM application_ticket_receipts r JOIN applications a USING(application_id)
               WHERE r.guild_id=? AND a.closed_at IS NOT NULL AND a.redacted_at IS NULL
                 AND r.discord_channel_id NOT IN (SELECT value FROM json_each(?))
                 AND NOT EXISTS (SELECT 1 FROM application_delivery_steps d
                     WHERE d.application_id=a.application_id AND d.application_version=a.version
                       AND d.guild_id=r.guild_id AND d.step='channel' AND d.status='closed')
               ORDER BY a.closed_at DESC LIMIT 8""",
            (guild.id, json.dumps([channel.id for channel in guild.text_channels])),
        )
        for row in rows:
            try:
                async with asyncio.timeout(4):
                    await guild.fetch_channel(row["discord_channel_id"])
            except discord.NotFound as exc:
                if exc.code != 10003:
                    continue
                await record_application_delivery_step(
                    database, guild.id, row["application_id"], row["version"], "channel", "closed",
                )
            except (discord.HTTPException, discord.RateLimited, OSError):
                LOG.warning("GOD could not confirm application ticket deletion")
                break

    def _verify_audit_channel(self, guild: discord.Guild, channel: object) -> None:
        expected_id = int(getattr(self.settings, "audit_channel_id", DEFAULT_AUDIT_CHANNEL_ID))
        if int(getattr(channel, "id", 0) or 0) != expected_id:
            raise PermissionError("audit channel id does not match configuration")
        self._require_private_default_view_deny(guild, channel)
        if self._channel_permission(channel, guild.default_role, "view_channel"):
            raise PermissionError("audit channel is visible to @everyone")
        hidden_role_ids = {self.access.member_role_id} | self.access.recruiter_role_ids
        for role_id in hidden_role_ids:
            role = guild.get_role(int(role_id))
            if role is None or self._channel_permission(channel, role, "view_channel"):
                raise PermissionError(f"audit channel visibility is unsafe for role {role_id}")
        for role_id in self.access.leadership_role_ids:
            role = guild.get_role(int(role_id))
            if role is None or not self._channel_permission(channel, role, "view_channel"):
                raise PermissionError(f"leadership cannot view audit channel: {role_id}")
            if self._channel_permission(channel, role, "send_messages"):
                raise PermissionError(f"leadership can send in audit channel: {role_id}")
        allowed_ids = self.access.leadership_role_ids | self.access.superadmin_user_ids
        if guild.me is not None:
            allowed_ids |= {int(guild.me.id)}
        if any(overwrite.view_channel is True and int(target.id) not in allowed_ids
               for target, overwrite in channel.overwrites.items()):
            raise PermissionError("unexpected principal can view the audit channel")

    def _verified_application_log_channel(
        self, guild: discord.Guild, *, fetched_channel: discord.abc.GuildChannel | discord.Thread | None = None,
    ) -> discord.TextChannel | None:
        channel_id = getattr(self.settings, "application_log_channel_id", None)
        if channel_id is None:
            return None
        if channel_id in {self.settings.audit_channel_id, self.settings.applications_channel_id}:
            raise PermissionError("application log requires a separate channel")
        if fetched_channel is None:
            channel = guild.get_channel(channel_id)
            if channel is None or channel not in guild.text_channels:
                raise RuntimeError("configured application log text channel is missing")
        else:
            channel = fetched_channel
            if (channel.id != channel_id or channel.guild.id != guild.id
                    or channel.type not in {discord.ChannelType.text, discord.ChannelType.news}):
                raise PermissionError("fetched application log does not match the configured Discord destination")
        self._require_private_default_view_deny(guild, channel)
        family = guild.get_role(self.access.member_role_id)
        if family is None or any(
            self._channel_permission(channel, role, "view_channel")
            for role in (guild.default_role, family)
        ):
            raise PermissionError("application log must be private to staff")
        staff_ids = self.access.recruiter_role_ids | self.access.leadership_role_ids
        for role_id in staff_ids:
            role = guild.get_role(role_id)
            if (
                role is None
                or not self._channel_permission(channel, role, "view_channel")
                or not self._channel_permission(channel, role, "read_message_history")
                or self._channel_permission(channel, role, "send_messages")
            ):
                raise PermissionError(f"unsafe application log access for staff role {role_id}")
        if guild.me is None or not all(
            self._channel_permission(channel, guild.me, permission)
            for permission in ("view_channel", "send_messages", "read_message_history")
        ):
            raise PermissionError("bot cannot securely deliver application logs")
        allowed_ids = staff_ids | self.access.superadmin_user_ids | {int(guild.me.id)}
        for target, overwrite in channel.overwrites.items():
            if overwrite.view_channel is True and int(target.id) not in allowed_ids:
                raise PermissionError("unexpected principal can view the application log")
        return channel

    def _configured_system_channel(
        self, guild: discord.Guild, key: str
    ) -> discord.TextChannel | None:
        channel_id = APPROVED_CHANNEL_IDS[key]
        if channel_id is None or guild.id != self.settings.guild_id:
            return None
        if key in {"applications", "audit"} and getattr(self.settings, f"{key}_channel_id", None) != channel_id:
            return None
        blueprint = next(item for item in APPROVED_CHANNELS if item.key == key)
        return _bound_system_channel(guild, blueprint)

    def _verify_panel_channel(self, guild: discord.Guild, key: str, channel: discord.TextChannel) -> None:
        if channel is not self._configured_system_channel(guild, key):
            raise PermissionError("Discord panel binding has changed")
        self._verify_system_channel(guild, key, channel)
        if guild.me is None or not all(
            self._channel_permission(channel, guild.me, flag)
            for flag in ("view_channel", "read_message_history", "send_messages", "embed_links", "pin_messages")
        ):
            raise PermissionError(f"unable to update the {key} panel")

    def _verify_system_channel(self, guild: discord.Guild, key: str, channel: object) -> None:
        blueprint = next(item for item in APPROVED_CHANNELS if item.key == key)
        self._require_private_default_view_deny(guild, channel)
        if self._channel_permission(channel, guild.default_role, "view_channel"):
            raise PermissionError(f"{key} channel is visible to @everyone")
        if key == "audit":
            self._verify_audit_channel(guild, channel)
            return
        family = guild.get_role(int(self.access.member_role_id))
        if family is None:
            raise RuntimeError("configured family role is missing")
        family_can_view = self._channel_permission(channel, family, "view_channel")
        if blueprint.visibility in {"member", "member_readonly"}:
            if not family_can_view:
                raise PermissionError(f"family cannot view {key} channel")
            if blueprint.visibility.endswith("_readonly") and self._channel_permission(
                channel, family, "send_messages"
            ):
                raise PermissionError(f"family can send in read-only {key} channel")
        elif family_can_view:
            raise PermissionError(f"family can view private {key} channel")
        expected_staff = set(self.access.leadership_role_ids)
        if blueprint.visibility in {"member", "member_readonly", "staff", "staff_readonly"}:
            expected_staff.update(self.access.recruiter_role_ids)
        allowed_ids = expected_staff | self.access.superadmin_user_ids
        if family_can_view:
            allowed_ids.add(self.access.member_role_id)
        if guild.me is not None:
            allowed_ids.add(guild.me.id)
        if any(overwrite.view_channel is True and target.id not in allowed_ids
               for target, overwrite in channel.overwrites.items()):
            raise PermissionError(f"unexpected principal can view the {key} channel")
        for role_id in expected_staff:
            role = guild.get_role(int(role_id))
            if role is None or not self._channel_permission(channel, role, "view_channel"):
                raise PermissionError(f"staff role cannot view {key} channel: {role_id}")
            if blueprint.visibility.endswith("_readonly") and self._channel_permission(
                channel, role, "send_messages"
            ):
                raise PermissionError(f"staff can send in read-only {key} channel: {role_id}")

    def _application_ticket_channel(
        self, guild: discord.Guild, application_id: str
    ) -> discord.TextChannel | None:
        category_id = int(
            getattr(
                self.settings,
                "applications_category_id",
                DEFAULT_APPLICATIONS_CATEGORY_ID,
            )
        )
        matches = self._application_ticket_matches(
            getattr(guild, "text_channels", ()), category_id, application_id
        )
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _application_ticket_matches(
        channels: Iterable[discord.abc.GuildChannel], category_id: int | None, application_id: str,
    ) -> list[discord.TextChannel]:
        matches = []
        prefix = f"{APPLICATION_MARKER_PREFIX}{application_id}"
        for channel in channels:
            if category_id is not None and getattr(channel, "category_id", None) != category_id:
                continue
            marker = str(getattr(channel, "topic", "") or "").partition(";")[0]
            if marker == prefix:
                matches.append(channel)
        return matches

    async def _fetch_application_ticket_matches(
        self, guild: discord.Guild, category_id: int | None, application_id: str,
    ) -> list[discord.TextChannel]:
        if not isinstance(guild, discord.Guild):
            with contextlib.suppress(discord.InvalidData):
                channels = await guild.fetch_channels()
                return self._application_ticket_matches(channels, category_id, application_id)

        # Decode only the bound ticket. A channel of an unknown Discord type
        # elsewhere in the guild would force a second fetch of the entire list.
        raw_channels = await self.http.get_all_guild_channels(guild.id)
        prefix = f"{APPLICATION_MARKER_PREFIX}{application_id}"
        matches = [
            channel for channel in raw_channels
            if (category_id is None or str(channel.get("parent_id")) == str(category_id))
            and str(channel.get("topic") or "").partition(";")[0] == prefix
        ]
        if not matches:
            return []
        if len(matches) > 1:
            raise RuntimeError("multiple Discord channels match the application ticket")
        match = matches[0]
        if match.get("type") != discord.ChannelType.text.value:
            raise PermissionError("application ticket has an unexpected channel type")
        channel = await guild.fetch_channel(int(match["id"]))
        if not self._application_ticket_matches((channel,), category_id, application_id):
            raise PermissionError("application ticket binding changed during verification")
        return [channel]

    async def _ensure_application_ticket(
        self, guild: discord.Guild, application: object
    ) -> discord.TextChannel:
        application_id = str(_get(application, "application_id", "id", default="")).strip()
        applicant_id = int(
            _get(application, "applicant_user_id", "user_id", default=0) or 0
        )
        services = getattr(self, "services", None)
        core_services = isinstance(services, CoreServicesAdapter)
        if not application_id or applicant_id <= 0 or (core_services and guild.id != self.settings.guild_id):
            raise _ApplicationTicketDeliveryInvalid("application ticket identity is invalid")
        if getattr(guild, "unavailable", False):
            raise RuntimeError("configured GOD guild is unavailable")
        category = self._application_category(guild)
        if category is None:
            raise RuntimeError("configured GOD applications category is unavailable")
        self._verify_private_application_channel(guild, category)
        applicant = None if core_services else guild.get_member(applicant_id)
        if applicant is None:
            applicant = await guild.fetch_member(applicant_id)
        if applicant.id != applicant_id or (core_services and applicant.guild.id != guild.id):
            raise _ApplicationTicketDeliveryInvalid("application ticket applicant binding does not match")
        expected_topic = f"{APPLICATION_MARKER_PREFIX}{application_id};APPLICANT_ID={applicant_id}"
        # A committed ticket may have moved before the worker retries a lost response.
        matches = await self._fetch_application_ticket_matches(guild, None, application_id)
        if len(matches) > 1:
            raise RuntimeError("multiple Discord channels match the application ticket")
        if matches:
            existing = matches[0]
            if existing.category_id != category.id:
                raise PermissionError("application ticket was moved outside the configured category")
            if (existing.type is not discord.ChannelType.text or existing.topic != expected_topic
                    or (core_services and existing.guild.id != guild.id)):
                raise PermissionError("application ticket applicant binding does not match")
            self._verify_private_application_channel(
                guild, existing, applicant=applicant
            )
            return existing

        overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            applicant: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            ),
        }
        if guild.me is None:
            raise RuntimeError("bot member is unavailable")
        overwrites[guild.me] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
            manage_messages=True,
        )
        for role_id in self.access.recruiter_role_ids | self.access.leadership_role_ids:
            role = guild.get_role(int(role_id))
            if role is None:
                raise RuntimeError(f"configured application staff role is missing: {role_id}")
            overwrites[role] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_messages=True,
            )
        for user_id in self.access.superadmin_user_ids:
            member = guild.get_member(int(user_id))
            if member is not None and not member.guild_permissions.administrator:
                overwrites[member] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    manage_messages=True,
                )
        safe_name = "".join(
            char for char in str(getattr(applicant, "name", applicant_id)).casefold()
            if char.isalnum() or char in {"-", "_"}
        )[:60] or str(applicant_id)
        if core_services:
            current = await services.applications.get(application_id)
            if not _application_ticket_delivery_open(current) or _get(current, "applicant_user_id") != applicant_id:
                raise InvalidApplicationTransition("application ticket is no longer eligible for creation")
        channel = await guild.create_text_channel(
            f"заявка-{safe_name}",
            category=category,
            topic=expected_topic,
            overwrites=overwrites,
            reason=f"GOD application ticket {application_id}",
        )
        self._verify_private_application_channel(guild, channel, applicant=applicant)
        return channel

    async def _application_review_card(self, application: object) -> discord.Embed:
        application_id = str(_get(application, "application_id", "id", default=""))
        history = await self.services.prior_application_submissions(application_id)
        return application_review_embed(application, history=history)

    async def _publish_application_ticket_card(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        application: object,
        *,
        attachment: discord.File | None = None,
    ) -> discord.Message:
        try:
            application_id = str(_get(application, "application_id", "id", default="") or "").strip()
            if not application_id:
                raise ValueError("application card identity is invalid")
            existing = await self._find_application_review_message(channel, application_id)
            ticket = await self._verified_application_ticket(guild, application, expected_channel_id=channel.id)
            if ticket is None:
                raise PermissionError("application card ticket is no longer available")

            current = await self.services.get_application(application_id)
            if (not _application_ticket_delivery_open(current)
                    or _get(current, "applicant_user_id", "user_id") != _get(application, "applicant_user_id", "user_id")):
                raise InvalidApplicationTransition("application card is no longer eligible for publication")
            core_services = isinstance(self.services, CoreServicesAdapter)
            if existing is None:
                embed = await self._application_review_card(current)
                attachment = attachment or self._application_file(current)
                roles = [
                    role
                    for role_id in sorted(self.access.recruiter_role_ids)
                    if (role := guild.get_role(int(role_id))) is not None
                ]
                if not roles:
                    raise RuntimeError("configured recruiter role is missing")
                kwargs: dict[str, Any] = {
                    "content": " ".join(f"<@&{role.id}>" for role in roles) + " новая заявка GOD",
                    "embed": embed,
                    "view": self.review_view,
                    "nonce": _application_review_nonce(application_id),
                    "allowed_mentions": discord.AllowedMentions(roles=roles, users=False, everyone=False, replied_user=False),
                }
                if attachment is not None:
                    kwargs["file"] = attachment
                if core_services:
                    latest = await self.services.applications.get(application_id)
                    if (not _application_ticket_delivery_open(latest) or _get(latest, "version") != _get(current, "version")
                            or _get(latest, "applicant_user_id") != _get(current, "applicant_user_id")):
                        raise InvalidApplicationTransition("application card changed during publication")
                existing = await ticket.send(**kwargs)
            if core_services:
                await retry_sqlite_lock(
                    self.services.applications.record_discord_ticket,
                    application_id, int(_get(current, "applicant_user_id", "user_id")), guild.id, ticket.id,
                    retry_delays=_OUTBOX_RECEIPT_RETRY_DELAYS,
                )
            return existing
        finally:
            if attachment is not None:
                attachment.close()

    async def finalize_application(
        self, interaction: discord.Interaction, draft: ApplicationDraft
    ) -> discord.TextChannel | None:
        if self.diagnostic_only:
            return
        if interaction.user.id != draft.owner_id or interaction.guild_id != self.settings.guild_id:
            await self._append_action_audit(
                actor_user_id=getattr(interaction.user, "id", None),
                action="application_submit",
                target_type="application",
                target_id="new",
                result="denied",
                source="discord_modal",
            )
            await self._respond(interaction, "Недопустимый контекст анкеты.", ephemeral=True)
            return
        ticket: discord.TextChannel | None = None
        async with self._application_ticket_delivery_lock:
            try:
                application = await self.services.submit_application(draft)
            except Exception as exc:
                draft.submitted = False
                await self._append_action_audit(
                    actor_user_id=interaction.user.id,
                    action="application_submit",
                    target_type="application",
                    target_id="new",
                    result="failure",
                    source="discord_modal",
                    detail={"error_type": type(exc).__name__},
                )
                message = "Не удалось подтвердить отправку. Попробуйте ещё раз чуть позже."
                if isinstance(exc, (MemberIdentityConflict, ReturnCaseConflict)):
                    message = str(exc)
                elif isinstance(exc, ApplicationRetryError):
                    message = self._application_retry_message(exc.retry_at)
                await self._respond(interaction, message, ephemeral=True)
                return
            draft.submitted = True
            application_id = str(_get(application, "id", "application_id", default=""))
            guild = interaction.guild
            if guild is not None:
                try:
                    # The committed outbox job can finish delivery after a slow Discord request.
                    async with asyncio.timeout(_APPLICATION_TICKET_IMMEDIATE_DELIVERY_SECONDS):
                        candidate_ticket = await self._ensure_application_ticket(guild, application)
                        streamed_attachment = None
                        if draft.image_path and not draft.image_bytes:
                            streamed_attachment = discord.File(
                                draft.image_path,
                                filename=draft.image_name or "screenshot.png",
                                spoiler=True,
                            )
                        await self._publish_application_ticket_card(
                            guild,
                            candidate_ticket,
                            application,
                            attachment=streamed_attachment,
                        )
                        ticket = candidate_ticket
                except Exception as exc:
                    LOG.warning(
                        "application ticket creation failed",
                        extra={"application_id": application_id, "error_type": type(exc).__name__},
                    )
                    await self._append_action_audit(
                        actor_user_id=interaction.user.id,
                        action="application_ticket_create",
                        target_type="application",
                        target_id=application_id or "unknown",
                        result="failure",
                        source="discord_modal",
                        detail={"error_type": type(exc).__name__},
                    )
        with contextlib.suppress(discord.HTTPException):
            await self._respond(
                interaction,
                (
                    f"Заявка отправлена. Ваш закрытый тикет: {ticket.mention}"
                    if ticket is not None
                    else "Заявка сохранена. Закрытый тикет будет создан автоматически."
                ),
                ephemeral=True,
            )
        return ticket

    async def _verified_application_ticket(
        self, guild: discord.Guild, application: object, *, expected_channel_id: int | None = None,
        detect_moved_ticket: bool = False, prefer_recorded_channel: bool = False,
    ) -> discord.TextChannel | None:
        application_id = str(_get(application, "application_id", "id", default="")).strip()
        applicant_id = int(_get(application, "applicant_user_id", "user_id", default=0) or 0)
        if guild.id != self.settings.guild_id or not application_id or applicant_id <= 0:
            raise PermissionError("application ticket identity is invalid")
        category_id = self.settings.applications_category_id
        receipt_channel_id = None
        if (prefer_recorded_channel and expected_channel_id is not None and not detect_moved_ticket
                and isinstance(self.services, CoreServicesAdapter) and self.services.database is not None):
            receipt_channel_id = await self.services.applications.get_discord_ticket_channel(
                application_id, applicant_id, guild.id,
            )
        if receipt_channel_id is not None:
            if receipt_channel_id != expected_channel_id:
                raise PermissionError("application ticket binding changed")
            # A recorded private ticket can be verified without listing the entire guild.
            ticket = await guild.fetch_channel(receipt_channel_id)
        else:
            matches = await self._fetch_application_ticket_matches(
                guild, None if detect_moved_ticket else category_id, application_id,
            )
            if not matches:
                return None
            if len(matches) != 1:
                raise PermissionError("application ticket binding is ambiguous")
            ticket = matches[0]
        expected_topic = f"{APPLICATION_MARKER_PREFIX}{application_id};APPLICANT_ID={applicant_id}"
        if (ticket.type is not discord.ChannelType.text or ticket.guild.id != guild.id
                or getattr(ticket, "category_id", None) != category_id or getattr(ticket, "topic", None) != expected_topic
                or (expected_channel_id is not None and ticket.id != expected_channel_id)):
            raise PermissionError("application ticket binding changed")
        self._verify_private_application_channel(guild, ticket, bound_applicant_id=applicant_id)
        return ticket

    async def _find_application_review_message(
        self, channel: discord.TextChannel, application_id: str, *, history_limit: int | None = None,
        source_message_id: int | None = None,
    ) -> discord.Message | None:
        if self.user is None:
            raise RuntimeError("Discord application card author is unavailable")
        history = (
            channel.history(limit=history_limit, after=discord.Object(id=source_message_id - 1), oldest_first=False)
            if source_message_id is not None else channel.history(limit=history_limit)
        )
        async for card in history:
            if (card.author.id == self.user.id and getattr(card, "webhook_id", None) is None
                    and parse_application_id(card) == application_id):
                return card
        return None

    async def _application_review_source(
        self, interaction: discord.Interaction, application_id: str, source_message_id: int,
        *, expected_version: int | None = None,
    ) -> tuple[object, discord.TextChannel, discord.Message]:
        guild = interaction.guild
        stale = "Откройте актуальную карточку в закрытом канале заявки."
        if (guild is None or guild.id != self.settings.guild_id or interaction.channel_id is None
                or type(source_message_id) is not int or source_message_id <= 0):
            raise _ApplicationReviewSourceUnavailable(stale)
        for attempt, timeout in enumerate((5, 8), start=1):
            phase = "application"
            try:
                async with asyncio.timeout(timeout):
                    if isinstance(self.services, CoreServicesAdapter):
                        application = await self.services.applications.get(application_id)
                    else:
                        application = await self.services.get_application(application_id)
                    if (application is None or _get(application, "redacted_at") is not None
                            or str(_get(application, "application_id", "id", default="")) != application_id):
                        raise _ApplicationReviewSourceUnavailable(stale)
                    if expected_version is not None and _get(application, "version") != expected_version:
                        raise _ApplicationReviewSourceUnavailable(_APPLICATION_REVIEW_CHANGED)
                    phase = "ticket"
                    ticket = await self._verified_application_ticket(
                        guild, application, expected_channel_id=interaction.channel_id, prefer_recorded_channel=True,
                    )
                    if ticket is None:
                        raise _ApplicationReviewSourceUnavailable(stale)
                    phase = "message"
                    card = await self._find_application_review_message(
                        ticket, application_id, source_message_id=source_message_id,
                    )
                    if card is None or card.id != source_message_id:
                        raise _ApplicationReviewSourceUnavailable(stale)
                    return application, ticket, card
            except _ApplicationReviewSourceUnavailable:
                raise
            except (PermissionError, discord.NotFound) as exc:
                raise _ApplicationReviewSourceUnavailable(stale) from exc
            except (ValueError, RuntimeError, OSError, sqlite3.Error, aiohttp.ClientError,
                    discord.HTTPException, discord.RateLimited) as exc:
                LOG.warning(
                    "GOD application review verification failed (phase=%s, attempt=%s, error=%s, status=%s)",
                    phase, attempt, type(exc).__name__, getattr(exc, "status", None),
                )
                if attempt == 1 and _transient_approval_failure(exc):
                    continue
                raise _ApplicationReviewSourceUnavailable(
                    "Не удалось подтвердить карточку заявки. Повторите попытку или откройте её в ЛК."
                ) from exc

    async def application_review_version(
        self, interaction: discord.Interaction, *, application_id: str,
    ) -> int | None:
        guild = interaction.guild
        if (self.diagnostic_only or guild is None or guild.id != self.settings.guild_id
                or interaction.channel_id is None or not self.access.is_reviewer(interaction.user)):
            return None
        # New cards carry the version in the bot-authored message. The submit
        # path rechecks it against the live record before any state change.
        message = getattr(interaction, "message", None)
        if (message is not None and self.user is not None and message.author.id == self.user.id
                and message.webhook_id is None and parse_application_id(message) == application_id):
            version = parse_application_review_version(message)
            if version is not None:
                return version
        # Legacy cards do not have a version in their message.
        try:
            async with asyncio.timeout(1.5):
                if isinstance(self.services, CoreServicesAdapter):
                    application = await self.services.applications.get(application_id)
                else:
                    application = await self.services.get_application(application_id)
        except (ValueError, RuntimeError, OSError, sqlite3.Error):
            return None
        if (application is None or _get(application, "redacted_at") is not None
                or str(_get(application, "application_id", "id", default="")) != application_id
                or _get(application, "status") not in ACTIVE_STATUSES):
            return None
        version = _get(application, "version")
        return version if type(version) is int and version >= 1 else None

    @staticmethod
    async def _defer_application_review(interaction: discord.Interaction) -> bool:
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except discord.NotFound as exc:
            if exc.code != 10062:  # Discord's Unknown Interaction
                raise
            # The acknowledgement expired. Only a fresh user action may start this decision.
            LOG.info("GOD application review acknowledgement expired before dispatch")
            return False
        return True

    async def handle_application_review(
        self,
        interaction: discord.Interaction,
        *,
        action: str,
        application_id: str,
        source_message_id: int,
        reason: str = "",
        expected_version: int | None = None,
    ) -> None:
        if self.diagnostic_only:
            return
        if action in {"accept", "reject", "check_refused"}:
            allowed = can_decide_application(self.settings, interaction.user.id, _role_ids(interaction.user))
        else:
            allowed = self.access.is_reviewer(interaction.user)
        if (action != "reject" or not allowed) and not interaction.response.is_done():
            if not await self._defer_application_review(interaction):
                return
        if not allowed:
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=f"application_{action}",
                target_type="application",
                target_id=application_id,
                result="denied",
                source="discord_button",
            )
            await self._respond(interaction, "Недостаточно прав для этого действия.", ephemeral=True)
            return
        if action == "reject" and not reason.strip():
            await self._respond(interaction, "Комментарий обязателен.", ephemeral=True)
            return
        if action == "reject" and (type(expected_version) is not int or expected_version < 1):
            await self._respond(interaction, _APPLICATION_REVIEW_CHANGED, ephemeral=True)
            return
        if not interaction.response.is_done():
            if not await self._defer_application_review(interaction):
                return
        if action != "accept":
            try:
                application, ticket, _ = await self._application_review_source(
                    interaction, application_id, source_message_id, expected_version=expected_version,
                )
            except _ApplicationReviewSourceUnavailable as exc:
                LOG.info("GOD application action %s could not verify its source: %s", action, exc)
                await self._respond(interaction, str(exc), ephemeral=True)
                return
        if action in {"call", "interview_completed"} and int(_get(
            application, "applicant_user_id", "user_id", default=0,
        ) or 0) == interaction.user.id:
            await self._respond(interaction, SELF_REVIEW_DENIED, ephemeral=True)
            return
        if action in {"timeline", "brief", "interview_completed"}:
            await self._application_workspace(interaction, application_id, application, action)
            return
        if action == "call":
            if str(_get(application, "status", default="")) in FINAL_STATUSES:
                await self._respond(interaction, "Заявка уже закрыта.", ephemeral=True)
                return
            version = _get(application, "version")
            if type(version) is not int or version < 1:
                await self._respond(interaction, _APPLICATION_REVIEW_CHANGED, ephemeral=True)
                return
            configured_channels = set(self.settings.interview_channel_ids)
            configured_categories = set(self.settings.interview_category_ids)
            voice_channels = [
                channel
                for channel in ticket.guild.voice_channels
                if (
                    int(channel.id) in configured_channels
                    or int(getattr(channel, "category_id", 0) or 0)
                    in configured_categories
                )
                and "обзвон" in str(getattr(channel, "name", "")).casefold()
            ]
            if not voice_channels:
                await self._respond(
                    interaction,
                    "Каналы собеседования ещё не настроены.",
                    ephemeral=True,
                )
                return
            await self._respond(
                interaction,
                "Выберите голосовой канал для собеседования.",
                view=ApplicationInterviewSelectView(
                    self,
                    application_id=application_id,
                    owner_id=interaction.user.id,
                    guild_id=ticket.guild.id,
                    source_message_id=source_message_id,
                    expected_version=version,
                    channels=voice_channels,
                ),
                ephemeral=True,
            )
            return
        try:
            if action == "claim":
                status = str(_get(application, "status", default=""))
                review_permissions = {}
                if (isinstance(self.services, CoreServicesAdapter) and self.services.database is not None
                        and await return_staff_restriction(self.services.database, application_id) is not None):
                    leadership = await self._require_application_decision_actor(
                        interaction.guild, interaction.user.id, application_id,
                    )
                    review_permissions = {"allow_restricted_return_decision": leadership}
                if status in {"needs_info", "interview"}:
                    await self.services.transition_application(
                        application_id, "in_review", interaction.user.id,
                        expected_version=_get(application, "version"),
                        **review_permissions,
                    )
                else:
                    await self.services.claim_application(application_id, interaction.user.id, **review_permissions)
            elif action == "accept":
                await self._accept_application(interaction, application_id, reason=reason, source_message_id=source_message_id)
            else:
                status = {
                    "reject": "rejected",
                    "check_refused": "check_refused",
                }.get(action)
                if status is None:
                    raise ValueError("unknown application action")
                leadership = await self._require_application_decision_actor(interaction.guild, interaction.user.id, application_id)
                version = expected_version if action == "reject" else _get(application, "version")
                if type(version) is not int or version < 1:
                    raise RuntimeError("application is missing its current version")
                await self.services.transition_application(
                    application_id,
                    status,
                    interaction.user.id,
                    reason=(
                        "отказался от проверки на софт; без дополнительных действий"
                        if action == "check_refused"
                        else reason
                    ),
                    expected_version=version,
                    **({"allow_restricted_return_decision": leadership} if isinstance(self.services, CoreServicesAdapter) else {}),
                )
        except Exception as exc:
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action=f"application_{action}",
                target_type="application",
                target_id=application_id,
                result="denied" if isinstance(exc, (_ApplicationDecisionAccessDenied, ApplicationDecisionPermissionError)) else "failure",
                source="discord_button",
                detail={"error_type": type(exc).__name__},
            )
            transfer = isinstance(exc, IdentityTransferRequired)
            return_denied = isinstance(exc, ReturnReviewAccessDenied) or (
                isinstance(exc, _ApplicationDecisionAccessDenied) and isinstance(exc.__cause__, ReturnReviewAccessDenied)
            )
            if (action == "accept" and (transfer or return_denied)
                    and isinstance(self.services, CoreServicesAdapter) and self.services.database is not None):
                try:
                    if await recovery_prompt(self, interaction, application_id, source_message_id, leader=transfer):
                        return
                except (sqlite3.Error, OSError, ValueError) as prompt_error:
                    LOG.warning("GOD recovery prompt unavailable (%s)", type(prompt_error).__name__)
            if isinstance(exc, _DiscordRoleReadbackUnavailable) and isinstance(
                exc.__cause__, (RosterLinkConflict, RosterLinkEvidenceUnavailable)
            ):
                message = f"Выдача роли ожидает сверки состава. {exc.__cause__}"
            elif isinstance(exc, (MemberIdentityConflict, ApplicationDecisionPermissionError, ReturnReviewAccessDenied, _ApplicationDecisionAccessDenied,
                                _ApplicationDecisionAccessUnavailable, _ApplicationReviewSourceUnavailable)):
                message = str(exc)
            elif isinstance(exc, (ApplicationConflictError, InvalidApplicationTransition)):
                message = _APPLICATION_REVIEW_CHANGED
            else:
                message = "Действие не выполнено. Проверьте актуальный статус заявки."
            await self._respond(
                interaction,
                message,
                ephemeral=True,
            )
            return
        # A committed decision is visible to the reviewer even if refreshing
        # its Discord card has to be retried by the durable delivery queue.
        with contextlib.suppress(discord.HTTPException):
            await self._respond(interaction, {
                "claim": "Заявка взята на рассмотрение.",
                "accept": "Заявка принята. Семейная роль подтверждена.",
                "reject": "Заявка отклонена.",
                "check_refused": "Отказ от проверки зафиксирован.",
            }.get(action, "Статус заявки обновлён."), ephemeral=True)
        # The redaction worker uses the same lock to scrub any edit in flight.
        try:
            async with asyncio.timeout(8), self._application_ticket_delivery_lock:
                current = await self.services.get_application(application_id)
                if current is not None and _get(current, "redacted_at") is None:
                    embed = await self._application_review_card(current)
                    verified, _, card = await self._application_review_source(interaction, application_id, source_message_id)
                    if _get(verified, "version") == _get(current, "version"):
                        terminal = str(_get(verified, "status", default="")) in FINAL_STATUSES
                        await card.edit(
                            embed=embed, view=None if terminal else self.review_view,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
        except (PermissionError, discord.HTTPException, TimeoutError):
            pass
        except Exception:
            LOG.exception("application card refresh failed", extra={"application_id": application_id})

    async def _application_workspace(
        self, interaction: discord.Interaction, application_id: str, application: object, action: str,
    ) -> None:
        guild = interaction.guild
        timeline = self.event_timeline
        if timeline is None or guild is None:
            await self._respond(interaction, "История заявки сейчас недоступна.", ephemeral=True)
            return
        try:
            if action == "interview_completed":
                await timeline.reconcile_interview_receipts(guild.id, application_id=application_id)
            rows = await timeline.for_application(guild.id, application_id, limit=40)
            status = str(_get(application, "status", default=""))
            invitation = next((row for row in rows if row["action"] == "interview_invited"
                               and "sent" in (row["detail"].get("dm_delivery"), row["detail"].get("ticket_delivery"))), None)
            if action == "interview_completed":
                if invitation is None or status in FINAL_STATUSES:
                    await self._respond(interaction, "Нужна открытая заявка с отправленным вызовом.", ephemeral=True)
                    return
                detail = invitation["detail"]
                interview_id = detail.get("interview_id") or invitation["event_id"]
                stored = await timeline.record(
                    guild_id=guild.id, source="interview", source_id=f"completed:{interview_id}",
                    kind="interview_decision", occurred_at=discord.utils.utcnow(), actor_user_id=interaction.user.id,
                    subject_user_id=int(_get(application, "applicant_user_id", "user_id", default=0)),
                    application_id=application_id, facts={"interview_id": interview_id, "result": "completed"},
                )
                await self._respond(interaction, "Обзвон отмечен." if stored else "Обзвон уже отмечен.", ephemeral=True)
                return
            labels = {
                "application_submitted": "Заявка подана", "application_claimed": "Взята на рассмотрение",
                "application_interview_call": "Вызов на обзвон", "interview_invited": "Вызов на обзвон",
                "interview_unconfirmed": "Доставка вызова не подтверждена",
                "interview_joined": "Кандидат вошёл в голос", "interview_left": "Кандидат вышел из голоса",
                "interview_decision": "Рекрутер подтвердил обзвон", "application_status_changed": "Изменён статус",
                "application_role_grant": "Выдача роли",
            }
            history = []
            for row in rows:
                action_name = row["action"]
                if action_name == "interview_invited" and row["detail"].get("result") == "uncertain":
                    action_name = "interview_unconfirmed"
                if action_name in labels:
                    history.append(f"{row['created_at'][:19].replace('T', ' ')} UTC · {labels[action_name]}")
                if len(history) == 12:
                    break
            heading = "История заявки" if action == "timeline" else "Обзор заявки"
            embed = discord.Embed(title=heading, description="\n".join(history) or "Нет записанных событий.")
            if action == "brief":
                counts = {name: sum(row["action"] == name for row in rows)
                          for name in ("interview_invited", "interview_joined", "interview_decision")}
                advice = "Проверьте историю заявки и подтвердите результат обзвона перед решением."
                if self.workspace_model is not None:
                    output = await self.workspace_model.generate(
                        "Ты помощник рекрутера. Отвечай по-русски. Назови следующий шаг по фактам. "
                        "Не оценивай человека и не принимай решение о приёме.",
                        f"Статус: {status}. Всего вызовов {counts['interview_invited']}, "
                        f"входов в голос {counts['interview_joined']}, отметок рекрутера {counts['interview_decision']}.",
                    )
                    if output:
                        advice = output[:600]
                embed.add_field(name="Что проверить", value=advice, inline=False)
            await self._respond(interaction, embed=embed, ephemeral=True)
        except (ValueError, sqlite3.Error):
            LOG.exception("failed to open GOD application workspace")
            await self._respond(interaction, "История заявки сейчас недоступна.", ephemeral=True)

    async def handle_application_interview(
        self,
        interaction: discord.Interaction,
        *,
        application_id: str,
        voice_channel_id: int,
        source_message_id: int,
        expected_version: int,
    ) -> None:
        if self.diagnostic_only:
            return
        if not self.access.is_reviewer(interaction.user):
            await self._respond(interaction, "Недостаточно прав.", ephemeral=True)
            return
        if type(expected_version) is not int or expected_version < 1:
            await self._respond(interaction, _APPLICATION_REVIEW_CHANGED, ephemeral=True)
            return
        guild = interaction.guild
        if guild is None or guild.id != self.settings.guild_id:
            await self._respond(interaction, "Неверный сервер.", ephemeral=True)
            return
        channel = guild.get_channel(int(voice_channel_id))
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            await self._respond(interaction, "Голосовой канал не найден.", ephemeral=True)
            return
        allowed = (
            int(channel.id) in self.settings.interview_channel_ids
            or int(getattr(channel, "category_id", 0) or 0)
            in self.settings.interview_category_ids
        ) and "обзвон" in str(getattr(channel, "name", "")).casefold()
        if not allowed:
            await self._respond(interaction, "Этот канал не разрешён.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        delivery = {"voice_channel_id": int(channel.id), "dm_delivery": "skipped", "ticket_delivery": "skipped"}
        try:
            application, ticket, _ = await self._application_review_source(
                interaction, application_id, source_message_id, expected_version=expected_version,
            )
        except _ApplicationReviewSourceUnavailable as exc:
            await self._respond(interaction, str(exc), ephemeral=True)
            return
        if str(_get(application, "status", default="")) in FINAL_STATUSES:
            await self._finish_application_interview_call(
                interaction, application_id, "Заявка закрыта или недоступна.",
                delivery={**delivery, "reason": "application_closed"},
            )
            return
        applicant_id = int(_get(application, "applicant_user_id", "user_id", default=0) or 0)
        if applicant_id == interaction.user.id:
            await self._respond(interaction, SELF_REVIEW_DENIED, ephemeral=True)
            return
        try:
            async with asyncio.timeout(_APPLICATION_MEMBER_LOOKUP_SECONDS):
                applicant = await guild.fetch_member(applicant_id)
        except discord.NotFound:
            await self._finish_application_interview_call(
                interaction, application_id, "Кандидат вышел с сервера Discord.",
                delivery={**delivery, "reason": "applicant_not_in_guild"},
            )
            return
        except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError) as exc:
            await self._finish_application_interview_call(
                interaction, application_id, "Не удалось проверить доступ кандидата. Попробуйте ещё раз.",
                delivery={**delivery, "error_type": type(exc).__name__},
            )
            return
        voice_permissions = channel.permissions_for(applicant)
        if not (voice_permissions.view_channel and voice_permissions.connect):
            await self._finish_application_interview_call(
                interaction, application_id, f"Кандидату недоступен {channel.mention}. Выберите другой канал обзвона.",
                delivery={**delivery, "reason": "voice_access_denied"},
            )
            return

        try:
            await self._require_application_decision_actor(guild, interaction.user.id, application_id)
        except (_ApplicationDecisionAccessDenied, _ApplicationDecisionAccessUnavailable) as exc:
            await self._respond(interaction, str(exc), ephemeral=True)
            return
        except discord.HTTPException:
            await self._respond(interaction, "Не удалось проверить права на обзвон в Discord.", ephemeral=True)
            return
        if await self.application_review_version(interaction, application_id=application_id) != expected_version:
            await self._respond(interaction, _APPLICATION_REVIEW_CHANGED, ephemeral=True)
            return

        attempt = None
        dm_destination = applicant
        dm_delivery = "unavailable"
        if isinstance(self.services, CoreServicesAdapter):
            if self.event_timeline is None:
                await self._respond(interaction, "История заявок недоступна. Повторите попытку позже.", ephemeral=True)
                return
            try:
                async with asyncio.timeout(10):
                    dm = await applicant.create_dm()
                dm_destination = dm if self._interview_dm_matches(dm, applicant_id) else None
            except discord.Forbidden:
                dm_destination = None
                dm_delivery = "blocked"
            except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError):
                dm_destination = None
            try:
                await self._require_application_decision_actor(guild, interaction.user.id, application_id)
                started_at = discord.utils.utcnow()
                event_id = await retry_sqlite_lock(
                    self.services.outbox.reserve_application_interview,
                    application_id, int(interaction.id),
                    {
                        "guild_id": guild.id, "actor_user_id": interaction.user.id, "applicant_user_id": applicant_id,
                        "version": expected_version, "ticket_channel_id": ticket.id, "voice_channel_id": channel.id,
                        "dm_channel_id": dm_destination.id if dm_destination is not None else None,
                        "dm_preflight": dm_delivery, "interaction_id": int(interaction.id),
                        "started_at": started_at.isoformat(),
                    },
                    retry_delays=_OUTBOX_RECEIPT_RETRY_DELAYS,
                )
            except (_ApplicationDecisionAccessDenied, _ApplicationDecisionAccessUnavailable) as exc:
                await self._respond(interaction, str(exc), ephemeral=True)
                return
            except (sqlite3.Error, discord.HTTPException):
                LOG.warning("could not reserve GOD interview delivery")
                await self._respond(interaction, "Не удалось сохранить вызов. Повторите попытку позже.", ephemeral=True)
                return
            if event_id is None:
                await self._respond(interaction, "Заявка изменилась или этот вызов уже обрабатывается.", ephemeral=True)
                return
            attempt = (event_id, started_at)

        voice_url = channel.jump_url
        dm_message_id = ticket_message_id = None
        if dm_destination is not None:
            dm_delivery, dm_message_id = await self._send_application_interview_invitation(
                dm_destination,
                "📞 Вас пригласили на обзвон в GOD Dynasty. Откройте голосовой канал и нажмите «Подключиться».",
                voice_url=voice_url,
                allowed_mentions=discord.AllowedMentions.none(),
                marker_url=self._interview_receipt_url(attempt[0], "dm") if attempt else None,
            )
        if attempt:
            await self._save_live_interview_observation(attempt[0], application_id, "dm", dm_delivery, dm_message_id)
        ticket_delivery = "unavailable"
        try:
            current, ticket, _ = await self._application_review_source(
                interaction, application_id, source_message_id, expected_version=expected_version,
            )
        except _ApplicationReviewSourceUnavailable:
            pass
        else:
            ticket_permissions = ticket.permissions_for(applicant)
            if (str(_get(current, "status", default="")) not in FINAL_STATUSES
                    and ticket_permissions.view_channel and ticket_permissions.read_message_history
                    and await self.application_review_version(interaction, application_id=application_id) == expected_version):
                ticket_delivery, ticket_message_id = await self._send_application_interview_invitation(
                    ticket,
                    f"📞 {applicant.mention}, {interaction.user.mention} приглашает вас на обзвон в {channel.mention}.",
                    voice_url=voice_url,
                    allowed_mentions=discord.AllowedMentions(
                        users=[applicant], roles=False, everyone=False, replied_user=False,
                    ),
                    marker_url=self._interview_receipt_url(attempt[0], "ticket") if attempt else None,
                )
        if attempt:
            await self._save_live_interview_observation(
                attempt[0], application_id, "ticket", ticket_delivery, ticket_message_id,
            )

        delivery.update(dm_delivery=dm_delivery, ticket_delivery=ticket_delivery,
                        dm_message_id=dm_message_id, ticket_message_id=ticket_message_id)
        dm_text = {
            "sent": "Личное сообщение отправлено.",
            "blocked": "Discord отклонил личное сообщение.",
            "failed": "Личное сообщение отправить не удалось.",
            "unavailable": "Личные сообщения недоступны.",
            "uncertain": "Доставка личного сообщения пока не подтверждена.",
        }[dm_delivery]
        ticket_text = (
            "Кандидат отмечен в тикете."
            if ticket_delivery == "sent"
            else "Подтверждение доставки в тикет ожидается." if ticket_delivery == "uncertain"
            else "Уведомление в тикет отправить не удалось."
        )
        await self._finish_application_interview_call(
            interaction, application_id, f"{dm_text} {ticket_text}", delivery=delivery, applicant_id=applicant_id,
            attempt=attempt,
        )

    @staticmethod
    def _interview_dm_matches(channel: object, applicant_id: int) -> bool:
        return isinstance(channel, discord.DMChannel) and [user.id for user in channel.recipients] == [applicant_id]

    def _interview_receipt_url(self, event_id: str, destination: str) -> str:
        return f"{self._site_url('/dashboard')}#{audit_delivery_fragment(f'GOD_INTERVIEW:{event_id}:{destination}')}"

    def _interview_message_matches(self, message: object, channel_id: int, marker_url: str) -> bool:
        return (
            self.user is not None and type(getattr(message, "id", None)) is int and message.id > 0
            and getattr(getattr(message, "channel", None), "id", None) == channel_id
            and getattr(message, "webhook_id", None) is None
            and getattr(getattr(message, "author", None), "id", None) == self.user.id
            and sum(embed.url == marker_url for embed in message.embeds) == 1
        )

    async def _send_application_interview_invitation(
        self,
        destination: discord.Member | discord.TextChannel | discord.DMChannel,
        content: str,
        *,
        voice_url: str,
        allowed_mentions: discord.AllowedMentions,
        marker_url: str | None = None,
    ) -> tuple[str, int | None]:
        kwargs = {}
        if marker_url is not None:
            kwargs["embed"] = discord.Embed(title="GOD Dynasty", url=marker_url)
            kwargs["nonce"] = hashlib.sha256(marker_url.encode()).hexdigest()[:24]
        try:
            async with asyncio.timeout(15):
                message = await destination.send(
                    content,
                    view=link_panel_view(label="Открыть обзвон", url=voice_url),
                    allowed_mentions=allowed_mentions,
                    **kwargs,
                )
        except discord.Forbidden:
            return "blocked", None
        except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError):
            return ("uncertain" if marker_url is not None else "failed"), None
        if marker_url is None:
            return "sent", None
        if self._interview_message_matches(message, destination.id, marker_url):
            return "sent", message.id
        return "uncertain", None

    async def _read_interview_receipt(
        self, destination: discord.TextChannel | discord.DMChannel, event_id: str, route: str, started_at: datetime,
    ) -> tuple[str, int | None]:
        url = self._interview_receipt_url(event_id, route)
        message_id = None
        async for candidate in destination.history(
            limit=None, after=started_at - timedelta(seconds=5), before=started_at + timedelta(minutes=5),
        ):
            if self._interview_message_matches(candidate, destination.id, url):
                if message_id is not None:
                    return "uncertain", None
                message_id = candidate.id
        return ("sent", message_id) if message_id is not None else ("uncertain", None)

    async def _save_live_interview_observation(
        self, event_id: str, application_id: str, route: str, status: str, message_id: int | None,
    ) -> None:
        if status == "uncertain":
            return
        try:
            await _persist_outbox_receipt(
                self.services.outbox.save_application_interview_observation,
                event_id, application_id, route, status, message_id,
            )
        except sqlite3.Error:
            LOG.warning("GOD interview observation could not be saved")

    @staticmethod
    def _stored_interview_observation(receipt: object, default: str) -> tuple[str, int | None]:
        if receipt is None:
            return default, None
        if not isinstance(receipt, dict) or receipt.keys() != {"status", "message_id"}:
            raise ValueError("invalid interview delivery observation")
        status, message_id = receipt["status"], receipt["message_id"]
        missing_message = status == "sent" and (type(message_id) is not int or message_id <= 0)
        unexpected_message = status != "sent" and message_id is not None
        if status not in ("sent", "blocked", "unavailable", "skipped") or missing_message or unexpected_message:
            raise ValueError("invalid interview delivery observation")
        return status, message_id

    async def _recover_application_interview(
        self, guild: discord.Guild, message: object, payload: Mapping[str, Any],
    ) -> int:
        timeline = self.event_timeline
        event_id = str(_get(message, "message_id", default=""))
        application_id = str(_get(message, "aggregate_id", default=""))
        lock_token = _get(message, "lock_token")
        dm_channel_id = payload.get("dm_channel_id")
        ids = ("guild_id", "actor_user_id", "applicant_user_id", "ticket_channel_id", "voice_channel_id",
               "interaction_id", "version")
        anchor_keys = {*ids, "dm_channel_id", "dm_preflight", "started_at"}
        if (timeline is None or not isinstance(self.services, CoreServicesAdapter)
                or not isinstance(lock_token, str) or not lock_token or not application_id
                or _get(message, "aggregate_type") != "application" or str(uuid.UUID(event_id)) != event_id
                or not anchor_keys <= payload.keys() <= anchor_keys | {"dm_receipt", "ticket_receipt"}
                or any(type(payload[key]) is not int or payload[key] <= 0 for key in ids)
                or payload["guild_id"] != guild.id or guild.id != self.settings.guild_id
                or _get(message, "dedupe_key") != f"application:{application_id}:interview:{payload['interaction_id']}"
                or payload["dm_preflight"] not in ("blocked", "unavailable")
                or (dm_channel_id is not None and (type(dm_channel_id) is not int or dm_channel_id <= 0))):
            raise ValueError("interview recovery intent does not match its application")
        started_at = datetime.fromisoformat(payload["started_at"])
        if started_at.utcoffset() is None or started_at > discord.utils.utcnow():
            raise ValueError("interview recovery timestamp does not match")
        application = await self.services.applications.get(application_id)
        applicant_id = payload["applicant_user_id"]
        if application is None or _get(application, "applicant_user_id") != applicant_id:
            raise ValueError("interview recovery applicant no longer matches")

        dm_delivery, dm_message_id = self._stored_interview_observation(
            payload.get("dm_receipt"), payload["dm_preflight"] if dm_channel_id is None else "uncertain",
        )
        if dm_channel_id is None and dm_delivery == "sent":
            raise ValueError("interview DM observation lacks its destination binding")
        ticket_delivery, ticket_message_id = self._stored_interview_observation(payload.get("ticket_receipt"), "uncertain")
        if not _get(application, "redacted_at"):
            if dm_channel_id is not None and dm_delivery == "uncertain":
                try:
                    async with asyncio.timeout(12):
                        dm = await self.fetch_channel(dm_channel_id)
                        if getattr(dm, "id", None) == dm_channel_id and self._interview_dm_matches(dm, applicant_id):
                            dm_delivery, dm_message_id = await self._read_interview_receipt(dm, event_id, "dm", started_at)
                except (discord.Forbidden, discord.NotFound):
                    pass
                except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError):
                    if _get(message, "attempts", default=0) < 3:
                        raise
                if dm_delivery == "sent":
                    await self.services.outbox.save_application_interview_observation(
                        event_id, application_id, "dm", dm_delivery, dm_message_id, lock_token=lock_token,
                    )
            if ticket_delivery == "uncertain":
                try:
                    async with asyncio.timeout(12):
                        ticket = await self._verified_application_ticket(
                            guild, application, expected_channel_id=payload["ticket_channel_id"],
                        )
                        if ticket is not None and ticket.id == payload["ticket_channel_id"]:
                            ticket_delivery, ticket_message_id = await self._read_interview_receipt(
                                ticket, event_id, "ticket", started_at,
                            )
                except (discord.Forbidden, discord.NotFound, PermissionError):
                    pass
                except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError):
                    if _get(message, "attempts", default=0) < 3:
                        raise
                if ticket_delivery == "sent":
                    await self.services.outbox.save_application_interview_observation(
                        event_id, application_id, "ticket", ticket_delivery, ticket_message_id, lock_token=lock_token,
                    )
        await timeline.record_application_interview(
            guild_id=guild.id, event_id=event_id, occurred_at=started_at, actor_user_id=payload["actor_user_id"],
            subject_user_id=applicant_id, application_id=application_id, channel_id=payload["voice_channel_id"],
            dm_delivery=dm_delivery, ticket_delivery=ticket_delivery,
            dm_message_id=dm_message_id, ticket_message_id=ticket_message_id,
            complete_intent=True, lock_token=lock_token,
        )
        return ticket_message_id or dm_message_id or 0

    async def _finish_application_interview_call(
        self,
        interaction: discord.Interaction,
        application_id: str,
        message: str,
        *,
        delivery: Mapping[str, Any],
        applicant_id: int | None = None,
        attempt: tuple[str, datetime] | None = None,
    ) -> None:
        result = "success" if "sent" in (delivery["dm_delivery"], delivery["ticket_delivery"]) else "failure"
        if self.event_timeline is not None and applicant_id:
            if attempt and "uncertain" in (delivery["dm_delivery"], delivery["ticket_delivery"]):
                message = f"{message} Бот сверит доставку по истории Discord."
            else:
                try:
                    event_id, occurred_at = attempt or (uuid.uuid4().hex, discord.utils.utcnow())
                    receipt = {}
                    if attempt:
                        receipt.update(complete_intent=True, dm_message_id=delivery["dm_message_id"],
                                       ticket_message_id=delivery["ticket_message_id"])
                    await _persist_outbox_receipt(
                        self.event_timeline.record_application_interview,
                        guild_id=self.settings.guild_id, event_id=event_id, occurred_at=occurred_at,
                        actor_user_id=interaction.user.id, subject_user_id=applicant_id,
                        application_id=application_id, channel_id=delivery["voice_channel_id"],
                        dm_delivery=delivery["dm_delivery"], ticket_delivery=delivery["ticket_delivery"],
                        **receipt,
                    )
                except Exception:
                    LOG.exception("failed to save GOD interview receipt")
                    message = f"{message} Записать вызов в историю заявки пока не удалось."
        else:
            await self._append_action_audit(
                actor_user_id=interaction.user.id,
                action="application_interview_call",
                target_type="application",
                target_id=application_id,
                result=result,
                source="discord_select",
                detail=delivery,
            )
        await self._respond(interaction, message, ephemeral=True)

    async def _notify_application_candidate(
        self,
        application: object,
        *,
        status: str,
        event_id: str,
        public_reason: str | None = None,
    ) -> str | None:
        from .application_candidate_discord import candidate_notice, candidate_notice_nonce

        status = str(status or "").strip()
        immutable_event_id = str(event_id or "").strip()
        if (not immutable_event_id or status in {"in_review", "accepted_pending_role"}
                or _get(application, "closure_reason") == DISCORD_DEPARTURE_REASON):
            return
        applicant_id = int(
            _get(
                application,
                "user_id",
                "discord_user_id",
                "applicant_id",
                "applicant_user_id",
                default=0,
            )
            or 0
        )
        if applicant_id <= 0:
            return
        marker = f"{APPLICATION_CANDIDATE_EVENT_MARKER_PREFIX}{immutable_event_id}"
        guild = self.get_guild(int(self.settings.guild_id))
        application_id = str(_get(application, "application_id", "id", default="") or "")
        ticket = self._application_ticket_channel(guild, application_id) if guild is not None and application_id else None
        notice = candidate_notice(
            status, dashboard_url=self._site_url("/dashboard"), marker=marker, guild_id=int(self.settings.guild_id),
            entry_channel_id=APPLICATION_ENTRY_CHANNEL_ID, ticket_channel_id=int(ticket.id) if ticket is not None else None,
            roster_channel_id=getattr(self.settings, "family_roster_channel_id", None),
            public_base_url=self.settings.public_base_url, public_reason=public_reason,
        )
        if notice is None:
            return
        embed, view = notice
        user = None
        dm_channel = None
        try:
            user = self.get_user(applicant_id) or await self.fetch_user(applicant_id)
            if user is None or user.id != applicant_id:
                raise ConnectionError("Discord did not verify the application notice recipient")
            if getattr(user, "bot", False):
                return "recipient_unavailable"
            dm_channel = await user.create_dm()
            existing = await self._find_marker_message(
                dm_channel,
                marker,
                bot_authored=True,
                history_limit=None,
            )
            if existing is not None:
                return "delivered"
            if isinstance(self.services, CoreServicesAdapter):
                current = await self.services.applications.get(application_id)
                if (current is None or current.applicant_user_id != applicant_id
                        or current.version != _get(application, "version") or current.status != status
                        or current.redacted_at is not None or current.closure_reason == DISCORD_DEPARTURE_REASON):
                    return
            await dm_channel.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
                nonce=candidate_notice_nonce(marker),
            )
            return "delivered"
        except discord.Forbidden as exc:
            if exc.code in {50007, 50278}:
                return "blocked"
            raise ConnectionError("Discord could not verify application notice access") from exc
        except discord.NotFound as exc:
            if exc.code == 10013:
                return "recipient_unavailable"
            discard_missing_dm(user, dm_channel, exc)
            raise ConnectionError("Discord could not verify the application notice route") from exc

    def _application_acceptance_lock(self, application_id: str) -> asyncio.Lock:
        return self._application_acceptance_locks[hash(application_id) % len(self._application_acceptance_locks)]

    async def _require_application_decision_actor(
        self, guild: discord.Guild | None, actor_id: int, application_id: str | None = None,
    ) -> bool:
        unavailable = "Не удалось проверить права на решение заявки в Discord. Повторите попытку."
        if guild is None or guild.id != self.settings.guild_id or actor_id <= 0:
            raise _ApplicationDecisionAccessUnavailable(unavailable)
        try:
            async with asyncio.timeout(_APPLICATION_MEMBER_LOOKUP_SECONDS):
                actor = await guild.fetch_member(actor_id)
        except discord.NotFound as exc:
            if exc.code == 10007:
                raise _ApplicationDecisionAccessDenied("Участник, принявший решение, больше не состоит на сервере.") from exc
            raise
        except Exception as exc:
            if _transient_approval_failure(exc):
                raise _ApplicationDecisionAccessUnavailable(unavailable) from exc
            raise
        if actor.id != actor_id:
            raise _ApplicationDecisionAccessUnavailable(unavailable)
        roles = _role_ids(actor)
        if not can_decide_application(self.settings, actor_id, roles):
            raise _ApplicationDecisionAccessDenied("Участник больше не может принимать решения по заявкам.")
        leadership = can_review_restricted_return(self.settings, actor_id, roles)
        if application_id and isinstance(self.services, CoreServicesAdapter) and self.services.database is not None:
            try:
                await require_return_staff_action(
                    self.services.database, application_id, reviewer=True, leadership=leadership,
                    service=self.services.applications,
                )
            except ReturnReviewAccessDenied as exc:
                raise _ApplicationDecisionAccessDenied(str(exc)) from exc
        return leadership

    async def _accept_application(
        self, interaction: discord.Interaction, application_id: str, *, reason: str,
        source_message_id: int | None = None,
    ) -> object:
        if self.settings.shadow_mode:
            raise RuntimeError("accept is disabled while GOD_SHADOW_MODE is enabled")
        guild = interaction.guild
        if guild is None or guild.id != self.settings.guild_id:
            raise RuntimeError("application guild is invalid")
        async with self._application_acceptance_lock(application_id):
            if source_message_id is None:
                application = await self.services.get_application(application_id)
            else:
                application, _, _ = await self._application_review_source(interaction, application_id, source_message_id)
            if application is None:
                raise LookupError("application not found")
            current_status = str(_get(application, "status", default=""))
            if current_status == "accepted":
                return application
            if current_status in FINAL_STATUSES:
                raise InvalidApplicationTransition("application is already closed")
            if int(_get(application, "applicant_user_id", "user_id", default=0) or 0) == interaction.user.id:
                raise _ApplicationDecisionAccessDenied(SELF_REVIEW_DENIED)
            leadership = await self._require_application_decision_actor(guild, interaction.user.id, application_id)
            if current_status != "accepted_pending_role":
                version = _get(application, "version")
                if type(version) is not int or version < 1:
                    raise RuntimeError("application is missing its current version")
                application = await self.services.transition_application(
                    application_id,
                    "accepted_pending_role",
                    interaction.user.id,
                    reason=reason,
                    expected_version=version,
                    **({"allow_restricted_return_decision": leadership} if isinstance(self.services, CoreServicesAdapter) else {}),
                )
            return await self._grant_role_and_finalize_application(
                guild,
                application,
                application_id=application_id,
                actor_id=interaction.user.id,
                reason=reason,
                allow_role_review_completion=True,
            )

    async def _grant_role_and_finalize_application(
        self,
        guild: discord.Guild,
        application: object,
        *,
        application_id: str,
        actor_id: int,
        reason: str,
        allow_role_review_completion: bool = False,
    ) -> object:
        """Complete a pending approval while holding its acceptance lock."""
        if self.settings.shadow_mode:
            raise RuntimeError("role grant is disabled while GOD_SHADOW_MODE is enabled")
        if str(_get(application, "status", default="")) != "accepted_pending_role":
            raise InvalidApplicationTransition("application is no longer awaiting its family role")
        version = _get(application, "version")
        if type(version) is not int or version < 1:
            raise RuntimeError("pending acceptance is missing its application version")
        applicant_id = int(
            _get(
                application,
                "user_id",
                "discord_user_id",
                "applicant_id",
                "applicant_user_id",
                default=0,
            )
            or 0
        )
        if applicant_id <= 0:
            raise RuntimeError("application applicant is invalid")
        if applicant_id == actor_id:
            raise _ApplicationDecisionAccessDenied(SELF_REVIEW_DENIED)

        async def fetch_applicant() -> discord.Member:
            async with asyncio.timeout(_APPLICATION_MEMBER_LOOKUP_SECONDS):
                return await guild.fetch_member(applicant_id)

        member = await fetch_applicant()
        if member.id != applicant_id:
            raise MemberIdentityConflict("Не удалось подтвердить участника Discord для заявки.")
        role = guild.get_role(self.access.member_role_id)
        if role is None:
            raise RuntimeError("configured family role is missing")
        bot_member = guild.me
        if bot_member is None or bot_member.top_role.position <= role.position:
            raise RuntimeError("bot role must be above the family role")
        role_was_present = role in member.roles
        joined_at = _get(member, "joined_at")
        role_confirmed = role_was_present
        applications = self.services.applications if isinstance(self.services, CoreServicesAdapter) else None
        database = self.services.database if isinstance(self.services, CoreServicesAdapter) else None
        dispatch_marker: str | None = None

        return_permissions: dict[str, bool] = {}

        async def require_decision_actor() -> None:
            leadership = await self._require_application_decision_actor(guild, actor_id, application_id)
            if database is not None:
                current = await require_current_return_application(database, guild.id, applicant_id, application_id, joined_at)
                if current is not None:
                    return_permissions["allow_restricted_return_decision"] = leadership

        manual = None

        def validate_candidate(current: discord.Member) -> None:
            if manual is None:
                return
            restricted = site_role_ids(self.settings) | self.settings.majestic_removable_family_role_ids
            if (getattr(current, "bot", False) or getattr(current, "pending", False)
                    or (_role_ids(current) & restricted) - {role.id}):
                raise MemberIdentityConflict("Доступ кандидата изменился. Нужна повторная проверка.")

        async def check_manual_accounts() -> None:
            claim, detail = manual
            old_id = claim["old_user_id"]
            restricted = site_role_ids(self.settings) | self.settings.majestic_removable_family_role_ids
            validate_candidate(member)
            if (getattr(guild, "owner_id", None) in (old_id, applicant_id)
                    or {old_id, applicant_id} & self.settings.superadmin_user_ids
                    or self.settings.majestic_recovery_owner_id in (old_id, applicant_id)):
                raise MemberIdentityConflict("Доступ одного из аккаунтов изменился. Нужна повторная проверка.")
            try:
                async with asyncio.timeout(_APPLICATION_MEMBER_LOOKUP_SECONDS):
                    previous = await guild.fetch_member(old_id)
            except discord.NotFound as exc:
                if exc.code == 10007 and detail["old_joined"] is None:
                    return
                raise
            if (previous.id != old_id or not same_discord_visit(joined_key(previous.joined_at), detail["old_joined"])
                    or _role_ids(previous) & restricted or getattr(previous, "bot", False)
                    or getattr(previous, "pending", False)):
                raise MemberIdentityConflict("Проверьте прежний аккаунт Discord перед выдачей роли.")

        return_case = None
        if database is not None:
            return_case = await require_current_return_application(database, guild.id, applicant_id, application_id, joined_at)
            if return_case is not None:
                reservation = await database.fetchone(
                    """SELECT static_id,binding_revision FROM application_static_reservations
                       WHERE application_id=? AND application_version=? AND user_id=? AND guild_id=?""",
                    (application_id, version, applicant_id, guild.id),
                )
                if reservation is None:
                    raise MemberIdentityConflict("Не найдена актуальная привязка Static ID заявки.")
                async with database.read_transaction() as conn:
                    manual = await manual_review(conn, applications, application_id, version, reservation["static_id"],
                                                 reservation["binding_revision"], actor=actor_id)
                try:
                    if manual is None:
                        await require_roster_character(database, self.settings, reservation["static_id"])
                    else:
                        await check_manual_accounts()
                        await read_roster_evidence(database, self.settings, reservation["static_id"],
                                                   manual_application_at=manual[0]["created_at"])
                except (RosterLinkConflict, RosterLinkEvidenceUnavailable) as exc:
                    raise _DiscordRoleReadbackUnavailable(str(exc)) from exc

        async def prepare_family_dispatch() -> None:
            nonlocal dispatch_marker
            if manual is not None:
                await check_manual_accounts()
            await require_decision_actor()
            if applications is not None:
                dispatch_marker = await applications.mark_discord_role_dispatch(
                    application_id, applicant_user_id=applicant_id, expected_version=version, joined_at=joined_at,
                )

        if applications is not None:
            role_was_present = await applications.begin_discord_role_dispatch(
                application_id, applicant_user_id=applicant_id, expected_version=version,
                joined_at=joined_at, role_was_present=role_confirmed,
                allow_review_completion=allow_role_review_completion,
            )
            if role_was_present and not role_confirmed:
                raise MemberIdentityConflict("Роль кандидата сняли после начала выдачи. Нужна сверка в Discord.")

        rollback_role = None
        verified_role = role_confirmed
        membership_changed = "Кандидат повторно вошёл в Discord во время выдачи роли. Нужна сверка."

        async def release_unstarted_dispatch() -> None:
            if applications is None or dispatch_marker is None or rollback_role is not None:
                return
            try:
                async with asyncio.timeout(5):
                    await applications.release_unstarted_discord_role_dispatch(
                        application_id, applicant_user_id=applicant_id, expected_version=version,
                        joined_at=joined_at, marker=dispatch_marker,
                    )
            except (sqlite3.Error, TimeoutError):
                LOG.warning("Could not clear an unstarted GOD application role dispatch reservation")

        try:
            if not role_confirmed:
                role_reason = f"GOD application {application_id} accepted by {actor_id}"
                guest_policy = self.get_cog("GuestNicknameCog")
                if isinstance(guest_policy, GuestNicknameCog):
                    def mark_family_dispatch() -> None:
                        nonlocal rollback_role
                        rollback_role = role

                    try:
                        await guest_policy.grant_family_role(
                            member, role, reason=role_reason, expected_joined_at=joined_at,
                            before_role_change=require_decision_actor,
                            before_family_dispatch=prepare_family_dispatch,
                            on_family_dispatch=mark_family_dispatch,
                            **({"validate_candidate": validate_candidate} if manual is not None else {}),
                        )
                    except GuestNicknameMembershipChanged as exc:
                        raise MemberIdentityConflict(membership_changed) from exc
                    verified_role = rollback_role is None
                else:
                    member = await fetch_applicant()
                    if member.id != applicant_id or _get(member, "joined_at") != joined_at:
                        raise MemberIdentityConflict(membership_changed)
                    validate_candidate(member)
                    if role not in member.roles:
                        await prepare_family_dispatch()
                        member = await fetch_applicant()
                        if member.id != applicant_id or _get(member, "joined_at") != joined_at:
                            raise MemberIdentityConflict(membership_changed)
                        validate_candidate(member)
                    if role in member.roles:
                        verified_role = True
                    else:
                        rollback_role = role
                        await member.add_roles(role, reason=role_reason)
            if verified_role:
                await require_decision_actor()
            role_confirmed = False
            member = await fetch_applicant()
            if member.id != applicant_id or _get(member, "joined_at") != joined_at:
                raise MemberIdentityConflict(membership_changed)
            validate_candidate(member)
            if role not in member.roles:
                if applications is not None:
                    await applications.begin_discord_role_dispatch(
                        application_id, applicant_user_id=applicant_id, expected_version=version,
                        joined_at=joined_at, role_was_present=False,
                    )
                raise _DiscordRoleReadbackUnavailable("Discord did not confirm the family role")
            if return_case is not None:
                await require_decision_actor()
            role_confirmed = True
            if applications is not None:
                await applications.confirm_discord_role_readback(
                    application_id, applicant_user_id=applicant_id, expected_version=version, joined_at=joined_at,
                )
            receipt_state = "verified" if verified_role else "granted"
            role_grant_receipt = (
                f"discord-role-{receipt_state}:guild={guild.id}:member={member.id}:"
                f"role={role.id}:at={datetime.now(UTC).isoformat(timespec='seconds')}"
            )
            return await self.services.transition_application(
                application_id,
                "accepted",
                actor_id,
                reason=reason,
                role_grant_receipt=role_grant_receipt,
                expected_version=version,
                **return_permissions,
            )
        except asyncio.CancelledError:
            await release_unstarted_dispatch()
            raise
        except Exception as exc:
            if _transient_approval_failure(exc) or (manual is not None and isinstance(exc, MemberIdentityConflict)):
                await release_unstarted_dispatch()
            recovered = await self._recover_failed_application_approval(
                guild, application_id=application_id, member_id=applicant_id, joined_at=joined_at,
                rollback_role=rollback_role,
            )
            if recovered is not None:
                return recovered
            if isinstance(exc, ReturnReviewAccessDenied):
                raise _ApplicationDecisionAccessDenied(str(exc)) from exc
            if not role_confirmed:
                await self._append_action_audit(
                    actor_user_id=actor_id,
                    action="application_role_grant",
                    target_type="application",
                    target_id=application_id,
                    result="failure",
                    source="discord",
                    detail={"error_type": type(exc).__name__},
                )
            raise

    async def _recover_failed_application_approval(
        self, guild: discord.Guild, *, application_id: str, member_id: int,
        joined_at: datetime | None, rollback_role: discord.Role | None,
    ) -> object | None:
        """Recheck both systems when a Discord or DB response may have been lost."""
        try:
            stored = await self.services.get_application(application_id)
            stored_status = str(_get(stored, "status", default=""))
            if stored_status == "accepted":
                return stored
            if rollback_role is None or (stored_status != "in_review" and stored_status not in FINAL_STATUSES):
                return None
            async with asyncio.timeout(_APPLICATION_MEMBER_LOOKUP_SECONDS):
                member = await guild.fetch_member(member_id)
            if rollback_role not in member.roles or _get(member, "joined_at") != joined_at:
                return None
            current = await self.services.get_application(application_id)
            current_status = str(_get(current, "status", default=""))
            if current_status == "accepted":
                return current
            if current_status == stored_status and _get(current, "version") == _get(stored, "version"):
                await member.remove_roles(
                    rollback_role,
                    reason=f"Rollback failed GOD application acceptance {application_id}",
                )
        except Exception as exc:
            LOG.warning("GOD application approval recovery check failed: %s", type(exc).__name__)
        return None

    async def run_bootstrap(self, guild: discord.Guild, *, apply: bool) -> list[BootstrapPlanItem]:
        """Validate all configured panels before allowing any Discord writes."""
        if guild.id != self.settings.guild_id:
            raise PermissionError("unexpected guild for setup")
        if apply and self.diagnostic_only:
            raise RuntimeError("bootstrap apply is disabled while GOD_SHADOW_MODE is enabled")
        plan = plan_channel_bootstrap(guild)
        for index, item in enumerate(plan):
            if item.action != "reuse":
                continue
            channel = self._configured_system_channel(guild, item.target)
            try:
                if channel is None:
                    raise PermissionError("channel binding is unavailable")
                self._verify_panel_channel(guild, item.target, channel)
            except (PermissionError, RuntimeError):
                plan[index] = BootstrapPlanItem(item.target, "conflict", f"{item.detail} — проверьте права и ID")
        if apply and not any(item.action == "conflict" for item in plan):
            for item in plan:
                if item.action == "reuse" and not await self._ensure_system_panel(guild, item.target):
                    raise RuntimeError("panel destination changed during setup")
        return plan

    async def process_outbox_once(self, *, limit: int = 10, capture_only: bool = False) -> int:
        if self.diagnostic_only:
            return 0
        if not 1 <= limit <= 100:
            raise ValueError("outbox claim limit must be between 1 and 100")
        from .capture_replay_discord import ReplayFeedbackUnavailable
        from .capture_replays import CAPTURE_REPLAY_FEEDBACK_TOPIC
        from .support_discord import FeedbackRoleUnavailable
        from .capture_results import CAPTURE_RESULT_TOPIC
        from .capture_results_discord import CaptureResultsDestinationUnavailable, CaptureResultsUnavailable
        from .family_report_discord import FamilyReportDeliveryUnavailable
        from .gatherings import GATHERING_ANNOUNCEMENT_TOPIC
        from .gatherings_discord import GatheringAnnouncementUnavailable
        from .giveaways_discord import GIVEAWAY_TOPICS, GiveawayDeliveryUnavailable
        from .majestic_discord import MajesticJournalDeliveryUnavailable
        from .majestic_roster_links import ROSTER_LINK_TOPIC

        claim = self.services.claim_outbox
        if capture_only:
            if not isinstance(self.services, CoreServicesAdapter):
                return 0
            claim = self.services.claim_capture_outbox
        for processed in range(limit):
            messages = await claim(limit=1)
            if not messages:
                return processed
            message = messages[0]
            topic = _get(message, "topic")
            report_delivery = topic in {FAMILY_REPORT_TOPIC, FAMILY_REPORT_RESEND_TOPIC, FAMILY_REPORT_TODAY_TOPIC}
            budget = _OUTBOX_REPORT_DELIVERY_SECONDS if report_delivery else _OUTBOX_DELIVERY_SECONDS
            try:
                async with asyncio.timeout(budget):
                    await self._deliver_outbox(message)
            except _ApplicationTicketDeliveryInvalid:
                LOG.warning("GOD application ticket delivery cannot be applied", extra={"message_id": _get(message, "message_id")})
                if isinstance(self.services, CoreServicesAdapter):
                    await _persist_outbox_receipt(
                        self.services.outbox.mark_failed,
                        message.message_id, message.lock_token, APPLICATION_TICKET_DELIVERY_INVALID, max_attempts=1,
                    )
                else:
                    await _persist_outbox_receipt(self.services.mark_outbox_failed, message, APPLICATION_TICKET_DELIVERY_INVALID)
            except _ApplicationDecisionAccessDenied as exc:
                if isinstance(self.services, CoreServicesAdapter):
                    await _persist_outbox_receipt(
                        self.services.outbox.mark_application_approver_denied,
                        message.message_id, message.lock_token, guild_id=self.settings.guild_id,
                    )
                else:
                    await _persist_outbox_receipt(self.services.mark_outbox_failed, message, str(exc))
            except (ReplayFeedbackUnavailable, ApplicationRoleReviewRequired, CaptureResultsUnavailable) as exc:
                retryable = isinstance(exc, CaptureResultsDestinationUnavailable)
                if retryable:
                    LOG.warning("GOD capture result delivery deferred: %s", exc, extra={"message_id": message.message_id})
                if isinstance(self.services, CoreServicesAdapter):
                    await _persist_outbox_receipt(
                        self.services.outbox.mark_failed,
                        message.message_id, message.lock_token, str(exc), max_attempts=None if retryable else 1,
                    )
                else:
                    await _persist_outbox_receipt(self.services.mark_outbox_failed, message, str(exc))
            except Exception as exc:
                payload = _get(message, "payload")
                application_status = payload.get("status") if isinstance(payload, Mapping) else None
                application_reminder = (
                    topic == "staff.alert" and _get(message, "aggregate_type") == "application"
                    and isinstance(payload, Mapping) and payload.get("reason") == "application_unclaimed_12h"
                    and payload.get("application_id") and payload["application_id"] == _get(message, "aggregate_id")
                )
                if (topic in {GATHERING_ANNOUNCEMENT_TOPIC, GATHERING_REMINDER_TOPIC, OVERLAY_TAG_TOPIC,
                              *GATHERING_CAPTURE_TOPICS}
                        and isinstance(self.services, CoreServicesAdapter)
                        and isinstance(exc, (GatheringAnnouncementUnavailable, discord.Forbidden))):
                    LOG.warning("GOD gathering announcement cannot be applied",
                                extra={"message_id": message.message_id})
                    await _persist_outbox_receipt(
                        self.services.outbox.mark_failed,
                        message.message_id, message.lock_token, _safe_error(exc), max_attempts=1,
                    )
                elif (
                    isinstance(self.services, CoreServicesAdapter)
                    and topic == "application.status_changed"
                    and isinstance(application_status, str)
                    and application_status in ACTIVE_STATUSES | FINAL_STATUSES
                    and (isinstance(exc, _DiscordGuildDeliveryUnavailable) or _transient_approval_failure(exc))
                ):
                    LOG.warning("GOD application status delivery deferred: %s", type(exc).__name__,
                                extra={"message_id": message.message_id})
                    # The verified collector normally refreshes its roster every 75 seconds.
                    # Retain this claim's identity and the ordinary backoff for Discord errors.
                    awaiting_snapshot = (
                        application_status == "accepted_pending_role"
                        and isinstance(exc, _DiscordRoleReadbackUnavailable)
                        and isinstance(exc.__cause__, RosterSnapshotPending)
                    )
                    await _persist_outbox_receipt(
                        self.services.outbox.mark_failed,
                        message.message_id, message.lock_token, _safe_error(exc), max_attempts=None,
                        **({"max_retry_delay_seconds": 75} if awaiting_snapshot else {}),
                    )
                elif (
                    isinstance(self.services, CoreServicesAdapter)
                    and topic == SUPPORT_FEEDBACK_ROLE_TOPIC
                    and (
                        isinstance(exc, (FeedbackRoleUnavailable, _DiscordGuildDeliveryUnavailable, discord.HTTPException,
                                         sqlite3.OperationalError)) or _transient_approval_failure(exc)
                    )
                ):
                    error = str(exc) if isinstance(exc, FeedbackRoleUnavailable) else type(exc).__name__
                    LOG.warning("GOD feedback role delivery deferred (%s)", error,
                                extra={"message_id": message.message_id})
                    await _persist_outbox_receipt(
                        self.services.outbox.mark_failed,
                        message.message_id, message.lock_token, error, max_attempts=None,
                    )
                elif (
                    isinstance(self.services, CoreServicesAdapter)
                    and (application_reminder or report_delivery
                         or topic == "application.submitted" and isinstance(exc, _ApplicationCandidateNoticeUnavailable)
                         or topic in {
                        SUPPORT_NOTICE_TOPIC, MAJESTIC_EVENT_TOPIC, MAJESTIC_DEPARTURE_NOTICE_TOPIC,
                        MANUAL_ROLE_GRANT_TOPIC,
                        APPLICATION_INTERVIEW_RECOVERY_TOPIC, GATHERING_ANNOUNCEMENT_TOPIC, GATHERING_REMINDER_TOPIC,
                        *GATHERING_CAPTURE_TOPICS, CAPTURE_RESULT_TOPIC,
                        "news.published", "news.unpublished", "shop.order.created", "shop.order",
                    })
                    and (
                        isinstance(exc, (_DiscordGuildDeliveryUnavailable, MajesticJournalDeliveryUnavailable))
                        or (report_delivery and isinstance(exc, FamilyReportDeliveryUnavailable))
                        or _transient_approval_failure(exc)
                    )
                ):
                    error = type(exc).__name__
                    LOG.warning("GOD notification delivery deferred: %s", error,
                                extra={"topic": topic, "message_id": message.message_id})
                    await _persist_outbox_receipt(
                        self.services.outbox.mark_failed,
                        message.message_id, message.lock_token, error, max_attempts=None,
                    )
                elif (
                    topic in GIVEAWAY_TOPICS and isinstance(self.services, CoreServicesAdapter)
                    and (isinstance(exc, (GiveawayDeliveryUnavailable, _DiscordGuildDeliveryUnavailable,
                                          discord.Forbidden, discord.NotFound, sqlite3.OperationalError))
                         or _transient_approval_failure(exc))
                ):
                    error = type(exc).__name__
                    LOG.warning("GOD giveaway delivery deferred: %s", error, extra={"message_id": message.message_id})
                    await _persist_outbox_receipt(
                        self.services.outbox.mark_failed, message.message_id, message.lock_token, error,
                        max_attempts=None,
                    )
                elif topic == "application.redacted":
                    error = type(exc).__name__
                    LOG.warning("GOD application redaction deferred: %s", error,
                                extra={"message_id": _get(message, "message_id")})
                    if isinstance(self.services, CoreServicesAdapter) and (
                        isinstance(exc, (PermissionError, discord.Forbidden)) or _transient_approval_failure(exc)
                    ):
                        await _persist_outbox_receipt(
                            self.services.outbox.mark_failed,
                            message.message_id, message.lock_token, error, max_attempts=None,
                        )
                    else:
                        await _persist_outbox_receipt(self.services.mark_outbox_failed, message, error)
                elif topic == ROSTER_LINK_TOPIC and isinstance(self.services, CoreServicesAdapter):
                    LOG.warning("GOD roster link delivery deferred", extra={"message_id": _get(message, "message_id")})
                    await _persist_outbox_receipt(
                        self.services.outbox.mark_failed,
                        message.message_id, message.lock_token, type(exc).__name__, max_attempts=None,
                    )
                elif topic in {CAPTURE_REPLAY_FEEDBACK_TOPIC, CAPTURE_REPLAY_NOTICE_TOPIC}:
                    LOG.warning("GOD replay delivery deferred", extra={"message_id": _get(message, "message_id")})
                    await _persist_outbox_receipt(self.services.mark_outbox_failed, message, type(exc).__name__)
                elif topic == APPLICATION_INTERVIEW_REQUEST_TOPIC:
                    LOG.warning("GOD web interview delivery deferred (%s)", type(exc).__name__,
                                extra={"message_id": _get(message, "message_id")})
                    await _persist_outbox_receipt(self.services.mark_outbox_failed, message, type(exc).__name__)
                elif topic in {"application.submitted", "application.review_card"}:
                    error = type(exc).__name__
                    LOG.warning("GOD application ticket delivery deferred: %s", error,
                                extra={"message_id": _get(message, "message_id")})
                    await _persist_outbox_receipt(self.services.mark_outbox_failed, message, error)
                else:
                    LOG.exception("outbox delivery failed", extra={"message_id": _get(message, "message_id")})
                    await _persist_outbox_receipt(self.services.mark_outbox_failed, message, _safe_error(exc))
            else:
                await _persist_outbox_receipt(self.services.mark_outbox_sent, message)
        return limit

    async def _deliver_staff_alert(
        self, guild: discord.Guild, message: object, payload: Mapping[str, Any],
    ) -> int:
        kind = str(_get(message, "aggregate_type", default=""))
        reason = str(payload.get("reason") or "")
        if kind == "raffle_draw_blocked":
            return 0
        if kind != "application" or reason != "application_unclaimed_12h":
            raise ValueError("unsupported staff alert")
        application_id = str(_get(message, "aggregate_id", default=""))
        if not application_id or payload.get("application_id") != application_id:
            raise ValueError("invalid application reminder")
        if getattr(guild, "unavailable", False):
            raise _DiscordGuildDeliveryUnavailable("configured guild is unavailable")
        application = await self.services.get_application(application_id)
        if not _application_ticket_delivery_open(application) or _get(application, "status") != "new":
            return 0
        channel = self._verified_application_log_channel(guild)
        if channel is None:
            raise RuntimeError("private staff alert channel is unavailable")
        message_id = str(_get(message, "message_id", default=""))
        if not message_id:
            raise ValueError("staff alert delivery requires a message id")
        marker = f"{OUTBOX_MARKER_PREFIX}{message_id}"
        existing = await self._find_outbox_message(channel, marker)
        if existing is not None:
            return int(existing.id)
        try:
            refreshed = await guild.fetch_channel(channel.id)
        except discord.NotFound as error:
            if error.code == 10003:  # Unknown Channel confirms the configured destination is gone.
                raise
            raise _DiscordGuildDeliveryUnavailable("Discord could not verify the application reminder destination") from error
        if refreshed is None:
            raise _DiscordGuildDeliveryUnavailable("Discord did not return the application reminder destination")
        send_channel = self._verified_application_log_channel(guild, fetched_channel=refreshed)
        if send_channel is None or send_channel.id != channel.id:
            raise _DiscordGuildDeliveryUnavailable("application reminder destination changed during history lookup")
        application = await self.services.get_application(application_id)
        if not _application_ticket_delivery_open(application) or _get(application, "status") != "new":
            return 0
        ticket = self._application_ticket_channel(guild, application_id)
        embed = staff_alert_embed(
            reason, applicant_id=_get(application, "applicant_user_id"),
            submitted_at=_get(application, "submitted_at") or payload.get("submitted_at"),
            ticket_channel_id=getattr(ticket, "id", None),
        )
        embed.url = f"{self._site_url('/staff/applications')}#{audit_delivery_fragment(marker)}"
        sent = await send_channel.send(
            embed=embed, allowed_mentions=discord.AllowedMentions.none(),
            nonce="alert-" + hashlib.sha256(marker.encode()).hexdigest()[:19],
        )
        return int(sent.id)

    async def _redact_application_ticket(
        self, guild: discord.Guild, application_id: str, applicant_id: int,
    ) -> int:
        if self.user is None or applicant_id <= 0:
            raise RuntimeError("Discord application redaction identity is unavailable")
        tickets = await self._fetch_application_ticket_matches(guild, None, application_id)
        if not tickets:
            return 0
        if len(tickets) != 1:
            raise PermissionError("Discord application redaction ticket is ambiguous")

        marker = f"{APPLICATION_MARKER_PREFIX}{application_id}"
        try:
            channel = await guild.fetch_channel(tickets[0].id)
        except discord.NotFound as exc:
            if exc.code != 10003:  # Unknown Channel
                raise
            return 0
        if (
            channel.type is not discord.ChannelType.text
            or channel.category_id != self.settings.applications_category_id
            or channel.topic != f"{marker};APPLICANT_ID={applicant_id}"
        ):
            raise PermissionError("Discord application redaction ticket has no verified binding")

        # Removing data from our own bound cards is safe even if the channel's
        # permissions have drifted since the data was posted.
        embed = discord.Embed(
            title=f"Заявка GOD • {application_id}",
            description="Личные данные удалены по решению состава.",
            colour=discord.Colour.dark_grey(),
        )
        embed.set_footer(text=marker)
        redacted_embed = embed.to_dict()
        redacted_id = 0
        async for card in channel.history(limit=None):
            if card.author.id != self.user.id or not any(
                marker in str(item.footer.text or "").splitlines() for item in card.embeds
            ):
                continue
            if (
                len(card.embeds) == 1 and card.embeds[0].to_dict() == redacted_embed
                and not card.content and not card.attachments and not card.components
            ):
                redacted_id = int(card.id)
                continue
            try:
                await card.edit(
                    content=None, embed=embed, view=None, attachments=[],
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.NotFound as exc:
                if exc.code != 10008:  # Unknown Message
                    raise
                continue
            redacted_id = int(card.id)
        return redacted_id

    async def _deliver_application_status(
        self, guild: discord.Guild, message: object, payload: Mapping[str, Any],
    ) -> int:
        aggregate_id = str(_get(message, "aggregate_id", default="") or "")
        application_id = str(payload.get("application_id") or aggregate_id)
        if not application_id or (aggregate_id and application_id != aggregate_id):
            raise ValueError("Discord application status job has no verified binding")
        event_status = str(payload.get("status") or "")
        if payload.get("delivery_action") == NOTICE_RETRY_ACTION:
            await self._retry_application_candidate_notice(guild, message, payload, application_id)
            return 0
        if event_status == "accepted_pending_role":
            async with self._application_acceptance_lock(application_id):
                application = await self.services.get_application(application_id)
                if application is None:
                    raise RuntimeError(f"application not found: {application_id}")
                if str(_get(application, "status", default="")) != event_status:
                    return 0
                version = _get(application, "version")
                if _get(message, "dedupe_key") != f"application:{application_id}:v{version}":
                    return 0
                actor_id = int(payload.get("actor_user_id") or 0)
                if actor_id <= 0:
                    raise RuntimeError("pending acceptance is missing actor_user_id")
                await self._require_application_decision_actor(guild, actor_id, application_id)
                await self._grant_role_and_finalize_application(
                    guild, application, application_id=application_id, actor_id=actor_id,
                    reason=str(payload.get("public_reason") or ""),
                )
            # The committed acceptance produces its own status delivery with the exact new version.
            return 0

        message_id = str(_get(message, "message_id", default=""))
        dedupe_key = str(_get(message, "dedupe_key", default="") or "")
        version_prefix = f"application:{application_id}:v"
        core_services = isinstance(self.services, CoreServicesAdapter)

        async def current_record(*, required: bool = True, include_personal: bool = False) -> object | None:
            if core_services:
                application = await self.services.applications.get(application_id, include_personal=include_personal)
            else:
                application = await self.services.get_application(application_id)
            if application is None:
                if required:
                    raise RuntimeError(f"application not found: {application_id}")
                return None
            if str(_get(application, "status", default="")) != event_status or _get(application, "redacted_at") is not None:
                return None
            if dedupe_key.startswith(version_prefix) and dedupe_key != f"{version_prefix}{_get(application, 'version')}":
                return None
            if (_get(application, "closure_reason") == DISCORD_DEPARTURE_REASON
                    and payload.get("reason_code") != DISCORD_DEPARTURE_REASON_CODE):
                return None
            return application

        committed_decision = event_status in NOTICE_DECISIONS
        notice_error: Exception | None = None
        if committed_decision:
            if guild.id != self.settings.guild_id:
                raise PermissionError("application decision guild is invalid")
            application = await current_record()
            if application is None:
                return 0
            # Final decision notices have their own destination. Keep time for the
            # staff card and let the original outbox marker reconcile either route.
            try:
                async with asyncio.timeout(30):
                    notice_details: dict[str, str] = {}
                    if (event_status == "rejected"
                            and payload.get("applicant_user_id") == _get(application, "applicant_user_id")
                            and dedupe_key == f"{version_prefix}{_get(application, 'version')}"):
                        reason = payload.get("public_reason")
                        if isinstance(reason, str):
                            notice_details["public_reason"] = reason
                    await self._deliver_application_decision_notice(
                        guild.id, application, application_id=application_id, status=event_status,
                        event_id=message_id, details=notice_details,
                    )
            except Exception as exc:
                notice_error = exc

        delivered_card_id = 0
        try:
            async with self._application_ticket_delivery_lock:
                application = await current_record()
                if application is None:
                    return 0
                terminal = event_status in FINAL_STATUSES
                left_guild = _get(application, "closure_reason") == DISCORD_DEPARTURE_REASON
                channel = await self._verified_application_ticket(guild, application, detect_moved_ticket=committed_decision)
                if channel is not None:
                    card = await self._find_application_review_message(channel, application_id)
                    embed = None
                    card_application = application
                    if card is not None or not terminal:
                        if core_services:
                            card_application = await current_record(required=False, include_personal=True)
                            if card_application is None or _get(card_application, "version") != _get(application, "version"):
                                return 0
                        embed = await self._application_review_card(card_application)
                    channel = await self._verified_application_ticket(
                        guild, application, expected_channel_id=channel.id, detect_moved_ticket=committed_decision,
                    )
                    if channel is None:
                        raise _DiscordGuildDeliveryUnavailable("application status ticket is no longer available")
                    refreshed = await current_record(required=False)
                    if refreshed is None or _get(refreshed, "version") != _get(application, "version"):
                        return 0
                    application = refreshed
                    if embed is not None:
                        delivered_card_id = await self._deliver_application_status_card(
                            channel, card_application, embed=embed, card=card, terminal=terminal, message_id=message_id,
                        )
                    if left_guild and channel.name.startswith("заявка-"):
                        closed_name = channel.name.replace("заявка-", "закрыта-", 1)[:100]
                        try:
                            await channel.edit(name=closed_name, reason=DISCORD_DEPARTURE_REASON)
                        except discord.Forbidden:
                            LOG.warning("GOD cannot rename the closed application ticket")
                        else:
                            if core_services and self.services.database is not None:
                                await record_application_delivery_step(
                                    self.services.database, guild.id, application_id, _get(application, "version"),
                                    "channel", "archived",
                                )
        except (PermissionError, discord.Forbidden, discord.NotFound) as exc:
            if not committed_decision:
                raise
            raise _DiscordGuildDeliveryUnavailable("application decision ticket is not currently accessible") from exc
        if notice_error is not None:
            raise notice_error
        if payload.get("return_reviewer_id") and core_services:
            await self._notify_return_reviewer(guild, application, payload["return_reviewer_id"], message_id)
        elif not committed_decision:
            if event_status in FINAL_STATUSES:
                await self._deliver_application_decision_notice(
                    guild.id, application, application_id=application_id, status=event_status,
                    event_id=message_id, details={},
                )
            else:
                reason = payload.get("public_reason") if event_status == "needs_info" else None
                await self._notify_application_candidate(
                    application, status=event_status, event_id=message_id,
                    **({"public_reason": reason} if isinstance(reason, str) else {}),
                )
        return delivered_card_id

    async def _notify_return_reviewer(
        self, guild: discord.Guild, application: object, reviewer_id: int, event_id: str,
    ) -> None:
        from .application_candidate_discord import candidate_notice_nonce

        application_id = _get(application, "application_id")
        if not event_id or reviewer_id != _get(application, "reviewer_user_id"):
            return
        account = None
        dm = None
        try:
            await self._require_application_decision_actor(guild, reviewer_id, application_id)
            account = self.get_user(reviewer_id) or await self.fetch_user(reviewer_id)
            if account.id != reviewer_id or account.bot:
                return
            dm = await account.create_dm()
            if not self._interview_dm_matches(dm, reviewer_id):
                raise ConnectionError("Discord did not verify the return review message destination")
            marker = f"god:return-assignment:{event_id}"
            if await self._find_marker_message(dm, marker, bot_authored=True, history_limit=100) is not None:
                return
            current = await self.services.get_application(application_id)
            if (_get(current, "version") != _get(application, "version")
                    or _get(current, "reviewer_user_id") != reviewer_id
                    or _get(current, "redacted_at") is not None):
                return
            embed = discord.Embed(
                title="Заявка на возвращение назначена вам",
                description=f"[Открыть заявку в управлении GOD]({self._site_url(f'/staff/applications?application={application_id}')})",
            )
            embed.set_footer(text=marker)
            await dm.send(embed=embed, nonce=candidate_notice_nonce(marker), allowed_mentions=discord.AllowedMentions.none())
        except _ApplicationDecisionAccessDenied:
            return
        except discord.Forbidden as exc:
            if exc.code not in {50007, 50278}:
                raise
        except discord.NotFound as exc:
            discard_missing_dm(account, dm, exc)
            if exc.code != 10013:
                raise

    async def _deliver_application_decision_notice(
        self, guild_id: int, application: object, *, application_id: str, status: str, event_id: str,
        details: Mapping[str, str], retry_blocked: bool = False,
    ) -> None:
        database = self.services.database if isinstance(self.services, CoreServicesAdapter) else None
        version = _get(application, "version")
        if database is not None and type(version) is int:
            recorded = await application_delivery_step(database, guild_id, application_id, version, "candidate")
            if recorded is not None and not (retry_blocked and recorded["status"] == "blocked"):
                return
        result = await self._notify_application_candidate(application, status=status, event_id=event_id, **details)
        if database is not None and type(version) is int and isinstance(result, str) and result in NOTICE_RECEIPT_STATES:
            await record_application_delivery_step(database, guild_id, application_id, version, "candidate", result)

    async def _retry_application_candidate_notice(
        self, guild: discord.Guild, message: object, payload: Mapping[str, Any], application_id: str,
    ) -> None:
        version = payload.get("version")
        status = payload.get("status")
        if (guild.id != self.settings.guild_id or not isinstance(self.services, CoreServicesAdapter)
                or self.services.database is None or type(version) is not int
                or not isinstance(status, str) or status not in NOTICE_DECISIONS
                or _get(message, "dedupe_key") != notice_retry_key(application_id, version)):
            raise ValueError("Invalid application notice retry")
        database = self.services.database
        original = await original_application_notice(database, application_id, version)
        if (original is None or original["status"] not in {"sent", "dead"}
                or original["message_id"] != payload.get("original_message_id")):
            return
        recorded = await application_delivery_step(database, guild.id, application_id, version, "candidate")
        if recorded is None or recorded["status"] != "blocked":
            return
        application = await self.services.applications.get(application_id)
        if (application is None or application.version != version or application.status != status
                or application.redacted_at is not None or application.closure_reason):
            return
        await self._deliver_application_decision_notice(
            guild.id, application, application_id=application_id, status=status, event_id=original["message_id"],
            details=candidate_notice_details(json.loads(original["payload_json"])), retry_blocked=True,
        )

    async def _deliver_application_status_card(
        self, channel: discord.TextChannel, application: object, *,
        embed: discord.Embed, card: discord.Message | None, terminal: bool, message_id: str,
    ) -> int:
        mentions = discord.AllowedMentions.none()
        if card is not None:
            await card.edit(embed=embed, view=None if terminal else self.review_view, allowed_mentions=mentions)
            return int(card.id)
        footer = str(embed.footer.text or "").strip()
        embed.set_footer(text=f"{footer}\n{OUTBOX_MARKER_PREFIX}{message_id}".strip())
        application_id = str(_get(application, "application_id", "id", default="")).strip()
        if not application_id:
            raise ValueError("application card identity is invalid")
        kwargs: dict[str, Any] = {
            "embed": embed,
            "view": self.review_view,
            "allowed_mentions": mentions,
            "nonce": _application_review_nonce(application_id),
        }
        attachment = self._application_file(application)
        if attachment is not None:
            kwargs["file"] = attachment
        try:
            sent = await channel.send(**kwargs)
        finally:
            if attachment is not None:
                attachment.close()
        if not any(previous.footer.text == embed.footer.text for previous in sent.embeds):
            if (parse_application_id(sent) != application_id
                    or sent.author.id != getattr(self.user, "id", None)
                    or getattr(sent, "webhook_id", None) is not None):
                raise RuntimeError("Discord returned a different application card")
            # Discord may return the card created by the original submission.
            # Bring that card up to date without mentioning recruiters again.
            await sent.edit(embed=embed, view=self.review_view, allowed_mentions=mentions)
        return int(sent.id)

    async def _deliver_application_ticket(
        self, guild: discord.Guild, message: object, payload: Mapping[str, Any], *, submission: bool,
    ) -> int:
        application_id = str(_get(message, "aggregate_id", default=""))
        if not application_id or payload.get("application_id", application_id) != application_id:
            raise _ApplicationTicketDeliveryInvalid("application delivery identity does not match")
        core_services = isinstance(self.services, CoreServicesAdapter)
        applicant_id = payload.get("applicant_user_id")
        if core_services and submission:
            if (payload.keys() != {"application_id", "applicant_user_id", "status"}
                    or type(applicant_id) is not int or applicant_id <= 0 or payload.get("status") != "new"
                    or _get(message, "aggregate_type") != "application"
                    or _get(message, "dedupe_key") != f"application:{application_id}:submitted"):
                raise _ApplicationTicketDeliveryInvalid("application submission has no exact delivery binding")

        async with self._application_ticket_delivery_lock:
            application = await self.services.get_application(application_id)
            if application is None:
                raise _ApplicationTicketDeliveryInvalid("application delivery has no committed record")
            if core_services and submission and _get(application, "applicant_user_id") != applicant_id:
                raise _ApplicationTicketDeliveryInvalid("application delivery applicant does not match")
            if not _application_ticket_delivery_open(application):
                return 0
            try:
                ticket = await self._ensure_application_ticket(guild, application)
                card = await self._publish_application_ticket_card(guild, ticket, application)
            except InvalidApplicationTransition:
                current = await self.services.get_application(application_id)
                if not _application_ticket_delivery_open(current):
                    return 0
                raise

        if submission and payload.get("status") == "new":
            current = (await self.services.applications.get(application_id) if core_services
                       else await self.services.get_application(application_id))
            if _application_ticket_delivery_open(current) and _get(current, "status") == "new":
                try:
                    await self._notify_application_candidate(
                        current, status="new", event_id=str(_get(message, "message_id", default="")),
                    )
                except Exception as exc:
                    if not _transient_approval_failure(exc):
                        raise
                    raise _ApplicationCandidateNoticeUnavailable("GOD candidate acknowledgement needs retry") from exc
        return int(card.id)

    async def _deliver_outbox(self, message: object) -> int:
        if self.diagnostic_only:
            raise RuntimeError("outbox delivery is disabled in GOD read-only diagnostic mode")
        from .gatherings import GATHERING_ANNOUNCEMENT_TOPIC
        from .capture_results import CAPTURE_RESULT_TOPIC
        from .giveaways_discord import GIVEAWAY_TOPICS, GiveawayDiscord

        topic = str(_get(message, "topic", default=""))
        # Acknowledge queued digests without contacting the retired Discord channel.
        if topic in {"activity.daily_digest", "activity.settled"}:
            return 0
        guild = self.get_guild(int(self.settings.guild_id))
        if guild is None or (topic in {SUPPORT_NOTICE_TOPIC, SUPPORT_FEEDBACK_ROLE_TOPIC, MAJESTIC_EVENT_TOPIC, "application.status_changed",
                                       MAJESTIC_DEPARTURE_NOTICE_TOPIC, APPLICATION_INTERVIEW_RECOVERY_TOPIC,
                                       CAPTURE_REPLAY_NOTICE_TOPIC, MANUAL_ROLE_GRANT_TOPIC,
                                       APPLICATION_INTERVIEW_REQUEST_TOPIC,
                                       OVERLAY_TAG_TOPIC, GATHERING_ANNOUNCEMENT_TOPIC, GATHERING_REMINDER_TOPIC,
                                       *GATHERING_CAPTURE_TOPICS,
                                       CAPTURE_RESULT_TOPIC, "news.published", "news.unpublished",
                                       "shop.order.created", "shop.order"}
                             and getattr(guild, "unavailable", False)):
            raise _DiscordGuildDeliveryUnavailable("configured guild is unavailable")
        payload = _get(message, "payload", default={})
        if not isinstance(payload, Mapping):
            if topic in {"application.submitted", "application.review_card"}:
                raise _ApplicationTicketDeliveryInvalid("application delivery payload is invalid")
            raise ValueError("outbox payload must be an object")
        if topic in GIVEAWAY_TOPICS:
            giveaways = self.get_cog("GiveawayDiscord")
            if not isinstance(giveaways, GiveawayDiscord):
                raise _DiscordGuildDeliveryUnavailable("giveaway delivery is not configured")
            return await giveaways.deliver(guild, message)
        from .capture_replays import CAPTURE_REPLAY_FEEDBACK_TOPIC
        from .majestic_roster_links import ROSTER_LINK_TOPIC

        if topic == OVERLAY_TAG_TOPIC:
            from .gatherings_discord import GatheringAnnouncementUnavailable

            raise GatheringAnnouncementUnavailable("overlay tags require an existing gathering")
        if topic == APPLICATION_INTERVIEW_RECOVERY_TOPIC:
            return await self._recover_application_interview(guild, message, payload)
        if topic == APPLICATION_INTERVIEW_REQUEST_TOPIC:
            from .application_interview_worker import deliver_web_interview

            return await deliver_web_interview(self, guild, message)
        if topic in {GATHERING_ANNOUNCEMENT_TOPIC, GATHERING_REMINDER_TOPIC, *GATHERING_CAPTURE_TOPICS}:
            from .gatherings_discord import GatheringDiscord

            gatherings = self.get_cog("GatheringDiscord")
            if not isinstance(gatherings, GatheringDiscord):
                raise RuntimeError("gathering announcement delivery is not configured")
            async with asyncio.timeout(35):
                if topic == GATHERING_REMINDER_TOPIC:
                    return await gatherings.deliver_reminder(guild, message)
                if topic == GATHERING_CAPTURE_PING_TOPIC:
                    return await gatherings.deliver_capture_ping(guild, message)
                return await gatherings.deliver(guild, message)
        if topic in {CAPTURE_REPLAY_FEEDBACK_TOPIC, CAPTURE_REPLAY_NOTICE_TOPIC}:
            from .capture_replay_discord import CaptureReplayDiscord

            replays = self.get_cog("CaptureReplayDiscord")
            if not isinstance(replays, CaptureReplayDiscord):
                raise RuntimeError("capture replay delivery is not configured")
            async with asyncio.timeout(45):
                if topic == CAPTURE_REPLAY_NOTICE_TOPIC:
                    return await replays.notices.deliver(guild, message)
                return await replays.deliver_feedback(
                    guild, payload, replay_id=str(_get(message, "aggregate_id", default="")),
                    attempts=int(_get(message, "attempts", default=0)),
                )
        if topic == CAPTURE_RESULT_TOPIC:
            from .capture_results_discord import CaptureResultsDiscord

            results = self.get_cog("CaptureResultsDiscord")
            if not isinstance(results, CaptureResultsDiscord):
                raise _DiscordGuildDeliveryUnavailable("capture result delivery is not configured")
            async with asyncio.timeout(35):
                return await results.deliver(guild, message)
        if topic in {FAMILY_REPORT_TOPIC, FAMILY_REPORT_RESEND_TOPIC, FAMILY_REPORT_TODAY_TOPIC}:
            from .family_report_discord import FamilyReportCog

            reports = self.get_cog("FamilyReportCog")
            if not isinstance(reports, FamilyReportCog):
                raise _DiscordGuildDeliveryUnavailable("Family report delivery is not configured")
            return await reports.deliver_manual_report(guild, payload)
        if topic == MAJESTIC_EVENT_TOPIC:
            from .majestic_discord import MajesticFamilyLog

            majestic_log = self.get_cog("MajesticFamilyLog")
            if not isinstance(majestic_log, MajesticFamilyLog):
                raise RuntimeError("Majestic journal destination is not configured")
            return await majestic_log.deliver_queued(
                guild, payload, message_id=str(_get(message, "message_id", default="")),
                attempts=int(_get(message, "attempts", default=0)),
            )
        if topic == MAJESTIC_PRESENCE_TOPIC:
            from .majestic_presence import MajesticPresenceCog

            presence = self.get_cog("MajesticPresenceCog")
            if not isinstance(presence, MajesticPresenceCog):
                raise RuntimeError("Majestic presence delivery is not configured")
            return await presence.deliver_queued(
                guild, payload, message_id=str(_get(message, "message_id", default="")),
                attempts=int(_get(message, "attempts", default=0)),
            )
        if topic == MAJESTIC_DEPARTURE_TOPIC:
            from .majestic_departure import MajesticFamilyDeparture

            departure = self.get_cog("MajesticFamilyDeparture")
            if not isinstance(departure, MajesticFamilyDeparture):
                raise RuntimeError("Majestic family departure worker is not configured")
            return await departure.deliver_queued(guild, payload, attempts=int(_get(message, "attempts", default=0)))
        if topic == MANUAL_ROLE_GRANT_TOPIC:
            from .manual_role_grant_discord import ManualRoleGrantNotices

            role_notices = self.get_cog("ManualRoleGrantNotices")
            if not isinstance(role_notices, ManualRoleGrantNotices):
                raise _DiscordGuildDeliveryUnavailable("Manual role grant notifications are unavailable")
            return await role_notices.deliver(guild, message)
        if topic == MAJESTIC_DEPARTURE_NOTICE_TOPIC:
            from .majestic_departure_review_discord import DepartureReviewDiscord

            review = self.get_cog("DepartureReviewDiscord")
            if not isinstance(review, DepartureReviewDiscord):
                raise _DiscordGuildDeliveryUnavailable("Majestic departure notifications are unavailable")
            return await review.deliver(guild, message)
        if topic == ROSTER_LINK_TOPIC:
            from .majestic_roster_link_discord import MajesticRosterLinkCog

            roster_link = self.get_cog("MajesticRosterLinkCog")
            if not isinstance(roster_link, MajesticRosterLinkCog):
                raise RuntimeError("Majestic roster link worker is not configured")
            return await roster_link.deliver_queued(guild, payload, attempts=int(_get(message, "attempts", default=0)))
        if topic == COMMUNITY_LOG_TOPIC:
            logger = self.get_cog("CommunityLog")
            if not isinstance(logger, CommunityLog):
                raise RuntimeError("community log destination is not configured")
            return await logger.deliver_queued(
                guild, payload, message_id=str(_get(message, "message_id", default="")),
                attempts=int(_get(message, "attempts", default=0)),
            )
        if topic == SUPPORT_NOTICE_TOPIC:
            from .support_discord import deliver_support_notice

            return await deliver_support_notice(
                self, guild, payload, ticket_id=str(_get(message, "aggregate_id", default="")),
                message_id=str(_get(message, "message_id", default="")),
                attempts=int(_get(message, "attempts", default=0)),
            )
        if topic == SUPPORT_FEEDBACK_ROLE_TOPIC:
            from .support_discord import deliver_feedback_role

            async with asyncio.timeout(25):
                return await deliver_feedback_role(self, guild, payload, ticket_id=str(_get(message, "aggregate_id", default="")))
        if topic == "staff.alert":
            return await self._deliver_staff_alert(guild, message, payload)
        if topic == KNOWLEDGE_TOPIC:
            database = getattr(self.services, "database", None)
            if database is None or self.user is None:
                raise RuntimeError("knowledge publication service is unavailable")
            return await publish_knowledge_card(
                KnowledgeService(database), guild, int(payload["channel_id"]), str(payload["id"]),
                int(payload["version"]), family_role_id=self.access.member_role_id,
                bot_user_id=self.user.id, home_url=self._site_url("/"),
            )
        if topic == "news.unpublished":
            return await self._unpublish_news(guild, message, payload)
        if topic == "application.redacted":
            application_id = str(_get(message, "aggregate_id", default=""))
            if not application_id or payload.get("application_id") != application_id:
                raise ValueError("Discord application redaction job has no verified binding")
            async with self._application_ticket_delivery_lock:
                application = await self.services.get_application(application_id)
                if application is None or _get(application, "redacted_at") is None:
                    raise RuntimeError("Discord application redaction is missing a committed purge")
                return await self._redact_application_ticket(
                    guild, application_id, int(_get(application, "applicant_user_id", default=0) or 0),
                )
        if topic in {"application.submitted", "application.review_card"}:
            return await self._deliver_application_ticket(guild, message, payload, submission=topic == "application.submitted")
        if topic == "application.status_changed":
            return await self._deliver_application_status(guild, message, payload)
        shop_notice: tuple[str, str, str] | None = None
        if topic in {"shop.order.created", "shop.order"}:
            order_id = str(_get(message, "aggregate_id", default=""))
            user_id = str(payload.get("user_id") or "")
            if (not order_id or _get(message, "aggregate_type") != "shop_order"
                    or payload.get("order_id") != order_id or not user_id.isascii() or not user_id.isdigit()):
                raise ValueError("Discord reward order job has no verified binding")
            expected = (
                {f"shop-order:{order_id}:created": "pending"} if topic == "shop.order.created"
                else {f"shop-order:{order_id}:fulfilled": "fulfilled", f"shop-order:{order_id}:refunded": "refunded"}
            )
            state = expected.get(str(_get(message, "dedupe_key")))
            if state is None:
                raise ValueError("Discord reward order job has no verified transition")
            if APPROVED_CHANNEL_IDS["orders"] is None:
                return 0
            shop_notice = (order_id, user_id, state)
            channel_name = next(item.name for item in APPROVED_CHANNELS if item.key == "orders")
            view = None
        elif topic == "raffle.drawn":
            return 0
        elif topic == "news.published":
            channel_name = ""
            embed = _news_embed(
                payload,
                public_base_url=str(getattr(self.settings, "public_base_url", "")),
            )
            news_id = str(
                payload.get("slug")
                or payload.get("news_id")
                or payload.get("id")
                or _get(message, "aggregate_id", default="")
            ).strip()
            if not news_id:
                raise ValueError("news aggregate id is required")
            set_panel_footer(embed, f"{NEWS_MARKER_PREFIX}{news_id}", "Новости проекта")
            view = None
        else:
            raise ValueError("unsupported outbox topic")
        if topic == "news.published":
            channel = self._news_channel(guild)
        else:
            channel_key = next(
                (item.key for item in APPROVED_CHANNELS if item.name == channel_name),
                None,
            )
            channel = (
                self._configured_system_channel(guild, channel_key)
                if channel_key is not None
                else None
            )
            if channel is not None and channel_key is not None:
                self._verify_system_channel(guild, channel_key, channel)
        if channel is None:
            missing = str(self.news_channel_id) if topic == "news.published" else channel_name
            raise RuntimeError(f"required channel is missing: {missing}")
        news_id = ""
        news_version = 0
        news_card: object | None = None
        if topic == "news.published":
            news_id = str(
                payload.get("slug")
                or payload.get("news_id")
                or payload.get("id")
                or _get(message, "aggregate_id", default="")
            ).strip()
            news_version = int(payload.get("version") or 0)
            if not news_id or news_version <= 0:
                raise ValueError("news slug and positive version are required")
            if not await self.services.news_delivery_is_current(news_id, news_version, published=True):
                return 0
            receipt = await self._get_news_receipt(news_id)
            if receipt is not None:
                delivered_version = int(
                    _get(receipt, "delivered_version", default=0) or 0
                )
                receipt_message_id = int(
                    _get(receipt, "discord_message_id", default=0) or 0
                )
                if delivered_version > news_version and receipt_message_id > 0:
                    return receipt_message_id
                if (
                    int(_get(receipt, "discord_channel_id", default=0) or 0)
                    == self.news_channel_id
                    and receipt_message_id > 0
                    and callable(getattr(channel, "fetch_message", None))
                ):
                    try:
                        news_card = await channel.fetch_message(receipt_message_id)
                    except discord.NotFound:
                        news_card = None
        message_id = str(_get(message, "message_id", default=""))
        marker = f"{OUTBOX_MARKER_PREFIX}{message_id}"
        if topic == "news.published":
            embed.url = f"{str(embed.url).split('#', 1)[0]}#{audit_delivery_fragment(marker)}"
        existing = await self._find_outbox_message(channel, marker)
        if existing is not None:
            if topic == "news.published":
                await self._save_news_receipt(
                    news_id,
                    channel_id=int(channel.id),
                    message_id=int(existing.id),
                    version=news_version,
                )
            return int(existing.id)
        if shop_notice is not None:
            order_id, user_id, state = shop_notice
            order = await self.services.get_shop_order(order_id)
            if (order is None or str(_get(order, "order_id")) != order_id
                    or str(_get(order, "user_id")) != user_id):
                raise ValueError("Discord reward order job does not match a committed order")
            if _get(order, "status") != state:
                return 0
            embed = order_embed(order, staff_notice=True)
        if topic == "news.published":
            card = news_card or await self._find_marker_message(
                channel, f"{NEWS_MARKER_PREFIX}{news_id}"
            )
            if not await self.services.news_delivery_is_current(news_id, news_version, published=True):
                return 0
            if card is not None:
                await card.edit(
                    embed=embed,
                    view=None,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                await self._save_news_receipt(
                    news_id,
                    channel_id=int(channel.id),
                    message_id=int(card.id),
                    version=news_version,
                )
                return int(card.id)
        if topic != "news.published":
            footer = str(getattr(embed.footer, "text", "") or "").strip()
            embed.set_footer(text=f"{footer}\n{marker}".strip())
        kwargs: dict[str, Any] = {
            "embed": embed,
            "view": view,
            "allowed_mentions": discord.AllowedMentions.none(),
        }
        if shop_notice is not None:
            kwargs["nonce"] = "shop-" + hashlib.sha256(marker.encode()).hexdigest()[:20]
        sent = await channel.send(**kwargs)
        if topic == "news.published":
            # An unpublish queued during the send needs the actual Discord message ID.
            await self._save_news_receipt(
                news_id,
                channel_id=int(channel.id),
                message_id=int(sent.id),
                version=news_version,
            )
        return int(sent.id)

    async def _get_news_receipt(self, slug: str) -> object | None:
        method = getattr(self.services, "get_news_delivery_receipt", None)
        if method is None:
            return None
        return await _maybe_await(method(slug))

    async def _save_news_receipt(
        self,
        slug: str,
        *,
        channel_id: int,
        message_id: int,
        version: int,
    ) -> None:
        method = getattr(self.services, "save_news_delivery_receipt", None)
        if method is None:
            return
        await _maybe_await(
            method(
                slug,
                channel_id=channel_id,
                message_id=message_id,
                version=version,
            )
        )

    def _news_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        if guild.id != self.settings.guild_id:
            return None
        channel = guild.get_channel(self.news_channel_id)
        if (not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id
                or channel.id != self.news_channel_id):
            return None
        return channel

    async def _unpublish_news(
        self,
        guild: discord.Guild,
        message: object,
        payload: Mapping[str, Any],
    ) -> int:
        channel = self._news_channel(guild)
        if channel is None:
            raise RuntimeError(f"required channel is missing: {self.news_channel_id}")
        news_id = str(
            payload.get("slug")
            or payload.get("news_id")
            or payload.get("id")
            or _get(message, "aggregate_id", default="")
        ).strip()
        if not news_id:
            raise ValueError("news aggregate id is required")
        version = int(payload.get("version") or 0)
        if version <= 0:
            raise ValueError("news version must be positive")
        if not await self.services.news_delivery_is_current(news_id, version, published=False):
            return 0
        receipt = await self._get_news_receipt(news_id)
        card: object | None = None
        if receipt is not None:
            delivered_version = int(
                _get(receipt, "delivered_version", default=0) or 0
            )
            if delivered_version > version:
                return int(_get(receipt, "discord_message_id", default=0) or 0)
            receipt_message_id = int(
                _get(receipt, "discord_message_id", default=0) or 0
            )
            if (
                int(_get(receipt, "discord_channel_id", default=0) or 0)
                == self.news_channel_id
                and receipt_message_id > 0
                and callable(getattr(channel, "fetch_message", None))
            ):
                try:
                    card = await channel.fetch_message(receipt_message_id)
                except discord.NotFound:
                    card = None
        card = card or await self._find_marker_message(
            channel, f"{NEWS_MARKER_PREFIX}{news_id}"
        )
        if not await self.services.news_delivery_is_current(news_id, version, published=False):
            return 0
        if card is None:
            if receipt is not None:
                await self._save_news_receipt(
                    news_id,
                    channel_id=self.news_channel_id,
                    message_id=int(
                        _get(receipt, "discord_message_id", default=0) or 0
                    ),
                    version=version,
                )
            return 0
        card_id = int(card.id)
        try:
            await card.delete(reason=f"GOD news unpublished: {news_id[:80]}")
        except TypeError:
            await card.delete()
        except discord.NotFound:
            await self._save_news_receipt(
                news_id,
                channel_id=self.news_channel_id,
                message_id=card_id,
                version=version,
            )
            return 0
        await self._save_news_receipt(
            news_id,
            channel_id=self.news_channel_id,
            message_id=card_id,
            version=version,
        )
        return card_id

    @staticmethod
    def _application_file(application: object) -> discord.File | None:
        personal_data = _get(application, "personal_data", default={})
        if not isinstance(personal_data, Mapping):
            return None
        image = personal_data.get("image")
        if not isinstance(image, Mapping):
            return None
        encoded = str(image.get("base64") or "")
        if not encoded:
            return None
        try:
            payload = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            return None
        if len(payload) > MAX_APPLICATION_IMAGE_BYTES:
            return None
        content_type = str(image.get("content_type") or "")
        original_name = str(image.get("filename") or "application.png")
        if not _is_supported_image(original_name, content_type, payload):
            return None
        suffix = "." + original_name.rsplit(".", 1)[-1].lower()
        filename = f"god-application-{hashlib.sha256(payload).hexdigest()[:16]}{suffix}"
        return discord.File(io.BytesIO(payload), filename=filename, spoiler=True)

    async def _find_outbox_message(
        self, channel: discord.TextChannel, marker: str
    ) -> discord.Message | None:
        # A missing outbox receipt can only be reconciled safely by searching
        # the complete bot-authored history. Limiting this lookup to the latest
        # messages can repeat a recruiter ping after a long outage/restart.
        return await self._find_marker_message(
            channel, marker, bot_authored=True, history_limit=None
        )

    async def _find_marker_message(
        self,
        channel: discord.TextChannel,
        marker: str,
        *,
        bot_authored: bool = True,
        history_limit: int | None = 100,
        legacy_markers: Sequence[str] = (),
        after: datetime | None = None,
    ) -> discord.Message | None:
        markers = (marker, *legacy_markers)
        fragments = tuple(f"#{audit_delivery_fragment(value)}" for value in markers)
        options = {"after": after, "oldest_first": False} if after is not None else {}
        async for candidate in channel.history(limit=history_limit, **options):
            if bot_authored and candidate.author.id != getattr(self.user, "id", None):
                continue
            for embed in candidate.embeds:
                legacy = str(getattr(embed.footer, "text", "") or "")
                link = str(getattr(embed, "url", "") or "")
                icon = str(getattr(embed.footer, "icon_url", "") or "")
                if any(value in legacy for value in markers) or link.endswith(fragments) or icon.endswith(fragments):
                    return candidate
        return None

    async def run_daily_tick(self, *, now: datetime | None = None) -> bool:
        if self.diagnostic_only or self._closing or not self._text_activity_restored:
            return False
        activity_timezone = ZoneInfo(self.settings.timezone)
        local_now = (now or datetime.now(UTC)).astimezone(activity_timezone)
        if local_now.time() < time(hour=0, minute=5):
            return False
        yesterday = local_now.date() - timedelta(days=1)
        guild = self.get_guild(int(self.settings.guild_id))
        if guild is None or getattr(guild, "unavailable", False):
            return False
        await self.voice_tracker.recover_before_settlement()
        pending = None
        if isinstance(self.services, CoreServicesAdapter):
            pending = await self.services.pending_activity_closure_date(yesterday)
        if pending is None and self._last_daily_day == yesterday:
            return False
        activity_date = pending or yesterday
        # A closed activity day cannot credit a postponed text event when the writer recovers.
        if self._text_activity_waits_through(activity_date, activity_timezone):
            return False
        # The checkpoint also commits every previously closed voice interval
        # before the preceding local day's scores and ledgers become immutable.
        await self.voice_tracker.checkpoint(now=now)
        if self._text_activity_waits_through(activity_date, activity_timezone):
            return False
        await self.services.settle_day(activity_date)
        await self.services.finish_activity_closure(activity_date)
        if activity_date == yesterday:
            self._last_daily_day = yesterday
        return True

    async def run_raffle_tick(self, *, now: datetime | None = None) -> bool:
        """Perform the persisted weekly draw at Sunday 21:00 Moscow time.

        The in-memory week guard avoids needless repeated reads. The database
        uniqueness constraint and ``RaffleService.draw_sunday`` remain the
        source of truth across restarts and multiple workers.
        """

        if self.diagnostic_only:
            return False
        local_now = (now or datetime.now(UTC)).astimezone(ZoneInfo(self.settings.timezone))
        if local_now.weekday() != 6 or local_now.time() < time(hour=21):
            return False
        draw_date = local_now.date()
        week_start = draw_date - timedelta(days=6)
        if self._last_raffle_week == week_start:
            return False
        try:
            await self.services.draw_raffle(draw_date)
        except Exception as exc:
            from .raffle import NoEntrants, PrizeNotConfigured, RaffleDisabled

            if not isinstance(exc, (RaffleDisabled, PrizeNotConfigured, NoEntrants)):
                raise
            if isinstance(exc, RaffleDisabled):
                reason = "disabled"
            elif isinstance(exc, PrizeNotConfigured):
                reason = "prize_not_configured"
            else:
                reason = "no_entrants"
            await self.services.enqueue_staff_alert(
                alert_type="raffle_draw_blocked",
                aggregate_id=week_start.isoformat(),
                payload={
                    "reason": reason,
                    "draw_date": draw_date.isoformat(),
                    "week_start": week_start.isoformat(),
                    "message": str(exc)[:500],
                },
                dedupe_key=f"raffle-draw-blocked:{week_start.isoformat()}:{reason}",
            )
            return False
        self._last_raffle_week = week_start
        return True

    async def run_application_reminder_tick(
        self, *, now: datetime | None = None
    ) -> int:
        if self.diagnostic_only:
            return 0
        return int(
            await self.services.enqueue_stale_application_reminders(
                now=now or datetime.now(UTC)
            )
        )

    async def _status_snapshot(self) -> Mapping[str, object]:
        provider = self.status_provider
        if provider is None:
            return {}
        callback = getattr(provider, "snapshot", None)
        if callback is None and callable(provider):
            callback = provider
        if callback is None:
            return {}
        result = await _maybe_await(callback())
        if not isinstance(result, Mapping):
            raise TypeError("system status provider must return a mapping")
        return result

    def _gateway_heartbeat_state(self, guild: discord.Guild | None) -> str:
        ws = self.ws
        if (self._closing or not self.is_ready() or guild is None or getattr(guild, "unavailable", False)
                or ws is None or ws is not self._status_session_ws or not ws.open):
            return "unknown"
        # discord.py 2.7.1 has no public timestamp for the most recent Gateway ACK.
        # Its keepalive is local to this websocket. Before the first ACK its latency is infinite.
        keepalive = getattr(ws, "_keep_alive", None)
        last_ack = getattr(keepalive, "_last_ack", None)
        latency = getattr(keepalive, "latency", None)
        if not isinstance(last_ack, (int, float)) or not isinstance(latency, (int, float)):
            return "unknown"
        if not math.isfinite(latency) or latency < 0 or not 0 <= perf_counter() - last_ack <= 180:
            return "unknown"
        return "online"

    async def run_system_status_tick(self, *, now: datetime | None = None) -> bool:
        if self.diagnostic_only:
            return False
        try:
            heartbeat = getattr(self.status_provider, "heartbeat", None)
            if callable(heartbeat):
                status_guild = self.get_guild(int(self.settings.guild_id))
                await _maybe_await(heartbeat("bot", self._gateway_heartbeat_state(status_guild)))
            snapshot = await self._status_snapshot()
        except Exception as exc:
            LOG.warning(
                "system status probe failed",
                extra={"error_type": type(exc).__name__},
            )
            snapshot = {}
        guild = self.get_guild(int(self.settings.guild_id))
        if guild is None:
            return False
        channel = self._configured_system_channel(guild, "status")
        if channel is None:
            return False
        self._verify_panel_channel(guild, "status", channel)
        embed = _system_status_embed(
            snapshot,
            now=now or datetime.now(UTC),
            server_list_url=self._site_url("/#game-servers"),
        )
        async with self._panel_update_lock:
            self._verify_panel_channel(guild, "status", channel)
            await self._upsert_panel_message(
                channel,
                marker=STATUS_MARKER,
                embed=embed,
                view=self.status_view,
                recover_from_pins=True,
            )
        return True

    async def run_audit_delivery_tick(self, *, limit: int = 25) -> int:
        self._audit_destinations_ready = False
        if self.diagnostic_only:
            return 0
        pending_method = getattr(self.services, "pending_audit_events", None)
        receipt_method = getattr(self.services, "get_audit_delivery_receipt", None)
        save_method = getattr(self.services, "save_audit_delivery_receipt", None)
        if pending_method is None or save_method is None:
            return 0
        guild = self.get_guild(int(self.settings.guild_id))
        if guild is None or getattr(guild, "unavailable", False):
            return 0
        delivered = 0
        destinations_ready = True
        for application_events in (False, True):
            if not application_events and APPROVED_CHANNEL_IDS["audit"] is None:
                continue
            if application_events and getattr(self.settings, "application_log_channel_id", None) is None:
                continue
            try:
                if application_events:
                    channel = self._verified_application_log_channel(guild)
                else:
                    channel = self._configured_system_channel(guild, "audit")
                    if channel is not None:
                        self._verify_audit_channel(guild, channel)
                self._require_audit_delivery_permissions(guild, channel)
                events = await _maybe_await(
                    pending_method(limit=limit, application_events=application_events)
                )
            except (PermissionError, RuntimeError) as exc:
                destinations_ready = False
                LOG.warning("audit destination unavailable: %s", _safe_error(exc))
                continue
            for event in events:
                event_id = str(_get(event, "event_id", default="")).strip()
                if not event_id:
                    continue
                try:
                    async with asyncio.timeout(12):
                        if receipt_method is not None and await _maybe_await(receipt_method(event_id)):
                            continue
                        existing = await self._deliver_audit_event(guild, channel, event, event_id, application_events)
                        await _maybe_await(
                            save_method(event_id, channel_id=int(channel.id), message_id=int(existing.id))
                        )
                    delivered += 1
                except (PermissionError, discord.HTTPException, discord.RateLimited, TimeoutError,
                        sqlite3.OperationalError) as exc:
                    destinations_ready = False
                    LOG.warning("GOD audit delivery postponed: %s", type(exc).__name__)
                    break
                except Exception:
                    destinations_ready = False
                    LOG.exception("GOD audit delivery failed", extra={"event_id": event_id})
        self._audit_destinations_ready = destinations_ready
        return delivered

    def _require_audit_delivery_permissions(self, guild: discord.Guild, channel: discord.TextChannel | None) -> None:
        if channel is None or guild.me is None or not all(
            self._channel_permission(channel, guild.me, permission)
            for permission in ("view_channel", "send_messages", "read_message_history", "embed_links")
        ):
            raise PermissionError("bot cannot deliver or reconcile audit messages")

    async def _deliver_audit_event(
        self, guild: discord.Guild, channel: discord.TextChannel, event: object,
        event_id: str, application_events: bool,
    ) -> discord.Message:
        event_marker = f"{AUDIT_EVENT_MARKER_PREFIX}{event_id}"
        marker = (application_submission_log_marker(event) if application_events else None) or event_marker
        legacy_markers = (event_marker,) if marker != event_marker else ()
        timestamps = [_get(event, "created_at")]
        if legacy_markers:
            timestamps.append(_get(event, "application_submitted_at"))
        after = None
        try:
            parsed = [datetime.fromisoformat(value) for value in timestamps]
            if all(value.utcoffset() is not None for value in parsed):
                after = min(parsed) - timedelta(minutes=1)
        except (TypeError, ValueError, OverflowError):
            # Old rows with missing dates still use exact marker recovery.
            pass
        existing = await self._find_marker_message(
            channel, marker, history_limit=None, legacy_markers=legacy_markers, after=after,
        )
        if existing is not None:
            return existing
        public_reason = None
        if application_events and isinstance(self.services, CoreServicesAdapter):
            application_id = _get(event, "stored_application_id")
            detail = _get(event, "detail", default={})
            if (application_id and application_id == _get(event, "target_id")
                    and _get(event, "action") == "application_status_changed" and isinstance(detail, Mapping)
                    and (detail.get("to_status") or detail.get("status")) == "rejected"):
                public_reason = await self.services.applications.public_rejection_reason(str(application_id), event_id=event_id)
        destination = await guild.fetch_channel(channel.id)
        if (getattr(destination, "id", None) != channel.id
                or getattr(getattr(destination, "guild", None), "id", None) != guild.id
                or getattr(destination, "type", None) not in {discord.ChannelType.text, discord.ChannelType.news}):
            raise PermissionError("Discord did not confirm the configured audit destination")
        if application_events:
            destination = self._verified_application_log_channel(guild, fetched_channel=destination)
        else:
            self._verify_audit_channel(guild, destination)
        self._require_audit_delivery_permissions(guild, destination)
        if application_events:
            embed = application_log_embed(
                event, logo_url=self._site_url("/god-plus-logo.jpg"),
                ticket_channel_id=self._private_application_log_ticket(guild, event), public_reason=public_reason,
            )
            view = application_log_view(event, public_base_url=str(self.settings.public_base_url))
        else:
            embed = audit_event_embed(
                event, guild_id=int(guild.id), guild_name=str(getattr(guild, "name", "GOD Dynasty")),
                journal_url=self._site_url("/staff/audit"),
            )
            view = None
        return await destination.send(
            embed=embed, view=view, nonce="audit-" + hashlib.sha256(marker.encode()).hexdigest()[:19],
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def _private_application_log_ticket(self, guild: discord.Guild, event: object) -> int | None:
        application_id = _get(event, "stored_application_id")
        applicant_id = _get(event, "applicant_user_id")
        if not application_id or applicant_id is None:
            return None
        ticket = self._application_ticket_channel(guild, str(application_id))
        if ticket is None:
            return None
        applicant = guild.get_member(int(applicant_id))
        try:
            self._verify_private_application_channel(guild, ticket, applicant=applicant)
        except (PermissionError, RuntimeError):
            return None
        return int(ticket.id)

    @tasks.loop(seconds=6)
    async def outbox_worker(self) -> None:
        clock = asyncio.get_running_loop().time()
        if clock >= self._next_outbox_reclaim:
            self._next_outbox_reclaim = clock + 60
            await self._maintain_outbox()
        try:
            await self.process_outbox_once(limit=10)
        except Exception:
            LOG.exception("GOD outbox worker tick failed")

    async def _maintain_outbox(self) -> None:
        operations = [self.services.requeue_stale_outbox]
        if isinstance(self.services, CoreServicesAdapter):
            operations.append(self.services.outbox.requeue_application_ticket_deliveries)
            operations.append(self._assign_open_return_reviews)
        draft_store = getattr(self.services, "application_drafts", None)
        if draft_store is not None:
            operations.append(draft_store.purge_expired)
        for operation in operations:
            try:
                async with asyncio.timeout(_OUTBOX_MAINTENANCE_SECONDS):
                    await operation()
            except Exception as error:
                LOG.warning("GOD outbox maintenance step deferred (%s)", type(error).__name__)

    async def _assign_open_return_reviews(self) -> None:
        if self.settings.shadow_mode or self.services.database is None:
            return
        guild = self.get_guild(self.settings.guild_id)
        if guild is None or not await has_return_reviews_to_route(self.services.database, self.settings.guild_id):
            return
        staff_roles = {}
        async for member in guild.fetch_members(limit=None):
            roles = _role_ids(member)
            if not member.bot and can_decide_application(self.settings, member.id, roles):
                staff_roles[member.id] = roles
        await assign_return_reviews(self.services.applications, self.settings, staff_roles, now=discord.utils.utcnow())

    @outbox_worker.before_loop
    async def before_outbox_worker(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=10)
    async def capture_outbox_worker(self) -> None:
        try:
            await self.process_outbox_once(limit=10, capture_only=True)
        except Exception:
            LOG.exception("GOD automatic capture outbox worker tick failed")

    @capture_outbox_worker.before_loop
    async def before_capture_outbox_worker(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=15)
    async def audit_delivery_worker(self) -> None:
        try:
            delivered = await self.run_audit_delivery_tick(limit=25)
            now = datetime.now(UTC)
            if delivered:
                self._last_audit_delivery = now.isoformat()
            loop = asyncio.get_running_loop()
            clock = loop.time()
            database = getattr(self.services, "database", None)
            if database is not None and clock >= self._next_audit_progress:
                try:
                    await database.execute(
                        """
                        INSERT INTO service_settings(setting_key, value_json, updated_by, updated_at)
                        VALUES ('audit_delivery_progress', ?, 0, ?)
                        ON CONFLICT(setting_key) DO UPDATE SET
                            value_json = json_set(excluded.value_json, '$.last_delivery_at',
                                COALESCE(json_extract(excluded.value_json, '$.last_delivery_at'),
                                         json_extract(service_settings.value_json, '$.last_delivery_at'))),
                            updated_at = excluded.updated_at
                        """,
                        (json.dumps({"last_delivery_at": self._last_audit_delivery,
                                     "destinations_ready": self._audit_destinations_ready}), now.isoformat()),
                    )
                except sqlite3.OperationalError as exc:
                    if _sqlite_lock_contention(exc):
                        self._next_audit_progress = loop.time() + 15
                    raise
                self._next_audit_progress = clock + 30
        except sqlite3.OperationalError as exc:
            LOG.warning("GOD audit delivery postponed: %s", _safe_error(exc))
        except Exception:
            LOG.exception("GOD audit delivery worker tick failed")

    @audit_delivery_worker.before_loop
    async def before_audit_delivery_worker(self) -> None:
        await self.wait_until_ready()

    async def _credit_live_activity(self, *, user_id: int | None = None) -> None:
        if self.diagnostic_only or not isinstance(self.services, CoreServicesAdapter):
            return
        try:
            await self.services.credit_live_activity(user_id=user_id)
        except sqlite3.OperationalError as error:
            if _sqlite_lock_contention(error):
                LOG.warning("GOD live activity credit deferred until the next checkpoint")
            else:
                LOG.exception("GOD live activity credit failed")
        except Exception:
            LOG.exception("GOD live activity credit failed")

    @tasks.loop(minutes=1)
    async def daily_worker(self) -> None:
        try:
            await self._retry_pending_text_activity()
            if not await self.run_daily_tick():
                await self.voice_tracker.checkpoint()
        except Exception:
            LOG.exception("daily activity settlement failed")
        await self._credit_live_activity()

    @daily_worker.before_loop
    async def before_daily_worker(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=1)
    async def raffle_worker(self) -> None:
        try:
            await self.run_raffle_tick()
        except Exception:
            LOG.exception("weekly raffle draw failed")

    @raffle_worker.before_loop
    async def before_raffle_worker(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=10)
    async def application_reminder_worker(self) -> None:
        try:
            await self.run_application_reminder_tick()
        except Exception:
            LOG.exception("application 12-hour reminder scan failed")

    @application_reminder_worker.before_loop
    async def before_application_reminder_worker(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=1)
    async def application_departure_worker(self) -> None:
        try:
            await self.run_application_departure_tick()
        except Exception:
            LOG.exception("GOD candidate departure check failed")

    @application_departure_worker.before_loop
    async def before_application_departure_worker(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=1)
    async def family_departure_worker(self) -> None:
        if self.diagnostic_only or not isinstance(self.services, CoreServicesAdapter) or self.services.database is None:
            return
        guild = self.get_guild(self.settings.guild_id)
        if guild is None:
            return
        try:
            self._family_departure_after_user_id, recovered = await reconcile_missing_discord_memberships(
                self.services.database, guild, after_user_id=self._family_departure_after_user_id,
                gateway_current=lambda: (self.get_guild(guild.id) is guild
                                         and self._gateway_heartbeat_state(guild) == "online"),
            )
            if recovered:
                LOG.info("GOD reconciled %d missed family Discord departures", recovered)
        except Exception:
            LOG.exception("GOD family Discord departure reconciliation failed")


    @family_departure_worker.before_loop
    async def before_family_departure_worker(self) -> None:
        await self.wait_until_ready()


    @tasks.loop(minutes=1)
    async def application_ticket_cleanup_worker(self) -> None:
        try:
            await self.run_application_ticket_cleanup_tick()
        except Exception:
            LOG.exception("GOD application ticket cleanup scan failed")
        if self.diagnostic_only or not isinstance(self.services, CoreServicesAdapter) or self.services.database is None:
            return
        guild = self.get_guild(self.settings.guild_id)
        if guild is not None and not guild.unavailable:
            try:
                await self._confirm_missing_application_tickets(guild)
            except Exception:
                LOG.exception("GOD application ticket closure confirmation failed")

    @application_ticket_cleanup_worker.before_loop
    async def before_application_ticket_cleanup_worker(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=1)
    async def system_status_worker(self) -> None:
        try:
            await self.run_system_status_tick()
        except Exception:
            LOG.exception("system status message update failed")

    @system_status_worker.before_loop
    async def before_system_status_worker(self) -> None:
        await self.wait_until_ready()

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        text_snapshot = list(self._text_activity_in_flight.values())
        for queue in self._pending_text_activity.values():
            text_snapshot.extend(queue.values())
        self.outbox_worker.cancel()
        self.capture_outbox_worker.cancel()
        self.daily_worker.cancel()
        self.raffle_worker.cancel()
        self.application_reminder_worker.cancel()
        self.application_departure_worker.cancel()
        self.family_departure_worker.cancel()
        self.application_ticket_cleanup_worker.cancel()
        self.system_status_worker.cancel()
        self.audit_delivery_worker.cancel()
        if self._text_activity_spool is not None and text_snapshot:
            try:
                await asyncio.to_thread(self._text_activity_spool.preserve, text_snapshot, self._saved_text_activity)
            except (OSError, TextShutdownSpoolError) as error:
                LOG.critical("GOD could not preserve %d text activity records (%s)", len(text_snapshot), type(error).__name__)
        if self.moderation_desk is not None:
            await self.moderation_desk.close()
        if not self.diagnostic_only:
            try:
                await self.voice_tracker.flush()
            except Exception as error:
                LOG.warning("GOD voice flush did not complete during shutdown (%s)", type(error).__name__)
            heartbeat = getattr(self.status_provider, "heartbeat", None)
            if callable(heartbeat):
                with contextlib.suppress(Exception):
                    await _maybe_await(heartbeat("bot", "offline"))
        await super().close()

    @staticmethod
    async def _respond(
        interaction: discord.Interaction,
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
        ephemeral: bool,
    ) -> None:
        kwargs: dict[str, Any] = {"ephemeral": ephemeral}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        if interaction.response.is_done():
            await interaction.followup.send(**kwargs)
        else:
            await interaction.response.send_message(**kwargs)


class GodDynastyCommands(commands.Cog):
    def __init__(self, bot: GodDynastyBot) -> None:
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        del interaction
        return not self.bot.diagnostic_only

    async def _member_gate(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id != self.bot.settings.guild_id or not self.bot.access.is_member(interaction.user):
            await self.bot._respond(interaction, "Команда доступна только участникам с ролью GOD.", ephemeral=True)
            return False
        return True

    def _settled_day(self) -> date:
        return datetime.now(ZoneInfo(self.bot.settings.timezone)).date() - timedelta(days=1)

    @app_commands.command(name="профиль", description="Показать вашу активность, баллы и баланс")
    async def profile(self, interaction: discord.Interaction) -> None:
        await self.bot.show_member_profile(interaction, source="discord_slash")

    @app_commands.command(name="топ", description="Показать рейтинг активности GOD")
    async def top(
        self,
        interaction: discord.Interaction,
        period: Literal["7d", "30d", "all"] = "7d",
    ) -> None:
        await self.bot.show_member_ranking(
            interaction, period=period, source="discord_slash"
        )

    @app_commands.command(name="бонусы", description="Показать внутренние бонусы GOD и ваши баллы")
    async def shop(self, interaction: discord.Interaction) -> None:
        await self.bot.show_bonus_catalog(interaction, source="discord_slash")

    @app_commands.command(name="получить", description="Обменять баллы активности на бонус GOD")
    @app_commands.describe(item="Код бонуса из /бонусы", quantity="Количество")
    async def order(
        self,
        interaction: discord.Interaction,
        item: str,
        quantity: app_commands.Range[int, 1, 10] = 1,
    ) -> None:
        await self.bot.exchange_bonus(
            interaction,
            item_code=item,
            quantity_text=str(int(quantity)),
            source="discord_slash",
        )

    @app_commands.command(name="розыгрыш", description="Как участвовать в розыгрыше GOD")
    async def raffle(self, interaction: discord.Interaction) -> None:
        await self.bot.show_raffle_tickets(interaction, source="discord_slash")

    @app_commands.command(name="заявка", description="Открыть заявку в GOD или посмотреть её статус")
    @app_commands.rename(action="действие")
    @app_commands.describe(action="Посмотреть статус ранее отправленной заявки")
    @app_commands.choices(action=[app_commands.Choice(name="Статус", value="status")])
    async def application(self, interaction: discord.Interaction, action: app_commands.Choice[str] | None = None) -> None:
        if action is not None and action.value == "status":
            await self.bot.show_application_status(interaction, source="discord_slash")
            return
        await self.bot.start_application_entry(interaction, source="discord_slash")

    @app_commands.command(name="настройка", description="Проверить каналы или обновить панели бота")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Только план", value="dry-run"),
            app_commands.Choice(name="Обновить панели", value="apply"),
        ]
    )
    async def bootstrap(
        self, interaction: discord.Interaction, mode: app_commands.Choice[str]
    ) -> None:
        if not self.bot.access.is_leadership(interaction.user):
            await self.bot._append_action_audit(
                actor_user_id=interaction.user.id,
                action="guild_setup",
                target_type="guild",
                target_id=str(interaction.guild_id or "unknown"),
                result="denied",
                source="discord_slash",
                detail={"mode": mode.value},
            )
            await self.bot._respond(interaction, "Настройка доступна только Leader/High staff.", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None or guild.id != self.bot.settings.guild_id:
            await self.bot._respond(interaction, "Неверный сервер.", ephemeral=True)
            return
        try:
            if mode.value not in {"dry-run", "apply"}:
                raise ValueError("unknown setup mode")
            if mode.value == "apply" and not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True, thinking=True)
            plan = await self.bot.run_bootstrap(guild, apply=mode.value == "apply")
        except Exception as exc:
            await self.bot._append_action_audit(
                actor_user_id=interaction.user.id,
                action="guild_setup",
                target_type="guild",
                target_id=str(getattr(guild, "id", interaction.guild_id or "unknown")),
                result="failure",
                source="discord_slash",
                detail={"mode": mode.value, "error_type": type(exc).__name__},
            )
            await self.bot._respond(
                interaction,
                "Не удалось завершить настройку. Проверьте конфигурацию и права бота.",
                ephemeral=True,
            )
            return
        conflicts = any(item.action == "conflict" for item in plan)
        labels = {"skip": "Не задан", "reuse": "Проверен", "conflict": "Проверьте ID, имя и права"}
        lines = [f"**{labels[item.action]}** — {item.detail}" for item in plan]
        if conflicts:
            description = "Устраните конфликты и повторите проверку. Панели не обновлялись."
        elif mode.value == "apply":
            description = "Готово. Бот обновляет панели только в проверенных каналах."
        else:
            description = "При применении бот обновит панели. Каналы и права доступа останутся без изменений."
        embed = discord.Embed(
            title="Настройка GOD",
            description=description,
            colour=discord.Colour.orange() if conflicts else discord.Colour.green(),
        )
        embed.add_field(name="Каналы GOD", value="\n".join(lines)[:1024], inline=False)
        await self.bot._append_action_audit(
            actor_user_id=interaction.user.id,
            action="guild_setup",
            target_type="guild",
            target_id=str(guild.id),
            result="failure" if conflicts else "success",
            source="discord_slash",
            detail={"mode": mode.value},
        )
        await self.bot._respond(
            interaction,
            embed=embed,
            ephemeral=True,
        )


def validate_discord_startup(settings: Settings) -> str:
    if not settings.discord_enabled:
        raise RuntimeError("Discord runtime is disabled by GOD_DISCORD_ENABLED")
    token = str(settings.discord_token or "").strip()
    if not token:
        raise RuntimeError("GOD_DISCORD_TOKEN is required")
    return token


def create_bot(
    settings: Settings,
    services: BotServiceAdapter,
    *,
    status_provider: SystemStatusProvider
    | Callable[[], Awaitable[Mapping[str, object]] | Mapping[str, object]]
    | None = None,
) -> GodDynastyBot:
    return GodDynastyBot(settings, services, status_provider=status_provider)


def run_bot(settings: Settings, services: BotServiceAdapter) -> None:
    token = validate_discord_startup(settings)
    bot = create_bot(settings, services)
    bot.run(token, log_handler=None)


async def build_runtime(
    settings: Settings,
) -> tuple[CoreServicesAdapter, SystemStatusProvider]:
    """Initialize the isolated GOD services used by the Discord process."""

    if settings.shadow_mode:
        raise RuntimeError(
            "domain runtime initialization is disabled in GOD read-only diagnostic mode"
        )

    from .activity import ActivityService
    from .applications import ApplicationService
    from .browser_notifications import BrowserNotificationError, BrowserNotificationSettings, BrowserNotifications
    from .economy import EconomyService
    from .outbox import OutboxService
    from .raffle import RaffleService
    from .security import PersonalDataCipher
    from .service_status import MikiGameServersClient, ServiceStatusService

    database = Database(settings.database_path)
    await database.initialize()
    outbox = OutboxService(database)
    activity = ActivityService(
        database,
        timezone=settings.timezone,
        text_cooldown_seconds=settings.text_message_cooldown_seconds,
        text_window_minutes=settings.text_window_minutes,
        text_daily_cap=settings.text_daily_cap,
        voice_minutes_per_point=settings.voice_minutes_per_point,
        voice_daily_cap=settings.voice_daily_cap,
        afk_channel_id=settings.afk_channel_id,
        waiting_channel_ids=settings.waiting_channel_ids,
        interview_channel_ids=settings.interview_channel_ids,
        interview_category_ids=settings.interview_category_ids,
    )
    economy = EconomyService(database, outbox)
    await economy.ensure_default_catalog()
    raffle = RaffleService(database, outbox, timezone=settings.timezone)
    cipher = PersonalDataCipher(settings.pii_encryption_key)
    push = None
    try:
        push_settings = BrowserNotificationSettings.from_env()
    except BrowserNotificationError as error:
        LOG.warning("Browser push configuration unavailable (%s)", error)
    else:
        if push_settings.enabled:
            push = BrowserNotifications(database, push_settings, cipher=cipher)
    applications = ApplicationService(
        database, cipher, outbox, identity_guild_id=None if settings.shadow_mode else settings.guild_id,
        browser_notifications=push,
    )
    draft_store = ApplicationDraftStore(database, cipher)
    try:
        await draft_store.purge_expired()
    except sqlite3.OperationalError as error:
        if not _sqlite_lock_contention(error):
            raise
        LOG.warning("GOD startup draft cleanup deferred until the worker is ready")
    services = CoreServicesAdapter(
        activity=activity,
        economy=economy,
        raffle=raffle,
        applications=applications,
        outbox=outbox,
        database=database,
        draft_store=draft_store,
    )

    game_servers_client = (
        MikiGameServersClient(str(getattr(settings, "game_servers_url", "")))
        if getattr(settings, "game_servers_url", None)
        else None
    )
    return services, ServiceStatusService(
        database,
        game_servers_health=(
            game_servers_client.snapshot if game_servers_client is not None else None
        ),
    )


class _ShadowDiagnosticServices:
    """Fail closed if a future shadow path accidentally reaches domain services."""

    def __getattr__(self, name: str) -> object:
        raise RuntimeError(
            f"{name} is unavailable in GOD read-only diagnostic mode"
        )


async def run_runtime(settings: Settings) -> None:
    token = validate_discord_startup(settings)
    if settings.shadow_mode:
        # Do not initialize SQLite or seed the catalog
        # in diagnostic mode. The bot only admits the Discord identity/guild and
        # reads the cached role/channel inventory in on_ready.
        services = _ShadowDiagnosticServices()
        bot = create_bot(settings, services)  # type: ignore[arg-type]
    else:
        services, status_provider = await build_runtime(settings)
        bot = create_bot(settings, services, status_provider=status_provider)
    async with bot:
        await bot.start(token, reconnect=True)


async def _run_service(settings: Settings) -> None:
    loop = asyncio.get_running_loop()
    runtime = asyncio.create_task(run_runtime(settings), name="god-discord-runtime")
    stopping = False

    def stop() -> None:
        nonlocal stopping
        if not stopping and not runtime.done():
            stopping = True
            LOG.info("GOD Discord bot received SIGTERM, closing the connection and saving state")
            runtime.cancel()

    registered = False
    try:
        try:
            loop.add_signal_handler(signal.SIGTERM, stop)
            registered = True
        except (NotImplementedError, RuntimeError):
            # Windows and loops outside the main thread have no POSIX signal support.
            pass
        await runtime
    except asyncio.CancelledError:
        if not stopping:
            raise
    finally:
        if registered:
            loop.remove_signal_handler(signal.SIGTERM)


def main() -> None:
    from .bot_logging import bot_journal

    with bot_journal():
        try:
            settings = Settings.from_env()
            asyncio.run(_run_service(settings))
        except Exception:
            LOG.exception("GOD Discord bot stopped unexpectedly")
            raise SystemExit(1) from None


__all__ = [
    "APPROVED_CHANNELS",
    "BotServiceAdapter",
    "BootstrapPlanItem",
    "CoreServicesAdapter",
    "DiscordAccessPolicy",
    "GATEWAY_INTENTS_VALUE",
    "GodDynastyBot",
    "GodDynastyCommands",
    "NEWS_CHANNEL_ID",
    "NEWS_MARKER_PREFIX",
    "STATUS_MARKER",
    "SystemStatusProvider",
    "TextActivityEvent",
    "VoiceIntervalEvent",
    "VoiceParticipantSnapshot",
    "VoiceStateTracker",
    "build_runtime",
    "build_intents",
    "create_bot",
    "plan_channel_bootstrap",
    "run_bot",
    "run_runtime",
    "validate_discord_startup",
]


if __name__ == "__main__":
    main()

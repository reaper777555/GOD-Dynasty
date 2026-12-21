from __future__ import annotations

from .community_settings import STATE_ROOT

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import time
from collections import Counter, defaultdict, deque
from contextlib import aclosing, suppress
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta
from html import escape
from pathlib import Path
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED, DatabaseError, OperationalError
from typing import Any, Awaitable, Callable, Mapping, Protocol, TypeVar
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from aiohttp.abc import AbstractAccessLogger
from discord import Permissions
from PIL import Image, UnidentifiedImageError

from .activity import ACTIVITY_SCORING_BOUNDS, MARATHON_DAILY_LIMIT_FIELDS, ActivityScoringRules, ActivityService, ActivityTotals
from .applications import (
    ACTIVE_STATUSES,
    APPLICATION_ARCHIVE_DEFAULT_PAGE_SIZE,
    APPLICATION_ARCHIVE_MAX_PAGE_SIZE,
    APPLICATION_ATTACHMENT_PURGE_RETRY_SECONDS,
    MAX_APPLICATION_RETRY_HOURS,
    ActiveApplicationError,
    ApplicationAttachmentClaimError,
    ApplicationAttachmentUnavailableError,
    ApplicationAuditEvent,
    ApplicationConflictError,
    ApplicationDecisionPermissionError,
    ApplicationNotFoundError,
    ApplicationRecord,
    ApplicationRetryPolicy,
    ApplicationRetryError,
    ApplicationService,
    ApplicationStatus,
    ApplicationWebSubmission,
    InvalidApplicationTransition,
    normalize_archive_query,
)
from .application_delivery import enqueue_candidate_notice_retry, read_application_delivery
from .capture_replay_links import replay_link
from .capture_replays import REPLAY_ID, CaptureReplayStore, ReplayConflict
from .browser_notifications import BrowserNotificationError, BrowserNotificationSettings, BrowserNotifications
from .config import DEFAULT_GUILD_ID, Settings
from .db import Database, retry_sqlite_lock, sqlite_lock_contention
from .discord_access import (
    ACCESS_TOPIC, TASK_BOARD_TOPIC, DiscordMemberNotFound, DiscordUnavailable, DiscordUserNotFound,
    access_versions, can_decide_application, can_review_family_departure, can_review_restricted_return,
    KOLLER_ROLE_ID, can_manage_task_board, observed_site_roles,
)
from .member_return_staff import ReturnReviewAccessDenied, staff_return_dossier
from .member_identity_transfer import identity_transfer_details
from .member_transfer_review import EVENT as MANUAL_TRANSFER_REVIEW
from .discord_ui import APPLICATION_MARKER_PREFIX
from .economy import (
    EconomyError, EconomyService, IdempotencyConflict, InsufficientBalance, InsufficientStock, OrderNotFound, ShopItem,
    ShopItemNotFound, ShopItemUnavailable, ShopOrder, ShopPriceChanged, ShopPurchaseDecline, ShopQuoteRequired,
)
from .miki_marathon_bridge import MikiMarathonBridge
from .points_log import points_log_page
from .points_cancellations import CreditNotFound, cancel_credit
from .event_timeline import EventTimeline
from .family_birthdays import calendar_birthdays
from .family_reports import MANUAL_REPORT_REVISION, FamilyReports, FamilyReportSettings, valid_manual_report_revision
from .family_roster import _local_date, _nickname
from .giveaways import (
    Giveaway, GiveawayAccessDenied, GiveawayClosed, GiveawayConflict, GiveawayError,
    GiveawayNotFound, GiveawayPrizeUnavailable, GiveawayService, GiveawayValidationError,
)
from .knowledge import KNOWLEDGE_GUILD_ID, KnowledgeConflict, KnowledgeInputError, KnowledgeService
from .live_updates import LEADERSHIP_TOPICS, MEMBER_TOPICS, PUBLIC_TOPICS, STAFF_TOPICS, LiveUpdates
from .majestic_bonus import enrich_bonus_participants, money_bonus_key, older_bonus_actions
from .majestic_departure_review import DEPARTURE_REVIEW_API_PATH, DEPARTURE_REVIEW_WEB_PATH
from .majestic_family import JOURNAL_PARTICIPANTS, STATIC_ID, VERIFIED_COLLECTOR_TIMEZONE, present_journal_entries, read_current_snapshot
from .majestic_history import MajesticHistoryFilters, MajesticHistoryStore, normalize_journal_search
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_family_ranks import RANKS_FILE_NAME, read_current_ranks
from .majestic_auctions import AUCTIONS_FILE_NAME, LOT_ID, read_current_auctions
from .majestic_captures import MajesticCaptures
from .majestic_presence import MajesticPresenceStore
from .majestic_recovery_web import MajesticRecoveryWeb, source_requires_login
from .majestic_roster import enrich_roster
from .majestic_roster_links import can_link_roster_member
from .majestic_window import JournalSection, journal_entries_match, latest_complete_money_balance
from .member_identity import MemberIdentity, MemberIdentityConflict, normalize_character_name_parts, normalize_static_id
from .member_return import ReturnCaseConflict, joined_key, load_open_return, visit_matches
from .news import NewsService, NewsValidationError
from .news_sync import MikiNewsBridgeClient, NewsSyncSettings, NewsSyncWorker
from .outbox import APPLICATION_APPROVER_DENIAL_RECEIPTS, APPLICATION_APPROVER_DENIAL_SQL, OutboxService
from .overlay_tags import normalize_overlay_tag
from .raffle import RaffleService
from .security import PersonalDataCipher, PersonalDataError
from .service_status import MikiGameServersClient, ServiceStatusService
from .site_design import SiteDesignConflict, public_design, publish_design, read_design, validate_design
from .support import SupportStore
from .tradehelper_activation_keys import ActivationKeyProblem, activation_key_fields, issue_tradehelper_activation_key
from .tradehelper_issuer import (
    license_directory_request,
    TradeHelperHistoryError,
    TradeHelperIssueError,
    history_page_request,
    issue_request,
    issue_tradehelper_license,
    read_tradehelper_license_history,
)
from .tradehelper_management import ManagementProblem, manage_tradehelper_license, management_fields
from .tradehelper_pairing import (
    PAIRING_TOKEN,
    PairingProblem,
    approve_tradehelper_pairing,
    attach_tradehelper_pairing,
    pairing_id,
    tradehelper_member_pairing,
    tradehelper_pending_pairings,
)
from .tradehelper_pilot import (
    TradeHelperPilotInstaller,
    TradeHelperPilotMetadata,
    load_tradehelper_pilot_metadata,
)
from .web_repository import (
    OAuthStateCapacityError,
    UploadIdempotencyConflict,
    UploadQuotaError,
    WebRepository,
    WebSession,
)


LOGGER = logging.getLogger("god_dynasty.web")
DISCORD_API = "https://discord.com/api/v10"
DISCORD_ROLE_PAGE_SIZE = 1_000
DISCORD_ROLE_MAX_PAGES = 3
DISCORD_ROLE_BATCH_DELAY = 0.1
DISCORD_ROLE_RETRY_DELAY = 5.0
DISCORD_SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")
SESSION_COOKIE = "__Host-god_session"
TRADEHELPER_SESSION_COOKIE = "__Host-god_tradehelper_session"
TRADEHELPER_SESSION_TTL = timedelta(minutes=30)
OAUTH_COOKIE = "__Host-god_oauth"
MAX_JSON_BYTES = 256 * 1024
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MIN_UPLOAD_FREE_BYTES = 1024 * 1024 * 1024
UPLOAD_BODY_TIMEOUT_SECONDS = 20.0
UPLOAD_CLEANUP_SECONDS = 60 * 60
IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
SHOP_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ORDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
MAX_SQLITE_INTEGER = (1 << 63) - 1
MAX_CATALOG_PRICE = 1_000_000
MAX_CATALOG_STOCK = 1_000_000
ANIMATION_MEDIA_DIR = Path(os.getenv("GOD_ANIMATION_MEDIA_DIR", "data/animations")).resolve()
ANIMATION_MEDIA_TYPES = {
    "png": "image/png", "webp": "image/webp", "webm": "video/webm",
    "ogg": "audio/ogg", "mp4": "video/mp4", "mp3": "audio/mpeg",
}


def _expire_host_cookie(response: web.StreamResponse, name: str) -> None:
    """Expire a Secure __Host cookie across supported aiohttp versions."""

    response.set_cookie(
        name,
        "",
        max_age=0,
        expires="Thu, 01 Jan 1970 00:00:00 GMT",
        secure=True,
        httponly=True,
        samesite="Lax",
        path="/",
    )


class RoleResolver(Protocol):
    async def roles_for(self, user_id: str) -> frozenset[int]: ...


@dataclass(frozen=True, slots=True)
class OAuthIdentity:
    user_id: str
    display_name: str
    avatar_url: str
    role_ids: frozenset[int]


@dataclass(frozen=True, slots=True)
class EconomyMutationResult:
    response: Mapping[str, Any]
    status: int
    audit_action: str
    target_type: str
    target_id: str
    audit_detail: Mapping[str, Any]


class SlidingWindowLimiter:
    """Small in-process admission gate backed by an independent global cap."""

    def __init__(
        self,
        *,
        per_client: int,
        global_limit: int,
        window_seconds: float = 60.0,
    ) -> None:
        self.per_client = max(1, int(per_client))
        self.global_limit = max(self.per_client, int(global_limit))
        self.window_seconds = max(1.0, float(window_seconds))
        self._global: deque[float] = deque()
        self._clients: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    async def admit(self, client_key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        async with self._lock:
            while self._global and self._global[0] <= cutoff:
                self._global.popleft()
            for key, events in list(self._clients.items()):
                while events and events[0] <= cutoff:
                    events.popleft()
                if not events:
                    self._clients.pop(key, None)
            events = self._clients.setdefault(client_key, deque())
            if len(self._global) >= self.global_limit or len(events) >= self.per_client:
                return False
            self._global.append(now)
            events.append(now)
            return True


@dataclass(slots=True)
class OAuthAdmission:
    starts: SlidingWindowLimiter
    callbacks: SlidingWindowLimiter
    exchanges: asyncio.Semaphore


def _discord_member_roles(payload: Mapping[str, Any]) -> frozenset[int]:
    roles = payload.get("roles")
    if not isinstance(roles, list) or any(
        not isinstance(role, str) or not DISCORD_SNOWFLAKE.fullmatch(role) for role in roles
    ):
        raise DiscordUnavailable("Discord returned invalid guild roles")
    return frozenset(map(int, roles))


@dataclass(frozen=True, slots=True)
class DiscordGuildMember:
    roles: frozenset[int]
    display_name: str
    bot: bool
    joined_at: str | None = None
    pending: bool = False


_RoleReadResult = TypeVar("_RoleReadResult")


class DiscordClient(RoleResolver):
    """Narrow Discord OAuth/bot REST client that never persists OAuth tokens."""

    def __init__(self, settings: Settings, session: ClientSession, *, database: Database | None = None) -> None:
        self.settings = settings
        self.session = session
        self._database = database
        self._pending_members: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._member_reads: deque[float] = deque()
        self._members_resume_at = 0.0
        self._member_window = 1.05
        self._member_limit = 5
        self._pending_role_batch: asyncio.Task[dict[str, DiscordGuildMember]] | None = None
        self._role_batch_retry_at = 0.0
        self._bot_retry_at = 0.0
        self._member_timeout = ClientTimeout(total=6, connect=3, sock_read=4)
        self._web_roles = observed_site_roles(settings)

    async def exchange(self, code: str, verifier: str, *, tradehelper_only: bool = False) -> OAuthIdentity:
        token: str | None = None
        try:
            async with self.session.post(
                f"{DISCORD_API}/oauth2/token",
                data={
                    "client_id": str(self.settings.discord_client_id),
                    "client_secret": self.settings.discord_client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.settings.discord_redirect_uri,
                    "code_verifier": verifier,
                },
            ) as response:
                payload = await _safe_json(response)
                if response.status != 200:
                    raise DiscordUnavailable(f"Discord OAuth exchange failed ({response.status})")
                token = str(payload.get("access_token") or "")
                if not token:
                    raise DiscordUnavailable("Discord OAuth response has no access token")

            headers = {"Authorization": f"Bearer {token}"}
            if tradehelper_only:
                user_payload = await self._get_json("/users/@me", headers)
                member_payload = {}
            else:
                user_payload, member_payload = await asyncio.gather(
                    self._get_json("/users/@me", headers),
                    self._get_json(
                        f"/users/@me/guilds/{self.settings.guild_id}/member", headers
                    ),
                )
            user_id = str(user_payload.get("id") or "")
            if not DISCORD_SNOWFLAKE.fullmatch(user_id):
                raise DiscordUnavailable("Discord returned an invalid identity")
            nested_user = member_payload.get("user")
            if nested_user is not None and (not isinstance(nested_user, dict) or nested_user.get("id") != user_id):
                raise DiscordUnavailable("Discord returned a different guild member")
            source_user = nested_user if isinstance(nested_user, dict) else user_payload
            display_name = (
                str(member_payload.get("nick") or "").strip()
                or str(source_user.get("global_name") or "").strip()
                or str(source_user.get("username") or "").strip()
                or f"Участник {user_id[-4:]}"
            )[:80]
            avatar_hash = str(source_user.get("avatar") or "").strip()
            avatar_url = (
                f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.webp?size=128"
                if avatar_hash
                else ""
            )
            roles = frozenset() if tradehelper_only else _discord_member_roles(member_payload)
            return OAuthIdentity(user_id, display_name, avatar_url, roles)
        finally:
            if token:
                await self._revoke(token)

    async def roles_for(self, user_id: str) -> frozenset[int]:
        payload = await self.member_for(user_id)
        user = payload.get("user")
        if not isinstance(user, dict) or user.get("id") != user_id:
            raise DiscordUnavailable("Discord returned a different guild member")
        return _discord_member_roles(payload)

    async def _active_member_payload(self, user_id: str) -> dict[str, Any] | None:
        try:
            payload = await self.member_for(user_id)
        except DiscordMemberNotFound:
            return None
        user = payload.get("user")
        if not isinstance(user, dict) or user.get("id") != user_id:
            raise DiscordUnavailable("Discord returned a different guild member")
        return None if user.get("bot") is True else payload

    async def active_member_roles(self, user_id: str) -> frozenset[int] | None:
        payload = await self._active_member_payload(user_id)
        return None if payload is None else _discord_member_roles(payload)

    async def active_application_membership(self, user_id: str) -> tuple[frozenset[int], str | None] | None:
        payload = await self._active_member_payload(user_id)
        if payload is None or payload.get("pending") is True:
            return None
        return _discord_member_roles(payload), joined_key(payload.get("joined_at"))

    async def roles_for_read(self, user_id: str) -> frozenset[int]:
        """Share an in-flight live lookup across users of ordinary read routes."""
        member = (await self._guild_role_members()).get(user_id)
        return member.roles if member is not None else frozenset()

    async def roster_members(self) -> dict[str, DiscordGuildMember]:
        return await self._guild_role_members()

    async def application_ticket_visible(self, channel_id: int, application_id: str, applicant_id: str) -> bool:
        """Check the bound channel again before revealing its link to the candidate."""
        token = self.settings.discord_token
        if not token or time.monotonic() < self._bot_retry_at:
            return False
        try:
            channel, member = await asyncio.gather(
                self._get_json(f"/channels/{channel_id}", {"Authorization": f"Bot {token}"}, timeout=self._member_timeout),
                self._active_member_payload(applicant_id),
            )
        except (DiscordUnavailable, DiscordUserNotFound, DiscordMemberNotFound):
            return False
        guild_id = str(self.settings.guild_id)
        if (member is None or channel.get("id") != str(channel_id) or channel.get("guild_id") != guild_id
                or channel.get("type") != 0 or channel.get("parent_id") != str(self.settings.applications_category_id)
                or channel.get("topic") != f"{APPLICATION_MARKER_PREFIX}{application_id};APPLICANT_ID={applicant_id}"):
            return False
        rules = channel.get("permission_overwrites")
        if not isinstance(rules, list):
            return False
        staff_roles = {str(item) for item in self.settings.recruiter_role_ids | self.settings.leadership_role_ids}
        trusted_members = {applicant_id, str(self.settings.discord_client_id), *map(str, self.settings.superadmin_user_ids)}
        applicant_allowed = everyone_denied = False
        seen: set[tuple[int, str]] = set()
        try:
            for rule in rules:
                kind, target_id = rule["type"], rule["id"]
                if type(kind) is not int or kind not in (0, 1) or not isinstance(target_id, str):
                    return False
                if not DISCORD_SNOWFLAKE.fullmatch(target_id):
                    return False
                identity = (kind, target_id)
                if identity in seen:
                    return False
                seen.add(identity)
                allowed = Permissions(int(rule["allow"])).view_channel
                denied = Permissions(int(rule["deny"])).view_channel
                if identity == (0, guild_id):
                    everyone_denied = denied and not allowed
                if identity == (1, applicant_id):
                    applicant_allowed = allowed and not denied
                if allowed and identity[1] not in (staff_roles if identity[0] == 0 else trusted_members):
                    return False
        except (KeyError, TypeError, ValueError):
            return False
        return everyone_denied and applicant_allowed

    async def economy_family_ids(self) -> tuple[int, ...]:
        members = await self._guild_role_members()
        return tuple(sorted(
            int(user_id) for user_id, member in members.items()
            if not member.bot and self.settings.member_role_id in member.roles
        ))

    async def _giveaway_guild_list(self, resource: str, headers: Mapping[str, str]) -> list[dict[str, Any]]:
        async with self.session.get(
            f"{DISCORD_API}/guilds/{self.settings.guild_id}/{resource}", headers=headers, timeout=self._member_timeout,
        ) as response:
            if response.status != 200:
                raise DiscordUnavailable("Discord guild channels are unavailable")
            rows = await response.json(content_type=None)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise DiscordUnavailable("Discord returned an invalid guild list")
        return rows

    async def guild_role_names(self) -> dict[int, str]:
        token = self.settings.discord_token
        if not token or time.monotonic() < self._bot_retry_at:
            raise DiscordUnavailable("Discord role names are unavailable")
        try:
            rows = await self._giveaway_guild_list("roles", {"Authorization": f"Bot {token}"})
        except (ClientError, TimeoutError, ValueError, TypeError) as error:
            raise DiscordUnavailable("Discord role names are unavailable") from error
        return {
            int(row["id"]): row["name"].strip()[:100] for row in rows
            if isinstance(row.get("id"), str) and DISCORD_SNOWFLAKE.fullmatch(row["id"])
            and isinstance(row.get("name"), str) and row["name"].strip()
        }

    async def interview_voice_options(self) -> list[dict[str, str]]:
        from .application_interview import interview_voice_allowed

        token = self.settings.discord_token
        if not token or time.monotonic() < self._bot_retry_at:
            raise DiscordUnavailable("Discord interview channels are unavailable")
        try:
            rows = await self._giveaway_guild_list("channels", {"Authorization": f"Bot {token}"})
        except (ClientError, TimeoutError, ValueError, TypeError) as error:
            raise DiscordUnavailable("Discord interview channels are unavailable") from error
        selected = []
        for row in rows:
            channel_id, parent_id, name = row.get("id"), row.get("parent_id"), row.get("name")
            if (row.get("type") not in (2, 13) or row.get("guild_id") not in (None, str(self.settings.guild_id))
                    or not isinstance(name, str) or not isinstance(channel_id, str)
                    or not DISCORD_SNOWFLAKE.fullmatch(channel_id)):
                continue
            category_id = int(parent_id) if isinstance(parent_id, str) and DISCORD_SNOWFLAKE.fullmatch(parent_id) else None
            if interview_voice_allowed(self.settings, int(channel_id), name, category_id):
                selected.append({"id": channel_id, "name": name})
        return sorted(selected, key=lambda channel: (channel["name"].casefold(), channel["id"]))

    async def giveaway_channels(self) -> list[dict[str, str]]:
        token = self.settings.discord_token
        if not token or time.monotonic() < self._bot_retry_at:
            raise DiscordUnavailable("Discord guild channels are unavailable")
        headers = {"Authorization": f"Bot {token}"}
        try:
            rows, role_rows, bot_user = await asyncio.gather(
                self._giveaway_guild_list("channels", headers), self._giveaway_guild_list("roles", headers),
                self._get_json("/users/@me", headers, timeout=self._member_timeout),
            )
            bot_id = str(bot_user.get("id", ""))
            if not DISCORD_SNOWFLAKE.fullmatch(bot_id) or bot_user.get("bot") is not True:
                raise DiscordUnavailable("Discord did not confirm the bot identity")
            bot_member = await self.member_for(bot_id)
            bot_roles = {str(role_id) for role_id in _discord_member_roles(bot_member)}
            roles = {str(row["id"]): int(row["permissions"]) for row in role_rows}
            everyone = str(self.settings.guild_id)
            family = str(self.settings.member_role_id)
            if everyone not in roles or family not in roles or family == everyone:
                raise DiscordUnavailable("Discord did not confirm the GOD family role")
            return _publishable_giveaway_channels(rows, roles, everyone, family, bot_id, bot_roles)
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError) as error:
            raise DiscordUnavailable("Discord guild channels are unavailable") from error

    async def member_giveaway_channels(self, user_id: str, channel_ids: set[int]) -> set[int] | None:
        access = await self.member_giveaway_access(user_id, channel_ids)
        return access[0] if access is not None else None

    async def member_giveaway_access(
        self, user_id: str, channel_ids: set[int],
    ) -> tuple[set[int], datetime | None] | None:
        token = self.settings.discord_token
        if not token or time.monotonic() < self._bot_retry_at:
            raise DiscordUnavailable("Discord guild channels are unavailable")
        headers = {"Authorization": f"Bot {token}"}
        everyone = str(self.settings.guild_id)
        candidates = {str(channel_id) for channel_id in channel_ids}

        async def load() -> tuple[set[int], datetime | None] | None:
            member = await self._active_member_payload(user_id)
            if member is None:
                return None
            member_roles = _discord_member_roles(member)
            if self.settings.member_role_id not in member_roles:
                return None
            rows, guild = await asyncio.gather(
                self._giveaway_guild_list("channels", headers),
                self._get_json(f"/guilds/{everyone}", headers, timeout=self._member_timeout),
            )
            owner, role_rows = guild.get("owner_id"), guild.get("roles")
            if (guild.get("id") != everyone or not isinstance(owner, str) or not DISCORD_SNOWFLAKE.fullmatch(owner)
                    or not isinstance(role_rows, list)):
                raise DiscordUnavailable("Discord did not confirm the giveaway channel permissions")
            roles = {str(row["id"]): int(row["permissions"]) for row in role_rows}
            role_ids = {str(role_id) for role_id in member_roles}
            if (everyone not in roles or self.settings.member_role_id == self.settings.guild_id
                    or not role_ids <= roles.keys() or any(value < 0 for value in roles.values())):
                raise DiscordUnavailable("Discord did not confirm the giveaway channel permissions")
            visible = set()
            for row in rows:
                channel_id = row.get("id")
                if (not isinstance(channel_id, str) or channel_id not in candidates
                        or row.get("type") not in (0, 5) or row.get("guild_id") not in (None, everyone)):
                    continue
                if not isinstance(row.get("permission_overwrites"), list):
                    raise DiscordUnavailable("Discord did not confirm the giveaway channel overwrites")
                if user_id == owner or _giveaway_channel_permissions(row, roles, everyone, role_ids, user_id).view_channel:
                    visible.add(int(channel_id))
            raw_joined_at = member.get("joined_at")
            joined_at = None
            if isinstance(raw_joined_at, str):
                try:
                    parsed = datetime.fromisoformat(raw_joined_at)
                    if parsed.utcoffset() is not None:
                        joined_at = parsed
                except ValueError:
                    pass
            return visible, joined_at

        try:
            return await self._verified_role_read(load, user_id=user_id)
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError) as error:
            raise DiscordUnavailable("Discord guild channels are unavailable") from error

    async def task_board_assignees(self) -> list[dict[str, str]]:
        members = await self._guild_role_members()
        people = [
            {"user_id": user_id, "display_name": member.display_name}
            for user_id, member in members.items()
            if not member.bot and can_manage_task_board(self.settings, user_id, member.roles)
        ]
        return sorted(people, key=lambda item: (item["display_name"].casefold(), item["user_id"]))

    async def task_board_assignee(self, user_id: str) -> str | None:
        member = (await self._guild_role_members()).get(user_id)
        if member is not None and not member.bot and can_manage_task_board(self.settings, user_id, member.roles):
            return member.display_name
        return None

    async def _guild_role_members(self) -> dict[str, DiscordGuildMember]:
        pending = self._pending_role_batch
        if pending is None or pending.done():
            token = self.settings.discord_token
            if not token or time.monotonic() < max(self._role_batch_retry_at, self._bot_retry_at):
                raise DiscordUnavailable("Discord role verification is unavailable")
            pending = asyncio.create_task(self._verified_role_read(lambda: self._load_role_batch(token)))
            self._pending_role_batch = pending
            pending.add_done_callback(self._role_batch_finished)
        return await asyncio.shield(pending)

    async def _role_read_revision(self, database: Database, user_id: str | None) -> int | tuple[int, int]:
        guild_id = self.settings.guild_id
        if user_id is not None:
            return (await access_versions(database, guild_id, (user_id,)))[user_id]
        # Every committed change advances one counter in this guild.
        return int(await database.fetchval(
            "SELECT COALESCE(SUM(revision), 0) FROM discord_access_revisions WHERE guild_id = ?", (guild_id,),
        ))

    async def _verified_role_read(
        self, load: Callable[[], Awaitable[_RoleReadResult]], *, user_id: str | None = None,
    ) -> _RoleReadResult:
        database = self._database
        if database is None:
            return await load()
        try:
            async with asyncio.timeout(12):
                for _ in range(2):
                    before = await self._role_read_revision(database, user_id)
                    try:
                        result = await load()
                    except DiscordMemberNotFound:
                        if before == await self._role_read_revision(database, user_id):
                            raise
                    else:
                        if before == await self._role_read_revision(database, user_id):
                            return result
        except (DatabaseError, TimeoutError) as error:
            raise DiscordUnavailable("Discord role verification is unavailable") from error
        raise DiscordUnavailable("Discord access changed during role verification")

    async def _load_role_batch(self, token: str) -> dict[str, DiscordGuildMember]:
        await asyncio.sleep(DISCORD_ROLE_BATCH_DELAY)
        if time.monotonic() < max(self._role_batch_retry_at, self._bot_retry_at):
            raise DiscordUnavailable("Discord role verification is unavailable")
        members: dict[str, DiscordGuildMember] = {}
        after = 0
        try:
            async with asyncio.timeout(6):
                for _ in range(DISCORD_ROLE_MAX_PAGES):
                    rows = await self._read_guild_role_page(token, after)
                    for member in rows:
                        if not isinstance(member, dict):
                            raise DiscordUnavailable("Discord returned an invalid guild member")
                        user = member.get("user")
                        user_id = user.get("id") if isinstance(user, dict) else None
                        if (
                            not isinstance(user_id, str) or not DISCORD_SNOWFLAKE.fullmatch(user_id)
                            or int(user_id) <= after or user_id in members
                        ):
                            raise DiscordUnavailable("Discord returned an invalid guild member")
                        display_name = next(
                            (value.strip() for value in (member.get("nick"), user.get("global_name"), user.get("username"))
                             if isinstance(value, str) and value.strip()),
                            f"Участник {user_id[-4:]}",
                        )[:80]
                        joined_at = member.get("joined_at")
                        members[user_id] = DiscordGuildMember(
                            self._web_roles & _discord_member_roles(member), display_name, user.get("bot") is True,
                            joined_at if isinstance(joined_at, str) else None,
                            pending=member.get("pending") is True,
                        )
                    if len(rows) < DISCORD_ROLE_PAGE_SIZE:
                        return members
                    after = max(int(member["user"]["id"]) for member in rows)
                raise DiscordUnavailable("Discord role verification exceeded its pagination limit")
        except (ClientError, TimeoutError, ValueError, DiscordUnavailable) as exc:
            self._role_batch_retry_at = max(self._role_batch_retry_at, time.monotonic() + DISCORD_ROLE_RETRY_DELAY)
            raise DiscordUnavailable("Discord role verification is unavailable") from exc

    async def _read_guild_role_page(self, token: str, after: int) -> list[Any]:
        async with self.session.get(
            f"{DISCORD_API}/guilds/{self.settings.guild_id}/members",
            params={"limit": DISCORD_ROLE_PAGE_SIZE, "after": after},
            headers={"Authorization": f"Bot {token}"},
            timeout=self._member_timeout,
        ) as response:
            if response.status == 429:
                payload = await _safe_json(response)
                delay = DISCORD_ROLE_RETRY_DELAY
                for value in (response.headers.get("Retry-After"), payload.get("retry_after")):
                    try:
                        parsed = float(value)
                    except (ValueError, TypeError):
                        continue
                    if math.isfinite(parsed):
                        delay = max(delay, parsed)
                self._role_batch_retry_at = time.monotonic() + delay
                if payload.get("global") is True or response.headers.get("X-RateLimit-Scope") == "global":
                    self._bot_retry_at = self._role_batch_retry_at
            if response.status != 200:
                raise DiscordUnavailable(f"Discord guild member list failed ({response.status})")
            rows = await response.json(content_type=None)
        if not isinstance(rows, list) or len(rows) > DISCORD_ROLE_PAGE_SIZE:
            raise DiscordUnavailable("Discord returned an invalid guild member list")
        return rows

    def _role_batch_finished(self, task: asyncio.Task[dict[str, DiscordGuildMember]]) -> None:
        if self._pending_role_batch is task:
            self._pending_role_batch = None
        if not task.cancelled():
            task.exception()

    async def member_for(self, user_id: str) -> dict[str, Any]:
        token = self.settings.discord_token
        if not token or time.monotonic() < self._bot_retry_at:
            raise DiscordUnavailable("Discord role verification is unavailable")
        pending = self._pending_members.get(user_id)
        if pending is None or pending.done():
            pending = asyncio.create_task(self._verified_role_read(
                lambda: self._read_member(user_id, token), user_id=user_id,
            ))
            self._pending_members[user_id] = pending
            pending.add_done_callback(lambda task: self._member_lookup_finished(user_id, task))
        return await asyncio.shield(pending)

    async def _read_member(self, user_id: str, token: str) -> dict[str, Any]:
        if time.monotonic() < self._bot_retry_at:
            raise DiscordUnavailable("Discord role verification is unavailable")
        return await self._get_json(
            f"/guilds/{self.settings.guild_id}/members/{user_id}",
            {"Authorization": f"Bot {token}"},
            timeout=self._member_timeout,
        )

    async def _member_slot(self) -> None:
        # All individual member lookups in the guild share one Discord bucket.
        # Reserve a slot without yielding so parallel readers cannot all take the last one.
        while True:
            now = time.monotonic()
            while self._member_reads and self._member_reads[0] + self._member_window <= now:
                self._member_reads.popleft()
            resume = max(self._members_resume_at, self._bot_retry_at)
            if len(self._member_reads) >= self._member_limit:
                resume = max(resume, self._member_reads[0] + self._member_window)
            if resume <= now:
                self._member_reads.append(now)
                return
            if resume - now > 3:
                raise DiscordUnavailable("Discord member lookup paused")
            await asyncio.sleep(resume - now)

    def _member_backoff(self, response, payload) -> None:
        headers = getattr(response, "headers", {})
        try:
            self._member_limit = max(1, min(5, int(headers.get("X-RateLimit-Limit", self._member_limit))))
        except (ValueError, TypeError):
            pass
        limited = response.status == 429
        if not limited and headers.get("X-RateLimit-Remaining") != "0":
            return
        values = [headers.get("X-RateLimit-Reset-After")]
        if limited:
            values.extend((headers.get("Retry-After"), payload.get("retry_after")))
        wait = 0.0
        for value in values:
            try:
                seconds = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(seconds):
                wait = max(wait, seconds)
        resume = time.monotonic() + (wait or self._member_window) + 0.06
        self._members_resume_at = max(self._members_resume_at, resume)
        if limited and (payload.get("global") or headers.get("X-RateLimit-Scope") == "global"):
            self._bot_retry_at = max(self._bot_retry_at, resume)

    def _member_lookup_finished(self, user_id: str, task: asyncio.Task[dict[str, Any]]) -> None:
        if self._pending_members.get(user_id) is task:
            del self._pending_members[user_id]
        if not task.cancelled():
            task.exception()

    async def _get_json(
        self, path: str, headers: Mapping[str, str], *, timeout: ClientTimeout | None = None,
    ) -> dict[str, Any]:
        member_read = path.startswith(f"/guilds/{self.settings.guild_id}/members/")
        try:
            for attempt in range(3):
                if member_read:
                    await self._member_slot()
                async with self.session.get(
                    f"{DISCORD_API}{path}", headers=headers, timeout=timeout or self.session.timeout,
                ) as response:
                    payload = await _safe_json(response)
                    if member_read:
                        self._member_backoff(response, payload)
                        if response.status == 429 and attempt < 2:
                            continue
                    if response.status == 404:
                        if payload.get("code") == 10013:
                            raise DiscordUserNotFound("Discord user ID was not found")
                        if payload.get("code") == 10007:
                            raise DiscordMemberNotFound("Discord member no longer belongs to the guild")
                    if response.status != 200 or not isinstance(payload, dict):
                        raise DiscordUnavailable(f"Discord request failed ({response.status})")
                    return payload
        except (ClientError, asyncio.TimeoutError) as exc:
            raise DiscordUnavailable("Discord is temporarily unavailable") from exc

    async def _revoke(self, token: str) -> None:
        try:
            async with self.session.post(
                f"{DISCORD_API}/oauth2/token/revoke",
                data={
                    "client_id": str(self.settings.discord_client_id),
                    "client_secret": self.settings.discord_client_secret,
                    "token": token,
                    "token_type_hint": "access_token",
                },
            ) as response:
                await response.read()
        except (ClientError, asyncio.TimeoutError):
            LOGGER.warning("Discord OAuth token revocation failed")


class RedactedAccessLogger(AbstractAccessLogger):
    """Never log query strings, headers, OAuth codes, states, or cookies."""

    def log(self, request: web.BaseRequest, response: web.StreamResponse, time: float) -> None:
        self.logger.info(
            "%s %s %s %.3fs", request.method, _redacted_path(request.path), response.status, time
        )


def _redacted_path(path: str) -> str:
    for prefix in ("/api/capture-map/room/",):
        if path.startswith(prefix):
            return prefix + "[private]"
    return path


@dataclass(slots=True)
class WebContext:
    settings: Settings
    database: Database
    repository: WebRepository
    economy: EconomyService
    miki_marathon_bridge: MikiMarathonBridge
    giveaways: GiveawayService
    activity: ActivityService
    family_reports: FamilyReports
    majestic_history: MajesticHistoryStore
    majestic_presence: MajesticPresenceStore
    majestic_captures: MajesticCaptures
    capture_replays: CaptureReplayStore
    live_updates: LiveUpdates
    discord: DiscordClient | RoleResolver
    http_session: ClientSession | None
    frontend_dist: Path
    upload_root: Path
    support: SupportStore | None = None
    browser_notifications: BrowserNotifications | None = None
    application_service: Any = None
    raffle_service: Any = None
    news_service: Any = None
    status_service: Any = None
    news_sync_worker: Any = None
    oauth_admission: OAuthAdmission | None = None
    upload_slots: asyncio.Semaphore | None = None
    upload_cleanup_task: asyncio.Task[None] | None = None
    archive_backfill_task: asyncio.Task[None] | None = None
    shared_reads: dict[str, asyncio.Task[bytes]] = field(default_factory=dict)


def _ctx(request: web.Request) -> WebContext:
    return request.app["god_context"]


def _session(request: web.Request) -> WebSession | None:
    value = request.get("god_session")
    return value if isinstance(value, WebSession) else None


def _raw_session(request: web.Request) -> str:
    return str(request.get("god_raw_session") or "")


async def _safe_json(response: Any) -> dict[str, Any]:
    try:
        value = await response.json(content_type=None)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_response(data: Any, *, status: int = 200) -> web.Response:
    return web.json_response(
        data, status=status, dumps=lambda value: json.dumps(value, ensure_ascii=False)
    )


async def _shared_read_response(
    context: WebContext, key: str, load: Callable[[], Awaitable[dict[str, Any]]], *, include_ok: bool = True,
) -> web.Response:
    # Every caller was authorized separately. The source projection is identical
    # for those callers, so bursts share only the in-progress read and encoding.
    pending = context.shared_reads.get(key)
    if pending is None or pending.done():
        async def encode() -> bytes:
            data = await load()
            return json.dumps({"ok": True, **data} if include_ok else data, ensure_ascii=False).encode("utf-8")

        pending = asyncio.create_task(encode())
        context.shared_reads[key] = pending

        def forget(task: asyncio.Task[bytes]) -> None:
            if context.shared_reads.get(key) is task:
                del context.shared_reads[key]
            if not task.cancelled():
                task.exception()

        pending.add_done_callback(forget)
    body = await asyncio.shield(pending)
    return web.Response(body=body, content_type="application/json", headers={"Cache-Control": "private, no-store"})


def _serialize(value: Any) -> Any:
    if is_dataclass(value):
        return {key: _serialize(item) for key, item in asdict(value).items()}
    if isinstance(value, Mapping):
        return {str(key): _serialize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_serialize(item) for item in value]
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    return value


async def _read_json(request: web.Request) -> dict[str, Any]:
    if request.content_length is not None and request.content_length > MAX_JSON_BYTES:
        raise web.HTTPRequestEntityTooLarge(
            max_size=MAX_JSON_BYTES, actual_size=request.content_length
        )
    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType(text="Ожидается JSON.")
    body = bytearray()
    async for chunk in request.content.iter_chunked(64 * 1024):
        size = len(body) + len(chunk)
        if size > MAX_JSON_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_JSON_BYTES, actual_size=size)
        body.extend(chunk)
    try:
        value = json.loads(body.decode(request.charset or "utf-8"))
    except (ValueError, LookupError, RecursionError):
        raise web.HTTPBadRequest(text="Некорректный JSON.") from None
    if not isinstance(value, dict):
        raise web.HTTPBadRequest(text="JSON должен быть объектом.")
    return value


async def _require_login(request: web.Request) -> WebSession:
    session = _session(request)
    if session is None:
        raise web.HTTPUnauthorized(text="Войдите через Discord.")
    return session


async def _session_still_active(request: web.Request, session: WebSession) -> bool:
    current = await _ctx(request).repository.get_session(_raw_session(request), touch=False)
    return bool(current is not None and current.user_id == session.user_id and current.csrf_token == session.csrf_token)


async def _require_session_still_active(request: web.Request, session: WebSession) -> None:
    if not await _session_still_active(request, session):
        raise web.HTTPUnauthorized(text="Войдите через Discord.")


async def _fresh_roles(
    request: web.Request, session: WebSession, *, remember: bool = True,
) -> frozenset[int]:
    try:
        roles = await _ctx(request).discord.roles_for(session.user_id)
    except DiscordUnavailable as exc:
        await _require_session_still_active(request, session)
        raise web.HTTPServiceUnavailable(text="Не удалось проверить роли Discord.") from exc
    if remember and roles != session.role_ids:
        try:
            active = await _ctx(request).repository.update_session_roles(_raw_session(request), roles)
        except OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", None)
            locked = (code & 0xFF in {SQLITE_BUSY, SQLITE_LOCKED} if code is not None
                      else str(exc) in {"database is locked", "database table is locked"})
            if not locked:
                raise
            active = await _session_still_active(request, session)
        if not active:
            raise web.HTTPUnauthorized(text="Войдите через Discord.")
    else:
        await _require_session_still_active(request, session)
    return roles


def _is_tech_support_agent(settings: Settings, roles: frozenset[int]) -> bool:
    return bool(roles & settings.tech_support_agent_role_ids)


def _has_full_site_access(settings: Settings, user_id: str, roles: frozenset[int]) -> bool:
    return int(user_id) in settings.superadmin_user_ids or _is_tech_support_agent(settings, roles)


def _can_manage_application_cooldown(settings: Settings, user_id: str, roles: frozenset[int]) -> bool:
    return int(user_id) in settings.superadmin_user_ids or bool(roles & settings.leadership_role_ids)


def _has_member_site_access(settings: Settings, roles: frozenset[int]) -> bool:
    return settings.member_role_id in roles or _is_tech_support_agent(settings, roles)


def _has_regular_site_access(settings: Settings, roles: frozenset[int]) -> bool:
    return _has_member_site_access(settings, roles) or bool(roles & settings.staff_role_ids)


def _has_member_support_access(settings: Settings, user_id: str, roles: frozenset[int]) -> bool:
    return _has_regular_site_access(settings, roles) or int(user_id) in settings.superadmin_user_ids


def _has_replay_access(settings: Settings, roles: frozenset[int]) -> bool:
    return KOLLER_ROLE_ID in roles or bool(roles & settings.staff_role_ids) or _is_tech_support_agent(settings, roles)


def _is_support_page(path: str) -> bool:
    return path == "/dashboard/support" or path.startswith("/dashboard/support/")


def _is_departure_review_page(path: str) -> bool:
    clean = path.rstrip("/")
    parent, _, review_id = clean.rpartition("/")
    return clean == DEPARTURE_REVIEW_WEB_PATH or bool(
        parent == DEPARTURE_REVIEW_WEB_PATH and DISCORD_SNOWFLAKE.fullmatch(review_id)
    )


def _is_tradehelper_activation_path(path: str) -> bool:
    prefix = "/dashboard/tradehelper/connect/"
    if not path.startswith(prefix):
        return False
    try:
        pairing_id(path[len(prefix):])
    except ValueError:
        return False
    return True


async def _active_discord_member_roles(request: web.Request, user_id: str) -> frozenset[int] | None:
    resolver = getattr(_ctx(request).discord, "active_member_roles", None)
    if resolver is None:
        return None
    try:
        return await resolver(user_id)
    except DiscordUnavailable as exc:
        raise web.HTTPServiceUnavailable(text="Не удалось подтвердить участие в Discord.") from exc


async def _roles_for_read(
    request: web.Request, session: WebSession, *, management: bool = False, remember: bool = False,
) -> frozenset[int]:
    context = _ctx(request)
    batch_lookup = getattr(context.discord, "roles_for_read", None)
    if batch_lookup is None:
        return await _fresh_roles(request, session, remember=remember)
    settings = context.settings
    staff_roles = (
        settings.staff_role_ids | settings.leadership_role_ids | settings.economy_admin_role_ids
        | settings.tech_support_agent_role_ids | {KOLLER_ROLE_ID}
    )
    if management and (session.role_ids & staff_roles or int(session.user_id) in settings.superadmin_user_ids):
        return await _fresh_roles(request, session, remember=remember)
    try:
        roles = await batch_lookup(session.user_id)
    except DiscordUnavailable as exc:
        await _require_session_still_active(request, session)
        raise web.HTTPServiceUnavailable(text="Не удалось проверить роли Discord.") from exc
    if management and roles & staff_roles:
        return await _fresh_roles(request, session, remember=remember)
    await _require_session_still_active(request, session)
    return roles


async def _require_member(
    request: web.Request, *, remember_roles: bool = True, batch_read: bool = False,
) -> tuple[WebSession, frozenset[int]]:
    session = await _require_login(request)
    if batch_read:
        roles = await _roles_for_read(request, session)
    else:
        roles = await _fresh_roles(request, session, remember=remember_roles)
    context = _ctx(request)
    if context.settings.member_role_id in roles and await load_open_return(
        context.database, context.settings.guild_id, int(session.user_id),
    ) is not None:
        roles = roles - {context.settings.member_role_id}
    if not _has_member_site_access(context.settings, roles):
        raise web.HTTPForbidden(text="Основная роль семьи больше не активна.")
    return session, roles


async def _require_staff(
    request: web.Request, *, leadership: bool = False, batch_read: bool = False
) -> tuple[WebSession, frozenset[int]]:
    session = await _require_login(request)
    if batch_read:
        roles = await _roles_for_read(request, session)
    else:
        roles = await _fresh_roles(request, session)
    settings = _ctx(request).settings
    superadmin = _has_full_site_access(settings, session.user_id, roles)
    allowed_roles = (
        getattr(settings, "leadership_role_ids", settings.staff_role_ids)
        if leadership
        else settings.staff_role_ids
    )
    if not (bool(roles & allowed_roles) or superadmin):
        raise web.HTTPForbidden(text="Недостаточно прав.")
    return session, roles


def _majestic_recovery_owner_session(request: web.Request) -> WebSession:
    session = _session(request)
    if session is None:
        raise web.HTTPUnauthorized(text="Войдите через Discord.")
    owner_id = _ctx(request).settings.majestic_recovery_owner_id
    if owner_id is None or session.user_id != str(owner_id):
        raise web.HTTPForbidden(text="Недостаточно прав.")
    return session


async def _require_majestic_recovery_owner(request: web.Request) -> WebSession:
    session = _majestic_recovery_owner_session(request)
    context = _ctx(request)
    current = await context.repository.get_session(_raw_session(request), touch=False)
    if current is None or current.user_id != session.user_id:
        raise web.HTTPUnauthorized(text="Войдите через Discord.")
    roles = await _fresh_roles(request, current, remember=False)
    if not roles & context.settings.staff_role_ids:
        raise web.HTTPForbidden(text="Недостаточно прав.")
    return current


async def _require_economy_admin(
    request: web.Request,
) -> tuple[WebSession, frozenset[int]]:
    """Require the deliberately narrow economy mutation permission."""

    session = await _require_login(request)
    roles = await _fresh_roles(request, session)
    settings = _ctx(request).settings
    superadmin = _has_full_site_access(settings, session.user_id, roles)
    if not (roles & settings.economy_admin_role_ids or superadmin):
        raise web.HTTPForbidden(
            text="Управление баллами доступно только лидеру и заместителю."
        )
    return session, roles


def _trusted_origin(request: web.Request) -> bool:
    public = urlsplit(_ctx(request).settings.public_base_url)
    expected = f"{public.scheme}://{public.netloc}".lower()
    origin = str(request.headers.get("Origin") or "").rstrip("/").lower()
    referer = str(request.headers.get("Referer") or "").lower()
    return secrets.compare_digest(origin, expected) or referer.startswith(expected + "/")


async def _require_csrf(
    request: web.Request, session: WebSession | None = None
) -> WebSession:
    current = session or await _require_login(request)
    supplied = str(request.headers.get("X-CSRF-Token") or "")
    if not supplied or not secrets.compare_digest(supplied, current.csrf_token):
        raise web.HTTPForbidden(text="Защитный токен устарел.")
    if not _trusted_origin(request):
        raise web.HTTPForbidden(text="Источник запроса не подтверждён.")
    return current


def _idempotency_key(request: web.Request) -> str:
    value = str(request.headers.get("Idempotency-Key") or "")
    if not IDEMPOTENCY_RE.fullmatch(value):
        raise web.HTTPBadRequest(text="Некорректный Idempotency-Key.")
    return value


def _required_bounded_text(
    value: object, *, field: str, maximum: int
) -> str:
    if not isinstance(value, str):
        raise web.HTTPBadRequest(text=f"Поле {field} должно быть строкой.")
    clean = value.strip()
    if not clean or len(clean) > maximum:
        raise web.HTTPBadRequest(
            text=f"Поле {field} должно содержать от 1 до {maximum} символов."
        )
    return clean


def _optional_bounded_text(value: object, *, field: str, maximum: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > maximum:
        raise web.HTTPBadRequest(text=f"Поле {field} не должно превышать {maximum} символов.")
    return value.strip()


def _bounded_integer(
    value: object, *, field: str, minimum: int, maximum: int
) -> int:
    if isinstance(value, bool):
        raise web.HTTPBadRequest(text=f"Поле {field} должно быть целым числом.") from None
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        clean = value.strip()
        if len(clean) > 20 or not re.fullmatch(r"-?(?:0|[1-9][0-9]*)", clean):
            raise web.HTTPBadRequest(
                text=f"Поле {field} должно быть целым числом."
            )
        try:
            parsed = int(clean)
        except (ValueError, OverflowError):
            raise web.HTTPBadRequest(
                text=f"Поле {field} должно быть целым числом."
            ) from None
    else:
        raise web.HTTPBadRequest(text=f"Поле {field} должно быть целым числом.")
    if parsed < minimum or parsed > maximum:
        raise web.HTTPBadRequest(
            text=f"Поле {field} должно быть от {minimum} до {maximum}."
        )
    return parsed


def _strict_boolean(value: object, *, field: str) -> bool:
    if not isinstance(value, bool):
        raise web.HTTPBadRequest(text=f"Поле {field} должно быть true или false.")
    return value


def _economy_request_hash(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


async def _execute_economy_mutation(
    request: web.Request,
    session: WebSession,
    *,
    route_key: str,
    normalized_request: Mapping[str, Any],
    mutate: Callable[[Any], Awaitable[EconomyMutationResult]],
) -> web.Response:
    context = _ctx(request)
    if context.settings.shadow_mode:
        raise web.HTTPConflict(text="Экономические изменения отключены во время shadow mode.")
    idempotency_key = _idempotency_key(request)
    request_hash = _economy_request_hash(normalized_request)
    response_payload: Mapping[str, Any]
    response_status: int
    async with context.database.transaction() as connection:
        receipt = await context.repository.economy_mutation_receipt(
            actor_user_id=session.user_id,
            route_key=route_key,
            idempotency_key=idempotency_key,
            connection=connection,
        )
        if receipt is not None:
            if not secrets.compare_digest(str(receipt["request_hash"]), request_hash):
                raise IdempotencyConflict(
                    "Idempotency-Key уже использован для другой экономической операции"
                )
            response_payload = receipt["response"]
            response_status = int(receipt["status_code"])
        else:
            result = await mutate(connection)
            response_payload = dict(result.response)
            response_status = int(result.status)
            audit_event_id = await context.repository.audit(
                actor_user_id=session.user_id,
                action=result.audit_action,
                target_type=result.target_type,
                target_id=result.target_id,
                detail=result.audit_detail,
                connection=connection,
            )
            await context.repository.save_economy_mutation_receipt(
                actor_user_id=session.user_id,
                route_key=route_key,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                response=response_payload,
                status_code=response_status,
                audit_event_id=audit_event_id,
                connection=connection,
            )
    return _json_response(response_payload, status=response_status)


def _rate_limit_client(request: web.Request) -> str:
    """Use Caddy's overwritten client IP only for a loopback proxy peer."""

    peer_raw = str(request.remote or "").strip()
    try:
        peer = ipaddress.ip_address(peer_raw)
    except ValueError:
        peer = None
    candidate = peer_raw
    if peer is not None and peer.is_loopback:
        forwarded = str(request.headers.get("X-Real-IP") or "").strip()
        try:
            candidate = str(ipaddress.ip_address(forwarded))
        except ValueError:
            candidate = str(peer)
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return "unknown"
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


async def _oauth_admit(request: web.Request, *, callback: bool) -> OAuthAdmission:
    admission = _ctx(request).oauth_admission
    if admission is None:
        raise web.HTTPServiceUnavailable(text="OAuth временно недоступен.")
    limiter = admission.callbacks if callback else admission.starts
    if not await limiter.admit(_rate_limit_client(request)):
        raise web.HTTPTooManyRequests(
            text="Слишком много попыток входа. Повторите через минуту.",
            headers={"Retry-After": "60"},
        )
    return admission


def _is_api_path(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


@web.middleware
async def error_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    try:
        return await handler(request)
    except web.HTTPException as exc:
        if _is_api_path(request.path) or request.path in {"/healthz", "/readyz"}:
            response = _json_response(
                {"ok": False, "error": str(exc.text or exc.reason or "Ошибка запроса")},
                status=exc.status,
            )
            activation_key_path = (request.path.startswith("/api/staff/tradehelper/licenses/")
                                   and request.path.endswith("/activation-key"))
            response.headers["Cache-Control"] = "private, no-store" if activation_key_path else "no-store"
            for name in ("Retry-After", "Allow"):
                if name in exc.headers:
                    response.headers[name] = exc.headers[name]
            return response
        raise
    except EconomyError as exc:
        return _json_response({"ok": False, "error": str(exc)}, status=409)
    except NewsValidationError as exc:
        return _json_response({"ok": False, "error": str(exc)}, status=400)
    except Exception as exc:
        if isinstance(exc, OperationalError) and sqlite_lock_contention(exc):
            resource = request.match_info.route.resource
            LOGGER.warning(
                "GOD web storage busy: %s %s",
                request.method, resource.canonical if resource is not None else "[unmatched route]",
            )
            response = _json_response(
                {"ok": False, "error": "Хранилище временно занято. Повторите попытку через несколько секунд."},
                status=503,
            )
            response.headers["Cache-Control"] = "no-store"
            response.headers["Retry-After"] = "5"
            return response
        LOGGER.exception("Unhandled request: %s %s", request.method, _redacted_path(request.path))
        return _json_response(
            {"ok": False, "error": "Внутренняя ошибка сервиса."}, status=500
        )


@web.middleware
async def session_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    match = request.match_info
    route = match.handler
    if route in (spa, api_capture_map) or (_is_api_path(request.path) and match.http_exception is not None):
        return await handler(request)
    tradehelper_route = route in (api_public_tradehelper_session, api_tradehelper_member_pairing,
                                  api_tradehelper_confirm_pairing)
    request["god_session"] = None
    if not _ctx(request).settings.discord_enabled:
        request["god_raw_session"] = ""
        return await handler(request)
    if tradehelper_route:
        raw, scoped = await _tradehelper_scoped_session(request)
        if scoped is not None:
            request["god_raw_session"] = raw
            request["god_session"] = scoped
            request["god_tradehelper_session"] = True
            return await handler(request)
    raw = str(request.cookies.get(SESSION_COOKIE) or "")
    request["god_raw_session"] = raw
    if raw:
        repository = _ctx(request).repository
        if request.match_info.handler is api_me:
            profile = await repository.get_session_profile(raw)
            if profile is not None:
                session, score, wallet = profile
                request["god_session"] = session
                request["god_profile_balances"] = {"score": score, "wallet": wallet}
        else:
            request["god_session"] = await repository.get_session(raw, touch=False)
        session = _session(request)
        path = request.path
        if session is not None and session.support_static_only and path.startswith("/api/capture-map/room"):
            raise web.HTTPForbidden(text="Для показа нужна сессия участника семьи.")
        if session is not None and session.support_static_only and not tradehelper_route and path.startswith("/api/") and not (
            path in {"/api/me", "/api/auth/logout", "/api/live/events", "/api/me/support", "/api/me/application", DEPARTURE_REVIEW_API_PATH}
            or (request.query.get("scope") == "application" and path in {"/api/me/notifications", "/api/me/notifications/devices"})
            or path.startswith(("/api/public/", "/api/me/support/", DEPARTURE_REVIEW_API_PATH + "/"))
            # These handlers independently require fresh Discord roles, including
            # for a replay-only session without dashboard access.
            or request.match_info.handler in (
                admin_capture_replays, admin_capture_replay, admin_capture_replay_logs,
                admin_capture_replay_identity, admin_capture_replay_feedback, admin_capture_replay_player,
            )
        ):
            roles = await _active_discord_member_roles(request, session.user_id)
            if roles is None or not _has_regular_site_access(_ctx(request).settings, roles):
                raise web.HTTPForbidden(text="Заявителю доступно его обращение на исправление Static ID.")
            await _require_session_still_active(request, session)
    return await handler(request)


async def _tradehelper_scoped_session(request: web.Request) -> tuple[str, WebSession | None]:
    raw = str(request.cookies.get(TRADEHELPER_SESSION_COOKIE) or "")
    if not raw:
        return "", None
    return raw, await _ctx(request).repository.get_session(raw, touch=False, tradehelper_only=True)


@web.middleware
async def security_headers_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    response = await handler(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()"
    )
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    local_image_preview = response.status == 200 and response.content_type == "text/html" and (
        request.path in {"/marketplace", "/guides", "/guides.html", "/animations", "/animations.html",
                         "/capture-map", "/capture-map.html"}
        or request.path.startswith(("/marketplace/", "/guides/", "/capture-map/", "/animations/"))
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' https://cdn.discordapp.com https://media.discordapp.net "
        "https://cdn.majestic-files.net/public/master/static/ "
        "https://cdn-world.majestic-files.net/public/master/static/ "
        "https://cdn-eu.majestic-files.net/public/master/static/ "
        "https://cdn.majestic-files.net/public/master/ugc/familyLogos/RU15/ "
        "https://cdn-world.majestic-files.net/public/master/ugc/familyLogos/RU15/ "
        "https://cdn-eu.majestic-files.net/public/master/ugc/familyLogos/RU15/ "
        f"https://cdn.majestic-files.com/public/master/ugc/familyLogos/RU15/ data:{' blob:' if local_image_preview else ''}; "
        f"media-src 'self'{' blob:' if local_image_preview else ''}; "
        "style-src 'self'; script-src 'self'; connect-src 'self'; font-src 'self'; "
        "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    )
    if request.path.startswith("/assets/") and response.status < 400:
        response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
    elif request.path.startswith("/api/public/"):
        response.headers.setdefault("Cache-Control", "public, max-age=30")
    else:
        response.headers.setdefault("Cache-Control", "no-store")
    response.headers.pop("Server", None)
    return response


async def healthz(_: web.Request) -> web.Response:
    return _json_response(
        {"ok": True, "service": "god-dynasty-web", "version": "0.1.0"}
    )


async def readyz(request: web.Request) -> web.Response:
    context = _ctx(request)
    try:
        value = await context.database.fetchval("SELECT 1")
        upload_ok = context.upload_root.is_dir() and os.access(context.upload_root, os.W_OK)
    except Exception:
        LOGGER.exception("Readiness check failed")
        value, upload_ok = None, False
    status = 200 if value == 1 and upload_ok else 503
    return _json_response(
        {"ok": status == 200, "database": value == 1, "uploads": upload_ok},
        status=status,
    )


async def _live_topics(request: web.Request, session: WebSession) -> frozenset[str]:
    try:
        roles = await _roles_for_read(request, session, management=True)
    except web.HTTPServiceUnavailable:
        return PUBLIC_TOPICS
    settings = _ctx(request).settings
    full_access = _has_full_site_access(settings, session.user_id, roles)
    staff = full_access or bool(roles & settings.staff_role_ids)
    topics = PUBLIC_TOPICS
    if _has_member_site_access(settings, roles):
        topics |= MEMBER_TOPICS
    if staff:
        topics |= STAFF_TOPICS
    if _has_replay_access(settings, roles):
        topics |= {"capture_replays"}
    if full_access or roles & settings.leadership_role_ids:
        topics |= LEADERSHIP_TOPICS
    if full_access or roles & settings.economy_admin_role_ids:
        topics |= {"economy"}
    if can_manage_task_board(settings, session.user_id, roles):
        topics |= {TASK_BOARD_TOPIC}
    return topics


def _live_ready(allowed: frozenset[str]) -> bytes:
    topics = sorted(allowed & {"majestic_auctions", TASK_BOARD_TOPIC})
    payload = json.dumps({"topics": topics} if topics else {}, separators=(",", ":")).encode("utf-8")
    return b"retry: 3000\nevent: ready\ndata: " + payload + b"\n\n"


def _live_refresh(changed: set[str]) -> bytes:
    payload = json.dumps({"topics": sorted(changed)}, separators=(",", ":"))
    return f"event: refresh\ndata: {payload}\n\n".encode("utf-8")


async def live_events(request: web.Request) -> web.StreamResponse:
    if request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"} or (
        "Origin" in request.headers and not _trusted_origin(request)
    ):
        raise web.HTTPForbidden(text="Обновления доступны на сайте GOD.")
    context = _ctx(request)
    session = _session(request)
    version = None
    if session is not None:
        versions = await access_versions(context.live_updates.database, context.settings.guild_id, (session.user_id,))
        version = versions[session.user_id]
    transport = request.transport
    queue = context.live_updates.subscribe(
        PUBLIC_TOPICS,
        user_id=session.user_id if session else None,
        access_version=version,
        client_key=None if session else _rate_limit_client(request),
        disconnected=transport.is_closing if transport is not None else None,
    )
    if queue is None:
        raise web.HTTPServiceUnavailable(text="Подключим обновления через несколько секунд.")
    response = web.StreamResponse(headers={
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "private, no-store",
        "Cross-Origin-Resource-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
    })
    try:
        topics = PUBLIC_TOPICS
        # Spread periodic role rechecks across clients that opened the site together.
        duration = 120.0 - secrets.randbelow(21)
        if session is not None:
            topics = await _live_topics(request, session)
            expires = datetime.fromisoformat(session.expires_at)
            duration = min(duration, (expires - datetime.now(UTC)).total_seconds())
            if duration <= 0:
                raise web.HTTPUnauthorized(text="Войдите через Discord.")
        context.live_updates.set_topics(queue, topics)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + duration
        await response.prepare(request)
        await asyncio.wait_for(response.write(_live_ready(topics)), timeout=4)
        while (remaining := deadline - loop.time()) > 0:
            try:
                changed = await asyncio.wait_for(queue.get(), timeout=min(remaining, 15.0))
            except TimeoutError:
                if session is not None and not await _session_still_active(request, session):
                    await asyncio.wait_for(response.write(_live_refresh({ACCESS_TOPIC})), timeout=4)
                    break
                message = b": keep-alive\n\n"
            else:
                if not changed:
                    break
                if ACCESS_TOPIC in changed and session is not None:
                    context.live_updates.set_topics(queue, PUBLIC_TOPICS)
                    await asyncio.wait_for(response.write(_live_refresh({ACCESS_TOPIC})), timeout=4)
                    if not await _session_still_active(request, session):
                        break
                    try:
                        verified_topics = await _live_topics(request, session)
                    except web.HTTPUnauthorized:
                        break
                    context.live_updates.set_topics(queue, verified_topics)
                    if topics != verified_topics:
                        await asyncio.wait_for(response.write(_live_ready(verified_topics)), timeout=4)
                    topics = verified_topics
                visible_changes = changed & topics
                if not visible_changes:
                    continue
                if session is not None and visible_changes - PUBLIC_TOPICS:
                    if not await _session_still_active(request, session):
                        await asyncio.wait_for(response.write(_live_refresh({ACCESS_TOPIC})), timeout=4)
                        break
                message = _live_refresh(visible_changes)
            await asyncio.wait_for(response.write(message), timeout=4)
    except (ConnectionError, TimeoutError):
        pass
    finally:
        context.live_updates.unsubscribe(queue)
    return response


async def public_leaderboard(request: web.Request) -> web.Response:
    period = str(request.query.get("period") or "7d")
    context = _ctx(request)
    show_profiles = False
    session = _session(request)
    if session is not None:
        try:
            roles = await _roles_for_read(request, session, management=True)
        except (web.HTTPServiceUnavailable, web.HTTPUnauthorized):
            pass
        else:
            show_profiles = _has_member_site_access(context.settings, roles)
    if period not in {"7d", "30d", "all"}:
        raise web.HTTPBadRequest(text="Допустимы периоды 7d, 30d и all.") from None
    as_of = context.activity.local_date()

    async def load() -> dict[str, Any]:
        rows = await context.repository.leaderboard(period, as_of=as_of, show_profiles=show_profiles,
                                                     live_activity=context.activity)
        for row in rows:
            if row["display_name"]:
                row["display_name"] = _nickname(row["display_name"], None, fallback="") or None
                if row["display_name"] is None:
                    row.update(avatar_url="", profile_state="unavailable")
        return {"period": period, "rows": rows,
                "live": {"activity_date": as_of.isoformat(), "calculated_at": datetime.now(UTC).isoformat()}}

    return await _shared_read_response(context, f"leaderboard:{as_of}:{period}:{show_profiles}", load)


async def public_features(request: web.Request) -> web.Response:
    """Expose availability only. Keep upstream addresses, tokens and guild settings private."""
    from .community_settings import MARKET_ORIGIN

    settings = _ctx(request).settings
    return web.json_response({
        "ok": True,
        "discord": bool(settings.discord_enabled),
        "servers": bool(settings.game_servers_url),
        "market": bool(MARKET_ORIGIN),
    }, headers={"Cache-Control": "no-store"})


async def public_application_entry(request: web.Request) -> web.Response:
    settings = _ctx(request).settings
    invite = settings.public_applications_invite_code if settings.discord_enabled else None
    channel_id = settings.public_applications_channel_id if settings.discord_enabled else None
    return _json_response({
        "ok": True,
        "invite_url": f"https://discord.gg/{invite}" if invite else None,
        "channel_url": f"https://discord.com/channels/{settings.guild_id}/{channel_id}" if channel_id else None,
    })


async def public_rewards(request: web.Request) -> web.Response:
    items = await _ctx(request).economy.list_shop(include_inactive=False)
    return _json_response({"ok": True, "items": [_serialize(item) for item in items]})


async def public_server_status(request: web.Request) -> web.Response:
    service = _ctx(request).status_service
    if isinstance(service, ServiceStatusService):
        return _json_response(service.public_snapshot())
    return _json_response(await service.snapshot())


async def public_news(request: web.Request) -> web.Response:
    try:
        limit = int(request.query.get("limit") or 50)
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Некорректный limit.") from None
    home = str(request.query.get("home") or "0").strip().lower()
    if home not in {"0", "1", "false", "true"}:
        raise web.HTTPBadRequest(text="Некорректный home.")
    items = await _ctx(request).news_service.list_public(
        limit=limit, home_only=home in {"1", "true"}
    )
    state = await _ctx(request).news_service.sync_state()
    return _json_response(
        {
            "ok": True,
            "items": items,
            "sync": {
                "baseline_ready": state["baseline_ready"],
                "source_status": state["source_status"],
                "last_success_at": state["last_success_at"],
                "consecutive_failures": state["consecutive_failures"],
            },
        }
    )


async def public_news_detail(request: web.Request) -> web.Response:
    article = await _ctx(request).news_service.get_public(
        str(request.match_info.get("slug") or "")
    )
    if article is None:
        raise web.HTTPNotFound(text="Новость не найдена.")
    return _json_response({"ok": True, "article": article})


async def oauth_start(request: web.Request) -> web.StreamResponse:
    if not _ctx(request).settings.discord_enabled:
        raise web.HTTPServiceUnavailable(
            text="Вход через Discord отключён. Владелец сайта может настроить его по инструкции в README.",
            headers={"Cache-Control": "no-store"},
        )
    if request.method != "GET":
        raise web.HTTPMethodNotAllowed(request.method, {"GET"})
    await _oauth_admit(request, callback=False)
    context = _ctx(request)
    state = secrets.token_urlsafe(32)
    browser_nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).decode("ascii").rstrip("=")
    return_path = str(request.query.get("return_to") or "/dashboard")
    tradehelper_only = _is_tradehelper_activation_path(return_path)
    interactive_native_login = return_path == "/api/me" and request.query.get("force") == "1"
    try:
        await context.repository.create_oauth_state(
            state=state,
            browser_nonce=browser_nonce,
            code_verifier=verifier,
            return_path=return_path,
        )
    except OAuthStateCapacityError:
        raise web.HTTPTooManyRequests(
            text="Вход перегружен. Повторите через минуту.",
            headers={"Retry-After": "60"},
        ) from None
    query = urlencode(
        {
            "client_id": str(context.settings.discord_client_id),
            "redirect_uri": context.settings.discord_redirect_uri,
            "response_type": "code",
            "scope": "identify" if tradehelper_only else "identify guilds.members.read",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "consent" if (
                tradehelper_only or return_path == "/join" or _is_support_page(return_path.split("?", 1)[0]) or interactive_native_login
            ) else "none",
        }
    )
    response = web.Response(
        status=302, headers={"Location": f"https://discord.com/oauth2/authorize?{query}"}
    )
    response.set_cookie(
        OAUTH_COOKIE,
        browser_nonce,
        max_age=600,
        secure=True,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    return response


async def oauth_callback(request: web.Request) -> web.StreamResponse:
    if not _ctx(request).settings.discord_enabled:
        raise web.HTTPServiceUnavailable(
            text="Вход через Discord отключён. Владелец сайта может настроить его по инструкции в README.",
            headers={"Cache-Control": "no-store"},
        )
    if request.method != "GET":
        raise web.HTTPMethodNotAllowed(request.method, {"GET"})
    admission = await _oauth_admit(request, callback=True)
    context = _ctx(request)
    state = str(request.query.get("state") or "")
    code = str(request.query.get("code") or "")
    browser_nonce = str(request.cookies.get(OAUTH_COOKIE) or "")
    if not state or not code or not browser_nonce:
        raise web.HTTPBadRequest(text="Неполный ответ Discord OAuth.")
    try:
        await asyncio.wait_for(admission.exchanges.acquire(), timeout=0.25)
    except TimeoutError:
        raise web.HTTPTooManyRequests(
            text="Слишком много одновременных входов. Повторите через минуту.",
            headers={"Retry-After": "60"},
        ) from None
    try:
        consumed = await context.repository.consume_oauth_state(
            state=state, browser_nonce=browser_nonce
        )
        if consumed is None:
            raise web.HTTPBadRequest(text="OAuth state недействителен или уже использован.")
        verifier, return_path = consumed
        tradehelper_only = _is_tradehelper_activation_path(return_path)
        if not isinstance(context.discord, DiscordClient):
            raise web.HTTPServiceUnavailable(text="OAuth недоступен в тестовом адаптере.")
        try:
            if tradehelper_only:
                identity = await context.discord.exchange(code, verifier, tradehelper_only=True)
            else:
                identity = await context.discord.exchange(code, verifier)
        except DiscordUnavailable:
            LOGGER.warning("Discord OAuth exchange is temporarily unavailable")
            response = web.Response(
                status=503,
                text=(
                    "Не удалось завершить вход через Discord. "
                    "Попробуйте ещё раз через несколько минут."
                ),
                content_type="text/plain",
                charset="utf-8",
            )
            _expire_host_cookie(response, OAUTH_COOKIE)
            return response
        support_static_only = not tradehelper_only and not _has_regular_site_access(context.settings, identity.role_ids)
        departure_review_access = _is_departure_review_page(return_path.split("?", 1)[0]) and can_review_family_departure(
            context.settings, int(identity.user_id), identity.role_ids,
        )
        replay_access = KOLLER_ROLE_ID in identity.role_ids and return_path.split("?", 1)[0].rstrip("/") == "/staff/capture-replays"
        if support_static_only and not departure_review_access and not replay_access and return_path != "/join":
            if not await context.support.application_context(int(identity.user_id)):
                # A former applicant can sign in to their own status page, not the family dashboard.
                has_application = await context.database.fetchval(
                    "SELECT 1 FROM applications WHERE applicant_user_id=? LIMIT 1",
                    (int(identity.user_id),),
                )
                if not has_application:
                    raise web.HTTPForbidden(text="Пользователь не состоит в семье и не подал заявку.")
                return_path = "/join"
            elif not _is_support_page(return_path.split("?", 1)[0]):
                return_path = "/dashboard/support?category=static_id"
        if tradehelper_only:
            raw, _ = await context.repository.create_session(
                user_id=identity.user_id,
                display_name=identity.display_name,
                avatar_url=identity.avatar_url,
                role_ids=(),
                ttl=TRADEHELPER_SESSION_TTL,
                tradehelper_only=True,
            )
        else:
            raw, _ = await context.repository.create_session(
                user_id=identity.user_id,
                display_name=identity.display_name,
                avatar_url=identity.avatar_url,
                role_ids=identity.role_ids,
                support_static_only=support_static_only,
            )
        await context.repository.audit(
            actor_user_id=identity.user_id,
            action="tradehelper_oauth_login" if tradehelper_only else "oauth_login",
            target_type="session",
            target_id=identity.user_id,
        )
    finally:
        admission.exchanges.release()
    response = web.Response(status=302, headers={"Location": return_path})
    response.set_cookie(
        TRADEHELPER_SESSION_COOKIE if tradehelper_only else SESSION_COOKIE,
        raw,
        max_age=int(TRADEHELPER_SESSION_TTL.total_seconds()) if tradehelper_only else 14 * 24 * 60 * 60,
        secure=True,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    _expire_host_cookie(response, OAUTH_COOKIE)
    return response


async def oauth_head_forbidden(request: web.Request) -> web.StreamResponse:
    raise web.HTTPMethodNotAllowed(request.method, {"GET"})


async def logout(request: web.Request) -> web.Response:
    session = await _require_csrf(request)
    context = _ctx(request)
    await context.repository.revoke_session(_raw_session(request), guild_id=context.settings.guild_id)
    await context.repository.audit(
        actor_user_id=session.user_id,
        action="oauth_logout",
        target_type="session",
        target_id=session.user_id,
    )
    response = web.Response(status=204)
    _expire_host_cookie(response, SESSION_COOKIE)
    return response


async def api_public_tradehelper_session(request: web.Request) -> web.Response:
    session = await _require_login(request)
    response = _json_response({
        "user": {"id": session.user_id, "display_name": session.display_name},
        "csrf_token": session.csrf_token,
        "scoped": bool(request.get("god_tradehelper_session")),
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def api_public_tradehelper_logout(request: web.Request) -> web.Response:
    raw, session = await _tradehelper_scoped_session(request)
    if session is None:
        raise web.HTTPUnauthorized(text="Войдите через Discord.")
    await _require_csrf(request, session)
    await _ctx(request).repository.revoke_session(raw, tradehelper_only=True)
    response = web.Response(status=204, headers={"Cache-Control": "private, no-store"})
    _expire_host_cookie(response, TRADEHELPER_SESSION_COOKIE)
    return response


async def api_me(request: web.Request) -> web.Response:
    session = await _require_login(request)
    context = _ctx(request)
    try:
        roles = await _roles_for_read(request, session, management=True)
        verified = True
    except web.HTTPServiceUnavailable:
        roles = frozenset()
        verified = False
    settings = context.settings
    static_only = False
    if verified and not _has_member_support_access(settings, session.user_id, roles):
        application_id = await context.support.application_context(int(session.user_id))
        if application_id:
            try:
                current_roles = await _active_discord_member_roles(request, session.user_id)
            except web.HTTPServiceUnavailable:
                verified = False
            else:
                if current_roles is not None:
                    roles = current_roles
                    static_only = not _has_member_support_access(settings, session.user_id, roles)
        await _require_session_still_active(request, session)
    # An independent support role can coexist with an unresolved family return.
    return_pending = _has_member_site_access(settings, roles) and await load_open_return(
        context.database, settings.guild_id, int(session.user_id),
    ) is not None
    if return_pending:
        roles = roles - {settings.member_role_id}
    superadmin = verified and _has_full_site_access(settings, session.user_id, roles)
    leadership_ids = getattr(settings, "leadership_role_ids", settings.staff_role_ids)
    economy_admin_ids = settings.economy_admin_role_ids
    recovery_owner = verified and (
        session.user_id == str(settings.majestic_recovery_owner_id) and bool(roles & settings.staff_role_ids)
    )
    response = _json_response(
        {
            "ok": True,
            "user": {
                "id": session.user_id,
                "display_name": session.display_name,
                "avatar_url": session.avatar_url,
            },
            "permissions": {
                "member": _has_member_site_access(settings, roles),
                **({"return_pending": True} if return_pending else {}),
                "staff": bool(roles & settings.staff_role_ids) or superadmin,
                "leadership": bool(roles & leadership_ids) or superadmin,
                "capture_replays": verified and _has_replay_access(settings, roles),
                "capture_map_host": verified and not session.support_static_only and settings.member_role_id in roles,
                "departure_reviews": verified and can_review_family_departure(settings, int(session.user_id), roles),
                "application_decisions": verified and can_decide_application(settings, int(session.user_id), roles),
                "application_cooldown_admin": verified and _can_manage_application_cooldown(settings, session.user_id, roles),
                "roster_link_primary": verified and can_link_roster_member(settings, int(session.user_id), roles),
                "roster_link_secondary": verified and can_link_roster_member(
                    settings, int(session.user_id), roles, character_kind="secondary",
                ),
                "economy_admin": bool(roles & economy_admin_ids) or superadmin,
                "economy_reset_family": verified and int(session.user_id) in settings.superadmin_user_ids,
                "giveaways_member": verified and settings.member_role_id in roles,
                "gatherings_member": verified and settings.member_role_id in roles,
                "superadmin": superadmin,
                "site_design_admin": recovery_owner,
                "majestic_recovery": recovery_owner and settings.majestic_family_snapshot_path is not None,
                "tech_support_agent": superadmin,
                "tradehelper_license_issuer": verified and _is_tech_support_agent(settings, roles),
                "support_identity_admin": verified and (
                    int(session.user_id) in settings.superadmin_user_ids or bool(roles & leadership_ids)
                ),
                "support_static_only": static_only,
                "task_board": verified and can_manage_task_board(settings, session.user_id, roles),
                "roles_verified": verified,
            },
            "balances": ({"score": 0, "wallet": 0}
                         if session.support_static_only and not _has_regular_site_access(settings, roles)
                         else request["god_profile_balances"]),
            "csrf_token": session.csrf_token,
            "shadow_mode": settings.shadow_mode,
        }
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _tradehelper_installer(
    request: web.Request, *, legacy_only: bool = False,
) -> TradeHelperPilotMetadata | None:
    context = _ctx(request)
    session = await _require_login(request)
    settings = context.settings
    member_path = settings.tradehelper_member_installer_path
    member_sha = settings.tradehelper_member_installer_sha256
    member_release = not legacy_only and member_path is not None and member_sha is not None
    if member_release:
        roles = await _fresh_roles(request, session, remember=False)
    else:
        roles = await _roles_for_read(request, session, management=True)
    if not _has_member_support_access(settings, session.user_id, roles):
        raise web.HTTPForbidden(text="Установщик доступен пользователям личного кабинета GOD Dynasty.")

    if member_release and settings.member_role_id in roles:
        thin = await _load_tradehelper_thin_installer(context, member_path, member_sha)
        if thin is not None:
            return thin
    return None


async def _public_tradehelper_installer(request: web.Request) -> TradeHelperPilotMetadata | None:
    context = _ctx(request)
    path = context.settings.tradehelper_member_installer_path
    sha256 = context.settings.tradehelper_member_installer_sha256
    if path is None or sha256 is None:
        return None
    return await _load_tradehelper_thin_installer(context, path, sha256)


async def api_public_tradehelper(request: web.Request) -> web.Response:
    installer = await _public_tradehelper_installer(request)
    if installer is None:
        return _json_response({"available": False})
    return _json_response({
        "available": True,
        "version": installer.version,
        "size_bytes": installer.size_bytes,
        "sha256": installer.sha256,
    })


async def api_public_tradehelper_download(request: web.Request) -> web.StreamResponse:
    installer = await _public_tradehelper_installer(request)
    if installer is None:
        raise web.HTTPNotFound(text="Установщик TradeHelper временно недоступен.")
    return _tradehelper_thin_download(installer)


async def api_tradehelper(request: web.Request) -> web.Response:
    installer = await _tradehelper_installer(request)
    data: dict[str, Any] = {"available": installer is not None}
    if isinstance(installer, TradeHelperPilotMetadata):
        data.update(version=installer.version, size_bytes=installer.size_bytes, sha256=installer.sha256,
                    legacy_available=False)
    return web.json_response(data, headers={"Cache-Control": "private, no-store"})


async def api_tradehelper_download(request: web.Request) -> web.StreamResponse:
    return await _tradehelper_download_response(request)


async def api_tradehelper_legacy_download(request: web.Request) -> web.StreamResponse:
    return await _tradehelper_download_response(request, legacy_only=True)


async def _tradehelper_download_response(request: web.Request, *, legacy_only: bool = False) -> web.StreamResponse:
    installer = await _tradehelper_installer(request, legacy_only=legacy_only)
    if installer is None:
        raise web.HTTPNotFound(text="Установщик TradeHelper временно недоступен.")
    return _tradehelper_thin_download(installer)


async def api_tradehelper_license_history(request: web.Request) -> web.Response:
    context = _ctx(request)
    session = await _require_login(request)
    roles = await _fresh_roles(request, session, remember=False)
    if not _is_tech_support_agent(context.settings, roles):
        raise web.HTTPForbidden(text="История лицензий доступна только техподдержке GOD Dynasty.")
    try:
        limit, offset, search, include_deleted = license_directory_request(request.query)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    headers = {"Cache-Control": "private, no-store"}
    try:
        page = await read_tradehelper_license_history(
            context.http_session,
            context.settings.tradehelper_license_history_url,
            context.settings.tradehelper_license_history_token_file,
            context.upload_root.parent / "tradehelper" / "issuer.token",
            limit=limit,
            offset=offset,
            **({"q": search, "include_deleted": include_deleted} if search or include_deleted else {}),
        )
    except TradeHelperHistoryError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=503, headers=headers)
    return web.json_response(page, headers=headers)


async def api_issue_tradehelper_license(request: web.Request) -> web.Response:
    context = _ctx(request)
    session = await _require_csrf(request)
    roles = await _fresh_roles(request, session, remember=False)
    if not _is_tech_support_agent(context.settings, roles):
        raise web.HTTPForbidden(text="Выдавать лицензии может только техподдержка GOD Dynasty.")
    try:
        payload = issue_request(await _read_json(request))
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    headers = {"Cache-Control": "private, no-store"}
    try:
        license = await issue_tradehelper_license(
            context.http_session,
            context.upload_root.parent / "tradehelper" / "issuer.token",
            payload,
            actor_id=session.user_id,
        )
    except TradeHelperIssueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=exc.status, headers=headers)
    return web.json_response(license, headers=headers)


async def _read_tradehelper_json(request: web.Request) -> dict[str, Any]:
    return await _read_strict_json(request, limit=512)


async def _read_strict_json(request: web.Request, *, limit: int) -> dict[str, Any]:
    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType(text="Ожидается JSON.")
    if request.content_length is not None and request.content_length > limit:
        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=request.content_length)

    body = bytearray()
    async for chunk in request.content.iter_chunked(limit + 1):
        body.extend(chunk)
        if len(body) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(body))

    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return fields

    try:
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, UnicodeError, RecursionError):
        raise web.HTTPBadRequest(text="Некорректный JSON.") from None
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="JSON должен быть объектом.")
    return payload


def _tradehelper_pairing_id(request: web.Request) -> str:
    try:
        return pairing_id(request.match_info["request_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Некорректная ссылка TradeHelper.") from None


async def _tradehelper_pairing_session(request: web.Request, *, staff: bool) -> WebSession:
    session = await _require_csrf(request) if request.method == "POST" else await _require_login(request)
    if staff:
        roles = await _fresh_roles(request, session, remember=False)
        if not _is_tech_support_agent(_ctx(request).settings, roles):
            raise web.HTTPForbidden(text="Управление TradeHelper доступно только техподдержке GOD Dynasty.")
    return session


def _tradehelper_pairing_client(request: web.Request) -> tuple:
    context = _ctx(request)
    issuer_file = context.upload_root.parent / "tradehelper" / "issuer.token"
    return (
        context.http_session,
        context.settings.tradehelper_pairing_token_file,
        (issuer_file, context.settings.tradehelper_license_history_token_file,
         context.settings.tradehelper_management_token_file),
    )


async def _tradehelper_pairing_response(operation) -> web.Response:
    headers = {"Cache-Control": "private, no-store"}
    try:
        result = await operation
    except PairingProblem as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=exc.status, headers=headers)
    return web.json_response(result, headers=headers)


async def api_tradehelper_member_pairing(request: web.Request) -> web.Response:
    session = await _tradehelper_pairing_session(request, staff=False)
    request_id = _tradehelper_pairing_id(request)
    return await _tradehelper_pairing_response(
        tradehelper_member_pairing(*_tradehelper_pairing_client(request), request_id, session.user_id)
    )


async def api_tradehelper_confirm_pairing(request: web.Request) -> web.Response:
    session = await _tradehelper_pairing_session(request, staff=False)
    request_id = _tradehelper_pairing_id(request)
    payload = await _read_tradehelper_json(request)
    token = payload.get("bind_token")
    if set(payload) != {"bind_token"} or not isinstance(token, str) or not PAIRING_TOKEN.fullmatch(token):
        raise web.HTTPBadRequest(text="Проверьте ссылку, открытую из TradeHelper.")
    return await _tradehelper_pairing_response(
        tradehelper_member_pairing(
            *_tradehelper_pairing_client(request), request_id, session.user_id, bind_token=token,
            member_name=session.display_name,
        )
    )


async def api_tradehelper_pending_pairings(request: web.Request) -> web.Response:
    await _tradehelper_pairing_session(request, staff=True)
    try:
        limit, offset = history_page_request(request.query)
    except ValueError:
        raise web.HTTPBadRequest(text="Некорректные параметры страницы заявок.") from None
    return await _tradehelper_pairing_response(
        tradehelper_pending_pairings(*_tradehelper_pairing_client(request), limit=limit, offset=offset)
    )


async def api_tradehelper_approve_pairing(request: web.Request) -> web.Response:
    session = await _tradehelper_pairing_session(request, staff=True)
    request_id = _tradehelper_pairing_id(request)
    payload = await _read_tradehelper_json(request)
    duration = payload.get("duration_days")
    if set(payload) != {"duration_days"} or type(duration) is not int or duration not in (1, 30):
        raise web.HTTPBadRequest(text="Выберите тестовый доступ на 1 день или лицензию на 30 дней.")
    return await _tradehelper_pairing_response(
        approve_tradehelper_pairing(*_tradehelper_pairing_client(request), request_id, session.user_id, duration)
    )


async def api_tradehelper_attach_pairing(request: web.Request) -> web.Response:
    session = await _tradehelper_pairing_session(request, staff=True)
    request_id = _tradehelper_pairing_id(request)
    payload = await _read_tradehelper_json(request)
    try:
        if set(payload) != {"license_id"} or request.query_string:
            raise ValueError("Unexpected attach fields")
        license_id = pairing_id(payload["license_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="Выберите действующую лицензию из очереди TradeHelper.") from None
    return await _tradehelper_pairing_response(
        attach_tradehelper_pairing(*_tradehelper_pairing_client(request), request_id, session.user_id, license_id)
    )


async def api_tradehelper_manage_license(request: web.Request) -> web.Response:
    session = await _tradehelper_pairing_session(request, staff=True)
    if request.query_string:
        raise web.HTTPBadRequest(text="Параметры в адресе лицензии не поддерживаются.")
    try:
        license_id = pairing_id(request.match_info["license_id"])
        operation = management_fields(await _read_tradehelper_json(request)) if request.method == "POST" else None
    except ValueError:
        raise web.HTTPBadRequest(text="Проверьте номер лицензии и параметры операции.") from None

    context = _ctx(request)
    settings = context.settings
    adjacent_credentials = (context.upload_root.parent / "tradehelper" / "issuer.token",
                            settings.tradehelper_license_history_token_file, settings.tradehelper_pairing_token_file)
    headers = {"Cache-Control": "private, no-store"}
    try:
        result = await manage_tradehelper_license(
            context.http_session, settings.tradehelper_management_token_file, adjacent_credentials, license_id,
            operation=operation, staff_id=session.user_id if operation is not None else None,
        )
    except ManagementProblem as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=exc.status, headers=headers)
    return web.json_response(result, headers=headers)


async def api_tradehelper_activation_key(request: web.Request) -> web.Response:
    session = await _tradehelper_pairing_session(request, staff=True)
    if request.query_string:
        raise web.HTTPBadRequest(text="Параметры в адресе лицензии не поддерживаются.")
    try:
        license_id = pairing_id(request.match_info["license_id"])
        operation = activation_key_fields(await _read_tradehelper_json(request))
    except ValueError:
        raise web.HTTPBadRequest(text="Проверьте номер лицензии и параметры получения ключа.") from None

    context = _ctx(request)
    settings = context.settings
    adjacent_credentials = (context.upload_root.parent / "tradehelper" / "issuer.token",
                            settings.tradehelper_license_history_token_file, settings.tradehelper_pairing_token_file)
    headers = {"Cache-Control": "private, no-store"}
    try:
        result = await issue_tradehelper_activation_key(
            context.http_session, settings.tradehelper_management_token_file, adjacent_credentials, license_id,
            operation=operation, staff_id=session.user_id,
        )
    except ActivationKeyProblem as exc:
        if exc.status == 429:
            headers["Retry-After"] = "60"
        return web.json_response({"ok": False, "error": str(exc)}, status=exc.status, headers=headers)
    return web.json_response(result, headers=headers)


async def _tradehelper_pilot_installer(request: web.Request) -> TradeHelperPilotInstaller | None:
    await _tradehelper_pairing_session(request, staff=True)
    context = _ctx(request)
    return await _load_tradehelper_thin_installer(
        context, context.settings.tradehelper_pilot_installer_path, context.settings.tradehelper_pilot_installer_sha256,
    )


async def _load_tradehelper_thin_installer(
    context: WebContext, path: Path | None, sha256: str | None,
) -> TradeHelperPilotMetadata | None:
    if path is None or path.is_relative_to(context.frontend_dist):
        return None
    return await asyncio.to_thread(
        load_tradehelper_pilot_metadata, path, sha256, context.upload_root.parent / "tradehelper",
    )


async def api_tradehelper_pilot(request: web.Request) -> web.Response:
    installer = await _tradehelper_pilot_installer(request)
    data: dict[str, Any] = {"available": installer is not None}
    if installer is not None:
        data.update(version=installer.version, platform="Windows x64", size_bytes=installer.size_bytes, sha256=installer.sha256)
    return web.json_response(data, headers={"Cache-Control": "private, no-store"})


async def api_tradehelper_pilot_download(request: web.Request) -> web.StreamResponse:
    installer = await _tradehelper_pilot_installer(request)
    if installer is None:
        raise web.HTTPNotFound(text="Пилотный установщик TradeHelper недоступен.", headers={"Cache-Control": "private, no-store"})
    return _tradehelper_thin_download(installer)


def _tradehelper_thin_download(installer: TradeHelperPilotMetadata) -> web.StreamResponse:
    return web.FileResponse(installer.path, headers={
        "Content-Type": "application/octet-stream",
        "Cache-Control": "private, no-store",
        "Content-Disposition": f'attachment; filename="{installer.filename}"',
        "Cross-Origin-Resource-Policy": "same-origin",
    })


async def api_my_activity(request: web.Request) -> web.Response:
    session = await _require_login(request)
    context = _ctx(request)
    today = context.activity.local_date()
    period = str(request.query.get("period") or "30d")
    try:
        rows = await context.repository.list_activity(
            session.user_id, period, as_of=today, live_activity=context.activity, include_today_progress=True,
        )
    except ValueError:
        raise web.HTTPBadRequest(text="Допустимы периоды 7d, 30d и all.") from None
    if rows and rows[0]["activity_date"] == today.isoformat():
        current_row = rows.pop(0)
    else:
        current_row = asdict(ActivityTotals(int(session.user_id), today, 0, 0, 0, 0, 0))
        del current_row["user_id"]
    return _json_response(
        {"ok": True, "period": period, "rows": rows, "progress": current_row.pop("progress", None),
         "today": _serialize(current_row)}
    )


async def api_family_roster(request: web.Request) -> web.Response:
    await _require_member(request, batch_read=True)
    context = _ctx(request)
    return await _shared_read_response(context, "discord-roster", lambda: _discord_roster_payload(context))


async def _discord_roster_payload(context: WebContext) -> dict[str, Any]:
    settings = context.settings
    cipher = PersonalDataCipher(settings.pii_encryption_key)
    zone = ZoneInfo(settings.timezone)
    snapshot_rows = await context.database.fetchall(
        """
        WITH accepted AS (
            SELECT a.applicant_user_id AS user_id, max(e.created_at) AS accepted_at
            FROM applications a JOIN application_events e USING(application_id)
            JOIN family_roster_snapshots s ON s.user_id=a.applicant_user_id
            WHERE a.status='accepted' AND e.event_type='status_changed' AND e.to_status='accepted'
            GROUP BY a.applicant_user_id
        )
        SELECT s.user_id, s.encrypted_details, coalesce(o.assigned_at, a.accepted_at) AS family_since
        FROM family_roster_snapshots s LEFT JOIN family_member_observations o USING(user_id)
        LEFT JOIN accepted a USING(user_id)
        """,
    )
    ranks = {
        settings.leader_role_id: "leader", settings.deputy_role_id: "deputy",
        settings.senior_role_id: "senior", settings.recruiter_role_id: "recruiter",
        settings.member_role_id: "member",
    }
    display_order = {rank: index for index, rank in enumerate(ranks.values())}
    rows = []
    for row in snapshot_rows:
        try:
            details = cipher.decrypt_mapping(row["encrypted_details"])
        except PersonalDataError:
            LOGGER.warning("Skipping an unreadable family roster snapshot")
            continue
        saved_roles = details.get("roles")
        if not isinstance(saved_roles, list):
            continue
        role_ids = {role[0] for role in saved_roles if isinstance(role, list) and role and type(role[0]) is int}
        if settings.member_role_id not in role_ids:
            continue
        rank = next(value for role, value in ranks.items() if role in role_ids)
        raw_name = details.get("display_name") or details.get("nickname")
        nickname = _nickname(raw_name if isinstance(raw_name, str) else "", None, fallback="Ник не указан")
        joined_at = details.get("joined_at")
        server_since = _local_date(joined_at if isinstance(joined_at, str) else None, zone)
        family_since = _local_date(row["family_since"], zone)
        if server_since and family_since and family_since < server_since:
            family_since = None
        rows.append({"user_id": str(row["user_id"]), "nickname": nickname, "rank": rank,
                     "server_since": server_since.isoformat() if server_since else None,
                     "family_since": family_since.isoformat() if family_since else None})
    rows.sort(key=lambda row: (display_order[row["rank"]], row["nickname"].casefold(), row["user_id"]))
    return {"rows": rows}


async def api_family_birthdays(request: web.Request) -> web.Response:
    await _require_member(request, remember_roles=False)
    context = _ctx(request)
    reports = context.family_reports
    today = datetime.now(reports.timezone).date()
    members = await context.database.fetchall(
        """
        SELECT o.user_id, coalesce(nullif(o.display_name,''), p.display_name, '') AS display_name
        FROM family_member_observations o
        LEFT JOIN member_profiles p ON p.user_id=cast(o.user_id AS TEXT)
        WHERE o.has_family_role=1
        """,
    )
    names = {int(member["user_id"]): _nickname(member["display_name"], None) for member in members}
    rows = calendar_birthdays(await reports.birthdays(set(names)), names, today=today)
    response = _json_response({
        "ok": True, "today": today.isoformat(),
        "rows": [{**asdict(row), "next_on": row.next_on.isoformat()} for row in rows],
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def api_my_ledger(request: web.Request) -> web.Response:
    session = await _require_login(request)
    result: dict[str, list[dict[str, Any]]] = {}
    for table in ("points_ledger", "wallet_ledger"):
        rows = await _ctx(request).database.fetchall(
            f"SELECT * FROM {table} WHERE user_id = ? ORDER BY created_at DESC LIMIT 100",
            (session.user_id,),
        )
        result[table.removesuffix("_ledger")] = [dict(row) for row in rows]
    return _json_response({"ok": True, **result})


async def staff_points_log(request: web.Request) -> web.Response:
    await _require_economy_admin(request)
    context = _ctx(request)
    try:
        page = await points_log_page(context.database, guild_id=context.settings.guild_id,
                                     timezone=context.settings.timezone, params=request.query)
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    response = _json_response({"ok": True, **page})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def staff_cancel_credit(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    await _require_csrf(request, session)
    ledger = request.match_info["ledger"]
    if ledger not in {"score", "wallet"}:
        raise web.HTTPBadRequest(text="Выберите рейтинг или доступные баллы.")
    entry_id = _required_bounded_text(request.match_info["entry_id"], field="Начисление", maximum=128)
    payload = await _read_json(request)
    reason = _required_bounded_text(payload.get("reason"), field="Причина отмены", maximum=300)
    context = _ctx(request)

    async def mutate(connection: Any) -> EconomyMutationResult:
        try:
            result = await cancel_credit(context.database, context.economy, ledger=ledger,
                                         entry_id=entry_id, reason=reason, connection=connection)
        except CreditNotFound as error:
            raise web.HTTPNotFound(text=str(error)) from error
        return EconomyMutationResult(
            response={"ok": True, "cancellation": result}, status=200,
            audit_action="ledger_adjustment", target_type=ledger, target_id=result["user_id"],
            audit_detail={"mutation_type": "credit_cancellation", "original_entry_id": entry_id,
                          "delta": result["amount"], "reason": reason, "resulting_balance": result["balance"]},
        )

    response = await _execute_economy_mutation(
        request, session, route_key="economy.credit_cancellation",
        normalized_request={"ledger": ledger, "entry_id": entry_id, "reason": reason}, mutate=mutate,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _order_list_payload(order: ShopOrder) -> dict[str, Any]:
    payload = asdict(order)
    payload["user_id"] = str(order.user_id)
    payload.pop("idempotency_key")
    return payload


async def api_my_orders(request: web.Request) -> web.Response:
    session = await _require_login(request)
    orders = await _ctx(request).economy.list_orders(user_id=session.user_id, limit=100)
    return _json_response({"ok": True, "orders": [_order_list_payload(order) for order in orders]})


async def api_my_order(request: web.Request) -> web.Response:
    session = await _require_login(request)
    order_id = request.match_info["order_id"]
    if not ORDER_ID_RE.fullmatch(order_id):
        raise web.HTTPNotFound(text="Заказ не найден.")
    context = _ctx(request)
    order = await context.economy.get_order(order_id, user_id=session.user_id)
    if order is None:
        raise web.HTTPNotFound(text="Заказ не найден.")
    await _require_session_still_active(request, session)
    requested_at = getattr(order, "delivery_requested_at", None)
    awaiting_request = order.status == "pending" and hasattr(order, "delivery_requested_at") and requested_at is None
    delivery = {
        "pending": "Запросите выдачу, когда будете готовы получить бонус."
            if awaiting_request else "Руководство выдаёт бонус вручную. Если нужна помощь, укажите номер заказа в обращении.",
        "fulfilled": "Руководство подтвердило выдачу. Если бонус не получен, укажите номер заказа в обращении.",
        "refunded": "Баллы возвращены в кошелёк.",
    }
    return _json_response({"ok": True, "order": {
        **_order_list_payload(order),
        "updated_at": order.refunded_at or order.fulfilled_at or requested_at or order.created_at,
        "can_request_delivery": awaiting_request and not context.settings.shadow_mode,
        "delivery_instructions": delivery.get(order.status, "Откройте поддержку, чтобы уточнить состояние заказа."),
    }})


async def api_request_order_delivery(request: web.Request) -> web.Response:
    session = await _require_login(request)
    await _require_csrf(request, session)
    order_id = request.match_info["order_id"]
    if not ORDER_ID_RE.fullmatch(order_id):
        raise web.HTTPNotFound(text="Заказ не найден.")
    await _read_json(request)
    context = _ctx(request)
    if context.settings.shadow_mode:
        raise web.HTTPConflict(text="Получение бонусов отключено во время shadow mode.")
    guild_id = context.settings.guild_id
    expected_access = await access_versions(context.database, guild_id, (session.user_id,))
    await _require_member(request)
    try:
        async with context.database.transaction() as connection:
            if await access_versions(context.database, guild_id, (session.user_id,), connection=connection) != expected_access:
                raise web.HTTPServiceUnavailable(text="Роли Discord изменились. Проверьте результат и повторите попытку.")
            order, changed = await context.economy.request_delivery(session.user_id, order_id, connection=connection)
            if changed:
                await context.repository.audit(
                    actor_user_id=session.user_id, action="shop_delivery_request", target_type="shop_order",
                    target_id=order_id, connection=connection,
                    detail={"mutation_type": "delivery_request", "item_id": order.item_id,
                            "quantity": order.quantity, "result": order.status},
                )
    except OrderNotFound as error:
        raise web.HTTPNotFound(text="Заказ не найден.") from error
    except OperationalError as error:
        if not sqlite_lock_contention(error):
            raise
        raise web.HTTPServiceUnavailable(text="Выдача временно занята. Проверьте результат и повторите попытку.") from error
    return _purchase_response({"ok": True, "order": _order_list_payload(order)})


def _current_week(settings: Settings) -> tuple[date, date]:
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    week_start = today - timedelta(days=today.weekday())
    return week_start, week_start + timedelta(days=6)


async def api_my_raffle(request: web.Request) -> web.Response:
    session, roles = await _require_member(request, batch_read=True)
    context = _ctx(request)
    if context.settings.member_role_id not in roles:
        raise web.HTTPForbidden(text="Розыгрыши доступны участникам семьи GOD.")
    week_start, _ = _current_week(context.settings)
    ticket_count = await context.database.fetchval(
        "SELECT COUNT(*) FROM raffle_tickets WHERE user_id = ? AND week_key = ?",
        (session.user_id, week_start.isoformat()),
        default=0,
    )
    config = await context.raffle_service.get_week_config(week_start)
    draw = await context.raffle_service.get_draw(week_start)
    return _json_response(
        {
            "ok": True,
            "week_start": week_start.isoformat(),
            "ticket_count": int(ticket_count or 0),
            "config": _serialize(config),
            "draw": _serialize(draw),
        }
    )


_PURCHASE_DECLINES = (
    ShopPriceChanged, ShopQuoteRequired, ShopItemNotFound, ShopItemUnavailable, InsufficientBalance, InsufficientStock,
)
_PURCHASE_DECLINE_MESSAGES = {
    "price_changed": "Цена бонуса изменилась. Проверьте новую цену перед покупкой.",
    "quote_required": "Откройте магазин заново и подтвердите цену бонуса.",
    "shop_item_unavailable": "Этот бонус больше недоступен.",
    "insufficient_stock": "Бонус закончился или осталось меньше нужного количества.",
    "insufficient_balance": "В кошельке не хватает баллов.",
}


def _purchase_decline_payload(decline: ShopPurchaseDecline) -> dict[str, Any]:
    code = decline.code
    if code in {"item_not_found", "item_unavailable"}:
        code = "shop_item_unavailable"
    details = {"code": code, "message": _PURCHASE_DECLINE_MESSAGES[code]}
    if decline.current_unit_price is not None:
        details["unit_price"] = decline.current_unit_price
    return details


def _purchase_response(payload: dict[str, Any], *, status: int = 200) -> web.Response:
    response = _json_response(payload, status=status)
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def purchase_receipt(request: web.Request) -> web.Response:
    session = await _require_login(request)
    key = f"web:{session.user_id}:{_idempotency_key(request)}"
    result = await _ctx(request).economy.purchase_receipt(session.user_id, key)
    if isinstance(result, ShopPurchaseDecline):
        return _purchase_response({"ok": True, "order": None, "rejection": _purchase_decline_payload(result)})
    return _purchase_response({"ok": True, "order": _order_list_payload(result) if result else None})


async def purchase(request: web.Request) -> web.Response:
    session = await _require_login(request)
    await _require_csrf(request, session)
    key = f"web:{session.user_id}:{_idempotency_key(request)}"
    payload = await _read_json(request)
    item_id = _required_bounded_text(payload.get("item_id"), field="Бонус", maximum=64)
    quantity = _bounded_integer(payload.get("quantity", 1), field="Количество", minimum=1, maximum=10)
    expected_price = payload.get("expected_unit_price")
    if expected_price is not None:
        expected_price = _bounded_integer(expected_price, field="Цена", minimum=1, maximum=MAX_CATALOG_PRICE)
    context = _ctx(request)
    if context.settings.shadow_mode:
        raise web.HTTPConflict(text="Покупки отключены во время shadow mode.")
    guild_id = context.settings.guild_id
    expected_access = await access_versions(context.database, guild_id, (session.user_id,))
    await _require_member(request)
    result: ShopOrder | ShopPurchaseDecline
    try:
        async with context.database.transaction() as connection:
            if await access_versions(context.database, guild_id, (session.user_id,), connection=connection) != expected_access:
                raise web.HTTPServiceUnavailable(text="Роли Discord изменились. Проверьте результат покупки и повторите попытку.")
            prior = await context.economy.purchase_receipt(session.user_id, key, connection=connection)
            if prior is None:
                await context.activity.credit_live_activity(user_id=int(session.user_id), connection=connection)
            try:
                result = await context.economy.buy(
                    session.user_id, item_id, eligible=True, idempotency_key=key, quantity=quantity,
                    expected_unit_price=expected_price, require_quote=True, defer_delivery=True, connection=connection,
                )
            except _PURCHASE_DECLINES:
                decline = await context.economy.purchase_receipt(session.user_id, key, connection=connection)
                if not isinstance(decline, ShopPurchaseDecline):
                    raise
                result = decline
            if prior is None and isinstance(result, ShopOrder):
                await context.repository.audit(
                    actor_user_id=session.user_id, action="shop_purchase", target_type="shop_order",
                    target_id=result.order_id, connection=connection,
                    detail={"mutation_type": "purchase", "item_id": item_id, "quantity": quantity,
                            "amount": -result.total_cost, "reason": "member_purchase", "result": result.status},
                )
    except OperationalError as error:
        if not sqlite_lock_contention(error):
            raise
        raise web.HTTPServiceUnavailable(text="Магазин временно занят. Проверьте результат покупки.") from error
    if isinstance(result, ShopPurchaseDecline):
        return _purchase_response({"ok": False, **_purchase_decline_payload(result)}, status=409)
    return _purchase_response({"ok": True, "order": _order_list_payload(result)}, status=201)


def _detect_image(data: bytes) -> tuple[str, str] | None:
    formats = {
        "PNG": ("image/png", ".png"),
        "JPEG": ("image/jpeg", ".jpg"),
        "WEBP": ("image/webp", ".webp"),
    }
    try:
        with Image.open(io.BytesIO(data)) as image:
            detected = formats.get(str(image.format or "").upper())
            width, height = image.size
            if detected is None or width < 1 or height < 1:
                return None
            if width > 12_000 or height > 12_000 or width * height > 40_000_000:
                return None
            image.verify()
        return detected
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        return None


def _private_upload_path(root: Path, storage_name: str, *, follow_leaf: bool = True) -> Path:
    relative = Path(storage_name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("unsafe private upload path")
    resolved_root = root.resolve()
    path = resolved_root / relative
    target = path.resolve() if follow_leaf else path.parent.resolve() / path.name
    if resolved_root not in target.parents:
        raise ValueError("private upload path escapes root")
    return target


def _private_upload_stage(destination: Path) -> Path:
    return destination.with_name(destination.name + ".tmp")


def _remove_unclaimed_upload_files(root: Path, storage_name: str) -> None:
    destination = _private_upload_path(root, storage_name, follow_leaf=False)
    # Once staging is gone, a delayed writer cannot publish the destination.
    _private_upload_stage(destination).unlink(missing_ok=True)
    destination.unlink(missing_ok=True)


def _remove_claimed_upload_file(root: Path, storage_name: str) -> None:
    destination = _private_upload_path(root, storage_name, follow_leaf=False)
    if destination != root.resolve() / storage_name:
        raise ValueError("private upload directory is redirected")
    if os.name != "posix":
        destination.unlink(missing_ok=True)
        return
    try:
        directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return
    try:
        with suppress(FileNotFoundError):
            os.unlink(destination.name, dir_fd=directory)
        # A previous attempt may have unlinked the file without persisting the directory entry.
        os.fsync(directory)
    finally:
        os.close(directory)


def _write_private_upload(temporary: Path, destination: Path, data: bytes) -> None:
    # Opening an existing stage keeps a delayed worker from recreating a cleaned file.
    with temporary.open("r+b") as handle:
        handle.write(data)
    os.replace(temporary, destination)


async def _purge_expired_uploads(context: WebContext) -> None:
    stale = await context.repository.expire_unclaimed_uploads()
    removed = []
    for storage_name in stale:
        try:
            await asyncio.to_thread(_remove_unclaimed_upload_files, context.upload_root, storage_name)
        except (OSError, ValueError, RuntimeError):
            LOGGER.warning("Could not remove an expired private upload")
        else:
            removed.append(storage_name)
    if removed:
        await context.repository.mark_unclaimed_upload_files_removed(removed)


async def _wait_for_upload_ready(
    repository: WebRepository,
    *,
    upload_id: str,
    user_id: str,
) -> bool:
    for _ in range(40):
        row = await repository.upload_status(upload_id, user_id)
        if row is None or row.get("deleted_at"):
            return False
        if row.get("ready_at"):
            return True
        await asyncio.sleep(0.05)
    raise web.HTTPConflict(
        text="Эта загрузка ещё обрабатывается. Повторите запрос с тем же ключом."
    )


async def _web_application_blocker(request: web.Request, session: WebSession) -> str | None:
    context = _ctx(request)
    settings = context.settings
    # Site access through support does not imply membership. Check the actual Discord roles.
    roles = await _fresh_roles(request, session)
    if not _has_member_site_access(settings, roles):
        raise web.HTTPForbidden(text="Основная роль семьи больше не активна.")
    if await load_open_return(context.database, settings.guild_id, int(session.user_id)) is not None:
        if not _is_tech_support_agent(settings, roles):
            raise web.HTTPForbidden(text="Подайте заявку на возвращение через канал заявок в Discord.")
        return "Подайте заявку на возвращение через канал заявок в Discord."
    if settings.member_role_id in roles:
        return "У вас уже есть роль FQ. Повторная заявка не требуется."
    return None


async def upload_application_image(request: web.Request) -> web.Response:
    session = await _require_csrf(request)
    if blocker := await _web_application_blocker(request, session):
        raise web.HTTPConflict(text=blocker)
    idempotency_key = _idempotency_key(request)
    slots = _ctx(request).upload_slots
    if slots is None:
        raise web.HTTPServiceUnavailable(text="Загрузка временно недоступна.")
    try:
        await asyncio.wait_for(slots.acquire(), timeout=1.0)
    except TimeoutError:
        raise web.HTTPTooManyRequests(
            text="Слишком много одновременных загрузок. Повторите позже.",
            headers={"Retry-After": "5"},
        ) from None
    try:
        try:
            return await asyncio.wait_for(
                _upload_application_image_locked(
                    request, session=session, idempotency_key=idempotency_key
                ),
                timeout=UPLOAD_BODY_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            raise web.HTTPRequestTimeout(
                text="Загрузка не завершилась вовремя. Повторите запрос."
            ) from None
    finally:
        slots.release()


async def _upload_application_image_locked(
    request: web.Request,
    *,
    session: WebSession,
    idempotency_key: str,
) -> web.Response:
    if request.content_length is not None and request.content_length > MAX_UPLOAD_BYTES + 64 * 1024:
        raise web.HTTPRequestEntityTooLarge(
            max_size=MAX_UPLOAD_BYTES, actual_size=request.content_length
        )
    if not request.content_type.startswith("multipart/"):
        raise web.HTTPUnsupportedMediaType(text="Ожидается multipart-загрузка.")
    reader = await request.multipart()
    data = bytearray()
    found = False
    async for part in reader:
        if part.name != "screenshot":
            raise web.HTTPBadRequest(text="Разрешено только поле screenshot.")
        if found:
            raise web.HTTPBadRequest(text="Разрешён только один скриншот.")
        found = True
        while True:
            chunk = await part.read_chunk(size=64 * 1024)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_UPLOAD_BYTES:
                raise web.HTTPRequestEntityTooLarge(
                    max_size=MAX_UPLOAD_BYTES, actual_size=len(data)
                )
    if not data:
        raise web.HTTPBadRequest(text="Скриншот обязателен.")
    detected = _detect_image(bytes(data))
    if detected is None:
        raise web.HTTPUnsupportedMediaType(text="Разрешены только PNG, JPEG и WebP.")
    media_type, extension = detected
    context = _ctx(request)
    # A slow multipart upload can outlive the user's eligibility or session.
    if blocker := await _web_application_blocker(request, session):
        raise web.HTTPConflict(text=blocker)
    await _purge_expired_uploads(context)
    root = context.upload_root.resolve()
    free_bytes = await asyncio.to_thread(lambda: shutil.disk_usage(root).free)
    if free_bytes - len(data) < MIN_UPLOAD_FREE_BYTES:
        raise web.HTTPInsufficientStorage(text="Недостаточно места для безопасной загрузки.")
    content_sha256 = hashlib.sha256(data).hexdigest()

    reservation = None
    for _ in range(2):
        upload_id = secrets.token_hex(16)
        relative = Path("applications") / upload_id[:2] / f"{upload_id}{extension}"
        try:
            reservation = await context.repository.reserve_upload(
                upload_id=upload_id,
                user_id=session.user_id,
                storage_name=relative.as_posix(),
                media_type=media_type,
                size_bytes=len(data),
                sha256=content_sha256,
                idempotency_key=idempotency_key,
            )
        except UploadIdempotencyConflict:
            raise web.HTTPConflict(
                text="Idempotency-Key уже использован для другого файла."
            ) from None
        except UploadQuotaError:
            raise web.HTTPTooManyRequests(
                text="Лимит неподтверждённых скриншотов исчерпан.",
                headers={"Retry-After": "3600"},
            ) from None
        if reservation.created:
            break
        if reservation.ready or await _wait_for_upload_ready(
            context.repository,
            upload_id=reservation.upload_id,
            user_id=session.user_id,
        ):
            return _json_response(
                {"ok": True, "upload_id": reservation.upload_id}, status=200
            )
        reservation = None
    if reservation is None or not reservation.created:
        raise web.HTTPConflict(text="Не удалось зарезервировать загрузку.")

    try:
        destination = _private_upload_path(root, reservation.storage_name, follow_leaf=False)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = _private_upload_stage(destination)
        temporary.touch(exist_ok=False)
        await asyncio.to_thread(_write_private_upload, temporary, destination, bytes(data))
    except (Exception, asyncio.CancelledError):
        try:
            await context.repository.abandon_upload(reservation.upload_id, session.user_id)
        except Exception:
            LOGGER.warning("Could not abandon a failed private upload")
        raise
    # An interrupted completion can have committed. Let the reservation state
    # decide retention instead of deleting a possibly ready or claimed file.
    if not await context.repository.complete_upload(reservation.upload_id, session.user_id):
        raise RuntimeError("private upload reservation disappeared")
    return _json_response(
        {"ok": True, "upload_id": reservation.upload_id}, status=201
    )


def _candidate_application_event(event: ApplicationAuditEvent) -> dict[str, Any]:
    public_reason = (event.detail or {}).get("public_reason")
    detail = {"public_reason": public_reason} if isinstance(public_reason, str) and public_reason else None
    return _serialize(replace(event, detail=detail))


_CANDIDATE_NEXT_ACTION = {
    ApplicationStatus.NEW: "wait_for_review",
    ApplicationStatus.IN_REVIEW: "wait_for_review",
    ApplicationStatus.NEEDS_INFO: "reply_in_ticket",
    ApplicationStatus.INTERVIEW: "arrange_interview",
    ApplicationStatus.ACCEPTED_PENDING_ROLE: "wait_for_role",
    ApplicationStatus.REJECTED: "check_resubmission",
    ApplicationStatus.CHECK_REFUSED: "check_resubmission",
    ApplicationStatus.WITHDRAWN: "check_resubmission",
}


async def _candidate_application_ticket(
    context: WebContext, service: ApplicationService, application: ApplicationRecord, user_id: str,
) -> dict[str, str | None]:
    if application.status not in ACTIVE_STATUSES or application.closed_at is not None or application.redacted_at is not None:
        return {"state": "closed", "url": None}
    guild_id = context.settings.guild_id
    channel_id = await service.get_discord_ticket_channel(application.application_id, int(user_id), guild_id)
    if channel_id is None:
        return {"state": "pending", "url": None}
    verify = getattr(context.discord, "application_ticket_visible", None)
    if callable(verify) and await verify(channel_id, application.application_id, user_id):
        # Do not return a URL if the ticket was closed or replaced during the Discord check.
        receipt = await service.get_discord_ticket_channel(application.application_id, int(user_id), guild_id)
        if receipt == channel_id:
            return {"state": "ready", "url": f"https://discord.com/channels/{guild_id}/{channel_id}"}
    return {"state": "unavailable", "url": None}


async def api_my_application(request: web.Request) -> web.Response:
    session = await _require_login(request)
    current_roles = None
    if session.support_static_only:
        current_roles = await _active_discord_member_roles(request, session.user_id)
        if current_roles is None:
            raise web.HTTPForbidden(text="Статус заявки доступен участникам сервера GOD.")
        await _require_session_still_active(request, session)
    context = _ctx(request)
    service = context.application_service
    if service is None:
        return _json_response({"ok": True, "application": None, "events": []})
    return_case = await load_open_return(context.database, context.settings.guild_id, int(session.user_id))
    return_info = None
    return_action = None
    if return_case is not None:
        return_info = {"number": str(return_case.case_id), "can_apply": False}
        lookup = getattr(context.discord, "active_application_membership", None)
        attached_application_id = return_case.application_id
        if callable(lookup):
            try:
                member = await lookup(session.user_id)
            except DiscordUnavailable:
                return_action = "verify_return_presence"
            else:
                if member is None:
                    return_action = "join_discord_for_return"
                elif not await visit_matches(context.database, return_case, member[1]):
                    attached_application_id = None
                    return_action = "verify_return_in_discord"
                else:
                    return_action = "start_return_application"
                return_info["can_apply"] = return_action in {"verify_return_in_discord", "start_return_application"}
        else:
            return_action = "verify_return_presence"
        application_id = attached_application_id
    else:
        row = await context.database.fetchone(
            """SELECT application_id FROM applications WHERE applicant_user_id=?
               ORDER BY submitted_at DESC, rowid DESC LIMIT 1""",
            (session.user_id,),
        )
        application_id = str(row["application_id"]) if row is not None else None
    if application_id is None:
        if return_info is not None:
            retry_at = await service.next_submission_at(int(session.user_id))
            return_info["can_apply"] = return_info["can_apply"] and retry_at is None
            if return_info["can_apply"] and await context.database.fetchval(
                """SELECT EXISTS(SELECT 1 FROM applications WHERE applicant_user_id=?
                   AND status IN ('new','in_review','needs_info','interview','accepted_pending_role'))""",
                (session.user_id,),
            ):
                return_info["can_apply"] = False
                return_action = "wait_for_previous_application"
            await _require_session_still_active(request, session)
            return _json_response({"ok": True, "application": None, "events": [], "return_case": return_info,
                                   "next_action": return_action, "retry_at": retry_at.isoformat() if retry_at else None})
        return _json_response({"ok": True, "application": None, "events": []})
    application = await service.get(application_id, include_personal=True)
    assert application is not None
    if str(application.applicant_user_id) != session.user_id:
        raise web.HTTPNotFound(text="Заявка не найдена.")
    events = await service.audit_log(application.application_id, include_sensitive=True)
    retry_at = await service.next_submission_at(int(session.user_id)) if application.status in {"rejected", "withdrawn"} else None
    ticket = await _candidate_application_ticket(context, service, application, session.user_id)
    if application.status == ApplicationStatus.ACCEPTED:
        try:
            if not session.support_static_only:
                current_roles = await _active_discord_member_roles(request, session.user_id)
        except web.HTTPServiceUnavailable:
            next_action = "verify_family_role"
        else:
            next_action = (
                "open_dashboard" if current_roles is not None and context.settings.member_role_id in current_roles
                else "family_role_inactive"
            )
    elif application.status == ApplicationStatus.NEW and ticket["state"] == "pending":
        next_action = "wait_for_ticket"
    else:
        next_action = _CANDIDATE_NEXT_ACTION[ApplicationStatus(application.status)]
    if return_info is not None:
        # A closed application keeps its decision and cooldown, even if Discord blocks a new return.
        if next_action == "check_resubmission" and not return_info["can_apply"]:
            next_action = return_action
        return_info["can_apply"] = return_info["can_apply"] and application.status not in ACTIVE_STATUSES and retry_at is None
    await _require_session_still_active(request, session)
    return _json_response(
        {
            "ok": True,
            "application": _serialize(application),
            "events": [_candidate_application_event(event) for event in events],
            "retry_at": retry_at.isoformat() if retry_at is not None else None,
            "next_action": next_action,
            "ticket": ticket,
            **({"return_case": return_info} if return_info is not None else {}),
        }
    )


async def submit_application(request: web.Request) -> web.Response:
    session = await _require_csrf(request)
    idempotency_key = _idempotency_key(request)
    context = _ctx(request)
    service = context.application_service
    if service is None:
        raise web.HTTPServiceUnavailable(text="Приём заявок временно недоступен.")
    payload = await _read_json(request)
    blocker = await _web_application_blocker(request, session)
    upload_id = str(payload.pop("upload_id", "") or "")
    consent = payload.pop("consent", False)
    if consent is not True:
        raise web.HTTPBadRequest(text="Необходимо согласие с правилами.")
    limits = {
        "static_id": (1, 32),
        "real_name": (1, 80),
        "birthday": (8, 10),
        "city": (1, 80),
        "about": (10, 2000),
        "games": (1, 1000),
        "online_time": (1, 200),
        "timezone": (1, 64),
        "join_reason": (10, 2000),
        "referral_source": (1, 500),
    }
    normalized: dict[str, Any] = {}
    if "character_first_name" in payload or "character_surname" in payload:
        parts = normalize_character_name_parts(payload.get("character_first_name"), payload.get("character_surname"))
        if parts is None:
            raise web.HTTPBadRequest(text="Укажите имя и фамилию персонажа. Вместе — до 80 символов.")
        normalized["character_first_name"], normalized["character_surname"] = parts
        normalized["character_name"] = " ".join(parts)
    else:
        limits["game_nickname"] = (2, 64)
    for key, (minimum, maximum) in limits.items():
        value = str(payload.get(key) or "").strip()
        if not minimum <= len(value) <= maximum:
            raise web.HTTPBadRequest(text=f"Поле {key} заполнено некорректно.")
        normalized[key] = value
    static_id = normalize_static_id(normalized["static_id"])
    if static_id is None:
        raise web.HTTPBadRequest(text="Укажите корректный Static ID цифрами.")
    normalized["static_id"] = static_id
    try:
        age = int(payload.get("ooc_age"))
        date.fromisoformat(normalized["birthday"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Возраст или дата рождения указаны некорректно.") from None
    if not 1 <= age <= 120:
        raise web.HTTPBadRequest(text="Возраст должен быть реальным числом.")
    normalized["ooc_age"] = age
    normalized["recruiter"] = str(payload.get("recruiter") or "").strip()[:100]
    normalized["consent"] = True
    canonical = json.dumps([normalized, upload_id], sort_keys=True, separators=(",", ":"))
    submission = ApplicationWebSubmission(
        upload_id=upload_id,
        key_digest=context.repository.digest(f"application-idempotency:{session.user_id}", idempotency_key),
        request_digest=context.repository.digest(f"application-submission-v1:{session.user_id}", canonical),
    )
    try:
        if blocker:
            # A lost success response can be retried after admission. Never create a new application here.
            async with context.database.read_transaction() as connection:
                application = await service._web_submission_record(connection, int(session.user_id), submission)
            if application is None:
                raise web.HTTPConflict(text=blocker)
        else:
            application = await service.submit(int(session.user_id), normalized, web_submission=submission)
    except ApplicationAttachmentUnavailableError:
        raise web.HTTPBadRequest(text="Сначала загрузите действующий скриншот.") from None
    except ApplicationAttachmentClaimError:
        raise web.HTTPConflict(text="Скриншот уже использован другой заявкой.") from None
    except ActiveApplicationError:
        raise web.HTTPConflict(text="У вас уже есть открытая заявка.") from None
    except ApplicationRetryError as exc:
        retry_at = exc.retry_at.astimezone(ZoneInfo("Europe/Moscow"))
        raise web.HTTPConflict(text=f"Подать новую заявку можно с {retry_at:%d.%m.%Y %H:%M} МСК.") from exc
    except ReturnCaseConflict as exc:
        raise web.HTTPConflict(text="Подайте заявку на возвращение через канал заявок в Discord.") from exc
    except (ApplicationConflictError, MemberIdentityConflict) as exc:
        raise web.HTTPConflict(text=str(exc)) from exc
    return _json_response(
        {"ok": True, "application": _serialize(application)}, status=201
    )


def _identity_profile(identity: MemberIdentity | None, *, leave: dict | None = None) -> web.Response:
    payload = None if identity is None else {
        "static_id": identity.static_id,
        "display_name": identity.display_name,
        "nickname": identity.nickname,
        "verified": identity.verified,
        "sync_status": identity.sync_status,
        **({"leave": leave} if leave else {}),
    }
    response = _json_response({"ok": True, "identity": payload})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def api_my_identity(request: web.Request) -> web.Response:
    session = await _require_login(request)
    context = _ctx(request)
    service = context.application_service
    if service is None:
        raise web.HTTPServiceUnavailable(text="Привязка Static ID временно недоступна.")
    actor = int(session.user_id)
    identity = await service.identities.get(context.settings.guild_id, actor)
    label = None
    if identity and identity.verified:
        from .family_leave import presence_labels
        async with context.database.read_transaction() as connection:
            labels = await presence_labels(connection, context.settings.guild_id, user_id=actor)
        if (labels and context.settings.member_role_id in await _roles_for_read(request, session)
                and await load_open_return(context.database, context.settings.guild_id, actor) is None):
            label = labels.get(str(actor))
    return _identity_profile(identity, leave=label)


def _staff_application_payload(application: ApplicationRecord) -> dict[str, Any]:
    result = _serialize(application)
    result["applicant_user_id"] = str(application.applicant_user_id)
    personal = result["personal_data"]
    available = False
    if isinstance(personal, dict):
        discord_image = personal.pop("image", None)
        web_upload = personal.pop("screenshot", None)
        personal.pop("attachment_storage_key", None)
        available = (
            isinstance(discord_image, dict) and bool(discord_image.get("base64"))
            or isinstance(web_upload, dict) and bool(web_upload.get("upload_id"))
        )
    result["screenshot_available"] = available
    return result


async def staff_applications(request: web.Request) -> web.Response:
    await _require_staff(request)
    service = _ctx(request).application_service
    if service is None:
        return _json_response({"ok": True, "applications": []})
    status = str(request.query.get("status") or "").strip() or None
    async with aclosing(service.staff_queue(status, limit=250)) as records:
        rows = [_staff_application_payload(record) async for record in records]
    return _json_response({"ok": True, "applications": rows})


def _encode_application_notification_cursor(created_at: str, event_id: str) -> str:
    payload = json.dumps([created_at, event_id], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_application_notification_cursor(cursor: str) -> tuple[str, str]:
    try:
        if not cursor or len(cursor) > 1024 or not re.fullmatch(r"[A-Za-z0-9_-]+", cursor):
            raise ValueError("invalid cursor")
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        value = json.loads(raw)
        if not isinstance(value, list) or len(value) != 2 or not all(isinstance(item, str) for item in value):
            raise ValueError("invalid cursor")
        if not (1 <= len(value[0]) <= 128 and 1 <= len(value[1]) <= 128 and value[1].isprintable()):
            raise ValueError("invalid cursor")
        timestamp = datetime.fromisoformat(value[0])
        if timestamp.tzinfo is None:
            raise ValueError("timestamp must include timezone")
        return value[0], value[1]
    except (ValueError, TypeError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise web.HTTPBadRequest(text="Недействительный курсор уведомлений.") from None


async def staff_application_notifications(request: web.Request) -> web.Response:
    await _require_staff(request)
    database = _ctx(request).database
    supplied_cursor = "after" in request.query
    cursor = request.query.get("after")
    if supplied_cursor:
        if cursor is None:
            raise web.HTTPBadRequest(text="Недействительный курсор уведомлений.")
        created_at, event_id = _decode_application_notification_cursor(cursor)
    else:
        latest = await database.fetchone(
            "SELECT created_at, event_id FROM application_events "
            "WHERE event_type = 'submitted' ORDER BY created_at DESC, event_id DESC LIMIT 1"
        )
        next_cursor = (
            _encode_application_notification_cursor(str(latest["created_at"]), str(latest["event_id"]))
            if latest is not None
            else _encode_application_notification_cursor("0001-01-01T00:00:00+00:00", "baseline")
        )
        return _json_response({"ok": True, "events": [], "next_cursor": next_cursor})

    rows = await database.fetchall(
        "SELECT event_id, application_id, created_at FROM application_events "
        "WHERE event_type = 'submitted' AND (created_at > ? OR (created_at = ? AND event_id > ?)) "
        "ORDER BY created_at, event_id LIMIT 100",
        (created_at, created_at, event_id),
    )
    events = [
        {
            "event_id": str(row["event_id"]),
            "application_id": str(row["application_id"]),
            "submitted_at": str(row["created_at"]),
        }
        for row in rows
    ]
    next_cursor = (
        _encode_application_notification_cursor(str(rows[-1]["created_at"]), str(rows[-1]["event_id"]))
        if rows else cursor
    )
    return _json_response({"ok": True, "events": events, "next_cursor": next_cursor})


def _application_cooldown_payload(policy: ApplicationRetryPolicy) -> dict[str, Any]:
    data = asdict(policy)
    return {**data, "revision": _economy_request_hash(data)}


async def staff_application_cooldown(request: web.Request) -> web.Response:
    session = await _require_login(request)
    roles = await _fresh_roles(request, session)
    context = _ctx(request)
    if not _can_manage_application_cooldown(context.settings, session.user_id, roles):
        raise web.HTTPForbidden(text="Общий срок повторной подачи настраивает руководство GOD.")
    service = context.application_service
    if service is None:
        raise web.HTTPServiceUnavailable(text="Сервис заявок сейчас недоступен.")
    if request.method in {"GET", "HEAD"}:
        async with context.database.read_transaction() as connection:
            policy = await service.retry_policy(connection=connection)
        response = _json_response({"ok": True, "cooldown": _application_cooldown_payload(policy)})
        response.headers["Cache-Control"] = "private, no-store"
        return response

    await _require_csrf(request, session)
    body = await _read_json(request)
    requested = ApplicationRetryPolicy(
        enabled=_strict_boolean(body.get("enabled"), field="enabled"),
        duration_hours=_bounded_integer(body.get("duration_hours"), field="duration_hours",
                                        minimum=1, maximum=MAX_APPLICATION_RETRY_HOURS),
    )
    expected = body.get("expected_revision")
    if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise web.HTTPBadRequest(text="Загрузите текущую настройку срока перед сохранением.")

    async def mutate(connection: Any) -> EconomyMutationResult:
        current = await service.retry_policy(connection=connection)
        if not secrets.compare_digest(expected, _application_cooldown_payload(current)["revision"]):
            raise web.HTTPConflict(text="Правило уже изменилось. Загрузите текущую настройку.")
        await service.save_retry_policy(requested, actor_user_id=int(session.user_id), connection=connection)
        return EconomyMutationResult(
            response={"ok": True, "cooldown": _application_cooldown_payload(requested)}, status=200,
            audit_action="application_cooldown_update", target_type="guild", target_id=str(context.settings.guild_id),
            audit_detail={"before": asdict(current), "after": asdict(requested)},
        )

    return await _execute_economy_mutation(
        request, session, route_key="applications.retry_policy",
        normalized_request={**asdict(requested), "expected_revision": expected}, mutate=mutate,
    )


def _decode_application_archive_cursor(cursor: str, filter_key: str) -> tuple[str, str]:
    try:
        value = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if (
            not isinstance(value, list) or len(value) != 3
            or not all(isinstance(item, str) for item in value)
            or value[0] != filter_key or not 1 <= len(value[1]) <= 64
            or not 1 <= len(value[2]) <= 128 or not value[2].isprintable()
            or datetime.fromisoformat(value[1]).tzinfo is None
        ):
            raise ValueError("invalid cursor")
        return value[1], value[2]
    except (ValueError, RecursionError):
        raise web.HTTPBadRequest(text="Недействительная страница заявок.") from None


async def staff_application_search(request: web.Request) -> web.Response:
    session, _ = await _require_staff(request)
    await _require_csrf(request, session)
    payload = await _read_json(request)
    status_input = _optional_bounded_text(payload.get("status"), field="Статус", maximum=32)
    try:
        status = ApplicationStatus(status_input) if status_input else None
    except ValueError:
        raise web.HTTPBadRequest(text="Неизвестный статус заявки.") from None
    query = normalize_archive_query(
        _optional_bounded_text(payload.get("q"), field="Поиск", maximum=80)
    )
    action_required = payload.get("action_required", False)
    if not isinstance(action_required, bool):
        raise web.HTTPBadRequest(text="Некорректный режим очереди.")
    cursor = _optional_bounded_text(payload.get("cursor"), field="Страница", maximum=512)
    limit_input = payload.get("limit")
    limit = APPLICATION_ARCHIVE_DEFAULT_PAGE_SIZE if limit_input is None else _bounded_integer(
        limit_input, field="Количество", minimum=1, maximum=APPLICATION_ARCHIVE_MAX_PAGE_SIZE,
    )
    filter_parts = [status, query]
    if action_required:
        filter_parts.append(True)
    filter_key = hashlib.sha256(json.dumps(filter_parts).encode("ascii")).hexdigest()
    after = _decode_application_archive_cursor(cursor, filter_key) if cursor else None
    service = _ctx(request).application_service
    if service is None:
        return _json_response({"ok": True, "applications": [], "next_cursor": None})
    items, next_page = await service.staff_archive(
        status=status, query=query, after=after, limit=limit, action_required=action_required,
    )
    next_cursor = None
    if next_page is not None:
        next_cursor = base64.urlsafe_b64encode(
            json.dumps([filter_key, *next_page], separators=(",", ":")).encode("ascii")
        ).decode("ascii")
    return _json_response({"ok": True, "applications": _serialize(items), "next_cursor": next_cursor})


async def staff_application_detail(request: web.Request) -> web.Response:
    session, roles = await _require_staff(request)
    context = _ctx(request)
    service = context.application_service
    if service is None:
        raise web.HTTPServiceUnavailable(text="Заявки временно недоступны.")
    application_id = str(request.match_info["application_id"])
    application = await service.get(application_id, include_personal=True)
    if application is None:
        raise web.HTTPNotFound(text="Заявка не найдена.")
    staff_payload = _staff_application_payload(application)
    if staff_payload["screenshot_available"] and await context.database.fetchval(
        "SELECT 1 FROM application_attachment_purges WHERE application_id=?", (application_id,),
    ):
        staff_payload["screenshot_available"] = False
    role_state = None
    if application.status == ApplicationStatus.ACCEPTED_PENDING_ROLE:
        role_state = await context.database.fetchone(
            f"""SELECT r.role_review_required_at IS NOT NULL AS role_review_required,
                   {APPLICATION_APPROVER_DENIAL_SQL} AS role_approver_recheck_required
               FROM application_static_reservations r JOIN applications a USING(application_id)
               WHERE r.application_id=? AND r.application_version=? AND r.guild_id=? AND r.user_id=?
                 AND a.status='accepted_pending_role' AND a.version=r.application_version AND a.applicant_user_id=r.user_id""",
            (*APPLICATION_APPROVER_DENIAL_RECEIPTS,
             application_id, application.version, context.settings.guild_id, application.applicant_user_id),
        )
    staff_payload["role_review_required"] = bool(role_state and role_state["role_review_required"])
    staff_payload["role_approver_recheck_required"] = bool(role_state and role_state["role_approver_recheck_required"])
    delivery = await read_application_delivery(
        context.database, context.settings.guild_id, application,
        role_review_required=staff_payload["role_review_required"] or staff_payload["role_approver_recheck_required"],
    )
    events = await service.audit_log(application_id, include_sensitive=True)
    previous = await service.prior_submissions(application_id)
    return_case = await staff_return_dossier(
        service, context.settings, application, actor_id=int(session.user_id), role_ids=roles, now=datetime.now(UTC),
    )
    claim = await identity_transfer_details(context.database, context.settings.guild_id, application_id)
    transfer = None
    if claim is not None:
        actor_id = int(session.user_id)
        can_review = can_review_restricted_return(context.settings, actor_id, roles)
        latest = next((e.detail for e in reversed(events) if e.event_type == MANUAL_TRANSFER_REVIEW), None)
        recheck = (latest and application.closed_at is None and application.status != ApplicationStatus.ACCEPTED_PENDING_ROLE
                   and latest["application_version"] < application.version)
        transfer = {
            **({"recheck_required": True} if recheck else {}),
            "static_id": claim["static_id"], "old_user_id": str(claim["old_user_id"]),
            "confirmed_at": claim["confirmed_at"], "leadership": can_review,
            "old_secondary": bool(claim["old_secondary"]),
            "can_confirm": can_review and (claim["confirmed_at"] is None or bool(recheck))
            and not context.settings.shadow_mode and application.closed_at is None
            and not claim["old_secondary"]
            and application.status in {ApplicationStatus.NEW, ApplicationStatus.IN_REVIEW, ApplicationStatus.NEEDS_INFO,
                                       ApplicationStatus.INTERVIEW}
            and actor_id not in {claim["old_user_id"], claim["new_user_id"]}
            and not ({claim["old_user_id"], claim["new_user_id"]} & context.settings.superadmin_user_ids),
        }
    if return_case is not None:
        return_case["assignment_history"] = [
            {"assigned_at": event.created_at.isoformat(), "reviewer_user_id": event.detail["reviewer_user_id"],
             "previous_reviewer_user_id": event.detail.get("previous_reviewer_user_id")}
            for event in reversed(events)
            if event.event_type == "return_assignment" and event.detail and "reviewer_user_id" in event.detail
        ][:5]
    if return_case is not None and application.status == ApplicationStatus.ACCEPTED:
        identity = await service.identities.get(context.settings.guild_id, application.applicant_user_id)
        cabinet_state = "unverified"
        try:
            async with asyncio.timeout(3):
                applicant_roles = await context.discord.roles_for(str(application.applicant_user_id))
        except (DiscordUnavailable, TimeoutError):
            pass
        else:
            active_return = await load_open_return(context.database, context.settings.guild_id, application.applicant_user_id)
            family_active = context.settings.member_role_id in applicant_roles and active_return is None
            cabinet_state = "ready" if family_active else "unavailable"
        return_case["post_acceptance"] = {
            "nickname": identity.sync_status if identity is not None and identity.verified else "unverified",
            "cabinet": cabinet_state,
        }
    timeline = await EventTimeline(context.database).for_application(context.settings.guild_id, application_id)
    from .application_annulment_web import can_annul_application

    can_annul = (
        application.status == ApplicationStatus.ACCEPTED
        and application.applicant_user_id != int(session.user_id)
        and application.applicant_user_id not in context.settings.superadmin_user_ids
        and can_annul_application(context.settings, int(session.user_id), roles)
    )
    await context.repository.audit(
        actor_user_id=session.user_id,
        action="application_view",
        target_type="application",
        target_id=application_id,
    )
    return _json_response(
        {
            "ok": True,
            "application": staff_payload,
            **({"is_own_application": True} if application.applicant_user_id == int(session.user_id) else {}),
            "can_annul_application": can_annul,
            "retry_authorized": application.status == ApplicationStatus.REJECTED
                and any(event.event_type == "retry_authorized" for event in events),
            "can_authorize_retry": (
                not context.settings.shadow_mode
                and can_decide_application(context.settings, int(session.user_id), roles)
                and application.applicant_user_id != int(session.user_id)
                and application.applicant_user_id not in context.settings.superadmin_user_ids
                and (return_case is None or return_case["can_decide"])
                and (transfer is None or transfer["confirmed_at"] is not None or transfer["leadership"])
                and await service.can_authorize_retry(application)
            ),
            "admission_annulled": (
                application.status == ApplicationStatus.WITHDRAWN
                and any(event.event_type == "annulled" for event in events)
            ),
            "delivery": delivery,
            "events": [_serialize(event) for event in events],
            "timeline": timeline,
            "previous_applications": [_serialize(item) for item in previous],
            **({"return_case": return_case} if return_case is not None else {}),
            **({"identity_transfer": transfer} if transfer is not None else {}),
        }
    )


async def staff_application_authorize_retry(request: web.Request) -> web.Response:
    session, roles = await _require_staff(request)
    await _require_csrf(request, session)
    _idempotency_key(request)
    context = _ctx(request)
    actor = int(session.user_id)
    settings = context.settings
    if settings.shadow_mode or not can_decide_application(settings, actor, roles):
        raise web.HTTPForbidden(text="Недостаточно прав для повторного допуска.")
    service = context.application_service
    if service is None:
        raise web.HTTPServiceUnavailable(text="Заявки временно недоступны.")
    body = await _read_json(request)
    version = _bounded_integer(body.get("expected_version"), field="Версия заявки",
                               minimum=1, maximum=MAX_SQLITE_INTEGER)
    reason = _optional_bounded_text(body.get("reason"), field="Причина", maximum=1000)
    if not reason:
        raise web.HTTPBadRequest(text="Укажите причину повторного допуска.")
    roles = await _fresh_roles(request, session)
    if not can_decide_application(settings, actor, roles):
        raise web.HTTPForbidden(text="Недостаточно прав для повторного допуска.")
    await _require_session_still_active(request, session)
    try:
        application = await service.authorize_retry(
            str(request.match_info["application_id"]), actor_user_id=actor, expected_version=version,
            reason=reason, protected_user_ids=settings.superadmin_user_ids,
            allow_restricted_return_decision=can_review_restricted_return(settings, actor, roles),
        )
    except (ApplicationDecisionPermissionError, ReturnReviewAccessDenied) as exc:
        raise web.HTTPForbidden(text=str(exc)) from exc
    except ApplicationNotFoundError as exc:
        raise web.HTTPNotFound(text="Заявка не найдена.") from exc
    except ApplicationConflictError as exc:
        raise web.HTTPConflict(text=str(exc)) from exc
    return _json_response({"ok": True, "application": _staff_application_payload(application)})


async def staff_application_retry_candidate_notice(request: web.Request) -> web.Response:
    session, roles = await _require_staff(request)
    await _require_csrf(request, session)
    context = _ctx(request)
    if not can_decide_application(context.settings, int(session.user_id), roles):
        raise web.HTTPForbidden(text="Недостаточно прав для повторной отправки уведомления.")
    service = context.application_service
    if service is None:
        raise web.HTTPServiceUnavailable(text="Заявки временно недоступны.")
    application_id = str(request.match_info["application_id"])
    body = await _read_json(request)
    version = _bounded_integer(body.get("expected_version"), field="Версия заявки", minimum=1, maximum=2**53 - 1)
    if not await enqueue_candidate_notice_retry(context.database, service.outbox, context.settings.guild_id,
                                               application_id, version):
        raise web.HTTPConflict(text="Повторное уведомление сейчас недоступно. Статус заявки обновлён.")
    return _json_response({"ok": True})


async def staff_application_screenshot(request: web.Request) -> web.Response:
    await _require_staff(request)
    context = _ctx(request)
    if context.application_service is None:
        raise web.HTTPServiceUnavailable(text="Заявки временно недоступны.")
    application = await context.application_service.get(
        request.match_info["application_id"], include_personal=True,
    )
    if application is None or not application.personal_data:
        raise web.HTTPNotFound(text="Скриншот заявки не найден.")

    data, (media_type, extension) = await _application_screenshot_bytes(context, application)
    return web.Response(
        body=data, content_type=media_type,
        headers={"Cache-Control": "private, no-store", "Content-Disposition": f'inline; filename="application{extension}"'},
    )


async def _application_screenshot_bytes(context: WebContext, application):
    personal = application.personal_data
    image = personal.get("image")
    stored = personal.get("screenshot")
    encoded = image.get("base64") if isinstance(image, Mapping) else None
    try:
        if isinstance(encoded, str) and encoded:
            if len(encoded) > 4 * ((MAX_UPLOAD_BYTES + 2) // 3):
                raise ValueError("oversized private screenshot")
            data = await asyncio.to_thread(base64.b64decode, encoded, validate=True)
            expected_hash = image.get("sha256")
        elif isinstance(stored, Mapping) and isinstance(stored.get("upload_id"), str):
            upload = await context.repository.get_application_upload(
                application.application_id, stored["upload_id"], str(application.applicant_user_id),
            )
            if upload is None or int(upload["size_bytes"]) > MAX_UPLOAD_BYTES:
                raise ValueError("unavailable private upload")
            path = _private_upload_path(context.upload_root, str(upload["storage_name"]))

            def read_screenshot() -> bytes:
                with path.open("rb") as handle:
                    return handle.read(MAX_UPLOAD_BYTES + 1)

            data = await asyncio.to_thread(read_screenshot)
            expected_hash = upload["sha256"]
        else:
            raise ValueError("application has no screenshot")
        if len(data) > MAX_UPLOAD_BYTES or (expected_hash and hashlib.sha256(data).hexdigest() != expected_hash):
            raise ValueError("invalid private screenshot")
        detected = await asyncio.to_thread(_detect_image, data)
        if detected is None:
            raise ValueError("unsupported private screenshot")
    except (ValueError, OSError):
        raise web.HTTPNotFound(text="Скриншот заявки не найден.") from None
    visible = await context.database.fetchval(
        """
        SELECT 1 FROM applications a WHERE a.application_id=? AND a.version=? AND a.redacted_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM application_attachment_purges p WHERE p.application_id=a.application_id)
        """, (application.application_id, application.version),
    )
    if visible is None:
        raise web.HTTPNotFound(text="Скриншот заявки не найден.")
    return data, detected


async def staff_application_transition(request: web.Request) -> web.Response:
    session = await _require_login(request)
    await _require_csrf(request, session)
    _idempotency_key(request)
    payload = await _read_json(request)
    session, roles = await _require_staff(request)
    settings = _ctx(request).settings
    can_decide = can_decide_application(settings, int(session.user_id), roles)
    can_review_restricted = can_review_restricted_return(settings, int(session.user_id), roles)
    action = _optional_bounded_text(payload.get("action"), field="Действие", maximum=32)
    status = _optional_bounded_text(payload.get("status"), field="Статус", maximum=32)
    target = None
    if action == "claim":
        if status and status != ApplicationStatus.IN_REVIEW:
            raise web.HTTPBadRequest(text="Взять заявку в работу можно только со статусом «На рассмотрении».")
    else:
        try:
            target = ApplicationStatus(status or action)
        except ValueError:
            raise web.HTTPBadRequest(text="Неизвестное действие или статус заявки.") from None
        if action not in {"", "transition", target}:
            raise web.HTTPBadRequest(text="Действие и статус заявки не совпадают.")
        if target == ApplicationStatus.WITHDRAWN:
            raise web.HTTPForbidden(text="Статус «Анкета отозвана» недоступен в панели заявок.")
        if target in {
            ApplicationStatus.ACCEPTED_PENDING_ROLE, ApplicationStatus.ACCEPTED,
            ApplicationStatus.REJECTED, ApplicationStatus.CHECK_REFUSED,
        } and not can_decide:
            raise web.HTTPForbidden(text="Решения по заявкам доступны рекрутерам и руководству.")
        if target == ApplicationStatus.ACCEPTED:
            raise web.HTTPConflict(text="Бот завершает приём после подтверждённой выдачи роли в Discord.")

    version = payload.get("expected_version")
    expected_version = None if version is None else _bounded_integer(
        version, field="Версия заявки", minimum=1, maximum=MAX_SQLITE_INTEGER,
    )
    reason = _optional_bounded_text(payload.get("reason"), field="Причина", maximum=1000)
    private_note = _optional_bounded_text(payload.get("private_note"), field="Внутренняя заметка", maximum=2000)
    if target == ApplicationStatus.REJECTED and not reason:
        raise web.HTTPBadRequest(text="Укажите причину отказа.")
    application_id = str(request.match_info["application_id"])
    service = _ctx(request).application_service
    if service is None:
        raise web.HTTPServiceUnavailable(text="Заявки временно недоступны.")
    try:
        if target is None:
            application = await service.claim(
                application_id, int(session.user_id), expected_version=expected_version,
                allow_return_review=can_decide, allow_restricted_return_decision=can_review_restricted,
            )
        else:
            application = await service.transition(
                application_id,
                target,
                actor_user_id=int(session.user_id),
                expected_version=expected_version,
                public_reason=reason or None,
                private_note=private_note or None,
                allow_pending_role_return=can_decide,
                allow_return_review=can_decide,
                allow_restricted_return_decision=can_review_restricted,
            )
    except (ApplicationDecisionPermissionError, ReturnReviewAccessDenied) as exc:
        raise web.HTTPForbidden(text=str(exc)) from exc
    except ApplicationNotFoundError:
        raise web.HTTPNotFound(text="Заявка не найдена.") from None
    except (ApplicationConflictError, InvalidApplicationTransition) as exc:
        raise web.HTTPConflict(text="Состояние заявки изменилось. Проверьте текущий статус перед новым решением.") from exc
    except MemberIdentityConflict as exc:
        raise web.HTTPConflict(text=str(exc)) from exc
    return _json_response({"ok": True, "application": _serialize(application)})


async def staff_application_purge(request: web.Request) -> web.Response:
    session, _ = await _require_staff(request, leadership=True)
    await _require_csrf(request, session)
    _idempotency_key(request)
    service = _ctx(request).application_service
    if service is None:
        raise web.HTTPServiceUnavailable(text="Заявки временно недоступны.")
    application_id = str(request.match_info["application_id"])
    try:
        changed = await service.purge_personal_data(application_id, actor_user_id=int(session.user_id))
    except ApplicationNotFoundError:
        raise web.HTTPNotFound(text="Заявка не найдена.") from None
    except ApplicationConflictError:
        raise web.HTTPConflict(text="Состояние заявки изменилось. Проверьте данные перед удалением.") from None
    except (OSError, DatabaseError):
        LOGGER.warning("Application attachment purge could not finish")
        raise web.HTTPServiceUnavailable(text="Не удалось завершить удаление. Проверьте состояние заявки позже.") from None
    application = await service.get(application_id)
    return _json_response(
        {"ok": True, "changed": changed, "application": _serialize(application)}
    )


async def staff_audit(request: web.Request) -> web.Response:
    await _require_staff(request, leadership=True)
    context = _ctx(request)
    try:
        limit = int(request.query.get("limit", "100"))
        rows = await EventTimeline(context.database).recent(
            context.settings.guild_id,
            limit=limit,
            member_id=request.query.get("member_id"),
            application_id=request.query.get("application_id"),
            source=request.query.get("source"),
            moderation_channels=(context.settings.moderation_channel_ids
                                 if context.settings.moderation_all_channels else None),
        )
    except ValueError:
        raise web.HTTPBadRequest(text="Некорректный фильтр журнала.") from None
    progress, oldest = await asyncio.gather(
        context.database.fetchone(
            "SELECT value_json, updated_at FROM service_settings WHERE setting_key = 'audit_delivery_progress'",
        ),
        context.database.fetchval(
            """
            SELECT e.created_at FROM web_audit_events e
            LEFT JOIN discord_audit_delivery_receipts r ON r.event_id = e.event_id
            WHERE r.event_id IS NULL AND e.action <> 'application_view'
            ORDER BY e.created_at, e.event_id LIMIT 1
            """,
        ),
    )
    checked_at = str(progress["updated_at"]) if progress else None
    delivery_progress = json.loads(progress["value_json"]) if progress else {}
    now = datetime.now(UTC)
    age = max(0, int((now - datetime.fromisoformat(oldest)).total_seconds())) if oldest else 0
    return _json_response({
        "ok": True,
        "events": rows,
        "delivery": {
            "checked_at": checked_at,
            "last_delivery_at": delivery_progress.get("last_delivery_at"),
            "oldest_pending_seconds": age,
            "state": "delayed" if (
                not checked_at or now - datetime.fromisoformat(checked_at) > timedelta(minutes=2)
                or delivery_progress.get("destinations_ready") is False or age > 120
            ) else "online",
        },
    })


async def public_site_design(request: web.Request) -> web.Response:
    return _json_response(public_design(await read_design(_ctx(request).database)))


async def staff_site_design(request: web.Request) -> web.Response:
    session = await _require_majestic_recovery_owner(request)
    database = _ctx(request).database
    if request.method in {"GET", "HEAD"}:
        state = await read_design(database)
    else:
        await _require_csrf(request, session)
        payload = await _read_json(request)
        revision = payload.get("revision")
        if type(revision) is not int or revision < 0:
            raise web.HTTPBadRequest(text="Некорректная версия оформления.")
        try:
            design = validate_design(payload.get("design")) if request.method == "PUT" else None
            state = await publish_design(database, owner_id=session.user_id, revision=revision, design=design)
        except SiteDesignConflict as exc:
            raise web.HTTPConflict(text=str(exc)) from None
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
    return _json_response({**public_design(state), "can_revert": state["previous"] is not None})


async def _activity_rules_snapshot(activity: ActivityService, today: date, connection: Any) -> dict[str, Any]:
    tomorrow = today + timedelta(days=1)
    active, _ = await activity.scoring_rules_for(today, connection=connection)
    scheduled, effective_date = await activity.scoring_rules_for(tomorrow, connection=connection)
    return {
        "active": asdict(active),
        "scheduled": asdict(scheduled) if effective_date == tomorrow else None,
        "effective_date": tomorrow.isoformat(),
    }


async def staff_activity_rules(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    context = _ctx(request)
    if request.method in {"GET", "HEAD"}:
        async with context.database.transaction(immediate=False) as connection:
            snapshot = await _activity_rules_snapshot(context.activity, context.activity.local_date(), connection)
        return _json_response({
            "ok": True,
            **snapshot,
            "revision": _economy_request_hash(snapshot),
            "text_cooldown_seconds": context.activity.text_cooldown_seconds,
        })

    await _require_csrf(request, session)
    payload = await _read_json(request)
    reason = _required_bounded_text(payload.get("reason"), field="reason", maximum=300)
    expected_revision = payload.get("expected_revision")
    if "expected_revision" in payload and (
        not isinstance(expected_revision, str) or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None
    ):
        raise web.HTTPBadRequest(text="Некорректная версия правил начисления.")
    optional_fields = {"marathon_photo_points", "marathon_video_points"}
    values = {
        field: _bounded_integer(payload.get(field), field=field, minimum=minimum, maximum=maximum)
        for field, (minimum, maximum) in ACTIVITY_SCORING_BOUNDS.items()
        if field not in optional_fields or field in payload
    }
    for field in MARATHON_DAILY_LIMIT_FIELDS:
        if field in payload:
            values[field] = None if payload[field] is None else _bounded_integer(
                payload[field], field=field, minimum=0, maximum=1_000,
            )

    async def mutate(connection: Any) -> EconomyMutationResult:
        today = context.activity.local_date()
        snapshot = await _activity_rules_snapshot(context.activity, today, connection)
        if expected_revision is not None and not secrets.compare_digest(expected_revision, _economy_request_hash(snapshot)):
            raise web.HTTPConflict(text="Правила изменились. Загрузите актуальные ставки перед сохранением.")
        previous = snapshot["scheduled"] or snapshot["active"]
        rules = ActivityScoringRules(**{**previous, **values})
        try:
            rules.validate()
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from error
        await context.activity.schedule_scoring_rules(
            rules,
            actor_user_id=int(session.user_id),
            connection=connection,
            effective_date=today + timedelta(days=1),
        )
        date_string = snapshot["effective_date"]
        scheduled = asdict(rules)
        saved_revision = _economy_request_hash({**snapshot, "scheduled": scheduled})
        return EconomyMutationResult(
            response={"ok": True, "scheduled": scheduled, "effective_date": date_string, "revision": saved_revision},
            status=200,
            audit_action="activity_rules_update",
            target_type="activity_scoring",
            target_id=date_string,
            audit_detail={"reason": reason, "effective_date": date_string, **scheduled},
        )

    normalized = {**values, "reason": reason}
    if expected_revision is not None:
        normalized["expected_revision"] = expected_revision
    return await _execute_economy_mutation(
        request,
        session,
        route_key="economy.activity_rules",
        normalized_request=normalized,
        mutate=mutate,
    )


async def staff_overlay_tag(request: web.Request) -> web.Response:
    from .gatherings import GatheringConflict, Gatherings

    session = await _require_csrf(request)
    roles = await _fresh_roles(request, session)
    context = _ctx(request)
    settings = context.settings
    actor_id = int(session.user_id)
    leadership = actor_id in settings.superadmin_user_ids or bool(roles & settings.leadership_role_ids & settings.staff_role_ids)
    high = settings.gathering_high_role_id
    if not (leadership or high is not None and high not in {settings.guild_id, settings.member_role_id} and high in roles):
        raise web.HTTPForbidden(text="Добавлять тег к сбору могут руководство и High.")
    if settings.shadow_mode:
        raise web.HTTPConflict(text="Изменения сборов отключены в безопасном режиме.")
    payload = await _read_json(request)
    try:
        tag = normalize_overlay_tag(payload)
        if settings.gathering_announcement_channel_id is None or tag.channel_id != str(settings.gathering_announcement_channel_id):
            raise GatheringConflict("Выберите канал объявлений о сборах GOD.")
        gathering_id = await Gatherings(context.database, settings.guild_id).apply_overlay_tag(
            actor_user_id=actor_id, channel_id=tag.channel_id, request_id=tag.request_id,
            group_id=tag.group_code, tag_label=tag.tag_label, gathering_id=tag.gathering_id,
            allow_other_organizers=leadership,
        )
    except GatheringConflict as exc:
        raise web.HTTPConflict(text=str(exc)) from None
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    except OperationalError:
        raise web.HTTPServiceUnavailable(text="Сбор временно недоступен. Попробуйте ещё раз.") from None
    return _json_response({"ok": True, "request_id": tag.request_id, "gathering_id": gathering_id}, status=202)


async def staff_recruitment_report(request: web.Request) -> web.Response:
    session, roles = await _require_staff(request)
    context = _ctx(request)
    period = request.query.get("period", "30")
    if period not in {"7", "30", "90"}:
        raise web.HTTPBadRequest(text="Выберите период 7, 30 или 90 дней.")
    end = datetime.now(UTC)
    first_day = end.astimezone(context.family_reports.timezone).date() - timedelta(days=int(period) - 1)
    start = context.family_reports.day_start(first_day)
    rows = await context.family_reports.recruitment(start, end)
    can_review_team = (
        _has_full_site_access(context.settings, session.user_id, roles)
        or bool(roles & context.settings.leadership_role_ids)
    )
    if not can_review_team:
        rows = [row for row in rows if str(row["user_id"]) == session.user_id]
    for row in rows:
        row["user_id"] = str(row["user_id"])
    return _json_response({"ok": True, "period": int(period), "rows": rows})


async def admin_family_reports(request: web.Request) -> web.Response:
    context = _ctx(request)
    session = await _require_login(request)
    roles = await _fresh_roles(request, session)
    if not _has_full_site_access(context.settings, session.user_id, roles):
        raise web.HTTPForbidden(text="Рассылку настраивает супер-администратор.")
    reports = context.family_reports
    if request.method in {"GET", "HEAD"}:
        return _json_response({"ok": True, "settings": asdict(await reports.settings())})
    await _require_csrf(request, session)
    if context.settings.shadow_mode:
        raise web.HTTPConflict(text="Рассылка недоступна в безопасном режиме.")
    payload = await _read_json(request)
    try:
        settings = FamilyReportSettings.from_payload(payload)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    resolve_member = getattr(context.discord, "member_for", None)
    for user_id in settings.recipient_ids:
        try:
            if resolve_member is None:
                await context.discord.roles_for(user_id)
            else:
                member = await resolve_member(user_id)
                user = member.get("user")
                if not isinstance(user, Mapping) or user.get("id") != user_id or user.get("bot"):
                    raise web.HTTPBadRequest(text=f"Discord ID {user_id}: нужен участник сервера, не бот.")
        except DiscordUnavailable as exc:
            raise web.HTTPServiceUnavailable(text=f"Не удалось подтвердить участника {user_id} в Discord.") from exc
    async with context.database.transaction() as connection:
        if settings != await reports.settings(connection=connection):
            await reports.save_settings(settings, actor_user_id=int(session.user_id), connection=connection)
            await context.repository.audit(
                actor_user_id=session.user_id,
                action="family_report_settings",
                target_type="service_settings",
                target_id="family_reports",
                detail={"enabled": settings.enabled, "delivery_time": settings.delivery_time,
                        "recipient_count": len(settings.recipient_ids),
                        "voice_idle_days": settings.voice_idle_days,
                        "birthday_horizon_days": settings.birthday_horizon_days,
                        "recruiter_idle_days": settings.recruiter_idle_days},
                connection=connection,
            )
    return _json_response({"ok": True, "settings": asdict(settings)})


async def _scheduled_family_report_delivery(
    context: WebContext, day: date, now: datetime,
) -> dict[str, Any] | None:
    prefix = f"report:{context.settings.guild_id}:{day.isoformat()}:"
    async with context.database.read_transaction() as connection:
        dispatches = await context.family_reports.due_dispatches(now, connection=connection)
        scheduled = next((item for item in dispatches if item.day == day), None)
        async with connection.execute(
            """
            SELECT substr(notification_key, :suffix_start) AS recipient_id, status, recorded_at
            FROM family_notification_receipts
            WHERE notification_key GLOB :prefix
              AND substr(notification_key, :suffix_start) NOT GLOB '*[^0-9]*'
            """,
            {"prefix": prefix + "[0-9]*", "suffix_start": len(prefix) + 1},
        ) as cursor:
            rows = await cursor.fetchall()
    if not rows and scheduled is None:
        return None
    recorded = {row["recipient_id"]: row["status"] for row in rows}
    sent = sum(status == "sent" for status in recorded.values())
    unavailable = len(recorded) - sent
    due = scheduled.settings.recipient_ids if scheduled is not None else ()
    total = len(set(recorded).union(due))
    if sent == total:
        status = "sent"
    elif unavailable == total:
        status = "unavailable"
    elif len(recorded) == total:
        status = "partial"
    else:
        status = "queued"
    delivery = {"day": day.isoformat(), "report_date": (day - timedelta(days=1)).isoformat(),
                "status": status, "total": total, "sent": sent, "unavailable": unavailable}
    if scheduled is not None:
        delivery["scheduled_at"] = scheduled.scheduled_at.isoformat()
    if rows:
        delivery["requested_at"] = min(row["recorded_at"] for row in rows)
    return delivery


def _family_report_delivery_date(delivery: dict[str, Any], include_today: bool) -> dict[str, Any]:
    day = date.fromisoformat(delivery["day"])
    report_day = day if include_today else day - timedelta(days=1)
    return {**delivery, "report_date": report_day.isoformat()}


async def admin_family_report_manual(request: web.Request) -> web.Response:
    session, _ = await _require_staff(request, leadership=True)
    context = _ctx(request)
    reports = context.family_reports
    guild_id = context.settings.guild_id
    now = datetime.now(UTC)
    day = now.astimezone(reports.timezone).date()
    period = request.query.get("period", "yesterday")
    if period not in {"today", "yesterday"}:
        raise web.HTTPBadRequest(text="Недействительный период сводки.")
    include_today = period == "today"

    if request.method == "POST":
        await _require_csrf(request, session)
        if context.settings.shadow_mode:
            raise web.HTTPConflict(text="Рассылка недоступна в безопасном режиме.")
        payload = await _read_json(request)
        period = payload.get("period", "yesterday")
        if period not in ("today", "yesterday"):
            raise web.HTTPBadRequest(text="Недействительный период сводки.")
        include_today = period == "today"
        report_day = day if include_today else day - timedelta(days=1)
        retry = payload.get("retry") is True
        resend = payload.get("resend") is True
        if retry and resend:
            raise web.HTTPBadRequest(text="Выберите одно действие со сводкой.")
        expected_revision = None
        retry_generation = None
        allowed_keys = {"period", "day", "report_date"}
        if retry or resend:
            allowed_keys.update({"retry" if retry else "resend", "expected_revision"})
            expected_revision = payload.get("expected_revision")
            if not valid_manual_report_revision(expected_revision):
                raise web.HTTPBadRequest(text="Недействительное подтверждение повторной отправки.")
        if retry:
            allowed_keys.add("retry_generation")
            retry_generation = _bounded_integer(payload.get("retry_generation"), field="Номер попытки",
                                                minimum=0, maximum=MAX_SQLITE_INTEGER)
        if payload.keys() - allowed_keys:
            raise web.HTTPBadRequest(text="Сводка отправляется по сохранённым настройкам.")
        if not ({"report_date", "day"} & payload.keys()):
            raise web.HTTPConflict(text="Подтвердите дату сводки. Обновите страницу.")
        if ("day" in payload and payload["day"] != day.isoformat()
                or "report_date" in payload and payload["report_date"] != report_day.isoformat()):
            raise web.HTTPConflict(text="Дата сводки изменилась. Обновите страницу.")

        async def queue_and_check_delivery() -> tuple[bool, dict[str, Any]]:
            async with context.database.transaction() as connection:
                try:
                    if retry:
                        dispatch_day, count, created = await reports.queue_manual_report_retry(
                            guild_id, day, now, connection=connection, expected_revision=expected_revision,
                            retry_generation=retry_generation, include_today=include_today,
                        )
                    else:
                        dispatch_day, count, created = await reports.queue_manual_report(
                            guild_id, now, connection=connection, expected_revision=expected_revision,
                            include_today=include_today,
                        )
                except ValueError as exc:
                    raise web.HTTPConflict(text=str(exc)) from None
                if created:
                    await context.repository.audit(
                        actor_user_id=session.user_id,
                        action=("family_report_retry_queued" if retry else
                                "family_report_resend_queued" if resend else "family_report_manual_queued"),
                        target_type="family_report",
                        target_id=dispatch_day.isoformat(),
                        detail={"recipient_count": count, "report_date": report_day.isoformat(),
                                **({"period": "today"} if include_today else {}),
                                **({"retry_generation": retry_generation} if retry else {})},
                        connection=connection,
                    )
            return created, await reports.manual_report_delivery(
                guild_id, dispatch_day, recipient_count=count,
                revision=expected_revision if retry else None, include_today=include_today,
            )

        try:
            created, delivery = await retry_sqlite_lock(queue_and_check_delivery, retry_delays=(0.25,))
        except OperationalError as error:
            if not sqlite_lock_contention(error):
                raise
            raise web.HTTPServiceUnavailable(
                text="База сводок временно занята. Подождите несколько секунд и повторите отправку.",
                headers={"Retry-After": "5"},
            ) from None
        return _json_response({"ok": True, "delivery": _family_report_delivery_date(delivery, include_today)},
                              status=202 if created else 200)

    settings = await reports.settings()
    count = len(settings.recipient_ids)
    status_only = request.query.get("status") == "1"
    requested_day = request.query.get("day")
    if status_only and requested_day == (day - timedelta(days=1)).isoformat():
        day -= timedelta(days=1)
    elif requested_day is not None and (not status_only or requested_day != day.isoformat()):
        raise web.HTTPBadRequest(text="Недействительная дата отправки.")
    delivery = _family_report_delivery_date(
        await reports.manual_report_delivery(guild_id, day, recipient_count=count, include_today=include_today), include_today,
    )
    updated = delivery if delivery.get("revision", "").startswith("resend-") else None
    manual = delivery if delivery.get("revision") == MANUAL_REPORT_REVISION else None
    if updated is not None:
        manual = _family_report_delivery_date(await reports.manual_report_delivery(
            guild_id, day, recipient_count=count, revision=MANUAL_REPORT_REVISION, include_today=include_today,
        ), include_today)
    response: dict[str, Any] = {"ok": True, "delivery": delivery, "manual_delivery": manual, "updated_delivery": updated,
                                "scheduled_delivery": None if include_today else await _scheduled_family_report_delivery(context, day, now)}
    if not status_only:
        response["preview"] = {
            **await reports.daily_preview(day, context.activity, include_today=include_today, now=now),
            "recipient_count": count,
            "scheduled_time": settings.delivery_time,
            "scheduled_enabled": settings.enabled,
            "manual_enabled": not context.settings.shadow_mode,
        }
    return _json_response(response)


async def admin_majestic_family(request: web.Request) -> web.Response:
    await _require_staff(request, leadership=True)
    return await _majestic_family_snapshot(_ctx(request), supports_missing_balance=request.query.get("balance") == "ledger")


async def api_my_majestic_family(request: web.Request) -> web.Response:
    await _require_member(request, batch_read=True)
    return await _majestic_family_snapshot(_ctx(request), supports_missing_balance=request.query.get("balance") == "ledger")


async def api_my_majestic_highlights(request: web.Request) -> web.Response:
    await _require_member(request, batch_read=True)
    context = _ctx(request)

    async def load() -> dict[str, Any]:
        source = context.settings.majestic_family_snapshot_path
        if source is None:
            family = matrix = {"status": "awaiting_capture", "observed_at": None}
        else:
            family, matrix = await asyncio.gather(
                asyncio.to_thread(read_current_snapshot, source),
                asyncio.to_thread(read_current_ranks, source.with_name(RANKS_FILE_NAME)),
            )
        garage = family.get("sections", {}).get("overview", {}).get("garage", {})
        return {
            "garage": {
                "status": family["status"],
                "observed_at": family.get("observed_at"),
                "floors": garage.get("floors", []),
                "vehicles": garage.get("vehicles", []),
            },
            "ranks": {
                "status": matrix["status"],
                "observed_at": matrix.get("observed_at"),
                "ranks": [{"name": row["name"], "level": row["level"]} for row in matrix.get("ranks", [])],
            },
        }

    return await _shared_read_response(context, "majestic-family-highlights", load)


async def admin_majestic_members(request: web.Request) -> web.Response:
    from .family_leave_web import may_see_periods

    session, roles = await _require_staff(request, leadership=True)
    context = _ctx(request)
    return await _majestic_members_response(
        context, leadership=True, show_leave=await may_see_periods(context, int(session.user_id), roles),
    )


async def api_my_majestic_members(request: web.Request) -> web.Response:
    context = _ctx(request)
    batch_lookup = getattr(context.discord, "roster_members", None)
    if batch_lookup is None:
        _, roles = await _require_member(request, batch_read=True)
        return await _majestic_members_response(context, show_leave=context.settings.member_role_id in roles)
    session = await _require_login(request)
    try:
        members = await batch_lookup()
    except DiscordUnavailable as exc:
        await _require_session_still_active(request, session)
        raise web.HTTPServiceUnavailable(text="Не удалось проверить роли Discord.") from exc
    await _require_session_still_active(request, session)
    viewer = members.get(session.user_id)
    if viewer is None or viewer.bot or not _has_member_site_access(context.settings, viewer.roles):
        raise web.HTTPForbidden(text="Основная роль семьи больше не активна.")
    roles = viewer.roles
    if context.settings.member_role_id in roles and await load_open_return(
        context.database, context.settings.guild_id, int(session.user_id),
    ) is not None:
        roles = roles - {context.settings.member_role_id}
        if not _has_member_site_access(context.settings, roles):
            raise web.HTTPForbidden(text="Доступ к составу откроется после проверки возвращения в семью.")
    return await _majestic_members_response(
        context, discord_members=members, show_leave=context.settings.member_role_id in roles,
    )


def _can_edit_roster_date(context: WebContext, session: WebSession, roles: frozenset[int]) -> bool:
    return bool(roles & context.settings.leadership_role_ids) or int(session.user_id) in context.settings.superadmin_user_ids


async def admin_majestic_member_join_date(request: web.Request) -> web.Response:
    session, roles = await _require_staff(request, leadership=True)
    context = _ctx(request)
    if not _can_edit_roster_date(context, session, roles):
        raise web.HTTPForbidden(text="Дату вступления может подтвердить только руководство семьи.")
    await _require_csrf(request, session)
    if not STATIC_ID.fullmatch(request.match_info["static_id"]):
        raise web.HTTPNotFound()
    # Keep an explicit response for staff with the old editor still open.
    raise web.HTTPGone(text="Дата входа на сервер теперь берётся из Discord автоматически. Обновите страницу.")


async def api_my_majestic_auctions(request: web.Request) -> web.Response:
    await _require_member(request, batch_read=True)
    lot_id = request.match_info.get("lot_id")
    if lot_id is not None and not LOT_ID.fullmatch(lot_id):
        raise web.HTTPNotFound(text="Лот не найден.")
    context = _ctx(request)
    snapshot = context.settings.majestic_family_snapshot_path
    source = snapshot.with_name(AUCTIONS_FILE_NAME) if snapshot else None

    async def load() -> dict[str, Any]:
        state = await asyncio.to_thread(read_current_auctions, source) if source else {
            "status": "awaiting_capture", "observed_at": None, "complete": False, "lots": [],
        }
        if lot_id is not None:
            lot = next((lot for lot in state["lots"] if lot["id"] == lot_id), None)
            return {"status": state["status"], "observed_at": state["observed_at"], "lot": lot}
        return {**state, "lots": [
            {key: value for key, value in lot.items() if key != "detail"} for lot in state["lots"]
        ]}

    if lot_id is None:
        try:
            metadata = await asyncio.to_thread(source.stat) if source else None
        except OSError:
            metadata = None
        key = f"majestic-auctions:{metadata.st_ino}:{metadata.st_mtime_ns}" if metadata else "majestic-auctions:missing"
        return await _shared_read_response(context, key, load, include_ok=False)
    response = _json_response(await load())
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def admin_majestic_ranks(request: web.Request) -> web.Response:
    await _require_staff(request, leadership=True)
    source = _ctx(request).settings.majestic_family_snapshot_path
    state = await asyncio.to_thread(read_current_ranks, source.with_name(RANKS_FILE_NAME)) if source else {
        "status": "awaiting_capture", "observed_at": None, "ranks": [],
    }
    response = _json_response({"ok": True, **state})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def api_capture_map(request: web.Request) -> web.Response:
    response = _json_response({"ok": True, **_ctx(request).majestic_captures.capture_map.snapshot()})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def admin_majestic_captures(request: web.Request) -> web.Response:
    await _require_staff(request, leadership=True)
    offset = _bounded_integer(request.query.get("offset", "0"), field="Смещение", minimum=0, maximum=1_000_000)
    limit = _bounded_integer(request.query.get("limit", "25"), field="Лимит", minimum=1, maximum=100)
    response = _json_response({"ok": True, **_ctx(request).majestic_captures.snapshot(offset=offset, limit=limit)})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _majestic_members_response(
    context: WebContext, *, leadership: bool = False, discord_members: Mapping[str, DiscordGuildMember] | None = None,
    show_leave: bool = True,
) -> web.Response:
    key = "majestic-members-staff" if leadership else "majestic-members"
    if not show_leave:
        key += ":no-leave"
    if discord_members is not None:
        # A newly verified guild snapshot must never reuse a projection from an older read.
        key = f"{key}:{id(discord_members)}"
    return await _shared_read_response(
        context, key, lambda: _majestic_members_payload(
            context, leadership=leadership, discord_members=discord_members, show_leave=show_leave,
        ),
    )


async def _read_majestic_roster(context: WebContext) -> dict[str, Any]:
    source = context.settings.majestic_family_snapshot_path
    state = (await asyncio.to_thread(read_current_members, source.with_name(MEMBERS_FILE_NAME))
             if source else {"status": "awaiting_capture"})
    if source and await source_requires_login(status=state["status"], status_path=context.settings.majestic_recovery_status_path):
        state["login_required"] = True
    return state


async def _majestic_members_payload(
    context: WebContext, *, leadership: bool = False, discord_members: Mapping[str, DiscordGuildMember] | None = None,
    show_leave: bool = True,
) -> dict[str, Any]:
    source = context.settings.majestic_family_snapshot_path
    state = await _read_majestic_roster(context)
    if source and state.get("members") and not state.get("rank_sorted"):
        matrix = await asyncio.to_thread(read_current_ranks, source.with_name(RANKS_FILE_NAME))
        if matrix["status"] in {"ready", "stale"}:
            levels_by_name = defaultdict(set)
            for rank in matrix["ranks"]:
                levels_by_name[rank["name"]].add(rank["level"])
            unique_levels = {name: next(iter(levels)) for name, levels in levels_by_name.items() if len(levels) == 1}
            if any(member.get("rank") in unique_levels for member in state["members"]):
                state["members"] = sorted(
                    state["members"], key=lambda member: unique_levels.get(member.get("rank"), -1), reverse=True,
                )
                state["rank_sorted"] = True
    # A valid old roster still identifies the characters in already recorded events.
    # Only a missing or invalid roster leaves membership unknown.
    active_ids = {entry["static_id"] for entry in state.get("members", ())}
    recent = await context.majestic_presence.recent_changes(context.settings.guild_id, active_ids)
    if active_ids:
        if leadership and (batch_lookup := getattr(context.discord, "roster_members", None)) is not None:
            try:
                discord_members = await batch_lookup()
            except DiscordUnavailable:
                discord_members = None
        state["members"] = await enrich_roster(
            context.database, context.settings, state, leadership=leadership, discord_members=discord_members,
            show_leave=show_leave,
        )
    return {**state, "recent_events": recent}


def _fill_current_parties_from_finance_archive(
    current: list[dict[str, Any]], archived: list[dict[str, Any]], *,
    before_minute: str, incomplete_minutes: set[str],
) -> list[dict[str, Any]]:
    keys = [money_bonus_key(entry) for entry in current]
    counts = Counter(keys)
    archived_by_key = defaultdict(list)
    for entry in archived:
        if (key := money_bonus_key(entry)) is not None:
            archived_by_key[key].append(entry)
    result = []
    for entry, key in zip(current, keys, strict=True):
        if key is not None and key[0] < before_minute and key[0] not in incomplete_minutes and counts[key] == 1:
            matches = archived_by_key[key]
            if len(matches) == 1 and journal_entries_match(entry, matches[0], section="money"):
                entry = {**entry, **{
                    role: dict(matches[0][role]) for role in JOURNAL_PARTICIPANTS
                    if role not in entry and role in matches[0]
                }}
        result.append(entry)
    return result


async def _require_capture_replay_staff(request: web.Request) -> WebSession:
    session = await _require_login(request)
    roles = await _fresh_roles(request, session, remember=False)
    settings = _ctx(request).settings
    if not _has_replay_access(settings, roles):
        raise web.HTTPForbidden(text="Нет доступа к откатам. Проверьте роль KOLLER или права сотрудника GOD.")
    return replace(session, role_ids=roles)


def _can_ack_replay(settings: Settings, session: WebSession) -> bool:
    reviewers = settings.staff_role_ids & (settings.recruiter_role_ids | settings.leadership_role_ids)
    return (KOLLER_ROLE_ID in session.role_ids or int(session.user_id) in settings.superadmin_user_ids
            or bool(reviewers & session.role_ids))


def _replay_id(request: web.Request) -> str:
    value = request.match_info["replay_id"]
    if not REPLAY_ID.fullmatch(value):
        raise web.HTTPNotFound(text="Откат не найден.")
    return value


async def _replay_item(request: web.Request) -> dict[str, Any]:
    context = _ctx(request)
    replay = await context.capture_replays.get(context.settings.guild_id, _replay_id(request))
    if replay is None:
        raise web.HTTPNotFound(text="Откат не найден.")
    return replay


async def _replay_author_status(request: web.Request, author_id: str) -> str:
    context = _ctx(request)
    try:
        roles = await context.discord.roles_for(author_id)
    except DiscordUserNotFound:
        # Unknown User (10013) also inherits DiscordMemberNotFound. Only 10007 confirms absence.
        return "unknown"
    except DiscordMemberNotFound:
        return "left"
    except DiscordUnavailable:
        return "unknown"
    if not isinstance(roles, (set, frozenset)) or any(type(role) is not int for role in roles):
        return "unknown"
    return "member" if context.settings.member_role_id in roles else "no_role"


def _replay_response(data: dict[str, Any], *, status: int = 200) -> web.Response:
    response = _json_response(data, status=status)
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def admin_capture_replays(request: web.Request) -> web.Response:
    await _require_capture_replay_staff(request)
    context = _ctx(request)
    limit = _bounded_integer(request.query.get("limit", "24"), field="Размер страницы", minimum=1, maximum=50)
    offset = _bounded_integer(request.query.get("offset", "0"), field="Страница", minimum=0, maximum=500_000)
    query = _optional_bounded_text(request.query.get("q"), field="Поиск", maximum=100)
    status = request.query.get("status", "")
    if status not in {"", "pending", "reviewed"}:
        raise web.HTTPBadRequest(text="Недопустимый статус отката.")
    result = await context.capture_replays.list(context.settings.guild_id, query=query, status=status,
                                               limit=limit, offset=offset)
    return _replay_response({"ok": True, **result})


async def _replay_participant_logs(
    request: web.Request, replay: dict[str, Any], author_status: str, *, before: int | None = None,
) -> dict[str, Any]:
    context = _ctx(request)
    if author_status != "member":
        return {"status": "unavailable" if author_status == "unknown" else "identity_unverified", "entries": []}
    try:
        return await context.capture_replays.participant_logs(replay, before=before)
    except (OperationalError, PersonalDataError):
        return {"status": "unavailable", "entries": []}


async def admin_capture_replay(request: web.Request) -> web.Response:
    session = await _require_capture_replay_staff(request)
    context = _ctx(request)
    replay = await _replay_item(request)
    author_status = await _replay_author_status(request, replay["author_id"])
    feedback = await context.capture_replays.feedback(replay["id"])
    if request.query.get("archive") != "1":
        # Older open clients only understand Discord delivery statuses.
        feedback = [entry for entry in feedback if entry["mode"] != "archive"]
    return _replay_response({
        "ok": True, "replay": replay, "author_status": author_status,
        "logs": await _replay_participant_logs(request, replay, author_status),
        "feedback": feedback,
        "can_ack": _can_ack_replay(context.settings, session),
    })


async def admin_capture_replay_logs(request: web.Request) -> web.Response:
    await _require_capture_replay_staff(request)
    replay = await _replay_item(request)
    before = request.query.get("before")
    cursor = None if before is None else _bounded_integer(
        before, field="Страница журнала", minimum=-(1 << 53) + 1, maximum=(1 << 53) - 1,
    )
    author_status = await _replay_author_status(request, replay["author_id"])
    logs = await _replay_participant_logs(request, replay, author_status, before=cursor)
    return _replay_response({"ok": True, "logs": logs})


async def admin_capture_replay_identity(request: web.Request) -> web.Response:
    session = await _require_csrf(request)
    context = _ctx(request)
    proof = await access_versions(context.database, context.settings.guild_id, (session.user_id,))
    session = await _require_capture_replay_staff(request)
    replay = await _replay_item(request)
    if replay["author_id"] not in proof:
        proof.update(await access_versions(context.database, context.settings.guild_id, (replay["author_id"],)))
    author_status = await _replay_author_status(request, replay["author_id"])
    if author_status == "unknown":
        raise web.HTTPServiceUnavailable(text="Не удалось проверить роль участника в Discord.")
    if author_status == "left":
        raise web.HTTPConflict(text="Автора отката больше нет на сервере Discord.")
    if author_status != "member":
        raise web.HTTPConflict(text="Роль семьи у автора отката уже снята.")
    data = await _read_json(request)
    static_id = _required_bounded_text(data.get("static_id"), field="Static ID", maximum=10)
    remember = data.get("remember", False)
    if type(remember) is not bool:
        raise web.HTTPBadRequest(text="Параметр запоминания Static ID должен быть логическим.")
    await _require_session_still_active(request, session)
    try:
        item = await context.capture_replays.confirm_identity(
            context.settings.guild_id, replay["id"], int(session.user_id), static_id,
            remember=remember, audit=context.repository.audit, access_proof=proof,
        )
    except ReplayConflict as error:
        raise web.HTTPConflict(text=str(error)) from None
    if item is None:
        raise web.HTTPNotFound(text="Откат не найден.")
    return _replay_response({"ok": True, "replay": item})


async def admin_capture_replay_feedback(request: web.Request) -> web.Response:
    session = await _require_csrf(request)
    context = _ctx(request)
    data = await _read_json(request)
    mode = _required_bounded_text(data.get("mode"), field="Тип сообщения", maximum=10)
    # Snapshot each account before its live role read, then verify both under the write lock.
    proof = await access_versions(context.database, context.settings.guild_id, (session.user_id,))
    session = await _require_capture_replay_staff(request)
    channel_id = context.settings.capture_replays_channel_id
    if context.settings.shadow_mode or channel_id is None:
        raise web.HTTPConflict(text="Отправка сообщений для этого канала откатов приостановлена.")
    replay = await _replay_item(request)
    if mode in {"ack", "archive"}:
        if not _can_ack_replay(context.settings, session):
            raise web.HTTPForbidden(text="Закрыть откат могут коллеры, рекрутеры и руководство GOD.")
        if mode == "archive" and set(data) != {"mode", "request_id"}:
            raise web.HTTPBadRequest(text="Для архивации укажите только номер запроса и тип сообщения.")
        if mode == "ack" and (set(data) - {"mode", "request_id", "text"} or data.get("text", "") != ""):
            raise web.HTTPBadRequest(text="Для ознакомления укажите только номер запроса и тип сообщения.")
        text = ""
    else:
        text = _required_bounded_text(data.get("text"), field="Сообщение", maximum=1300)
    if not isinstance(data.get("pending_only", True), bool):
        raise web.HTTPBadRequest(text="Неверный статус отката.")
    request_id = _required_bounded_text(data.get("request_id"), field="Номер запроса", maximum=80)
    if replay["author_id"] not in proof:
        proof.update(await access_versions(context.database, context.settings.guild_id, (replay["author_id"],)))
    author_status = await _replay_author_status(request, replay["author_id"])
    if author_status == "unknown":
        raise web.HTTPServiceUnavailable(text="Не удалось проверить роль участника в Discord.")
    if mode == "archive":
        if author_status not in {"left", "no_role"}:
            raise web.HTTPConflict(text="Автор снова в семье. Обновите карточку отката.")
    elif author_status == "left":
        raise web.HTTPConflict(text="Автора отката больше нет на сервере Discord.")
    elif author_status != "member":
        raise web.HTTPConflict(text="Роль семьи у автора отката уже снята.")
    await _require_session_still_active(request, session)
    try:
        feedback = await context.capture_replays.submit_feedback(
            context.settings.guild_id, replay["id"], int(session.user_id), request_id=request_id,
            mode=mode, text=text, audit=context.repository.audit, channel_id=channel_id,
            pending_only=data.get("pending_only", True), access_proof=proof,
        )
    except ReplayConflict as error:
        raise web.HTTPConflict(text=str(error)) from None
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from None
    if feedback is None:
        raise web.HTTPNotFound(text="Откат не найден.")
    return _replay_response({"ok": True, "feedback": feedback}, status=200 if mode == "archive" else 202)


_REPLAY_PLAYER_CSS = "html,body,iframe{margin:0;width:100%;height:100%;background:#101010}iframe{display:block;border:0}"
_REPLAY_PLAYER_CSS_HASH = base64.b64encode(hashlib.sha256(_REPLAY_PLAYER_CSS.encode()).digest()).decode()


async def admin_capture_replay_player(request: web.Request) -> web.Response:
    await _require_capture_replay_staff(request)
    replay = await _replay_item(request)
    link = replay_link(replay["url"], public_origin=_ctx(request).settings.public_base_url)
    if link is None:
        raise web.HTTPNotFound(text="Плеер недоступен.")
    embed = link.embed
    start = replay.get("start_seconds")
    if link.provider == "youtube" and type(start) is int and start > 0:
        embed += f"?start={start}"
    parsed = urlsplit(embed)
    return web.Response(
        text=("<!doctype html><html lang='ru'><meta charset='utf-8'><title>Плеер отката GOD</title>"
              f"<style>{_REPLAY_PLAYER_CSS}</style>"
              f"<iframe title='Видео отката' src=\"{escape(embed, quote=True)}\" "
              "allow='fullscreen; encrypted-media; picture-in-picture' allowfullscreen "
              "referrerpolicy='strict-origin-when-cross-origin' "
              "sandbox='allow-scripts allow-same-origin allow-presentation'></iframe></html>"),
        content_type="text/html",
        headers={
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "X-Frame-Options": "SAMEORIGIN",
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'none'; object-src 'none'; frame-src {parsed.scheme}://{parsed.netloc}; "
                f"style-src 'sha256-{_REPLAY_PLAYER_CSS_HASH}'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
            ),
        },
    )


async def _majestic_family_snapshot(context: WebContext, *, supports_missing_balance: bool) -> web.Response:
    key = "family-ledger" if supports_missing_balance else "family"
    return await _shared_read_response(
        context, key, lambda: _majestic_family_payload(context, supports_missing_balance=supports_missing_balance),
    )


async def _majestic_family_payload(context: WebContext, *, supports_missing_balance: bool) -> dict[str, Any]:
    source = context.settings.majestic_family_snapshot_path
    snapshot = await asyncio.to_thread(read_current_snapshot, source) if source else {"status": "awaiting_capture"}
    checkpoints = {}
    if source:
        if await source_requires_login(status=snapshot["status"], status_path=context.settings.majestic_recovery_status_path):
            snapshot["login_required"] = True
        rows = await context.database.fetchall(
            "SELECT section, status, checkpoint_observed_at, last_gap_at FROM majestic_journal_checkpoints"
        )
        checkpoints = {
            row["section"]: {
                "status": row["status"],
                "checkpoint_observed_at": row["checkpoint_observed_at"],
                "last_gap_at": row["last_gap_at"],
            }
            for row in rows
        }
        snapshot["journals"] = checkpoints
        if supports_missing_balance and snapshot.get("sections"):
            # The ledger and the family list are independent captures.
            # Only expose the aggregate timestamp, never a new list of members here.
            roster = await asyncio.to_thread(read_current_members, source.with_name(MEMBERS_FILE_NAME))
            snapshot["roster_snapshot"] = {
                "observed_at": roster.get("observed_at"), "status": roster["status"],
                "count": len(roster.get("members", [])) if roster.get("status") in ("ready", "stale") else None,
            }
    if sections := snapshot.get("sections"):
        sections = sections.copy()
        for section in ("journal", "money"):
            journal = sections[section]
            sections[section] = {
                **journal, "entries": present_journal_entries(
                    journal["entries"], source_timezone=context.settings.majestic_collector_timezone,
                ),
            }
        money = sections["money"]
        actions = sections["journal"]
        action_entries = actions["entries"]
        oldest_action = None
        incomplete_minutes = {
            min(entry["occurred_local"] for entry in journal["entries"])
            for journal in (money, actions) if journal.get("load_more_available") and journal["entries"]
        }
        if (actions.get("load_more_available") and action_entries
                and checkpoints.get("journal", {}).get("status") != "gap"):
            oldest_action = min(entry["occurred_local"] for entry in action_entries)
            needs_older_actions = any(
                (key := money_bonus_key(entry)) is not None and key[0] < oldest_action
                and key[0] not in incomplete_minutes and any(role not in entry for role in JOURNAL_PARTICIPANTS)
                for entry in money["entries"]
            )
            if needs_older_actions:
                try:
                    archived = await context.majestic_history.page("journal", before=None, limit=300)
                except (OperationalError, PersonalDataError) as error:
                    LOGGER.warning("Majestic bonus archive unavailable: %s", type(error).__name__)
                else:
                    action_entries = action_entries + older_bonus_actions(
                        action_entries, archived["entries"],
                        archive_complete=archived["coverage"] == "complete" and archived["next_cursor"] is None,
                    )
        money["entries"] = enrich_bonus_participants(money["entries"], action_entries, incomplete_minutes=incomplete_minutes)
        if oldest_action is not None and any(
            (key := money_bonus_key(entry)) is not None and key[0] < oldest_action
            and key[0] not in incomplete_minutes and any(role not in entry for role in JOURNAL_PARTICIPANTS)
            for entry in money["entries"]
        ):
            try:
                archive = await context.majestic_history.page("money", before=None, limit=100, with_money_participants=True)
            except (OperationalError, PersonalDataError) as error:
                LOGGER.warning("Majestic finance archive unavailable: %s", type(error).__name__)
            else:
                archived_money = archive["entries"]
                if archived_money and (archive["next_cursor"] is not None or archive["coverage"] != "complete"):
                    incomplete_minutes.add(archived_money[-1]["occurred_local"])
                money["entries"] = _fill_current_parties_from_finance_archive(
                    money["entries"], archived_money,
                    before_minute=oldest_action, incomplete_minutes=incomplete_minutes,
                )
        balance = None
        if money.get("coverage") == "visible_window" and checkpoints.get("money", {}).get("status") != "gap":
            balance = latest_complete_money_balance(money["entries"], load_more=money["load_more_available"])
        if balance is not None:
            money["latest_balance_minor_units"] = balance
        if balance is not None or supports_missing_balance:
            observed_at = actions.get("observed_at")
            if observed_at and observed_at == checkpoints.get("journal", {}).get("checkpoint_observed_at"):
                try:
                    actions["entries"] = await context.majestic_history.project_visible_journal(
                        actions["entries"], observed_at=observed_at, load_more=actions["load_more_available"],
                    )
                except (DatabaseError, ValueError) as error:
                    LOGGER.warning("Majestic journal archive projection unavailable: %s", type(error).__name__)
            # Existing clients read this field as the headline, even after a site update.
            sections["overview"] = {**sections["overview"], "family_balance_minor_units": balance}
            snapshot["sections"] = sections
        else:
            # Earlier clients format a null balance as $0. Return their unavailable state instead.
            snapshot.pop("sections")
            snapshot["status"] = "unavailable"
    return snapshot


def _majestic_history_section(section: object) -> JournalSection:
    if section not in ("journal", "money"):
        raise web.HTTPBadRequest(text="Выберите журнал действий или финансов.")
    return section


def _majestic_history_cursor(section: JournalSection, cursor: str | None) -> int | None:
    if cursor is None:
        return None
    cursor_section, separator, value = cursor.partition(":")
    if not separator or cursor_section != section:
        raise web.HTTPBadRequest(text="Недействительная страница журнала.")
    return _bounded_integer(value, field="Страница", minimum=-(1 << 53) + 1, maximum=(1 << 53) - 1)


def _majestic_history_cursor_tag(filter_key: bytes, cursor: str) -> str:
    return hmac.new(filter_key, cursor.encode("utf-8"), hashlib.sha256).hexdigest()


async def _majestic_history_response(
    context: WebContext, section: JournalSection, *, before: int | None, limit: int,
    filters: MajesticHistoryFilters | None = None, filter_key: bytes | None = None,
) -> web.Response:
    if before is None and filters is None and filter_key is None and limit == 30:
        return await _shared_read_response(
            context, f"history:{section}", lambda: _majestic_history_payload(context, section, before=None, limit=limit),
        )
    page = await _majestic_history_payload(
        context, section, before=before, limit=limit, filters=filters, filter_key=filter_key,
    )
    response = _json_response({"ok": True, **page})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _majestic_history_payload(
    context: WebContext, section: JournalSection, *, before: int | None, limit: int,
    filters: MajesticHistoryFilters | None = None, filter_key: bytes | None = None,
) -> dict[str, Any]:
    source_timezone = context.settings.majestic_collector_timezone
    try:
        page = await context.majestic_history.page(
            section, before=before, limit=limit, filters=filters, source_timezone=source_timezone,
            with_money_participants=section == "money",
        )
    except PersonalDataError:
        raise web.HTTPServiceUnavailable(text="Не удалось проверить сохранённый журнал.") from None
    page["entries"] = present_journal_entries(page["entries"], source_timezone=source_timezone)
    if filter_key is not None and page["next_cursor"] is not None:
        cursor = page["next_cursor"]
        page["next_cursor"] = f"{cursor}:{_majestic_history_cursor_tag(filter_key, cursor)}"
    return page


async def admin_majestic_history(request: web.Request) -> web.Response:
    await _require_staff(request, leadership=True)
    return await _majestic_history(request)


async def api_my_majestic_history(request: web.Request) -> web.Response:
    await _require_member(request, batch_read=True)
    return await _majestic_history(request)


async def _majestic_history(request: web.Request) -> web.Response:
    section = _majestic_history_section(request.query.get("section"))
    limit = _bounded_integer(request.query.get("limit", "30"), field="Количество", minimum=1, maximum=100)
    before = _majestic_history_cursor(section, request.query.get("cursor"))
    return await _majestic_history_response(_ctx(request), section, before=before, limit=limit)


def _majestic_history_date(value: object) -> date | None:
    text = _optional_bounded_text(value, field="Дата", maximum=10)
    if not text:
        return None
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            return date.fromisoformat(text)
    except ValueError:
        pass
    raise web.HTTPBadRequest(text="Укажите дату в формате ГГГГ-ММ-ДД.")


async def admin_majestic_history_search(request: web.Request) -> web.Response:
    session, _ = await _require_staff(request, leadership=True)
    return await _majestic_history_search(request, session)


async def api_my_majestic_history_search(request: web.Request) -> web.Response:
    session, _ = await _require_member(request, remember_roles=False)
    return await _majestic_history_search(request, session)


async def _majestic_history_search(request: web.Request, session: WebSession) -> web.Response:
    await _require_csrf(request, session)
    payload = await _read_json(request)
    context = _ctx(request)
    section = _majestic_history_section(payload.get("section"))
    static_id = _optional_bounded_text(payload.get("static_id"), field="Static ID", maximum=11)
    if static_id and not STATIC_ID.fullmatch(static_id.removeprefix("#")):
        raise web.HTTPBadRequest(text="Укажите полный Static ID персонажа.")
    filters = MajesticHistoryFilters(
        static_id=static_id.removeprefix("#"),
        name=normalize_journal_search(_optional_bounded_text(payload.get("name"), field="Ник", maximum=96)),
        operation=normalize_journal_search(_optional_bounded_text(payload.get("operation"), field="Операция", maximum=160)),
        date_from=_majestic_history_date(payload.get("date_from")),
        date_to=_majestic_history_date(payload.get("date_to")),
    )
    if filters.date_from is not None and filters.date_to is not None and filters.date_from > filters.date_to:
        raise web.HTTPBadRequest(text="Начало периода позже окончания.")
    if (filters.date_from or filters.date_to) and context.settings.majestic_collector_timezone != VERIFIED_COLLECTOR_TIMEZONE:
        raise web.HTTPServiceUnavailable(text="Часовой пояс источника журнала ещё не подтверждён.")
    limit_raw = payload.get("limit")
    limit = 30 if limit_raw is None else _bounded_integer(limit_raw, field="Количество", minimum=1, maximum=100)
    signature_input = json.dumps([section, _serialize(filters)], sort_keys=True, separators=(",", ":")).encode("ascii")
    filter_key = hmac.new(context.settings.session_secret.encode("utf-8"), signature_input, hashlib.sha256).digest()
    cursor = _optional_bounded_text(payload.get("cursor"), field="Страница", maximum=128)
    before = None
    if cursor:
        page_cursor, separator, supplied = cursor.rpartition(":")
        if not separator or not re.fullmatch(r"[0-9a-f]{64}", supplied):
            raise web.HTTPBadRequest(text="Недействительная страница поиска.")
        before = _majestic_history_cursor(section, page_cursor)
        if not secrets.compare_digest(supplied, _majestic_history_cursor_tag(filter_key, page_cursor)):
            raise web.HTTPBadRequest(text="Недействительная страница поиска.")
    return await _majestic_history_response(
        context, section, before=before, limit=limit, filters=filters, filter_key=filter_key,
    )


async def _knowledge_reader(request: web.Request) -> KnowledgeService:
    _, roles = await _require_member(request)
    context = _ctx(request)
    if context.settings.guild_id != KNOWLEDGE_GUILD_ID or context.settings.member_role_id not in roles:
        raise web.HTTPForbidden(text="База знаний доступна участникам семьи.")
    return KnowledgeService(context.database)


async def member_knowledge(request: web.Request) -> web.Response:
    service = await _knowledge_reader(request)
    response = _json_response({"ok": True, "channels": await service.library()})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def member_knowledge_media(request: web.Request) -> web.Response:
    service = await _knowledge_reader(request)
    identifier = request.match_info["card_id"]
    if not any(card["id"] == identifier and card["image_url"]
               for section in await service.library() for card in section["cards"]):
        raise web.HTTPNotFound()
    data = await service.media(identifier)
    if data is None:
        raise web.HTTPNotFound()
    return web.Response(body=data, content_type="image/png", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "same-origin",
    })


async def _knowledge_editor(request: web.Request) -> WebSession:
    session, roles = await _require_staff(request, leadership=True)
    settings = _ctx(request).settings
    if not (roles & settings.leadership_role_ids or int(session.user_id) in settings.superadmin_user_ids):
        raise web.HTTPForbidden(text="Изменять базу знаний может только руководство GOD.")
    return session


async def admin_knowledge_channels(request: web.Request) -> web.Response:
    await _knowledge_editor(request)
    context = _ctx(request)
    if context.settings.guild_id != KNOWLEDGE_GUILD_ID:
        raise web.HTTPNotFound()
    return _json_response({"ok": True, "channels": await KnowledgeService(context.database).channels()})


async def admin_save_knowledge_card(request: web.Request) -> web.Response:
    session = await _knowledge_editor(request)
    await _require_csrf(request, session)
    context = _ctx(request)
    if context.settings.guild_id != KNOWLEDGE_GUILD_ID:
        raise web.HTTPNotFound()
    if context.settings.shadow_mode:
        raise web.HTTPConflict(text="Редактирование базы знаний временно недоступно.")
    channel = request.match_info["channel_id"]
    if not re.fullmatch(r"[0-9]{17,20}", channel):
        raise web.HTTPBadRequest(text="Некорректный канал базы знаний.")
    payload = await _read_json(request)
    key = _idempotency_key(request)
    try:
        card = await KnowledgeService(context.database).save(
            int(channel), request.match_info["card_id"], payload, actor_id=int(session.user_id),
            idempotency_key=key, repository=context.repository,
        )
    except KnowledgeInputError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    except KnowledgeConflict as exc:
        raise web.HTTPConflict(text=str(exc)) from None
    return _json_response({"ok": True, "card": card.public()})


def _shop_item_revision(item: ShopItem) -> str:
    return _economy_request_hash({
        "item_id": item.item_id,
        "sku": item.sku,
        "name": item.name,
        "description": item.description,
        "price": item.price,
        "active": item.active,
        "created_at": item.created_at,
    })


def _staff_shop_item(item: ShopItem) -> dict[str, Any]:
    return {**_serialize(item), "revision": _shop_item_revision(item)}


async def staff_shop_items(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    if request.method in {"GET", "HEAD"}:
        items = await _ctx(request).economy.list_shop(include_inactive=True)
        return _json_response({"ok": True, "items": [_staff_shop_item(item) for item in items]})
    await _require_csrf(request, session)
    payload = await _read_json(request)
    item_id = _required_bounded_text(
        payload.get("id") or payload.get("item_id"), field="item_id", maximum=64
    )
    if not SHOP_ITEM_ID_RE.fullmatch(item_id):
        raise web.HTTPBadRequest(
            text="item_id может содержать только латинские буквы, цифры, точку, дефис и подчёркивание."
        )
    name = _required_bounded_text(payload.get("name"), field="name", maximum=120)
    description = _optional_bounded_text(
        payload.get("description"), field="description", maximum=1000
    )
    price = _bounded_integer(
        payload.get("price"), field="price", minimum=1, maximum=MAX_CATALOG_PRICE
    )
    stock = (
        None
        if payload.get("stock") is None
        else _bounded_integer(
            payload.get("stock"), field="stock", minimum=0, maximum=MAX_CATALOG_STOCK
        )
    )
    active = _strict_boolean(payload.get("active", True), field="active")
    reason = _required_bounded_text(payload.get("reason"), field="reason", maximum=300)
    expected_revision = payload.get("expected_revision")
    if expected_revision is not None and (
        not isinstance(expected_revision, str) or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None
    ):
        raise web.HTTPBadRequest(text="Некорректная версия бонуса.")
    expected_stock = payload.get("expected_stock")
    if "expected_stock" in payload and ("stock" not in payload or expected_revision is None):
        raise web.HTTPBadRequest(text="Исходный остаток нужен при изменении остатка существующего бонуса.")
    if expected_stock is not None:
        expected_stock = _bounded_integer(
            expected_stock, field="expected_stock", minimum=0, maximum=MAX_CATALOG_STOCK
        )
    normalized = {
        "item_id": item_id,
        "name": name,
        "description": description,
        "price": price,
        "active": active,
        "reason": reason,
    }
    # Before revisions were introduced, an omitted stock was normalized to null.
    if "stock" in payload or "expected_revision" not in payload:
        normalized["stock"] = stock
    if "expected_revision" in payload:
        normalized["expected_revision"] = expected_revision
    if "expected_stock" in payload:
        normalized["expected_stock"] = expected_stock

    async def mutate(connection: Any) -> EconomyMutationResult:
        economy = _ctx(request).economy
        current = await economy.get_shop_item(item_id, connection=connection)
        if current is None and expected_revision is not None:
            raise web.HTTPConflict(text="Бонус изменился. Загрузите актуальный каталог.")
        if current is not None:
            if expected_revision != _shop_item_revision(current):
                raise web.HTTPConflict(text="Бонус уже существует или изменился. Загрузите актуальный каталог.")
            if "stock" not in payload:
                next_stock = current.stock
            elif "expected_stock" not in payload or expected_stock != current.stock:
                raise web.HTTPConflict(text="Остаток изменился. Загрузите актуальный остаток и проверьте правку.")
            else:
                next_stock = stock
        else:
            next_stock = stock

        item = await economy.put_shop_item(
            item_id=item_id,
            name=name,
            description=description,
            price=price,
            stock=next_stock,
            active=active,
            sku=current.sku if current is not None else None,
            connection=connection,
        )
        result_item_id = str(getattr(item, "id", getattr(item, "item_id", "")))
        return EconomyMutationResult(
            response={"ok": True, "item": _staff_shop_item(item)},
            status=200,
            audit_action="shop_item_update",
            target_type="shop_item",
            target_id=result_item_id,
            audit_detail={
                "mutation_type": "bonus_upsert",
                "name": str(getattr(item, "name", ""))[:120],
                "amount": int(getattr(item, "price", 0)),
                "price": int(getattr(item, "price", 0)),
                "stock": getattr(item, "stock", None),
                "active": bool(getattr(item, "active", False)),
                "reason": reason,
                "result": "enabled" if bool(getattr(item, "active", False)) else "disabled",
            },
        )

    return await _execute_economy_mutation(
        request,
        session,
        route_key="economy.catalog",
        normalized_request=normalized,
        mutate=mutate,
    )


async def staff_orders(request: web.Request) -> web.Response:
    await _require_economy_admin(request)
    economy = _ctx(request).economy
    if not {"status", "q", "page"} & request.query.keys():
        orders = await economy.list_orders(limit=250)
        return _json_response({"ok": True, "orders": [_order_list_payload(order) for order in orders]})
    status = request.query.get("status", "all")
    query = request.query.get("q", "").strip()
    page = request.query.get("page", "1")
    if status not in {"all", "pending", "fulfilled", "refunded", "cancelled"}:
        raise web.HTTPBadRequest(text="Выберите статус заказа.")
    if len(query) > 80 or not (0 < len(page) <= 6 and page.isascii() and page.isdecimal() and int(page) > 0):
        raise web.HTTPBadRequest(text="Проверьте поисковый запрос и номер страницы.")
    limit = 100
    orders, pending_count, has_more = await economy.staff_order_page(
        status=status, query=query, limit=limit, offset=(int(page) - 1) * limit,
    )
    return _json_response({"ok": True, "orders": [_order_list_payload(order) for order in orders],
                           "pending_count": pending_count, "has_more": has_more})


def _giveaway_channel_permissions(
    channel: Mapping[str, Any], roles: Mapping[str, int], everyone: str,
    role_ids: set[str], member_id: str = "",
) -> Permissions:
    permissions = Permissions(roles[everyone])
    for role_id in role_ids:
        permissions.value |= roles.get(role_id, 0)
    if permissions.administrator:
        return Permissions.all()
    overwrites = channel.get("permission_overwrites", ())
    allow_roles = deny_roles = allow_member = deny_member = 0
    for overwrite in overwrites:
        subject, kind = str(overwrite["id"]), overwrite["type"]
        allowed, denied = int(overwrite["allow"]), int(overwrite["deny"])
        if type(kind) is not int or kind not in (0, 1) or allowed < 0 or denied < 0:
            raise ValueError("Discord returned an invalid channel overwrite")
        if kind == 0 and subject == everyone:
            permissions.handle_overwrite(allowed, denied)
        elif kind == 0 and subject in role_ids:
            allow_roles |= allowed
            deny_roles |= denied
        elif kind == 1 and member_id == subject:
            allow_member, deny_member = allowed, denied
    permissions.handle_overwrite(allow_roles, deny_roles)
    permissions.handle_overwrite(allow_member, deny_member)
    return permissions


def _publishable_giveaway_channels(
    rows: list[dict[str, Any]], roles: Mapping[str, int], everyone: str, family: str,
    bot_id: str, bot_roles: set[str],
) -> list[dict[str, str]]:
    categories = {
        row["id"]: row["name"] for row in rows if row.get("type") == 4
        and isinstance(row.get("id"), str) and isinstance(row.get("name"), str)
    }
    result: list[dict[str, str]] = []
    for row in rows:
        channel_id, name = row.get("id"), row.get("name")
        if row.get("type") not in (0, 5) or not isinstance(channel_id, str) or not isinstance(name, str):
            continue
        if not DISCORD_SNOWFLAKE.fullmatch(channel_id):
            continue
        if not _giveaway_channel_permissions(row, roles, everyone, {family}).view_channel:
            continue
        bot = _giveaway_channel_permissions(row, roles, everyone, bot_roles, bot_id)
        if bot.view_channel and bot.read_message_history and bot.send_messages and bot.embed_links:
            result.append({"id": channel_id, "name": name, "category": categories.get(str(row.get("parent_id")), "")})
    return sorted(result, key=lambda row: (row["category"].casefold(), row["name"].casefold(), row["id"]))


DEFAULT_GIVEAWAY_CHANNEL_ID = os.getenv("GOD_GIVEAWAY_CHANNEL_ID", "").strip()


def _giveaway_payload(giveaway: Giveaway, *, staff: bool = False) -> dict[str, Any]:
    data = asdict(giveaway)
    for field in (
        "guild_id", "channel_id", "created_by", "winner_user_id", "discord_message_id",
        "result_message_id", "fulfilled_by", "fulfillment_channel_id", "fulfillment_message_id",
    ):
        if field in data and data[field] is not None:
            data[field] = str(data[field])
    if not staff:
        for field in ("created_by", "fulfilled_by", "fulfillment_channel_id", "fulfillment_message_id"):
            data.pop(field, None)
    for winner in data["winners"]:
        winner["user_id"] = str(winner["user_id"])
        if staff and winner["fulfilled_by"] is not None:
            winner["fulfilled_by"] = str(winner["fulfilled_by"])
        elif not staff:
            winner.pop("fulfilled_by", None)
    return data


def _giveaway_http_error(error: GiveawayError) -> web.HTTPException:
    if isinstance(error, GiveawayNotFound):
        return web.HTTPNotFound(text=str(error))
    if isinstance(error, GiveawayAccessDenied):
        return web.HTTPForbidden(text=str(error))
    if isinstance(error, (GiveawayConflict, GiveawayClosed, GiveawayPrizeUnavailable)):
        return web.HTTPConflict(text=str(error))
    if isinstance(error, GiveawayValidationError):
        return web.HTTPBadRequest(text=str(error))
    return web.HTTPServiceUnavailable(text="Не удалось обработать розыгрыш.")


async def _giveaway_channels(context: WebContext) -> list[dict[str, str]]:
    try:
        return await context.discord.giveaway_channels()
    except DiscordUnavailable as error:
        raise web.HTTPServiceUnavailable(text="Не удалось получить каналы Discord. Попробуйте снова.") from error


async def staff_giveaway_channels(request: web.Request) -> web.Response:
    await _require_economy_admin(request)
    channels = await _giveaway_channels(_ctx(request))
    default_id = str(DEFAULT_GIVEAWAY_CHANNEL_ID)
    response = _json_response({"ok": True, "channels": channels, "default_channel_id": default_id})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def member_giveaways(request: web.Request) -> web.Response:
    session = await _require_login(request)
    context = _ctx(request)
    settings = context.settings
    service = context.giveaways
    channel_ids = await service.open_channel_ids(settings.guild_id)
    if channel_ids:
        try:
            visible_channels = await context.discord.member_giveaway_channels(session.user_id, channel_ids)
        except DiscordUnavailable as error:
            raise web.HTTPServiceUnavailable(text="Не удалось проверить каналы розыгрышей. Попробуйте снова.") from error
        await _require_session_still_active(request, session)
    else:
        roles = await _roles_for_read(request, session)
        visible_channels = set() if settings.member_role_id in roles else None
    if visible_channels is None:
        raise web.HTTPForbidden(text="Розыгрыши доступны участникам семьи GOD.")
    rows = await service.list_member(
        settings.guild_id, int(session.user_id), visible_channel_ids=visible_channels,
    )
    response = _json_response({"ok": True, "giveaways": [_giveaway_payload(giveaway) for giveaway in rows]})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def member_giveaway_join(request: web.Request) -> web.Response:
    session = await _require_login(request)
    await _require_csrf(request, session)
    context = _ctx(request)
    settings = context.settings
    if settings.shadow_mode:
        raise web.HTTPServiceUnavailable(text="Запись на розыгрыш сейчас недоступна.")
    service = context.giveaways
    unavailable = "Откройте действующую карточку розыгрыша."
    giveaway = await service.get(request.match_info["giveaway_id"], guild_id=settings.guild_id)
    if giveaway is None or giveaway.discord_message_id is None:
        raise web.HTTPForbidden(text=unavailable)
    try:
        versions = await access_versions(context.database, settings.guild_id, (session.user_id,))
        loss_watermark = await service.role_loss_watermark()
        access = await context.discord.member_giveaway_access(session.user_id, {giveaway.channel_id})
    except (DatabaseError, DiscordUnavailable, GiveawayError) as error:
        raise web.HTTPForbidden(text=unavailable) from error
    if access is None or giveaway.channel_id not in access[0] or access[1] is None:
        raise web.HTTPForbidden(text=unavailable)
    _, member_joined_at = access
    await _require_session_still_active(request, session)
    try:
        await service.join_web(
            giveaway.giveaway_id, guild_id=settings.guild_id, channel_id=giveaway.channel_id,
            user_id=int(session.user_id), eligible=True,
            expected_access_version=versions[session.user_id], expected_loss_watermark=loss_watermark,
            member_joined_at=member_joined_at,
        )
    except GiveawayError as error:
        raise _giveaway_http_error(error) from error
    return _json_response({"ok": True, "joined": True})


async def _giveaway_creation_receipt(context: WebContext, session: WebSession, key: str) -> Mapping[str, Any] | None:
    async with context.database.read_transaction() as connection:
        return await context.repository.economy_mutation_receipt(
            actor_user_id=session.user_id, route_key="giveaway.create", idempotency_key=key, connection=connection,
        )


async def staff_giveaway_receipt(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    receipt = await _giveaway_creation_receipt(_ctx(request), session, _idempotency_key(request))
    response = _json_response({"ok": True, "giveaway": None if receipt is None else receipt["response"]["giveaway"]})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def staff_giveaways(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    context = _ctx(request)
    service = context.giveaways
    guild_id = context.settings.guild_id
    if request.method == "GET":
        items = await context.economy.list_shop()
        return _json_response({
            "ok": True,
            "giveaways": [_giveaway_payload(item, staff=True) for item in await service.list(guild_id)],
            "shop_items": [{"item_id": item.item_id, "name": item.name, "stock": item.stock}
                           for item in items if item.stock is None or item.stock > 0],
        })
    await _require_csrf(request, session)
    payload = await _read_json(request)
    title = _required_bounded_text(payload.get("prize_title"), field="prize_title", maximum=120)
    raw_date = _required_bounded_text(payload.get("draw_at"), field="draw_at", maximum=40)
    try:
        draw_at = datetime.fromisoformat(raw_date)
        if draw_at.utcoffset() is None:
            raise ValueError("no time zone")
        draw_at = draw_at.astimezone(UTC)
    except (ValueError, OverflowError):
        raise web.HTTPBadRequest(text="Укажите дату и время окончания розыгрыша.") from None
    channel_id = str(_bounded_integer(payload.get("channel_id"), field="channel_id", minimum=1, maximum=MAX_SQLITE_INTEGER))
    points = payload.get("prize_points")
    if points is not None:
        points = _bounded_integer(points, field="prize_points", minimum=1, maximum=1_000_000)
    shop_item = payload.get("shop_item_id")
    if shop_item is not None:
        shop_item = _required_bounded_text(shop_item, field="shop_item_id", maximum=64)
    kind = payload.get("prize_kind")
    if kind is not None and kind not in ("points", "shop", "manual"):
        raise web.HTTPBadRequest(text="Выберите вид приза.")
    description = _optional_bounded_text(payload.get("prize_description"), field="prize_description", maximum=500)
    winner_limit = _bounded_integer(payload.get("winner_limit", 1), field="winner_limit", minimum=1, maximum=100)
    key = _idempotency_key(request)
    route_key = "giveaway.create"
    normalized = {"channel_id": channel_id, "draw_at": draw_at.isoformat(), "prize_title": title,
                  "prize_points": points, "shop_item_id": shop_item}
    for field, value in (("prize_kind", kind), ("prize_description", description), ("winner_limit", winner_limit)):
        if field in payload:
            normalized[field] = value
    receipt = await _giveaway_creation_receipt(context, session, key)
    if receipt is None and not any(channel["id"] == channel_id for channel in await _giveaway_channels(context)):
        raise web.HTTPBadRequest(text="Выберите текстовый канал сервера GOD.")

    async def mutate(connection: Any) -> EconomyMutationResult:
        try:
            result = await service.create(
                guild_id=guild_id, channel_id=int(channel_id), prize_title=title, draw_at=draw_at,
                prize_points=points, shop_item_id=shop_item, created_by=int(session.user_id),
                prize_kind=kind, prize_description=description, winner_limit=winner_limit,
                idempotency_key=key, connection=connection,
            )
        except GiveawayError as error:
            raise _giveaway_http_error(error) from error
        return EconomyMutationResult(
            response={"ok": True, "giveaway": _giveaway_payload(result, staff=True)}, status=200,
            audit_action="giveaway_create", target_type="giveaway", target_id=result.giveaway_id,
            audit_detail=normalized,
        )

    return await _execute_economy_mutation(
        request, session, route_key=route_key, normalized_request=normalized, mutate=mutate,
    )


async def staff_giveaway_fulfill(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    await _require_csrf(request, session)
    context = _ctx(request)
    giveaway_id = request.match_info["giveaway_id"]
    service = context.giveaways
    payload = await _read_json(request) if request.can_read_body else {}
    winner_user_id = None
    normalized = {"giveaway_id": giveaway_id}
    if "winner_user_id" in payload:
        winner_user_id = _bounded_integer(payload["winner_user_id"], field="winner_user_id", minimum=1, maximum=MAX_SQLITE_INTEGER)
        normalized["winner_user_id"] = str(winner_user_id)

    async def mutate(connection: Any) -> EconomyMutationResult:
        try:
            result = await service.mark_fulfilled(
                giveaway_id, guild_id=context.settings.guild_id, actor_user_id=int(session.user_id),
                connection=connection, require_pending=True, winner_user_id=winner_user_id,
            )
        except GiveawayError as error:
            raise _giveaway_http_error(error) from error
        return EconomyMutationResult(
            response={"ok": True, "giveaway": _giveaway_payload(result, staff=True)}, status=200,
            audit_action="giveaway_fulfill", target_type="giveaway", target_id=giveaway_id,
            audit_detail={"item_id": result.shop_item_id, "winner": str(winner_user_id or result.winner_user_id)},
        )

    return await _execute_economy_mutation(
        request, session, route_key="giveaway.fulfill", normalized_request=normalized, mutate=mutate,
    )


async def staff_raffle(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    week_start, draw_date = _current_week(_ctx(request).settings)
    if request.method in {"GET", "HEAD"}:
        config = await _ctx(request).raffle_service.get_week_config(week_start)
        draw = await _ctx(request).raffle_service.get_draw(week_start)
        entrants = await _ctx(request).database.fetchval(
            "SELECT COUNT(*) FROM raffle_tickets WHERE week_key = ?",
            (week_start.isoformat(),),
            default=0,
        )
        return _json_response(
            {
                "ok": True,
                "config": _serialize(config),
                "draw": _serialize(draw),
                "entrants": int(entrants or 0),
            }
        )
    await _require_csrf(request, session)
    if _ctx(request).settings.shadow_mode:
        raise web.HTTPConflict(text="Экономические изменения отключены во время shadow mode.")
    raise web.HTTPGone(text="Билеты отключены. Создайте розыгрыш через обновлённую страницу.")


def _reset_selection(payload: Mapping[str, Any]) -> dict[str, Any]:
    scope, ledger = payload.get("scope"), payload.get("ledger")
    if scope not in ("member", "family") or ledger not in ("score", "wallet"):
        raise web.HTTPBadRequest(text="Выберите, кому и какой счёт обнулить.")
    user_id = payload.get("user_id")
    if scope == "member":
        user_id = str(_bounded_integer(user_id, field="user_id", minimum=1, maximum=MAX_SQLITE_INTEGER))
    elif user_id is not None:
        raise web.HTTPBadRequest(text="Для сброса семье Discord ID не нужен.")
    return {"scope": scope, "ledger": ledger, "user_id": user_id}


def _require_reset_scope(settings: Settings, session: WebSession, scope: str) -> None:
    if scope == "family" and int(session.user_id) not in settings.superadmin_user_ids:
        raise web.HTTPForbidden(text="Сброс для всей семьи доступен владельцу GOD.")


async def _reset_guild_revision(context: WebContext, *, connection: Any | None = None) -> int:
    query = "SELECT COALESCE(SUM(revision), 0) FROM discord_access_revisions WHERE guild_id = ?"
    args = (context.settings.guild_id,)
    if connection is None:
        return int(await context.database.fetchval(query, args))
    row = await (await connection.execute(query, args)).fetchone()
    return int(row[0])


async def _reset_targets(context: WebContext, selection: Mapping[str, Any]) -> tuple[tuple[int, ...], int]:
    revision = await _reset_guild_revision(context)
    try:
        if selection["scope"] == "family":
            ids = await context.discord.economy_family_ids()
        else:
            user_id = selection["user_id"]
            roles = await context.discord.active_member_roles(user_id)
            if not roles or context.settings.member_role_id not in roles:
                raise web.HTTPConflict(text="У этого участника сейчас нет семейной роли FQ.")
            ids = (int(user_id),)
    except DiscordUnavailable as error:
        raise web.HTTPServiceUnavailable(text="Discord не подтвердил состав семьи. Повторите проверку.") from error
    return ids, revision


async def _reset_snapshot(
    context: WebContext, session: WebSession, selection: Mapping[str, Any], targets: tuple[int, ...],
    access_revision: int, *, connection: Any,
) -> tuple[dict[str, Any], list[tuple[int, int]], str]:
    if access_revision != await _reset_guild_revision(context, connection=connection):
        raise web.HTTPConflict(text="Состав Discord изменился. Создайте новый предпросмотр.")
    balances = await context.economy.positive_balances(selection["ledger"], targets, connection=connection)
    summary = {
        **selection, "member_count": len(targets), "affected_count": len(balances),
        "total": sum(balance for _, balance in balances),
    }
    revision = _economy_request_hash({
        "actor": session.user_id, "guild": context.settings.guild_id,
        "selection": dict(selection), "targets": targets, "balances": balances,
    })
    return summary, balances, revision


async def staff_points_reset_preview(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    await _require_csrf(request, session)
    context = _ctx(request)
    selection = _reset_selection(await _read_json(request))
    _require_reset_scope(context.settings, session, selection["scope"])
    targets, access_revision = await _reset_targets(context, selection)
    async with context.database.read_transaction() as connection:
        summary, _, revision = await _reset_snapshot(
            context, session, selection, targets, access_revision, connection=connection
        )
    response = _json_response({"ok": True, "preview": {**summary, "revision": revision}})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _points_reset_receipt(context: WebContext, session: WebSession, key: str) -> Mapping[str, Any] | None:
    async with context.database.read_transaction() as connection:
        receipt = await context.repository.economy_mutation_receipt(
            actor_user_id=session.user_id, route_key="economy.reset", idempotency_key=key,
            connection=connection,
        )
    if receipt is not None:
        _require_reset_scope(context.settings, session, receipt["response"]["reset"]["scope"])
    return receipt


async def staff_points_reset_receipt(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    receipt = await _points_reset_receipt(_ctx(request), session, _idempotency_key(request))
    response = _json_response({"ok": True, "reset": None if receipt is None else receipt["response"]["reset"]})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def staff_points_reset(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    await _require_csrf(request, session)
    context = _ctx(request)
    payload = await _read_json(request)
    selection = _reset_selection(payload)
    _require_reset_scope(context.settings, session, selection["scope"])
    reason = _required_bounded_text(payload.get("reason"), field="reason", maximum=300)
    expected = payload.get("expected_revision")
    if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise web.HTTPBadRequest(text="Перед сбросом создайте предпросмотр.")
    key = _idempotency_key(request)
    existing = await _points_reset_receipt(context, session, key)
    targets, access_revision = ((), 0) if existing is not None else await _reset_targets(context, selection)

    async def mutate(connection: Any) -> EconomyMutationResult:
        summary, balances, revision = await _reset_snapshot(
            context, session, selection, targets, access_revision, connection=connection
        )
        if not secrets.compare_digest(expected, revision):
            raise web.HTTPConflict(text="Состав или балансы изменились. Создайте новый предпросмотр.")
        if not balances:
            raise web.HTTPConflict(text="На выбранном счёте нечего списывать.")
        adjust = context.economy.adjust_points if selection["ledger"] == "score" else context.economy.adjust_wallet
        for target_id, balance in balances:
            await adjust(
                target_id, -balance, reason=f"staff_reset:{reason}",
                idempotency_key=f"reset:{session.user_id}:{key}", reference_type="staff_reset",
                minimum_balance=0, connection=connection,
            )
        return EconomyMutationResult(
            response={"ok": True, "reset": summary}, status=200, audit_action="ledger_reset",
            target_type="user" if selection["scope"] == "member" else "guild",
            target_id=selection["user_id"] or str(context.settings.guild_id),
            audit_detail={**summary, "reason": reason, "idempotency_key": key, "revision": revision},
        )

    return await _execute_economy_mutation(
        request, session, route_key="economy.reset",
        normalized_request={**selection, "reason": reason, "expected_revision": expected}, mutate=mutate,
    )


async def staff_adjustment_receipt(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    key = _idempotency_key(request)
    context = _ctx(request)
    async with context.database.read_transaction() as connection:
        receipt = await context.repository.economy_mutation_receipt(
            actor_user_id=session.user_id,
            route_key="economy.adjustment",
            idempotency_key=key,
            connection=connection,
        )
    adjustment = (
        {field: receipt["response"][field] for field in ("ledger", "delta", "balance")}
        if receipt is not None else None
    )
    response = _json_response({"ok": True, "adjustment": adjustment})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def staff_adjustment(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    await _require_csrf(request, session)
    payload = await _read_json(request)
    target_user_id = str(
        _bounded_integer(
            payload.get("user_id"),
            field="user_id",
            minimum=1,
            maximum=MAX_SQLITE_INTEGER,
        )
    )
    ledger = _required_bounded_text(payload.get("ledger"), field="ledger", maximum=16)
    reason = _required_bounded_text(payload.get("reason"), field="reason", maximum=300)
    adjustment_type = _required_bounded_text(
        payload.get("adjustment_type"), field="adjustment_type", maximum=16
    ).lower()
    amount = _bounded_integer(
        payload.get("amount"), field="amount", minimum=1, maximum=100_000
    )
    if adjustment_type not in {"grant", "deduct", "fine"}:
        raise web.HTTPBadRequest(text="Выберите начисление, списание или штраф.")
    if ledger not in {"score", "wallet"}:
        raise web.HTTPBadRequest(text="ledger должен быть score или wallet.")
    delta = amount if adjustment_type == "grant" else -amount
    normalized = {
        "user_id": target_user_id,
        "ledger": ledger,
        "adjustment_type": adjustment_type,
        "amount": amount,
        "reason": reason,
    }

    async def mutate(connection: Any) -> EconomyMutationResult:
        idempotency_key = _idempotency_key(request)
        kwargs = {
            "reason": f"staff_adjustment:{adjustment_type}:{reason}",
            "idempotency_key": f"web-adjust:{idempotency_key}",
            "reference_type": "staff_adjustment",
            "reference_id": idempotency_key,
            "minimum_balance": 0,
            "connection": connection,
        }
        if ledger == "score":
            entry = await _ctx(request).economy.adjust_points(target_user_id, delta, **kwargs)
            resulting_balance = await _ctx(request).economy.points_balance(
                target_user_id, connection=connection
            )
        else:
            entry = await _ctx(request).economy.adjust_wallet(target_user_id, delta, **kwargs)
            resulting_balance = await _ctx(request).economy.wallet_balance(
                target_user_id, connection=connection
            )
        response = {
            "ok": True,
            "entry": _serialize(entry),
            "ledger": ledger,
            "adjustment_type": adjustment_type,
            "delta": delta,
            "balance": resulting_balance,
        }
        return EconomyMutationResult(
            response=response,
            status=201,
            audit_action="ledger_adjustment",
            target_type=ledger,
            target_id=target_user_id,
            audit_detail={
                "mutation_type": adjustment_type,
                "adjustment_type": adjustment_type,
                "amount": amount,
                "delta": delta,
                "reason": reason,
                "result": "applied",
                "resulting_balance": resulting_balance,
            },
        )

    return await _execute_economy_mutation(
        request,
        session,
        route_key="economy.adjustment",
        normalized_request=normalized,
        mutate=mutate,
    )


async def staff_order_transition(request: web.Request) -> web.Response:
    session, _ = await _require_economy_admin(request)
    await _require_csrf(request, session)
    payload = await _read_json(request)
    order_id = _required_bounded_text(
        request.match_info["order_id"], field="order_id", maximum=64
    )
    if not ORDER_ID_RE.fullmatch(order_id):
        raise web.HTTPBadRequest(text="Некорректный order_id.")
    action = _required_bounded_text(payload.get("action"), field="action", maximum=16).lower()
    reason = _required_bounded_text(payload.get("reason"), field="reason", maximum=500)
    if action not in {"fulfill", "refund", "cancel_refund"}:
        raise web.HTTPBadRequest(text="Неизвестное действие заказа.")
    normalized = {"order_id": order_id, "action": action, "reason": reason}

    async def mutate(connection: Any) -> EconomyMutationResult:
        if action == "fulfill":
            order = await _ctx(request).economy.fulfill(order_id, connection=connection)
        else:
            order = await _ctx(request).economy.refund(
                order_id, reason=reason, require_pending=action == "cancel_refund", connection=connection
            )
        return EconomyMutationResult(
            response={"ok": True, "order": _serialize(order)},
            status=200,
            audit_action=f"shop_order_{action}",
            target_type="shop_order",
            target_id=order_id,
            audit_detail={
                "mutation_type": action,
                "amount": int(getattr(order, "total_cost", 0)),
                "reason": reason,
                "result": str(getattr(order, "status", "")),
            },
        )

    return await _execute_economy_mutation(
        request,
        session,
        route_key="economy.order_transition",
        normalized_request=normalized,
        mutate=mutate,
    )


async def staff_news(request: web.Request) -> web.Response:
    await _require_staff(request)
    items = await _ctx(request).news_service.list_staff()
    return _json_response({"ok": True, "items": items})


async def staff_news_put(request: web.Request) -> web.Response:
    session, _ = await _require_staff(request, leadership=True)
    await _require_csrf(request, session)
    _idempotency_key(request)
    payload = await _read_json(request)
    slug = str(request.match_info.get("slug") or "")
    article = await _ctx(request).news_service.put(
        slug, payload, actor_user_id=session.user_id
    )
    await _ctx(request).repository.audit(
        actor_user_id=session.user_id,
        action="project_news_saved",
        target_type="project_news",
        target_id=slug,
        detail={"status": article["status"]},
    )
    return _json_response({"ok": True, "article": article})


async def staff_news_publish(request: web.Request) -> web.Response:
    session, _ = await _require_staff(request, leadership=True)
    await _require_csrf(request, session)
    _idempotency_key(request)
    payload = await _read_json(request)
    action = str(payload.get("action") or "")
    slug = str(request.match_info.get("slug") or "")
    try:
        article = await _ctx(request).news_service.set_publication(
            slug, action=action, actor_user_id=session.user_id
        )
    except KeyError:
        raise web.HTTPNotFound(text="Новость не найдена.") from None
    await _ctx(request).repository.audit(
        actor_user_id=session.user_id,
        action=f"project_news_{action}",
        target_type="project_news",
        target_id=slug,
    )
    return _json_response({"ok": True, "article": article})


def _catalog_response(dist: Path, raw_path: str) -> web.StreamResponse:
    if raw_path in {"/animations.html", "/capture-map.html", "/animations", "/animations/", "/capture-map", "/capture-map/"}:
        path = dist / ("capture-map.html" if raw_path.startswith("/capture-map") else "animations.html")
        headers = {"Content-Type": "text/html", "Cache-Control": "no-store"}
    else:
        match = re.fullmatch(r"/animations/media/([a-f0-9]{64}\.([a-z0-9]{3,4}))", raw_path)
        if not match or match[2] not in ANIMATION_MEDIA_TYPES:
            return web.Response(status=404, text="Ресурс не найден.")
        path = ANIMATION_MEDIA_DIR / match[1]
        headers = {
            "Content-Type": ANIMATION_MEDIA_TYPES[match[2]],
            "Cache-Control": "public, max-age=31536000, immutable",
        }
    with suppress(OSError, RuntimeError):
        # FileResponse may prefer a compressed sibling over the requested file.
        if (
            path.resolve(strict=True) == path and path.is_file()
            and not any(path.with_name(path.name + suffix).exists() for suffix in (".br", ".gz"))
        ):
            return web.FileResponse(path, headers=headers)
    return web.Response(status=404, text="Ресурс не найден.")


async def spa(request: web.Request) -> web.StreamResponse:
    # An encoded slash can reach this route before aiohttp exposes the decoded path.
    if _is_api_path(request.path):
        raise web.HTTPNotFound()
    dist = _ctx(request).frontend_dist.resolve()
    relative = request.match_info.get("path", "")
    if "\\" in relative or any(part.startswith(".") for part in relative.split("/")):
        raise web.HTTPNotFound()
    if request.path in {"/animations", "/animations.html", "/capture-map", "/capture-map.html"} or (
        request.path.startswith(("/animations/", "/animations\\", "/capture-map/", "/capture-map\\"))
    ):
        return _catalog_response(dist, request.rel_url.raw_path)
    if relative in {"guides", "guides.html", "guides/"} or relative.startswith("guides/"):
        shell = (dist / "guides.html").resolve()
        if shell.parent != dist or not shell.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(shell, headers={"Content-Type": "text/html", "Cache-Control": "no-store"})
    if relative == "management/points-log":
        raise web.HTTPFound(location="/staff/points-log")
    activation_prefix = "dashboard/tradehelper/connect/"
    if relative == "tradehelper" or relative.startswith(activation_prefix):
        is_activation = relative.startswith(activation_prefix)
        if is_activation and not _is_tradehelper_activation_path(request.path):
            raise web.HTTPNotFound(text="Некорректная ссылка TradeHelper.")
        shell = (dist / "tradehelper.html").resolve()
        if dist not in shell.parents or not shell.is_file():
            raise web.HTTPServiceUnavailable(text="Страница TradeHelper временно недоступна.")
        headers = {"Cache-Control": "no-store"}
        if is_activation:
            headers["X-Robots-Tag"] = "noindex, nofollow"
        return web.FileResponse(shell, headers=headers)
    if relative == "tradehelper.html":
        raise web.HTTPNotFound()
    candidate = (dist / relative).resolve() if relative else dist / "index.html"
    if dist in candidate.parents and candidate.is_file():
        if candidate.suffix.casefold() == ".webp":
            return web.FileResponse(candidate, headers={"Content-Type": "image/webp"})
        return web.FileResponse(candidate)
    if relative == "assets" or relative.startswith("assets/"):
        return web.Response(status=404, text="Ресурс не найден.")
    index = dist / "index.html"
    if index.is_file():
        return web.FileResponse(index)
    raise web.HTTPServiceUnavailable(text="Frontend bundle is not built.")


async def miki_marathon_events(request: web.Request) -> web.Response:
    remote = str(request.remote or "").strip()
    try:
        peer_is_loopback = bool(remote and ipaddress.ip_address(remote).is_loopback)
    except ValueError:
        peer_is_loopback = False
    if not peer_is_loopback or any(
        hdr in request.headers for hdr in ("Origin", "Forwarded", "X-Forwarded-For", "X-Real-IP")
    ):
        return _json_response({"error": "forbidden"}, status=403)
    context = _ctx(request)
    secret = context.settings.miki_marathon_secret
    if request.content_length is not None and request.content_length > 16_384:
        return _json_response({"error": "payload_too_large"}, status=413)
    try:
        raw = await request.read()
        if len(raw) > 16_384:
            return _json_response({"error": "payload_too_large"}, status=413)
    except (UnicodeDecodeError, ValueError):
        return _json_response({"error": "invalid_request"}, status=400)
    if not secret or context.miki_marathon_bridge is None:
        return _json_response({"error": "integration_unavailable"}, status=503)
    scheme, separator, supplied = request.headers.get("Authorization", "").partition(" ")
    if not separator or scheme.casefold() != "bearer" or not hmac.compare_digest(supplied, secret):
        return _json_response({"error": "unauthorized"}, status=401)
    if request.content_type != "application/json":
        return _json_response({"error": "json_required"}, status=415)
    try:
        payload = json.loads(raw)
        result = await context.miki_marathon_bridge.apply_event(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _json_response({"error": "invalid_json"}, status=400)
    except IdempotencyConflict:
        return _json_response({"error": "event_conflict"}, status=409)
    except (TypeError, ValueError) as exc:
        return _json_response({"error": str(exc)}, status=400)
    return _json_response({"ok": True, **result})


async def create_app(
    settings: Settings | None = None,
    *,
    database: Database | None = None,
    role_resolver: RoleResolver | None = None,
    frontend_dist: Path | None = None,
    application_service: Any = None,
    raffle_service: Any = None,
    news_service: Any = None,
    status_service: Any = None,
    news_sync_worker: Any = None,
    browser_notifications: BrowserNotifications | None = None,
) -> web.Application:
    runtime = settings or Settings.from_env()
    db = database or Database(runtime.database_path)
    await db.initialize()
    repository = WebRepository(db, runtime.session_secret)
    await repository.initialize()
    runtime.upload_root.mkdir(parents=True, exist_ok=True)
    outbox = OutboxService(db)
    economy = EconomyService(db, outbox)
    activity = ActivityService(
        db,
        timezone=runtime.timezone,
        text_cooldown_seconds=runtime.text_message_cooldown_seconds,
        text_window_minutes=runtime.text_window_minutes,
        text_daily_cap=runtime.text_daily_cap,
        voice_minutes_per_point=runtime.voice_minutes_per_point,
        voice_daily_cap=runtime.voice_daily_cap,
    )
    await economy.ensure_default_catalog()
    cipher = PersonalDataCipher(runtime.pii_encryption_key)
    if raffle_service is None:
        raffle_service = RaffleService(db, outbox)
    if news_service is None:
        news_service = NewsService(db, outbox, runtime.public_base_url)
    if news_sync_worker is None:
        news_sync_settings = NewsSyncSettings.from_env()
        if news_sync_settings.enabled:
            news_sync_worker = NewsSyncWorker(
                news_service,
                MikiNewsBridgeClient(news_sync_settings),
                news_sync_settings,
            )
    if status_service is None:
        game_servers_client = (
            MikiGameServersClient(runtime.game_servers_url)
            if runtime.game_servers_url
            else None
        )
        status_service = ServiceStatusService(
            db,
            game_servers_health=(
                game_servers_client.snapshot if game_servers_client is not None else None
            ),
        )
    timeout = ClientTimeout(total=15, connect=5, sock_read=10)
    http_session: ClientSession | None = None
    if role_resolver is None:
        http_session = ClientSession(timeout=timeout, raise_for_status=False)
        discord: DiscordClient | RoleResolver = DiscordClient(runtime, http_session, database=db)
    else:
        discord = role_resolver
    from .support_web import staff_support_permissions

    async def push_staff_access(user_id: str, category: str) -> bool:
        try:
            if category == "application_status":
                active_member_roles = getattr(discord, "active_member_roles", None)
                return active_member_roles is not None and await active_member_roles(user_id) is not None
            roles = await discord.roles_for(user_id)
        except DiscordMemberNotFound:
            return False
        if category == "application_new":
            return can_decide_application(runtime, int(user_id), roles)
        return staff_support_permissions(runtime, int(user_id), roles)[0]

    if browser_notifications is None:
        push_settings = BrowserNotificationSettings()
        if not runtime.shadow_mode:
            try:
                push_settings = BrowserNotificationSettings.from_env()
            except BrowserNotificationError as error:
                LOGGER.warning("Browser push configuration unavailable (%s)", error)
        browser_notifications = BrowserNotifications(db, push_settings, cipher=cipher, audience_check=push_staff_access)
    elif browser_notifications.audience_check is None:
        browser_notifications.audience_check = push_staff_access
    if application_service is None:
        upload_root = runtime.upload_root.resolve()

        async def purge_attachment(storage_key: str) -> None:
            await asyncio.to_thread(_remove_claimed_upload_file, upload_root, storage_key)

        application_service = ApplicationService(
            db,
            cipher,
            outbox,
            attachment_purger=purge_attachment,
            identity_guild_id=None if runtime.shadow_mode else runtime.guild_id,
            browser_notifications=None if runtime.shadow_mode else browser_notifications,
        )
    context = WebContext(
        settings=runtime,
        database=db,
        repository=repository,
        economy=economy,
        miki_marathon_bridge=MikiMarathonBridge(db, economy),
        giveaways=GiveawayService(db, outbox),
        activity=activity,
        family_reports=FamilyReports(db, cipher, timezone=runtime.timezone),
        majestic_history=MajesticHistoryStore(db, cipher),
        majestic_presence=MajesticPresenceStore(db, cipher, outbox),
        majestic_captures=MajesticCaptures(
            api_key=None if runtime.shadow_mode else runtime.majestic_captures_api_key,
            archive_path=runtime.database_path.with_name("majestic-captures.json"),
        ),
        capture_replays=CaptureReplayStore(
            db, cipher, outbox,
            runtime.majestic_family_snapshot_path.with_name(MEMBERS_FILE_NAME) if runtime.majestic_family_snapshot_path else None,
            source_timezone=runtime.majestic_collector_timezone, public_origin=runtime.public_base_url,
        ),
        live_updates=LiveUpdates(
            db, runtime.majestic_family_snapshot_path, guild_id=runtime.guild_id, activity_date=activity.local_date,
        ),
        discord=discord,
        http_session=http_session,
        frontend_dist=(
            frontend_dist
            or Path(os.environ.get("GOD_FRONTEND_DIST", Path(__file__).resolve().parents[2] / "frontend/dist"))
        ).resolve(),
        upload_root=runtime.upload_root.resolve(),
        support=SupportStore(
            db, cipher, outbox, guild_id=runtime.guild_id,
            browser_notifications=None if runtime.shadow_mode else browser_notifications,
        ),
        browser_notifications=browser_notifications,
        application_service=application_service,
        raffle_service=raffle_service,
        news_service=news_service,
        status_service=status_service,
        news_sync_worker=news_sync_worker,
        oauth_admission=OAuthAdmission(
            starts=SlidingWindowLimiter(per_client=6, global_limit=30),
            callbacks=SlidingWindowLimiter(per_client=10, global_limit=40),
            exchanges=asyncio.Semaphore(4),
        ),
        upload_slots=asyncio.Semaphore(4),
    )
    app = web.Application(
        middlewares=[error_middleware, session_middleware, security_headers_middleware],
        client_max_size=MAX_UPLOAD_BYTES + 64 * 1024,
    )
    app["god_context"] = context
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/readyz", readyz)
    app.router.add_post("/api/integrations/miki-marathon/events", miki_marathon_events)
    app.router.add_get("/api/live/events", live_events, allow_head=False)
    app.router.add_get("/api/public/leaderboard", public_leaderboard)
    app.router.add_get("/api/public/rewards", public_rewards)
    app.router.add_get("/api/public/features", public_features)
    app.router.add_get("/api/public/application-entry", public_application_entry)
    app.router.add_get("/api/public/server-status", public_server_status)
    app.router.add_get("/api/public/news", public_news)
    app.router.add_get("/api/public/news/{slug}", public_news_detail)
    app.router.add_get("/api/public/tradehelper", api_public_tradehelper)
    app.router.add_get("/api/public/tradehelper/download", api_public_tradehelper_download)
    app.router.add_get("/api/public/tradehelper/session", api_public_tradehelper_session, allow_head=False)
    app.router.add_post("/api/public/tradehelper/logout", api_public_tradehelper_logout)
    app.router.add_get("/oauth/start", oauth_start, allow_head=False)
    app.router.add_get("/oauth/callback", oauth_callback, allow_head=False)
    app.router.add_get("/auth/discord/callback", oauth_callback, allow_head=False)
    app.router.add_route("HEAD", "/oauth/start", oauth_head_forbidden)
    app.router.add_route("HEAD", "/oauth/callback", oauth_head_forbidden)
    app.router.add_route("HEAD", "/auth/discord/callback", oauth_head_forbidden)
    app.router.add_post("/api/auth/logout", logout)
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/me/tradehelper", api_tradehelper)
    app.router.add_get("/api/me/tradehelper/download", api_tradehelper_download)
    app.router.add_get("/api/me/tradehelper/legacy/download", api_tradehelper_legacy_download)
    app.router.add_get("/api/staff/tradehelper/pilot", api_tradehelper_pilot, allow_head=False)
    app.router.add_get("/api/staff/tradehelper/pilot/download", api_tradehelper_pilot_download, allow_head=False)
    app.router.add_get("/api/staff/tradehelper/licenses", api_tradehelper_license_history, allow_head=False)
    app.router.add_post("/api/staff/tradehelper/licenses", api_issue_tradehelper_license)
    app.router.add_get("/api/me/tradehelper/pairings/{request_id}", api_tradehelper_member_pairing, allow_head=False)
    app.router.add_post("/api/me/tradehelper/pairings/{request_id}/confirm", api_tradehelper_confirm_pairing)
    app.router.add_get("/api/staff/tradehelper/pairings", api_tradehelper_pending_pairings, allow_head=False)
    app.router.add_post("/api/staff/tradehelper/pairings/{request_id}/approve", api_tradehelper_approve_pairing)
    app.router.add_post("/api/staff/tradehelper/pairings/{request_id}/attach", api_tradehelper_attach_pairing)
    app.router.add_get("/api/staff/tradehelper/licenses/{license_id}/management",
                       api_tradehelper_manage_license, allow_head=False)
    app.router.add_post("/api/staff/tradehelper/licenses/{license_id}/management", api_tradehelper_manage_license)
    app.router.add_post("/api/staff/tradehelper/licenses/{license_id}/activation-key", api_tradehelper_activation_key)
    from .gatherings_web import add_routes as add_gathering_routes
    from .family_leave_web import add_routes as add_leave_routes
    from .leave_archive_web import add_routes as add_leave_archive_routes
    from .majestic_departure_review_web import add_routes as add_departure_review_routes
    from .staff_overview_web import staff_overview
    from .return_queue_web import mutate_return_check
    from .majestic_roster_links_web import add_routes as add_roster_link_routes
    from .notifications_web import add_routes as add_notification_routes
    from .operations_web import add_routes as add_operation_routes
    from .support_web import add_routes as add_support_routes
    from .task_board_web import add_routes as add_task_board_routes
    from .task_board_work import add_routes as add_task_board_work_routes

    add_gathering_routes(app.router)
    add_leave_routes(app.router)
    add_leave_archive_routes(app.router)
    add_departure_review_routes(app.router)
    app.router.add_get("/api/staff/overview", staff_overview)
    app.router.add_post("/api/staff/return-checks/{case_id}", mutate_return_check)
    add_roster_link_routes(app.router)
    add_support_routes(app.router)
    add_operation_routes(app.router)
    add_notification_routes(app.router)
    add_task_board_routes(app.router)
    add_task_board_work_routes(app.router)
    app.router.add_get("/api/me/activity", api_my_activity)
    app.router.add_get("/api/me/roster", api_family_roster)
    app.router.add_get("/api/me/birthdays", api_family_birthdays)
    app.router.add_get("/api/me/ledger", api_my_ledger)
    app.router.add_get("/api/staff/points-log", staff_points_log)
    app.router.add_post("/api/staff/points-log/{ledger}/{entry_id}/cancel", staff_cancel_credit)
    app.router.add_get("/api/me/orders", api_my_orders)
    app.router.add_get("/api/me/orders/{order_id}", api_my_order)
    app.router.add_post("/api/me/orders/{order_id}/delivery", api_request_order_delivery)
    app.router.add_get("/api/me/application", api_my_application)
    app.router.add_get("/api/me/identity", api_my_identity)
    app.router.add_get("/api/me/raffle", api_my_raffle)
    app.router.add_get("/api/me/giveaways", member_giveaways)
    app.router.add_post("/api/me/giveaways/{giveaway_id}/join", member_giveaway_join)
    app.router.add_get("/api/me/majestic-family", api_my_majestic_family)
    app.router.add_get("/api/me/majestic-family/highlights", api_my_majestic_highlights)
    app.router.add_get("/api/me/majestic-family/members", api_my_majestic_members)
    app.router.add_get("/api/me/majestic-auctions", api_my_majestic_auctions)
    app.router.add_get("/api/me/majestic-auctions/{lot_id}", api_my_majestic_auctions)
    app.router.add_get("/api/me/majestic-family/history", api_my_majestic_history)
    app.router.add_post("/api/me/majestic-family/history/search", api_my_majestic_history_search)
    app.router.add_post("/api/shop/purchase", purchase)
    app.router.add_get("/api/shop/purchase/receipt", purchase_receipt)
    app.router.add_post("/api/applications/upload", upload_application_image)
    app.router.add_post("/api/applications", submit_application)
    app.router.add_get("/api/staff/applications", staff_applications)
    app.router.add_get("/api/staff/application-notifications", staff_application_notifications)
    app.router.add_post("/api/staff/overlay/tag", staff_overlay_tag)
    app.router.add_post("/api/staff/applications/search", staff_application_search)
    app.router.add_get("/api/staff/applications/cooldown", staff_application_cooldown)
    app.router.add_put("/api/staff/applications/cooldown", staff_application_cooldown)
    app.router.add_get(
        "/api/staff/applications/{application_id}", staff_application_detail
    )
    app.router.add_get(
        "/api/staff/applications/{application_id}/screenshot", staff_application_screenshot
    )
    app.router.add_post(
        "/api/staff/applications/{application_id}/transition",
        staff_application_transition,
    )
    app.router.add_post("/api/staff/applications/{application_id}/authorize-retry",
                        staff_application_authorize_retry)
    app.router.add_post("/api/staff/applications/{application_id}/retry-candidate-notice",
                        staff_application_retry_candidate_notice)
    from .member_identity_transfer_web import confirm as confirm_application_identity_transfer
    from .member_identity_transfer_web import status as application_identity_transfer_status
    app.router.add_get("/api/staff/applications/{application_id}/identity-transfer",
                       application_identity_transfer_status)
    app.router.add_post("/api/staff/applications/{application_id}/identity-transfer",
                        confirm_application_identity_transfer)
    app.router.add_post(
        "/api/staff/applications/{application_id}/purge",
        staff_application_purge,
    )
    from .application_annulment_web import add_routes as add_application_annulment_routes
    from .application_interview_web import add_routes as add_application_interview_routes

    add_application_annulment_routes(app.router)
    add_application_interview_routes(app.router)
    app.router.add_get("/api/staff/activity-rules", staff_activity_rules)
    app.router.add_put("/api/staff/activity-rules", staff_activity_rules)
    app.router.add_get("/api/staff/recruitment-report", staff_recruitment_report)
    app.router.add_get("/api/admin/family-reports", admin_family_reports)
    app.router.add_put("/api/admin/family-reports", admin_family_reports)
    app.router.add_get("/api/admin/family-reports/manual", admin_family_report_manual)
    app.router.add_post("/api/admin/family-reports/manual", admin_family_report_manual)
    app.router.add_get("/api/admin/majestic-family", admin_majestic_family)
    app.router.add_get("/api/admin/majestic-family/members", admin_majestic_members)
    app.router.add_post("/api/admin/majestic-family/members/{static_id}/joined-at", admin_majestic_member_join_date)
    app.router.add_get("/api/admin/majestic-family/ranks", admin_majestic_ranks)
    app.router.add_get("/api/capture-map", api_capture_map)
    from .capture_map_room import install_capture_rooms
    install_capture_rooms(app)
    app.router.add_get("/api/admin/majestic-captures", admin_majestic_captures)
    app.router.add_get("/api/admin/capture-replays", admin_capture_replays)
    app.router.add_get("/api/admin/capture-replays/{replay_id}", admin_capture_replay)
    app.router.add_get("/api/admin/capture-replays/{replay_id}/logs", admin_capture_replay_logs)
    app.router.add_get("/api/admin/capture-replays/{replay_id}/player", admin_capture_replay_player)
    app.router.add_post("/api/admin/capture-replays/{replay_id}/identity", admin_capture_replay_identity)
    app.router.add_post("/api/admin/capture-replays/{replay_id}/feedback", admin_capture_replay_feedback)
    app.router.add_get("/api/admin/majestic-family/history", admin_majestic_history)
    app.router.add_post("/api/admin/majestic-family/history/search", admin_majestic_history_search)
    app.router.add_get("/api/me/knowledge", member_knowledge)
    app.router.add_get("/api/me/knowledge/media/{card_id}", member_knowledge_media)
    app.router.add_get("/api/admin/knowledge", admin_knowledge_channels)
    app.router.add_put("/api/admin/knowledge/{channel_id}/{card_id}", admin_save_knowledge_card)
    app.router.add_get("/api/staff/shop/items", staff_shop_items)
    app.router.add_put("/api/staff/shop/items", staff_shop_items)
    app.router.add_get("/api/staff/orders", staff_orders)
    app.router.add_post(
        "/api/staff/orders/{order_id}/transition", staff_order_transition
    )
    app.router.add_get("/api/staff/audit", staff_audit)
    app.router.add_get("/api/public/site-design", public_site_design)
    app.router.add_get("/api/staff/site-design", staff_site_design)
    app.router.add_put("/api/staff/site-design", staff_site_design)
    app.router.add_post("/api/staff/site-design/revert", staff_site_design)
    app.router.add_get("/api/staff/raffle", staff_raffle)
    app.router.add_put("/api/staff/raffle", staff_raffle)
    app.router.add_get("/api/staff/giveaways", staff_giveaways, allow_head=False)
    app.router.add_post("/api/staff/giveaways", staff_giveaways)
    app.router.add_get("/api/staff/giveaways/channels", staff_giveaway_channels)
    app.router.add_get("/api/staff/giveaways/receipt", staff_giveaway_receipt, allow_head=False)
    app.router.add_post("/api/staff/giveaways/{giveaway_id}/fulfill", staff_giveaway_fulfill)
    app.router.add_post("/api/staff/adjustments", staff_adjustment)
    app.router.add_get("/api/staff/adjustments/receipt", staff_adjustment_receipt, allow_head=False)
    app.router.add_post("/api/staff/adjustments/reset/preview", staff_points_reset_preview)
    app.router.add_post("/api/staff/adjustments/reset", staff_points_reset)
    app.router.add_get("/api/staff/adjustments/reset/receipt", staff_points_reset_receipt, allow_head=False)
    app.router.add_get("/api/staff/news", staff_news)
    app.router.add_put("/api/staff/news/{slug}", staff_news_put)
    app.router.add_post("/api/staff/news/{slug}/publish", staff_news_publish)
    if (
        runtime.guild_id == DEFAULT_GUILD_ID and not runtime.shadow_mode
        and runtime.majestic_family_snapshot_path is not None
        and runtime.majestic_recovery_owner_id is not None
        and runtime.public_base_url.startswith("https://")
    ):
        MajesticRecoveryWeb(
            origin=runtime.public_base_url,
            snapshot=runtime.majestic_family_snapshot_path,
            status_path=runtime.majestic_recovery_status_path,
            owner_session=_majestic_recovery_owner_session,
            require_owner=_require_majestic_recovery_owner,
            raw_session=_raw_session,
            require_csrf=_require_csrf,
        ).register(app)
    if (
        runtime.guild_id == DEFAULT_GUILD_ID and not runtime.shadow_mode
        and os.environ.get("GOD_ENABLE_TELEGRAM_BRIDGE") == "1"
        and runtime.public_base_url.startswith("https://")
        and runtime.majestic_recovery_owner_id is not None
        and runtime.gathering_announcement_channel_id is not None
        and runtime.capt_voice_channel_ids
        and os.environ.get("STATE_DIRECTORY") == str(STATE_ROOT / "telegram")
    ):
        from .gatherings import Gatherings
        from .telegram_majestic_automation import STATE_DIRECTORY, TelegramMajesticAutomation
        from .telegram_majestic_chat_setup import TelegramMajesticChatSetup
        from .telegram_majestic_web import TelegramMajesticWeb

        telegram = TelegramMajesticAutomation(
            directory=STATE_DIRECTORY,
            gatherings=Gatherings(db, runtime.guild_id),
            announcement_channel=runtime.gathering_announcement_channel_id,
            voice_channel=runtime.capt_voice_channel_ids[0],
            snapshot=runtime.majestic_family_snapshot_path,
        )
        chat_setup = TelegramMajesticChatSetup(STATE_DIRECTORY, telegram.receive)
        TelegramMajesticWeb(
            telegram, origin=runtime.public_base_url,
            require_owner=_require_majestic_recovery_owner,
            raw_session=_raw_session, require_csrf=_require_csrf,
            chat_setup=chat_setup,
        ).register(app)

        async def telegram_worker(_: web.Application):
            task = asyncio.create_task(telegram.start(), name="god-telegram-majestic")
            chats = asyncio.create_task(chat_setup.start(), name="god-telegram-chat-setup")
            try:
                yield
            finally:
                task.cancel()
                chats.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                with suppress(asyncio.CancelledError):
                    await chats
                await asyncio.gather(telegram.close(), chat_setup.close())

        app.cleanup_ctx.append(telegram_worker)
    if (context.frontend_dist / "marketplace.html").is_file():
        from .marketplace_web import install_marketplace

        install_marketplace(
            app, frontend_dist=context.frontend_dist, public_base_url=runtime.public_base_url,
            index_enabled=not runtime.shadow_mode,
        )
    app.router.add_get(r"/{path:(?!api(?:/|$)).*}", spa)

    async def database_reader_pool(_: web.Application):
        async with db.read_pool():
            yield

    async def browser_push_worker(_: web.Application):
        task = asyncio.create_task(browser_notifications.run(), name="god-browser-push")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def public_status_worker(_: web.Application):
        task = asyncio.create_task(status_service.run_public_refresh(), name="god-public-status")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def live_update_worker(_: web.Application):
        task = asyncio.create_task(context.live_updates.run(), name="god-web-live-updates")
        try:
            yield
        finally:
            context.live_updates.close()
            await task

    async def close_live_streams(_: web.Application) -> None:
        context.live_updates.close()

    async def backfill_application_archive() -> None:
        try:
            updated = await context.application_service.backfill_staff_archive_previews()
        except Exception as exc:
            LOGGER.warning("Application archive previews unavailable during startup (%s)", type(exc).__name__)
        else:
            if updated:
                LOGGER.info("Prepared %d application archive previews", updated)

    async def cleanup_expired_uploads() -> None:
        try:
            await _purge_expired_uploads(context)
        except Exception:
            LOGGER.exception("Private upload cleanup failed")

    async def resume_attachment_purges() -> None:
        if isinstance(context.application_service, ApplicationService):
            try:
                deferred = await context.application_service.resume_attachment_purges()
            except (DatabaseError, OSError):
                LOGGER.warning("Application attachment purge queue unavailable")
            else:
                if deferred:
                    LOGGER.warning("Application attachment purges deferred: %d", deferred)

    async def upload_cleanup_loop() -> None:
        next_expiry = time.monotonic() + UPLOAD_CLEANUP_SECONDS
        while True:
            await asyncio.sleep(APPLICATION_ATTACHMENT_PURGE_RETRY_SECONDS)
            await resume_attachment_purges()
            if time.monotonic() >= next_expiry:
                await cleanup_expired_uploads()
                next_expiry = time.monotonic() + UPLOAD_CLEANUP_SECONDS

    async def start_background_workers(_: web.Application) -> None:
        await resume_attachment_purges()
        await cleanup_expired_uploads()
        context.upload_cleanup_task = asyncio.create_task(
            upload_cleanup_loop(), name="god-private-upload-cleanup"
        )
        if isinstance(context.application_service, ApplicationService):
            context.archive_backfill_task = asyncio.create_task(backfill_application_archive(), name="god-application-archive-previews")
        if context.news_sync_worker is not None:
            await context.news_sync_worker.start()

    async def cleanup(_: web.Application) -> None:
        if context.archive_backfill_task is not None:
            context.archive_backfill_task.cancel()
            with suppress(asyncio.CancelledError):
                await context.archive_backfill_task
        if context.upload_cleanup_task is not None:
            context.upload_cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await context.upload_cleanup_task
            context.upload_cleanup_task = None
        if context.news_sync_worker is not None:
            await context.news_sync_worker.stop()
        if context.http_session is not None:
            await context.http_session.close()

    async def majestic_captures_worker(_: web.Application):
        task = asyncio.create_task(context.majestic_captures.run(), name="god-majestic-captures")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app.cleanup_ctx.append(database_reader_pool)
    if browser_notifications.settings.enabled and not runtime.shadow_mode:
        app.cleanup_ctx.append(browser_push_worker)
    if isinstance(status_service, ServiceStatusService):
        app.cleanup_ctx.append(public_status_worker)
    app.cleanup_ctx.append(live_update_worker)
    if not runtime.shadow_mode and runtime.majestic_captures_api_key:
        app.cleanup_ctx.append(majestic_captures_worker)
    app.on_startup.append(start_background_workers)
    app.on_shutdown.append(close_live_streams)
    app.on_cleanup.append(cleanup)
    return app


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("GOD_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    web.run_app(
        create_app(),
        host=os.environ.get("GOD_WEB_HOST", "127.0.0.1"),
        port=int(os.environ.get("GOD_WEB_PORT", "8787")),
        access_log_class=RedactedAccessLogger,
        print=None,
    )


if __name__ == "__main__":
    main()

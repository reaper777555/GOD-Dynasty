from __future__ import annotations

import base64
import binascii
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

from .majestic_family import VERIFIED_COLLECTOR_TIMEZONE


class SettingsError(ValueError):
    """Raised when required runtime configuration is absent or unsafe."""


# These small values keep an isolated local database usable without Discord.
# No production deployment can start with them.
def _local_id(name: str, fallback: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return fallback
    if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) >= 2**63:
        raise SettingsError(f"{name} must be a positive ID")
    return int(raw)


DEFAULT_GUILD_ID = _local_id("GOD_GUILD_ID", 10001)
DEFAULT_FAMILY_ROLE_ID = _local_id("GOD_FAMILY_ROLE_ID", 10002)
DEFAULT_RECRUITER_ROLE_ID = _local_id("GOD_RECRUITER_ROLE_ID", 10003)
DEFAULT_SENIOR_ROLE_ID = _local_id("GOD_SENIOR_ROLE_ID", 10004)
DEFAULT_DEPUTY_ROLE_ID = _local_id("GOD_DEPUTY_ROLE_ID", 10005)
DEFAULT_LEADER_ROLE_ID = _local_id("GOD_LEADER_ROLE_ID", 10006)
DEFAULT_SUPERADMIN_USER_ID = _local_id("GOD_SUPERADMIN_USER_ID", 10007)
DEFAULT_NEWS_CHANNEL_ID = _local_id("GOD_NEWS_CHANNEL_ID", 10008)
DEFAULT_APPLICATIONS_CATEGORY_ID = _local_id("GOD_APPLICATIONS_CATEGORY_ID", 10009)
DEFAULT_APPLICATIONS_CHANNEL_ID = _local_id("GOD_APPLICATIONS_CHANNEL_ID", 10010)
DEFAULT_PUBLIC_APPLICATIONS_CHANNEL_ID = _local_id("GOD_PUBLIC_APPLICATIONS_CHANNEL_ID", 10011)
DEFAULT_AUDIT_CHANNEL_ID = _local_id("GOD_AUDIT_CHANNEL_ID", 10012)
DEFAULT_STAFF_ROLE_IDS = frozenset(
    {
        DEFAULT_RECRUITER_ROLE_ID,
        DEFAULT_SENIOR_ROLE_ID,
        DEFAULT_DEPUTY_ROLE_ID,
        DEFAULT_LEADER_ROLE_ID,
    }
)


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise SettingsError(f"{name} is required")
    return value


def _positive_int(value: str, name: str) -> int:
    text = value.strip()
    if not re.fullmatch(r"[1-9][0-9]{0,18}", text) or int(text) >= 2**63:
        raise SettingsError(f"{name} must be a positive decimal ID below 2**63")
    return int(text)


def _id_set(value: str, name: str) -> frozenset[int]:
    if not value.strip():
        return frozenset()
    return frozenset(_positive_int(part, name) for part in value.split(","))


def _boolean(value: str, name: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise SettingsError(f"{name} must be a boolean")


def _validate_fernet_key(value: str) -> None:
    try:
        decoded = base64.urlsafe_b64decode(value.encode("ascii"))
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise SettingsError("PII_ENCRYPTION_KEY must be a URL-safe base64 Fernet key") from exc
    if len(decoded) != 32:
        raise SettingsError("PII_ENCRYPTION_KEY must decode to exactly 32 bytes")


@dataclass(frozen=True, slots=True, kw_only=True)
class Settings:
    database_path: Path
    upload_root: Path
    public_base_url: str
    discord_enabled: bool
    shadow_mode: bool
    discord_token: str | None = field(repr=False)
    discord_client_id: int
    discord_client_secret: str = field(repr=False)
    discord_redirect_uri: str
    session_secret: str = field(repr=False)
    pii_encryption_key: str = field(repr=False)
    guild_id: int
    miki_marathon_secret: str | None = field(default=None, repr=False)
    game_servers_url: str | None = None
    news_channel_id: int = DEFAULT_NEWS_CHANNEL_ID
    applications_category_id: int = DEFAULT_APPLICATIONS_CATEGORY_ID
    applications_channel_id: int = DEFAULT_APPLICATIONS_CHANNEL_ID
    public_applications_invite_code: str | None = None
    public_applications_channel_id: int | None = None
    application_log_channel_id: int | None = None
    audit_channel_id: int = DEFAULT_AUDIT_CHANNEL_ID
    community_log_channel_id: int | None = None
    support_notice_channel_id: int | None = None
    feedback_reward_role_id: int | None = None
    welcome_channel_id: int | None = None
    birthday_channel_id: int | None = None
    family_roster_channel_id: int | None = None
    gathering_announcement_channel_id: int | None = None
    gathering_high_role_id: int | None = None
    family_blacklist_channel_id: int | None = None
    family_blacklist_reader_role_ids: frozenset[int] = frozenset()
    majestic_family_snapshot_path: Path | None = None
    majestic_family_log_channel_id: int | None = None
    majestic_presence_channel_id: int | None = None
    majestic_departure_mode: str = "disabled"
    majestic_roster_roles_mode: str = "disabled"
    majestic_extra_family_role_ids: frozenset[int] = frozenset()
    capt_role_id: int | None = None
    capt_voice_channel_ids: tuple[int, ...] = ()
    capture_replays_channel_id: int | None = None
    marathon_channel_id: int | None = None
    capture_results_channel_id: int | None = None
    capture_results_publish_from: datetime | None = None
    majestic_captures_api_key: str | None = None
    majestic_collector_timezone: str | None = None
    majestic_recovery_owner_id: int | None = None
    majestic_recovery_status_path: Path | None = None
    report_presence_enabled: bool = False
    assistant_channel_id: int | None = None
    assistant_mention_channel_ids: frozenset[int] = frozenset()
    assistant_corpus_path: Path | None = None
    assistant_model_url: str | None = None
    assistant_model_name: str | None = None
    operations_channel_id: int | None = None
    moderation_channel_ids: frozenset[int] = frozenset()
    moderation_all_channels: bool = False
    moderation_rule_ids: frozenset[int] = frozenset()
    moderation_warn_on_text: bool = False
    member_role_id: int = DEFAULT_FAMILY_ROLE_ID
    guest_nickname_role_id: int | None = None
    recruiter_role_id: int = DEFAULT_RECRUITER_ROLE_ID
    senior_role_id: int = DEFAULT_SENIOR_ROLE_ID
    deputy_role_id: int = DEFAULT_DEPUTY_ROLE_ID
    leader_role_id: int = DEFAULT_LEADER_ROLE_ID
    superadmin_user_id: int = DEFAULT_SUPERADMIN_USER_ID
    staff_role_ids: frozenset[int] = DEFAULT_STAFF_ROLE_IDS
    tech_support_agent_role_ids: frozenset[int] = frozenset()
    tradehelper_license_history_url: str | None = None
    tradehelper_license_history_token_file: Path | None = field(default=None, repr=False)
    tradehelper_pairing_token_file: Path | None = field(default=None, repr=False)
    tradehelper_management_token_file: Path | None = field(default=None, repr=False)
    tradehelper_pilot_installer_path: Path | None = field(default=None, repr=False)
    tradehelper_pilot_installer_sha256: str | None = None
    tradehelper_member_installer_path: Path | None = field(default=None, repr=False)
    tradehelper_member_installer_sha256: str | None = None
    superadmin_user_ids: frozenset[int] = frozenset({DEFAULT_SUPERADMIN_USER_ID})
    afk_channel_id: int | None = None
    waiting_channel_ids: frozenset[int] = frozenset()
    interview_channel_ids: frozenset[int] = frozenset()
    interview_category_ids: frozenset[int] = frozenset()
    text_activity_channel_ids: frozenset[int] = frozenset()
    voice_activity_channel_ids: frozenset[int] = frozenset()
    timezone: str = "Europe/Moscow"
    text_message_cooldown_seconds: int = 60
    text_window_minutes: int = 15
    text_daily_cap: int = 10
    voice_minutes_per_point: int = 15
    voice_daily_cap: int = 10

    @property
    def family_role_id(self) -> int:
        """Explicit alias matching the deployment environment terminology."""
        return self.member_role_id

    @property
    def managed_guest_nickname_policy(self) -> bool:
        return not self.shadow_mode and self.guest_nickname_role_id is not None

    @property
    def recruiter_role_ids(self) -> frozenset[int]:
        return frozenset({self.recruiter_role_id})

    @property
    def leadership_role_ids(self) -> frozenset[int]:
        return frozenset({self.senior_role_id, self.deputy_role_id, self.leader_role_id})

    @property
    def majestic_removable_family_role_ids(self) -> frozenset[int]:
        return (
            frozenset({self.member_role_id}) | self.recruiter_role_ids | self.leadership_role_ids | self.majestic_extra_family_role_ids
        ) - self.tech_support_agent_role_ids - {self.guild_id, self.guest_nickname_role_id}

    @property
    def economy_admin_role_ids(self) -> frozenset[int]:
        """Roles allowed to mutate balances, bonuses, orders, and prizes."""
        return frozenset({self.deputy_role_id, self.leader_role_id})

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        env = dict(os.environ if environ is None else environ)
        env = {k: v for k, v in env.items() if not (k.endswith("_ID") and not v.strip())}
        enabled_raw = env.get("GOD_DISCORD_ENABLED")
        disabled_raw = env.get("GOD_DISABLE_DISCORD")
        if enabled_raw is not None:
            discord_enabled = _boolean(enabled_raw, "GOD_DISCORD_ENABLED")
        elif disabled_raw is not None:
            discord_enabled = not _boolean(disabled_raw, "GOD_DISABLE_DISCORD")
        else:
            discord_enabled = False
        if enabled_raw is not None and disabled_raw is not None:
            disabled = _boolean(disabled_raw, "GOD_DISABLE_DISCORD")
            if discord_enabled == disabled:
                raise SettingsError("GOD_DISCORD_ENABLED and GOD_DISABLE_DISCORD disagree")
        live = not _boolean(env.get("GOD_SHADOW_MODE", "true"), "GOD_SHADOW_MODE")
        if live and not discord_enabled:
            raise SettingsError("GOD_DISCORD_ENABLED=1 is required outside shadow mode")
        if discord_enabled:
            identifiers = (
                "GOD_CLIENT_ID",
                "GOD_GUILD_ID",
                "GOD_FAMILY_ROLE_ID",
                "GOD_RECRUITER_ROLE_ID",
                "GOD_SENIOR_ROLE_ID",
                "GOD_DEPUTY_ROLE_ID",
                "GOD_LEADER_ROLE_ID",
                "GOD_SUPERADMIN_USER_ID",
                "GOD_NEWS_CHANNEL_ID",
                "GOD_APPLICATIONS_CATEGORY_ID",
                "GOD_APPLICATIONS_CHANNEL_ID",
                "GOD_AUDIT_CHANNEL_ID",
            )
            for name in identifiers:
                if not re.fullmatch(r"[1-9][0-9]{16,19}", _required(env, name)) or int(env[name]) >= 2**63:
                    raise SettingsError(f"{name} must be a configured Discord ID")
            if len({env[key].strip() for key in identifiers}) != len(identifiers):
                raise SettingsError("Discord guild, roles, owner, client and channels must be distinct")
        guild_number = _positive_int(env.get("GOD_GUILD_ID", str(DEFAULT_GUILD_ID)), "GOD_GUILD_ID")
        role_sets: dict[str, set[int] | frozenset[int]] = {}
        for name, value in env.items():
            if name.startswith("GOD_") and name.endswith(("_ROLE_ID", "_ROLE_IDS")) and value.strip():
                roles = _id_set(value, name) if name.endswith("_IDS") else {_positive_int(value, name)}
                role_sets[name] = roles
                if guild_number in roles:
                    raise SettingsError(f"{name} cannot grant access to @everyone")
        # Roles granted automatically to newcomers or as rewards must never
        # double as a staff, participant or read-access role.
        for grant in ("GOD_GUEST_NICKNAME_ROLE_ID", "GOD_FEEDBACK_REWARD_ROLE_ID", "GOD_CAPT_ROLE_ID"):
            if grant in role_sets and any(
                role_sets[grant] & roles for other, roles in role_sets.items() if other != grant
            ):
                raise SettingsError(f"{grant} cannot be shared with another role setting")
        if env.get("GOD_MAJESTIC_CAPTURES_API_KEY", "").strip():
            _positive_int(_required(env, "GOD_MAJESTIC_FAMILY_ID"), "GOD_MAJESTIC_FAMILY_ID")
        if env.get("GOD_MAJESTIC_SNAPSHOT_PATH", "").strip():
            _positive_int(_required(env, "GOD_MAJESTIC_CHARACTER_ID"), "GOD_MAJESTIC_CHARACTER_ID")
            _required(env, "GOD_MAJESTIC_FAMILY_NAME")
        if any(env.get(k, "").strip() for k in env if k.startswith("GOD_TRADEHELPER_") and k.endswith("TOKEN_FILE")):
            _required(env, "GOD_TRADEHELPER_ORIGIN")
        token = (env.get("GOD_DISCORD_TOKEN", "").strip() or None) if discord_enabled else None
        client_secret = _required(env, "GOD_CLIENT_SECRET") if discord_enabled else ""
        session_secret = _required(env, "GOD_SESSION_SECRET")
        encryption_key = _required(env, "GOD_PII_ENCRYPTION_KEY")
        if discord_enabled and token is None:
            raise SettingsError("GOD_DISCORD_TOKEN is required while Discord is enabled")
        if token is not None and len(token) < 20:
            raise SettingsError("GOD_DISCORD_TOKEN is malformed")
        if discord_enabled and len(client_secret) < 16:
            raise SettingsError("GOD_CLIENT_SECRET is malformed")
        if len(session_secret.encode("utf-8")) < 32:
            raise SettingsError("GOD_SESSION_SECRET must contain at least 32 bytes")
        _validate_fernet_key(encryption_key)
        miki_marathon_secret = env.get("GOD_MIKI_MARATHON_SECRET", "").strip()
        miki_marathon_secret_file = env.get("GOD_MIKI_MARATHON_SECRET_FILE", "").strip()
        if miki_marathon_secret and miki_marathon_secret_file:
            raise SettingsError("configure only one Miki marathon secret source")
        if miki_marathon_secret_file:
            secret_path = Path(miki_marathon_secret_file)
            if not secret_path.is_absolute():
                raise SettingsError("GOD_MIKI_MARATHON_SECRET_FILE must be absolute")
            try:
                miki_marathon_secret = secret_path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise SettingsError("GOD_MIKI_MARATHON_SECRET_FILE is unavailable") from exc
        if miki_marathon_secret and len(miki_marathon_secret.encode("utf-8")) < 32:
            raise SettingsError("GOD_MIKI_MARATHON_SECRET must contain at least 32 bytes")

        public_base_url = _required(env, "GOD_PUBLIC_BASE_URL").rstrip("/")
        majestic_snapshot = env.get("GOD_MAJESTIC_SNAPSHOT_PATH", "").strip()
        recovery_owner = env.get("GOD_MAJESTIC_RECOVERY_OWNER_ID", "").strip()
        recovery_status = env.get("GOD_MAJESTIC_RECOVERY_STATUS_PATH", "").strip()
        assistant_corpus = env.get("GOD_ASSISTANT_CORPUS_PATH", "").strip()
        if assistant_corpus and not Path(assistant_corpus).is_absolute():
            raise SettingsError("GOD_ASSISTANT_CORPUS_PATH must be absolute")
        if majestic_snapshot and not Path(majestic_snapshot).is_absolute():
            raise SettingsError("GOD_MAJESTIC_SNAPSHOT_PATH must be absolute")
        if recovery_owner and not re.fullmatch(r"[1-9][0-9]{16,19}", recovery_owner):
            raise SettingsError("GOD_MAJESTIC_RECOVERY_OWNER_ID must be a Discord user ID")
        if recovery_status and not Path(recovery_status).is_absolute():
            raise SettingsError("GOD_MAJESTIC_RECOVERY_STATUS_PATH must be absolute")
        majestic_collector_timezone = env.get("GOD_MAJESTIC_COLLECTOR_TIMEZONE", "").strip()
        if majestic_collector_timezone and majestic_collector_timezone != VERIFIED_COLLECTOR_TIMEZONE:
            raise SettingsError("GOD_MAJESTIC_COLLECTOR_TIMEZONE must be Etc/UTC when configured")
        parsed_public = urlparse(public_base_url)
        if (
            parsed_public.scheme not in {"https", "http"}
            or not parsed_public.netloc
            or parsed_public.username is not None
            or parsed_public.password is not None
            or parsed_public.query
            or parsed_public.fragment
            or parsed_public.path not in {"", "/"}
        ):
            raise SettingsError("GOD_PUBLIC_BASE_URL must be an origin-only HTTP(S) URL")
        if parsed_public.scheme != "https" and parsed_public.hostname not in {
            "127.0.0.1",
            "localhost",
        }:
            raise SettingsError("GOD_PUBLIC_BASE_URL must use HTTPS outside localhost")
        redirect_uri = env.get("GOD_REDIRECT_URI", f"{public_base_url}/oauth/callback").strip()
        if discord_enabled and parsed_public.scheme != "https":
            raise SettingsError("Discord requires an HTTPS public origin")
        if redirect_uri != public_base_url + "/oauth/callback":
            raise SettingsError("GOD_REDIRECT_URI must end with /oauth/callback on the configured origin")
        parsed_uri = urlparse(redirect_uri)
        if parsed_uri.scheme not in {"https", "http"} or not parsed_uri.netloc:
            raise SettingsError("GOD_REDIRECT_URI must be an absolute HTTP(S) URL")
        if parsed_uri.scheme != "https" and parsed_uri.hostname not in {"127.0.0.1", "localhost"}:
            raise SettingsError("GOD_REDIRECT_URI must use HTTPS outside localhost")
        if (parsed_uri.scheme.lower(), parsed_uri.netloc.lower()) != (
            parsed_public.scheme.lower(),
            parsed_public.netloc.lower(),
        ):
            raise SettingsError("GOD_REDIRECT_URI must use the GOD public origin")

        game_servers_url = env.get(
            "GOD_GAME_SERVERS_URL",
            "",
        ).strip()
        if game_servers_url:
            parsed_game_servers = urlparse(game_servers_url)
            if (
                parsed_game_servers.scheme not in {"https", "http"}
                or not parsed_game_servers.netloc
                or parsed_game_servers.username is not None
                or parsed_game_servers.password is not None
                or parsed_game_servers.query
                or parsed_game_servers.fragment
            ):
                raise SettingsError("GOD_GAME_SERVERS_URL must be an absolute HTTP(S) URL")
            if parsed_game_servers.scheme != "https" and parsed_game_servers.hostname not in {
                "127.0.0.1",
                "localhost",
            }:
                raise SettingsError("GOD_GAME_SERVERS_URL must use HTTPS outside localhost")
        else:
            game_servers_url = None

        def optional_id(name: str) -> int | None:
            raw = env.get(name, "").strip()
            return _positive_int(raw, name) if raw else None

        roster_channel_id = optional_id("GOD_FAMILY_ROSTER_CHANNEL_ID")
        blacklist_channel_id = optional_id("GOD_FAMILY_BLACKLIST_CHANNEL_ID")
        majestic_log_channel_id = optional_id("GOD_MAJESTIC_LOG_CHANNEL_ID")
        majestic_presence_channel_id = optional_id("GOD_MAJESTIC_PRESENCE_CHANNEL_ID")
        capture_replays_channel_id = optional_id("GOD_CAPTURE_REPLAYS_CHANNEL_ID")
        marathon_channel_id = optional_id("GOD_MARATHON_CHANNEL_ID")
        capture_results_channel_id = optional_id("GOD_CAPTURE_RESULTS_CHANNEL_ID")
        capture_results_publish_from = None
        capture_results_start = env.get("GOD_CAPTURE_RESULTS_PUBLISH_FROM", "").strip()
        if capture_results_start:
            try:
                capture_results_publish_from = datetime.fromisoformat(capture_results_start)
            except ValueError as exc:
                raise SettingsError("GOD capture results start must be an ISO timestamp with timezone") from exc
            if capture_results_publish_from.utcoffset() is None:
                raise SettingsError("GOD capture results start must be an ISO timestamp with timezone")
        if majestic_presence_channel_id and majestic_presence_channel_id in (
            roster_channel_id, blacklist_channel_id, majestic_log_channel_id,
        ):
            raise SettingsError("GOD Majestic presence needs a separate channel")
        if capture_replays_channel_id and capture_replays_channel_id in (
            roster_channel_id, blacklist_channel_id, majestic_log_channel_id,
            majestic_presence_channel_id, optional_id("GOD_APPLICATIONS_CHANNEL_ID"),
            optional_id("GOD_COMMUNITY_LOG_CHANNEL_ID"), optional_id("GOD_AUDIT_CHANNEL_ID"),
        ):
            raise SettingsError("GOD capture replays need a separate channel")
        if capture_results_channel_id and capture_results_channel_id in (
            roster_channel_id, blacklist_channel_id, majestic_log_channel_id, majestic_presence_channel_id,
            capture_replays_channel_id, optional_id("GOD_GATHERING_ANNOUNCEMENT_CHANNEL_ID"),
            optional_id("GOD_APPLICATIONS_CHANNEL_ID"), optional_id("GOD_COMMUNITY_LOG_CHANNEL_ID"),
            optional_id("GOD_AUDIT_CHANNEL_ID"),
        ):
            raise SettingsError("GOD capture results need a separate channel")
        if marathon_channel_id and marathon_channel_id in (
            roster_channel_id, blacklist_channel_id, majestic_log_channel_id, majestic_presence_channel_id,
            capture_replays_channel_id, capture_results_channel_id, optional_id("GOD_GATHERING_ANNOUNCEMENT_CHANNEL_ID"),
            optional_id("GOD_APPLICATIONS_CHANNEL_ID"), optional_id("GOD_COMMUNITY_LOG_CHANNEL_ID"),
            optional_id("GOD_AUDIT_CHANNEL_ID"),
        ):
            raise SettingsError("GOD marathon needs a separate channel")
        family_role_id = _positive_int(env.get("GOD_FAMILY_ROLE_ID", str(DEFAULT_FAMILY_ROLE_ID)), "GOD_FAMILY_ROLE_ID")
        blacklist_reader_roles = _id_set(
            env.get("GOD_FAMILY_BLACKLIST_READER_ROLE_IDS", ""), "GOD_FAMILY_BLACKLIST_READER_ROLE_IDS",
        )
        if roster_channel_id and roster_channel_id == blacklist_channel_id:
            raise SettingsError("GOD family roster and blacklist need separate channels")
        if family_role_id in blacklist_reader_roles:
            raise SettingsError("GOD family blacklist cannot be shared with the family role")

        text_cooldown = int(env.get("GOD_TEXT_MESSAGE_COOLDOWN_SECONDS", "60"))
        text_window = int(env.get("GOD_TEXT_WINDOW_MINUTES", "15"))
        text_cap = int(env.get("GOD_TEXT_DAILY_CAP", "10"))
        voice_unit = int(env.get("GOD_VOICE_MINUTES_PER_POINT", "15"))
        voice_cap = int(env.get("GOD_VOICE_DAILY_CAP", "10"))
        if min(text_cooldown, text_window, text_cap, voice_unit, voice_cap) <= 0:
            raise SettingsError("activity timing and cap settings must be positive")

        recruiter_role_id = _positive_int(
            env.get("GOD_RECRUITER_ROLE_ID", str(DEFAULT_RECRUITER_ROLE_ID)), "GOD_RECRUITER_ROLE_ID"
        )
        senior_role_id = _positive_int(
            env.get("GOD_SENIOR_ROLE_ID", str(DEFAULT_SENIOR_ROLE_ID)), "GOD_SENIOR_ROLE_ID"
        )
        deputy_role_id = _positive_int(
            env.get("GOD_DEPUTY_ROLE_ID", str(DEFAULT_DEPUTY_ROLE_ID)), "GOD_DEPUTY_ROLE_ID"
        )
        leader_role_id = _positive_int(
            env.get("GOD_LEADER_ROLE_ID", str(DEFAULT_LEADER_ROLE_ID)), "GOD_LEADER_ROLE_ID"
        )
        superadmin_user_id = _positive_int(
            env.get("GOD_SUPERADMIN_USER_ID", str(DEFAULT_SUPERADMIN_USER_ID)), "GOD_SUPERADMIN_USER_ID"
        )
        guild_id = _positive_int(env.get("GOD_GUILD_ID", str(DEFAULT_GUILD_ID)), "GOD_GUILD_ID")
        public_applications_invite_code = env.get(
            "GOD_PUBLIC_APPLICATIONS_INVITE_CODE", "",
        ).strip()
        if public_applications_invite_code and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", public_applications_invite_code):
            raise SettingsError("GOD_PUBLIC_APPLICATIONS_INVITE_CODE must be a Discord invite code")
        tech_support_roles = _id_set(
            env.get("GOD_TECH_SUPPORT_AGENT_ROLE_IDS", ""), "GOD_TECH_SUPPORT_AGENT_ROLE_IDS",
        )
        if tech_support_roles & {guild_id, family_role_id, recruiter_role_id, senior_role_id, deputy_role_id, leader_role_id}:
            raise SettingsError("GOD support agent access requires a dedicated Discord role")

        departure_mode = env.get("GOD_MAJESTIC_DEPARTURE_MODE", "disabled").strip().lower()
        if departure_mode not in {"disabled", "audit", "active"}:
            raise SettingsError("GOD_MAJESTIC_DEPARTURE_MODE must be disabled, audit or active")
        if departure_mode != "disabled" and (not majestic_snapshot or majestic_collector_timezone != VERIFIED_COLLECTOR_TIMEZONE):
            raise SettingsError("GOD Majestic departure automation requires the verified family source and timezone")
        roster_roles_mode = env.get("GOD_MAJESTIC_ROSTER_ROLES_MODE", "disabled").strip().lower()
        if roster_roles_mode not in {"disabled", "audit", "active"}:
            raise SettingsError("GOD_MAJESTIC_ROSTER_ROLES_MODE must be disabled, audit or active")
        if roster_roles_mode != "disabled" and (not majestic_snapshot or majestic_collector_timezone != VERIFIED_COLLECTOR_TIMEZONE):
            raise SettingsError("GOD Majestic roster reconciliation requires the verified family source and timezone")
        extra_family_roles = _id_set(
            env.get("GOD_MAJESTIC_EXTRA_FAMILY_ROLE_IDS", ""), "GOD_MAJESTIC_EXTRA_FAMILY_ROLE_IDS",
        )
        capt_role_id = optional_id("GOD_CAPT_ROLE_ID")
        capt_voice_ids = env.get("GOD_CAPT_VOICE_CHANNEL_IDS", "").strip()
        capt_voice_channel_ids = tuple(
            _positive_int(value.strip(), "GOD_CAPT_VOICE_CHANNEL_IDS")
            for value in capt_voice_ids.split(",")
        ) if capt_voice_ids else ()
        if capt_role_id is not None or capt_voice_channel_ids:
            if capt_role_id is None or len(set(capt_voice_channel_ids)) != 2 or len(capt_voice_channel_ids) != 2:
                raise SettingsError("GOD capture access requires one role and two distinct voice channels")
            restricted_roles = extra_family_roles | tech_support_roles | {
                guild_id, family_role_id, recruiter_role_id, senior_role_id, deputy_role_id,
                leader_role_id, optional_id("GOD_GUEST_NICKNAME_ROLE_ID"),
            }
            if capt_role_id in restricted_roles:
                raise SettingsError("GOD capture access requires a dedicated Discord role")

        feedback_reward_role_id = optional_id("GOD_FEEDBACK_REWARD_ROLE_ID")
        protected_roles = extra_family_roles | tech_support_roles | {
            guild_id, family_role_id, recruiter_role_id, senior_role_id, deputy_role_id, leader_role_id,
            capt_role_id, optional_id("GOD_GUEST_NICKNAME_ROLE_ID"),
        }
        if optional_id("GOD_GUEST_NICKNAME_ROLE_ID") in {
            family_role_id, recruiter_role_id, senior_role_id, deputy_role_id, leader_role_id,
        }:
            raise SettingsError("GOD_GUEST_NICKNAME_ROLE_ID requires a dedicated Discord role")
        koller_role_id = optional_id("GOD_KOLLER_ROLE_ID")
        if koller_role_id is not None and (
            koller_role_id in protected_roles or koller_role_id == feedback_reward_role_id or koller_role_id >= 2**63
        ):
            raise SettingsError("GOD_KOLLER_ROLE_ID requires a dedicated Discord role")
        if feedback_reward_role_id is not None and (
            feedback_reward_role_id in protected_roles or feedback_reward_role_id >= 2**63
        ):
            raise SettingsError("GOD feedback rewards require a dedicated Discord role")

        tradehelper_history_token_file = env.get("GOD_TRADEHELPER_LICENSE_HISTORY_TOKEN_FILE", "").strip()
        tradehelper_pairing_token_file = env.get("GOD_TRADEHELPER_PAIRING_TOKEN_FILE", "").strip()
        tradehelper_management_token_file = env.get("GOD_TRADEHELPER_MANAGEMENT_TOKEN_FILE", "").strip()
        tradehelper_pilot_installer_path = env.get("GOD_TRADEHELPER_PILOT_INSTALLER_PATH", "").strip()
        tradehelper_member_installer_path = env.get("GOD_TRADEHELPER_MEMBER_INSTALLER_PATH", "").strip()
        return cls(
            database_path=Path(env.get("GOD_DB_PATH", "data/god_dynasty.sqlite3")),
            upload_root=Path(env.get("GOD_UPLOAD_ROOT", "data/uploads")),
            public_base_url=public_base_url,
            discord_enabled=discord_enabled,
            shadow_mode=_boolean(env.get("GOD_SHADOW_MODE", "true"), "GOD_SHADOW_MODE"),
            discord_token=token,
            discord_client_id=_positive_int(_required(env, "GOD_CLIENT_ID"), "GOD_CLIENT_ID") if discord_enabled else 1,
            discord_client_secret=client_secret,
            discord_redirect_uri=redirect_uri,
            session_secret=session_secret,
            pii_encryption_key=encryption_key,
            guild_id=guild_id,
            miki_marathon_secret=miki_marathon_secret or None,
            game_servers_url=game_servers_url,
            news_channel_id=_positive_int(
                env.get("GOD_NEWS_CHANNEL_ID", str(DEFAULT_NEWS_CHANNEL_ID)),
                "GOD_NEWS_CHANNEL_ID",
            ),
            applications_category_id=_positive_int(
                env.get(
                    "GOD_APPLICATIONS_CATEGORY_ID",
                    str(DEFAULT_APPLICATIONS_CATEGORY_ID),
                ),
                "GOD_APPLICATIONS_CATEGORY_ID",
            ),
            applications_channel_id=_positive_int(
                env.get(
                    "GOD_APPLICATIONS_CHANNEL_ID",
                    str(DEFAULT_APPLICATIONS_CHANNEL_ID),
                ),
                "GOD_APPLICATIONS_CHANNEL_ID",
            ),
            public_applications_invite_code=public_applications_invite_code or None,
            public_applications_channel_id=optional_id("GOD_PUBLIC_APPLICATIONS_CHANNEL_ID"),
            application_log_channel_id=optional_id("GOD_APPLICATION_LOG_CHANNEL_ID"),
            community_log_channel_id=optional_id("GOD_COMMUNITY_LOG_CHANNEL_ID"),
            support_notice_channel_id=optional_id("GOD_SUPPORT_NOTICE_CHANNEL_ID"),
            feedback_reward_role_id=feedback_reward_role_id,
            welcome_channel_id=optional_id("GOD_WELCOME_CHANNEL_ID"),
            birthday_channel_id=optional_id("GOD_BIRTHDAY_CHANNEL_ID"),
            family_roster_channel_id=roster_channel_id,
            gathering_announcement_channel_id=optional_id("GOD_GATHERING_ANNOUNCEMENT_CHANNEL_ID"),
            gathering_high_role_id=optional_id("GOD_GATHERING_HIGH_ROLE_ID"),
            family_blacklist_channel_id=blacklist_channel_id,
            family_blacklist_reader_role_ids=blacklist_reader_roles,
            majestic_family_snapshot_path=Path(majestic_snapshot) if majestic_snapshot else None,
            majestic_family_log_channel_id=majestic_log_channel_id,
            majestic_presence_channel_id=majestic_presence_channel_id,
            capt_role_id=capt_role_id,
            capt_voice_channel_ids=capt_voice_channel_ids,
            capture_replays_channel_id=capture_replays_channel_id,
            marathon_channel_id=marathon_channel_id,
            capture_results_channel_id=capture_results_channel_id,
            capture_results_publish_from=capture_results_publish_from,
            majestic_captures_api_key=env.get("GOD_MAJESTIC_CAPTURES_API_KEY", "").strip() or None,
            majestic_collector_timezone=majestic_collector_timezone or None,
            majestic_departure_mode=departure_mode,
            majestic_roster_roles_mode=roster_roles_mode,
            majestic_extra_family_role_ids=extra_family_roles,
            majestic_recovery_owner_id=int(recovery_owner) if recovery_owner else None,
            majestic_recovery_status_path=Path(recovery_status) if recovery_status else None,
            report_presence_enabled=_boolean(env.get("GOD_REPORT_PRESENCE_ENABLED", "false"), "GOD_REPORT_PRESENCE_ENABLED"),
            assistant_channel_id=optional_id("GOD_ASSISTANT_CHANNEL_ID"),
            assistant_mention_channel_ids=_id_set(env.get("GOD_ASSISTANT_MENTION_CHANNEL_IDS", ""),
                                                   "GOD_ASSISTANT_MENTION_CHANNEL_IDS"),
            assistant_corpus_path=Path(assistant_corpus) if assistant_corpus else None,
            assistant_model_url=env.get("GOD_ASSISTANT_MODEL_URL", "").strip() or None,
            assistant_model_name=env.get("GOD_ASSISTANT_MODEL_NAME", "").strip() or None,
            operations_channel_id=optional_id("GOD_OPERATIONS_CHANNEL_ID"),
            moderation_channel_ids=_id_set(env.get("GOD_MODERATION_CHANNEL_IDS", ""), "GOD_MODERATION_CHANNEL_IDS"),
            moderation_all_channels=_boolean(env.get("GOD_MODERATION_ALL_CHANNELS", "false"),
                                              "GOD_MODERATION_ALL_CHANNELS"),
            moderation_rule_ids=_id_set(env.get("GOD_MODERATION_RULE_IDS", ""), "GOD_MODERATION_RULE_IDS"),
            moderation_warn_on_text=_boolean(env.get("GOD_MODERATION_WARN_ON_TEXT", "false"),
                                             "GOD_MODERATION_WARN_ON_TEXT"),
            audit_channel_id=_positive_int(
                env.get("GOD_AUDIT_CHANNEL_ID", str(DEFAULT_AUDIT_CHANNEL_ID)),
                "GOD_AUDIT_CHANNEL_ID",
            ),
            member_role_id=family_role_id,
            guest_nickname_role_id=optional_id("GOD_GUEST_NICKNAME_ROLE_ID"),
            recruiter_role_id=recruiter_role_id,
            senior_role_id=senior_role_id,
            deputy_role_id=deputy_role_id,
            leader_role_id=leader_role_id,
            superadmin_user_id=superadmin_user_id,
            staff_role_ids=frozenset(
                {recruiter_role_id, senior_role_id, deputy_role_id, leader_role_id}
            ),
            tech_support_agent_role_ids=tech_support_roles,
            tradehelper_license_history_url=env.get("GOD_TRADEHELPER_LICENSE_HISTORY_URL", "").strip() or None,
            tradehelper_license_history_token_file=Path(tradehelper_history_token_file) if tradehelper_history_token_file else None,
            tradehelper_pairing_token_file=Path(tradehelper_pairing_token_file) if tradehelper_pairing_token_file else None,
            tradehelper_management_token_file=Path(tradehelper_management_token_file) if tradehelper_management_token_file else None,
            tradehelper_pilot_installer_path=Path(tradehelper_pilot_installer_path) if tradehelper_pilot_installer_path else None,
            tradehelper_pilot_installer_sha256=env.get("GOD_TRADEHELPER_PILOT_INSTALLER_SHA256", "").strip().lower() or None,
            tradehelper_member_installer_path=Path(tradehelper_member_installer_path) if tradehelper_member_installer_path else None,
            tradehelper_member_installer_sha256=env.get("GOD_TRADEHELPER_MEMBER_INSTALLER_SHA256", "").strip().lower() or None,
            superadmin_user_ids=frozenset({superadmin_user_id}),
            afk_channel_id=optional_id("GOD_AFK_CHANNEL_ID"),
            waiting_channel_ids=_id_set(env.get("GOD_WAITING_CHANNEL_IDS", ""), "GOD_WAITING_CHANNEL_IDS"),
            interview_channel_ids=_id_set(
                env.get("GOD_INTERVIEW_CHANNEL_IDS", ""), "GOD_INTERVIEW_CHANNEL_IDS"
            ),
            interview_category_ids=_id_set(
                env.get("GOD_INTERVIEW_CATEGORY_IDS", ""), "GOD_INTERVIEW_CATEGORY_IDS"
            ),
            text_activity_channel_ids=_id_set(
                env.get("GOD_TEXT_ACTIVITY_CHANNEL_IDS", ""), "GOD_TEXT_ACTIVITY_CHANNEL_IDS"
            ),
            voice_activity_channel_ids=_id_set(
                env.get("GOD_VOICE_ACTIVITY_CHANNEL_IDS", ""), "GOD_VOICE_ACTIVITY_CHANNEL_IDS"
            ),
            timezone=env.get("GOD_TIMEZONE", "Europe/Moscow").strip() or "Europe/Moscow",
            text_message_cooldown_seconds=text_cooldown,
            text_window_minutes=text_window,
            text_daily_cap=text_cap,
            voice_minutes_per_point=voice_unit,
            voice_daily_cap=voice_cap,
        )

    def __repr__(self) -> str:
        return (
            "Settings("
            f"database_path={self.database_path!r}, upload_root={self.upload_root!r}, "
            f"public_base_url={self.public_base_url!r}, discord_enabled={self.discord_enabled!r}, "
            f"shadow_mode={self.shadow_mode!r}, discord_token=<redacted>, "
            f"discord_client_id={self.discord_client_id!r}, discord_client_secret=<redacted>, "
            f"discord_redirect_uri={self.discord_redirect_uri!r}, session_secret=<redacted>, "
            f"pii_encryption_key=<redacted>, guild_id={self.guild_id!r}, "
            f"member_role_id={self.member_role_id!r}, staff_role_ids={self.staff_role_ids!r})"
        )

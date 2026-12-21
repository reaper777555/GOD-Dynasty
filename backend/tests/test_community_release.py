"""Offline release checks. No Discord server, browser or real credentials required."""
from __future__ import annotations

import asyncio
import secrets
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from god_dynasty import audit_integrity_watchdog as audit
from god_dynasty import majestic_history_runtime as history
from god_dynasty import web as site
from god_dynasty.config import Settings, SettingsError
from god_dynasty.leave_history import interpret


def local_env() -> dict[str, str]:
    return {
        "GOD_PUBLIC_BASE_URL": "http://127.0.0.1:8787",
        "GOD_PII_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
        "GOD_SESSION_SECRET": secrets.token_urlsafe(40),
        "GOD_DISCORD_ENABLED": "0",
        "GOD_SHADOW_MODE": "1",
    }


def discord_env() -> dict[str, str]:
    keys = "CLIENT_ID GUILD_ID FAMILY_ROLE_ID RECRUITER_ROLE_ID SENIOR_ROLE_ID DEPUTY_ROLE_ID LEADER_ROLE_ID"
    keys += " SUPERADMIN_USER_ID NEWS_CHANNEL_ID APPLICATIONS_CATEGORY_ID APPLICATIONS_CHANNEL_ID AUDIT_CHANNEL_ID"
    return {
        **local_env(),
        **{"GOD_" + name: str(10**17 + n) for n, name in enumerate(keys.split())},
        "GOD_PUBLIC_BASE_URL": "https://community.example",
        "GOD_DISCORD_ENABLED": "1",
        "GOD_DISCORD_TOKEN": secrets.token_urlsafe(40),
        "GOD_CLIENT_SECRET": secrets.token_urlsafe(32),
    }


def test_configuration_is_local_by_default():
    cfg = Settings.from_env({**local_env(), "GOD_DISCORD_TOKEN": secrets.token_urlsafe(40)})
    assert not cfg.discord_enabled and cfg.shadow_mode
    assert cfg.discord_token is None and not cfg.game_servers_url and not cfg.public_applications_invite_code
    assert not cfg.majestic_captures_api_key and cfg.majestic_family_snapshot_path is None
    with pytest.raises(SettingsError):
        Settings.from_env({**local_env(), "GOD_SHADOW_MODE": "0"})


def test_separate_roles_and_origin():
    env = discord_env()
    configured = Settings.from_env(env)
    assert configured.guild_id == int(env["GOD_GUILD_ID"])
    assert configured.discord_redirect_uri == "https://community.example/oauth/callback"
    for key in ("GOD_GUILD_ID", "GOD_CLIENT_ID", "GOD_SUPERADMIN_USER_ID", "GOD_LEADER_ROLE_ID"):
        with pytest.raises(SettingsError):
            Settings.from_env({**env, key: ""})
    for key, value in (
        ("GOD_REDIRECT_URI", "https://community.example/elsewhere"),
        ("GOD_LEADER_ROLE_ID", env["GOD_FAMILY_ROLE_ID"]),
        ("GOD_KOLLER_ROLE_ID", env["GOD_DEPUTY_ROLE_ID"]),
        ("GOD_GUEST_NICKNAME_ROLE_ID", env["GOD_RECRUITER_ROLE_ID"]),
        ("GOD_KOLLER_ROLE_ID", str(2**63)),
        ("GOD_MAJESTIC_EXTRA_FAMILY_ROLE_IDS", "+" + env["GOD_GUILD_ID"]),
        ("GOD_TECH_SUPPORT_AGENT_ROLE_IDS", "0" + env["GOD_GUILD_ID"]),
        ("GOD_MAJESTIC_EXTRA_FAMILY_ROLE_IDS", env["GOD_GUILD_ID"]),
    ):
        with pytest.raises(SettingsError):
            Settings.from_env({**env, key: value})
    guest = str(10**17 + 100)
    for conflict in ("GOD_TECH_SUPPORT_AGENT_ROLE_IDS", "GOD_FAMILY_BLACKLIST_READER_ROLE_IDS", "GOD_FEEDBACK_REWARD_ROLE_ID"):
        with pytest.raises(SettingsError):
            Settings.from_env({**env, "GOD_GUEST_NICKNAME_ROLE_ID": guest, conflict: guest})
    assert Settings.from_env({**env, "GOD_GUEST_NICKNAME_ROLE_ID": guest}).guest_nickname_role_id == int(guest)


def test_notifier_passes_only_configured_settings(monkeypatch, tmp_path):
    class ExecObserved(Exception):
        pass

    def fake_exec(program, arguments, env):
        assert arguments[-1].endswith("audit_integrity_watchdog.py")
        assert env["GOD_STATE_ROOT"] == str(tmp_path)
        assert env["GOD_AUDIT_UNIT"] == "test-audit.service"
        assert not set(env) - set(audit._OWNER_ENVIRONMENT)
        assert "GOD_PII_ENCRYPTION_KEY" not in env
        raise ExecObserved()

    monkeypatch.setenv("GOD_AUDIT_UNIT", "test-audit.service")
    monkeypatch.setenv("GOD_STATE_ROOT", str(tmp_path))
    monkeypatch.setenv("GOD_PII_ENCRYPTION_KEY", secrets.token_urlsafe(32))
    monkeypatch.setattr(audit.os, "execve", fake_exec)
    with pytest.raises(ExecObserved):
        audit.main(["--service"])


def test_child_worker_has_its_own_paths(monkeypatch, tmp_path):
    settings = history.HistoryRuntime(
        tmp_path / "god_dynasty.sqlite3", tmp_path / "majestic-family/current.json", None,
        Fernet.generate_key().decode("ascii"),
    )
    monkeypatch.setattr(history, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(history, "_DATABASE", settings.database_path)
    monkeypatch.setattr(history, "_SNAPSHOT", settings.majestic_family_snapshot_path)
    child = settings.worker_environment()
    assert child["GOD_STATE_ROOT"] == str(tmp_path)
    assert history.HistoryRuntime.from_values(child) == settings
    assert "GOD_DISCORD_TOKEN" not in child


def test_unreviewed_history_is_not_an_approved_leave():
    assert interpret("1", "", 0) is None
    proposal = interpret("2", "Отойду", 0)
    assert proposal and proposal["uncertain"] and proposal["end"] is None


async def test_empty_site_static_routes_and_disabled_login(monkeypatch, tmp_path: Path):
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in ("index", "guides", "capture-map", "animations", "tradehelper", "operations"):
        (dist / f"{name}.html").write_text(name, encoding="utf-8")
    (dist / ".env").write_text("private", encoding="utf-8")
    config = Settings.from_env({
        **local_env(), "GOD_DB_PATH": str(tmp_path / "db.sqlite3"), "GOD_UPLOAD_ROOT": str(tmp_path / "uploads"),
        "GOD_DISCORD_TOKEN": secrets.token_urlsafe(36),
    })
    monkeypatch.setenv("GOD_WEB_PUSH_ENABLED", "0")
    monkeypatch.setenv("GOD_NEWS_SYNC_ENABLED", "0")
    calls = AsyncMock(side_effect=AssertionError("Discord must stay offline"))
    monkeypatch.setattr(site.DiscordClient, "roles_for", calls)
    app = await site.create_app(settings=config, frontend_dist=dist)
    async with TestClient(TestServer(app)) as client:
        features = await client.get("/api/public/features")
        assert await features.json() == {"ok": True, "discord": False, "servers": False, "market": False}
        assert features.headers["Cache-Control"] == "no-store"
        # Navigate quickly across separate entry points without waiting for heartbeats.
        for _ in range(8):
            response = await client.get("/api/live/events")
            try:
                assert response.status == 200
                assert b"event: ready" in await asyncio.wait_for(response.content.readuntil(b"\n\n"), 2)
            finally:
                response.close()
            await asyncio.sleep(.025)
        for name in ("guides", "capture-map", "animations"):
            for path in (f"/{name}", f"/{name}.html"):
                response = await client.get(path)
                assert response.status == 200 and await response.text() == name
                assert "blob:" in response.headers["Content-Security-Policy"]
        for path, code in {
            "/healthz": 200, "/readyz": 200, "/join": 200, "/.env": 404, "/assets/missing.js": 404,
            "/api/me": 401, "/api/me/leave": 401, "/api/staff/leave": 401, "/oauth/start": 503,
        }.items():
            response = await client.get(path, cookies={site.SESSION_COOKIE: "expired"}, allow_redirects=False)
            assert response.status == code, path
            await response.read()
    calls.assert_not_awaited()

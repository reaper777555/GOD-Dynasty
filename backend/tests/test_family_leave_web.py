"""Use the real session middleware on loopback, without startup workers or live Discord."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from god_dynasty import web as core
from god_dynasty.db import Database
from god_dynasty.family_leave_web import add_routes
from god_dynasty.web_repository import WebRepository


ME = "/api/me/leave"
STAFF = "/api/staff/leave"
USER, OTHER, LEADER, DEPUTY, RESERVE, EXTRA = (str((10**17 + 1000) + i) for i in range(6))


@pytest.fixture
async def api(tmp_path):
    db = Database(tmp_path / "family_leave_web.sqlite3")
    await db.initialize()
    now = int(time.time())
    await db.execute(
        """INSERT INTO member_identities(guild_id,user_id,static_id,display_name,proof,revision,changed_at)
           VALUES (1,?,'4812','Тест','accepted',1,?)""", (int(USER), now),
    )
    settings = SimpleNamespace(
        discord_enabled=True, guild_id=1, public_base_url="https://god.test", timezone="Europe/Moscow", shadow_mode=False,
        pii_encryption_key=Fernet.generate_key(), member_role_id=2, leader_role_id=3, deputy_role_id=4,
        superadmin_user_id=int(RESERVE), superadmin_user_ids=frozenset({int(RESERVE), int(EXTRA)}),
        senior_role_id=5, recruiter_role_id=6, tech_support_agent_role_ids=frozenset({7}),
        economy_admin_role_ids=frozenset({3, 4}),
    )
    roles = {USER: {2}, OTHER: {2}, LEADER: {3}, DEPUTY: {4}, RESERVE: set(), EXTRA: {5, 6, 7}}
    resolver = SimpleNamespace(
        roles_for=AsyncMock(side_effect=lambda uid: frozenset(roles[uid])),
        active_member_roles=AsyncMock(side_effect=lambda uid: frozenset(roles[uid])),
    )
    repo = WebRepository(db, Fernet.generate_key().decode("ascii"))
    app = web.Application(middlewares=[core.error_middleware, core.session_middleware])
    app["god_context"] = SimpleNamespace(database=db, repository=repo, settings=settings, discord=resolver)
    add_routes(app.router)
    headers = {}
    for uid, initial in roles.items():
        token, session = await repo.create_session(user_id=uid, display_name="Тест", avatar_url="", role_ids=initial)
        headers[uid] = {
            "Cookie": f"{core.SESSION_COOKIE}={token}", "Origin": settings.public_base_url,
            "X-CSRF-Token": session.csrf_token,
        }
    payload = {"starts_at": now + 60, "ends_at": None, "availability": "limited", "reason": "Приватно"}
    async with TestClient(TestServer(app, host="127.0.0.1")) as client:
        yield SimpleNamespace(
            client=client, headers=headers, roles=roles, settings=settings, db=db, resolver=resolver, payload=payload,
        )


async def response(request, status=200):
    async with request as result:
        body = await result.json()
        assert result.status == status, body
        assert "no-store" in result.headers["Cache-Control"]
        assert body["ok"] is (status < 400)
        if status >= 400:
            assert body["error"]
        return body


async def test_access_uses_exact_review_roles_and_current_membership(api):
    client, headers = api.client, api.headers
    await response(client.get(ME), 401)
    for uid in (USER, EXTRA):
        await response(client.get(STAFF, headers=headers[uid]), 403)
    for uid in (LEADER, DEPUTY, RESERVE):
        await response(client.get(ME, headers=headers[uid]), 403)
        result = await response(client.get(STAFF, headers=headers[uid]))
        assert result == {"ok": True, "items": [], "user_id": uid, "can_review": True}
    api.roles[LEADER] = {2, 5}
    await response(client.get(STAFF, headers=headers[LEADER]), 403)
    assert not (await response(client.get(ME, headers=headers[LEADER])))["can_review"]
    api.roles[LEADER] = {2, 3}
    assert (await response(client.get(ME, headers=headers[LEADER])))["can_review"]
    api.roles[USER] = set()
    await response(client.post(ME, headers=headers[USER], json=api.payload), 403)


async def test_adjustment_warning_and_review_projection(api):
    from god_dynasty.family_leave import review_queue

    client, headers = api.client, api.headers
    url = "/api/staff/adjustments/leave/" + USER
    await response(client.get(url), 401)
    for who in [USER, OTHER, EXTRA]:
        await response(client.get(url, headers=headers[who]), 403)
    data = {**api.payload, "starts_at": int(time.time()) - 1}
    row = (await response(client.post(ME, headers=headers[USER], json=data)))["item"]
    assert row["dm_status"] is None
    assert await api.db.fetchval(
        "SELECT request_id FROM family_leave_review_notifications WHERE recipient_id=0",
    ) == row["id"]
    assert (await response(client.get(url, headers=headers[LEADER])))["leave"] is None
    async with api.db.read_transaction() as conn:
        now = int(time.time())
        pending, count = await review_queue(conn, 1, int(LEADER), now, 5)
        assert count == len(pending) == 1
        assert pending[0]["href"] == "/dashboard/leave?tab=review&request=" + row["id"]
        assert data["reason"] not in str(pending)
        assert await review_queue(conn, 1, int(USER), now, 5) == ([], 0)
    await response(client.post(STAFF + "/" + row["id"] + "/decision", headers=headers[DEPUTY],
                               json={"revision": 1, "approve": True, "comment": "private decision"}))
    for who in [LEADER, DEPUTY, RESERVE]:
        assert await response(client.get(url, headers=headers[who])) == {
            "ok": True, "leave": {"kind": "leave", "starts_at": data["starts_at"], "ends_at": None},
        }
    await response(client.post(ME + "/" + row["id"] + "/finish", headers=headers[USER], json={"revision": 2}))
    assert (await response(client.get(url, headers=headers[LEADER])))["leave"] is None


async def test_calendar_projection_queue_and_live_approval(api):
    client, headers = api.client, api.headers
    row = (await response(client.post(ME, headers=headers[USER], json=api.payload)))["item"]
    key = row["id"]
    decision = f"{STAFF}/{key}/decision"
    # A forwarded review link is not a bearer grant for the private API.
    linked = f"{STAFF}?tab=review&request={key}"
    await response(client.get(linked), 401)
    await response(client.get(linked, headers=headers[OTHER]), 403)
    assert (await response(client.get(linked, headers=headers[LEADER])))["items"] == [row]
    payload = {"revision": 1, "approve": True, "comment": "Только для автора"}
    own = await response(client.get(ME, headers=headers[USER]))
    assert own["mine"] == [row] and not own["items"]
    other = await response(client.get(ME, headers=headers[OTHER]))
    assert not other["mine"] and not other["items"]
    past = "?since=1&until=2"
    assert (await response(client.get(STAFF + past, headers=headers[DEPUTY])))["items"] == [row]
    assert not (await response(client.get(ME + past, headers=headers[USER])))["mine"]
    await response(client.post(decision, headers=headers[EXTRA], json=payload), 403)
    api.roles[USER] = {2, 3}
    await response(client.post(decision, headers=headers[USER], json=payload), 403)
    api.roles[USER] = set()
    await response(client.post(decision, headers=headers[LEADER], json=payload), 409)
    api.resolver.active_member_roles.assert_awaited_once_with(USER)
    api.roles[USER] = {2}
    updated = (await response(client.post(decision, headers=headers[DEPUTY], json=payload)))["item"]
    assert updated["status"] == "approved" and updated["comment"] == payload["comment"]
    await response(client.post(decision, headers=headers[DEPUTY], json=payload), 409)
    assert not (await response(client.get(STAFF + past, headers=headers[LEADER])))["items"]
    visible, = (await response(client.get(ME, headers=headers[OTHER])))["items"]
    assert set(visible) == {"name", "kind", "status", "availability", "starts_at", "ends_at", "ended_at"}
    close = f"{ME}/{key}/finish"
    await response(client.post(close, headers=headers[OTHER], json={"revision": 2}), 403)
    finished = (await response(client.post(close, headers=headers[USER], json={"revision": 2})))["item"]
    assert finished["status"] == "cancelled"
    assert not (await response(client.get(ME, headers=headers[OTHER])))["items"]


async def test_csrf_shadow_mode_and_input_validation(api):
    client, auth = api.client, api.headers[USER]
    for field, value in (("Origin", "https://elsewhere.test"), ("X-CSRF-Token", "")):
        await response(client.post(ME, headers={**auth, field: value}, json=api.payload), 403)
    api.settings.shadow_mode = True
    await response(client.post(ME, headers=auth, json=api.payload), 409)
    api.settings.shadow_mode = False
    for params in ("since=bad", "until=1&since=2", "since=1&since=2"):
        await response(client.get(f"{ME}?{params}", headers=auth), 400)
    for invalid in ({"user_id": OTHER}, {"starts_at": False}, {"reason": ""}, {"availability": "unknown"}):
        await response(client.post(ME, headers=auth, json={**api.payload, **invalid}), 400)
    assert not await api.db.fetchall("SELECT * FROM family_leave_requests")
    now = int(time.time())
    data = {"starts_at": now, "ends_at": now + 900, "kind": "afk", "availability": "away"}
    afk = (await response(client.post(ME, headers=auth, json=data)))["item"]
    assert afk["status"] == "approved"
    await response(client.post(ME, headers=auth, json=data), 409)
    await response(client.post(f"{ME}/{afk['id']}/finish", headers={**auth, "X-CSRF-Token": ""},
                               json={"revision": 1}), 403)


async def test_discord_failure_does_not_approve_and_denial_does_not_require_fq(api):
    client = api.client
    row = (await response(client.post(ME, headers=api.headers[USER], json=api.payload)))["item"]
    decision = f"{STAFF}/{row['id']}/decision"
    auth = api.headers[LEADER]
    data = {"revision": 1, "approve": True}
    await response(client.post(decision, headers={**auth, "X-CSRF-Token": ""}, json=data), 403)
    await response(client.post(decision, headers=auth, json={**data, "approve": 1}), 400)
    api.resolver.active_member_roles.side_effect = core.DiscordUnavailable("test")
    await response(client.post(decision, headers=auth, json=data), 503)
    assert not await api.db.fetchall("SELECT * FROM family_leave_notifications")
    item = (await response(client.post(decision, headers=auth, json={**data, "approve": False})))["item"]
    assert item["status"] == "declined" and item["dm_status"] == "pending"


@pytest.mark.parametrize("actor,kind,end", [(LEADER, "leave", 600), (DEPUTY, "afk", 900), (RESERVE, "leave", None)])
async def test_staff_finish_is_private_and_keeps_the_approval(api, actor, kind, end):
    now = int(time.time())
    payload = {**api.payload, "kind": kind, "starts_at": now, "ends_at": now + end if end else None}
    client, headers = api.client, api.headers
    row = (await response(client.post(ME, headers=headers[USER], json=payload)))["item"]
    path = f"{STAFF}/{row['id']}"
    if kind == "leave":
        row = (await response(client.post(path + "/decision", headers=headers[LEADER], json={
            "revision": 1, "approve": True, "comment": "Сохранить решение",
        })))["item"]
    api.resolver.active_member_roles.reset_mock()
    api.roles[USER] = set()  # A departed player can still have an active absence.
    final = (await response(client.post(path + "/finish", headers=headers[actor], json={
        "revision": row["revision"],
    })))["item"]
    api.resolver.active_member_roles.assert_not_awaited()
    assert final["status"] == "finished" and final["closed_by"] == actor
    assert final["closed_at"] == final["ended_at"] >= now
    assert final["ends_at"] == row["ends_at"] and final["revision"] == row["revision"] + 1
    assert final["comment"] == row["comment"] and final["reason"] == row["reason"]
    assert final["dm_status"] == "pending"
    api.roles[USER] = {2}
    assert (await response(client.get(ME, headers=headers[USER])))["mine"] == [final]
    assert (await response(client.get(STAFF, headers=headers[DEPUTY])))["items"] == [final]
    visible, = (await response(client.get(ME, headers=headers[OTHER])))["items"]
    assert set(visible) == {"name", "kind", "status", "availability", "starts_at", "ends_at", "ended_at"}
    assert visible["status"] == "finished" and visible["ended_at"] == final["closed_at"]
    await response(client.post(path + "/finish", headers=headers[actor], json={"revision": row["revision"]}), 409)


async def test_staff_finish_checks_current_authority_csrf_and_revision(api):
    client, headers = api.client, api.headers
    now = int(time.time())
    data = {"kind": "afk", "starts_at": now, "ends_at": now + 600, "availability": "away"}
    row = (await response(client.post(ME, headers=headers[USER], json=data)))["item"]
    path = f"{STAFF}/{row['id']}/finish"
    auth, payload = headers[LEADER], {"revision": 1}
    await response(client.post(path, json=payload), 401)
    for who in (OTHER, EXTRA):
        await response(client.post(path, headers=headers[who], json=payload), 403)
    for field in ("Origin", "X-CSRF-Token"):
        await response(client.post(path, headers={**auth, field: "wrong"}, json=payload), 403)
    for invalid in ({}, {"revision": True}, {"revision": 0}, {"revision": 1, "comment": "текст"}):
        await response(client.post(path, headers=auth, json=invalid), 400)
    await response(client.post(path, headers=auth, json={"revision": 2}), 409)
    api.roles[USER] = {2, 4}
    await response(client.post(path, headers=headers[USER], json=payload), 403)
    api.settings.shadow_mode = True
    await response(client.post(path, headers=auth, json=payload), 409)
    api.settings.shadow_mode = False
    api.roles[LEADER] = {2, 5}
    await response(client.post(path, headers=auth, json=payload), 403)
    api.resolver.roles_for.side_effect = core.DiscordUnavailable("test")
    await response(client.post(path, headers=auth, json=payload), 503)
    assert await api.db.fetchval("SELECT status FROM family_leave_requests") == "approved"
    assert await api.db.fetchval("SELECT count(*) FROM family_leave_history") == 1
    assert await api.db.fetchval("SELECT count(*) FROM family_leave_notifications") == 0

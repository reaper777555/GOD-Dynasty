"""Owner-only web access to the isolated Majestic login display."""

from __future__ import annotations

from .community_settings import STATE_ROOT

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from html import escape
from pathlib import Path, PurePosixPath
from time import monotonic, time
from urllib.parse import urlencode, urlsplit

from aiohttp import WSMsgType, web

from .majestic_family import read_current_snapshot
from .majestic_watchdog import State
from .majestic_watchdog import _STATE_DIRECTORY as _WATCHDOG_DIRECTORY
from .majestic_watchdog import _load as _load_watchdog
from .majestic_watchdog import _recovery_status as _watchdog_repair_status
from .web_repository import WebSession


PAGE = "/staff/majestic-recovery"
SOCKET = f"{PAGE}/socket"
TICKET_COOKIE = "__Secure-god-majestic-recovery"
TICKET_SECONDS = 45
SESSION_SECONDS = 12 * 60
RECHECK_SECONDS = 15
CONNECT_SECONDS = 5
_ASSETS = STATE_ROOT / "majestic/viewer/assets"
_BROKER = str(STATE_ROOT / "majestic/recovery.sock")
_PRIVATE = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Vary": "Cookie",
}


@dataclass(frozen=True, slots=True)
class Ticket:
    session: bytes
    value: bytes
    expires: float


@dataclass(frozen=True, slots=True)
class _CaptureState:
    status: str
    observed_at: str | None
    login_required: bool
    outage_after: int | None


def _digest(value: str) -> bytes:
    return sha256(value.encode("utf-8")).digest()


def _read_repair_status(path: Path, outage_after: int) -> str:
    return _watchdog_repair_status(path, outage_after, int(time())) or "unknown"


def _watchdog_state() -> State | None:
    try:
        return _load_watchdog(_WATCHDOG_DIRECTORY / "state.json")
    except (OSError, UnicodeError, ValueError, RecursionError):
        return None


def _active_login_challenge(state: State | None) -> bool:
    incident = state.incident if state is not None else None
    return bool(incident and not incident.recovered_at and incident.login_required)


async def source_requires_login(*, status: str, status_path: Path | None) -> bool:
    return (
        status != "ready" and status_path is not None
        and _active_login_challenge(await asyncio.to_thread(_watchdog_state))
    )


async def _to_broker(ws: web.WebSocketResponse, writer: asyncio.StreamWriter) -> None:
    async for message in ws:
        if message.type != WSMsgType.BINARY:
            await ws.close(code=1003)
            return
        writer.write(message.data)
        await writer.drain()


async def _to_browser(reader: asyncio.StreamReader, ws: web.WebSocketResponse) -> None:
    while chunk := await reader.read(64 * 1024):
        await ws.send_bytes(chunk)


class MajesticRecoveryWeb:
    def __init__(
        self,
        *,
        origin: str,
        snapshot: Path,
        status_path: Path | None,
        owner_session: Callable[[web.Request], WebSession],
        require_owner: Callable[[web.Request], Awaitable[WebSession]],
        raw_session: Callable[[web.Request], str],
        require_csrf: Callable[[web.Request, WebSession], Awaitable[WebSession]],
    ) -> None:
        self.origin = origin
        self.authority = urlsplit(origin).netloc
        self.snapshot = snapshot
        self.status_path = status_path
        self.owner_session = owner_session
        self.require_owner = require_owner
        self.raw_session = raw_session
        self.require_csrf = require_csrf
        self.ticket: Ticket | None = None
        self.active: web.WebSocketResponse | None = None
        self.outage_after: int | None = None

    def _request_scope(self, request: web.Request, *, origin: bool = False) -> None:
        if (
            request.query_string
            or request.remote not in {"127.0.0.1", "::1"}
            or request.headers.getall("Host", []) != [self.authority]
            or (origin and request.headers.getall("Origin", []) != [self.origin])
        ):
            raise web.HTTPForbidden(headers=_PRIVATE)

    def _waiting(self) -> bool:
        return self.ticket is not None and self.ticket.expires > monotonic()

    async def _capture(self) -> _CaptureState:
        row = await asyncio.to_thread(read_current_snapshot, self.snapshot)
        status = row["status"]
        observed_at = row.get("observed_at")
        observed = int(datetime.fromisoformat(observed_at).timestamp()) if observed_at is not None else None
        state = await asyncio.to_thread(_watchdog_state) if self.status_path is not None else None
        incident = state.incident if state is not None else None
        if state is not None:
            self.outage_after = max(
                self.outage_after or 0,
                state.last_outage_after,
                (incident.outage_after or 0) if incident else 0,
                (observed or 0) if status == "stale" else 0,
            ) or None
        outage_after = self.outage_after if state is not None else None
        if observed is not None and outage_after is not None and status == "ready" and outage_after >= observed:
            outage_after = None
        login_required = status != "ready" and _active_login_challenge(state)
        return _CaptureState(status, observed_at, login_required, outage_after)

    async def page(self, request: web.Request) -> web.Response:
        self._request_scope(request)
        try:
            session = await self.require_owner(request)
        except web.HTTPUnauthorized:
            return web.Response(status=302, headers={
                **_PRIVATE, "Location": "/oauth/start?" + urlencode({"return_to": PAGE}),
            })
        return web.Response(
            text=_PAGE.replace("__CSRF__", escape(session.csrf_token, quote=True)),
            content_type="text/html",
            headers={
                **_PRIVATE,
                "Content-Security-Policy": (
                    "default-src 'none'; script-src 'self'; style-src 'self'; "
                    f"connect-src 'self' wss://{self.authority}; img-src 'self' data:; "
                    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
                ),
            },
        )

    async def asset(self, request: web.Request) -> web.StreamResponse:
        self._request_scope(request)
        self.owner_session(request)
        name = request.match_info["asset"]
        if name == "console.js":
            return web.Response(text=_SCRIPT, content_type="text/javascript", headers=_PRIVATE)
        if name == "console.css":
            return web.Response(text=_STYLE, content_type="text/css", headers=_PRIVATE)
        asset = PurePosixPath(name)
        if (
            len(asset.parts) < 2 or asset.parts[0] not in {"core", "vendor"}
            or ".." in asset.parts or asset.suffix != ".js" or "\\" in name
        ):
            raise web.HTTPNotFound(headers=_PRIVATE)
        root = _ASSETS.resolve()
        try:
            path = (root / name).resolve(strict=True)
        except (OSError, RuntimeError):
            raise web.HTTPNotFound(headers=_PRIVATE) from None
        if not path.is_relative_to(root / asset.parts[0]) or not path.is_file():
            raise web.HTTPNotFound(headers=_PRIVATE)
        return web.FileResponse(path, headers={
            **_PRIVATE, "Content-Type": "text/javascript; charset=utf-8",
        })

    async def status(self, request: web.Request) -> web.Response:
        self._request_scope(request)
        await self.require_owner(request)
        capture = await self._capture()
        history = "unknown"
        if capture.status == "ready" and capture.outage_after is not None and self.status_path is not None:
            history = await asyncio.to_thread(_read_repair_status, self.status_path, capture.outage_after)
        return web.json_response({
            "capture": capture.status,
            "observed_at": capture.observed_at,
            "login_required": capture.login_required,
            "journal": history,
            "available": capture.status != "ready" and self.active is None and not self._waiting(),
        }, headers=_PRIVATE)

    async def claim(self, request: web.Request) -> web.Response:
        self._request_scope(request, origin=True)
        session = await self.require_owner(request)
        await self.require_csrf(request, session)
        if (await self._capture()).status == "ready":
            raise web.HTTPConflict(text="Сбор уже работает.", headers=_PRIVATE)
        if self.active is not None or self._waiting():
            raise web.HTTPConflict(text="Консоль уже открывается или используется.", headers=_PRIVATE)
        if not (_ASSETS / "core" / "rfb.js").is_file():
            raise web.HTTPServiceUnavailable(text="Консоль временно недоступна.", headers=_PRIVATE)
        value = secrets.token_urlsafe(32)
        self.ticket = Ticket(_digest(self.raw_session(request)), _digest(value), monotonic() + TICKET_SECONDS)
        response = web.Response(status=204, headers=_PRIVATE)
        response.set_cookie(
            TICKET_COOKIE, value, max_age=TICKET_SECONDS,
            secure=True, httponly=True, samesite="Strict", path=SOCKET,
        )
        return response

    async def _recheck(self, request: web.Request, ws: web.WebSocketResponse) -> None:
        while True:
            await asyncio.sleep(RECHECK_SECONDS)
            try:
                await self.require_owner(request)
            except web.HTTPException:
                await ws.close(code=1008)
                return
            if (await self._capture()).status == "ready":
                await ws.close()
                return

    async def socket(self, request: web.Request) -> web.StreamResponse:
        self._request_scope(request, origin=True)
        await self.require_owner(request)
        if request.headers.getall("Sec-WebSocket-Protocol", []) != ["binary"]:
            raise web.HTTPBadRequest(headers=_PRIVATE)
        ws = web.WebSocketResponse(
            protocols=("binary",), compress=False, max_msg_size=1024 * 1024,
            timeout=2, heartbeat=20,
        )
        if not ws.can_prepare(request).ok:
            raise web.HTTPBadRequest(headers=_PRIVATE)
        if (await self._capture()).status == "ready":
            raise web.HTTPConflict(headers=_PRIVATE)
        ticket = self.ticket
        supplied = request.cookies.get(TICKET_COOKIE, "")
        if (
            ticket is None or ticket.expires <= monotonic() or self.active is not None
            or not secrets.compare_digest(ticket.session, _digest(self.raw_session(request)))
            or not secrets.compare_digest(ticket.value, _digest(supplied))
        ):
            raise web.HTTPForbidden(headers=_PRIVATE)
        self.ticket = None
        self.active = ws
        try:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(_BROKER), timeout=CONNECT_SECONDS
                )
            except (AttributeError, OSError, TimeoutError):
                raise web.HTTPServiceUnavailable(headers=_PRIVATE) from None
            try:
                ws.headers.update(_PRIVATE)
                await ws.prepare(request)
                tasks = {
                    asyncio.create_task(_to_broker(ws, writer)),
                    asyncio.create_task(_to_browser(reader, ws)),
                    asyncio.create_task(self._recheck(request, ws)),
                }
                try:
                    await asyncio.wait(tasks, timeout=SESSION_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await ws.close()
            finally:
                writer.close()
                with suppress(OSError, TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), timeout=2)
        finally:
            self.active = None
        return ws

    async def close(self, _: web.Application) -> None:
        if self.active is not None and self.active.prepared:
            await self.active.close(code=1001)

    def register(self, app: web.Application) -> None:
        app.router.add_get(PAGE, self.page, allow_head=False)
        app.router.add_get(f"{PAGE}/status", self.status, allow_head=False)
        app.router.add_post(f"{PAGE}/claim", self.claim)
        app.router.add_get(SOCKET, self.socket, allow_head=False)
        app.router.add_get(f"{PAGE}/assets/{{asset:.*}}", self.asset, allow_head=False)
        app.on_shutdown.append(self.close)


_PAGE = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="csrf-token" content="__CSRF__">
  <title>Восстановление Majestic · GOD Dynasty</title>
  <link rel="stylesheet" href="/staff/majestic-recovery/assets/console.css">
  <script type="module" src="/staff/majestic-recovery/assets/console.js"></script>
</head>
<body>
  <main>
    <a href="/dashboard">GOD Dynasty</a>
    <h1>Восстановление Majestic</h1>
    <p role="status" id="status">Проверяем сбор данных…</p>
    <p id="last-capture" hidden>Последняя подтверждённая выгрузка обзора, журнала и финансов · <time></time></p>
    <div class="actions">
      <button id="check" type="button">Проверить сейчас</button>
      <button id="open" hidden disabled>Открыть окно входа</button>
      <button id="close" hidden>Закрыть окно</button>
    </div>
    <p role="status" id="manual-check" hidden></p>
    <p role="status" id="viewer-status" hidden></p>
    <p id="details" hidden>Войдите в Majestic ID и откройте обзор семьи GOD DYNASTY.
      Окно закроется после проверки выгрузки или через 12 минут.</p>
    <div id="viewer" aria-label="Окно Majestic на сервере" hidden></div>
  </main>
</body>
</html>"""

_STYLE = """
:root { color-scheme: dark; font: 16px/1.5 system-ui, sans-serif; background: #101010; color: #f3ede5; }
body { margin: 0; }
main { max-width: 1200px; margin: auto; padding: clamp(1.25rem, 4vw, 3rem); }
a { color: #ead7d8; text-underline-offset: .2em; }
h1 { font: 400 clamp(1.8rem, 5vw, 2.65rem)/1.2 Georgia, serif; margin: 1.25rem 0 .5rem; }
p { color: #e5d9cc; }
.actions { display: flex; flex-wrap: wrap; gap: .7rem; }
button { font: inherit; font-weight: 650; color: #fff; padding: .65rem 1rem; border: 1px solid #a32e40;
  background: #831629; cursor: pointer; }
button:disabled { background: #252223; border-color: #4f4942; color: #b6aea6; cursor: default; }
button:focus-visible, a:focus-visible { outline: 2px solid #fff; outline-offset: 3px; }
#viewer { box-sizing: border-box; width: 100%; height: min(72vh, 800px); min-height: 240px;
  background: #161616; border: 1px solid #544644; }
#viewer > div { width: 100%; height: 100%; }
[hidden] { display: none !important; }
"""

_SCRIPT = """
const root = "/staff/majestic-recovery";
const csrf = document.querySelector('meta[name="csrf-token"]').content;
const status = document.getElementById("status");
const lastCapture = document.getElementById("last-capture");
const lastCaptureTime = lastCapture.querySelector("time");
const check = document.getElementById("check");
const manualCheck = document.getElementById("manual-check");
const viewerStatus = document.getElementById("viewer-status");
const open = document.getElementById("open");
const close = document.getElementById("close");
const details = document.getElementById("details");
const viewer = document.getElementById("viewer");
const historyText = {
  verified: "Сбор работает. Пропуск в журнале восстановлен.",
  limited: "Сбор работает. Часть пропуска в журнале не удалось сверить.",
  in_progress: "Сбор работает. Проверяем пропуск в журнале.",
};
const moscowTime = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const moscowCheckTime = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
let session;
let seenOutage = false;
let canOpen = false;
let statusRequest;
const requestTimeoutMs = 10000;
const connectTimeoutMs = 15000;

function updateOpenButton() {
  open.disabled = open.hidden || Boolean(session) || !canOpen;
}

function showViewerStatus(message) {
  viewerStatus.textContent = message;
  viewerStatus.hidden = !message;
}

function finishViewer(attempt, message, disconnect = true) {
  if (session !== attempt) return;
  session = undefined;
  canOpen = false;
  window.clearTimeout(attempt.deadline);
  attempt.controller.abort();
  attempt.screen?.remove();
  viewer.hidden = true;
  details.hidden = true;
  close.hidden = true;
  showViewerStatus(message);
  updateOpenButton();
  if (disconnect) attempt.rfb?.disconnect();
}

async function withRequestTimeout(run, controller = new AbortController()) {
  let timer;
  const deadline = new Promise((_, reject) => {
    timer = window.setTimeout(() => {
      const error = new Error("Request timed out");
      controller.abort(error);
      reject(error);
    }, requestTimeoutMs);
  });
  try {
    return await Promise.race([deadline, run(controller.signal)]);
  } finally {
    window.clearTimeout(timer);
  }
}

async function readStatus() {
  try {
    const [response, state] = await withRequestTimeout(async (signal) => {
      const response = await fetch(root + "/status", {cache: "no-store", signal});
      return [response, response.ok ? await response.json() : null];
    });
    if (!response.ok) {
      canOpen = false;
      if (response.status === 401 || response.status === 403) {
        open.hidden = true;
        if (session) finishViewer(session, "");
        showViewerStatus("");
        lastCapture.hidden = true;
        status.textContent = "Проверьте вход через Discord и доступ к управлению GOD.";
      } else {
        status.textContent = "Состояние сбора пока недоступно. Проверим снова.";
      }
      updateOpenButton();
      return false;
    }
    const observed = new Date(state.observed_at ?? NaN);
    lastCapture.hidden = !Number.isFinite(observed.getTime());
    if (!lastCapture.hidden) {
      lastCaptureTime.dateTime = state.observed_at;
      lastCaptureTime.textContent = moscowTime.format(observed) + " МСК";
    }
    seenOutage ||= state.capture !== "ready";
    open.hidden = state.capture === "ready";
    canOpen = state.available;
    updateOpenButton();
    if (state.capture === "ready") {
      if (session) finishViewer(session, "");
      showViewerStatus("");
      status.textContent = historyText[state.journal] || (seenOutage
        ? "Сбор работает. Восстановление пропущенных записей ещё не подтверждено."
        : "Сбор данных работает.");
    } else {
      const captureText = state.login_required
        ? "Majestic ID запросил повторный вход."
        : "Выгрузка задерживается. Сборщик повторяет попытки автоматически. Можно подождать.";
      const actionText = session ? "" : !state.available ? " Окно входа уже открывается или используется."
        : state.login_required ? " Откройте окно входа на сервере GOD." : "";
      status.textContent = captureText + actionText;
    }
    return true;
  } catch {
    canOpen = false;
    updateOpenButton();
    status.textContent = "Связь с сайтом прервалась. Проверим снова.";
    return false;
  }
}

function refresh() {
  statusRequest ??= readStatus().finally(() => { statusRequest = undefined; });
  return statusRequest;
}

check.addEventListener("click", async () => {
  check.disabled = true;
  manualCheck.hidden = false;
  manualCheck.textContent = "Проверяем статус…";
  try {
    const ok = await refresh();
    const time = moscowCheckTime.format(new Date()) + " МСК";
    manualCheck.textContent = ok ? "Статус проверен в " + time + "." : "Проверка в " + time + " не удалась. Попробуйте ещё раз.";
  } finally {
    check.disabled = false;
  }
});

open.addEventListener("click", async () => {
  if (open.hidden || open.disabled || session) return;
  const attempt = {controller: new AbortController(), connected: false};
  session = attempt;
  updateOpenButton();
  close.hidden = false;
  showViewerStatus("Открываем окно входа…");
  try {
    const [RFB, claim] = await withRequestTimeout(async (signal) => {
      const {default: RFB} = await import("./core/rfb.js");
      if (signal.aborted) throw signal.reason;
      const claim = await fetch(root + "/claim", {
        method: "POST", headers: {"X-CSRF-Token": csrf}, cache: "no-store", signal,
      });
      return [RFB, claim];
    }, attempt.controller);
    if (session !== attempt) return;
    if (!claim.ok) throw new Error("claim");
    const target = new URL(root + "/socket", location.origin);
    target.protocol = "wss:";
    attempt.screen = document.createElement("div");
    viewer.append(attempt.screen);
    viewer.hidden = false;
    const rfb = new RFB(attempt.screen, target.href, {shared: false, wsProtocols: ["binary"]});
    attempt.rfb = rfb;
    rfb.scaleViewport = true;
    // Keep the remote pixel under the pointer when the canvas is partly off-screen.
    rfb.focusOnClick = false;
    attempt.screen.addEventListener("pointerdown", (event) => {
      if (event.target instanceof HTMLCanvasElement) event.target.focus({preventScroll: true});
    }, {capture: true, passive: true});
    attempt.deadline = window.setTimeout(() => {
      if (session !== attempt) return;
      finishViewer(attempt, "Окно не ответило вовремя. Когда оно освободится, откройте его снова.");
      void refresh();
    }, connectTimeoutMs);
    rfb.addEventListener("connect", () => {
      if (session !== attempt) return;
      window.clearTimeout(attempt.deadline);
      attempt.connected = true;
      details.hidden = false;
      showViewerStatus("Окно подключено.");
    });
    rfb.addEventListener("disconnect", (event) => {
      if (session !== attempt) return;
      const message = !attempt.connected ? "Не удалось подключить окно входа. Попробуйте ещё раз."
        : event.detail.clean ? "Окно закрыто." : "Связь с окном прервалась. Откройте его снова.";
      finishViewer(attempt, message, false);
      void refresh();
    });
  } catch {
    if (session !== attempt) return;
    finishViewer(attempt, "Не удалось открыть окно входа. Попробуйте ещё раз.");
    void refresh();
  }
});

close.addEventListener("click", () => {
  if (!session) return;
  finishViewer(session, "Окно закрыто.");
  void refresh();
});
viewer.addEventListener("paste", (event) => event.preventDefault());
window.addEventListener("pagehide", () => {
  if (session) finishViewer(session, "");
});
window.setInterval(refresh, 12000);
void refresh();
"""

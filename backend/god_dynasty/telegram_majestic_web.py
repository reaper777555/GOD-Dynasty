"""Owner-only Telegram pairing. The page never renders Telegram messages."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Awaitable, Callable
from hashlib import sha256
from html import escape
from urllib.parse import urlencode, urlsplit

from aiohttp import web

from .telegram_majestic_automation import TelegramMajesticAutomation
from .telegram_majestic_chat_setup import TelegramMajesticChatSetup
from .web_repository import WebSession


PAGE = "/staff/majestic-recovery/telegram"
CHAT_PAGE = f"{PAGE}/chats"
_PRIVATE = {
    "Cache-Control": "no-store, private",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "Vary": "Cookie",
}
_PAIRING_STATES = {"connecting", "qr", "password"}


class TelegramMajesticWeb:
    def __init__(
        self, automation: TelegramMajesticAutomation, *, origin: str,
        require_owner: Callable[[web.Request], Awaitable[WebSession]],
        raw_session: Callable[[web.Request], str],
        require_csrf: Callable[[web.Request, WebSession], Awaitable[WebSession]],
        chat_setup: TelegramMajesticChatSetup | None = None,
    ) -> None:
        self.automation = automation
        self.origin = origin
        self.authority = urlsplit(origin).netloc
        self.require_owner = require_owner
        self.raw_session = raw_session
        self.require_csrf = require_csrf
        self.pairing_session: bytes | None = None
        self.operations = asyncio.Lock()
        self.chat_setup = chat_setup
        self.chat_pairing_session: bytes | None = None
        self.chat_operations = asyncio.Lock()

    async def _authorize(self, request: web.Request) -> WebSession:
        if (request.query_string or request.remote not in {"127.0.0.1", "::1"}
                or request.headers.getall("Host", []) != [self.authority]
                or (request.method == "POST" and request.headers.getall("Origin", []) != [self.origin])):
            raise web.HTTPForbidden(headers=_PRIVATE)
        try:
            session = await self.require_owner(request)
            if request.method == "POST":
                await self.require_csrf(request, session)
        except web.HTTPException as error:
            error.headers.update(_PRIVATE)
            raise
        return session

    def _browser_session(self, request: web.Request) -> bytes:
        return sha256(self.raw_session(request).encode("utf-8")).digest()

    def _owns_pairing(self, browser_session: bytes) -> bool:
        return self.pairing_session is not None and secrets.compare_digest(browser_session, self.pairing_session)

    def _status(self, browser_session: bytes) -> dict:
        status = self.automation.status()
        if status["state"] in _PAIRING_STATES and not self._owns_pairing(browser_session):
            return {"state": "another_browser"}
        return status

    async def _page(self, request: web.Request, path: str, template: str) -> web.Response:
        try:
            session = await self._authorize(request)
        except web.HTTPUnauthorized:
            return web.Response(status=302, headers={
                **_PRIVATE, "Location": "/oauth/start?" + urlencode({"return_to": path}),
            })
        nonce = secrets.token_urlsafe(24)
        return web.Response(
            text=template.replace("__NONCE__", nonce).replace("__CSRF__", escape(session.csrf_token, quote=True)),
            content_type="text/html", headers={
                **_PRIVATE, "Content-Security-Policy": (
                    f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                    "img-src blob:; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'"
                ),
            },
        )

    async def page(self, request: web.Request) -> web.Response:
        return await self._page(request, PAGE, _PAGE)

    async def status(self, request: web.Request) -> web.Response:
        await self._authorize(request)
        return web.json_response(self._status(self._browser_session(request)), headers=_PRIVATE)

    async def qr(self, request: web.Request) -> web.Response:
        await self._authorize(request)
        client = self.automation.client
        if client is None or not self._owns_pairing(self._browser_session(request)):
            raise web.HTTPForbidden(headers=_PRIVATE)
        image = client.qr_png()
        if image is None:
            raise web.HTTPNotFound(headers=_PRIVATE)
        return web.Response(body=image, content_type="image/png", headers=_PRIVATE)

    async def qr_link(self, request: web.Request) -> web.Response:
        raise web.HTTPMethodNotAllowed(request.method, ["POST"], headers=_PRIVATE)

    async def _payload(self, request: web.Request) -> dict:
        if request.content_type != "application/json" or (request.content_length or 0) > 4096:
            raise web.HTTPBadRequest(headers=_PRIVATE)
        body = bytearray()
        async for part in request.content.iter_chunked(4096):
            body.extend(part)
            if len(body) > 4096:
                raise web.HTTPBadRequest(headers=_PRIVATE)
        try:
            values = json.loads(body)
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest(headers=_PRIVATE) from None
        if not isinstance(values, dict):
            raise web.HTTPBadRequest(headers=_PRIVATE)
        return values

    async def change(self, request: web.Request) -> web.Response:
        await self._authorize(request)
        action = request.match_info["action"]
        payload = await self._payload(request)
        browser = self._browser_session(request)
        async with self.operations:
            try:
                if action == "configure":
                    await self.automation.configure(payload.get("api_id"), payload.get("api_hash"))
                else:
                    client = self.automation.client
                    if client is None:
                        raise web.HTTPConflict(headers=_PRIVATE, text="Сначала сохраните данные приложения Telegram.")
                    if action == "begin":
                        state = client.status()["state"]
                        if state in _PAIRING_STATES and not self._owns_pairing(browser):
                            raise web.HTTPConflict(headers=_PRIVATE, text="Вход уже открыт в другом браузере.")
                        self.pairing_session = browser
                        await client.begin()
                    elif not self._owns_pairing(browser):
                        raise web.HTTPForbidden(headers=_PRIVATE)
                    elif action == "cancel":
                        await client.cancel()
                        self.pairing_session = None
                    else:
                        password = payload.get("password")
                        if not isinstance(password, str) or not 1 <= len(password) <= 256:
                            raise ValueError("Введите пароль Telegram.")
                        if not await client.submit_password(password):
                            return web.json_response({"error": "Telegram не подтвердил пароль."}, status=400, headers=_PRIVATE)
            except ValueError:
                return web.json_response({"error": "Проверьте API ID и API hash." if action == "configure" else "Проверьте данные входа."},
                                         status=400, headers=_PRIVATE)
            except (OSError, RuntimeError):
                return web.json_response({"error": "Действие сейчас недоступно."}, status=409, headers=_PRIVATE)
        return web.json_response(self._status(browser), headers=_PRIVATE)

    async def chat_page(self, request: web.Request) -> web.Response:
        return await self._page(request, CHAT_PAGE, _CHAT_PAGE)

    def _owns_chat_pairing(self, browser: bytes) -> bool:
        return self.chat_pairing_session is not None and secrets.compare_digest(browser, self.chat_pairing_session)

    def _chat_status(self, browser: bytes) -> dict:
        setup = self.chat_setup
        assert setup is not None
        status = setup.status()
        if status.get("state") == "link" and not self._owns_chat_pairing(browser):
            return {"state": "another_browser"}
        return {
            "state": status.get("state"), "bot_username": status.get("bot_username"),
            "link_url": status.get("link_url") if self._owns_chat_pairing(browser) else None,
            "source_confirmed": status.get("source_confirmed") is True,
            "setup_error": status.get("setup_error"), "last_result": self.automation.last_result,
        }

    async def chat_status(self, request: web.Request) -> web.Response:
        await self._authorize(request)
        return web.json_response(self._chat_status(self._browser_session(request)), headers=_PRIVATE)

    async def chat_change(self, request: web.Request) -> web.Response:
        from .telegram_majestic_business import TelegramBusinessError

        await self._authorize(request)
        setup = self.chat_setup
        assert setup is not None
        action = request.match_info["action"]
        payload = await self._payload(request)
        browser = self._browser_session(request)
        async with self.chat_operations:
            try:
                client = setup.client
                if action == "configure":
                    await setup.configure(payload.get("token"))
                elif client is None:
                    raise web.HTTPConflict(headers=_PRIVATE, text="Сначала сохраните токен бота.")
                elif action == "begin":
                    if client.status()["state"] == "link" and not self._owns_chat_pairing(browser):
                        raise web.HTTPConflict(headers=_PRIVATE, text="Связь уже открыта в другом браузере.")
                    await client.begin()
                    self.chat_pairing_session = browser
                elif not self._owns_chat_pairing(browser):
                    raise web.HTTPForbidden(headers=_PRIVATE)
                else:
                    await client.cancel()
                    self.chat_pairing_session = None
            except TelegramBusinessError as error:
                message = _CHAT_ERRORS.get(error.reason, _CHAT_ERRORS["unavailable"])
                return web.json_response({"error": message}, status=400, headers=_PRIVATE)
            except (ValueError, OSError, RuntimeError):
                return web.json_response({"error": "Проверьте токен и состояние бота."}, status=400, headers=_PRIVATE)
        return web.json_response(self._chat_status(browser), headers=_PRIVATE)

    def register(self, app: web.Application) -> None:
        app.router.add_get(PAGE, self.page, allow_head=False)
        app.router.add_get(f"{PAGE}/status", self.status, allow_head=False)
        app.router.add_get(f"{PAGE}/qr", self.qr_link)
        app.router.add_post(f"{PAGE}/qr", self.qr)
        app.router.add_post(PAGE + r"/{action:configure|begin|cancel|password}", self.change)
        if self.chat_setup is not None:
            app.router.add_get(CHAT_PAGE, self.chat_page, allow_head=False)
            app.router.add_get(f"{CHAT_PAGE}/status", self.chat_status, allow_head=False)
            app.router.add_post(CHAT_PAGE + r"/{action:configure|begin|cancel}", self.chat_change)


_CHAT_ERRORS = {
    "invalid_token": "Telegram не принял токен бота.",
    "business_mode_required": "Включите Secretary Mode у этого бота в BotFather.",
    "webhook_active": "У бота уже есть подключение. Для автосборов нужен отдельный бот.",
    "poll_conflict": "Этот бот уже используется другим приложением. Для автосборов нужен отдельный бот.",
    "unavailable": "Telegram пока недоступен. Попробуйте ещё раз.",
}


_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="csrf-token" content="__CSRF__"><title>Telegram · GOD Dynasty</title>
<style nonce="__NONCE__">
  :root{color-scheme:dark;background:#111;color:#f5eee7;font:16px system-ui}
  main{max-width:620px;margin:8vh auto;padding:0 20px}h1{font:clamp(28px,7vw,44px) Georgia;margin:0 0 22px}
  section{background:#1c1a1b;padding:24px;border:1px solid #393033;border-radius:10px}a{color:#ffc3cd}
  p{line-height:1.5}form{display:grid;gap:12px}label{display:grid;gap:5px}
  input,button{font:inherit;border-radius:6px;padding:11px;background:#282425;color:inherit;border:1px solid #55464a}
  button{cursor:pointer;font-weight:650}button.primary{background:#9d2037}button:disabled{opacity:.55;cursor:wait}
  #actions{display:flex;gap:8px;flex-wrap:wrap}#qr img{display:block;width:min(100%,280px);height:auto;padding:6px;background:white}
  #error{color:#ff9cab}[hidden]{display:none!important}
</style></head><body><main>
<h1>Автосборы из Telegram</h1>
<section aria-label="Подключение Telegram">
<p><a href="/staff/majestic-recovery/telegram/chats">Автоматизация чатов без входа по номеру</a></p>
<p id="status" role="status">Проверяем подключение…</p><p id="result" hidden></p><p id="error" role="alert" hidden></p>
<form id="credentials" hidden autocomplete="off">
  <p>Создайте приложение в разделе API development tools и введите его данные. <a href="https://my.telegram.org/apps" rel="noreferrer" target="_blank">Настройки Telegram API</a></p>
  <label>API ID <input name="api_id" inputmode="numeric" maxlength="10" pattern="[0-9]+" required></label>
  <label>API hash <input name="api_hash" type="password" maxlength="32" autocomplete="off" required></label>
  <button class="primary">Сохранить</button>
</form>
<div id="qr" hidden><p>В Telegram откройте «Настройки → Устройства → Подключить устройство» и отсканируйте QR.</p><img alt="QR для входа в Telegram"></div>
<form id="password" hidden><label>Пароль двухэтапной проверки Telegram <input name="password" type="password" maxlength="256" autocomplete="off" required></label><button class="primary">Подтвердить</button></form>
<div id="actions"><button id="begin" class="primary" type="button" hidden>Открыть QR для входа</button><button id="cancel" type="button" hidden>Отменить вход</button></div>
</section></main><script nonce="__NONCE__">
const root=location.pathname, csrf=document.querySelector('meta[name="csrf-token"]').content;
const $=id=>document.getElementById(id), image=$("qr").querySelector("img");
let busy=false, polling=false, revision=0, imageUrl="", expiry=null;
const labels={needs_credentials:"Для подключения нужны данные приложения Telegram.",disconnected:"Telegram ждёт входа.",connecting:"Подключаемся к Telegram…",qr:"Вход открыт в этом браузере.",password:"Telegram запросил пароль двухэтапной проверки.",connected:"Telegram подключён. Ожидаем уведомления Majestic.",expired:"Время для входа истекло.",source_unverified:"Подлинность бота Majestic не подтверждена.",account_mismatch:"Эта сессия принадлежит другому аккаунту Telegram.",reconnecting:"Восстанавливаем подключение к Telegram…",unavailable:"Telegram сейчас недоступен.",another_browser:"Вход запущен в другом браузере."};
const results={created:"создан сбор",matched:"найден существующий сбор",duplicate:"повтор уже учтён",ambiguous:"совпадение требует проверки",expired:"событие уже началось",error:"сбор не создан, проверьте журнал"};
function error(message){$("error").hidden=!message;$("error").textContent=message||"";}
function request(path, init={}){return fetch(root+"/"+path,{cache:"no-store",credentials:"same-origin",...init});}
function post(path,data){return request(path,{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":csrf},body:JSON.stringify(data)});}
function clearImage(){if(imageUrl)URL.revokeObjectURL(imageUrl);imageUrl="";expiry=null;image.removeAttribute("src");$("qr").hidden=true;}
async function render(data, version=revision){
  const state=data.state;
  $("status").textContent=labels[state]||"Проверяем состояние Telegram…";
  const result=results[data.last_result];
  $("result").hidden=!result;
  $("result").textContent=result?"Последнее уведомление · "+result:"";
  $("credentials").hidden=!["needs_credentials","unavailable"].includes(state);
  $("begin").hidden=!["disconnected","expired","unavailable","source_unverified"].includes(state);
  $("cancel").hidden=!["connecting","qr","password"].includes(state);
  $("password").hidden=state!=="password";
  if(state!=="qr"){clearImage();return;}
  if(imageUrl&&expiry===data.expires_at)return;
  clearImage();
  const response=await post("qr",{});
  if(!response.ok)return;
  const png=await response.blob();
  if(version!==revision)return;
  imageUrl=URL.createObjectURL(png);
  expiry=data.expires_at;image.src=imageUrl;$("qr").hidden=false;
}
async function refresh(){
  if(busy||polling)return;
  polling=true;
  const checked=revision;
  try{
    const response=await request("status");
    const data=response.ok?await response.json():null;
    if(checked!==revision)return;
    if(data){await render(data,checked);return;}
    clearImage();
    for(const control of ["result","cancel","begin","credentials","password"])$(control).hidden=true;
    $("status").textContent="Доступ к подключению закрыт.";
  }catch{
    if(checked===revision){clearImage();$("status").textContent="Связь с GOD потеряна.";}
  }finally{polling=false;}
}
async function action(name,data={}){
  if(busy)return;
  busy=true;revision++;error("");
  if(name==="cancel")clearImage();
  const buttons=document.querySelectorAll("button");
  for(const button of buttons)button.disabled=true;
  try{
    const response=await post(name,data);
    const result=await response.json();
    if(response.ok)await render(result);
    else error(result.error||"Действие недоступно.");
  }catch{error("Запрос не выполнен. Обновите страницу и повторите попытку.");}
  finally{busy=false;for(const button of buttons)button.disabled=false;}
}
$("begin").onclick=()=>void action("begin");$("cancel").onclick=()=>void action("cancel");
$("credentials").onsubmit=e=>{e.preventDefault();const data=Object.fromEntries(new FormData(e.currentTarget));e.currentTarget.reset();void action("configure",data);};
$("password").onsubmit=e=>{e.preventDefault();const data=Object.fromEntries(new FormData(e.currentTarget));e.currentTarget.reset();void action("password",data);};
setInterval(refresh,5000);void refresh();
</script></body></html>"""


_CHAT_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="csrf-token" content="__CSRF__"><title>Автоматизация чатов · GOD Dynasty</title>
<style nonce="__NONCE__">
  :root{color-scheme:dark;background:#111;color:#f5eee7;font:16px system-ui}
  main{max-width:620px;margin:8vh auto;padding:0 20px}h1{font:clamp(28px,7vw,44px) Georgia;margin:0 0 22px}
  section{background:#1c1a1b;padding:24px;border:1px solid #393033;border-radius:10px}a{color:#ffc3cd}
  p,li{line-height:1.5}li+li{margin-top:8px}form{display:grid;gap:12px}label{display:grid;gap:5px}
  input,button{font:inherit;border-radius:6px;padding:11px;background:#282425;color:inherit;border:1px solid #55464a}
  button{cursor:pointer;font-weight:650}button.primary{background:#9d2037}button:disabled{opacity:.55;cursor:wait}
  #actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}#error{color:#ff9cab}[hidden]{display:none!important}
</style></head><body><main>
<h1>Автоматизация чатов</h1>
<section aria-label="Подключение автосборов">
<p id="status" role="status">Проверяем подключение…</p><p id="last-result" hidden></p><p id="error" role="alert" hidden></p>
<form id="setup" hidden autocomplete="off">
  <p>В уже открытом Telegram создай отдельного бота в <a href="https://t.me/BotFather" target="_blank" rel="noreferrer">@BotFather</a> командой <code>/newbot</code>. Включи для него Secretary Mode и введи токен сюда.</p>
  <label>Токен бота <input name="token" type="password" maxlength="150" autocomplete="off" required></label>
  <button class="primary">Сохранить токен</button>
</form>
<div id="actions">
  <button id="begin" class="primary" type="button" hidden>Привязать Telegram</button>
  <a id="link" target="_blank" rel="noreferrer" hidden>Открыть бота в Telegram и нажать «Запустить»</a>
  <button id="cancel" type="button" hidden>Отменить привязку</button>
</div>
<div id="instructions" hidden>
  <p>Бот для подключения <strong id="bot"></strong></p>
  <ol>
    <li>В Telegram открой «Настройки → Автоматизация чатов». В Telegram Desktop этот пункт может называться «Telegram для бизнеса → Чат-боты».</li>
    <li>Добавь указанного выше бота и выбери режим «Только выбранные чаты».</li>
    <li>Выбери один чат с <strong>@MajesticRolePlayBot</strong> и оставь только разрешение «Чтение сообщений». Сохрани выбор.</li>
  </ol>
  <p>Если автосбор не появился, перешли исходное уведомление Majestic указанному выше боту. При пересылке сохрани имя отправителя.</p>
</div>
</section></main><script nonce="__NONCE__">
const root=location.pathname, csrf=document.querySelector('meta[name="csrf-token"]').content;
const $=id=>document.getElementById(id);
let busy=false, polling=false, revision=0;
const labels={
  needs_bot:"Готово к подключению бота.",disconnected:"Бот проверен. Привяжи свой аккаунт Telegram.",
  link:"Подтверди привязку одноразовой кнопкой.",awaiting_business:"Аккаунт подтверждён. Выбери чат Majestic в Telegram.",
  connected:"Telegram подтвердил подключение. Ждём первое сообщение Majestic через автоматизацию чатов.",source_unverified:"Ждём уведомление от официального бота Majestic.",
  expired:"Время одноразовой ссылки истекло.",reconnecting:"Восстанавливаем связь с Telegram…",
  unavailable:"Telegram пока недоступен.",another_browser:"Привязка запущена в другом браузере.",
  invalid_token:"Telegram отозвал токен. Введи новый токен бота.",poll_conflict:"Этот бот уже используется другим приложением.",
  permissions_required:"Выключи разрешения на ответ и другие действия от твоего имени в настройках бота.",
};
const results={created:"создан сбор",matched:"найден существующий сбор",duplicate:"повтор уже учтён",ambiguous:"совпадение требует проверки",expired:"событие уже началось",error:"возникла ошибка"};
const setupErrors={invalid_token:"Telegram не принял токен бота.",business_mode_required:"Включи Secretary Mode в BotFather.",webhook_active:"Для автосборов нужен отдельный бот.",unavailable:"Проверь подключение бота."};
const request=(path,init={})=>fetch(root+"/"+path,{cache:"no-store",credentials:"same-origin",...init});
function error(message){$("error").hidden=!message;$("error").textContent=message||"";}
function showLink(link){
  $("link").hidden=true;
  $("link").removeAttribute("href");
  if(!link)return;
  const url=new URL(link);
  if(url.origin!=="https://t.me"||!url.searchParams.has("start"))return;
  $("link").href=url.toString();$("link").hidden=false;
}
function render(data){
  const {state}=data;
  $("status").textContent=data.source_confirmed&&state==="connected"?"Majestic подключён. Автосборы включены.":labels[state]||"Проверяем Telegram…";
  $("setup").hidden=!["needs_bot","invalid_token"].includes(state);
  $("begin").hidden=!["disconnected","expired"].includes(state);
  $("cancel").hidden=state!=="link";
  $("instructions").hidden=!["awaiting_business","permissions_required","connected","source_unverified"].includes(state);
  $("bot").textContent=data.bot_username?"@"+data.bot_username:"";
  const result=results[data.last_result];
  $("last-result").hidden=!result;
  $("last-result").textContent=result?"Последнее уведомление · "+result:"";
  showLink(state==="link"?data.link_url:null);
  if(data.setup_error)error(setupErrors[data.setup_error]||setupErrors.unavailable);
}
async function refresh(){
  if(busy||polling)return;
  polling=true;
  const before=revision;
  try{
    const response=await request("status");
    const data=response.ok?await response.json():null;
    if(before!==revision)return;
    if(data){render(data);return;}
    showLink(null);
    for(const key of ["setup","begin","cancel","instructions","last-result"])$(key).hidden=true;
    $("status").textContent="Доступ к подключению закрыт.";
  }catch{if(before===revision){showLink(null);$("status").textContent="Связь с GOD потеряна.";}}
  finally{polling=false;}
}
async function action(name,data={}){
  if(busy)return;
  busy=true;revision++;error("");
  if(name==="cancel")showLink(null);
  const buttons=document.querySelectorAll("button");
  for(const button of buttons)button.disabled=true;
  try{
    const response=await request(name,{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":csrf},body:JSON.stringify(data)});
    if(!response.headers.get("Content-Type")?.includes("application/json")){error("Действие сейчас недоступно.");return;}
    const output=await response.json();
    if(response.ok)render(output);else error(output.error||"Действие сейчас недоступно.");
  }catch{error("Запрос не выполнен. Попробуйте ещё раз.");}
  finally{busy=false;for(const button of buttons)button.disabled=false;}
}
$("begin").onclick=()=>void action("begin");$("cancel").onclick=()=>void action("cancel");
$("setup").onsubmit=e=>{e.preventDefault();const data=Object.fromEntries(new FormData(e.currentTarget));e.currentTarget.reset();void action("configure",data);};
setInterval(refresh,5000);void refresh();
</script></body></html>"""

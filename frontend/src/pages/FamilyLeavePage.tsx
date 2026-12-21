import * as React from "react";
import "./family-leave.css";

type Period = { start: number; end: number | null; kind: "afk" | "leave" };
type Event = Period & { name: string; history?: boolean; reviewId?: string; finished?: boolean; staffTag?: string };
type Leave = Pick<Event, "name" | "kind"> & {
  id: string; user_id: string; static_id: string; revision: number; starts_at: number;
  ends_at: number | null; ended_at: number | null; reason?: string; comment?: string;
  status: "pending" | "approved" | "declined" | "cancelled" | "finished"; dm_status?: string;
  closed_by?: string; closed_at?: number;
};
type ArchiveItem = {
  id: string; name: string; ts: number; text: string; files: {id: string; name: string; mime: string}[];
  event: (Period & {uncertain: boolean}) | null;
};
type Calendar = { items: Leave[]; mine?: Leave[]; user_id: string; can_review: boolean };
type Profile = { csrf_token: string; user: {id: string}; shadow_mode: boolean;
  permissions: { leadership: boolean; superadmin?: boolean } };
type Feed = { profile: Profile; calendar: Calendar; history: Event[]; staff?: Leave[]; warning?: string };
type Action = { kind: "leave" | "afk" } | { kind: "finish" | "decision" | "staffFinish"; row: Leave };
type Tab = "calendar" | "mine" | "review" | "archive";
type ReviewView = "queue" | "active" | "past";

const ME = "/api/me/leave";
const STAFF = "/api/staff/leave";
const DAY = 86400;
const MSK = 10800;
const statuses = { pending: "На рассмотрении", approved: "Одобрено", declined: "Отклонено",
  cancelled: "Отменено", finished: "Завершено" };
const policy = "Можно играть. Вход не завершает отпуск. Участие в делах семьи добровольное.";
const gatheringRule = "Отпуск освобождает от сбора, если к его началу он уже одобрен и действует.";
const durations = [15, 30, 40, 60, 90, 120, 180];
const now = () => Math.floor(Date.now() / 1000);
const dayOf = (t: number) => Math.floor((t + MSK) / DAY) * DAY - MSK;
const local = (t: number) => new Date((t + MSK) * 1000);
const weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const fmt = (t: number, opts: Intl.DateTimeFormatOptions) =>
  local(t).toLocaleDateString("ru-RU", { ...opts, timeZone: "UTC" });
const date = (t: number) => fmt(t, {day: "numeric", month: "short", year: "numeric"}).replace(/ г\.$/, "");
const clock = (t: number) => local(t).toISOString().slice(11, 16);
const dayName = (t: number) => fmt(t, { weekday: "long", day: "numeric", month: "long" });
function month(t: number, diff = 0) {
  return Date.UTC(local(t).getUTCFullYear(), local(t).getUTCMonth() + diff, 1) / 1000 - MSK;
}
function period({start, end, kind}: Period, format = date) {
  const a = format(start) + (start !== dayOf(start) || kind === "afk" ? " в " + clock(start) : "");
  if (!end) return "С " + a + " · бессрочно";
  if (kind === "leave" && end === dayOf(end)) {
    return dayOf(start) === end - DAY ? a : a + " — " + format(end - DAY) + " включительно";
  }
  return a + " — " + (dayOf(end) === dayOf(start) ? "" : format(end) + " в ") + clock(end);
}
const asEvent = (r: Leave): Event => ({name: r.name, start: r.starts_at, end: r.ended_at ?? r.ends_at,
  kind: r.kind, finished: r.status === "finished"});
const active = (r: Leave, t: number) => r.status === "approved" && r.starts_at <= t && (!r.ends_at || r.ends_at > t);
const open = (r: Leave, t: number) => ["pending", "approved"].includes(r.status) && (!r.ends_at || r.ends_at > t);
function state(r: Leave, t: number) {
  if (r.ends_at && r.ends_at <= t) {
    if (r.status === "pending") return "cancelled";
    if (r.status === "approved") return "finished";
  }
  return r.status;
}
const nameOf = (e: Period | Leave) => e.kind === "afk" ? "АФК" : "Отпуск";
const finishLabel = (e: Period | Leave) => e.kind === "afk" ? "Завершить АФК" : "Завершить отпуск";
function returnTime(end: number | null) {
  return end === null ? "Без даты возврата · заверши кнопкой «Я вернулся»" :
    "Возврат " + date(end) + " в " + clock(end) + " МСК";
}
function mySchedule(r: Leave, time: number) {
  if (!active(r,time)) return period(asEvent(r));
  if (!r.ends_at) return "Без даты возврата";
  if (dayOf(r.ends_at) === dayOf(time)) return "До " + clock(r.ends_at) + " МСК";
  return returnTime(r.ends_at);
}
function statusLabel(r: Leave, time: number) {
  if (active(r, time)) return r.kind === "afk" ? "Сейчас АФК" : "В отпуске";
  if (state(r, time) === "approved") return "Одобрено · впереди";
  return statuses[state(r, time)];
}

class ApiError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}
async function request<T>(url: string, signal: AbortSignal, post?: {csrf: string; body: object}): Promise<T> {
  const headers = new Headers({Accept: "application/json"});
  if (post) {
    if (!post.csrf) throw new ApiError(403, "Обнови страницу и войди заново.");
    headers.set("Content-Type", "application/json");
    headers.set("X-CSRF-Token", post.csrf);
    headers.set("Idempotency-Key", crypto.randomUUID());
  }
  const response = await fetch(url, {signal, headers, credentials: "include", cache: "no-store",
    method: post ? "POST" : "GET", body: post ? JSON.stringify(post.body) : undefined});
  const json = response.headers.get("content-type")?.includes("application/json");
  const result = json ? await response.json() : null;
  if (!response.ok || !result || result.ok === false) {
    const message = json ? result?.error || result?.message : await response.text();
    throw new ApiError(response.status, typeof message === "string" && message.length < 280 && !message.includes("<")
      ? message : "Не удалось получить данные. Обнови страницу.");
  }
  return result;
}
const errorText = (e: unknown) => e instanceof ApiError ? e.message : "Нет ответа от сервера. Проверь соединение.";
const denied = (e: unknown) => e instanceof ApiError && (e.status === 403 || e.status === 401);

async function load(since: number, signal: AbortSignal): Promise<Feed> {
  const profile = await request<Profile>("/api/me", signal);
  const query = since ? "?since=" + since : "";
  let calendar: Calendar;
  try {
    calendar = await request<Calendar>(ME + query, signal);
  } catch (e) {
    if (!(e instanceof ApiError && e.status === 403 && (profile.permissions.leadership || profile.permissions.superadmin))) throw e;
    calendar = await request<Calendar>(STAFF + query, signal);
    if (!calendar.can_review || calendar.user_id !== profile.user.id) throw new ApiError(403, "Проверь доступ к заявкам и обнови страницу.");
    return {profile, calendar, staff: calendar.items, history: []};
  }
  if (calendar.user_id !== profile.user.id) throw new ApiError(403, "Аккаунт изменился. Обнови страницу.");
  const [history, staff] = await Promise.allSettled([
    request<{items: Event[]}>(ME + "/history", signal),
    calendar.can_review ? request<Calendar>(STAFF + query, signal) : Promise.resolve(undefined),
  ]);
  if (history.status === "rejected" && denied(history.reason)) throw history.reason;
  const review = staff.status === "fulfilled" && staff.value?.can_review ? staff.value : undefined;
  if (review && review.user_id !== calendar.user_id) throw new ApiError(403, "Аккаунт изменился. Обнови страницу.");
  return {profile, calendar, staff: review?.items,
    history: history.status === "fulfilled" ? history.value.items : [],
    warning: [history.status === "rejected" && "История отпусков недоступна.",
      staff.status === "rejected" && "Не удалось загрузить заявки семьи."].filter(Boolean).join(" ")};
}

const paths = {
  day: "M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2zM7 3v4M17 3v4M3 10h18M8 15h3",
  next: "M9 5l7 7-7 7", prev: "M15 5l-7 7 7 7", plus: "M12 5v14M5 12h14",
  close: "M5 5l14 14M19 5L5 19", clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
  reload: "M20 11a8 8 0 1 0-1.7 6M20 5v6h-6", search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6",
  file: "M14 3H5v18h14V8l-5-5v5h5M9 13h6M9 17h4",
  filter: "M3 7h3m4 0h11M3 17h11m4 0h3M6 4h4v6H6zM14 14h4v6h-4z",
  sort: "M6 4v16m-3-3 3 3 3-3M12 5h9m-9 5h6m-6 5h3",
};
function Icon({name}: {name: keyof typeof paths}) {
  return <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d={paths[name]} /></svg>;
}

function LeaveHeader({mine, locked, busy, begin, refresh}: {
  mine: boolean; locked: boolean; busy: boolean; begin: (action: Action) => void; refresh: () => void;
}) {
  return <header className="fl-header">
    <div className="fl-heading">
      <h1>Отпуска</h1>
      <p className="fl-policy">{policy}</p>
    </div>
    <div className="fl-hero" aria-hidden="true">
      <img src="/community.svg" width="92" height="92" alt="" />
    </div>
    <div className="fl-controls">
      {mine && <>
        <button disabled={locked} onClick={() => begin({kind: "afk"})}><Icon name="clock"/>Отойти до 3 ч</button>
        <button className="fl-primary" disabled={locked} onClick={() => begin({kind: "leave"})}>
          <Icon name="plus"/>Оформить отпуск</button>
      </>}
      <button disabled={busy} aria-label="Обновить данные" title="Обновить данные"
        onClick={refresh}><Icon name="reload"/></button>
    </div>
  </header>;
}

const inPeriod = (event: Event, start: number, until: number) =>
  event.start < until && (event.end === null || event.end > start);
const phaseOf = (e: Event, time: number) => e.finished || (e.end !== null && e.end <= time)
  ? "past" : e.start > time ? "soon" : "current";
const briefDate = (stamp: number) => fmt(stamp, {day: "numeric", month: "short"}).replace(/\.$/, "");
type MonthEntry = {
  event: Event; left: number; right: number; lane: number; before: boolean; after: boolean;
};
type PlayerLine = {
  key: string; label: string; tag: string; entries: MonthEntry[]; ends: number[]; order: number;
};
const ordering = {current: 0, soon: 1, past: 2};
function compareEvents(a: Event, b: Event, time: number) {
  return ordering[phaseOf(a,time)] - ordering[phaseOf(b,time)] ||
    (phaseOf(a,time) === "current" ? (a.end ?? Infinity) - (b.end ?? Infinity) : 0) ||
    a.start - b.start || a.name.localeCompare(b.name,"ru");
}
const phases = {all:"Все статусы", current:"Сейчас", soon:"Впереди", past:"Завершённые", open:"Бессрочные", day:"На дату"};
const sorts = {priority:"По статусу", name:"По имени", return:"По возврату", start:"По началу"};
type Filters = {filter: string; kind: "all" | Event["kind"]; phase:keyof typeof phases; sort:keyof typeof sorts};
const defaults: Filters = {filter:"",kind:"all",phase:"all",sort:"priority"};

function monthEntries(events: Event[], first: number, time: number, sort: Filters["sort"], dayFilter:number|null) {
  const until = month(first,1);
  const periods = events.filter(e => inPeriod(e,first,until) && (e.end === null || e.end > e.start))
    .sort((a,b) => compareEvents(a,b,time));
  const days = Array.from({length: (until-first)/DAY}, (_,i) => {
    const day = first + i*DAY;
    return {day, list:periods.filter(e => inPeriod(e,day,day+DAY))};
  });
  const players = new Map<string,PlayerLine>();
  for (const [order,event] of periods.entries()) {
    // Keep the entire date axis available when filtering the rows to one day.
    if (dayFilter !== null && !inPeriod(event,dayFilter,dayFilter+DAY)) continue;
    // Use only the visible Static ID or the full label, never a shortened nickname.
    const name = event.name.trim();
    const parts = name.match(/^(.*?)\s*(?:[|┃·]\s*#?|\s+#)(\d{1,12})$/);
    const tag = parts?.[2] || event.staffTag || "";
    const key = tag ? "#" + tag : name;
    let player = players.get(key);
    if (!player) {
      player = {key, label:parts?.[1]?.trim() || name, tag, entries:[], ends:[], order};
      players.set(key,player);
    }
    const left = (Math.max(first,dayOf(event.start)) - first) / DAY;
    const right = (Math.min(until,event.end === null ? until : dayOf(event.end-1)+DAY) - first) / DAY;
    player.entries.push({event,left,right,lane:0,before:event.start < first,
      after:event.end === null || event.end > until});
  }
  for (const player of players.values()) {
    // Only stack records of the same player when they share a calendar day.
    player.entries.sort((a,b) => a.event.start - b.event.start);
    for (const entry of player.entries) {
      const free = player.ends.findIndex(end => end <= entry.left);
      entry.lane = free < 0 ? player.ends.length : free;
      player.ends[entry.lane] = entry.right;
    }
  }
  function byReturn(player:PlayerLine): [number,number] {
    // Future returns first, then the most recent past returns, then open-ended absences.
    const e = player.entries.find(x => phaseOf(x.event,time) !== "past")?.event;
    if (e) return e.end === null ? [2,0] : [0,e.end];
    return [1,-(player.entries.at(-1)?.event.end ?? 0)];
  }
  const rows = [...players.values()];
  if (sort === "name") rows.sort((a,b) => a.label.localeCompare(b.label,"ru") || a.tag.localeCompare(b.tag,"ru",{numeric:true}));
  if (sort === "start") rows.sort((a,b) => a.entries[0].event.start - b.entries[0].event.start);
  if (sort === "return") rows.sort((a,b) => {
    const [groupA,endA] = byReturn(a), [groupB,endB] = byReturn(b);
    return groupA - groupB || endA - endB || a.order - b.order;
  });
  return {days, players:rows};
}
function shortRange(e:Event) {
  if (e.end === null) return "Бессрочно";
  if (dayOf(e.start) === dayOf(e.end-1)) {
    if (e.kind === "afk") return clock(e.start) + "–" + clock(e.end);
    return briefDate(e.start);
  }
  return rangeCaption(e);
}
function rangeCaption(e:Event) {
  if (!e.end) return "Без срока";
  const singleMonth = month(e.start) === month(e.end-1);
  if (!singleMonth) return briefDate(e.start) + " – " + briefDate(e.end-1);
  return local(e.start).getUTCDate() + "–" + briefDate(e.end-1);
}

function EventDetail({event: e, time, finish}: {event: Event; time: number; finish?: (id: string) => void}) {
  const phase = phaseOf(e,time);
  const status = phase === "past" ? "Завершено" : phase === "soon" ? "Запланировано" : "Сейчас";
  const single = e.end !== null && dayOf(e.start) === dayOf(e.end-1);
  const sameDayAfk = single && e.kind === "afk" && e.end !== null && dayOf(e.start) === dayOf(e.end);
  const thisYear = (t: number) => local(t).getUTCFullYear() === local(time).getUTCFullYear();
  const format = thisYear(e.start) && (!e.end || thisYear(e.end)) ? briefDate : date;
  return <article className={"fl-detail fl-" + e.kind} data-phase={phase}>
    <strong><bdi>{e.name}</bdi></strong>
    <div className="fl-meta"><b>{nameOf(e)}</b><span>{status}</span>{e.history && <span>Из архива</span>}</div>
    <div title={period(e)}>{sameDayAfk ? clock(e.start) + " — " + clock(e.end!) : period(e, format)}</div>
    {e.kind === "leave" && e.end && e.end === dayOf(e.end) && phase !== "past" &&
      <small>Возврат {briefDate(e.end)} в 00:00</small>}
    {finish && e.reviewId && phase === "current" &&
      <button className="fl-stop" onClick={()=>finish(e.reviewId!)}>{finishLabel(e)}</button>}
  </article>;
}

function PlayerCount({total}: {total:number}) {
  const counter = React.useRef<HTMLElement>(null);
  const [range,setRange] = React.useState("");
  React.useLayoutEffect(() => {
    const grid = counter.current?.closest(".fl-grid");
    const rows = grid?.querySelector(".fl-rows");
    const axis = grid?.querySelector(".fl-dates");
    if (!grid || !rows || !axis || !window.ResizeObserver) {
      setRange("");
      return;
    }
    // The pinned axis offsets the top of the list. A row can have several stacked periods.
    function rowAt(list: HTMLCollection, y: number) {
      let a = 0, b = list.length;
      while (a < b) {
        const mid = Math.floor((a+b)/2);
        if ((list[mid] as HTMLElement).offsetTop <= y) a = mid + 1;
        else b = mid;
      }
      return a;
    }
    const people = rows.getElementsByClassName("fl-person");
    const measure = () => {
      const top = grid.scrollTop;
      const bottom = top + grid.clientHeight - axis.clientHeight;
      const start = rowAt(people,Math.max(0,top));
      const end = rowAt(people,bottom - 1);
      setRange(start > 1 || end < total ? (start === end ? start : start + "–" + end) + " из " : "");
    };
    const resize = () => {
      grid.toggleAttribute("data-scrollable", grid.scrollHeight > grid.clientHeight);
      measure();
    };
    const observer = new ResizeObserver(resize);
    observer.observe(grid);
    observer.observe(rows);
    grid.addEventListener("scroll",measure,{passive:true});
    resize();
    return () => {
      observer.disconnect();
      grid.removeEventListener("scroll",measure);
      grid.removeAttribute("data-scrollable");
    };
  },[total]);
  return <small ref={counter}>{range}{total}</small>;
}

function Month({events, selected, choose, today, time, filters, setFilters, finish}: {
  events: Event[]; selected: number; choose: (day: number) => void; today: number; time: number;
  filters: Filters; setFilters: (next: Filters) => void;
  finish?: (id: string) => void;
}) {
  const {filter, kind, phase, sort} = filters;
  const [expanded,setExpanded] = React.useState(false);
  const extra = Number(phase !== "all") + Number(sort !== "priority");
  const toolsId = React.useId();
  const calendar = React.useRef<HTMLDivElement>(null);
  const agenda = React.useRef<HTMLDivElement>(null);
  const focusDay = React.useRef(false);
  const first = month(selected), until = month(first,1);
  const query = filter.toLocaleLowerCase("ru").trim().replace(/^#/, "");
  const forDay = phase === "day" ? selected : null;
  const filtered = React.useMemo(() => events.filter(e =>
    (kind === "all" || kind === e.kind) && (e.name.toLocaleLowerCase("ru").includes(query) ||
      e.staffTag?.includes(query)) && (phase === "all" || phase === "day" || phase === phaseOf(e,time) ||
      (phase === "open" && e.end === null))), [events, kind, query, phase, time]);
  const {days, players} = React.useMemo(() => monthEntries(filtered,first,time,sort,forDay),
    [filtered,first,time,sort,forDay]);
  const matches = days.filter(d => d.list.length > 0);
  const [selection,setPicked] = React.useState<Event>();
  const chosen = sort === "priority" ? days[(selected - first) / DAY].list :
    players.flatMap(player => player.entries.filter(x => inPeriod(x.event,selected,selected+DAY)).map(x=>x.event));
  // Reloads replace every object. Resolve selection against the new feed, never reuse stale actions.
  const picked = selection && chosen.find(e => e === selection || (selection.reviewId
    ? e.reviewId === selection.reviewId
    : e.name === selection.name && e.kind === selection.kind && e.start === selection.start &&
      e.staffTag === selection.staffTag && e.history === selection.history));
  const ordered = picked && chosen.includes(picked) ? [picked,...chosen.filter(e => e !== picked)] : chosen;
  const afkCount = chosen.filter(e => e.kind === "afk").length;
  const prev = matches.filter(d => d.day < selected).pop();
  const next = matches.find(d => d.day > selected);
  const filtering = Boolean(query || kind !== "all" || phase !== "all");
  function changeFilters(update:Partial<Filters>) {
    setPicked(undefined);
    setFilters({...filters,...update});
  }
  const track = { "--days":days.length } as React.CSSProperties;
  function revealDate() {
    const grid = calendar.current;
    const dateButton = grid?.querySelector<HTMLButtonElement>('[data-day][aria-pressed="true"]');
    if (!grid || !dateButton) return;
    if (focusDay.current) {
      dateButton.focus({preventScroll:true});
      focusDay.current = false;
    }
    const labelWidth = grid.querySelector(".fl-label")?.getBoundingClientRect().width || 0;
    const bounds = grid.getBoundingClientRect();
    const cell = dateButton.getBoundingClientRect();
    if (cell.left < bounds.left+labelWidth || cell.right > bounds.left+grid.clientWidth) {
      grid.scrollLeft += cell.left + cell.width/2 - bounds.left - (grid.clientWidth+labelWidth)/2;
    }
  }
  React.useLayoutEffect(revealDate, [selected, selection, expanded]);
  React.useLayoutEffect(() => {
    if (calendar.current) calendar.current.scrollTop = 0;
  }, [first,filters,forDay]);
  React.useLayoutEffect(() => {
    if (agenda.current) agenda.current.scrollTop = 0;
  }, [selected,filters,selection]);
  function selectDay(day: number, entry?:Event) {
    setPicked(entry);
    choose(day);
    if (agenda.current) agenda.current.scrollTop = 0;
  }
  function handleKey(e: React.KeyboardEvent, day: number) {
    const step: Record<string,number> = {ArrowLeft:-1, ArrowRight:1, ArrowUp:-7, ArrowDown:7};
    if (!Object.hasOwn(step,e.key)) return;
    e.preventDefault();
    focusDay.current = true;
    setPicked(undefined);
    choose(day + step[e.key]*DAY);
  }
  function selectPeriod(e:Event) {
    selectDay(inPeriod(e,selected,selected+DAY) ? selected :
      inPeriod(e,today,today+DAY) && month(today) === first ? today : Math.max(first,dayOf(e.start)), e);
  }
  function selectPlayer(player:PlayerLine) {
    const records = player.entries;
    const index = records.findIndex(x=>x.event === picked);
    const next = index >= 0 ? records[(index+1)%records.length] :
      records.find(x=>inPeriod(x.event,selected,selected+DAY)) ?? records[0];
    selectPeriod(next.event);
    if (next.event === picked) revealDate();
  }
  function scrollToDate() {
    setPicked(undefined);
    choose(today);
    if (selected === today) revealDate();
  }
  return <div className="fl-calendar fl-box">
    <div className="fl-toolbar">
      <div className="fl-nav">
        <h2>{fmt(first, {month:"long",year:"numeric"}).replace(/ г\.$/,"")}</h2>
        <button aria-label="Предыдущий месяц" onClick={() => choose(month(first,-1))}><Icon name="prev" /></button>
        <button onClick={scrollToDate}>Сегодня</button>
        <button aria-label="Следующий месяц" onClick={() => choose(until)}><Icon name="next" /></button>
        <button className="fl-options" aria-label="Фильтры и сортировка" aria-controls={toolsId}
          aria-expanded={expanded} onClick={()=>setExpanded(!expanded)}>
          <Icon name="filter"/>{extra > 0 && <b>{extra}</b>}
        </button>
      </div>
      <div className="fl-kinds" role="group" aria-label="Тип отсутствия">
        {(["all","leave","afk"] as const).map(key => <button key={key} aria-pressed={kind===key}
          className={"fl-"+key} onClick={() => changeFilters({kind:key})}>
          {key==="all" ? "Все" : key==="leave" ? "Отпуск" : "АФК"}
        </button>)}
      </div>
      <label className="fl-search"><Icon name="search"/><input type="search" aria-label="Поиск по имени"
        placeholder="Ник, ID" value={filter} onChange={e => changeFilters({filter:e.target.value})}/></label>
      <div className="fl-refine" id={toolsId} data-open={expanded}>
        <label data-active={phase !== "all"}><Icon name="filter"/>
          <select aria-label="Статус отсутствия" value={phase}
            onChange={e=>changeFilters({phase:e.target.value as Filters["phase"]})}>
            {Object.entries(phases).map(([key,title])=><option key={key} value={key}>
              {key === "day" ? "На " + briefDate(selected) : title}
            </option>)}
          </select>
        </label>
        <label data-active={sort !== "priority"}><Icon name="sort"/>
          <select aria-label="Сортировка игроков" value={sort}
            onChange={e=>changeFilters({sort:e.target.value as Filters["sort"]})}>
            {Object.entries(sorts).map(([key,title])=><option key={key} value={key}>{title}</option>)}
          </select>
        </label>
        {(filtering || extra > 0) && <button aria-label="Сбросить все настройки графика" title="Сбросить фильтры и сортировку"
          onClick={()=>changeFilters(defaults)}><Icon name="close"/></button>}
      </div>
    </div>
    <section className="fl-month" aria-label="Календарь отпусков">
      <div className="fl-grid" ref={calendar} style={track}>
        <div className="fl-board">
          <div className="fl-dates">
            <div className="fl-label"><strong>Игроки</strong><PlayerCount total={players.length}/></div>
            <div className="fl-axis">
              {days.map(({day,list}) => <button key={day} aria-pressed={day === selected}
                data-day={local(day).getUTCDate()} data-weekend={local(day).getUTCDay()%6 === 0}
                aria-current={day === today ? "date" : undefined} onClick={() => selectDay(day)}
                onKeyDown={e => handleKey(e,day)} tabIndex={day === selected ? 0 : -1}
                aria-label={dayName(day) + (list.length ? ", " + list.map(x => nameOf(x) + " " + x.name).join(", ") : ", нет записей")}
                title={dayName(day) + (list.length ? " · " + list.length : "")}>
                <span>{weekdays[(local(day).getUTCDay()+6)%7]}</span>
                <b>{local(day).getUTCDate()}</b>
              </button>)}
            </div>
          </div>
          {players.length > 0 && <div className="fl-rows">
            <div className="fl-backdrop" aria-hidden="true">
              {days.map(({day}) => <i key={day} data-weekend={local(day).getUTCDay()%6 === 0}
                data-selected={day === selected}/>)}
            </div>
            {players.map(player => {
              const single = player.entries.length === 1 ? player.entries[0].event : undefined;
              return <div key={player.key} className="fl-person" data-highlight={player.entries.some(x => x.event === picked)}>
                <button className="fl-label" onClick={()=>selectPlayer(player)}
                  title={player.entries.map(x=>x.event.name + " · " + period(x.event)).join("\n")}>
                  <span><bdi>{player.label}</bdi>{player.tag && <small>#{player.tag}</small>}</span>
                  <small>{single ? shortRange(single) : player.entries.map(x=>briefDate(x.event.start)).join(", ")}</small>
                </button>
                <div className="fl-track">
                  {player.entries.map(({event:e,left,right,lane,before,after},i) =>
                    <button className={"fl-bar fl-"+e.kind} key={i} data-before={before} data-after={after}
                      data-phase={phaseOf(e,time)} data-span={right-left} data-marked={picked===e}
                      style={{gridColumn:(left+1)+" / "+(right+1), gridRow:lane+1}}
                      title={e.name+" · "+nameOf(e)+" · "+period(e)}
                      aria-label={nameOf(e)+" · "+e.name+" · "+period(e)}
                      onClick={()=>selectPeriod(e)}>
                      {right-left >= 4 ? <span>{rangeCaption(e)}</span> :
                        e.kind === "afk" ? <Icon name="clock"/> :
                        right-left === 1 ? <Icon name="day"/> :
                        <span>{left+1}–{right}</span>}
                    </button>)}
                </div>
              </div>;
            })}
          </div>}
        </div>
      </div>
    </section>
    <section className="fl-rail" aria-label="Отсутствия за день">
      <div className="fl-agenda-head">
        <div className="fl-day-links">
          <button disabled={!prev} onClick={()=>prev && selectDay(prev.day)} aria-label="Предыдущий день с записями"
            title={prev ? dayName(prev.day) : undefined}><Icon name="prev"/></button>
          <h2>{dayName(selected)}</h2>
          <button disabled={!next} onClick={()=>next && selectDay(next.day)} aria-label="Следующий день с записями"
            title={next ? dayName(next.day) : undefined}><Icon name="next"/></button>
        </div>
        <div className="fl-meta fl-counts">
          {chosen.length > 0 && <small>За день</small>}
          {chosen.length > afkCount && <b className="fl-leave">Отпуск · {chosen.length - afkCount}</b>}
          {afkCount > 0 && <b className="fl-afk">АФК · {afkCount}</b>}
          <small>МСК</small>
        </div>
      </div>
      <div className="fl-agenda" ref={agenda} aria-live="polite" data-picked={!!picked && chosen.includes(picked)}>
        {!chosen.length && <div className="fl-empty">
          {!matches.length ? query ? "По этому имени записей нет." : filtering ?
            "В этом месяце совпадений нет." : "В этом месяце отпусков и АФК нет." :
            filtering ? "На выбранную дату совпадений нет." : "На этот день отпусков и АФК нет."}
          {filtering && !matches.length &&
            <button className="fl-reset" onClick={()=>changeFilters(defaults)}>Сбросить фильтры</button>}
        </div>}
        {ordered.map((e,i) => <EventDetail key={i} event={e} time={time} finish={finish}/>)}
      </div>
    </section>
  </div>;
}

function Archive({retry}: {retry: () => void}) {
  const [items, setItems] = React.useState<ArchiveItem[]>();
  const [error, setError] = React.useState("");
  const [uncertain, setUncertain] = React.useState(false);
  const [filter, setFilter] = React.useState("");
  const [limit, setLimit] = React.useState(24);
  React.useEffect(() => {
    const c = new AbortController();
    request<{items: ArchiveItem[]}>(STAFF + "/archive", c.signal)
      .then(data => { if (!c.signal.aborted) setItems(data.items); })
      .catch(e => { if (!c.signal.aborted) setError(errorText(e)); });
    return () => c.abort();
  }, []);
  if (error) return <p role="alert">{error} <button onClick={retry}>Обновить</button></p>;
  if (!items) return <p role="status">Загружаем архив…</p>;
  const found = items.filter(x => (!uncertain || !x.event || x.event.uncertain)
    && (x.name + " " + x.text).toLowerCase().includes(filter.toLowerCase().trim()));
  return <>
    <div className="fl-controls">
      <label className="fl-search"><Icon name="search"/><input type="search" placeholder="Имя или текст сообщения"
        aria-label="Поиск по архиву" value={filter} onChange={e => { setFilter(e.target.value); setLimit(24); }} /></label>
      <button aria-pressed={uncertain} onClick={() => { setUncertain(!uncertain); setLimit(24); }}>Нужно уточнить</button>
    </div>
    {!found.length && <p className="fl-empty">Подходящих сообщений нет.</p>}
    {found.slice(0, limit).map(x => <article className="fl-box fl-record" key={x.id}>
      <div className="fl-line"><strong>{x.name}</strong><small>{date(x.ts)} · {clock(x.ts)} МСК</small></div>
      {(!x.event || x.event.uncertain) && <b className="fl-flag">Нужно уточнить</b>}
      {x.event && <p>{nameOf(x.event)} · {period(x.event)}</p>}
      {x.text && <p className="fl-note">{x.text}</p>}
      {x.files.map(file => <a key={file.id} target="_blank" rel="noopener noreferrer"
        href={STAFF + "/archive/" + encodeURIComponent(x.id) + "/" + encodeURIComponent(file.id)}>
        <Icon name="file"/>{file.name}</a>)}
    </article>)}
    {found.length > limit && <button onClick={() => setLimit(limit + 24)}>Показать ещё</button>}
  </>;
}

function Requests({rows, owner, review, change, time, view = "queue", setView}: {
  rows: Leave[]; owner: string; review: boolean; change?: (action: Action) => void; time: number;
  view?: ReviewView; setView?: (view: ReviewView) => void;
}) {
  const query = new URLSearchParams(window.location.search);
  const ids = review && view === "queue" && change && query.get("tab") === "review" ? query.getAll("request") : [];
  const linked = ids.length === 1 && ids[0] ? ids[0] : null;
  const currentList = review && view === "active";
  const sorted = rows.filter(r => {
    if (!review) return true;
    if (view === "active") return active(r, time);
    if (view === "queue") return state(r, time) === "pending";
    return !active(r, time) && state(r, time) !== "pending" && (r.kind === "leave" || Boolean(r.closed_by));
  });
  const match = sorted.find(r => r.id === linked);
  const selected = match?.user_id !== owner ? match : undefined;
  sorted.sort((a, b) => Number(b === selected) - Number(a === selected) ||
    Number(open(b, time)) - Number(open(a, time)) ||
    (currentList ? (a.ends_at ?? Infinity) - (b.ends_at ?? Infinity) : 0) ||
    (open(a, time) ? a.starts_at - b.starts_at : b.starts_at - a.starts_at));
  return <>
    {review && setView && <div className="fl-controls fl-review-views">
      <button aria-pressed={view === "queue"} onClick={() => setView("queue")}>Ждут решения</button>
      <button aria-pressed={view === "active"} onClick={() => setView("active")}>Действующие</button>
      <button aria-pressed={view === "past"} onClick={() => setView("past")}>Рассмотренные</button>
    </div>}
    {linked && !match && <p className="fl-feedback" role="status">
      Заявки по ссылке больше нет в очереди. Проверь «Действующие» или «Рассмотренные».
    </p>}
    {!sorted.length && <p className="fl-empty">{!review ? "У тебя пока нет заявок." :
      view === "active" ? "Сейчас никто не в отпуске и не на АФК." : "В этом списке пока нет заявок."}</p>}
    {sorted.map(r => <article className="fl-box fl-record" data-active-list={currentList} key={r.id} aria-current={selected === r ? "true" : undefined}>
      {selected === r && <small className="fl-linked">Заявка по ссылке</small>}
      <div className="fl-line">
        <strong>{review ? r.name + " · #" + r.static_id : nameOf(r)}</strong>
        <b className="fl-flag" data-current={active(r, time)}>{statusLabel(r, time)}</b>
      </div>
      <p>{review && !currentList && nameOf(r) + " · "}{period(asEvent(r))} (МСК)</p>
      {!currentList && open(r, time) && <strong>{r.ends_at ? returnTime(r.ends_at) :
        review ? "Без даты возврата" : returnTime(null)}</strong>}
      {!currentList && r.kind === "leave" && open(r, time) && <small>{gatheringRule}</small>}
      {(r.reason || r.comment) && (currentList ?
        <details><summary>Подробности заявки</summary><RequestNotes row={r}/></details> : <RequestNotes row={r}/>)}
      {r.closed_by && r.closed_at && <small className="fl-closed">
        Завершено руководством · {date(r.closed_at)} в {clock(r.closed_at)} МСК
        {review && /^\d{1,20}$/.test(r.closed_by) &&
          <a href={"https://discord.com/users/" + r.closed_by} target="_blank" rel="noopener noreferrer">
            {r.closed_by === owner ? "Ты" : "Discord · " + r.closed_by}</a>}
      </small>}
      {["blocked", "failed"].includes(r.dm_status ?? "") && <small>Уведомление в Discord не доставлено.</small>}
      {review && active(r,time) && r.user_id !== owner && change &&
        <button className="fl-stop" onClick={() => change({kind:"staffFinish",row:r})}>{finishLabel(r)}</button>}
      {review && active(r,time) && r.user_id === owner && <small>Завершить своё отсутствие можно в «Моих заявках».</small>}
      {review && state(r, time) === "pending" && (r.user_id === owner
        ? <small>Твою заявку рассматривает другой руководитель.</small>
        : <button disabled={!change} className="fl-primary" onClick={() => change?.({kind: "decision", row: r})}>Рассмотреть</button>)}
      {!review && r.user_id === owner && open(r, time) &&
        <button disabled={!change} onClick={() => change?.({kind: "finish", row: r})}>
          {active(r, time) ? "Я вернулся" : "Отменить заявку"}</button>}
    </article>)}
  </>;
}

function RequestNotes({row}: {row: Leave}) {
  return <>
    {row.reason && <p className="fl-note"><small>Причина</small>{row.reason}</p>}
    {row.comment && <p className="fl-note"><small>Комментарий руководства</small>{row.comment}</p>}
  </>;
}

function Schedule({start, end, choose, precise = false}: {
  start: number; end: number | null; precise?: boolean; choose?: (day: number, last: boolean) => void;
}) {
  const [shown, setShown] = React.useState(month(start));
  const [last, setLast] = React.useState(false);
  const firstDay = dayOf(start);
  const finalDay = end === null ? null : dayOf(end - (precise ? 0 : 1));
  const until = month(shown, 1);
  const offset = (local(shown).getUTCDay() + 6) % 7;
  const today = dayOf(now());
  const editingLast = last && end !== null;
  React.useEffect(() => {
    if (end === null) setLast(false);
  }, [end]);
  function pick(day: number) {
    const asLast = editingLast && day >= firstDay;
    choose?.(day, asLast);
    setLast(!asLast && end !== null);
  }
  return <section className="fl-schedule" aria-label="Срок отпуска">
    {choose && <div className="fl-bounds">
      <button type="button" aria-pressed={!editingLast} onClick={() => {setLast(false); setShown(month(start));}}>
        Первый день <b>{date(firstDay)}</b>
      </button>
      <button type="button" aria-pressed={editingLast} disabled={!end}
        onClick={() => {setLast(true); setShown(month(finalDay ?? start));}}>
        {precise ? "День возврата" : "Последний день"} <b>{finalDay ? date(finalDay) : "Бессрочно"}</b>
      </button>
    </div>}
    <div className="fl-nav">
      <button type="button" aria-label="Предыдущий месяц" disabled={choose ? shown <= month(today) : shown <= month(start)}
        onClick={() => setShown(month(shown, -1))}><Icon name="prev"/></button>
      <strong>{fmt(shown, {month:"long", year:"numeric"}).replace(/ г\.$/, "")}</strong>
      <button type="button" aria-label="Следующий месяц" disabled={!choose && finalDay !== null && finalDay < until}
        onClick={() => setShown(until)}><Icon name="next"/></button>
    </div>
    <div className="fl-mini" key={shown}>
      {weekdays.map(item => <small key={item}>{item}</small>)}
      {Array.from({length:offset}, (_,i) => <i key={i}/>)}
      {Array.from({length:(until - shown) / DAY}, (_,i) => {
        const day = shown + i * DAY;
        const inRange = day >= firstDay && (finalDay === null || day <= finalDay);
        const className = day === firstDay || day === finalDay ? "fl-edge" : inRange ? "fl-range" : "";
        return choose ? <button type="button" key={day} className={className} aria-label={date(day)}
          disabled={day < today} aria-pressed={inRange} onClick={() => pick(day)}>{i+1}</button>
          : <span key={day} className={className}>{i+1}</span>;
      })}
    </div>
    <div className="fl-summary" aria-live="polite">
      {choose && end !== null && !precise && <small>Последний день входит в отпуск целиком.</small>}
      {end !== null && end <= Math.max(start, now())
        ? <strong>Выбери время возврата в будущем и позже начала.</strong>
        : <strong>{end === null && !choose ? "Без даты возврата" : returnTime(end)}</strong>}
    </div>
  </section>;
}

function Form({action, selected, submit, close, busy, error}: {
  action: Action; selected: number; submit: (url: string, body: object, success: string) => void;
  close: () => void; busy: boolean; error: string;
}) {
  const dialog = React.useRef<HTMLDialogElement>(null);
  const [start, setStart] = React.useState(Math.max(dayOf(now()), selected));
  const [end, setEnd] = React.useState(start);
  const [noEnd, setNoEnd] = React.useState(false);
  const [returnAt, setReturnAt] = React.useState("");
  const [hours, minutesOfHour] = returnAt.split(":").map(Number);
  const endsAt = noEnd ? null : end + (returnAt ? hours * 3600 + minutesOfHour * 60 : DAY);
  const [minutes, setMinutes] = React.useState(40);
  const [note, setNote] = React.useState("");
  const [approve, setApprove] = React.useState<boolean>();
  const [validation, setValidation] = React.useState("");
  const row = "row" in action ? action.row : null;
  const title = {leave: "Оформить отпуск", afk: "Отойти до 3 часов", decision: "Решение по заявке",
    staffFinish: row && finishLabel(row) + "?",
    finish: row && active(row, now()) ? "Завершить отсутствие?" : "Отменить заявку?"}[action.kind];
  const confirm = {leave: "Отправить заявку", afk: "Отойти на " + minutes + " мин", decision: "Подтвердить решение",
    staffFinish: "Завершить сейчас",
    finish: row && active(row, now()) ? "Я вернулся" : "Да, отменить"}[action.kind];
  React.useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  function save(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    const t = now();
    switch (action.kind) {
      case "afk":
        return submit(ME, {kind: "afk", availability: "away", starts_at: t, ends_at: t + minutes * 60},
          "АФК подтверждено. " + returnTime(t + minutes * 60) + ".");
      case "leave": {
        if (start < dayOf(t) || (endsAt !== null && (!Number.isFinite(endsAt) || endsAt <= Math.max(t, start)))) {
          setValidation("Начни с сегодняшнего дня или позже. Возврат должен быть в будущем и позже начала."); return;
        }
        if (!note.trim()) { setValidation("Укажи причину отпуска."); return; }
        return submit(ME, {kind: "leave", starts_at: start, ends_at: endsAt, availability: "away", reason: note.trim()},
          "Заявка отправлена руководству.");
      }
      case "staffFinish":
        return submit(STAFF + "/" + action.row.id + "/finish", {revision: action.row.revision},
          action.row.name + (action.row.kind === "leave" ? " · отпуск завершён." : " · АФК завершено.") +
          " Уведомление в очереди на отправку в Discord.");
      case "finish":
        return submit(ME + "/" + action.row.id + "/finish", {revision: action.row.revision},
          active(action.row, t) ? "С возвращением!" : "Заявка отменена.");
      case "decision":
        if (approve === undefined) { setValidation("Выбери решение."); return; }
        return submit(STAFF + "/" + action.row.id + "/decision",
          {revision: action.row.revision, approve, comment: note.trim()}, approve ? "Отпуск одобрен." : "Заявка отклонена.");
    }
  }
  return <dialog className="fl-dialog" aria-labelledby="fl-title" ref={dialog}
    onCancel={e => {e.preventDefault(); if (!busy) close();}}>
    <form onSubmit={save} onChange={() => setValidation("")}>
      <div className="fl-line"><h2 id="fl-title">{title}</h2>
        <button type="button" aria-label="Закрыть" disabled={busy} onClick={close}><Icon name="close" /></button></div>
      <fieldset disabled={busy}>
        {row && <div>
          <strong>{row.name} · #{row.static_id} · {nameOf(row)}</strong><p>{period(asEvent(row))} (МСК)</p>
          {action.kind === "staffFinish" && <div className="fl-stop-info">
            <p>Статус снимется сразу. Освобождение на уже начавшихся сборах сохранится.</p>
            <small>Бот попробует отправить игроку личное сообщение в Discord.{row.kind === "leave" &&
              " Отметка INACTIVE исчезнет при синхронизации ника."}</small>
          </div>}
          {action.kind === "decision" && <>
            <Schedule start={row.starts_at} end={row.ends_at}/>
            <small>{gatheringRule}</small>
            <p className="fl-note"><small>Причина</small>{row.reason}</p>
          </>}
        </div>}
        {action.kind === "afk" && <>
          <p>Без согласования и смены ника. Отсчёт начнётся после подтверждения.</p>
          <div className="fl-choices">{durations.map(n => <button type="button" key={n} aria-pressed={n === minutes}
            onClick={() => setMinutes(n)}>{n < 60 ? n + " мин" : n === 90 ? "1 ч 30 мин" : n / 60 + " ч"}</button>)}</div>
          <strong aria-live="polite">{returnTime(now() + minutes * 60)}</strong>
          <small>АФК освобождает от сбора, только если оформлено до объявления и действует на начало сбора.</small>
        </>}
        {action.kind === "leave" && <>
          <Schedule start={start} end={endsAt} precise={Boolean(returnAt) && !noEnd} choose={(day, last) => {
            if (!last) setStart(day);
            setEnd(day); setValidation("");
          }}/>
          <div className="fl-end-options">
            <label className="fl-toggle"><input type="checkbox" checked={noEnd} onChange={() => setNoEnd(!noEnd)} />
              Без даты окончания</label>
            {!noEnd && <label>Своё время возврата (МСК)
              <input type="time" value={returnAt} onChange={e => setReturnAt(e.target.value)}/>
            </label>}
          </div>
          {noEnd && <small>Напомним о возврате в Discord раз в 14 дней.</small>}
          <small className="fl-compact-policy">{policy}</small>
          <small>{gatheringRule}</small>
        </>}
        {action.kind === "decision" && <div className="fl-choices">
          <button type="button" aria-pressed={approve === true} onClick={() => {setApprove(true); setValidation("");}}>Одобрить</button>
          <button type="button" aria-pressed={approve === false} onClick={() => {setApprove(false); setValidation("");}}>Отклонить</button>
        </div>}
        {["leave", "decision"].includes(action.kind) && <label>
          {action.kind === "leave" ? "Причина" : "Комментарий для участника"}
          <textarea value={note} rows={3} onChange={e => setNote(e.target.value)} required={action.kind === "leave"}
            maxLength={action.kind === "leave" ? 500 : 300} />
          <small>{action.kind === "leave" ? "Причину увидит только руководство." : "Можно оставить пустым."}</small>
        </label>}
      </fieldset>
      {(validation || error) && <div role="alert">{validation || error}</div>}
      <div className="fl-controls">
        <button type="button" disabled={busy} onClick={close}>Назад</button>
        <button className="fl-primary" disabled={busy} type="submit">{busy ? "Сохраняем…" : confirm}</button>
      </div>
    </form>
  </dialog>;
}

export default function FamilyLeavePage() {
  const [time, setTime] = React.useState(now);
  const [selected, setSelected] = React.useState(dayOf(time));
  const [filters,setFilters] = React.useState<Filters>(defaults);
  const [reviewView,setReviewView] = React.useState<ReviewView>("queue");
  const [tab, setTab] = React.useState<Tab>(() => {
    const requested = new URLSearchParams(window.location.search).get("tab");
    return requested === "mine" || requested === "review" || requested === "archive" ? requested : "calendar";
  });
  const [feed, setFeed] = React.useState<Feed>();
  const [version, setVersion] = React.useState(0);
  const [loading, setLoading] = React.useState(true);
  const [action, setAction] = React.useState<Action>();
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState("");
  const [success, setSuccess] = React.useState("");
  const [conflict, setConflict] = React.useState("");
  const feedback = React.useRef<HTMLDivElement>(null);
  React.useEffect(() => {
    const node = feedback.current;
    if (!node || loading) return;
    const box = node.getBoundingClientRect();
    if (box.top < 110 || box.bottom > window.innerHeight) node.scrollIntoView({block:"center"});
  }, [success, conflict, loading]);
  const posting = React.useRef<AbortController | null>(null);
  const today = dayOf(time);
  const since = month(selected) < today - 89 * DAY ? month(selected) : 0;
  const reload = () => setVersion(n => n + 1);

  React.useEffect(() => {
    const timer = window.setInterval(() => setTime(now()), 30000);
    return () => {window.clearInterval(timer); posting.current?.abort();};
  }, []);
  React.useEffect(() => {
    const c = new AbortController();
    setLoading(true);
    setError("");
    load(since, c.signal).then(result => {
      if (!c.signal.aborted) {
        setFeed(result);
        setTab(t => (!result.staff && (t === "review" || t === "archive")) ||
          (!result.calendar.mine && t === "mine") ? "calendar" : t);
      }
    }).catch(e => {
      if (!c.signal.aborted) { setFeed(undefined); setError(errorText(e)); }
    }).finally(() => { if (!c.signal.aborted) setLoading(false); });
    return () => c.abort();
  }, [since, version]);

  // An open page may outlive a role or an account. Revalidate on return and
  // while visible. Ignore obsolete reads after navigation or a mutation.
  React.useEffect(() => {
    if (!feed || loading || busy) return;
    let c: AbortController | undefined;
    async function check() {
      if (!feed || document.hidden || posting.current || c) return;
      c = new AbortController();
      try {
        const renewed = await load(since, c.signal);
        if (c.signal.aborted || posting.current) return;
        if (renewed.calendar.user_id !== feed.calendar.user_id) {
          throw new ApiError(403, "Вход выполнен под другим аккаунтом. Обнови страницу.");
        }
        if ((feed.staff && !renewed.staff) || (feed.calendar.mine && !renewed.calendar.mine)) {
          setAction(undefined); setTab("calendar"); setError("Права изменились. Доступные разделы обновлены.");
        } else if (action && "row" in action) {
          const rows = action.kind === "finish" ? renewed.calendar.mine : renewed.staff;
          if (!rows?.some(r => r.id === action.row.id && r.revision === action.row.revision && open(r, now()))) {
            setAction(undefined); setError("Статус заявки уже изменился. Проверь обновлённый список.");
          }
        }
        setFeed(renewed);
      } catch (e) {
        if (c.signal.aborted || posting.current) return;
        setAction(undefined); setFeed(undefined); setError(errorText(e));
      } finally { c = undefined; }
    }
    const interval = window.setInterval(check, 60000);
    window.addEventListener("focus", check);
    document.addEventListener("visibilitychange", check);
    return () => {
      c?.abort(); window.clearInterval(interval);
      window.removeEventListener("focus", check);
      document.removeEventListener("visibilitychange", check);
    };
  }, [feed, loading, busy, since, action]);

  // Only the staff projection has trusted request IDs. Never match an action by display name.
  const events = React.useMemo(() => feed ? [
    ...(feed.staff ?? feed.calendar.items).filter(r => r.status === "approved" || r.status === "finished")
      .map(r => feed.staff ? {...asEvent(r), staffTag:r.static_id,
        reviewId:r.user_id !== feed.calendar.user_id && r.status === "approved" ? r.id : undefined} : asEvent(r)),
    ...feed.history.map(r => ({...r, history: true})),
  ] : [], [feed]);
  const mine = feed?.calendar.mine?.filter(r => r.user_id === feed.calendar.user_id);
  const upcoming = mine?.filter(r => open(r, time)).sort((a,b) => a.starts_at - b.starts_at) ?? [];
  const pending = feed?.staff?.filter(r => state(r, time) === "pending").length ?? 0;
  const locked = !feed || loading || busy || feed.profile.shadow_mode;
  function begin(value: Action) {
    if (locked) return;
    setSuccess(""); setConflict(""); setError(""); setAction(value);
  }
  function finishOther(id: string) {
    const row = feed?.staff?.find(r => r.id === id);
    if (row && row.user_id !== feed?.calendar.user_id && active(row,now())) begin({kind:"staffFinish",row});
    else { setConflict("Статус уже изменился. Список обновлён."); reload(); }
  }
  async function submit(url: string, body: object, message: string) {
    if (!feed || locked || posting.current) return;
    const c = new AbortController();
    posting.current = c;
    setBusy(true);
    setError("");
    try {
      if (action?.kind === "decision" || action?.kind === "staffFinish") {
        const latest = await request<Calendar>(STAFF, c.signal);
        if (!latest.can_review || latest.user_id !== feed.calendar.user_id) {
          throw new ApiError(403, "Права изменились. Обнови страницу.");
        }
        const actual = latest.items.find(r => r.id === action.row.id);
        if (!actual || actual.user_id !== action.row.user_id || actual.user_id === latest.user_id ||
            actual.revision !== action.row.revision || actual.static_id !== action.row.static_id ||
            actual.kind !== action.row.kind || (action.kind === "decision"
              ? state(actual, now()) !== "pending" : !active(actual,now()))) {
          throw new ApiError(409, action.kind === "decision" ?
            "Заявка изменилась или уже рассмотрена. Решение не отправлено." :
            "Статус уже изменился. Команда завершения не отправлена.");
        }
        if (c.signal.aborted) return;
      }
      await request(url, c.signal, {csrf: feed.profile.csrf_token, body});
      if (c.signal.aborted) return;
      setAction(undefined);
      setSuccess(message);
      setTime(now());
      if (action?.kind !== "decision" && action?.kind !== "staffFinish") setTab("mine");
      reload();
    } catch (e) {
      if (c.signal.aborted) return;
      if (denied(e)) {
        setAction(undefined); setFeed(undefined);
      } else if (e instanceof ApiError && [404, 409].includes(e.status) && action && "row" in action) {
        setAction(undefined); setConflict(errorText(e) + " Список обновлён."); reload(); return;
      } else if (e instanceof ApiError && e.status === 409 && /пересек/i.test(e.message)) {
        setError("На это время уже есть заявка. Выбери другие даты или отмени запись в разделе «Мои заявки».");
        return;
      }
      setError(errorText(e));
    } finally {
      if (!c.signal.aborted) { setBusy(false); posting.current = null; }
    }
  }
  const tabs: [Tab, string][] = [["calendar", "Календарь"]];
  if (mine) tabs.push(["mine", "Мои заявки"]);
  if (feed?.staff) tabs.push(["review", "На рассмотрении"], ["archive", "Архив"]);
  return <section className="fl-page">
    <LeaveHeader mine={Boolean(mine)} locked={locked} busy={busy || loading} begin={begin}
      refresh={() => {setSuccess(""); reload();}}/>
    {error && !action && <div role="alert">{error} <button onClick={reload}>Повторить</button></div>}
    {success && <div ref={feedback} role="status" className="fl-feedback">{success}</div>}
    {conflict && <div ref={feedback} role="alert">{conflict}</div>}
    {loading && <p role="status">Обновляем календарь…</p>}
    {feed && !loading && <>
      {feed.profile.shadow_mode && <p className="fl-feedback">Доступен только просмотр.</p>}
      {feed.warning && <p role="alert">{feed.warning} <button onClick={reload}>Повторить</button></p>}
      {tab === "calendar" && upcoming.map(r => <div key={r.id} className="fl-personal fl-feedback">
        <div title={period(asEvent(r))}><strong>{statusLabel(r, time)}</strong>
          <small>{mySchedule(r, time)}</small></div>
        <button disabled={locked} onClick={() => begin({kind: "finish", row: r})}>
          {active(r, time) ? "Я вернулся" : "Отменить заявку"}</button>
      </div>)}
      <nav className="fl-tabs" aria-label="Разделы отпусков">
        {tabs.map(([key, label]) => <button aria-pressed={tab === key} key={key}
          onClick={() => {setTab(key); setSuccess(""); setError(""); setConflict("");}}>
          {key === "review" || key === "mine" ? <>
            <span className="fl-full">{label}</span>
            <span className="fl-short" aria-hidden="true">{key === "review" ? "Проверка" : "Мои"}</span>
          </> : label}{key === "review" && pending > 0 && <b>{pending}</b>}
        </button>)}
      </nav>
      {tab === "calendar" && <Month events={events} selected={selected} choose={setSelected} today={today} time={time}
        filters={filters} setFilters={setFilters} finish={feed.staff && !locked ? finishOther : undefined}/>}
      {tab === "mine" && mine && <Requests rows={mine} owner={feed.calendar.user_id} review={false}
        time={time} change={locked ? undefined : begin}/>}
      {tab === "review" && feed.staff && <Requests rows={feed.staff} view={reviewView} setView={setReviewView}
        owner={feed.calendar.user_id} review time={time} change={locked ? undefined : begin}/>}
      {tab === "archive" && feed.staff && <Archive retry={reload}/>}
      {action && <Form action={action} selected={selected} close={() => {setAction(undefined); setError("");}}
        busy={busy} submit={submit} error={error}/>}
    </>}
  </section>;
}

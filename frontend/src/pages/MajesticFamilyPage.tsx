import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { useAuth } from "../auth";
import { Icon } from "../components/icons";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle, StatusMark } from "../components/ui";
import { liveRefreshIntervalMs, useLiveUpdates } from "../liveUpdates";
import { MajesticMembers } from "./MajesticMembers";
import { MajesticUpdateHint } from "./MajesticUpdateHint";
import { useVehicleLink } from "./vehicleLink";
import "./majestic-family.css";

interface JournalPerson {
  name?: string;
  static_id?: string;
}

interface JournalEntry {
  occurred_local: string;
  occurred_at?: string;
  operation: string;
  actor?: JournalPerson;
  target?: JournalPerson;
}

interface MoneyEntry extends JournalEntry {
  delta_minor_units: number;
  balance_after_minor_units?: number;
}

interface CapturedLog<T> {
  entries: T[];
  load_more_available: boolean;
  observed_at?: string;
}

interface MajesticSections {
  overview: {
    family_balance_minor_units: number | null;
    garage: {
      floors: number[];
      vehicles: { position: number; model: string; image_url?: string }[];
    };
  };
  journal: CapturedLog<JournalEntry>;
  money: CapturedLog<MoneyEntry> & { latest_balance_minor_units?: number };
}

interface FamilySnapshot {
  ok: true;
  status: "awaiting_capture" | "unavailable" | "ready" | "stale";
  observed_at?: string;
  login_required?: boolean;
  roster_snapshot?: { status: string; observed_at?: string | null; count?: number | null };
  sections?: MajesticSections;
  journals?: Partial<Record<"money" | "journal", { status: "baseline" | "repeat" | "new" | "gap"; checkpoint_observed_at?: string | null }>>;
}

const majesticAccess = {
  staff: { endpoint: "/api/admin/majestic-family", returnPath: "/staff/majestic-family" },
  member: { endpoint: "/api/me/majestic-family", returnPath: "/dashboard/majestic-family" },
} as const;
type MajesticScope = keyof typeof majesticAccess;
type MajesticEndpoint = (typeof majesticAccess)[MajesticScope]["endpoint"];
const refreshIntervalMs = 30_000;
const requestTimeoutMs = 15_000;
const sections = [
  { name: "money", label: "Финансы", icon: "wallet" },
  { name: "journal", label: "Действия", icon: "activity" },
  { name: "garage", label: "Гараж", icon: "orders" },
  { name: "members", label: "Участники", icon: "activity" },
] as const;
type Section = (typeof sections)[number]["name"];
type JournalSection = "money" | "journal";
type HistoryEntry = (JournalEntry | MoneyEntry) & { ordinal: number };

interface HistoryPage {
  ok: true;
  section: JournalSection;
  entries: HistoryEntry[];
  next_cursor: string | null;
  coverage: "partial" | "complete";
}

const blankFilters = { static_id: "", name: "", operation: "", date_from: "", date_to: "" };
type JournalFilters = Partial<typeof blankFilters>;

const pageSize = 12;
const wholeAmount = new Intl.NumberFormat("ru-RU");
const captureTime = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "long", year: "numeric",
  hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: "Europe/Moscow",
});
const journalDate = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", day: "2-digit", month: "2-digit", year: "numeric",
});
const journalClockOptions = {
  timeZone: "Europe/Moscow", hourCycle: "h23", hour: "2-digit", minute: "2-digit",
} as const;
const journalClock = new Intl.DateTimeFormat("ru-RU", journalClockOptions);
const journalClockWithSeconds = new Intl.DateTimeFormat("ru-RU", { ...journalClockOptions, second: "2-digit" });

interface LiveSnapshotState {
  snapshot: FamilySnapshot | null;
  loading: boolean;
  failed: boolean;
  denied: 401 | 403 | null;
}

function useMajesticSnapshot(endpoint: MajesticEndpoint) {
  const [state, setState] = useState<LiveSnapshotState>({
    snapshot: null, loading: true, failed: false, denied: null,
  });
  const reload = useRef<(() => void) | null>(null);
  const liveUpdates = useLiveUpdates();

  useEffect(() => {
    let active = true;
    let denied = false;
    let timer: number | undefined;
    let liveTimer: number | undefined;
    let livePending = false;
    let showRefreshState = false;
    let extraDelayMs = 0;
    let lastStarted = -Infinity;
    let pending: { controller: AbortController; timeout: number } | null = null;

    function scheduleLive() {
      if (!active || denied || pending || !livePending || liveTimer !== undefined || document.visibilityState !== "visible") return;
      liveTimer = window.setTimeout(() => {
        liveTimer = undefined;
        if (livePending) void refresh(!showRefreshState);
      }, Math.max(100, lastStarted + liveRefreshIntervalMs - performance.now()) + extraDelayMs);
    }

    async function refresh(quiet = false) {
      if (!active || denied || pending || document.visibilityState !== "visible") return;
      window.clearTimeout(timer);
      window.clearTimeout(liveTimer);
      liveTimer = undefined;
      livePending = false;
      showRefreshState = false;
      lastStarted = performance.now();
      const controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), requestTimeoutMs);
      pending = { controller, timeout };
      if (!quiet) setState(current => ({ ...current, loading: true }));
      try {
        const next = await apiRequest<FamilySnapshot>(`${endpoint}?balance=ledger`, { signal: controller.signal, cache: "no-store" });
        if (!active) return;
        const complete = (next?.status === "ready" || next?.status === "stale") && !!next.sections;
        setState(current => {
          if (next?.ok === true && (complete || (next.status === "awaiting_capture" && !current.snapshot?.sections))) {
            return { snapshot: next, loading: false, failed: false, denied: null };
          }
          if (next?.ok === true && (next.status === "awaiting_capture" || next.status === "unavailable")) {
            const snapshot = current.snapshot?.sections ? { ...current.snapshot, login_required: next.login_required } : next;
            return { snapshot, loading: false, failed: true, denied: null };
          }
          return quiet && current.snapshot ? current : { ...current, loading: false, failed: true };
        });
      } catch (error) {
        if (!active) return;
        if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
          denied = true;
          setState({ snapshot: null, loading: false, failed: false, denied: error.status });
        } else {
          setState(current => quiet && current.snapshot ? current : { ...current, loading: false, failed: true });
        }
      } finally {
        window.clearTimeout(timeout);
        pending = null;
        if (active && !denied && document.visibilityState === "visible") {
          timer = window.setTimeout(() => void refresh(), refreshIntervalMs);
          scheduleLive();
        }
      }
    }

    const refreshVisible = () => {
      if (document.visibilityState === "visible") void refresh();
      else {
        window.clearTimeout(timer);
        window.clearTimeout(liveTimer);
        liveTimer = undefined;
      }
    };
    function queueRefresh(delayMs = 0, showState = false) {
      if (!livePending) extraDelayMs = delayMs;
      else if (delayMs < extraDelayMs) {
        extraDelayMs = delayMs;
        window.clearTimeout(liveTimer);
        liveTimer = undefined;
      }
      livePending = true;
      showRefreshState ||= showState;
      scheduleLive();
    }

    const refreshOnFocus = () => {
      if (!pending && !denied && document.visibilityState === "visible") queueRefresh(0, true);
    };
    const unsubscribe = liveUpdates?.subscribe(["majestic"], queueRefresh, false);
    reload.current = refreshVisible;
    document.addEventListener("visibilitychange", refreshVisible);
    window.addEventListener("focus", refreshOnFocus);
    refreshVisible();
    return () => {
      active = false;
      reload.current = null;
      window.clearTimeout(timer);
      window.clearTimeout(liveTimer);
      unsubscribe?.();
      if (pending) {
        window.clearTimeout(pending.timeout);
        pending.controller.abort();
      }
      document.removeEventListener("visibilitychange", refreshVisible);
      window.removeEventListener("focus", refreshOnFocus);
    };
  }, [endpoint, liveUpdates]);

  return { ...state, refresh: () => reload.current?.() };
}

function gameAmount(minor: number, { signed = false, showCents = false } = {}) {
  const absolute = Math.abs(minor);
  const fraction = absolute % 100;
  const sign = minor < 0 ? "−" : signed && minor > 0 ? "+" : "";
  return `${sign}$${wholeAmount.format(Math.floor(absolute / 100))}${fraction || showCents ? `,${String(fraction).padStart(2, "0")}` : ""}`;
}

function utcJournalTime(value: string | undefined): Date | null {
  if (!value || !/(?:Z|\+00:00)$/.test(value)) return null;
  const instant = new Date(value);
  return Number.isFinite(instant.getTime()) ? instant : null;
}

function JournalTime({ entry }: { entry: Pick<JournalEntry, "occurred_local" | "occurred_at"> }) {
  const { occurred_local: raw, occurred_at: utc } = entry;
  const [date, time] = raw.split("T");
  const instant = utcJournalTime(utc);
  if (instant) {
    const clock = time?.split(":").length === 3 ? journalClockWithSeconds : journalClock;
    return <time dateTime={utc}><span>{journalDate.format(instant)}</span>{" "}<span>{clock.format(instant)} МСК</span></time>;
  }
  return <time dateTime={raw}><span>{date.split("-").reverse().join(".")}</span>{" "}<span>{time}</span></time>;
}

function searchText(value: string): string {
  return value.trim().normalize("NFC").toLowerCase();
}

function matchesJournalEntry(entry: JournalEntry, filters: JournalFilters): boolean {
  if (filters.operation && !searchText(entry.operation).includes(searchText(filters.operation))) return false;
  if ((filters.static_id || filters.name) && ![entry.actor, entry.target].some(person =>
    person && (!filters.static_id || person.static_id === filters.static_id)
    && (!filters.name || searchText(person.name ?? "").includes(searchText(filters.name))))) return false;
  if (!filters.date_from && !filters.date_to) return true;
  const instant = utcJournalTime(entry.occurred_at);
  if (!instant) return false;
  const day = journalDate.format(instant).split(".").reverse().join("-");
  return (!filters.date_from || day >= filters.date_from) && (!filters.date_to || day <= filters.date_to);
}

function JournalParty({ label, person }: { label: string; person?: JournalPerson }) {
  return (
    <div>
      <dt>{label}</dt>
      {person ? <dd>
        {person.name ? <><bdi>{person.name}</bdi>{" "}</> : null}
        {person.static_id ? <span className="majestic-family__party-id">Static ID {person.static_id}</span> : null}
      </dd> : <dd>Не указан</dd>}
    </div>
  );
}

function journalRows(entries: (JournalEntry | MoneyEntry)[]) {
  const counts = new Map<string, number>();
  return [...entries].reverse().map(entry => {
    const financial = "delta_minor_units" in entry;
    const signature = JSON.stringify([
      entry.occurred_local, entry.operation,
      entry.actor?.name, entry.actor?.static_id, entry.target?.name, entry.target?.static_id,
      financial ? entry.delta_minor_units : null, financial ? entry.balance_after_minor_units : null,
    ]);
    const occurrence = (counts.get(signature) ?? 0) + 1;
    counts.set(signature, occurrence);
    return { entry, key: `${signature}:${occurrence}` };
  }).reverse();
}

function JournalRow({ entry, open, onToggle }: {
  entry: JournalEntry | MoneyEntry;
  open: boolean;
  onToggle: () => void;
}) {
  const detailsId = useId();
  const money = "delta_minor_units" in entry ? entry : null;
  return (
    <li className="majestic-family__row">
      <button className="majestic-family__row-summary" type="button"
        aria-expanded={open} aria-controls={detailsId} onClick={onToggle}>
        <span className="majestic-family__row-date">
          <span className="majestic-family__field-label">Дата</span>{" "}<JournalTime entry={entry} />
        </span>
        <span className="majestic-family__operation">
          <strong>{entry.operation}</strong>
          {money ? <span className="majestic-family__sum" data-change={Math.sign(money.delta_minor_units)}>
            <span className="majestic-family__field-label">Сумма</span>{" "}{gameAmount(money.delta_minor_units, { signed: true })}
          </span> : null}
        </span>
        <span className="majestic-family__summary-person majestic-family__summary-person--target">
          <span className="majestic-family__field-label">Участник</span>{" "}
          <bdi>{entry.target?.name ?? (entry.target?.static_id ? `#${entry.target.static_id}` : "—")}</bdi>
        </span>
        <span className="majestic-family__summary-person majestic-family__summary-person--actor">
          <span className="majestic-family__field-label">Инициатор</span>{" "}
          <bdi>{entry.actor?.name ?? (entry.actor?.static_id ? `#${entry.actor.static_id}` : "—")}</bdi>
        </span>
        <span className="majestic-family__row-chevron" aria-hidden="true" />
      </button>
      <div id={detailsId} className="majestic-family__row-details" hidden={!open}>
        {open ? <dl>
          <div><dt>Дата</dt><dd><JournalTime entry={entry} /></dd></div>
          <JournalParty label="Участник" person={entry.target} />
          <JournalParty label="Инициатор" person={entry.actor} />
          {money ? <>
            <div><dt>Сумма</dt><dd className="majestic-family__sum" data-change={Math.sign(money.delta_minor_units)}>
              {gameAmount(money.delta_minor_units, { signed: true })}</dd></div>
            <div><dt>Остаток</dt><dd>{money.balance_after_minor_units === undefined ? "—" : gameAmount(money.balance_after_minor_units)}</dd></div>
          </> : null}
        </dl> : null}
      </div>
    </li>
  );
}

function JournalGap({ section, checkpoint }: { section: string; checkpoint?: string | null }) {
  const date = checkpoint ? new Date(checkpoint) : null;
  const time = date && Number.isFinite(date.getTime()) ? date.toLocaleString("ru-RU", {
    timeZone: "Europe/Moscow", day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit",
  }) : null;
  return <aside className="gd-journal-warning" role="status">
    <strong>{section === "journal" ? "В архиве действий возможен пропуск" : "В архиве казны возможен пропуск"}</strong>
    <span>{time ? `Последняя сверка ${time} МСК. ` : ""}Полную историю можно сверить в Majestic ID.</span>
  </aside>;
}

function JournalEntries({ rows, openKey, onToggle }: {
  rows: ReturnType<typeof journalRows>;
  openKey: string | null;
  onToggle: (key: string) => void;
}) {
  // Only adjacent actions can be folded. Do not merge transactions or drop source rows.
  const runs: (typeof rows)[] = [];
  let last: string | undefined;
  for (const row of rows) {
    const event = row.entry;
    const key = JSON.stringify([event.occurred_local, event.occurred_at, event.operation,
      event.actor?.name, event.actor?.static_id, event.target?.name, event.target?.static_id]);
    if (last === key && !("delta_minor_units" in event)) runs[runs.length - 1].push(row);
    else runs.push([row]);
    last = "delta_minor_units" in event ? undefined : key;
  }
  const showActor = rows.some(row => row.entry.actor);
  const showTarget = rows.some(row => row.entry.target);
  const renderRow = ({ key, entry }: typeof rows[number]) => (
    <JournalRow entry={entry} key={key} open={openKey === key} onToggle={() => onToggle(key)} />
  );
  return (
    <div className="gd-journal" data-actor={showActor} data-target={showTarget}>
      <div className="majestic-family__row-summary majestic-family__row-headings" aria-hidden="true">
        <span>Дата</span><span>Действие</span><span>Участник</span><span>Инициатор</span>
      </div>
      <ul className="majestic-family__rows" role="list">
        {runs.map(run => {
          const first = run[0];
          if (run.length === 1) return renderRow(first);
          const item = first.entry;
          return <li className="gd-repeat" key={run[run.length - 1].key}>
            <details>
              <summary className="majestic-family__row-summary">
                <span className="majestic-family__row-date"><JournalTime entry={item} /></span>
                <span className="majestic-family__operation"><strong>{item.operation}</strong>
                  <span className="gd-run-count"><span className="sr-only">Совпадающих строк </span>×{run.length}</span></span>
                <span className="majestic-family__summary-person--target">{item.target?.name || item.target?.static_id || "—"}</span>
                <span className="majestic-family__summary-person--actor">{item.actor?.name || item.actor?.static_id || "—"}</span>
                <span className="majestic-family__row-chevron" aria-hidden="true" />
              </summary>
              <ul>{run.map(renderRow)}</ul>
            </details>
          </li>;
        })}
      </ul>
    </div>
  );
}

export function MajesticFamilyPage({ scope = "staff" }: { scope?: MajesticScope }) {
  const { me } = useAuth();
  const allowed = scope === "member" ? me?.permissions.member : me?.permissions.leadership || me?.permissions.superadmin;
  if (!me || !allowed) {
    return <Notice tone="error">{scope === "member"
      ? "Данные Majestic доступны участникам семьи GOD Dynasty."
      : "Данные Majestic доступны руководству GOD Dynasty."}</Notice>;
  }
  return <MajesticWorkspace key={`${scope}:${me.user.id}`} scope={scope} canRecover={me.permissions.majestic_recovery} />;
}

function MajesticWorkspace({ scope, canRecover }: { scope: MajesticScope; canRecover?: boolean }) {
  const { endpoint, returnPath } = majesticAccess[scope];
  const { snapshot, loading, failed, denied, refresh } = useMajesticSnapshot(endpoint);
  const [section, setSection] = useState<Section>(() => {
    const tab = new URLSearchParams(window.location.search).get("tab");
    return tab === "members" || tab === "garage" || tab === "journal" ? tab : "money";
  });
  const gap = (section === "money" || section === "journal") && snapshot?.journals?.[section]?.status === "gap";
  let content;
  if (denied) {
    content = denied === 401
      ? <Notice tone="error">Сессия Discord истекла. <a href={`/oauth/start?return_to=${encodeURIComponent(returnPath)}`}>Войдите снова</a>.</Notice>
      : <Notice tone="error">Доступ к данным Majestic закрыт.</Notice>;
  } else if (snapshot?.sections) {
    const { money } = snapshot.sections;
    content = (
      <>
        <FamilyBalance roster={snapshot.roster_snapshot} onOpen={() => scope === "member" ? window.location.assign("/roster?tab=majestic") : setSection("members")} stale={snapshot.status === "stale"} failed={failed}
          observed={money.observed_at ?? snapshot.observed_at}
          amount={money.latest_balance_minor_units}
          latestOperation={money.entries[0]} />
        {(snapshot.status === "stale" || snapshot.login_required) && section !== "members" ? <Notice tone="warning">
          Показана последняя подтверждённая выгрузка.{" "}
          <MajesticUpdateHint loginRequired={snapshot.login_required} canRecover={canRecover} />
        </Notice> : null}
        {gap ? <JournalGap section={section} checkpoint={snapshot.journals?.[section]?.checkpoint_observed_at} /> : null}
      </>
    );
  } else if (loading && !snapshot && !failed) {
    content = <LoadingState label="Загружаем данные семьи" />;
  } else if (!failed && snapshot?.status === "awaiting_capture") {
    content = <EmptyState title="Ждём первые данные">
      Баланс, операции и гараж появятся после первой выгрузки из Majestic ID.{" "}
      <MajesticUpdateHint loginRequired={snapshot.login_required} canRecover={canRecover} />
    </EmptyState>;
  } else {
    content = <>
      <ErrorState message="Не удалось получить данные Majestic. Повторим попытку автоматически." />
      {snapshot?.login_required ? <Notice tone="warning">
        <MajesticUpdateHint loginRequired canRecover={canRecover} />
      </Notice> : null}
    </>;
  }

  return (
    <div className="majestic-family">
      <PageTitle title="Банк и гараж" actions={denied ? undefined : (
        <Button variant="secondary" icon="refresh" onClick={() => {refresh(); if (section === "members") window.dispatchEvent(new Event("god:roster-refresh"));}} disabled={loading}>Обновить данные</Button>
      )} />
      {content}
      {!denied ? <MajesticSectionsView endpoint={endpoint} data={snapshot?.sections} section={section}
        canRecover={canRecover} onChange={setSection} /> : null}
    </div>
  );
}

function RosterStamp({ data, onOpen, failed }: {
  data?: FamilySnapshot["roster_snapshot"];
  onOpen: () => void;
  failed: boolean;
}) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 15000);
    return () => window.clearInterval(timer);
  }, []);
  if (!data) return null;
  const when = data.observed_at ? new Date(data.observed_at) : null;
  const valid = when && Number.isFinite(when.getTime());
  const minutes = valid ? Math.max(0, Math.floor((now - when.getTime()) / 60000)) : null;
  const old = failed || data.status !== "ready" || minutes === null || minutes >= 5;
  const age = minutes === null ? "Ожидаем данные" : minutes === 0 ? "менее минуты назад"
    : minutes < 60 ? `${minutes} мин назад` : `${Math.floor(minutes / 60)} ч ${minutes % 60} мин назад`;
  return <button type="button" className="gd-roster-stamp" data-delayed={old} onClick={onOpen}>
    <span><b>Состав{data.count != null ? ` · ${data.count} чел.` : ""}</b> <span>Открыть →</span></span>
    {valid && <time dateTime={when.toISOString()}>Проверен в {when.toLocaleTimeString("ru-RU", { timeZone:"Europe/Moscow" })} МСК · {age}</time>}
    {old && <strong>{valid ? "Нет свежих данных состава" : "Время выгрузки неизвестно"}</strong>}
  </button>;
}

function FamilyBalance({ stale, failed, observed, amount, latestOperation, roster, onOpen }: {
  roster?: FamilySnapshot["roster_snapshot"];
  onOpen: () => void;
  stale: boolean;
  failed: boolean;
  observed?: string;
  amount?: number;
  latestOperation?: MoneyEntry;
}) {
  const date = observed ? new Date(observed) : null;
  const label = date && Number.isFinite(date.getTime()) ? captureTime.format(date) : null;
  const status = failed ? "Последние данные казны" : stale ? "Финансы устарели" : "Финансы проверены";
  return (
    <section className="majestic-family__balance" aria-labelledby="majestic-balance-label">
      <div className="majestic-family__balance-icon"><Icon name="wallet" width={24} height={24} /></div>
      <div>
        <h2 id="majestic-balance-label">Баланс семьи</h2>
        {amount === undefined ? <p className="majestic-family__balance-source">Подтверждённый остаток недоступен</p> : (
          <>
            <strong>{gameAmount(amount, { showCents: true })}</strong>
            {latestOperation ? <p className="majestic-family__balance-source">
              Последняя операция казны · <JournalTime entry={latestOperation} />
            </p> : null}
          </>
        )}
      </div>
      <RosterStamp data={roster} onOpen={onOpen} failed={failed} />
      <div className="majestic-family__snapshot">
        <StatusMark label={status} tone={stale || failed ? "warning" : "success"} />
        {label ? <time dateTime={observed}>Выгружено {label} МСК</time> : null}
      </div>
    </section>
  );
}

function MajesticSectionsView({ endpoint, data, section, canRecover, onChange }: {
  endpoint: MajesticEndpoint;
  data?: MajesticSections;
  section: Section;
  canRecover?: boolean;
  onChange: (section: Section) => void;
}) {
  return (
    <section className="majestic-family__workspace" aria-label="Данные семьи">
      <div className="majestic-family__tabs" role="group" aria-label="Разделы Majestic">
        {sections.filter(tab => tab.name !== "members" || endpoint === majesticAccess.staff.endpoint || section === "members").map(({ name, label, icon }) => (
          <button type="button" key={name} aria-pressed={section === name} onClick={() => onChange(name)}>
            <Icon name={icon} width={17} height={17} />{label}
          </button>
        ))}
      </div>
      {section === "members" ? <MajesticMembers endpoint={`${endpoint}/members`} canRecover={canRecover} /> : null}
      {section === "garage" && data ? <Garage garage={data.overview.garage} /> : null}
      {section === "money" || section === "journal"
        ? <JournalWorkspace key={section} endpoint={endpoint} section={section} data={data?.[section]} />
        : null}
    </section>
  );
}

function JournalWorkspace({ endpoint, section, data }: {
  endpoint: MajesticEndpoint;
  section: JournalSection;
  data?: CapturedLog<JournalEntry | MoneyEntry>;
}) {
  const [draft, setDraft] = useState(blankFilters);
  const [search, setSearch] = useState<{ filters: JournalFilters; generation: number } | null>(null);
  const [source, setSource] = useState<"archive" | "live">("archive");
  const [formError, setFormError] = useState<string | null>(null);
  const title = section === "money" ? "Операции казны" : "Журнал семьи";
  const observed = data?.observed_at ? new Date(data.observed_at) : null;
  const update = (field: keyof JournalFilters, value: string) => {
    setDraft(current => ({ ...current, [field]: value }));
    setFormError(null);
  };
  const clear = () => {
    setDraft(blankFilters);
    setSearch(null);
    setFormError(null);
  };
  const apply = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const filters: JournalFilters = {};
    for (const key of Object.keys(draft) as (keyof JournalFilters)[]) {
      const value = draft[key].trim();
      if (value) filters[key] = value;
    }
    if (filters.static_id && !/^#?[0-9]{1,10}$/.test(filters.static_id)) {
      setFormError("Введите полный Static ID из 1–10 цифр.");
      return;
    }
    if (filters.date_from && filters.date_to && filters.date_from > filters.date_to) {
      setFormError("Начальная дата должна быть раньше конечной или совпадать с ней.");
      return;
    }
    if (filters.static_id) filters.static_id = filters.static_id.replace(/^#/, "");
    if (Object.keys(filters).length === 0) {
      clear();
      return;
    }
    setFormError(null);
    if (!search) setSource("archive");
    setSearch(current => ({ filters, generation: (current?.generation ?? 0) + 1 }));
  };

  return (
    <>
      <p className="majestic-family__footnote">{observed && Number.isFinite(observed.getTime())
        ? <>Последняя подтверждённая выгрузка · <time dateTime={data?.observed_at}>{captureTime.format(observed)} МСК</time></>
        : "Время подтверждённой выгрузки пока недоступно."}</p>
      <form className="majestic-family__search" role="search" aria-label="Поиск в журнале"
        noValidate onSubmit={apply}>
        <div className="majestic-family__search-fields">
          <label><span>Static ID</span><input type="text" inputMode="numeric" maxLength={11}
            placeholder="#123456" value={draft.static_id} onChange={event => update("static_id", event.currentTarget.value)} /></label>
          <label><span>Ник</span><input type="text" maxLength={96} placeholder="Имя персонажа"
            value={draft.name} onChange={event => update("name", event.currentTarget.value)} /></label>
          <label className="majestic-family__search-operation"><span>Действие</span><input type="text" maxLength={160}
            placeholder="Название операции" value={draft.operation} onChange={event => update("operation", event.currentTarget.value)} /></label>
          <label><span>С даты (МСК)</span><input type="date"
            value={draft.date_from} onChange={event => update("date_from", event.currentTarget.value)} /></label>
          <label><span>По дату (МСК)</span><input type="date"
            value={draft.date_to} onChange={event => update("date_to", event.currentTarget.value)} /></label>
        </div>
        {formError ? <p className="majestic-family__search-error" role="alert">{formError}</p> : null}
        <div className="majestic-family__search-actions">
          <Button type="submit">Найти</Button>
          <Button type="button" variant="secondary" onClick={clear}
            disabled={!search && !Object.values(draft).some(Boolean)}>Сбросить</Button>
        </div>
      </form>
      {search ? (
        <section aria-label="Результаты поиска">
          <div className="majestic-family__search-source" role="group" aria-label="Где искать">
            <button type="button" aria-pressed={source === "archive"} onClick={() => setSource("archive")}>Архив</button>
            <button type="button" aria-pressed={source === "live"} onClick={() => setSource("live")}>Текущая выгрузка</button>
          </div>
          {source === "archive" ? <ArchiveJournal key={search.generation} endpoint={endpoint} section={section} filters={search.filters} />
            : data ? <JournalList key={search.generation} title="Текущая выгрузка" data={data} filters={search.filters} />
            : <p className="majestic-family__footnote">Текущая выгрузка пока недоступна.</p>}
        </section>
      ) : (
        <>
          {data ? <JournalList title={title} data={data} /> : null}
          <ArchiveControl endpoint={endpoint} section={section} />
        </>
      )}
    </>
  );
}

function JournalList({ title, data, filters }: {
  title: string;
  data: CapturedLog<JournalEntry | MoneyEntry>;
  filters?: JournalFilters;
}) {
  const [expanded, setExpanded] = useState(false);
  const [openKey, setOpenKey] = useState<string | null>(null);
  const allRows = journalRows(data.entries);
  const rows = filters ? allRows.filter(({ entry }) => matchesJournalEntry(entry, filters)) : allRows;
  const openIndex = rows.findIndex(row => row.key === openKey);
  const previewSize = Math.max(pageSize, openIndex + 1);
  const shown = expanded ? rows : rows.slice(0, previewSize);

  return (
    <section className="majestic-family__section">
      <header className="majestic-family__section-header">
        <h2>{title}</h2>
        <small>{filters ? `Совпадений ${wholeAmount.format(rows.length)} из ${wholeAmount.format(data.entries.length)}`
          : `${wholeAmount.format(data.entries.length)} в выгрузке`}</small>
      </header>
      {shown.length ? (
        <JournalEntries rows={shown} openKey={openKey}
          onToggle={key => setOpenKey(current => current === key ? null : key)} />
      ) : <p className="majestic-family__footnote">{filters
        ? "В текущей выгрузке совпадений нет." : "В этой выгрузке нет операций."}</p>}
      {pageSize < rows.length ? (
        <div className="majestic-family__more">
          <Button variant="secondary" type="button" aria-expanded={expanded}
            onClick={() => {
              if (expanded && openIndex >= pageSize) setOpenKey(null);
              setExpanded(!expanded);
            }}>{expanded ? "Свернуть" : `Показать все ${rows.length}`}</Button>
          <small>{shown.length} из {rows.length}</small>
        </div>
      ) : null}
      {data.load_more_available && !filters ? <p className="majestic-family__footnote">Более ранние записи доступны в Majestic ID.</p> : null}
    </section>
  );
}

function ArchiveControl({ endpoint, section }: { endpoint: MajesticEndpoint; section: JournalSection }) {
  const [open, setOpen] = useState(false);
  const contentId = useId();
  const label = section === "money" ? "Архив операций казны" : "Архив действий семьи";
  return (
    <section className="majestic-family__archive" aria-label={label}>
      <button className="majestic-family__archive-trigger" type="button"
        aria-expanded={open} aria-controls={contentId} onClick={() => setOpen(value => !value)}>
        {label}<span className="majestic-family__row-chevron" aria-hidden="true" />
      </button>
      <div id={contentId} hidden={!open}>
        {open ? <ArchiveJournal endpoint={endpoint} section={section} /> : null}
      </div>
    </section>
  );
}

function ArchiveJournal({ endpoint, section, filters }: {
  endpoint: MajesticEndpoint;
  section: JournalSection;
  filters?: JournalFilters;
}) {
  const [requestedPage, setRequestedPage] = useState<{ cursor: string | null }>({ cursor: null });
  const [page, setPage] = useState<HistoryPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<"denied" | "failed" | null>(null);
  const [openKey, setOpenKey] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), requestTimeoutMs);
    const params = new URLSearchParams({ section });
    const { cursor } = requestedPage;
    if (cursor) params.set("cursor", cursor);
    let active = true;
    setLoading(true);
    setError(null);

    const request: RequestInit = { signal: controller.signal, cache: "no-store" };
    if (filters) {
      request.method = "POST";
      request.body = JSON.stringify({ section, ...filters, ...(cursor ? { cursor } : {}) });
    }
    const path = filters ? `${endpoint}/history/search` : `${endpoint}/history?${params}`;
    void apiRequest<HistoryPage>(path, request).then(next => {
      if (!active) return;
      if (next.ok !== true || next.section !== section || !Array.isArray(next.entries)) {
        throw new Error("Unexpected journal archive response");
      }
      setPage(current => {
        const entries = new Map((cursor ? current?.entries : undefined)?.map(row => [row.ordinal, row]));
        for (const entry of next.entries) entries.set(entry.ordinal, entry);
        return { ...next, entries: [...entries.values()] };
      });
    }).catch(error => {
      if (!active) return;
      if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
        setPage(null);
        setError("denied");
      } else {
        setError("failed");
      }
    }).finally(() => {
      window.clearTimeout(timeout);
      if (active) setLoading(false);
    });

    return () => {
      active = false;
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [endpoint, filters, requestedPage, section]);

  const entries = page?.entries ?? [];
  const cursor = page?.next_cursor ?? null;
  return (
    <>
      {page?.coverage === "partial" ? <p className="majestic-family__footnote">Архив заполнен частично.</p> : null}
      {entries.length > 0 ? (
        <JournalEntries rows={entries.map(entry => ({ entry, key: String(entry.ordinal) }))} openKey={openKey}
          onToggle={key => setOpenKey(current => current === key ? null : key)} />
      ) : page ? <p className="majestic-family__footnote">{filters
        ? cursor ? "Пока нет совпадений. Можно продолжить поиск в более ранних записях." : "В сохранённых записях совпадений нет."
        : "В архиве пока нет записей."}</p> : null}
      {loading ? <LoadingState label={filters ? "Ищем в архиве" : "Загружаем архив"} /> : null}
      {error === "denied" ? <Notice tone="error">Доступ к архиву закрыт.</Notice> : null}
      {error === "failed" ? <ErrorState message="Не удалось загрузить архив."
        onRetry={() => setRequestedPage(current => ({ ...current }))} /> : null}
      {cursor && !loading && !error ? <div className="majestic-family__more">
        <Button variant="secondary" type="button" onClick={() => setRequestedPage({ cursor })}>
          {filters ? "Искать дальше" : "Ещё из архива"}
        </Button>
      </div> : null}
    </>
  );
}

function VehicleImage({ url }: { url?: string }) {
  const [failed, setFailed] = useState(false);
  return <div className="majestic-family__vehicle-image" aria-hidden="true">
    {url && !failed ? <img src={url} alt="" loading="lazy" decoding="async" referrerPolicy="no-referrer"
      onError={() => setFailed(true)} /> : <Icon name="orders" width="26" height="26" />}
  </div>;
}

function GarageLink({ vehicle }: { vehicle: MajesticSections["overview"]["garage"]["vehicles"][number] }) {
  const href = useVehicleLink(vehicle);
  return <a className="gd-garage-link" href={href} title="Открыть в маркете">
    <VehicleImage key={vehicle.image_url} url={vehicle.image_url} />
    <bdi>{vehicle.model}</bdi>
    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.5"><path d="M4 12 12 4M4 4h8v8"/></svg>
  </a>;
}

function Garage({ garage }: { garage: MajesticSections["overview"]["garage"] }) {
  const [expanded, setExpanded] = useState(false);
  const shown = expanded ? garage.vehicles : garage.vehicles.slice(0, pageSize);
  return (
    <section className="majestic-family__section">
      <header className="majestic-family__section-header">
        <h2>Транспорт семьи</h2>
        <small>Машин в выгрузке — {garage.vehicles.length}</small>
      </header>
      {garage.floors.length ? <p className="gd-garage-floors">Этажи гаража · {garage.floors.join(", ")}</p> : null}
      {garage.vehicles.length ? (
        <ul id="majestic-family-vehicles" className="majestic-family__vehicles">
          {shown.map(vehicle => <li key={vehicle.position}>
            <GarageLink vehicle={vehicle} />
          </li>)}
        </ul>
      ) : <p className="majestic-family__footnote">В этой выгрузке нет машин.</p>}
      {pageSize < garage.vehicles.length ? (
        <div className="majestic-family__more">
          <Button variant="secondary" type="button" aria-controls="majestic-family-vehicles" aria-expanded={expanded}
            onClick={() => setExpanded(!expanded)}>{expanded ? "Свернуть" : `Показать все ${garage.vehicles.length}`}</Button>
          <small>{shown.length} из {garage.vehicles.length}</small>
        </div>
      ) : null}
    </section>
  );
}

import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { apiRequest } from "../api/client";
import { Icon } from "../components/icons";
import { Button, EmptyState, ErrorState, LoadingState, Notice } from "../components/ui";
import { useResource } from "../hooks";
import { getErrorMessage } from "../lib";
import { MajesticUpdateHint } from "./MajesticUpdateHint";
import { RosterLinkDialog } from "./RosterLinkDialog";
import { godRankIcon } from "./rankIcons";
import { LeaveMarker, type LeaveMarkerData } from "./LeaveMarker";
import "./majestic-family.css";
import "./majestic-roster.css";

type DiscordLinkStatus = "active" | "outside_server" | "without_role" | "unavailable" | "unlinked" | "conflict";

interface MemberObservation {
  leave?: LeaveMarkerData;
  name: string;
  static_id: string;
  online: boolean;
  rank?: string;
  discord_name?: string | null;
  discord_linked?: boolean;
  discord_link_status?: DiscordLinkStatus;
  discord_user_id?: string | null;
  discord_character_kind?: "secondary";
  discord_primary_static_id?: string;
  joined_at?: string | null;
}

interface PresenceEvent extends MemberObservation {
  observed_at: string;
  observation_kind?: "net_after_gap";
  previous_observed_at?: string | null;
}

interface MembersSnapshot {
  status: "ready" | "stale" | "awaiting_capture" | "unavailable";
  observed_at?: string;
  login_required?: boolean;
  rank_sorted?: boolean;
  members?: MemberObservation[];
  recent_events?: PresenceEvent[];
}

interface LinkReceipts {
  receipts: Record<string, string>;
}

type LinkTarget = { member: MemberObservation; receiptId?: string };

const moscowTime = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "short", timeStyle: "short", timeZone: "Europe/Moscow",
});
const moscowDay = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "long", timeZone: "Europe/Moscow",
});
const moscowClock = new Intl.DateTimeFormat("ru-RU", {
  hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow",
});
const byName = new Intl.Collator("ru", { sensitivity: "base", numeric: true });
const statusFilters = [
  { value: "all", label: "Всего" },
  { value: "online", label: "В игре" },
  { value: "offline", label: "Не в игре" },
] as const;
type StatusFilter = (typeof statusFilters)[number]["value"];

const discordFilters = [
  { value: "all", label: "Все" },
  { value: "unlinked", label: "Нужна привязка" },
  { value: "access", label: "Проверить доступ" },
  { value: "outside_server", label: "Нет на сервере Discord" },
  { value: "without_role", label: "Нет роли FQ" },
  { value: "conflict", label: "Спорная привязка" },
] as const;
type DiscordFilter = (typeof discordFilters)[number]["value"];
type CaseKind = Exclude<DiscordFilter, "all" | "access">;
interface RecruitmentCase {
  static_id: string;
  kind: CaseKind;
  opened_at: string;
  mine: boolean;
  assigned: boolean;
  assignee_name: string | null;
  verified: boolean;
}
interface RecruitmentChecks {
  roster_checked: boolean;
  discord_checked: boolean;
  cases: RecruitmentCase[];
}
const casesEndpoint = "/api/staff/majestic-roster-links/cases";
const discordStatusLabels: Record<DiscordLinkStatus, string> = {
  active: "Discord привязан",
  outside_server: "Нет на сервере Discord",
  without_role: "Discord привязан · нет роли FQ",
  unavailable: "Discord привязан · доступ не подтверждён",
  unlinked: "Discord не привязан",
  conflict: "Спорная привязка Discord",
};

function matchesDiscordFilter(status: DiscordLinkStatus | undefined, filter: DiscordFilter) {
  if (filter === "all") return true;
  if (filter === "access") return status === "outside_server" || status === "without_role" || status === "unavailable";
  return status === filter;
}

function ObservationTime({ value, clockOnly = false }: { value?: string; clockOnly?: boolean }) {
  const date = value ? new Date(value) : null;
  if (!date || !Number.isFinite(date.getTime())) return null;
  return <time dateTime={value}>{clockOnly ? moscowClock.format(date) : `${moscowTime.format(date)} МСК`}</time>;
}

function ObservationInterval({ previous, current }: { previous?: string | null; current: string }) {
  if (!previous) return null;
  const start = new Date(previous);
  const end = new Date(current);
  const difference = end.getTime() - start.getTime();
  if (!(difference > 0)) return null;
  const sameDay = difference < 86_400_000 && moscowDay.format(start) === moscowDay.format(end);
  return <small className="majestic-recent-events__interval">
    Между <ObservationTime value={previous} clockOnly={sameDay} /> и <ObservationTime value={current} clockOnly={sameDay} />
  </small>;
}

function MemberIdentity({ member, showDiscord = false, showDiscordStatus = false, onLink, hasReceipt = false, caseWork }: {
  member: MemberObservation;
  showDiscord?: boolean;
  showDiscordStatus?: boolean;
  onLink?: () => void;
  hasReceipt?: boolean;
  caseWork?: ReactNode;
}) {
  const discordId = member.discord_user_id;
  const hasDiscordProfile = showDiscord && discordId && /^\d{15,20}$/.test(discordId);
  const primaryStaticId = hasDiscordProfile && member.discord_character_kind === "secondary"
    ? member.discord_primary_static_id : undefined;
  const outsideDiscord = member.discord_linked && member.discord_link_status === "outside_server";
  const linkStatus = showDiscordStatus && member.discord_link_status !== "outside_server"
    ? member.discord_link_status : undefined;
  const linkBadge = linkStatus && linkStatus !== "active" ? discordStatusLabels[linkStatus]
    : outsideDiscord || (member.discord_linked && !hasDiscordProfile) ? discordStatusLabels.active : null;
  const linkLabel = hasReceipt ? "Статус привязки" : "Привязать Discord";
  const name = <bdi className="majestic-members__name">{member.name}</bdi>;
  const rankIcon = member.rank && godRankIcon(member.rank);
  const initials = member.name.trim().split(/[ _]+/).slice(0, 2)
    .map(part => Array.from(part)[0] || "").join("").toLocaleUpperCase();
  return <span className="majestic-members__person" data-gg-initials={initials}
    data-gg-shade={(member.name.codePointAt(0) ?? 0) % 4}>
    {hasDiscordProfile
      ? <a className="majestic-members__profile-link" href={`https://discord.com/users/${discordId}`}
          target="_blank" rel="noreferrer" aria-label={`${member.name} — профиль в Discord`}>
          {name}<Icon name="arrow" width="14" height="14" />
        </a>
      : name}
    <small className="majestic-members__identity">
      <span className="majestic-members__static">#{member.static_id}</span>
      <LeaveMarker value={member.leave} />
      {member.rank ? <bdi className="majestic-members__rank">
        {rankIcon ? <img className="majestic-members__rank-icon" src={rankIcon} alt="" width="16" height="16" /> : null}
        {member.rank}
      </bdi> : null}
      {primaryStaticId ? <span className="majestic-members__secondary" title={`Основной персонаж #${primaryStaticId}`}>
        Твинк<span className="sr-only"> · основной персонаж #{primaryStaticId}</span>
      </span> : null}
      {linkBadge ? <span>{linkBadge}</span> : null}
      {outsideDiscord ? <span className="status-mark status-mark--warning">{discordStatusLabels.outside_server}</span> : null}
    </small>
    {onLink ? <Button type="button" variant="quiet" className="majestic-members__link-action" aria-haspopup="dialog"
      aria-label={`${linkLabel} для ${member.name}`} onClick={onLink}>{linkLabel}</Button> : null}
    {caseWork}
  </span>;
}

const joinedDateFormat = new Intl.DateTimeFormat("ru-RU", { dateStyle: "medium", timeZone: "Europe/Moscow" });

function JoinedDate({ member }: { member: MemberObservation }) {
  const joinedAt = member.joined_at;
  const date = joinedAt ? new Date(joinedAt) : null;
  if (!date || !Number.isFinite(date.getTime())) {
    return <div className="majestic-members__joined majestic-members__date-missing">
      <span className="sr-only">Дата входа на сервер Discord неизвестна</span>
      <span className="majestic-members__desktop-label" aria-hidden="true">Нет данных</span>
      <span className="majestic-members__mobile-label" aria-hidden="true">Дата в Discord неизвестна</span>
    </div>;
  }
  return <div className="majestic-members__joined">
    <span className="sr-only">Дата входа на сервер Discord</span>
    <span className="majestic-members__mobile-label" aria-hidden="true">В Discord с</span>
    <time dateTime={joinedAt ?? undefined}>{joinedDateFormat.format(date)}</time>
  </div>;
}

function RecentEvents({ events }: { events: PresenceEvent[] }) {
  const sorted = [...events].sort((left, right) => Date.parse(right.observed_at) - Date.parse(left.observed_at));
  const groups = new Map<string, PresenceEvent[]>();
  for (const event of sorted) {
    const date = new Date(event.observed_at);
    const day = Number.isFinite(date.getTime()) ? moscowDay.format(date) : "Дата не указана";
    const entries = groups.get(day) ?? [];
    entries.push(event);
    groups.set(day, entries);
  }

  return <section className="majestic-family__section majestic-recent-events" aria-labelledby="majestic-events-title">
    <header className="majestic-family__section-header">
      <div><h2 id="majestic-events-title" tabIndex={-1}>Недавние входы и выходы</h2><small>Последние 24 часа · время МСК</small></div>
    </header>
    {events.length ? <div id="majestic-recent-events-list" className="majestic-recent-events__scroll" tabIndex={0} aria-label="Список входов и выходов">
      {Array.from(groups, ([day, entries]) => <div key={day} className="majestic-recent-events__day">
        <h3>{day}</h3>
        <ol className="majestic-recent-events__list" role="list" aria-label={day}>
          {entries.map(event => {
            const afterGap = event.observation_kind === "net_after_gap";
            const status = afterGap ? (event.online ? "Теперь в игре" : "Теперь вне игры")
              : (event.online ? "Вход в игру" : "Выход из игры");
            return <li key={`${event.observed_at}:${event.static_id}:${event.online}`}>
              <ObservationTime value={event.observed_at} clockOnly />
              <MemberIdentity member={event} />
              <span className="majestic-members__status" data-online={event.online}>{status}</span>
              {afterGap ? <ObservationInterval previous={event.previous_observed_at} current={event.observed_at} /> : null}
            </li>;
          })}
        </ol>
      </div>)}
    </div> : <p className="majestic-family__footnote">Записей о входах и выходах пока нет.</p>}
  </section>;
}

export function MajesticMembers({ endpoint, showRecentEvents = false, canLinkDiscord = false, canLinkSecondary = false, canRecover,
  recruitment = false, initialStatic = "", initialDiscord = "" }: {
  endpoint: string; showRecentEvents?: boolean; canLinkDiscord?: boolean; canLinkSecondary?: boolean; canRecover?: boolean;
  recruitment?: boolean; initialStatic?: string; initialDiscord?: string;
}) {
  const state = useResource<MembersSnapshot>(endpoint, undefined, { pollIntervalMs: 30_000 });
  // Re-read the authorized receipt list when the scope for secondary characters changes.
  const receiptRequest = useMemo<RequestInit>(() => ({ cache: "no-store" }), [canLinkSecondary]);
  const receipts = useResource<LinkReceipts>(canLinkDiscord ? "/api/staff/majestic-roster-links/receipts" : null,
    receiptRequest, { pollIntervalMs: 15_000 });
  const checks = useResource<RecruitmentChecks>(recruitment ? casesEndpoint : null, undefined, { pollIntervalMs: 15_000 });
  const reloadMembers = state.reload;
  useEffect(() => {
    const update = () => { void reloadMembers(); };
    window.addEventListener("god:roster-refresh", update);
    return () => window.removeEventListener("god:roster-refresh", update);
  }, [reloadMembers]);
  const reloadChecks = checks.reload;
  const refreshLinkedMember = useCallback(() => {
    void reloadMembers();
    void reloadChecks();
  }, [reloadMembers, reloadChecks]);
  const targetStatic = /^[1-9]\d{0,8}$/.test(initialStatic) ? initialStatic : "";
  const [search, setSearch] = useState(targetStatic);
  const [status, setStatus] = useState<StatusFilter>("all");
  const [discordFilter, setDiscordFilter] = useState<DiscordFilter>(
    discordFilters.find(option => option.value === initialDiscord)?.value ?? "all");
  const [claiming, setClaiming] = useState(false);
  const [claimError, setClaimError] = useState("");
  const [linkTarget, setLinkTarget] = useState<LinkTarget | null>(null);
  const [lastConfirmed, setLastConfirmed] = useState<{ endpoint: string; snapshot: MembersSnapshot } | null>(null);
  useEffect(() => { setLinkTarget(null); }, [canLinkDiscord, canLinkSecondary]);
  const current = state.data;
  const confirmed = current?.status === "ready" || current?.status === "stale";
  useEffect(() => {
    if (confirmed) setLastConfirmed({ endpoint, snapshot: current });
    else if (!current) setLastConfirmed(null);
  }, [confirmed, current, endpoint]);
  if (state.loading && !state.data) return <LoadingState label="Загружаем состав Majestic" />;
  if (state.error && !state.data) return <ErrorState message={state.error} onRetry={() => void state.reload()} />;
  const snapshot = confirmed ? current : current && lastConfirmed?.endpoint === endpoint ? lastConfirmed.snapshot : null;
  const members = snapshot?.members;
  const showDiscordStatus = endpoint === "/api/admin/majestic-family/members";
  const showDiscordFilter = showDiscordStatus || recruitment;
  const canLinkCurrent = canLinkDiscord && current?.status === "ready" && !state.error;
  const canLinkMember = (member: MemberObservation) => canLinkCurrent && !member.discord_user_id && !member.discord_linked
    && (!member.discord_link_status || member.discord_link_status === "unlinked");

  const query = search.trim().toLocaleLowerCase("ru");
  const staticQuery = query.replace(/^#/, "");
  const exact = Boolean(targetStatic) && staticQuery === targetStatic;
  const matchedCases = new Map<string, RecruitmentCase>();
  for (const work of checks.data?.cases ?? []) {
    if (matchesDiscordFilter(work.kind, discordFilter)) matchedCases.set(work.static_id, work);
  }
  const rows = (members ?? []).filter(member =>
    (status === "all" || member.online === (status === "online"))
    && (exact || !showDiscordFilter || discordFilter === "all" || matchedCases.has(member.static_id)
      || (showDiscordStatus && matchesDiscordFilter(member.discord_link_status, discordFilter)))
    && (exact ? member.static_id === targetStatic : !query || member.name.toLocaleLowerCase("ru").includes(query)
      || member.discord_name?.toLocaleLowerCase("ru").includes(query)
      || (staticQuery && member.static_id.includes(staticQuery)))
  );
  if (!snapshot?.rank_sorted) {
    rows.sort((left, right) => Number(right.online) - Number(left.online) || byName.compare(left.name, right.name));
  }
  const online = members?.filter(member => member.online).length ?? 0;
  const counts: Record<StatusFilter, number> = { all: members?.length ?? 0, online, offline: (members?.length ?? 0) - online };

  async function claim(work: RecruitmentCase) {
    setClaiming(true);
    setClaimError("");
    try {
      await apiRequest(`${casesEndpoint}/${work.static_id}/${work.kind}/claim`, { method: "POST" });
    } catch (error) {
      setClaimError(getErrorMessage(error));
    } finally {
      await checks.reload();
      setClaiming(false);
    }
  }

  function caseControls(member: MemberObservation) {
    if (!recruitment) return null;
    const work = matchedCases.get(member.static_id);
    if (!work) return exact && discordFilter !== "all" && checks.data?.roster_checked && checks.data.discord_checked
      ? <small role="status">По последней сверке открытого расхождения нет.</small> : null;
    return <span className="majestic-members__case">
      <small>{work.verified ? discordStatusLabels[work.kind] : "Не проверено"}
        {work.mine ? " · У вас в работе" : work.assigned ? ` · В работе у ${work.assignee_name || "рекрутера"}` : ""}
        {" · С "}<ObservationTime value={work.opened_at} />
      </small>
      {work.verified && !work.assigned ? <Button type="button" variant="quiet" disabled={claiming}
        aria-label={`Взять в работу ${member.name}`} onClick={() => void claim(work)}>Взять в работу</Button> : null}
    </span>;
  }
  const roster = (
    <section className="majestic-family__section majestic-members" aria-labelledby="majestic-members-title">
      <header className="majestic-family__section-header">
        <div><h2 id="majestic-members-title">{showRecentEvents || canLinkDiscord ? "Участники Majestic" : "Онлайн в Majestic"}</h2>
          {members && snapshot?.observed_at ? <small>{snapshot.rank_sorted ? "По игровому рангу · " : ""}
            Последний подтверждённый состав · <ObservationTime value={snapshot.observed_at} /></small> : null}
        </div>
        {showRecentEvents ? <a className="majestic-members__jump" href="#majestic-events-title">К журналу</a> : null}
        {members && !showRecentEvents ? <small className="majestic-members__count"><strong>{online} из {members.length}</strong> в игре</small> : null}
      </header>
      {receipts.error ? <Notice tone="warning">
        Не удалось загрузить статусы привязок.{" "}
        <Button type="button" variant="quiet" onClick={() => void receipts.reload()}>Обновить статусы привязок</Button>
      </Notice> : null}
      {recruitment && checks.error ? <ErrorState message={checks.error} onRetry={() => void checks.reload()} /> : null}
      {recruitment && checks.data && !checks.data.discord_checked ? <Notice tone="warning">
        Discord не подтверждён. Случаи по присутствию на сервере и роли FQ останутся до новой сверки.
      </Notice> : null}
      {claimError ? <Notice tone="error">{claimError}</Notice> : null}
      {members ? <>
        {current?.status !== "ready" || state.error ? <Notice tone="warning">
          Показан последний подтверждённый состав.{" "}
          <MajesticUpdateHint loginRequired={current?.login_required} canRecover={canRecover} />
        </Notice> : null}
        <div className="majestic-members__filters">
          {showRecentEvents ? <div className="majestic-members__filter-buttons" role="group" aria-label="Фильтр по статусу">
            {statusFilters.map(({ value, label }) => <button key={value} type="button" aria-pressed={status === value}
              onClick={() => setStatus(value)}>
              <span>{label}</span> <strong>{counts[value]}</strong>
            </button>)}
          </div> : null}
          <label className="majestic-members__search">
            {showRecentEvents ? <Icon name="search" width="18" height="18" /> : <span>Имя или Static ID</span>}
            <input type="search" aria-label={showRecentEvents ? "Имя или Static ID" : undefined}
              placeholder="Ник или Static ID" value={search}
              onChange={event => setSearch(event.currentTarget.value)} />
          </label>
          {!showRecentEvents ? <label><span>Статус</span><select value={status}
            onChange={event => setStatus(event.currentTarget.value as StatusFilter)}>
            <option value="all">Все</option><option value="online">В игре</option><option value="offline">Не в игре</option>
          </select></label> : null}
          {showDiscordFilter ? <label><span>Привязка Discord</span><select value={discordFilter}
            onChange={event => setDiscordFilter(event.currentTarget.value as DiscordFilter)}>
            {discordFilters.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
          </select></label> : null}
        </div>
        {rows.length ? <div className={showRecentEvents ? "majestic-members__scroll" : undefined}
          tabIndex={showRecentEvents ? 0 : undefined} aria-label={showRecentEvents ? "Список состава" : undefined}>
          {showRecentEvents ? <div className="majestic-members__column-labels" aria-hidden="true">
            <span>Участник</span><span>На сервере Discord с</span><span>Статус</span>
          </div> : null}
          <ul id="majestic-members-list" className={showRecentEvents ? "majestic-members__list majestic-members__list--combined" : "majestic-members__list"}
            role="list" aria-label="Участники Majestic">
          {rows.map(member => {
            const receiptId = receipts.data?.receipts?.[member.static_id];
            return <li key={member.static_id} id={`static-${member.static_id}`}>
              <MemberIdentity member={member} showDiscord={showRecentEvents} showDiscordStatus={showDiscordStatus} hasReceipt={Boolean(receiptId)}
                onLink={receiptId || canLinkMember(member) ? () => setLinkTarget({ member, receiptId }) : undefined}
                caseWork={caseControls(member)} />
              {showRecentEvents ? <JoinedDate member={member} /> : null}
              <span className="majestic-members__status" data-online={member.online}>
                {member.online ? "В игре" : "Не в игре"}
              </span>
            </li>;
          })}
          </ul>
        </div> : <p className="majestic-family__footnote">Участники не найдены.</p>}
      </> : <EmptyState title={current?.status === "unavailable"
        ? "Состав Majestic временно недоступен" : "Ждём данные о составе Majestic"}>
        Статусы появятся после полной выгрузки списка.{" "}
        <MajesticUpdateHint loginRequired={current?.login_required} canRecover={canRecover} />
      </EmptyState>}
    </section>
  );

  return <>
    {showRecentEvents ? <div className="majestic-members-layout">
      {roster}
      <RecentEvents events={current?.recent_events ?? snapshot?.recent_events ?? []} />
    </div> : roster}
    {canLinkDiscord && linkTarget ? <RosterLinkDialog key={linkTarget.member.static_id} member={linkTarget.member}
      receiptId={linkTarget.receiptId}
      canLinkSecondary={canLinkSecondary}
      available={Boolean(members?.some(member => member.static_id === linkTarget.member.static_id && canLinkMember(member)))}
      onClose={() => { setLinkTarget(null); void receipts.reload(); }}
      onLinked={refreshLinkedMember} /> : null}
  </>;
}

import { useId, useState } from "react";
import { useAuth } from "../auth";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle } from "../components/ui";
import { useResource } from "../hooks";
import "./majestic-operations.css";

interface Player { id: number; name: string; damage: number | null; kills: number | null }
interface Team { id: number | null; name: string | null; logo_url?: string | null; player_count: number | null; rating: number | null; players: Player[] }
interface Match {
  id: number; capture_id: number | null; started_at: string | null; ended_at: string | null;
  status: string | null; zone_id: number | null; map_name: string | null; winner_family_id: number | null;
  winning_side?: "attacker" | "defender" | null;
  attacker: Team; defender: Team;
  source?: "historical_export";
}
interface CapturesSnapshot {
  status: "ready" | "stale" | "loading" | "unavailable"; observed_at: string | null;
  zones_observed_at?: string | null; controlled_zone_count?: number | null;
  window_start: string | null; window_end: string | null; upstream_window_count: number;
  archive_start?: string | null; archive_end?: string | null; historical_count?: number;
  family_id: number; server_name: string; total: number; offset: number; next_offset: number | null; matches: Match[];
}

const pageSize = 25;
const moscow = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short", timeZone: "Europe/Moscow" });
const archiveDate = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeZone: "Europe/Moscow" });
const numbers = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });

function timestamp(value: string | null) {
  if (!value) return "—";
  const time = new Date(value);
  return Number.isFinite(time.getTime()) ? moscow.format(time) : "—";
}

function score(value: number | null) { return value == null ? "—" : numbers.format(value); }

function archivePeriod(start?: string | null, end?: string | null) {
  if (!start || !end) return null;
  const from = new Date(start);
  const until = new Date(end);
  if (!(from.getTime() <= until.getTime())) return null;
  const first = archiveDate.format(from);
  const last = archiveDate.format(until);
  return first === last ? first : `${first} — ${last}`;
}

function teamName(team: Team) {
  if (team.name) return team.name;
  return team.id ? `Семья #${team.id}` : "Семья не указана";
}

function hasConfirmedMatchup(match: Match, familyId: number) {
  const opponent = match.attacker.id === familyId ? match.defender
    : match.defender.id === familyId ? match.attacker : null;
  return opponent !== null && opponent.id !== familyId && (opponent.id !== null || !!opponent.name?.trim());
}

function TeamLogo({ team }: { team: Team }) {
  const [failed, setFailed] = useState(false);
  return <span className="majestic-management__team-logo" aria-hidden="true">
    {team.logo_url && !failed ? <img src={team.logo_url} alt="" decoding="async" loading="lazy" referrerPolicy="no-referrer"
      onError={() => setFailed(true)} /> : (team.name?.slice(0, 2).toLocaleUpperCase("ru") || "—")}
  </span>;
}

function TeamPlayers({ team, role }: { team: Team; role: string }) {
  const players = [...team.players].sort((left, right) => (right.damage ?? -1) - (left.damage ?? -1));
  return <div className="majestic-management__players">
    <h3><TeamLogo team={team} key={team.logo_url} /><span>{teamName(team)} <small>{role}</small></span></h3>
    {players.length ? <table>
      <thead><tr><th scope="col">Игрок</th><th scope="col">Урон</th><th scope="col">Убийства</th></tr></thead>
      <tbody>{players.map(player => <tr key={player.id}><th scope="row">{player.name}<small>#{player.id}</small></th>
        <td>{score(player.damage)}</td><td>{score(player.kills)}</td></tr>)}</tbody>
    </table> : <p>Данные игроков пока недоступны.</p>}
  </div>;
}

function CaptureRow({ match, familyId, expanded, toggle }: { match: Match; familyId: number; expanded: boolean; toggle: () => void }) {
  const panelId = useId();
  const attacking = match.attacker.id === familyId;
  const home = attacking ? match.attacker : match.defender;
  const opponent = attacking ? match.defender : match.attacker;
  let familyWon: boolean | null = null;
  if (match.winner_family_id !== null) {
    if (match.winner_family_id === familyId) familyWon = true;
    else if (match.winner_family_id === opponent.id) familyWon = false;
  } else if (match.winning_side) {
    familyWon = (match.winning_side === "attacker") === attacking;
  }
  const ended = match.status === "finished" || familyWon !== null;
  let result = ended ? "Завершён" : "Матч";
  if (familyWon === true) result = "Победа";
  else if (familyWon === false) result = "Поражение";
  else if (match.status === "active" || match.status === "started") result = "Идёт бой";
  else if (match.status === "planned" || match.status === "scheduled") result = "Запланирован";
  return <article className="majestic-management__panel majestic-management__match">
    <button type="button" className="majestic-management__match-toggle" aria-expanded={expanded} aria-controls={panelId} onClick={toggle}>
      <span className="majestic-management__match-date">
        <strong>{timestamp(match.started_at)}</strong>
        <small>{match.map_name || (match.zone_id != null ? `Квадрат ${match.zone_id}` : "Семейный капт")}</small>
        <small>{match.source === "historical_export" ? "Историческая выгрузка" : "Majestic API"}</small>
      </span>
      <span className="majestic-management__matchup">
        <span><TeamLogo team={home} key={home.logo_url} /><strong>{teamName(home)}</strong></span>
        <span className="majestic-management__versus">против</span>
        <span><TeamLogo team={opponent} key={opponent.logo_url} /><strong>{teamName(opponent)}</strong></span>
      </span>
      <span className="majestic-management__chip" data-enabled={familyWon === true}>{result}</span>
    </button>
    <div id={panelId} hidden={!expanded}>
      {expanded ? <div className="majestic-management__match-detail">
        <dl><div><dt>Квадрат</dt><dd>{match.zone_id ?? "—"}</dd></div>
          <div><dt>Завершён по МСК</dt><dd>{timestamp(match.ended_at)}</dd></div>
          <div><dt>Игроки в атаке / защите</dt><dd>{score(match.attacker.player_count)} / {score(match.defender.player_count)}</dd></div>
          <div><dt>Рейтинг атаки / защиты</dt><dd>{score(match.attacker.rating)} / {score(match.defender.rating)}</dd></div></dl>
        <div className="majestic-management__scoreboards">
          <TeamPlayers team={home} role={attacking ? "Атака" : "Защита"} />
          <TeamPlayers team={opponent} role={attacking ? "Защита" : "Атака"} />
        </div>
      </div> : null}
    </div>
  </article>;
}

export function MajesticCapturesPage() {
  const { me } = useAuth();
  const allowed = !!(me?.permissions.leadership || me?.permissions.superadmin);
  const [offset, setOffset] = useState(0);
  const [open, setOpen] = useState<number | null>(null);
  const view = useResource<CapturesSnapshot>(allowed ? `/api/admin/majestic-captures?offset=${offset}&limit=${pageSize}` : null,
    undefined, { pollIntervalMs: 25_000 });
  const state = view.data;
  if (!allowed) return <Notice tone="error">Данные по каптам доступны старшему составу GOD Dynasty.</Notice>;
  const period = archivePeriod(state?.archive_start, state?.archive_end);
  const matches = state?.matches.filter(match => hasConfirmedMatchup(match, state.family_id)) ?? [];
  const showWindow = state?.observed_at && state.window_start && state.window_end
    && (!state.total || state.status === "stale" || state.total === state.historical_count);

  return <div className="majestic-management">
    <PageTitle title="Капты семьи" />
    <div className="majestic-management__captures-meta">
      <div className="majestic-management__capture-evidence">
        <p className="majestic-management__meta">{state?.server_name ?? "Phoenix"}
          {state?.observed_at ? <> · Последняя проверка Majestic <time dateTime={state.observed_at}>{timestamp(state.observed_at)} МСК</time></> : null}
        </p>
        {state && (state.total > 0 || state.status !== "loading") ? <p className="majestic-management__meta">
          Архив боёв GOD · {state.total ? `сохранено ${numbers.format(state.total)}` : "пока пуст"}
          {period ? ` · ${period}` : ""}
          {state.historical_count ? ` · из исторической выгрузки ${numbers.format(state.historical_count)}` : ""}
        </p> : null}
        {showWindow ? <p className="majestic-management__meta">
          Окно проверки по серверу · {timestamp(state.window_start)} — {timestamp(state.window_end)} МСК · Проверено записей · {numbers.format(state.upstream_window_count)}
        </p> : null}
      </div>
      {state?.zones_observed_at && state.controlled_zone_count != null ? <dl className="majestic-management__territories">
        <dt>Территории GOD</dt>
        <dd><strong>{numbers.format(state.controlled_zone_count)}</strong>
          <time dateTime={state.zones_observed_at}>{timestamp(state.zones_observed_at)} МСК</time>
        </dd>
      </dl> : null}
    </div>
    {(view.loading && !state) || (state?.status === "loading" && !state.total) ? <LoadingState label="Ждём данные Majestic" /> : null}
    {view.error && !state ? <ErrorState message={view.error} onRetry={() => void view.reload()} /> : null}
    {state?.status === "stale" || (view.error && state) ? <Notice tone="warning">{state.observed_at
      ? "Majestic временно не обновляет историю. Показан результат последней проверки."
      : "Показаны бои из исторической выгрузки. Ждём первую проверку Majestic."}</Notice> : null}
    {state?.status === "unavailable" && !state.matches.length ? <EmptyState title="Данные по каптам пока недоступны">Дождёмся успешного ответа Majestic.</EmptyState> : null}
    {state && (state.status === "ready" || state.status === "stale" || state.matches.length > 0) ? <>
      {!matches.length ? <EmptyState title={state.total ? "На этой странице нет подтверждённых боёв"
        : showWindow ? "В доступном окне Majestic нет каптов GOD" : "Архив боёв пока пуст"}>
        {state.matches.length ? "В сохранённых записях этой страницы не подтверждена пара соперников."
          : state.total ? "Последние сохранённые бои доступны на первой странице." : "В архиве ещё нет боёв с участием GOD."}
      </EmptyState> : <div className="majestic-management__matches">
        {matches.map(match => <CaptureRow key={match.id} match={match} familyId={state.family_id} expanded={open === match.id}
          toggle={() => setOpen(open === match.id ? null : match.id)} />)}
      </div>}
      {state.total > pageSize ? <div className="majestic-management__paging">
        <Button variant="secondary" disabled={offset === 0} onClick={() => { setOpen(null); setOffset(Math.max(offset - pageSize, 0)); }}>Назад</Button>
        <span>{offset + 1}–{offset + state.matches.length} из {state.total}</span>
        <Button variant="secondary" disabled={state.next_offset == null} onClick={() => { setOpen(null); setOffset(state.next_offset ?? offset); }}>Дальше</Button>
      </div> : null}
    </> : null}
  </div>;
}

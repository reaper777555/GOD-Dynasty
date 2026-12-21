import { useState } from "react";
import type { ResourceState } from "../hooks";
import { formatDate, formatNumber } from "../lib";
import type { GameServerStatus, ServerStatusResponse } from "../types";
import "./server-status-list.css";

const projects = [
  { id: "majestic", name: "Majestic RP" },
  { id: "russiaonline", name: "Россия Онлайн" },
] as const;

const labels: Record<GameServerStatus["status"], string> = {
  online: "Онлайн", degraded: "Нестабильно", offline: "Недоступен", unknown: "Нет данных", maintenance: "Техработы",
};

type ProjectFilter = "all" | GameServerStatus["project_id"];
type ServerResource = ResourceState<ServerStatusResponse>;
const amount = (value: number | null | undefined) => value == null ? "—" : formatNumber(value);

function ProjectLogo({ project }: { project: (typeof projects)[number] }) {
  return <span className="project-short" aria-hidden="true">{project.name}</span>;
}

function Status({ status }: { status?: GameServerStatus["status"] }) {
  const value = status ?? "unknown";
  return <span className="game-status-flag" data-state={value}><i aria-hidden="true" />{labels[value]}</span>;
}

export function ServerStatusStrip({ resource, now }: { resource: ServerResource; now: number }) {
  const snapshot = resource.data?.game_servers;
  const phoenix = snapshot?.items?.find(s => s.project_id === "majestic" && s.id.toUpperCase() === "RU15");
  const time = snapshot?.updated_at;
  const stale = snapshot && (snapshot.data_delayed || Boolean(resource.error) || Boolean(time && now - Date.parse(time) > 120_000));
  const fresh = snapshot && !stale && snapshot.status !== "unknown" && !!time;
  return (
    <section className="game-monitor" aria-labelledby="server-status-title">
      <header className="game-monitor__head">
        <h2 id="server-status-title">Онлайн серверов</h2>
        {fresh ? <time dateTime={time!}>{formatDate(time!, true)}</time> : null}
        <a className="server-status__list-link" href="#game-servers">Полный список ↓</a>
      </header>
      {!snapshot ? <p className="game-monitor__notice" role="status">{resource.loading ? "Загружаем данные серверов…" : "Нет данных от источника."}</p> : null}
      {stale ? <p className="game-monitor__notice" role="status">Данные не обновились. {time ? <>Последняя сводка: <time dateTime={time}>{formatDate(time, true)}</time>.</> : "Время последней сводки неизвестно."}</p> : null}
      {snapshot && !stale && !fresh ? <p className="game-monitor__notice" role="status">Актуальность данных не подтверждена.</p> : null}
      <div className="game-monitor__body">
        <div className="game-monitor__phoenix">
          <div><span className="game-monitor__eyebrow">Majestic RP · RU15</span><strong>Phoenix</strong><Status status={fresh ? phoenix?.status : undefined} /></div>
          <dl>
            <div><dt>Игроки</dt><dd>{amount(phoenix?.players)}</dd></div>
            <div><dt>В очереди</dt><dd>{amount(phoenix?.queued_players)}</dd></div>
          </dl>
        </div>
        <div className="game-monitor__projects">
          {projects.map(project => {
            const current = snapshot?.projects.find(item => item.id === project.id);
            return <div className="game-monitor__project" key={project.id}>
              <ProjectLogo project={project} />
              <div><strong>{project.name} · {amount(current?.players)}</strong><small>{current?.online_servers != null && current.servers != null ? `${current.online_servers}/${current.servers} серверов` : "Число серверов недоступно"}</small></div>
            </div>;
          })}
          <div className="game-monitor__total"><strong>Все серверы · {amount(snapshot?.players)}</strong><span>{snapshot?.online_servers != null && snapshot.servers != null ? `${snapshot.online_servers}/${snapshot.servers} серверов` : ""}</span></div>
        </div>
      </div>
    </section>
  );
}

function ServerCard({ server }: { server: GameServerStatus }) {
  return (
    <li className="game-server-card">
      <div className="game-server-card__identity">
        <span className="game-server-card__id">{server.id}</span><strong>{server.name}</strong>
      </div>
      <div className="game-server-card__metrics">
        <Status status={server.status} />
        <span className="game-server-card__count">
          {server.players == null ? "—" : <><b>{formatNumber(server.players)}</b> игр.</>}
          {server.player_capacity == null ? null : <small> / {formatNumber(server.player_capacity)} мест</small>}
        </span>
      </div>
      {server.queued_players == null ? null : <small className="game-server-card__queue">Очередь {formatNumber(server.queued_players)}</small>}
    </li>
  );
}

export function ServerStatusList({ resource, now }: { resource: ServerResource; now: number }) {
  const [filter, setFilter] = useState<ProjectFilter>("all");
  const snapshot = resource.data?.game_servers;
  const items = snapshot?.items ?? [];
  const stale = snapshot?.data_delayed || Boolean(snapshot?.updated_at && now - Date.parse(snapshot.updated_at) > 120_000);
  return (
    <section className="public-section game-server-list" id="game-servers" aria-labelledby="game-server-list-title">
      <header className="game-server-list__header">
        <div><h2 id="game-server-list-title">Игровые серверы{items.length ? ` · ${items.length}` : ""}</h2><p>Выберите проект, чтобы посмотреть его серверы.</p></div>
        <button type="button" className="button button--secondary game-server-list__refresh" disabled={resource.loading} onClick={() => void resource.reload()}>{resource.loading ? "Обновляем…" : "Обновить"}</button>
      </header>
      {resource.error || stale ? <p className="game-server-list__warning" role="status">{items.length ? "Показана последняя полученная сводка." : "Не удалось получить список серверов."}</p> : null}
      {items.length ? <>
        <div className="period-control game-server-list__filter" role="group" aria-label="Игровой проект">
          <button type="button" aria-pressed={filter === "all"} onClick={() => setFilter("all")}>Все серверы</button>
          {projects.map(({ id, name }) => <button type="button" key={id} aria-pressed={filter === id} onClick={() => setFilter(id)}>{name}</button>)}
        </div>
        {projects.filter(({ id }) => filter === "all" || filter === id).map(project => {
          const servers = items.filter(server => server.project_id === project.id);
          return <section className="game-server-list__project" key={project.id} aria-labelledby={`game-servers-${project.id}`}>
            <h3 id={`game-servers-${project.id}`}><ProjectLogo project={project} />{project.name} <span>{servers.length}</span></h3>
            {servers.length ? <ul className="game-server-list__grid">{servers.map(server => <ServerCard key={server.id} server={server} />)}</ul> : <p className="compact-fallback">Список серверов проекта недоступен.</p>}
          </section>;
        })}
      </> : <p className="compact-fallback" role="status">{resource.loading ? "Загружаем список серверов…" : "Список серверов временно недоступен."}</p>}
    </section>
  );
}

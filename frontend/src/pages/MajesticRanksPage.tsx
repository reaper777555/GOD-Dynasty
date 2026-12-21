import { useState } from "react";
import { useAuth } from "../auth";
import { EmptyState, ErrorState, LoadingState, Notice, PageTitle } from "../components/ui";
import { useResource } from "../hooks";
import "./majestic-operations.css";

interface RankPermission { name: string; enabled: boolean }
interface Rank { name: string; level: number; permissions: RankPermission[] }
interface RankSnapshot {
  status: "ready" | "stale" | "unavailable" | "awaiting_capture";
  observed_at: string | null;
  ranks: Rank[];
}

const moscow = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short", timeZone: "Europe/Moscow" });

export function MajesticRanksPage() {
  const { me } = useAuth();
  const allowed = !!(me?.permissions.leadership || me?.permissions.superadmin);
  const resource = useResource<RankSnapshot>(allowed ? "/api/admin/majestic-family/ranks" : null, undefined, { pollIntervalMs: 30_000 });
  const [selected, setSelected] = useState<string>();
  const [query, setQuery] = useState("");
  const rows = resource.data?.ranks ?? [];
  const key = (rank: Rank, index: number) => `${rank.level}:${rank.name}:${index}`;
  const rank = rows.find((row, index) => key(row, index) === selected) ?? rows[0];
  const permissions = rank?.permissions.filter(item => item.name.toLocaleLowerCase("ru").includes(query.trim().toLocaleLowerCase("ru"))) ?? [];
  const observed = resource.data?.observed_at;
  if (!allowed) return <Notice tone="error">Настройки игровых рангов доступны старшему составу GOD Dynasty.</Notice>;

  return <div className="majestic-management">
    <PageTitle title="Игровые ранги" />
    {observed ? <p className="majestic-management__meta">Phoenix · Проверено <time dateTime={observed}>{moscow.format(new Date(observed))} МСК</time></p> : null}
    {resource.loading && !resource.data ? <LoadingState label="Загружаем ранги Majestic" /> : null}
    {resource.error && !resource.data ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
    {resource.data?.status === "stale" || (resource.error && resource.data) ?
      <Notice tone="warning">Показаны последние подтверждённые настройки. Обновление задерживается.</Notice> : null}
    {resource.data && !rank ? <EmptyState title="Ждём настройки рангов">Список появится после полной выгрузки из Majestic ID.</EmptyState> : null}
    {rank ? <div className="majestic-management__matrix">
      <nav className="majestic-management__panel majestic-management__ranks" aria-label="Игровые ранги">
        {rows.map((row, index) => <button type="button" key={key(row, index)} aria-pressed={row === rank}
          onClick={() => setSelected(key(row, index))}><span>{row.name}</span><strong>{row.level}</strong></button>)}
      </nav>
      <section className="majestic-management__panel" aria-labelledby="permissions-title">
        <header className="majestic-management__panel-header">
          <div><h2 id="permissions-title">{rank.name}</h2><small>{rank.permissions.filter(item => item.enabled).length} из {rank.permissions.length} возможностей включено</small></div>
          <input type="search" aria-label="Поиск по возможностям" placeholder="Найти возможность" value={query} onChange={event => setQuery(event.target.value)} />
        </header>
        {permissions.length ? <ul className="majestic-management__permissions">
          {permissions.map((item, index) => <li key={`${item.name}:${index}`}><span>{item.name}</span><span className="majestic-management__chip" data-enabled={item.enabled}>
            {item.enabled ? "Включено" : "Выключено"}</span></li>)}
        </ul> : <p className="majestic-management__empty">Возможности не найдены.</p>}
      </section>
    </div> : null}
  </div>;
}

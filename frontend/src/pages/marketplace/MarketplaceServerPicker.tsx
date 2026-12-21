import { useRef, useState } from "react";
import type { Server } from "./catalog";

export function MarketplaceServerPicker({ selected, servers, onSelect }: {
  selected: string;
  servers: Server[];
  onSelect: (id: string) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [query, setQuery] = useState("");
  const isRussia = selected.startsWith("RO");
  const project = isRussia ? "russiaonline" : "majestic";
  const records = servers.filter(item => item.project_id === project);
  const current = records.find(server => server.id === selected) ?? { id: selected, name: selected, project_id: project };
  const shown = records.filter(server => `${server.name} ${server.id}`.toLowerCase().includes(query.toLowerCase().trim()));
  return <>
    <button type="button" className="market-server-button" aria-label={`Сервер · ${current.name === current.id ? current.id : current.name + " · " + current.id}`}
      aria-haspopup="dialog" onClick={() => { setQuery(""); dialog.current?.showModal(); }}>
      <span>{current.name}
        {current.name !== current.id ? <small>{current.id}</small> : null}</span>
      <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="m4 6 4 4 4-4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" /></svg>
    </button>
    <dialog ref={dialog} className="market-server-dialog market-dialog" aria-labelledby="market-server-title"
      onClick={event => { if (event.target === event.currentTarget) dialog.current?.close(); }}>
      <section className="market-dialog__surface">
        <header className="market-dialog__header">
          <h2 id="market-server-title">Выбрать сервер</h2>
          <button type="button" className="market-subtle" aria-label="Закрыть выбор сервера" onClick={() => dialog.current?.close()}>×</button>
        </header>
        <input autoFocus className="market-server-dialog__search" type="search" aria-label="Найти сервер"
          placeholder="Название или код сервера" value={query} onChange={event => setQuery(event.target.value)} />
        <div className="market-server-grid">
          {shown.map(server => <button type="button" key={server.id} aria-pressed={server.id === selected}
            onClick={() => { dialog.current?.close(); onSelect(server.id); }}>
            <span><strong>{server.name}</strong>{server.name !== server.id ? <small>{server.id}</small> : null}</span>
          </button>)}
        </div>
        {!shown.length ? <p role="status">Серверы не найдены.</p> : null}
      </section>
    </dialog>
  </>;
}

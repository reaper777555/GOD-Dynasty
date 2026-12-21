import { useRef, useState, type FormEvent } from "react";
import type { CatalogFacets } from "./catalog";
import type { Filter } from "./marketplaceOptions";

function choices(field: Filter, facets?: CatalogFacets) {
  return field.options ?? (field.facet ? facets?.[field.facet]?.map(({ value, label }) => [value, label]) : []) ?? [];
}

export function MarketplaceFilters({ fields, params, facets, unavailable, onApply }: {
  fields: Filter[];
  params: URLSearchParams;
  facets?: CatalogFacets;
  unavailable?: string[];
  onApply: (values: URLSearchParams) => void;
}) {
  const panel = useRef<HTMLDetailsElement>(null);
  const [error, setError] = useState("");
  const active = fields.filter(field => Boolean(params.get(field.name)));

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const changed = new URLSearchParams(Array.from(new FormData(event.currentTarget), ([name, value]) => [name, String(value)]));
    for (const prefix of ["price", "sold", "count"]) {
      const min = changed.get(`${prefix}_min`);
      const max = changed.get(`${prefix}_max`);
      if (min && max && Number(min) > Number(max)) {
        setError("Верхнее значение диапазона должно быть не меньше нижнего.");
        return;
      }
    }
    onApply(cleanFilters(changed));
    setError("");
    if (panel.current) panel.current.open = false;
  }

  function remove(key?: string) {
    const next = new URLSearchParams();
    if (key) {
      for (const field of active) {
        if (field.name !== key) next.set(field.name, params.get(field.name)!);
      }
    }
    onApply(next);
  }

  return <div className="market-filter-area">
    <details className="market-filter-panel" ref={panel}>
      <summary>Фильтры{active.length ? <small>{active.length}</small> : null}</summary>
      <form onSubmit={submit} className="market-filter-form" key={active.map(field => params.get(field.name)).join("\u0001")}>
        <div className="market-filter-fields">
          {fields.map(field => {
            const value = params.get(field.name) ?? "";
            const options = choices(field, facets);
            const blocked = unavailable?.includes(field.name) && !value;
            if (field.facet && !options.length && !value) return null;
            if (field.type === "check") return <label className="market-filter-check" key={field.name}>
              <input type="checkbox" name={field.name} value="1" defaultChecked={Boolean(value)} disabled={blocked} />{field.label}
            </label>;
            return <label key={field.name}>{field.label}
              {field.type === "options" ? <select name={field.name} defaultValue={value} disabled={blocked}>
                <option value="">Любое</option>
                {value && !options.some(([key]) => key === value) ? <option value={value}>{value}</option> : null}
                {options.map(([key, label]) => <option value={key} key={key}>{label}</option>)}
              </select> : <input name={field.name} type={field.type === "number" ? "number" : "text"} defaultValue={value} disabled={blocked}
                min={field.type === "number" ? 0 : undefined} max={field.type === "number" ? 1_000_000_000_000_000 : undefined}
                maxLength={field.type === "string" ? 100 : undefined}
                inputMode={field.type === "number" ? "numeric" : undefined} />}
              {blocked ? <small>Недоступно для части позиций.</small> : null}
            </label>;
          })}
        </div>
        <footer><button type="submit" className="market-action">Применить</button>
          <button type="button" className="market-subtle" onClick={() => { remove(); setError(""); if (panel.current) panel.current.open = false; }}>Сбросить</button></footer>
        {error ? <p role="alert">{error}</p> : null}
      </form>
    </details>
    {active.length ? <div className="market-filter-chips" aria-label="Активные фильтры">
      {active.map(field => {
        const value = params.get(field.name)!;
        const label = choices(field, facets).find(([key]) => key === value)?.[1] ?? value;
        return <button type="button" key={field.name} onClick={() => remove(field.name)} aria-label={`Убрать фильтр «${field.label}»`}>
          {field.label}{field.type === "check" ? "" : ` · ${label}`} <span aria-hidden="true">×</span>
        </button>;
      })}
    </div> : null}
  </div>;
}

function cleanFilters(data: URLSearchParams) {
  for (const [key, value] of Array.from(data)) {
    if (!value.trim()) data.delete(key);
    else data.set(key, value.trim());
  }
  return data;
}

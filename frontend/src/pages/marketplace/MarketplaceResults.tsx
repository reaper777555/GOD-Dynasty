import { useRef, useState, type KeyboardEvent } from "react";
import { Link } from "react-router-dom";
import { MarketplaceArrow } from "./MarketplaceArrow";
import { sectionLabel, type Catalog, type CatalogItem, type MarketView } from "./catalog";

const sales = new Intl.NumberFormat("ru-RU");

function thumbnail(url: string) {
  if (!url.startsWith("/api/marketplace/media?")) return url;
  const params = new URLSearchParams(url.slice(url.indexOf("?") + 1));
  if (params.get("path")?.startsWith("/api/majestic/")) params.set("variant", "card");
  return `/api/marketplace/media?${params}`;
}

function Thumbnail({ item, eager, variants, onVariant }: {
  item: CatalogItem; eager: boolean; variants: number; onVariant: (offset: number) => void;
}) {
  const urls = [...new Set([item.image, ...item.images_preview ?? []].filter((url): url is string => Boolean(url)))];
  const [index, setIndex] = useState(0);
  const [failed, setFailed] = useState<string>();
  const selected = Math.min(index, urls.length - 1);
  const url = urls[selected];
  const canSwitch = variants > 1 || urls.length > 1;
  function move(offset: number) {
    if (variants > 1) onVariant(offset);
    else setIndex((selected + offset + urls.length) % urls.length);
  }
  function keyboard(event: KeyboardEvent<HTMLDivElement>) {
    if (!canSwitch || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    move(event.key === "ArrowLeft" ? -1 : 1);
  }
  return <div className="market-thumbnail" onKeyDown={keyboard}>
    {canSwitch ? <button type="button" className="market-arrow" aria-label={(variants > 1 ? "Предыдущая расцветка · " : "Предыдущее фото · ") + item.title} onClick={() => move(-1)}>
      <MarketplaceArrow direction="previous" />
    </button> : null}
    <div className="market-thumbnail__image">
      {url && failed !== url ? <img src={thumbnail(url)} alt="" width="48" height="39"
        loading={eager && index === 0 ? "eager" : "lazy"} decoding="async" onError={() => setFailed(url)} />
        : <span role="img" aria-label="Фото недоступно">—</span>}
    </div>
    {canSwitch ? <button type="button" className="market-arrow" aria-label={(variants > 1 ? "Следующая расцветка · " : "Следующее фото · ") + item.title} onClick={() => move(1)}>
      <MarketplaceArrow direction="next" />
    </button> : null}
  </div>;
}

function money(item: CatalogItem, view: MarketView) {
  if (view === "catalog") return item.catalog_price?.label || item.price?.label || "—";
  const stats = item.live_market;
  return (stats?.reference_only ? stats.referencePriceLabel : stats?.averagePriceLabel) || item.price?.label || "—";
}

function MarketEvidence({ item, period, labelSales = false }: { item: CatalogItem; period?: Catalog["market_period"]; labelSales?: boolean }) {
  const stats = item.live_market;
  const sold = stats?.soldCount;
  const verified = !stats?.reference_only && typeof sold === "number" && Number.isSafeInteger(sold) && sold >= 0;
  const sample = verified && sold === 0 ? "Продаж за период нет"
    : verified && sold < 5 ? "Малая выборка" : null;
  const range = stats?.periodLabel || period?.label;
  const updated = stats?.lastUpdatedLabel || period?.last_updated_label;
  return <div className="market-price-evidence">
    <span>{labelSales ? <small>Продано </small> : null}{verified ? sales.format(sold) : stats?.soldCountLabel || "—"}</span>
    {range && !stats?.reference_only ? <small>{range}</small> : null}
    {updated ? <small>Обновлено {updated} МСК</small> : null}
    {sample ? <small className="market-sample-note">{sample}</small> : null}
  </div>;
}

function range(item: CatalogItem) {
  const min = item.live_market?.minPriceLabel;
  const max = item.live_market?.maxPriceLabel;
  return min && max && min !== "—" && max !== "—" ? `${min} – ${max}` : "—";
}

function ItemTitle({ item, href, back, view }: { item: CatalogItem; href: string; back: string; view: MarketView }) {
  const detailAvailable = item.detail_available !== false && Boolean(item.id || item.catalog_id);
  const caption = item.section_title || item.badge || (item.section ? sectionLabel(item.section, view) : "");
  return <div className="market-item-title">
    {detailAvailable ? <Link to={href} state={{ marketBack: back }}>{item.title}</Link> : <strong>{item.title}</strong>}
    {caption ? <small>{caption}</small> : null}
  </div>;
}

function CompareButton({ item, selected, onSelect }: { item: CatalogItem; selected: boolean; onSelect?: (item: CatalogItem) => void }) {
  return onSelect ? <button type="button" className="market-compare-add" aria-pressed={selected}
    onClick={() => onSelect(item)} aria-label={`${selected ? "Убрать из сравнения" : "Сравнить"} · ${item.title}`}>
    {selected ? "✓" : "+"}
  </button> : null;
}

function SaveButton({ title, selected, onClick }: { title: string; selected: boolean; onClick: () => void }) {
  return <button className="market-save-button" type="button" aria-pressed={selected} onClick={onClick}
    aria-label={(selected ? "Удалить из сохранённых · " : "Сохранить · ") + title}>{selected ? "★" : "☆"}</button>;
}

function ProductEntry({ item, index, back, view, layout, link, selected, onCompare, saved, onSave, period }: {
  item: CatalogItem;
  index: number;
  back: string;
  view: MarketView;
  layout: "list" | "grid";
  link: (item: CatalogItem) => string;
  selected: boolean;
  onCompare?: (item: CatalogItem) => void;
  saved: ReadonlySet<string>;
  onSave: (href: string, title: string) => void;
  period?: Catalog["market_period"];
}) {
  const [variantIndex, setVariantIndex] = useState(0);
  const variants = view === "catalog" ? item.card_variants?.filter(variant => Boolean(variant.detail_id)) ?? [] : [];
  const variant = variants[variantIndex];
  const current = variant ? {
    ...item, id: variant.detail_id, catalog_id: variant.detail_id, title: variant.title || item.title,
    image: variant.image, images_preview: [], catalog_price: variant.price, price: variant.price,
  } : item;
  const market = view === "market";
  const priceCaption = !market ? "Цена" : current.live_market?.reference_only ? "Справочная цена"
    : current.live_market?.averagePriceLabel ? "Средняя" : "Цена";
  const href = link(current);
  const thumb = <Thumbnail item={current} eager={index < 4} variants={variants.length}
    onVariant={offset => setVariantIndex((variantIndex + offset + variants.length) % variants.length)} />;
  const title = <ItemTitle item={current} href={href} back={back} view={view} />;
  const actions = <>
    <CompareButton item={item} selected={selected} onSelect={onCompare} />
    {current.detail_available !== false ? <SaveButton title={current.title} selected={saved.has(href)} onClick={() => onSave(href, current.title)} /> : null}
  </>;
  if (layout === "grid") return <article className="market-product-card">
    {thumb}{title}<div className="market-product-card__metrics">
      <span><small>{priceCaption}</small><b>{money(current, view)}</b></span>
      {market ? <MarketEvidence item={current} period={period} labelSales /> : null}
      {actions}
    </div>
  </article>;
  return <tr>
    <td className="market-thumb-col">{thumb}</td>
    <td>{title}</td>
    <td className="market-table-number">{money(current, view)}
      {market && priceCaption !== "Средняя" ? <small className="market-price-evidence">{priceCaption}</small> : null}</td>
    {market ? <>
      <td className="market-wide-col market-table-number">{range(current)}</td>
      <td className="market-table-number"><MarketEvidence item={current} period={period} /></td>
      <td className="market-wide-col market-table-number">{current.live_market?.totalCountLabel ?? "—"}</td>
    </> : <td className="market-wide-col market-table-facts">
      {current.stats?.filter(fact => fact.value !== "—").slice(0, 2).map(fact => <span key={fact.label}>{fact.label} {fact.value}</span>)}
    </td>}
    <td className="market-table-actions"><div>{actions}</div></td>
  </tr>;
}

export function MarketplaceResults({ items, back, view, layout, link, compare, onCompare, saved, onSave, period }: {
  items: CatalogItem[];
  back: string;
  view: MarketView;
  layout: "list" | "grid";
  link: (item: CatalogItem) => string;
  compare: CatalogItem[];
  onCompare?: (item: CatalogItem) => void;
  saved: ReadonlySet<string>;
  onSave: (href: string, title: string) => void;
  period?: Catalog["market_period"];
}) {
  const entries = items.map((item, index) => <ProductEntry key={item.id} {...{ item, index, back, view, layout, link, onCompare, saved, onSave, period }}
    selected={compare.some(entry => String(entry.id) === String(item.id))} />);
  const market = view === "market";
  if (layout === "grid") return <div className="market-product-grid">{entries}</div>;
  return <table className="market-product-table">
    <thead><tr><th scope="col" className="market-thumb-col">Фото</th><th scope="col">Название</th>
      <th scope="col">{market ? "Средняя цена" : "Цена"}</th>
      {market ? <>
        <th scope="col" className="market-wide-col">Диапазон цен</th><th scope="col">Продано</th>
        <th scope="col" className="market-wide-col">На сервере</th>
      </> : <th scope="col" className="market-wide-col">Характеристики</th>}
      <th scope="col" className="market-table-actions"><span className="market-sr">Действия</span></th>
    </tr></thead>
    <tbody>{entries}</tbody>
  </table>;
}

export function CompareTray({ items, view, selectedCount, unavailable, loading, shareHref, onRemove, onClear }: {
  items: CatalogItem[];
  view: MarketView;
  selectedCount: number;
  unavailable: number;
  loading: boolean;
  shareHref: string;
  onRemove: (item: CatalogItem) => void;
  onClear: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const shareField = useRef<HTMLInputElement>(null);
  const [shareStatus, setShareStatus] = useState<"idle" | "copied" | "manual">("idle");
  const shareURL = new URL(shareHref, window.location.origin).href;
  if (!selectedCount) return null;
  const labels = [...new Set(items.flatMap(item => item.stats?.map(fact => fact.label) ?? []))].slice(0, 15);
  function stat(item: CatalogItem, label: string) {
    return item.stats?.find(fact => fact.label === label)?.value ?? "—";
  }
  async function copyComparison() {
    try {
      await navigator.clipboard.writeText(shareURL);
      setShareStatus("copied");
    } catch {
      setShareStatus("manual");
      requestAnimationFrame(() => { shareField.current?.focus(); shareField.current?.select(); });
    }
  }
  return <aside className="market-compare" aria-label="Сравнение транспорта">
    <strong>Сравнение {selectedCount}/3</strong>
    <div className="market-filter-chips">{items.map(item => <button key={item.id} type="button"
      aria-label={`Убрать из сравнения · ${item.title}`} onClick={() => { if (items.length === 1) dialog.current?.close(); onRemove(item); }}>
      {item.title} <span aria-hidden="true">×</span>
    </button>)}</div>
    <button type="button" className="market-subtle" onClick={onClear}>Очистить</button>
    <button type="button" className="market-subtle" onClick={copyComparison}>Копировать ссылку на сравнение</button>
    <button className="market-action" type="button" disabled={items.length < 2} onClick={() => dialog.current?.showModal()}>Сравнить</button>
    {loading ? <small role="status">Загружаем модели…</small> : null}
    {unavailable ? <small role="status">Недоступных моделей на этом сервере: {unavailable}</small> : null}
    {shareStatus === "copied" ? <small role="status">Ссылка скопирована.</small> : null}
    {shareStatus === "manual" ? <input ref={shareField} aria-label="Ссылка на сравнение" value={shareURL} readOnly /> : null}
    <dialog ref={dialog} className="market-dialog market-compare-dialog" aria-labelledby="market-compare-title">
      <section className="market-dialog__surface">
        <header className="market-dialog__header"><h2 id="market-compare-title">Сравнение транспорта</h2>
          <button type="button" className="market-subtle" aria-label="Закрыть сравнение" onClick={() => dialog.current?.close()}>×</button>
        </header>
        <div className="market-compare-dialog__table">
          <table><thead><tr><th scope="col">Показатель</th>{items.map(item => <th key={item.id} scope="col">{item.title}</th>)}</tr></thead>
            <tbody><tr><th scope="row">{view === "market" ? "Средняя цена" : "Цена"}</th>{items.map(item => <td key={item.id}>{money(item, view)}</td>)}</tr>
              {view === "market" ? <tr><th scope="row">Продано</th>{items.map(item => <td key={item.id}>{item.live_market?.soldCountLabel ?? "—"}</td>)}</tr> : null}
              {labels.map(label => <tr key={label}><th scope="row">{label}</th>{items.map(item => <td key={item.id}>{stat(item, label)}</td>)}</tr>)}
            </tbody>
          </table>
        </div>
      </section>
    </dialog>
  </aside>;
}

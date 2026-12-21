import { Disconnected, useFeatures } from "../../features";
import "./marketplace.css";
import { lazy, Suspense, useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { Link, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  defaultServer, isMarketKind, marketRoot, prefetchMarketplace, sectionLabel, useMarketplace,
  type Catalog, type CatalogItem, type MarketView, type Server,
} from "./catalog";
import { MarketplaceArrow } from "./MarketplaceArrow";
import MarketplaceDetails from "./MarketplaceDetails";
import { MarketplaceFilters } from "./MarketplaceFilters";
import { CompareTray, MarketplaceResults } from "./MarketplaceResults";
import { MarketplaceServerPicker } from "./MarketplaceServerPicker";
import { defaultSection, detailPath, filtersFor, listingPath, listingRequest, pageSizes, sectionsFor, sortsFor, switchSection } from "./marketplaceOptions";
import { comparisonFrom, comparisonHref, comparisonLimit, readSavedSearches, savedSearchHref,
  saveSearches, useMarketComparison, type SavedSearch } from "./marketplacePersonal";

const extraTools = import.meta.env.VITE_MARKET_TOOLS === "true";
const OptionalAuction = extraTools ? lazy(() => import("./MarketplaceAuction")) : null;
const OptionalEditor = extraTools ? lazy(() => import("./MarketplaceEditor")) : null;
const count = new Intl.NumberFormat("ru-RU");
const projects = [
  { id: "majestic", title: "Majestic RP", defaultServer },
  { id: "russiaonline", title: "Россия Онлайн", defaultServer: "RO1" },
] as const;
type Project = typeof projects[number]["id"];
type Layout = "list" | "grid";
type Suggestion = { id?: string | number; title?: string; label?: string; value?: string; section?: string; kind?: string };
type SavedItem = { href: string; title: string };

function readSaved(): SavedItem[] {
  try {
    const values: unknown = JSON.parse(localStorage.getItem("god.market.saved") || "[]");
    if (!Array.isArray(values)) return [];
    return values.filter((item): item is SavedItem => typeof item?.href === "string" &&
      /^\/marketplace(?:\/|\?)/.test(item.href) && typeof item.title === "string").slice(0, 100);
  } catch { return []; }
}

function SavedItems({ items, searches, onRemove, onRemoveSearch }: {
  items: SavedItem[]; searches: SavedSearch[];
  onRemove: (href: string, title: string) => void;
  onRemoveSearch: (href: string) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  return <>
    <button type="button" className="market-subtle" onClick={() => dialog.current?.showModal()}>
      <span aria-hidden="true">☆</span> Сохранённые{items.length + searches.length ? ` · ${items.length + searches.length}` : ""}
    </button>
    <dialog ref={dialog} className="market-dialog" aria-labelledby="market-saved-title">
      <section className="market-dialog__surface">
        <header className="market-dialog__header"><h2 id="market-saved-title">Сохранённое</h2>
          <button type="button" className="market-subtle" aria-label="Закрыть сохранённые" onClick={() => dialog.current?.close()}>×</button>
        </header>
        <p className="market-muted">Данные хранятся в этом браузере.</p>
        <h3>Поиски</h3>
        {searches.length ? <ul className="market-saved-list">{searches.map(search => <li key={search.href}>
          <Link to={search.href} onClick={() => dialog.current?.close()}>{search.title}</Link>
          <button type="button" className="market-subtle" aria-label={`Удалить поиск · ${search.title}`}
            onClick={() => onRemoveSearch(search.href)}>×</button>
        </li>)}</ul> : <p>Сохраните текущие параметры каталога, чтобы открыть их снова.</p>}
        <h3>Позиции</h3>
        {items.length ? <ul className="market-saved-list">{items.map(item => <li key={item.href}>
          <Link to={item.href} onClick={() => dialog.current?.close()}>{item.title}</Link>
          <button type="button" className="market-subtle" aria-label={"Удалить · " + item.title} onClick={() => onRemove(item.href, item.title)}>×</button>
        </li>)}</ul> : <p>Нажмите звезду рядом с позицией, чтобы сохранить её.</p>}
      </section>
    </dialog>
  </>;
}

function MarketHeader() {
  const { discord } = useFeatures();
  return <header className="market-header"><div className="market-header__inner">
    <a className="market-brand" href="/"><img src="/community.svg" alt="" width="34" height="34" />GOD Dynasty</a>
    <nav className="market-header__links" aria-label="Основная навигация">
      <a href="/news">Новости</a><a href="/leaderboard">Рейтинг</a>
      <a href={marketRoot} aria-current="page">Маркет</a><a href="/tradehelper">TradeHelper</a>
    </nav>
    {!discord ? null : extraTools ? <a className="market-action" href="/dashboard">Кабинет</a>
      : <a className="market-action" href="/oauth/start?return_to=%2Fdashboard">Войти</a>}
  </div></header>;
}

function MarketNotice({ message, retry }: { message: string; retry?: () => void }) {
  return <div className="market-notice" role="status"><p>{message}</p>
    {retry ? <button type="button" className="market-action" onClick={retry}>Повторить</button> : null}
  </div>;
}

function MarketSearch({ initial, filter, onSubmit, onSelect }: {
  initial: string;
  filter: string;
  onSubmit: (value: string) => void;
  onSelect: (item: Suggestion, label: string) => void;
}) {
  const id = useId();
  const [value, setValue] = useState(initial);
  const [candidate, setCandidate] = useState("");
  const [focused, setFocused] = useState(false);
  const [cursor, setCursor] = useState(-1);
  useEffect(() => {
    if (!focused || value.trim().length < 2) {
      setCandidate("");
      return;
    }
    const timer = window.setTimeout(() => setCandidate(value.trim()), 260);
    return () => window.clearTimeout(timer);
  }, [value, focused]);
  const showCandidate = focused && candidate === value.trim() && candidate.length >= 2;
  const suggestions = useMarketplace<{ items: Suggestion[] }>(
    showCandidate ? "/api/marketplace/suggest?" + filter + "&q=" + encodeURIComponent(candidate) : null, { poll: false },
  );
  const options = (suggestions.data?.items ?? []).map(item => ({
    item, label: item.title || item.label || item.value || "",
  })).filter(option => option.label).slice(0, 8);
  const expanded = showCandidate && options.length > 0;

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setFocused(false);
    onSubmit(value.trim());
  }

  function select(index: number) {
    const option = options[index];
    if (!option) return;
    setFocused(false);
    setCursor(-1);
    onSelect(option.item, option.label);
  }

  function keys(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Escape") {
      setFocused(false);
      setCursor(-1);
    }
    if (!expanded) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setCursor(index => index < 0 ? (event.key === "ArrowDown" ? 0 : options.length - 1)
        : (index + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length);
    }
    if (event.key === "Enter" && cursor >= 0) {
      event.preventDefault();
      select(cursor);
    }
  }

  return <form className="market-search" onSubmit={submit} role="search">
    <label className="market-search__field">
      <span className="market-sr">Поиск по названию или коду</span>
      <svg className="market-search__icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
        strokeWidth="1.8" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5" /><path d="m16 16 5 5" /></svg>
      <input role="combobox" type="search" autoComplete="off" value={value} maxLength={160} placeholder="Название, модель или код"
        aria-autocomplete="list" aria-expanded={expanded} aria-controls={id}
        aria-activedescendant={expanded && cursor >= 0 ? id + "-" + cursor : undefined}
        onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}
        onChange={event => { setValue(event.target.value); setFocused(true); setCursor(-1); }} onKeyDown={keys} />
    </label>
    {initial ? <button type="button" className="market-subtle" aria-label="Сбросить поиск"
      onClick={() => { setValue(""); setFocused(false); onSubmit(""); }}>×</button> : null}
    <button className="market-action" type="submit">Найти</button>
    <ul className="market-suggestions" role="listbox" id={id} aria-label="Подсказки поиска" hidden={!expanded}>
      {options.map(({ item, label }, index) => <li key={String(item.id ?? label) + "-" + index}
        id={id + "-" + index} role="option" aria-selected={index === cursor}
        onMouseDown={event => event.preventDefault()} onClick={() => select(index)}>{label}</li>)}
    </ul>
  </form>;
}

function layoutPreference(): Layout {
  try {
    return localStorage.getItem("god.market.layout") === "grid" ? "grid" : "list";
  } catch { return "list"; }
}

export function MarketplacePage() {
  return useFeatures().market ? <ConnectedMarketplacePage /> : <main id="main-content"><Disconnected service="market" /></main>;
}

function ConnectedMarketplacePage() {
  const { kind: segment, itemId: marketId } = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const [layout, setLayout] = useState<Layout>(layoutPreference);
  const [compareLimit, setCompareLimit] = useState(false);
  const [saved, setSaved] = useState(readSaved);
  const [searches, setSearches] = useState(readSavedSearches);
  const [searchStatus, setSearchStatus] = useState("");
  const previousServers = useRef<Record<Project, string>>({ majestic: defaultServer, russiaonline: "RO1" });
  const view: MarketView = params.get("view") === "catalog" ? "catalog" : "market";
  const rawServer = params.get("server_id")?.toUpperCase();
  const server = rawServer && /^(RU(?:[1-9]|1[0-9])|RO[1-3])$/.test(rawServer) ? rawServer : defaultServer;
  const project: Project = server.startsWith("RO") ? "russiaonline" : "majestic";
  const activeTab = extraTools ? params.get("tab") : null;
  const inMarket = activeTab !== "auctions" && activeTab !== "editor";
  const sections = sectionsFor(view, server);
  const section = segment || defaultSection(view);
  const available = sections.includes(section);
  const itemId = view === "catalog" ? params.get("item") || null : marketId || null;
  const query = (params.get("q") || "").slice(0, 160);
  const fieldList = filtersFor(view, section, server);
  const sortOptions = sortsFor(view, section, server);
  const search = listingRequest(view, section, server, params);
  const url = "/api/marketplace/catalog?" + search;
  const listing = useMarketplace<Catalog>(inMarket && !itemId && available ? url : null);
  const serverList = useMarketplace<{ servers: Server[] }>(inMarket ? "/api/marketplace/servers" : null, { maxAge: 120_000 });
  const pagination = listing.data?.pagination;
  const period = listing.data?.market_period;
  const facets = view === "market" ? listing.data?.facets?.vehicle : listing.data?.active_facets ?? listing.data?.facets;
  const sectionFacets = view === "market" ? listing.data?.market_kinds : listing.data?.facets?.sections;
  const back = listingPath(view, section, params);
  const storedBack = typeof location.state?.marketBack === "string" ? location.state.marketBack : null;
  const fallbackBack = new URLSearchParams(params);
  fallbackBack.delete("item");
  const compareAllowed = section === "vehicles" || section === "transport";
  const comparisonIds = inMarket && compareAllowed && !itemId ? comparisonFrom(params) : [];
  const comparison = useMarketComparison(comparisonIds, listing.data?.items ?? [], view, server);
  const currentSearch = savedSearchHref(view, section, server, params);
  const suggestParams = new URLSearchParams({ view, server_id: server });
  if (view === "market") suggestParams.set("kind", section);
  else if (section !== "all") suggestParams.set("section", section);

  useEffect(() => {
    previousServers.current[project] = server;
  }, [project, server]);
  useEffect(() => {
    if (itemId) window.scrollTo({ top: 0, left: 0, behavior: "instant" });
  }, [itemId]);

  function enterView(nextView: MarketView, target: string, nextServer = server) {
    const next = new URLSearchParams();
    next.set("server_id", nextServer);
    if (query) next.set("q", query);
    if (params.has("per_page")) next.set("per_page", params.get("per_page")!);
    const openAllReference = nextView === "catalog" && nextServer.startsWith("RO")
      && target !== "transport" && (view !== nextView || nextServer !== server);
    const nextSection = !openAllReference && sectionsFor(nextView, nextServer).includes(target) ? target : defaultSection(nextView);
    navigate(listingPath(nextView, nextSection, next));
  }

  function enterParams(target: string) {
    const next = new URLSearchParams();
    next.set("server_id", server);
    if (query) next.set("q", query);
    if (params.has("per_page")) next.set("per_page", params.get("per_page")!);
    return { href: listingPath(view, target, next), request: listingRequest(view, target, server, next) };
  }

  function updateList(key: string, value: string) {
    const next = new URLSearchParams(params);
    next.delete("item");
    if (key !== "page") next.delete("page");
    if (value) next.set(key, value);
    else next.delete(key);
    navigate(listingPath(view, section, next));
  }

  function applyFilters(values: URLSearchParams) {
    const next = new URLSearchParams(params);
    next.delete("page");
    for (const field of fieldList) {
      const value = values.get(field.name);
      if (value) next.set(field.name, value);
      else next.delete(field.name);
    }
    navigate(listingPath(view, section, next));
  }

  function handleSuggestion(item: Suggestion, label: string) {
    const stable = String(item.id ?? "");
    if (view === "market") {
      const match = /^market-([a-z]+)-[a-f0-9]{20}$/.exec(stable);
      if (match && sections.includes(match[1])) {
        navigate(detailPath(view, match[1], stable, server), { state: { marketBack: back } });
        return;
      }
    } else if (/^\d+$|^clothing-[a-z0-9_-]+$/i.test(stable)) {
      navigate(detailPath(view, section, stable, server), { state: { marketBack: back } });
      return;
    }
    updateList("q", label);
  }

  function toggleCompare(item: CatalogItem) {
    const id = String(item.id);
    const selected = comparisonIds.includes(id);
    if (!selected && comparisonIds.length >= comparisonLimit) { setCompareLimit(true); return; }
    updateComparison(selected ? comparisonIds.filter(value => value !== id) : [...comparisonIds, id]);
  }

  function updateComparison(ids: string[]) {
    setCompareLimit(false);
    const next = new URLSearchParams(params);
    next.delete("compare");
    ids.forEach(id => next.append("compare", id));
    navigate(listingPath(view, section, next), { replace: true });
  }

  function updateSearches(next: SavedSearch[], message: string) {
    setSearches(next);
    setSearchStatus(saveSearches(next) ? message : "Браузер не разрешил сохранить поиск на будущее.");
  }

  function toggleSearch() {
    if (searches.some(item => item.href === currentSearch)) {
      updateSearches(searches.filter(item => item.href !== currentSearch), "Поиск удалён.");
      return;
    }
    const filters = fieldList.flatMap(({ name, label, type, options }) => {
      const value = search.get(name);
      if (!value) return [];
      const caption = options?.find(([key]) => key === value)?.[1] ?? value;
      return [type === "check" ? label : `${label} ${caption}`];
    });
    const selectedSort = search.get("sort");
    const sortLabel = selectedSort !== sortOptions[0]?.[0] ? sortOptions.find(([key]) => key === selectedSort)?.[1] : "";
    const title = [server, sectionLabel(section, view), query, ...filters, sortLabel]
      .filter(Boolean).join(" · ").slice(0, 220);
    updateSearches([{ href: currentSearch, title }, ...searches].slice(0, 30), "Поиск сохранён.");
  }

  function chooseLayout(next: Layout) {
    setLayout(next);
    try { localStorage.setItem("god.market.layout", next); } catch { /* Browser storage may be disabled. */ }
  }

  function toggleSaved(href: string, title: string) {
    const next = (saved.some(item => item.href === href)
      ? saved.filter(item => item.href !== href) : [{ href, title }, ...saved]).slice(0, 100);
    setSaved(next);
    try { localStorage.setItem("god.market.saved", JSON.stringify(next)); } catch { /* Browser storage may be disabled. */ }
  }

  const pageTo = (value: number) => {
    const next = new URLSearchParams(params);
    if (value === 1) next.delete("page");
    else next.set("page", String(value));
    return listingPath(view, section, next);
  };

  return <div className="market-shell">
    <a className="market-skip" href="#market-main">К содержанию</a>
    <MarketHeader />
    <main id="market-main" className="market-body">
      {!itemId ? <header className="market-heading"><h1>Маркетплейс</h1></header> : null}
      {extraTools ? <nav className="market-workspace" aria-label="Разделы маркета">
        <Link to={marketRoot} aria-current={inMarket ? "page" : undefined}>Каталог</Link>
        <Link to={marketRoot + "?tab=auctions"} aria-current={activeTab === "auctions" ? "page" : undefined}>Аукцион</Link>
        <Link to={marketRoot + "?tab=editor"} aria-current={activeTab === "editor" ? "page" : undefined}>Редактор</Link>
      </nav> : null}
      {inMarket ? <>
        <section className="market-navigation" aria-label="Управление каталогом">
          <div className="market-context">
            <div className="market-view-switch" role="group" aria-label="Режим каталога">
              <button type="button" aria-pressed={view === "market"} onClick={() => { if (view !== "market") enterView("market", switchSection(section, "market")); }}>Рынок и цены</button>
              <button type="button" aria-pressed={view === "catalog"} onClick={() => { if (view !== "catalog") enterView("catalog", switchSection(section, "catalog")); }}>Справочник</button>
            </div>
            <div className="market-projects" role="group" aria-label="Игровой проект">
              {projects.map(item => <button type="button" key={item.id} aria-label={item.title} aria-pressed={project === item.id}
                onClick={() => { if (project !== item.id) enterView(view, section, previousServers.current[item.id] || item.defaultServer); }}>
                <span>{item.title}</span>
              </button>)}
            </div>
            <MarketplaceServerPicker selected={server} servers={serverList.data?.servers ?? listing.data?.servers ?? []}
              onSelect={selected => { if (selected !== server) enterView(view, section, selected); }} />
            <SavedItems items={saved} searches={searches} onRemove={toggleSaved}
              onRemoveSearch={href => updateSearches(searches.filter(item => item.href !== href), "Поиск удалён.")} />
          </div>
          <nav className="market-categories" aria-label="Категории товаров">
            {sections.map(target => {
              const option = enterParams(target);
              const total = sectionFacets?.find(entry => entry.value === target)?.count;
              return <Link key={target} to={option.href} aria-current={target === section ? "page" : undefined}
                onPointerDown={() => { if (target !== section) prefetchMarketplace("/api/marketplace/catalog?" + option.request); }}>
                {sectionLabel(target, view)}{typeof total === "number" && total > 0 ? <small>{count.format(total)}</small> : null}
              </Link>;
            })}
          </nav>
        </section>
        {itemId && available && (view === "catalog" || isMarketKind(segment)) ? <MarketplaceDetails
          key={view + ":" + server + ":" + itemId} itemId={itemId} kind={section} server={server} view={view}
          back={storedBack ?? listingPath(view, section, fallbackBack)} />
          : !available ? <MarketNotice message="Раздел недоступен для выбранного режима или проекта." />
          : <section className="market-results" id="market-results" aria-labelledby="market-results-title" aria-busy={listing.loading}>
            <h2 id="market-results-title" className="market-sr">{sectionLabel(section, view)}</h2>
            <div className="market-toolbar">
              <MarketSearch key={server + ":" + view + ":" + section + ":" + query} initial={query} filter={String(suggestParams)}
                onSubmit={value => updateList("q", value)} onSelect={handleSuggestion} />
              <select value={search.get("sort") || ""} aria-label="Сортировка" onChange={event => updateList("sort", event.target.value)}>
                {sortOptions.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
              </select>
              <select value={search.get("per_page") || "24"} aria-label="Позиций на странице" onChange={event => updateList("per_page", event.target.value)}>
                {pageSizes.map(size => <option key={size} value={size}>{size} на странице</option>)}
              </select>
              <div className="market-view-switch market-layout-switch" role="group" aria-label="Вид списка">
                <button type="button" aria-pressed={layout === "list"} onClick={() => chooseLayout("list")}>Список</button>
                <button type="button" aria-pressed={layout === "grid"} onClick={() => chooseLayout("grid")}>Плитка</button>
              </div>
            </div>
            <div className="market-results__heading">
              <MarketplaceFilters key={view + ":" + section + ":" + server} fields={fieldList} facets={facets}
                params={params} unavailable={listing.data?.coverage?.unsupported_filters_for_new} onApply={applyFilters} />
              {listing.data ? <span className="market-result-count">{count.format(listing.data.total)} позиций</span> : null}
              <button type="button" className="market-subtle" aria-pressed={searches.some(item => item.href === currentSearch)}
                onClick={toggleSearch}>{searches.some(item => item.href === currentSearch) ? "Удалить сохранённый поиск" : "Сохранить поиск"}</button>
              <span className="market-sr" role="status">{searchStatus}</span>
              {listing.data ? <a className="market-csv" href={"/api/marketplace/export.csv?" + search} download>CSV <span className="market-sr">этой страницы</span></a> : null}
              {period?.last_updated_label ? <span className="market-muted">{period.label ? period.label + " · " : ""}Обновлено {period.last_updated_label} МСК</span> : null}
            </div>
            {listing.error === 422 ? <MarketNotice message="Источник не может применить один из выбранных фильтров. Уберите его и повторите поиск." />
              : listing.error || listing.data?.metadata?.stale || listing.data?.quality?.data_delayed
              ? <MarketNotice message={listing.data ? "Показаны сохранённые данные. Источник запаздывает." : "Каталог временно недоступен."}
                retry={listing.error ? listing.retry : undefined} /> : null}
            {listing.loading ? <div className="market-loading-rows" role="status" aria-label="Загружаем каталог">{Array.from({length: 6}, (_, key) => <span key={key} />)}</div> : null}
            {listing.data?.source_section_unavailable && !listing.error ? <div className="market-notice" role="status">
              <p>У источника пока нет справочных данных для этого раздела.</p><Link to={enterParams("all").href}>Все разделы</Link>
            </div> : listing.data?.items.length === 0 && !listing.error ? <MarketNotice message="По этим параметрам ничего не найдено." /> : null}
            {listing.data?.items.length ? <MarketplaceResults items={listing.data.items} back={back} view={view} layout={layout}
              link={item => detailPath(view, section, view === "catalog" ? item.catalog_id || item.id : item.id, server)}
              compare={comparison.items} onCompare={compareAllowed ? toggleCompare : undefined} period={period}
              saved={new Set(saved.map(item => item.href))} onSave={toggleSaved} /> : null}
            {pagination && pagination.pages > 1 ? <nav className="market-pagination" aria-label="Страницы каталога">
              {pagination.page > 1
                ? <Link className="market-arrow" to={pageTo(pagination.page - 1)} aria-label="Предыдущая страница"><MarketplaceArrow direction="previous" /></Link>
                : <button className="market-arrow" type="button" disabled aria-label="Предыдущая страница"><MarketplaceArrow direction="previous" /></button>}
              {pagination.page > 2 ? <Link to={pageTo(1)}>1</Link> : null}
              {pagination.page > 3 ? <span aria-hidden="true">…</span> : null}
              {pagination.page > 1 ? <Link to={pageTo(pagination.page - 1)}>{pagination.page - 1}</Link> : null}
              <span aria-current="page">{pagination.page}</span>
              {pagination.page < pagination.pages ? <Link to={pageTo(pagination.page + 1)}>{pagination.page + 1}</Link> : null}
              {pagination.page < pagination.pages - 2 ? <span aria-hidden="true">…</span> : null}
              {pagination.page + 1 < pagination.pages ? <Link to={pageTo(pagination.pages)}>{pagination.pages}</Link> : null}
              {pagination.page < pagination.pages
                ? <Link className="market-arrow" to={pageTo(pagination.page + 1)} aria-label="Следующая страница"><MarketplaceArrow direction="next" /></Link>
                : <button className="market-arrow" type="button" disabled aria-label="Следующая страница"><MarketplaceArrow direction="next" /></button>}
            </nav> : null}
            {compareAllowed && compareLimit ? <MarketNotice message="Одновременно можно сравнить три модели." /> : null}
            {compareAllowed ? <CompareTray items={comparison.items} view={view}
              selectedCount={comparisonIds.length} unavailable={comparison.unavailable} loading={comparison.loading}
              shareHref={comparisonHref(view, section, server, comparisonIds)}
              onRemove={toggleCompare} onClear={() => updateComparison([])} /> : null}
          </section>}
      </> : null}
      {OptionalAuction && activeTab === "auctions" ? <div className="market-stage-content">
        <Suspense fallback={<MarketNotice message="Загружаем аукцион…" />}><OptionalAuction /></Suspense>
      </div> : null}
      {OptionalEditor && activeTab === "editor" ? <div className="market-stage-content">
        <Suspense fallback={<MarketNotice message="Загружаем редактор…" />}><OptionalEditor /></Suspense>
      </div> : null}
    </main>
    <footer className="market-body market-footer"><a href="/">GOD Dynasty</a><span>Каталог рынка</span></footer>
  </div>;
}

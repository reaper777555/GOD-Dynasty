import { useEffect, useId, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { marketKinds, marketRoot, useMarketplace, type CatalogDetail, type Fact, type Stats } from "./catalog";
import { MarketplaceArrow } from "./MarketplaceArrow";
import "./marketplace-details.css";

type Value = string | number;
type MarketView = "market" | "catalog";
type ServerRow = {
  server_id?: string; server?: string; server_name?: string; source?: string; selected?: boolean;
  count?: Value; sold?: Value; avg?: Value; min?: Value; max?: Value; cache_age_label?: string;
};
type EntityLink = { id?: Value; title?: string; section?: string; server_id?: string; url?: string; market_url?: string };
type Variant = { key?: string; route_token?: string; label?: string; title?: string; color?: string; texture?: Value; image?: string };
type RoutedVariant = Variant & { route_token: string };
type Reward = { id?: Value; title?: string; name?: string; type?: string; rarity?: string; rarity_label?: string;
  image?: string; image_url?: string; images?: (string | { url?: string; src?: string })[];
  quantity?: Value; chance?: Value; chance_label?: string;
  probability?: Value; probability_state?: string };
type Tuning = { key?: string; label?: string; note?: string; price_label?: string; levels?: { price?: number }[] };
type Paint = { title?: string; price?: Value; price_label?: string };
type TimedPrice = { at?: string; date?: string; timestamp?: string; price?: Value; average?: Value; average_price?: Value };
type MarketStats = Stats & { reference_only?: boolean; referencePriceLabel?: string; buyPriceLabel?: string; sellPriceLabel?: string; cache_checked?: boolean; source_name?: string; server_id?: string; cache_age_label?: string };
type Realty = {
  available?: boolean;
  properties?: Fact[];
  garage_catalog?: { title?: string; levels?: { level?: string; description?: string; creation_time?: string; requirements?: Fact[] }[] }[];
};
type CaseOverview = { total?: number; types?: { label: string; count: number }[]; rarities?: { label: string; count: number }[] };
type CaseModel = {
  availability?: { isAvailable?: boolean; isAlwaysAvailable?: boolean; availabilityEndDate?: string };
  inventory?: { count?: number; variant_count?: number; current_composition_verified?: boolean };
  rewards?: Reward[];
};
type Yacht = { available?: boolean; availability_note?: string; hero?: { subtitle?: string; description?: string; stats?: Fact[] };
  acquisition?: Fact[]; features?: { title?: string; text?: string }[];
  obtain?: { warning?: string; battlepass?: string; binding?: string; allowed?: string; forbidden?: string };
  materials?: { title?: string; level?: Value; amount?: Value }[] };
type MapData = {
  available?: boolean; required?: boolean; marker_title?: string; marker_type?: string; match_kind?: string;
  x?: Value; y?: Value; coordinate_system?: string;
  preview?: { width?: number; height?: number; tile_size?: number; marker_pct_x?: number; marker_pct_y?: number;
    tiles?: { left?: number; top?: number; url?: string }[] };
};
type DetailItem = Omit<CatalogDetail["item"], "market_stats" | "live_market"> & {
  specs?: Fact[];
  live_market?: MarketStats;
  market_stats?: { rows?: ServerRow[]; updated?: string };
  server_market?: { rows?: ServerRow[]; covered_servers?: number; total_servers?: number };
  price_history?: TimedPrice[] | { points?: TimedPrice[] };
  tuning?: Tuning[];
  tuning_guide?: { available?: boolean; lsc_path?: Fact[]; origin?: Value; variant_count?: number };
  paint?: Record<string, Paint[]>;
  case_rewards?: Reward[];
  case_overview?: CaseOverview;
  case_model?: CaseModel;
  realty?: Realty;
  yacht?: Yacht;
  map?: MapData;
  related_entities?: {
    reference?: EntityLink; market?: EntityLink; bodykits?: EntityLink[]; vinyls?: EntityLink[]; vehicles?: EntityLink[];
    case_membership?: { cases?: EntityLink[] };
  };
  clothing_variants?: { selected_key?: string; variants?: Variant[]; source_note?: string };
};
type DetailResponse = Omit<CatalogDetail, "item"> & { item: DetailItem; data_source?: { name?: string } };
type Panel = { id: string; label: string; content: ReactNode };

const numberFormat = new Intl.NumberFormat("ru-RU");
const referenceSections: Record<string, string> = {
  vehicles: "transport", items: "items", clothes: "clothes", houses: "realty_homes_apartments",
  apartments: "realty_homes_apartments", offices: "realty_offices_warehouses", warehouses: "realty_offices_warehouses",
  businesses: "realty_businesses",
};
const sourceNames: Record<string, string> = { live: "API", cache: "Кэш API", snapshot: "Снимок", empty: "Нет данных", pending: "Сбор" };
const paintNames: Record<string, string> = {
  main: "Основная покраска", additional: "Дополнительная покраска",
  main_maj: "Основная за Majestic Coins", additional_maj: "Дополнительная за Majestic Coins",
};

function present(value: Value | null | undefined): value is Value {
  return typeof value === "number" ? Number.isFinite(value) : typeof value === "string" && !["", "—", "-"].includes(value.trim());
}

function metric(value: Value | undefined) {
  return present(value) ? typeof value === "number" ? numberFormat.format(value) : value : "—";
}

function assetURL(value?: string) {
  return value && (/^\/(?!\/)/.test(value) || /^https:\/\//.test(value)) ? value : undefined;
}

function photoURL(photo: string | { src?: string; url?: string }) {
  return assetURL(typeof photo === "string" ? photo : photo.url ?? photo.src);
}

function referenceURL(id: Value, server: string, section?: string) {
  const query = new URLSearchParams({ view: "catalog", server_id: server, item: String(id) });
  if (section) query.set("section", section);
  return `${marketRoot}?${query}`;
}

function marketURL(entity: EntityLink, fallbackServer: string) {
  const target = (entity.market_url ?? entity.url ?? "").match(/\/majestic\/market\/((?:RU|RO)\d{1,2})\/(market-([a-z_]+)-[0-9a-f]{20})(?:$|[/?#])/);
  if (!target) return undefined;
  return `${marketRoot}/${target[3]}/${target[2]}?${new URLSearchParams({ server_id: target[1] || fallbackServer })}`;
}

function Facts({ rows }: { rows: Fact[] }) {
  return <dl className="market-item-detail__facts">{rows.map(({ label, value }, index) => (
    <div key={`${label}-${index}`}><dt>{label}</dt><dd>{metric(value)}</dd></div>
  ))}</dl>;
}

function handleArrows(event: KeyboardEvent, change: (delta: number) => void) {
  if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    event.preventDefault();
    change(event.key === "ArrowLeft" ? -1 : 1);
  }
}

function ArrowControls({ index, total, previous, next, change }: {
  index: number; total: number; previous: string; next: string; change: (delta: number) => void;
}) {
  if (total < 2) return null;
  return <div className="market-item-detail__arrows">
    <button type="button" className="market-arrow" aria-label={previous} data-market-cycle="previous" onClick={() => change(-1)}>
      <MarketplaceArrow direction="previous" />
    </button>
    <span aria-live="polite">{index + 1} / {total}</span>
    <button type="button" className="market-arrow" aria-label={next} data-market-cycle="next" onClick={() => change(1)}>
      <MarketplaceArrow direction="next" />
    </button>
  </div>;
}

function ColorVariants({ variants, selected, change, itemId, server, note }: {
  variants: RoutedVariant[]; selected: number; change: (delta: number) => void; itemId: string; server: string; note?: string;
}) {
  return <div onKeyDown={event => { if (variants.length > 1) handleArrows(event, change); }}>
    {note ? <p>{note}</p> : null}
    <ArrowControls index={selected} total={variants.length} previous="Предыдущая расцветка" next="Следующая расцветка" change={change} />
    <ul className="market-item-detail__tiles">{variants.map((variant, index) =>
      <li key={variant.route_token}><Link to={referenceURL(variant.route_token, server, "clothes")}
        aria-current={variant.route_token === itemId ? "page" : undefined}>
        {assetURL(variant.image) ? <img src={assetURL(variant.image)} alt="" loading="lazy" decoding="async" /> : null}
        {variant.label ?? variant.title ?? variant.color ?? `Вариант ${variant.texture ?? index + 1}`}
      </Link></li>)}</ul>
  </div>;
}

function DetailTabs({ panels }: { panels: Panel[] }) {
  const id = useId();
  const [selected, setSelected] = useState(panels[0].id);
  const buttons = useRef<Record<string, HTMLButtonElement | null>>({});
  const active = panels.find(panel => panel.id === selected) ?? panels[0];

  function move(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const nextIndex = {
      ArrowLeft: (index + panels.length - 1) % panels.length, ArrowRight: (index + 1) % panels.length,
      Home: 0, End: panels.length - 1,
    }[event.key];
    if (nextIndex === undefined) return;
    event.preventDefault();
    const next = panels[nextIndex];
    setSelected(next.id);
    buttons.current[next.id]?.focus();
  }

  return <>
    <div className="market-item-detail__tabs" role="tablist" aria-label="Разделы карточки">
      {panels.map((panel, index) => <button key={panel.id} type="button" id={`${id}-tab-${panel.id}`}
        role="tab" aria-selected={panel.id === active.id} aria-controls={`${id}-panel-${panel.id}`}
        tabIndex={panel.id === active.id ? 0 : -1} onClick={() => setSelected(panel.id)} onKeyDown={event => move(event, index)}
        ref={node => { buttons.current[panel.id] = node; }}>{panel.label}</button>)}
    </div>
    {panels.map(panel => <section key={panel.id} role="tabpanel" id={`${id}-panel-${panel.id}`}
      aria-labelledby={`${id}-tab-${panel.id}`} hidden={panel.id !== active.id} className="market-item-detail__panel">
      {panel.id === active.id ? panel.content : null}
    </section>)}
  </>;
}

function PriceTable({ rows }: { rows: ServerRow[] }) {
  return <div className="market-item-detail__scroll" tabIndex={0} role="region" aria-label="Цены на серверах">
    <table><thead><tr><th scope="col">Сервер</th><th scope="col">Штук</th><th scope="col">Продано</th>
      <th scope="col">Средняя</th><th scope="col">Мин.</th><th scope="col">Макс.</th><th scope="col">Источник</th></tr></thead>
      <tbody>{rows.map((row, index) => <tr key={row.server_id ?? `${row.server}-${index}`} className={row.selected ? "is-selected" : undefined}>
        <th scope="row">{[row.server_id, row.server_name ?? row.server].filter(Boolean).join(" · ")}</th>
        <td>{metric(row.count)}</td><td>{metric(row.sold)}</td><td>{metric(row.avg)}</td><td>{metric(row.min)}</td><td>{metric(row.max)}</td>
        <td>{row.source ? sourceNames[row.source] ?? "—" : "Снимок"}{row.cache_age_label ? <small>{row.cache_age_label}</small> : null}</td>
      </tr>)}</tbody>
    </table>
  </div>;
}

function TuningPanel({ groups, paint }: { groups: Tuning[]; paint: Record<string, Paint[]> }) {
  const [levels, setLevels] = useState<Record<number, number>>({});
  const totals = groups.map((group, index) => (group.levels ?? []).slice(0, levels[index] ?? group.levels?.length)
    .reduce((sum, item) => sum + (typeof item.price === "number" && Number.isFinite(item.price) ? item.price : 0), 0));
  return <>
    {groups.length ? <div className="market-item-detail__tuning">
      {groups.map((group, index) => <section key={group.key ?? index}>
        <h3>{group.label}</h3>{group.note ? <p>{group.note}</p> : null}
        {group.levels?.length ? <label>Уровень <select aria-label={`Уровень · ${group.label ?? index}`}
          value={levels[index] ?? group.levels.length} onChange={event => setLevels({ ...levels, [index]: Number(event.target.value) })}>
          {Array.from({ length: group.levels.length + 1 }, (_, level) => <option key={level} value={level}>{level}</option>)}
        </select> <strong>$ {numberFormat.format(totals[index])}</strong></label> : <strong>{group.price_label}</strong>}
      </section>)}
      {groups.some(group => group.levels?.length) ? <p>Выбранные уровни: <strong>$ {numberFormat.format(totals.reduce((a, b) => a + b, 0))}</strong></p> : null}
    </div> : null}
    {Object.entries(paint).map(([category, options]) => options.length ? <details key={category}>
      <summary>{paintNames[category] ?? category}</summary>
      <Facts rows={options.flatMap(option => option.title ? [{ label: option.title, value: option.price_label ?? option.price ?? "—" }] : [])} />
    </details> : null)}
  </>;
}

function CaseContents({ rewards, overview, model }: { rewards: Reward[]; overview?: CaseOverview; model?: CaseModel }) {
  const [rarity, setRarity] = useState("");
  const visible = rewards.filter(reward => !rarity || (reward.rarity_label ?? reward.rarity) === rarity);
  const rarities = [...new Set(rewards.flatMap(reward => reward.rarity_label ?? reward.rarity ?? []))];
  const availability = model?.availability;
  const inventory = model?.inventory;
  const details: Fact[] = [];
  if (typeof availability?.isAvailable === "boolean") {
    details.push({ label: "Доступность по источнику", value: availability.isAvailable ? "Доступен" : "Недоступен" });
  }
  if (typeof inventory?.variant_count === "number") details.push({ label: "Вариантов в составе", value: inventory.variant_count });
  if (typeof overview?.total === "number") details.push({ label: "Позиций в справочнике", value: overview.total });
  return <>
    {details.length ? <Facts rows={details} /> : null}
    {inventory?.current_composition_verified === false ? <p>Состав показан по сохранённым сведениям.</p> : null}
    {rarities.length > 1 ? <label className="market-item-detail__case-filter">Редкость <select value={rarity} onChange={event => setRarity(event.target.value)}>
      <option value="">Все</option>{rarities.map(option => <option key={option}>{option}</option>)}
    </select></label> : null}
    <ul className="market-item-detail__tiles">{visible.map((reward, index) => {
      const photo = assetURL(reward.image ?? reward.image_url) ?? reward.images?.map(photoURL).find(Boolean);
      return <li key={`${reward.id ?? reward.title}-${index}`}>
      {photo ? <img src={photo} alt="" loading="lazy" decoding="async" /> : null}
      <strong>{reward.title ?? reward.name}</strong>
      {reward.rarity_label || reward.rarity ? <small>{reward.rarity_label ?? reward.rarity}</small> : null}
      {present(reward.quantity) ? <span>Количество: {reward.quantity}</span> : null}
      {reward.chance_label || present(reward.chance) || reward.probability_state === "known" && present(reward.probability) ?
        <span>Шанс: {reward.chance_label ?? reward.chance ?? reward.probability}</span> : null}
    </li>;
    })}</ul>
  </>;
}

function YachtOverview({ yacht }: { yacht: Yacht }) {
  return <>
    {yacht.hero?.subtitle ? <h3>{yacht.hero.subtitle}</h3> : null}
    {yacht.hero?.description ? <p>{yacht.hero.description}</p> : null}
    {yacht.hero?.stats?.length ? <Facts rows={yacht.hero.stats} /> : null}
    {yacht.availability_note || yacht.obtain?.warning ? <p>{yacht.availability_note || yacht.obtain?.warning}</p> : null}
    {yacht.acquisition?.length ? <><h3>Как получить</h3><Facts rows={yacht.acquisition} /></> : null}
    {yacht.features?.some(feature => feature.title && feature.text) ? <details><summary>Возможности</summary>
      {yacht.features.filter(feature => feature.title && feature.text).map((feature, index) =>
        <div className="market-item-detail__garage-level" key={`${feature.title}-${index}`}><strong>{feature.title}</strong><p>{feature.text}</p></div>)}
    </details> : null}
    {yacht.materials?.length ? <details><summary>Материалы для улучшений</summary><Facts rows={yacht.materials.flatMap(material =>
      material.title && present(material.amount) ? [{ label: material.title, value: material.amount }] : [])} /></details> : null}
  </>;
}

function LocationPanel({ map, realty }: { map?: MapData; realty?: Realty }) {
  const preview = map?.preview;
  const tiles = preview?.tiles?.filter(tile => assetURL(tile.url)) ?? [];
  const rows: Fact[] = [
    { label: "Метка", value: map?.marker_title ?? "" }, { label: "Категория", value: map?.marker_type ?? "" },
    { label: "Тип метки", value: map?.match_kind === "exact" ? "Точная" : map?.match_kind === "group" ? "Групповая" : "" },
    { label: "X", value: present(map?.x) ? String(map.x) : "" }, { label: "Y", value: present(map?.y) ? String(map.y) : "" },
  ].filter(row => present(row.value));
  return <>
    {rows.length ? <Facts rows={rows} /> : null}
    {tiles.length && preview?.width && preview?.height && preview.tile_size ? <div className="market-item-detail__map"
      aria-label={map?.marker_title ?? "Карта игры"} role="img" style={{ aspectRatio: `${preview.width}/${preview.height}` }}>
      {tiles.map((tile, index) => <img key={index} src={assetURL(tile.url)} alt="" loading="lazy" style={{
        top: `${(tile.top ?? 0) / preview.height! * 100}%`, left: `${(tile.left ?? 0) / preview.width! * 100}%`,
        width: `${preview.tile_size! / preview.width! * 100}%`,
      }} />)}
      {typeof preview.marker_pct_x === "number" && typeof preview.marker_pct_y === "number" ?
        <span className="market-item-detail__pin" aria-hidden="true" style={{ left: `${preview.marker_pct_x}%`, top: `${preview.marker_pct_y}%` }} /> : null}
    </div> : null}
    {map?.required && !map.available ? <p>Источник пока не подтвердил метку.</p> : null}
    {realty?.properties?.length ? <><h3>Недвижимость</h3><Facts rows={realty.properties} /></> : null}
    {realty?.garage_catalog?.map((garage, index) => garage.levels?.length ? <details key={`${garage.title}-${index}`}>
      <summary>{garage.title ?? "Гараж"}</summary>
      {garage.levels.map((level, inner) => <div key={inner} className="market-item-detail__garage-level">
        <strong>{level.level}</strong>{level.description ? <p>{level.description}</p> : null}
        {level.creation_time ? <small>Время постройки: {level.creation_time}</small> : null}
        {level.requirements?.length ? <Facts rows={level.requirements} /> : null}
      </div>)}
    </details> : null)}
  </>;
}

function ItemBody({ record, detail, itemId, kind, server, view }: {
  record: DetailItem; detail: DetailResponse; itemId: string; kind: string; server: string; view: MarketView;
}) {
  const item = record.summary;
  const live: MarketStats | undefined = record.live_market ?? item.live_market;
  const itemTitle = item.title;
  const isReference = view === "catalog" || live?.reference_only;
  const section = referenceSections[kind] ?? kind;
  const navigate = useNavigate();
  const route = useLocation();
  const media = useRef<HTMLDivElement>(null);
  const [imageIndex, setImageIndex] = useState(0);
  const [zoom, setZoom] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const photos = [...new Set([item.image, ...(record.images ?? []).map(photoURL),
    ...(item.images_preview ?? [])].flatMap(url => assetURL(url) ?? []))];
  const activeImage = imageIndex < photos.length ? imageIndex : 0;
  const photo = photos[activeImage];
  const displayDescription = (record.description || item.description || "").trim();
  const stats = [
    { label: "Средняя цена", value: live?.averagePriceLabel ?? "" }, { label: "Минимум", value: live?.minPriceLabel ?? "" },
    { label: "Максимум", value: live?.maxPriceLabel ?? "" }, { label: "Продано за период", value: live?.soldCountLabel ?? "" },
    { label: "Штук на сервере", value: live?.totalCountLabel ?? "" },
  ].filter(row => present(row.value));
  const referencePrice = item.catalog_price?.label || live?.referencePriceLabel || (isReference ? item.price?.label : undefined);
  const aggregated = new Set(["средняя", "средняя цена", "макс", "мин", "продано", "продано за период", "штук на сервере", "количество на сервере"]);
  const facts = new Map<string, Fact>();
  for (const fact of [...(record.specs ?? []), ...(record.facts ?? []), ...(record.stats ?? []), ...(item.stats ?? [])]) {
    const label = typeof fact?.label === "string" ? fact.label.trim() : "";
    const key = label.toLowerCase().replace(/\.$/, "");
    if (label && !aggregated.has(key) && !facts.has(key) && present(fact.value)) facts.set(key, { label, value: fact.value });
  }
  const rows = record.server_market?.rows?.length ? record.server_market.rows : record.market_stats?.rows ?? [];
  const series = Array.isArray(record.price_history) ? record.price_history : record.price_history?.points ?? [];
  const datedPrices = series.flatMap(point => {
    const date = point.date ?? point.at ?? point.timestamp;
    const price = point.price ?? point.average_price ?? point.average;
    return date && Number.isFinite(Date.parse(date)) && present(price) ? [{ date, price }] : [];
  });
  const tuning = (record.tuning ?? []).filter(group => group.levels?.length || present(group.price_label));
  const paint = record.paint ?? {};
  const rewards = (record.case_model?.rewards?.length ? record.case_model.rewards : record.case_rewards ?? [])
    .filter(reward => reward.title || reward.name);
  const clothing = record.clothing_variants;
  const variants = (clothing?.variants ?? []).filter((variant): variant is RoutedVariant => Boolean(variant.route_token));
  const selectedVariant = Math.max(0, variants.findIndex(variant =>
    variant.route_token === itemId || variant.key && variant.key === clothing?.selected_key));
  const hasVariantNavigation = variants.length > 1;
  useEffect(() => {
    if (route.state?.variantFocus === "previous" || route.state?.variantFocus === "next") {
      media.current?.querySelector<HTMLButtonElement>(`[data-market-cycle="${route.state.variantFocus}"]`)?.focus({ preventScroll: true });
    }
  }, [itemId, route.state]);
  const related = record.related_entities;
  const entityLinks = [
    ...(view === "market" ? [{ entity: related?.reference, section, label: "Открыть в справочнике" }]
      : [{ entity: related?.market, section, label: "Открыть на рынке", market: true }]),
    ...(related?.bodykits ?? []).map(entity => ({ entity, section: "tuning" })),
    ...(related?.vinyls ?? []).map(entity => ({ entity, section: "tuning" })),
    ...(related?.vehicles ?? []).map(entity => ({ entity, section: "transport" })),
    ...(related?.case_membership?.cases ?? []).map(entity => ({ entity, section: "cases" })),
  ];
  const links = new Map<string, string>();
  for (const entry of entityLinks) {
    const entity = entry.entity;
    if (!entity) continue;
    const market = "market" in entry && entry.market;
    const validId = /^\d{1,12}$/.test(String(entity.id));
    const url = market ? marketURL(entity, server) : validId && String(entity.id) !== itemId
      ? referenceURL(entity.id!, entity.server_id ?? server, entity.section ?? entry.section) : undefined;
    const label = ("label" in entry && entry.label) || entity.title;
    if (url && label && !links.has(url)) links.set(url, label);
  }

  function changeImage(delta: number) {
    if (photos.length > 1) setImageIndex((activeImage + delta + photos.length) % photos.length);
  }
  function changeVariant(delta: number) {
    if (!hasVariantNavigation) return;
    const target = variants[(selectedVariant + delta + variants.length) % variants.length];
    navigate(referenceURL(target.route_token, server, "clothes"), {
      state: { ...route.state, variantFocus: delta < 0 ? "previous" : "next" },
    });
  }

  function showImage(index: number) {
    setImageIndex(index);
    setZoom(true);
    dialog.current?.showModal();
  }

  const panels: Panel[] = [
    { id: "overview", label: "Обзор", content: <>
      {displayDescription ? <p>{displayDescription}</p> : null}
      {stats.length ? <Facts rows={stats} /> : null}
      {live?.lastUpdatedLabel ? <p className="market-item-detail__muted">Данные на {live.lastUpdatedLabel}</p> : null}
      {isReference && view === "catalog" && !displayDescription && facts.size ? <Facts rows={[...facts.values()].slice(0, 6)} /> : null}
    </> },
  ];
  if (rows.length && !live?.reference_only) panels.push({ id: "servers", label: "Цены по серверам", content: <>
    {typeof record.server_market?.covered_servers === "number" && record.server_market.total_servers ?
      <p>Данные есть по {record.server_market.covered_servers} из {record.server_market.total_servers} серверов.</p> : null}
    <PriceTable rows={rows} />
  </> });
  if (facts.size) panels.push({ id: "specs", label: "Характеристики", content: <Facts rows={[...facts.values()]} /> });
  if (photos.length > 1) panels.push({ id: "gallery", label: "Галерея", content: <div className="market-item-detail__photos"
    onKeyDown={event => handleArrows(event, changeImage)}>
    {photos.map((url, index) => <button key={url} type="button" aria-label={`Открыть фото ${index + 1}`} onClick={() => showImage(index)}>
      <img src={url} alt="" loading="lazy" decoding="async" />
    </button>)}
  </div> });
  if (tuning.length || Object.values(paint).some(options => options.length) || record.tuning_guide?.available) panels.push({
    id: "tuning", label: "Тюнинг и покраска", content: <>
      {record.tuning_guide?.lsc_path?.length ? <Facts rows={record.tuning_guide.lsc_path} /> : null}
      <TuningPanel groups={tuning} paint={paint} />
    </>,
  });
  if (record.map?.available || record.map?.required || record.realty?.available) panels.push({
    id: "map", label: record.map?.available || record.map?.required ? "Карта и объект" : "Недвижимость",
    content: <LocationPanel map={record.map} realty={record.realty} />,
  });
  if (variants.length) panels.push({ id: "variants", label: "Расцветки", content:
    <ColorVariants variants={variants} selected={selectedVariant} change={changeVariant} itemId={itemId} server={server}
      note={clothing?.source_note} /> });
  if (rewards.length) panels.push({ id: "rewards", label: "Содержимое кейса",
    content: <CaseContents rewards={rewards} overview={record.case_overview} model={record.case_model} /> });
  if (record.yacht?.available) panels.push({ id: "yacht", label: "О яхте", content: <YachtOverview yacht={record.yacht} /> });
  if (datedPrices.length) panels.push({ id: "history", label: "История цен", content: <Facts rows={datedPrices.map(row => ({ label: row.date, value: row.price }))} /> });
  if (links.size) panels.push({ id: "related", label: "Связанные позиции", content: <ul className="market-item-detail__links">
    {[...links].map(([url, label]) => <li key={url}><Link to={url}>{label}</Link></li>)}
  </ul> });

  const summaryPrice = isReference ? referencePrice : live?.averagePriceLabel;
  return <>
    <header className="market-item-detail__header">
      {photo || hasVariantNavigation ? <div ref={media} className="market-item-detail__media" onKeyDown={event => {
        if (hasVariantNavigation || photos.length > 1) handleArrows(event, hasVariantNavigation ? changeVariant : changeImage);
      }}>
        {photo ? <button className="market-item-detail__preview" type="button" aria-label={`Увеличить фото · ${itemTitle}`} onClick={() => showImage(activeImage)}>
          <img src={photo} alt="" decoding="async" />
        </button> : null}
        {hasVariantNavigation ? <ArrowControls index={selectedVariant} total={variants.length} previous="Предыдущая расцветка"
          next="Следующая расцветка" change={changeVariant} /> :
          <ArrowControls index={activeImage} total={photos.length} previous="Предыдущее фото" next="Следующее фото" change={changeImage} />}
      </div> : null}
      <div><p>{item.section_title ?? marketKinds[kind as keyof typeof marketKinds] ?? "Справочник"}</p><h1>{itemTitle}</h1>
        {present(summaryPrice) ? <p><span>{isReference ? "Справочная стоимость" : "Средняя цена"}</span> <strong>{summaryPrice}</strong></p> : null}
        {live?.periodLabel && !live.reference_only ? <p>{live.periodLabel}</p> : null}
        {detail.data_source?.name ? <p>Источник: {detail.data_source.name}</p> : null}
      </div>
    </header>
    <DetailTabs panels={panels} />
    {photos.length ? <dialog ref={dialog} className="market-item-detail__dialog" aria-label={`Фото · ${itemTitle}`}
      onClose={() => setZoom(false)} onKeyDown={event => { if (photos.length > 1) handleArrows(event, changeImage); }}>
      <div className="market-item-detail__dialog-bar"><span>Фото</span>
        <button type="button" onClick={() => dialog.current?.close()}>Закрыть фото</button></div>
      {zoom ? <img src={photo} alt={itemTitle} /> : null}
      <ArrowControls index={activeImage} total={photos.length} previous="Предыдущее фото" next="Следующее фото" change={changeImage} />
    </dialog> : null}
  </>;
}

export default function MarketplaceDetails({ itemId, kind, server, view, back }: {
  itemId: string; kind: string; server: string; view: MarketView; back: string;
}) {
  const query = new URLSearchParams({ server_id: server, view });
  const detail = useMarketplace<DetailResponse>(`/api/marketplace/items/${encodeURIComponent(itemId)}?${query}`);
  const record = detail.data?.item;
  return <section className="market-body market-item-detail">
    <div className="market-item-detail__trail"><Link to={back}>← {view === "catalog" ? "В справочник" : "В каталог рынка"}</Link>
      <span>{server}</span></div>
    {detail.loading ? <p role="status">Загружаем позицию…</p> : null}
    {detail.error && !record ? <div role="status"><p>{detail.error === 404 ? "Позиция недоступна на этом сервере." : "Не удалось загрузить позицию."}</p>
      {detail.error !== 404 ? <button type="button" onClick={detail.retry}>Повторить</button> : null}</div> : null}
    {record && detail.data ? <>
      {detail.error || detail.data.metadata?.stale ? <div role="status"><p>Показываем последние доступные данные.</p>
        <button type="button" onClick={detail.retry}>Проверить сейчас</button></div> : null}
      <ItemBody key={`${view}-${server}-${itemId}`} detail={detail.data} record={record} itemId={itemId} kind={kind} server={server} view={view} />
    </> : null}
  </section>;
}

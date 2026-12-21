import { useEffect, useState } from "react";

export const marketRoot = "/marketplace";
export const marketKinds = {
  vehicles: "Транспорт",
  items: "Предметы",
  clothes: "Одежда",
  houses: "Дома",
  apartments: "Квартиры",
  warehouses: "Склады",
  offices: "Офисы",
} as const;
export type MarketKind = keyof typeof marketKinds;
const selectedServer = import.meta.env.VITE_MARKET_SERVER?.trim().toUpperCase();
export const defaultServer = selectedServer && /^RU(?:[1-9]|1[0-9])$/.test(selectedServer) ? selectedServer : "RU15";
export type MarketView = "market" | "catalog";

export const referenceSections = {
  all: "Все разделы",
  transport: "Транспорт",
  items: "Предметы",
  clothes: "Одежда",
  tuning: "Тюнинг",
  cases: "Кейсы",
  realty_homes_apartments: "Дома и квартиры",
  realty_offices_warehouses: "Офисы и склады",
  realty_businesses: "Бизнесы",
  realty_atms: "Банкоматы",
  realty_yacht: "Яхты",
} as const;

export function sectionLabel(section: string, view: MarketView): string {
  const labels: Record<string, string> = view === "market" ? marketKinds : referenceSections;
  return Object.hasOwn(labels, section) ? labels[section] : "Каталог";
}

export interface Server {
  id: string;
  name: string;
  project_id: "majestic" | "russiaonline";
  online?: boolean | null;
  players?: number | null;
  queued_players?: number | null;
}

export interface Money {
  label?: string;
  value?: number | null;
}

export interface Fact {
  label: string;
  value: string | number;
}

export interface Stats {
  available?: boolean;
  reference_only?: boolean;
  referencePriceLabel?: string;
  periodDays?: number;
  periodLabel?: string;
  totalCountLabel?: string;
  soldCount?: number | null;
  soldCountLabel?: string;
  averagePriceLabel?: string;
  minPriceLabel?: string;
  maxPriceLabel?: string;
  lastUpdated?: string;
  lastUpdatedLabel?: string;
  rows?: Fact[];
}

export interface CatalogItem {
  id: string | number;
  catalog_id?: string | number;
  title: string;
  description?: string;
  image?: string;
  has_product_image?: boolean;
  detail_available?: boolean;
  price?: Money;
  catalog_price?: Money;
  price_caption?: string;
  stats?: Fact[];
  images_preview?: string[];
  live_market?: Stats;
  badge?: string;
  section?: string;
  section_title?: string;
  compare?: Record<string, unknown>;
  card_variants?: {
    key: string;
    title?: string;
    image?: string;
    price?: Money;
    detail_id: string | number;
    market?: Stats;
  }[];
}

export interface Facet {
  value: string;
  label: string;
  count: number;
}

export interface CatalogFacets {
  sections?: Facet[];
  types?: Facet[];
  fuel?: Facet[];
  origin?: Facet[];
  categories?: Facet[];
  gender?: Facet[];
  rarities?: Facet[];
  garage?: Facet[];
  brands?: Facet[];
  tuning_views?: Facet[];
  elements?: Facet[];
  compatibility?: Facet[];
  vehicle?: CatalogFacets;
}

export interface Catalog {
  items: CatalogItem[];
  total: number;
  source_section_unavailable?: boolean;
  server_id: string;
  servers?: Server[];
  market_kinds?: Facet[];
  pagination: { page: number; pages: number; per_page: number; total: number };
  market_period?: { label?: string; last_updated_label?: string; cache_age_label?: string; notice?: string };
  metadata?: { stale?: boolean; fetched_at?: string; capabilities?: Record<string, boolean> };
  quality?: { stale?: boolean; data_delayed?: boolean };
  facets?: CatalogFacets;
  active_facets?: CatalogFacets;
  coverage?: { unsupported_filters_for_new?: string[]; matching_new_records?: number };
}

export interface CatalogDetail {
  server_id: string;
  item: {
    summary: CatalogItem;
    description?: string;
    images?: (string | { src?: string; url?: string })[];
    facts?: Fact[];
    stats?: Fact[];
    market_stats?: { rows?: Fact[]; period?: string; updated?: string };
    live_market?: Stats;
  };
  metadata?: Catalog["metadata"];
}

export function isMarketKind(value: string | undefined): value is MarketKind {
  return Object.hasOwn(marketKinds, value ?? "");
}

export function marketplacePath(kind: string, item?: string) {
  return `${marketRoot}/${kind}${item ? `/${encodeURIComponent(item)}` : ""}`;
}

const pollingMs = 60_000;
const retained = new Map<string, { value: unknown; time: number }>();
const inflight = new Map<string, Promise<unknown>>();

async function request<T>(url: string): Promise<T> {
  const response = await fetch(url, {
    credentials: "same-origin",
    signal: AbortSignal.timeout(10_000),
    headers: { Accept: "application/json" },
  });
  if (!response.ok) throw response.status;
  return response.json() as Promise<T>;
}

function marketRead<T>(url: string, maxAge: number): Promise<T> {
  const cached = retained.get(url);
  if (cached && Date.now() - cached.time < maxAge) return Promise.resolve(cached.value as T);
  const pending = inflight.get(url);
  if (pending) return pending as Promise<T>;
  const next = request<T>(url).then(value => {
    retained.delete(url);
    retained.set(url, { value, time: Date.now() });
    if (retained.size > 42) retained.delete(retained.keys().next().value!);
    return value;
  }).catch(error => {
    if (error === 404 || error === 400) retained.delete(url);
    throw error;
  }).finally(() => {
    inflight.delete(url);
  });
  inflight.set(url, next);
  return next;
}

export function prefetchMarketplace(url: string) {
  if (inflight.size === 0) void marketRead(url, 30_000).catch(() => undefined);
}

export function useMarketplace<T>(url: string | null, { poll = true, maxAge = 30_000 } = {}) {
  const [result, setResult] = useState<{ url: string; value?: T; error?: number }>();
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!url) return;
    let active = true;
    let inFlight = false;
    async function load(cacheTime: number) {
      if (inFlight || !active) return;
      inFlight = true;
      try {
        const value = await marketRead<T>(url!, cacheTime);
        if (active) setResult({ url: url!, value });
      } catch (error) {
        if (active) {
          setResult(current => ({
            url: url!,
            value: typeof error !== "number" || error >= 500
              ? (retained.get(url!)?.value as T | undefined) ?? (current?.url === url ? current.value : undefined)
              : undefined,
            error: typeof error === "number" ? error : 503,
          }));
        }
      } finally {
        inFlight = false;
      }
    }
    void load(maxAge);
    const timer = poll ? window.setInterval(() => {
      if (document.visibilityState === "visible") void load(0);
    }, pollingMs) : undefined;
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [url, revision, poll, maxAge]);

  const current = url !== null && result?.url === url ? result : undefined;
  const saved = url ? retained.get(url)?.value as T | undefined : undefined;
  const data = current ? current.value : saved;
  return {
    data,
    error: current?.error,
    loading: url !== null && !current && data === undefined,
    retry: () => {
      if (url && retained.has(url)) retained.get(url)!.time = 0;
      setRevision(value => value + 1);
    },
  };
}

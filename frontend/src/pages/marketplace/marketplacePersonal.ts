import { useMarketplace, type CatalogDetail, type CatalogItem, type MarketView } from "./catalog";
import { listingPath, listingRequest } from "./marketplaceOptions";

export type SavedSearch = { href: string; title: string };

const searchStorage = "god.market.searches.v1";
const searchLimit = 30;
const searchPath = /^\/marketplace(?:\/[a-z][a-z0-9_-]*)?(?:\?[^#]*)?$/;
const itemIdPattern = /^[a-z0-9][a-z0-9_-]{0,119}$/i;
export const comparisonLimit = 3;

export function readSavedSearches(): SavedSearch[] {
  try {
    const stored: unknown = JSON.parse(localStorage.getItem(searchStorage) || "[]");
    if (!Array.isArray(stored)) return [];
    return stored.filter((item): item is SavedSearch => Boolean(item &&
      typeof item.href === "string" && item.href.length <= 2000 && searchPath.test(item.href) &&
      typeof item.title === "string" && item.title.length <= 220)).slice(0, searchLimit);
  } catch {
    return [];
  }
}

export function saveSearches(searches: SavedSearch[]) {
  try {
    localStorage.setItem(searchStorage, JSON.stringify(searches.slice(0, searchLimit)));
    return true;
  } catch {
    return false;
  }
}

export function savedSearchHref(view: MarketView, section: string, server: string, params: URLSearchParams) {
  const search = new URLSearchParams(listingRequest(view, section, server, params));
  for (const key of ["page", "kind", "section"]) search.delete(key);
  return listingPath(view, section, search);
}

export function comparisonFrom(params: URLSearchParams): string[] {
  return [...new Set(params.getAll("compare").filter(id => itemIdPattern.test(id)))].slice(0, comparisonLimit);
}

export function comparisonHref(view: MarketView, section: string, server: string, ids: string[]) {
  const params = new URLSearchParams({ server_id: server });
  for (const id of ids.slice(0, comparisonLimit)) params.append("compare", id);
  return listingPath(view, section, params);
}

function useComparisonItem(id: string | undefined, visible: CatalogItem[], view: MarketView, server: string) {
  const known = id ? visible.find(item => String(item.id) === id) : undefined;
  const query = new URLSearchParams({ server_id: server, view });
  const detail = useMarketplace<CatalogDetail>(id && !known
    ? `/api/marketplace/items/${encodeURIComponent(id)}?${query}` : null, { poll: false });
  const record = detail.data?.server_id === server ? detail.data.item : undefined;
  const summary = record?.summary;
  const item = known ?? (summary && String(summary.id) === id ? {
    ...summary, stats: summary.stats ?? record?.stats ?? record?.facts,
    live_market: summary.live_market ?? record?.live_market,
  } : undefined);
  return { item, unavailable: Boolean(id && !item && !detail.loading), loading: detail.loading };
}

export function useMarketComparison(ids: string[], visible: CatalogItem[], view: MarketView, server: string) {
  const first = useComparisonItem(ids[0], visible, view, server);
  const second = useComparisonItem(ids[1], visible, view, server);
  const third = useComparisonItem(ids[2], visible, view, server);
  const selections = [first, second, third];
  return {
    items: selections.flatMap(entry => entry.item ? [entry.item] : []),
    unavailable: selections.filter(entry => entry.unavailable).length,
    loading: selections.some(entry => entry.loading),
  };
}

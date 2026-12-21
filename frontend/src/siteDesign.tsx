import { createContext, useCallback, useContext, useLayoutEffect, useMemo, useState, type ReactNode } from "react";
import { useResource } from "./hooks";

export const designAccents = { burgundy: "Бордовый", gold: "Золотой", blue: "Синий" } as const;
export const designSeasons = { auto: "По календарю", winter: "Зимнее оформление", off: "Обычное оформление" } as const;
export const overviewSections = {
  profile: "Профиль",
  metrics: "Основные показатели",
  shortcuts: "Быстрые переходы",
  activity: "Активность",
  raffle: "Розыгрыш недели",
} as const;

export type OverviewSection = keyof typeof overviewSections;
export interface SiteDesign {
  accent: keyof typeof designAccents;
  seasonal: keyof typeof designSeasons;
  dashboard_order: OverviewSection[];
  onboarding_hint: boolean;
}

export interface PublishedDesign {
  design: SiteDesign;
  revision: number;
  can_revert?: boolean;
}

export const defaultSiteDesign: SiteDesign = {
  accent: "burgundy",
  seasonal: "auto",
  dashboard_order: ["profile", "metrics", "shortcuts", "activity", "raffle"],
  onboarding_hint: true,
};

export const winterStarts = Date.parse("2026-11-25T00:00:00+03:00");
export const winterEnds = Date.parse("2027-01-09T00:00:00+03:00");

export function winterArtwork(season: SiteDesign["seasonal"], now: number) {
  return season === "winter" || (season === "auto" && now >= winterStarts && now < winterEnds);
}

export const siteBrandAssets = {
  mark: "/community.svg",
  legacy: "/community.svg",
  winter: "/community.svg",
  recruitment: "/community.svg",
} as const;

export function normalizeSiteDesign(value: unknown): SiteDesign {
  if (!value || typeof value !== "object") return defaultSiteDesign;
  const design = value as Partial<SiteDesign>;
  const order = design.dashboard_order;
  const validOrder = Array.isArray(order) && new Set(order).size === defaultSiteDesign.dashboard_order.length &&
    order.length === defaultSiteDesign.dashboard_order.length && order.every(section => Object.hasOwn(overviewSections, section));
  return {
    accent: typeof design.accent === "string" && Object.hasOwn(designAccents, design.accent) ? design.accent : defaultSiteDesign.accent,
    seasonal: typeof design.seasonal === "string" && Object.hasOwn(designSeasons, design.seasonal) ? design.seasonal : defaultSiteDesign.seasonal,
    dashboard_order: validOrder ? order : defaultSiteDesign.dashboard_order,
    onboarding_hint: typeof design.onboarding_hint === "boolean" ? design.onboarding_hint : defaultSiteDesign.onboarding_hint,
  };
}

const SiteDesignContext = createContext({ design: defaultSiteDesign, applyPublished: (_value: PublishedDesign) => {} });

export function SiteDesignProvider({ children }: { children: ReactNode }) {
  const publicDesign = useResource<PublishedDesign>("/api/public/site-design", undefined, { pollIntervalMs: 45_000 });
  const [published, setPublished] = useState<PublishedDesign | null>(null);
  const applyPublished = useCallback((value: PublishedDesign) => {
    setPublished(previous => previous && previous.revision > value.revision ? previous : value);
  }, []);
  const remote = publicDesign.data;
  const applied = published && published.revision > (remote?.revision ?? -1) ? published : remote;
  const design = useMemo(() => normalizeSiteDesign(applied?.design), [applied?.design]);

  useLayoutEffect(() => {
    const root = document.documentElement;
    root.dataset.godAccent = design.accent;
    return () => { delete root.dataset.godAccent; };
  }, [design.accent]);

  const value = useMemo(() => ({ design, applyPublished }), [design, applyPublished]);
  return <SiteDesignContext.Provider value={value}>{children}</SiteDesignContext.Provider>;
}

export const useSiteDesign = () => useContext(SiteDesignContext);

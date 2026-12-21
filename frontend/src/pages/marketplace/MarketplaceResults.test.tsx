import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type { CatalogItem } from "./catalog";
import { detailPath } from "./marketplaceOptions";
import { MarketplaceResults } from "./MarketplaceResults";
import { comparisonFrom, comparisonHref, readSavedSearches, saveSearches, savedSearchHref } from "./marketplacePersonal";

afterEach(cleanup);

it("uses the real clothing variation image, price and exact detail link after every arrow", () => {
  const item: CatalogItem = {
    id: 4421,
    title: "Праздничный венок",
    card_variants: [
      { key: "0", detail_id: "clothing-2022-1-0-head", title: "Красный венок", image: "/red.webp", price: { label: "$ 625 000" } },
      { key: "1", detail_id: "clothing-2022-1-1-head", title: "Жёлтый венок", image: "/yellow.webp", price: { label: "Цена неизвестна" } },
    ],
  };
  render(<MemoryRouter><MarketplaceResults items={[item]} back="/marketplace/clothes?view=catalog"
    view="catalog" layout="list" link={record => detailPath("catalog", "clothes", record.id, "RU15")}
    compare={[]} saved={new Set()} onSave={vi.fn()} /></MemoryRouter>);
  expect(screen.getByRole("link", { name: "Красный венок" })).toHaveAttribute("href", "/marketplace/clothes?item=clothing-2022-1-0-head&view=catalog");
  const next = screen.getByRole("button", { name: "Следующая расцветка · Красный венок" });
  fireEvent.keyDown(next, { key: "ArrowRight" });
  expect(screen.getByRole("link", { name: "Жёлтый венок" })).toHaveAttribute("href", "/marketplace/clothes?item=clothing-2022-1-1-head&view=catalog");
  expect(screen.getByText("Цена неизвестна")).toBeInTheDocument();
  expect(screen.queryByText("$ 625 000")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Предыдущая расцветка · Жёлтый венок" }));
  expect(screen.getByText("$ 625 000")).toBeInTheDocument();
});

it("shows the confirmed period and distinguishes low and zero sample counts", () => {
  const items: CatalogItem[] = [4, 0, 7].map(soldCount => ({
    id: soldCount, title: `Модель ${soldCount}`, live_market: {
      averagePriceLabel: "$ 400 000", soldCount, periodLabel: "30 дней", lastUpdatedLabel: "02.12 08:00",
    },
  }));
  render(<MemoryRouter><MarketplaceResults items={items} back="/marketplace" view="market" layout="grid"
    link={item => String(item.id)} compare={[]} saved={new Set()} onSave={vi.fn()} /></MemoryRouter>);
  expect(screen.getAllByText("30 дней")).toHaveLength(3);
  expect(screen.getAllByText("Обновлено 02.12 08:00 МСК")).toHaveLength(3);
  expect(screen.getByText("Малая выборка")).toBeInTheDocument();
  expect(screen.getByText("Продаж за период нет")).toBeInTheDocument();
});

it("restores a saved search and shares only the current server and three valid models", () => {
  const href = savedSearchHref("market", "vehicles", "RU16", new URLSearchParams("page=8&q=Toyota&compare=abc"));
  expect(href).toMatch(/server_id=RU16/);
  expect(href).toMatch(/q=Toyota/);
  expect(href).not.toMatch(/page=8|compare=/);
  expect(saveSearches([{ href, title: "Toyota" }])).toBe(true);
  expect(readSavedSearches()).toEqual([{ href, title: "Toyota" }]);
  const ids = comparisonFrom(new URLSearchParams("compare=abc&compare=abc&compare=bad%2Fpath&compare=def&compare=ghi&compare=jkl"));
  expect(ids).toEqual(["abc", "def", "ghi"]);
  expect(comparisonHref("market", "vehicles", "RU16", ids)).toBe("/marketplace?server_id=RU16&compare=abc&compare=def&compare=ghi");
  localStorage.removeItem("god.market.searches.v1");
});

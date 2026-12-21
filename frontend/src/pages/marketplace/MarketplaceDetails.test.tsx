import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, useSearchParams } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import MarketplaceDetails from "./MarketplaceDetails";

const vehicleId = "market-vehicles-" + "a".repeat(20);

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("Marketplace details", () => {
  it("cycles catalog media and separates observed server statistics from price history", async () => {
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ item: {
      summary: { id: vehicleId, title: "BMX", image: "/one.webp" },
      images: [{ url: "/two.webp" }],
      live_market: { available: true, averagePriceLabel: "$ 5 000", soldCountLabel: "12" },
      server_market: { covered_servers: 1, total_servers: 19, rows: [
        { server_id: "RU15", server_name: "Phoenix", avg: "$ 5 000", sold: 12, source: "cache", selected: true },
      ] },
    } })));
    render(<MemoryRouter><MarketplaceDetails itemId={vehicleId} kind="vehicles" server="RU15" view="market" back="/marketplace/vehicles" /></MemoryRouter>);
    await screen.findByRole("heading", { name: "BMX" });
    const photo = screen.getByRole("button", { name: "Увеличить фото · BMX" });
    expect(photo.querySelector("img")?.getAttribute("src")).toBe("/one.webp");
    fireEvent.keyDown(photo, { key: "ArrowRight" });
    expect(photo.querySelector("img")?.getAttribute("src")).toBe("/two.webp");
    fireEvent.click(screen.getByRole("button", { name: "Предыдущее фото" }));
    expect(photo.querySelector("img")?.getAttribute("src")).toBe("/one.webp");
    fireEvent.click(screen.getByRole("tab", { name: "Цены по серверам" }));
    expect(within(screen.getByRole("tabpanel")).getByText("RU15 · Phoenix")).toBeInTheDocument();
    expect(within(screen.getByRole("tabpanel")).getByText("Кэш API")).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "История цен" })).not.toBeInTheDocument();
  });

  it("opens consecutive official clothing variants with the same arrow controls and keyboard", async () => {
    const tokens = ["clothing-2022-1-0-head", "clothing-2022-1-1-head", "clothing-2022-1-2-head"];
    const requests: string[] = [];
    vi.stubGlobal("fetch", async (url: string) => {
      requests.push(url);
      const index = tokens.findIndex(token => url.includes(token));
      return new Response(JSON.stringify({ item: {
        summary: { id: tokens[index], title: `Расцветка ${index + 1}`, image: `/color-${index}.webp` },
        clothing_variants: { variants: tokens.map((route_token, texture) => ({ route_token, texture })) },
      } }));
    });
    function Fixture() {
      const [query] = useSearchParams();
      return <MarketplaceDetails itemId={query.get("item")!} kind="clothes" server="RU15" view="catalog" back="/marketplace?view=catalog" />;
    }
    render(<MemoryRouter initialEntries={[`/marketplace?item=${tokens[0]}`]}><Fixture /></MemoryRouter>);
    await screen.findByRole("heading", { name: "Расцветка 1" });
    fireEvent.click(screen.getByRole("button", { name: "Следующая расцветка" }));
    await screen.findByRole("heading", { name: "Расцветка 2" });
    expect(screen.getByRole("button", { name: "Следующая расцветка" })).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "ArrowRight" });
    await screen.findByRole("heading", { name: "Расцветка 3" });
    expect(requests).toEqual(tokens.map(token => `/api/marketplace/items/${token}?server_id=RU15&view=catalog`));
  });
});

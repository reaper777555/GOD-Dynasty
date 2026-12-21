import { defaultServer, marketKinds, marketplacePath, marketRoot, referenceSections, type MarketView } from "./catalog";

export const pageSizes = [12, 24, 36, 60, 96];
const marketRo = ["vehicles", "items", "clothes"];
const catalogVehicleDetails = ["transport", "tuning"];
const marketProperties = ["houses", "apartments", "warehouses", "offices"];
const catalogProperties = ["realty_homes_apartments", "realty_offices_warehouses", "realty_businesses", "realty_atms", "realty_yacht"];

export function sectionsFor(view: MarketView, server: string) {
  if (view === "catalog") return Object.keys(referenceSections);
  return server.startsWith("RO") ? marketRo : Object.keys(marketKinds);
}

export function defaultSection(view: MarketView) {
  return view === "catalog" ? "all" : "vehicles";
}

export function switchSection(section: string, view: MarketView): string {
  const marketToCatalog: Record<string, string> = {
    vehicles: "transport", items: "items", clothes: "clothes", houses: "realty_homes_apartments",
    apartments: "realty_homes_apartments", warehouses: "realty_offices_warehouses", offices: "realty_offices_warehouses",
  };
  const catalogToMarket: Record<string, string> = {
    transport: "vehicles", items: "items", clothes: "clothes", realty_homes_apartments: "houses",
    realty_offices_warehouses: "warehouses",
  };
  const matches = view === "market" ? catalogToMarket : marketToCatalog;
  return (Object.hasOwn(matches, section) ? matches[section] : null) ?? defaultSection(view);
}

const marketSorts = [
  ["sold_desc", "По продажам"], ["count_desc", "По количеству на сервере"], ["min_asc", "Минимальная цена ↑"],
  ["min_desc", "Минимальная цена ↓"], ["avg_asc", "Средняя цена ↑"], ["avg_desc", "Средняя цена ↓"],
  ["liquidity_desc", "По ликвидности"], ["spread_desc", "По разбросу цен"], ["name", "По названию"],
];
const vehicleSorts = [
  ["speed_ft_desc", "Скорость FT ↓"], ["seats_desc", "Число мест ↓"],
  ["trunk_desc", "Размер багажника ↓"], ["tuning_desc", "Стоимость тюнинга FT ↓"],
];
const referenceSorts = [
  ["section", "По разделам"], ["price_asc", "Цена ↑"], ["price_desc", "Цена ↓"], ["title", "По названию"],
];

export function sortsFor(view: MarketView, section: string, server: string) {
  if (view === "market") return section === "vehicles" && !server.startsWith("RO") ? [...marketSorts, ...vehicleSorts] : marketSorts;
  if (section === "transport" && !server.startsWith("RO")) {
    return [...referenceSorts, ["speed_desc", "Максимальная скорость ↓"], ...vehicleSorts.slice(1)];
  }
  return section === "cases" ? [["section", "По разделам"], ["title", "По названию"], ["rarity", "По редкости"]] : referenceSorts;
}

export type Filter = {
  name: string;
  label: string;
  type: "number" | "string" | "check" | "options";
  options?: string[][];
  facet?: "types" | "fuel" | "origin" | "categories" | "gender" | "rarities" | "garage" | "brands" | "tuning_views" | "elements" | "compatibility";
};

const numbers = (pairs: string[][]): Filter[] => pairs.map(([name, label]) => ({ name, label, type: "number" }));
const checks = (pairs: string[][]): Filter[] => pairs.map(([name, label]) => ({ name, label, type: "check" }));
const marketMetrics = numbers([
  ["sold_min", "Продажи от"], ["sold_max", "Продажи до"],
  ["count_min", "На сервере от"], ["count_max", "На сервере до"],
]);
const price = numbers([["price_min", "Цена от"], ["price_max", "Цена до"]]);
const marketFlags = checks([["priced_only", "С известной ценой"], ["only_sold", "Были продажи"], ["hide_outliers", "Без выбросов цен"]]);
const vehicleNumbers = numbers([["speed_ft_min", "Скорость FT от"], ["seats_min", "Мест от"], ["trunk_min", "Багажник от, кг"]]);
const genders = [["0", "Мужская"], ["1", "Женская"]];
const clothing = ["Головное", "Очки", "Уши", "Часы", "Браслеты", "Маски", "Торс", "Штаны", "Сумки", "Обувь",
  "Аксессуары", "Нижний слой", "Декали", "Верх", "Prop-прочее", "Одежда-прочее"];
const segments = ["до 1 млн", "1-5 млн", "5-10 млн", "10-30 млн", "30-100 млн", "100+ млн"];
const facet = (name: string, label: string, key: NonNullable<Filter["facet"]>): Filter => ({ name, label, type: "options", facet: key });

export function filtersFor(view: MarketView, section: string, server: string): Filter[] {
  if (view === "market") {
    return [
      ...price,
      ...marketMetrics,
      { name: "segment", label: "Ценовой сегмент", type: "options", options: segments.map(value => [value, value]) },
      { name: "signal", label: "Рыночный сигнал", type: "options", options: [
        ["hot", "Активно продаётся"], ["rare", "Редкие продажи"], ["spread", "Большой разброс"],
      ] },
      ...(section === "vehicles" && !server.startsWith("RO") ? [
        facet("type", "Тип транспорта", "types"), facet("origin", "Происхождение", "origin"),
        facet("fuel", "Топливо", "fuel"), ...vehicleNumbers,
      ] : []),
      ...(section === "clothes" ? [
        ...numbers([["component", "Компонент"], ["drawable", "Drawable"], ["texture", "Texture"]]),
        { name: "gender", label: "Пол", type: "options" as const, options: genders },
        { name: "clothes_cat", label: "Категория одежды", type: "options" as const, options: clothing.map(value => [value, value]) },
        { name: "is_prop", label: "Аксессуар", type: "options" as const, options: [["1", "Да"], ["0", "Нет"]] },
      ] : []),
      ...(marketProperties.includes(section) ? numbers([["number", "Номер объекта"]]) : []),
      ...marketFlags,
    ];
  }
  return [
    ...price,
    ...(catalogVehicleDetails.includes(section) && !server.startsWith("RO") ? [
      facet("type", section === "tuning" ? "Раздел тюнинга" : "Тип транспорта", "types"),
      facet("origin", "Происхождение", "origin"),
      facet("brand", "Марка", "brands"),
    ] : []),
    ...(section === "tuning" ? [
      facet("tuning_view", "Вид тюнинга", "tuning_views"), facet("element", "Элемент", "elements"),
      facet("compatibility", "Для транспорта", "compatibility"),
    ] : []),
    ...(section === "transport" && !server.startsWith("RO") ? [
      facet("fuel", "Топливо", "fuel"), ...numbers([["speed_min", "Скорость от"]]), ...vehicleNumbers,
    ] : []),
    ...(section === "clothes" || section === "tuning" ? [facet("category", "Категория", "categories")] : []),
    ...(section === "clothes" ? [facet("gender", "Пол", "gender")] : []),
    ...(section === "cases" ? [
      facet("rarity", "Редкость", "rarities"),
      { name: "available", label: "Доступность в снимке", type: "options" as const, options: [["true", "Было доступно"], ["false", "Было недоступно"]] },
    ] : []),
    ...(catalogProperties.includes(section) && section !== "realty_yacht" ? [
      ...checks([["has_map", "Только с точной меткой"]]),
      ...(section !== "realty_atms" ? [facet("garage", "Гараж", "garage")] : []),
    ] : []),
    ...checks([["priced_only", "С известной ценой"]]),
  ];
}

export function listingRequest(view: MarketView, section: string, server: string, params: URLSearchParams) {
  const typedSize = Number(params.get("per_page"));
  const perPage = pageSizes.includes(typedSize) ? typedSize : 24;
  const sort = sortsFor(view, section, server);
  const output = new URLSearchParams({
    view,
    server_id: server,
    page: String(Math.min(2500, Math.max(1, Number.parseInt(params.get("page") || "1", 10) || 1))),
    per_page: String(perPage),
    sort: sort.find(([key]) => key === params.get("sort"))?.[0] || sort[0][0],
  });
  if (view === "market") output.set("kind", section);
  else if (section !== "all") output.set("section", section);
  const q = (params.get("q") || "").trim().slice(0, 160);
  if (q) output.set("q", q);
  for (const { name } of filtersFor(view, section, server)) {
    const value = params.get(name);
    if (value) output.set(name, value);
  }
  return output;
}

export function listingPath(view: MarketView, section: string, params: URLSearchParams) {
  const clean = new URLSearchParams(params);
  if (view === "catalog") clean.set("view", view);
  else {
    clean.delete("view");
    clean.delete("item");
  }
  if (clean.get("server_id") === defaultServer) clean.delete("server_id");
  const path = section === defaultSection(view) ? marketRoot : marketplacePath(section);
  return clean.size ? `${path}?${clean}` : path;
}

export function detailPath(view: MarketView, section: string, id: string | number, server: string) {
  const params = new URLSearchParams();
  if (server !== defaultServer) params.set("server_id", server);
  if (view === "catalog") {
    params.set("item", String(id));
    return listingPath(view, section, params);
  }
  return marketplacePath(section, String(id)) + (params.size ? `?${params}` : "");
}

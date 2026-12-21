import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import FamilyLeavePage from "./FamilyLeavePage";

const msk = (day: number, time = "00:00") => Date.parse(`2026-12-${String(day).padStart(2,"0")}T${time}:00+03:00`) / 1000;
const items = [
  { name: "Участник А", kind: "leave", status: "finished", starts_at: msk(16), ends_at: msk(26), ended_at: msk(19, "09:42") },
  { name: "Участник Б", kind: "leave", status: "approved", starts_at: msk(17), ends_at: msk(22) },
  { name: "Участник В", kind: "leave", status: "approved", starts_at: msk(18), ends_at: null },
  { name: "Участник Г", kind: "afk", status: "approved", starts_at: msk(19, "13:00"), ends_at: msk(19, "14:00") },
];

async function openCalendar(reducedMotion = false, records = items) {
  vi.spyOn(Date, "now").mockReturnValue(msk(19, "13:30") * 1000);
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: reducedMotion && query === "(prefers-reduced-motion: reduce)",
  }));
  vi.stubGlobal("fetch", async (path: string) => {
    if (path === "/api/me") return Response.json({ user: { id: "1" }, permissions: {}, shadow_mode: false });
    if (path === "/api/me/leave") return Response.json({ user_id: "1", can_review: false, items: records, mine: [] });
    if (path === "/api/me/leave/history") return Response.json({
      items: [{ name: "Участник Д", kind: "leave", start: msk(12), end: msk(13) }],
    });
    throw new Error(`Неожиданный запрос ${path}`);
  });
  render(<FamilyLeavePage />);
  return within(await screen.findByRole("region", { name: "Календарь отпусков" }));
}

const agenda = () => within(screen.getByRole("region", { name: "Отсутствия за день" }));
const entry = (name: string) => agenda().getByText(name).closest("article");

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("оставляет отпуск 1–15 одной полосой и переключает два АФК одного игрока по нажатию на имя", async () => {
  const calendar = await openCalendar(false, [
    { ...items[1], name: "Участник Е | 300", starts_at: msk(1), ends_at: msk(16) },
    { ...items[3], name: "Участник Е | 301" },
    { ...items[3], name: "Участник Е | 301", starts_at: msk(19, "17:00"), ends_at: msk(19, "18:00") },
  ]);
  const first = calendar.getByText("#300").closest(".fl-person")!;
  const second = calendar.getByText("#301").closest(".fl-person")!;
  expect(first.querySelectorAll(".fl-bar")).toHaveLength(1);
  expect(first.querySelector(".fl-bar")).toHaveStyle({ gridColumn: "1 / 16" });
  const afks = second.querySelectorAll(".fl-bar");
  expect(afks).toHaveLength(2);
  expect(afks[0]).toHaveStyle({ gridColumn: "19 / 20", gridRow: "1" });
  expect(afks[1]).toHaveStyle({ gridColumn: "19 / 20", gridRow: "2" });
  fireEvent.click(calendar.getByText("#301"));
  expect(agenda().getAllByRole("article")[0]).toHaveTextContent("13:00 — 14:00");
  fireEvent.click(calendar.getByText("#301"));
  expect(agenda().getAllByRole("article")[0]).toHaveTextContent("17:00 — 18:00");
});

it("показывает полный срок в строке игрока даже при пересечении с тремя другими записями", async () => {
  const calendar = await openCalendar();
  const bar = calendar.getByText("Участник А").closest(".fl-person")?.querySelector(".fl-bar");
  expect(bar).toBeVisible();
  expect(bar).toHaveStyle({ gridColumn: "16 / 20" });
  expect(bar).toHaveAttribute("data-after", "false");
  expect(calendar.getByText("Участник Б").closest(".fl-person")?.querySelector(".fl-bar")).toHaveStyle({gridColumn:"17 / 22"});
  expect(calendar.getByText("Участник В").closest(".fl-person")?.querySelector(".fl-bar")).toHaveStyle({gridColumn:"18 / 32"});
  expect(calendar.queryByText(/^\+\d+$/)).toBeNull();
  fireEvent.click(calendar.getByRole("button", { name: /16 декабря/ }));
  expect(agenda().getAllByRole("article")).toHaveLength(1);
  expect(entry("Участник А")).toHaveTextContent("09:42");
});

it("показывает все четыре записи 19 декабря с фактическим возвратом и временем по Москве", async () => {
  const calendar = await openCalendar();
  expect(calendar.getByRole("button", { current: "date", pressed: true })).toHaveAccessibleName(/19 декабря/);
  expect(agenda().getAllByRole("article")).toHaveLength(4);
  expect(entry("Участник А")).toHaveTextContent(/Завершено.*19 дек.*09:42/);
  expect(entry("Участник А")).not.toHaveTextContent("26 дек");
  expect(entry("Участник Б")).toHaveTextContent(/Сейчас.*21 дек.*включительно.*Возврат 22 дек.*00:00/);
  expect(entry("Участник В")).toHaveTextContent(/Сейчас.*бессрочно/);
  expect(entry("Участник Г")).toHaveTextContent(/АФК.*Сейчас.*13:00 — 14:00/);
  expect(agenda().queryByRole("button", { name: /Завершить/ })).toBeNull();
  fireEvent.click(calendar.getByRole("button", { name: /20 декабря/ }));
  expect(agenda().getAllByRole("article")).toHaveLength(2);
  expect(entry("Участник Б")).toBeVisible();
  expect(entry("Участник В")).toBeVisible();
});

it("совмещает фильтр по типу и поиск по имени, а сброс возвращает записи выбранного дня", async () => {
  await openCalendar();
  const types = within(screen.getByRole("group", { name: "Тип отсутствия" }));
  fireEvent.click(types.getByRole("button", { name: "АФК" }));
  expect(agenda().getAllByRole("article")).toHaveLength(1);
  expect(entry("Участник Г")).toBeVisible();
  fireEvent.change(screen.getByRole("searchbox", { name: "Поиск по имени" }), { target: { value: "УЧАСТНИК А" } });
  expect(agenda().getByText("По этому имени записей нет.")).toBeVisible();
  fireEvent.click(types.getByRole("button", { name: "Отпуск" }));
  expect(agenda().getAllByRole("article")).toHaveLength(1);
  expect(entry("Участник А")).toBeVisible();
  fireEvent.click(types.getByRole("button", { name: "АФК" }));
  fireEvent.click(agenda().getByRole("button", { name: "Сбросить фильтры" }));
  expect(agenda().getAllByRole("article")).toHaveLength(4);
});

it("сортирует по ближайшему возврату и совмещает статусы с выбранным днём", async () => {
  const calendar = await openCalendar();
  const status = screen.getByRole("combobox",{name:"Статус отсутствия"});
  const sort = screen.getByRole("combobox",{name:"Сортировка игроков"});
  const names = () => Array.from(document.querySelectorAll(".fl-person bdi"), n => n.textContent);
  fireEvent.change(sort,{target:{value:"return"}});
  expect(names()).toEqual(["Участник Г","Участник Б","Участник А","Участник Д","Участник В"]);
  expect(agenda().getAllByRole("article").map(row=>row.querySelector("bdi")?.textContent))
    .toEqual(["Участник Г","Участник Б","Участник А","Участник В"]);
  fireEvent.change(status,{target:{value:"current"}});
  expect(names()).toEqual(["Участник Г","Участник Б","Участник В"]);
  fireEvent.change(status,{target:{value:"open"}});
  expect(names()).toEqual(["Участник В"]);
  fireEvent.change(status,{target:{value:"day"}});
  fireEvent.click(calendar.getByRole("button",{name:/20 декабря/}));
  expect(names()).toEqual(["Участник Б","Участник В"]);
  fireEvent.click(calendar.getByRole("button",{name:/13 декабря/}));
  expect(names()).toHaveLength(0);
  fireEvent.click(agenda().getByRole("button",{name:"Следующий день с записями"}));
  expect(names()).toEqual(["Участник А"]);
  fireEvent.click(calendar.getByRole("button",{name:/20 декабря/}));
  fireEvent.click(screen.getByRole("button",{name:"Сбросить все настройки графика"}));
  expect(names()).toHaveLength(5);
  expect(sort).toHaveValue("priority");
  expect(status).toHaveValue("all");
  expect(calendar.getByRole("button",{name:/20 декабря/})).toHaveAttribute("aria-pressed","true");
});

it("переносит бессрочный отпуск в январь и возвращается к архиву и сегодняшнему дню", async () => {
  const calendar = await openCalendar();
  fireEvent.click(screen.getByRole("button", { name: "Следующий месяц" }));
  expect(screen.getByRole("heading", { name: /январь 2027/i })).toBeVisible();
  expect(agenda().getAllByRole("article")).toHaveLength(1);
  expect(entry("Участник В")).toHaveTextContent("бессрочно");
  fireEvent.click(screen.getByRole("button", { name: "Предыдущий месяц" }));
  fireEvent.click(calendar.getByRole("button", { name: /12 декабря/ }));
  expect(entry("Участник Д")).toHaveTextContent("Из архива");
  fireEvent.click(screen.getByRole("button", { name: "Сегодня" }));
  expect(agenda().getByRole("heading", { name: /19 декабря/ })).toBeVisible();
});

it("при сниженной анимации показывает локальную эмблему без переключателя анимации", async () => {
  await openCalendar(true);
  expect(screen.getByAltText("")).toHaveAttribute("src", "/community.svg");
  expect(screen.queryByRole("button", { name: /анимацию/ })).not.toBeInTheDocument();
});

it("руководитель подтверждает возврат по ID заявки, даже если у двух игроков одинаковые ники", async () => {
  // jsdom does not implement native dialog layout or scrolling.
  const create = document.createElement.bind(document);
  vi.spyOn(document, "createElement").mockImplementation((tag: string, opts?: ElementCreationOptions) => {
    const node = create(tag, opts);
    if (node instanceof HTMLDialogElement) {
      node.showModal = () => {node.open = true;};
      node.close = () => {node.open = false;};
    }
    node.scrollIntoView = vi.fn();
    return node;
  });
  vi.spyOn(Date, "now").mockReturnValue(msk(19, "13:30") * 1000);
  vi.stubGlobal("matchMedia", () => ({matches:false}));
  const rows = ["1", "2"].map(user_id => ({
    ...items[2], id:user_id.repeat(32), user_id, static_id:"1000"+user_id, revision:2,
    reason:"Личная причина", comment:"Закрытый комментарий", ended_at:null as number | null,
  }));
  const writes: object[] = [];
  vi.stubGlobal("fetch", async (path:string, options: RequestInit) => {
    if (path === "/api/me") return Response.json({user:{id:"1"}, permissions:{leadership:true}, csrf_token:"test-only"});
    if (path === "/api/me/leave/history") return Response.json({items:[]});
    if (path === "/api/me/leave") return Response.json({user_id:"1", can_review:true, items:[], mine:[]});
    if (path === "/api/staff/leave") return Response.json({user_id:"1", can_review:true, items:rows});
    if (options.method === "POST") {
      writes.push({path,body:JSON.parse(String(options.body))});
      // The server accepted the finish one minute ahead of the browser clock.
      Object.assign(rows[1], {status:"finished", ended_at:msk(19, "13:31"), revision:3});
      return Response.json({item:rows[1]});
    }
    throw new Error(path);
  });
  render(<FamilyLeavePage />);
  const stop = await screen.findByRole("button",{name:"Завершить отпуск"});
  fireEvent.click(stop);
  const dialog = within(screen.getByRole("dialog"));
  expect(dialog.getByText(/10002/)).toBeVisible();
  expect(dialog.queryByRole("textbox")).toBeNull();
  fireEvent.click(dialog.getByRole("button",{name:"Назад"}));
  expect(writes).toEqual([]);
  fireEvent.click(stop);
  fireEvent.click(screen.getByRole("button",{name:"Завершить сейчас"}));
  expect(await agenda().findByText("Завершено")).toBeVisible();
  expect(writes).toEqual([{path:"/api/staff/leave/" + rows[1].id + "/finish",body:{revision:2}}]);
  expect(agenda().queryByRole("button",{name:"Завершить отпуск"})).toBeNull();
  expect(agenda().queryByText("Личная причина")).toBeNull();
});

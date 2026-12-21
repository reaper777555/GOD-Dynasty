import { FeaturesContext } from "../features";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "../auth";
import { LiveUpdatesProvider } from "../liveUpdates";
import { LandingPage, NewsDetailPage, NewsPage } from "./PublicPages";

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("public news", () => {
  it("removes a withdrawn article from an open page and shows it again when republished", async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, "random").mockReturnValue(0);
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    let stream: EventTarget;
    vi.stubGlobal("EventSource", class extends EventTarget {
      constructor() {
        super();
        stream = this;
      }

      close() {}
    });
    const article = {
      slug: "lifecycle",
      title: "Первый выпуск",
      summary: "Описание выпуска",
      body: "Полный текст первого выпуска.",
      cover_url: null,
      status: "published",
      published_at: "2026-11-16T10:00:00Z",
      updated_at: "2026-11-16T10:00:00Z",
    };
    const request = vi.fn()
      .mockResolvedValueOnce(Response.json({ ok: true, article }))
      .mockResolvedValueOnce(new Response("Временно недоступно.", { status: 503 }))
      .mockResolvedValueOnce(new Response("Новость не найдена.", { status: 404 }))
      .mockResolvedValueOnce(Response.json({
        ok: true,
        article: { ...article, title: "Обновлённый выпуск", body: "Новый текст выпуска." },
      }));
    vi.stubGlobal("fetch", request);

    render(
      <LiveUpdatesProvider sessionKey="public">
        <MemoryRouter initialEntries={["/news/lifecycle"]}>
          <Routes><Route path="/news/:slug" element={<NewsDetailPage />} /></Routes>
        </MemoryRouter>
      </LiveUpdatesProvider>,
    );
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(article.body)).toBeInTheDocument();

    const refresh = async () => {
      await act(async () => {
        stream.dispatchEvent(new MessageEvent("refresh", { data: JSON.stringify({ topics: ["news_public"] }) }));
        await vi.advanceTimersByTimeAsync(5_100);
      });
    };
    await act(async () => {
      stream.dispatchEvent(new MessageEvent("ready", { data: JSON.stringify({ topics: ["news_public"] }) }));
    });
    await refresh();
    expect(screen.getByText(article.body)).toBeInTheDocument();
    expect(screen.queryByText("Временно недоступно.")).not.toBeInTheDocument();

    await refresh();
    expect(screen.queryByText(article.body)).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: article.title })).not.toBeInTheDocument();
    expect(screen.getByText("Новость не найдена.")).toBeInTheDocument();

    await refresh();
    expect(screen.getByRole("heading", { name: "Обновлённый выпуск" })).toBeInTheDocument();
    expect(screen.getByText("Новый текст выпуска.")).toBeInTheDocument();
    expect(screen.queryByText("Новость не найдена.")).not.toBeInTheDocument();
    expect(request).toHaveBeenCalledTimes(4);
  });

  it("renders staff-authored body as text, never as unsafe HTML", async () => {
    const body = "Первый абзац.\n\n<img src=x onerror=alert(1)>";
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      new Response(JSON.stringify({
        ok: true,
        article: {
          slug: "safety",
          title: "Проверенная новость",
          summary: "Краткое описание",
          body,
          cover_url: null,
          status: "published",
          published_at: "2026-11-16T10:00:00Z",
          updated_at: "2026-11-16T10:00:00Z",
        },
      }), { status: 200, headers: { "Content-Type": "application/json" } }),
    ));

    const { container } = render(
      <MemoryRouter initialEntries={["/news/safety"]}>
        <Routes><Route path="/news/:slug" element={<NewsDetailPage />} /></Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByRole("heading", { name: "Проверенная новость" })).toBeInTheDocument());
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(container.querySelector(".news-body img")).toBeNull();
  });

  it("replaces a failed list cover with an accessible branded fallback", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      new Response(JSON.stringify({
        ok: true,
        items: [{
          slug: "broken-cover",
          title: "Новость с недоступной обложкой",
          summary: "Карточка остаётся аккуратной даже при ошибке изображения.",
          body: "",
          cover_url: "https://media.example.invalid/broken.jpg",
          status: "published",
          published_at: "2026-11-16T10:00:00Z",
          updated_at: "2026-11-16T10:00:00Z",
        }],
      }), { status: 200, headers: { "Content-Type": "application/json" } }),
    ));

    const { container } = render(
      <MemoryRouter initialEntries={["/news"]}>
        <Routes><Route path="/news" element={<NewsPage />} /></Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByRole("heading", { name: "Новость с недоступной обложкой" })).toBeInTheDocument());
    const cover = container.querySelector<HTMLImageElement>(".news-index__cover > img");
    expect(cover).not.toBeNull();
    fireEvent.error(cover as HTMLImageElement);

    expect(screen.getByRole("img", { name: "Обложка новости «Новость с недоступной обложкой» недоступна" })).toBeInTheDocument();
    expect(container.querySelector('img[src="https://media.example.invalid/broken.jpg"]')).toBeNull();
    expect(screen.getByRole("link", { name: "Читать новость «Новость с недоступной обложкой»" })).toHaveAttribute("href", "/news/broken-cover");
  });

  it("keeps the detail page usable when its cover fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      new Response(JSON.stringify({
        ok: true,
        article: {
          slug: "detail-cover",
          title: "Подробная новость",
          summary: "Содержание не зависит от внешней картинки.",
          body: "Основной текст публикации.",
          cover_url: "https://media.example.invalid/detail.jpg",
          status: "published",
          published_at: "2026-11-16T10:00:00Z",
          updated_at: "2026-11-16T10:00:00Z",
        },
      }), { status: 200, headers: { "Content-Type": "application/json" } }),
    ));

    const { container } = render(
      <MemoryRouter initialEntries={["/news/detail-cover"]}>
        <Routes><Route path="/news/:slug" element={<NewsDetailPage />} /></Routes>
      </MemoryRouter>,
    );

    const cover = await screen.findByRole("img", { name: "Обложка новости «Подробная новость»" });
    fireEvent.error(cover);

    expect(screen.getByRole("img", { name: "Обложка новости «Подробная новость» недоступна" })).toBeInTheDocument();
    expect(container.querySelector(".news-body")).toHaveTextContent("Основной текст публикации.");
    expect(container.querySelector(".news-detail__back")).toHaveAttribute("href", "/news");
  });
});

describe("public landing", () => {
  it("keeps the live proof and latest news compact", async () => {
    vi.setSystemTime(new Date("2026-11-16T10:00:00Z"));
    const articles = ["Первая", "Вторая", "Третья", "Четвёртая"].map((title, index) => ({
      slug: `news-${index + 1}`,
      title,
      summary: `${title} новость`,
      body: "",
      cover_url: null,
      status: "published",
      published_at: "2026-11-16T10:00:00Z",
      updated_at: "2026-11-16T10:00:00Z",
    }));

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/me") return Response.json({ ok: false }, { status: 401 });
      const payload = url.includes("server-status")
        ? {
          ok: true,
          updated_at: "2026-11-16T10:00:00Z",
          services: [{ name: "GOD Core", status: "online" }],
          game_servers: {
            status: "online",
            updated_at: "2026-11-16T10:00:00Z",
            players: 30_402,
            queued_players: 49,
            servers: 22,
            online_servers: 22,
            items: [
              { id: "RU15", name: "Phoenix", project_id: "majestic", status: "online", players: 1842, queued_players: 3, player_capacity: null },
              { id: "RO3", name: "Кутузовский", project_id: "russiaonline", status: "maintenance", players: null, queued_players: null, player_capacity: null },
              { id: "RO4", name: "Пресненский", project_id: "russiaonline", status: "online", players: 1200, queued_players: 15, player_capacity: null },
              { id: "RO5", name: "Другой сервер", project_id: "russiaonline", status: "unknown", players: null, queued_players: null, player_capacity: null },
            ],
            projects: [
              { id: "majestic", name: "Majestic RP", status: "online", players: 24_411, queued_players: 39, servers: 19, online_servers: 19 },
              { id: "russiaonline", name: "Россия Онлайн", status: "online", players: 5_991, queued_players: 10, servers: 3, online_servers: 3 },
            ],
          },
        }
        : { ok: true, items: articles };
      return new Response(JSON.stringify(payload), { status: 200, headers: { "Content-Type": "application/json" } });
    }));

    const { container } = render(
      <MemoryRouter>
        <FeaturesContext.Provider value={{ discord: true, market: true, servers: true }}><AuthProvider><LandingPage /></AuthProvider></FeaturesContext.Provider>
      </MemoryRouter>,
    );

    expect(screen.getByRole("heading", { name: "GOD Dynasty", level: 1 })).toBeInTheDocument();
    expect(screen.getByText("Семья на Majestic RP")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "GOD", level: 1 })).not.toBeInTheDocument();
    expect(screen.getByRole("img", { name: /эмблема GOD Dynasty/i })).toHaveAttribute("src", "/community.svg");
    expect(screen.getByRole("link", { name: "Войти через Discord" })).toHaveAttribute("href", "/oauth/start?return_to=%2Fdashboard");
    expect(screen.getByRole("link", { name: "Все публикации" })).toHaveAttribute("href", "/news");
    await waitFor(() => expect(screen.getByText("Первая")).toBeInTheDocument());
    expect(container.querySelectorAll(".news-preview-list article")).toHaveLength(3);
    expect(screen.queryByText("Четвёртая")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Онлайн серверов" })).toBeInTheDocument();
    expect(screen.getByText("Все серверы · 30 402")).toBeInTheDocument();
    expect(screen.getByText("Majestic RP · 24 411")).toBeInTheDocument();
    expect(screen.getByText("Россия Онлайн · 5 991")).toBeInTheDocument();
    expect(screen.getByText("22/22 серверов")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Полный список ↓" })).toHaveAttribute("href", "#game-servers");
    const serverList = screen.getByRole("region", { name: "Игровые серверы · 4" });
    const filter = within(serverList).getByRole("group", { name: "Игровой проект" });
    expect(within(serverList).getAllByRole("listitem")).toHaveLength(4);
    expect(within(serverList).getByText("Phoenix")).toBeInTheDocument();
    expect(within(serverList).getByText("Очередь 3")).toBeInTheDocument();
    expect(within(serverList).getByText("Кутузовский")).toBeInTheDocument();
    expect(within(serverList).getByText("Техработы")).toBeInTheDocument();
    const russiaOnline = within(filter).getByRole("button", { name: "Россия Онлайн" });
    fireEvent.click(russiaOnline);
    expect(russiaOnline).toHaveAttribute("aria-pressed", "true");
    expect(within(serverList).queryByText("Phoenix")).not.toBeInTheDocument();
    expect(within(serverList).getByText("Кутузовский")).toBeInTheDocument();
    const presnensky = within(serverList).getByText("Пресненский").closest("li");
    expect(presnensky?.querySelector("img")).toBeNull();
    expect(presnensky).toHaveTextContent("Очередь 15");
    const futureServer = within(serverList).getByText("Другой сервер").closest("li");
    expect(futureServer?.querySelector("img")).toBeNull();
    expect(screen.queryByRole("link", { name: /награды/i })).not.toBeInTheDocument();
    expect(screen.getAllByRole("link", { name: "Вступить в семью" }).map((link) => link.getAttribute("href"))).toEqual(["/join", "/join"]);
    expect(container.textContent).not.toMatch(/скриншот персонажа/i);
  });

  it("counts down to midnight in Moscow and shows the greeting at midnight", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-31T20:59:00Z"));
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => String(input) === "/api/me"
      ? Response.json({ ok: false }, { status: 401 })
      : Response.json({ ok: true, items: [] })));

    await act(async () => {
      render(<MemoryRouter><FeaturesContext.Provider value={{ discord: true, market: true, servers: true }}><AuthProvider><LandingPage /></AuthProvider></FeaturesContext.Provider></MemoryRouter>);
    });

    expect(screen.getByRole("img", { name: /Новогодняя эмблема/i })).toHaveAttribute("src", "/community.svg");
    expect(screen.getByText("Минуты").nextElementSibling).toHaveAttribute("aria-label", "01");
    expect(screen.getByText("Секунды").nextElementSibling).toHaveAttribute("aria-label", "00");
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(screen.getByText("Минуты").nextElementSibling).toHaveAttribute("aria-label", "00");
    expect(screen.getByText("Секунды").nextElementSibling).toHaveAttribute("aria-label", "59");
    expect(screen.getByText("Секунды").nextElementSibling?.querySelector(".calendar-leaf__turn")).toBeInTheDocument();

    await act(async () => vi.advanceTimersByTimeAsync(59_000));

    expect(screen.getByText("С Новым 2027 годом!")).toBeInTheDocument();
    expect(screen.queryByText("До Нового года")).not.toBeInTheDocument();
  });
});

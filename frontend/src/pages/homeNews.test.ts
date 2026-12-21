import { describe, expect, it } from "vitest";
import { godHomeNews } from "./homeNews";

const post = (title: string, published_at = "2026-12-18T21:02:21Z", project = "majestic") =>
  ({ title, published_at, project });

describe("home news preview", () => {
  it("shows one anniversary per server and Moscow day without touching the feed", () => {
    const feed = [post("Сегодня День рождения отмечает сервер Portland (17)"),
      post("Сегодня Portland отмечает свой первый день рождения 🍰", "2026-12-19T05:00:00Z"),
      post("Phoenix отмечает день рождения"), post("Новости из деморгана"), post("Вечер")];
    expect(godHomeNews(feed)).toEqual([feed[0], feed[2], feed[3]]);
    expect(feed).toHaveLength(5);
  });

  it("retains similar titles from a different project or date", () => {
    const feed = [post("Сводка дня"), post("СВОДКА   ДНЯ"), post("Сводка дня", "2026-12-18T20:59:00Z"),
      post("Сводка дня", undefined, "other")];
    expect(godHomeNews(feed)).toEqual([feed[0], feed[2], feed[3]]);
  });
});

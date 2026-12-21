import type { NewsArticle } from "../types";
import { useFeatures } from "../features";
import { godHomeNews } from "./homeNews";
import "./welcome.css";

const tools = [
  { href: "/guides", label: "Гайды", body: "Читай инструкции и ищи заметки по названию.",
    path: "M12 6C8 3 6 3 2 4v15c4-1 6-1 10 2 4-3 6-3 10-2V4c-4-1-6-1-10 2Zm0 0v15" },
  { href: "/capture-map", label: "Карта", body: "Открой свою карту и увеличь нужный участок.",
    path: "M3 6l6-3 6 3 6-3v15l-6 3-6-3-6 3V6Zm6-3v15m6-12v15" },
  { href: "/animations", label: "Анимации", body: "Смотри записи в формате MP4 и WebM.",
    path: "M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2ZM10 8l6 4-6 4Z" },
];

export function Welcome({ articles }: { articles: NewsArticle[] }) {
  const { discord, market, unavailable } = useFeatures();
  const recent = godHomeNews(articles);
  return <div className="welcome">
    <section className="welcome-hero" aria-labelledby="welcome-title">
      <div className="welcome-copy">
        <p>Семья на Majestic RP</p>
        <h1 id="welcome-title">GOD <span>Dynasty</span></h1>
        {discord || market ? <nav aria-label="Сервисы сообщества">
          {discord && <a href="/join">Вступить в семью</a>}
          {market && <a href="/marketplace">Маркетплейс</a>}
        </nav> : null}
      </div>
      <div className="welcome-crest" aria-hidden="true">
        <img src="/community.svg" width="216" height="216" alt="" fetchPriority="high" />
      </div>
    </section>
    <section className="welcome-tools" aria-labelledby="tools-heading">
      <h2 id="tools-heading">Инструменты игрока</h2>
      <div>{tools.map(tool => <a key={tool.href} href={tool.href}>
        <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.7"><path d={tool.path} /></svg>
        <span><strong>{tool.label}</strong><small>{tool.body}</small></span>
        <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.8"><path d="M5 12h14m-6-6 6 6-6 6" /></svg>
      </a>)}</div>
    </section>
    {recent.length > 0 && <section className="welcome-news" aria-labelledby="public-news">
      <h2 id="public-news">Новости</h2>
      {recent.map(item => <a key={item.slug} href={`/news/${encodeURIComponent(item.slug)}`}>{item.title}</a>)}
    </section>}
    <footer>
      <span>{unavailable ? "Интернет-сервисы временно недоступны" : "Мониторинг серверов не подключён"}</span>
      <nav aria-label="Ссылки сообщества"><a href="/news">Новости</a><a href="/leaderboard">Рейтинг</a></nav>
    </footer>
  </div>;
}

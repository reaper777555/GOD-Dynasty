import * as React from "react";
import { useSearchParams } from "react-router-dom";
import { Icon } from "../components/icons";
import { ErrorState, LoadingState } from "../components/ui";
import { useResource } from "../hooks";
import "./member-knowledge.css";

interface MemberKnowledgeCard {
  id: string;
  title: string;
  description: string;
  image_url: string | null;
}

interface MemberKnowledgeChannel {
  channel_id: string;
  name: string;
  cards: MemberKnowledgeCard[];
}

const knowledgeRequest: RequestInit = { cache: "no-store" };
const knowledgeImage = /^\/api\/me\/knowledge\/media\/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/iu;
const knowledgeLink = /^\[([^\]\n]+)\]\((https:\/\/[^\s)]+)\)$/iu;

function knowledgeInline(text: string): React.ReactNode {
  return text.split(/(\*\*[^*\n]+\*\*|\[[^\]\n]+\]\(https:\/\/[^\s)]+\))/iu).map((token, i) => {
    if (i % 2 === 0) return token.split(/\b(F1|F2|Alt|Tab)\b/u).map((part, j) =>
      j % 2 ? <kbd key={j}>{part}</kbd> : part);
    if (token.startsWith("**")) return <strong key={i}>{knowledgeInline(token.slice(2, -2))}</strong>;
    const link = knowledgeLink.exec(token);
    if (!link) return token;
    let url: URL;
    try { url = new URL(link[2]); } catch { return link[1]; }
    if (/(^|\.)wiki\.majestic-rp\.ru\.?$/iu.test(url.hostname)) return link[1];
    if (url.protocol !== "https:" || url.username || url.password) return link[1];
    const video = /(^|\.)(youtu\.be|youtube\.com)$/iu.test(url.hostname);
    return <a key={i} href={url.href} title={url.hostname} target="_blank" rel="noopener noreferrer">
      {video && <svg className="mk-play" width="17" height="17" viewBox="0 0 16 16" aria-hidden="true">
        <path fill="currentColor" d="M4 2.5a.7.7 0 0 1 1-.6l9 5.5a.7.7 0 0 1 0 1.2l-9 5.5a.7.7 0 0 1-1-.6Z" />
      </svg>}
      <span>{link[1]}</span><Icon name="arrow" width={16} height={16} />
    </a>;
  });
}

function KnowledgeText({ text }: { text: string }) {
  const blocks: { type: "list" | "text" | "links"; lines: string[] }[] = [];
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    const item = line.startsWith("•");
    const content = item ? line.slice(1).trim() : line;
    const link = knowledgeLink.exec(content);
    if (link && /^https:\/\/(?:[\w-]+\.)*wiki\.majestic-rp\.ru\.?(?:[:/?#]|$)/iu.test(link[2])) continue;
    const type = link ? "links" : item ? "list" : "text";
    if (!content) continue;
    const previous = blocks.at(-1);
    if (previous?.type === type && type !== "text") previous.lines.push(content);
    else blocks.push({ type, lines: [content] });
  }
  return <div className="mk-text">{blocks.map(({ type, lines }, i) => type === "text"
    ? /^\*\*[^*]+\*\*$/u.test(lines[0])
      ? <h3 key={i}>{lines[0].slice(2, -2)}</h3>
      : <p key={i}>{knowledgeInline(lines[0])}</p>
    : <ul key={i} className={type === "links" ? "mk-links" : undefined}>
      {lines.map((line, j) => <li key={j}>{knowledgeInline(line)}</li>)}
    </ul>)}</div>;
}

function KnowledgeImage({ src, title }: { src: string; title: string }) {
  const dialog = React.useRef<HTMLDialogElement>(null);
  const canvas = React.useRef<HTMLDivElement>(null);
  const [failed, setFailed] = React.useState(false);
  const [viewing, setViewing] = React.useState(false);
  const [zoom, setZoom] = React.useState(false);
  React.useLayoutEffect(() => {
    const stage = canvas.current;
    if (!zoom || !stage) return;
    stage.scrollLeft = (stage.scrollWidth - stage.clientWidth) / 2;
    stage.scrollTop = (stage.scrollHeight - stage.clientHeight) / 2;
  }, [zoom]);

  if (failed) return <p className="mk-unavailable" role="status">Изображение недоступно</p>;
  return <>
    <button className="mk-preview" type="button" aria-label={`Открыть изображение «${title}»`} aria-haspopup="dialog"
      onClick={() => { dialog.current?.showModal(); setViewing(true); }}>
      <img src={src} alt={title} decoding="async" loading="lazy" onError={() => setFailed(true)} />
      <span><Icon name="search" width={17} height={17} />Увеличить</span>
    </button>
    <dialog ref={dialog} className="mk-dialog" aria-label={title}
      onClose={() => { setViewing(false); setZoom(false); }}
      onClick={event => { if (event.target === event.currentTarget) dialog.current?.close(); }}>
      <div>
        <strong>{title}</strong>
        <button type="button" aria-pressed={zoom} onClick={() => setZoom(!zoom)}>{zoom ? "Уместить" : "Увеличить"}</button>
        <button type="button" aria-label="Закрыть просмотр" onClick={() => dialog.current?.close()}>
          <Icon name="close" width={20} height={20} />
        </button>
      </div>
      {viewing && <div ref={canvas} className="mk-canvas" data-zoom={zoom} tabIndex={zoom ? 0 : undefined}>
        <img src={src} alt={title} onError={() => setFailed(true)} />
      </div>}
    </dialog>
  </>;
}

function knowledgeSearch(value: string) {
  return value.toLowerCase().replaceAll("ё", "е").replace(/\s+/gu, " ").trim();
}

const isTech = (channel: MemberKnowledgeChannel) => channel.name === "Техническая помощь";
const symptoms = [
  [/запуск|установ/u, "краш вылет вылетает зависает ошибка чёрный экран не открывается не запускается гта gta launcher лаунчер", "Игра закрывается или чёрный экран", "Старт"],
  [/подключени|загрузк/u, "интернет пинг грузит не грузится медленно не заходит дисконнект сервер сеть http", "Сервер не отвечает, долгая загрузка", "Сеть"],
  [/звук|микрофон/u, "войс войсе голос микрофон не работает не слышу не слышно меня не слышат звук voice f1 f2", "Не слышу игроков или меня не слышат", "Голос"],
  [/аккаунт|защит/u, "вход пароль взлом рокстар rockstar authenticator соцклуб social club 2fa смс телефон", "Social Club, телефон и защита входа", "Доступ"],
] as const;

function findArticles(channels: MemberKnowledgeChannel[], section: string, query: string) {
  const phrase = knowledgeSearch(query);
  const words = phrase.split(" ");
  return channels.filter(channel => !section || section === channel.channel_id).flatMap(channel =>
    channel.cards.flatMap(card => {
      const title = knowledgeSearch(card.title);
      const symptom = isTech(channel) ? symptoms.find(([pattern]) => pattern.test(title)) : undefined;
      const body = card.description.replace(/\[([^\]]+)\]\(https:\/\/[^)]+\)/gu, "$1").replaceAll("**", "");
      const content = knowledgeSearch([channel.name, title, body, symptom?.[1], symptom?.[2]].join(" "));
      if (!words.every(word => content.includes(word))) return [];
      const score = !phrase ? 0 : title.includes(phrase) ? 3 : knowledgeSearch(body).includes(phrase) ? 2 : 1;
      const line = phrase && body.split("\n").find(s => words.some(word => word.length > 2 && knowledgeSearch(s).includes(word)));
      return [{ channel, card, score, line, symptom }];
    })).sort((a, b) => b.score - a.score);
}

function TopicIcon({ name }: { name: string }) {
  const paths: Record<string, string> = {
    "Правила проекта": "M12 3 4 6v5q0 6 8 10 8-4 8-10V6z M8.7 11.6l2.2 2.2 4.5-5",
    "Ограбления и RP": "M3 9h18v11H3z M9 9V5h6v4 M3 13h18 M11 13v2h2v-2",
    "Основы игры": "M5 6q7-2 14 0l3 12q-2 3-6-2H8q-4 5-6 2z M6 11h4m-2-2v4 M15 12h.2m2-2h.2",
    "Связь в команде": "M3 10v4m4-8v12m5-15v18m5-15v12m4-8v4",
    "Капты и события": "M12 2v5m0 10v5M2 12h5m10 0h5 M4 12a8 8 0 1 1 16 0 8 8 0 1 1-16 0 M12 12h.1",
    "Макроигра": "M3 6l6-3 6 3 6-3v15l-6 3-6-3-6 3z M9 3v15m6-12v15",
    "Личная игра": "M8 8a4 4 0 1 1 8 0 4 4 0 1 1-8 0 M4 21q0-6 8-6t8 6",
    "Сборки инвентаря": "M5 10q0-5 7-5t7 5v10H5z M10 5V3h4v2 M8 20v-6h8v6 M9 10h6",
    "Видеоуроки": "M3 5h18v14H3z M10 9l5 3-5 3z",
    "Техническая помощь": "M3 13v-2a9 9 0 0 1 18 0v5q0 5-7 5h-2 M3 12h4v6H5q-2 0-2-2z M21 12h-4v6h3",
    "Старт": "M3 4h18v13H3z M9 21h6m-3-4v4 M10 8l5 2.5-5 2.5z",
    "Сеть": "M2 8q10-9 20 0 M5 12q7-7 14 0 M8 16q4-4 8 0 M12 20h.1",
    "Голос": "M9 5a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0z M5 10v1a7 7 0 0 0 14 0v-1 M12 18v4",
    "Доступ": "M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3 M12 14v3",
  };
  return <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={paths[name] ?? "M5 3h14v18H5z M8 8h8m-8 4h6"} />
  </svg>;
}

const city = "/community.svg";
const highlights = [
  { name: "Основы игры", image: city, title: "Первый выезд с GOD", action: "Открыть гайд", copy: "Что взять с собой, как держать связь и не потеряться на первом сборе." },
  { name: "Сборки инвентаря", image: "/community.svg", title: "Собери рюкзак", action: "Выбрать сборку", copy: "Посмотри, как разложить снаряжение на 17, 20 и 25 кг перед выездом." },
  { name: "Видеоуроки", image: "/community.svg", title: "Разборы на видео", action: "К урокам", copy: "От настроек игры до разбора позиций. Выбери момент, который хочешь отработать." },
];
const directory: Record<string, [string, string]> = {
  "Правила проекта": ["book", "Регламент Phoenix"],
  "Ограбления и RP": ["mask", "Роли и переговоры"],
  "Связь в команде": ["radio", "Как давать коллы"],
  "Капты и события": ["sight", "Подготовка к сбору"],
  "Макроигра": ["map", "Карта и позиции"],
  "Личная игра": ["mouse", "Настройки и тренировка"],
  "Основы игры": ["city", "Первый выезд с GOD"],
  "Сборки инвентаря": ["bag", "Раскладки по весу"],
  "Видеоуроки": ["video", "Приёмы и настройки"],
};
const prompts = ["Игра не запускается", "Не могу подключиться", "Меня не слышат", "Не могу войти в аккаунт"];
function articleCount(n: number) {
  const end = n % 10;
  return n + " " + (n % 100 >= 11 && n % 100 <= 14 ? "статей" : end === 1 ? "статья" : end >= 2 && end <= 4 ? "статьи" : "статей");
}

function TopicArt({ name, cover }: {name: string; cover?: string | null}) {
  const src = name === "Техническая помощь" ? cover : highlights.find(h => h.name === name)?.image;
  if (src) return <img alt="" className="mk-photo" src={src} decoding="async" onError={e => { e.currentTarget.hidden = true; }} />;
  if (!directory[name]) return null;
  return <i className="mk-prop" data-art={directory[name][0]} aria-hidden="true" />;
}

type ChooseTopic = (id: string, article?: string) => void;

function Featured({ slides, choose }: { slides: (typeof highlights[number] & {id: string})[]; choose: ChooseTopic }) {
  const [index, setIndex] = React.useState(0);
  const [held, setHeld] = React.useState(false);
  const [turn, setTurn] = React.useState<"intro" | "manual" | "auto">("intro");
  const start = React.useRef<{x: number; y: number} | null>(null);
  const count = slides.length;
  const current = index % count;
  const slide = slides[current];
  const step = (n: number, automatic = false) => {
    setTurn(automatic ? "auto" : "manual");
    setIndex((n + count) % count);
  };
  return <div className="mk-hero" role="region" aria-label="Подборки" aria-roledescription="Карусель"
    aria-keyshortcuts="ArrowLeft ArrowRight" data-frozen={held || count < 2} data-turn={turn}
    onKeyDown={e => { if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
      e.preventDefault(); step(current + (e.key === "ArrowRight" ? 1 : -1));
    } }}
    onTouchStart={e => { const t = e.touches[0]; start.current = { x: t.clientX, y: t.clientY }; setHeld(true); }}
    onTouchCancel={() => { start.current = null; setHeld(false); }}
    onTouchEnd={e => {
      const t = e.changedTouches[0], a = start.current;
      if (a && Math.abs(t.clientX - a.x) > Math.max(38, Math.abs(t.clientY - a.y) * 1.4)) step(current + (a.x > t.clientX ? 1 : -1));
      start.current = null; setHeld(false);
    }}>
    {slides.map((item, i) => <img key={item.id} alt="" src={item.image} aria-hidden="true"
      className="mk-stage" data-visible={i === current}
      onAnimationEnd={e => { if (i === current && e.animationName === "mk-drift") step(current + 1, true); }}
      fetchPriority={i === 0 ? "high" : "low"} />)}
    <div className="mk-stack">
      {slides.map((item, i) => <div key={item.id} className="mk-lead" aria-hidden={i !== current}>
        <span className="mk-label"><TopicIcon name={item.name} />{item.name}</span>
        <h2>{item.title}</h2>
        <p>{item.copy}</p>
      </div>)}
    </div>
    <div className="mk-rail">
      <button className="mk-read" type="button" aria-label={slide.action + " · " + slide.name} onClick={() => choose(slide.id)}>
        {slide.action} <Icon name="arrow" width={17} height={17} />
      </button>
    </div>
  </div>;
}

function LibraryHome({ channels, cover, choose, search }: {
  channels: MemberKnowledgeChannel[]; cover?: string | null;
  choose: ChooseTopic; search: React.ReactNode;
}) {
  const tech = channels.find(isTech);
  const slides = highlights.flatMap(item => {
    const c = channels.find(c => c.name === item.name);
    return c ? [{...item, id: c.channel_id}] : [];
  });
  const sort = (c: MemberKnowledgeChannel) => Object.keys(directory).indexOf(c.name);
  const sections = channels.filter(c => c !== tech).sort((a,b) => sort(a) - sort(b));
  return <section className="mk mk-home" aria-label="База знаний">
    <header className="mk-heading"><h1>База знаний</h1>{search}</header>
    <div className="mk-focus">
      {slides.length > 0 && <Featured slides={slides} choose={choose} />}
      {tech && <nav className="mk-help" aria-label="Быстрая помощь">
        <button type="button" className="mk-help-title" onClick={() => choose(tech.channel_id)} aria-label={tech.name}>
          <TopicArt name={tech.name} cover={cover} />
          <span>{tech.name}</span><Icon name="arrow" width={18} height={18} />
        </button>
        {symptoms.map(([pattern,,,icon],i) => {
          const article = tech.cards.find(c => pattern.test(knowledgeSearch(c.title)));
          return article && <button key={article.id} type="button" className="mk-problem" onClick={() => choose(tech.channel_id, article.id)}>
            <TopicIcon name={icon} /><span>{prompts[i]}</span><Icon name="arrow" width={16} height={16} />
          </button>;
        })}
      </nav>}
    </div>
    <nav aria-label="Разделы" className="mk-directory">
      <header><h2>Игровые темы</h2>
        <button type="button" className="mk-all" onClick={() => choose("all")}>Все статьи
          <span>{channels.reduce((sum,c) => sum + c.cards.length,0)}</span><Icon name="arrow" width={16} height={16} />
        </button>
      </header>
      <div>
        {sections.map(c => <button key={c.channel_id} type="button" aria-label={c.name} onClick={() => choose(c.channel_id)}>
          <TopicArt name={c.name} />
          <span><strong>{c.name}</strong><small>{directory[c.name]?.[1] || c.cards[0].title}</small></span>
          {c.cards.length > 1 && <span className="mk-count">{articleCount(c.cards.length)}</span>}
        </button>)}
      </div>
    </nav>
  </section>;
}

function CopyArticle({id}: {id: string}) {
  const [state, setState] = React.useState("Скопировать ссылку");
  React.useEffect(() => {
    if (state === "Скопировать ссылку") return;
    const timeout = setTimeout(() => setState("Скопировать ссылку"), 2100);
    return () => clearTimeout(timeout);
  }, [state]);
  return <button type="button" className="mk-copy" title={state} aria-label={state} onClick={async () => {
    const url = new URL("/dashboard/knowledge", location.origin);
    url.searchParams.set("card", id);
    try { await navigator.clipboard.writeText(url.href); setState("Скопировано"); }
    catch { setState("Нет доступа к буферу"); }
  }}>
    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <path d="M10 14a5 5 0 0 0 7 0l4-4a5 5 0 0 0-7-7l-2 2M14 10a5 5 0 0 0-7 0l-4 4a5 5 0 0 0 7 7l2-2" />
    </svg>
    <span role="status">{state === "Скопировать ссылку" ? "" : state}</span>
  </button>;
}

function TechArt({ kind, cover }: {kind?: string; cover?: string | null}) {
  if (!kind || kind === "Голос") return <TopicArt name="Техническая помощь" cover={cover} />;
  return <i className="mk-scene" data-scene={kind} aria-hidden="true" />;
}

function splitSections(body: string) {
  const parts = body.split(/^\*\*([^*\n]+)\*\*\s*$/gmu);
  const sections = [];
  for (let i=1; i < parts.length; i+=2) sections.push({ name: parts[i], body: parts[i+1].trim() });
  return { intro: parts[0].trim(), sections };
}

function Checklist({ body }: {body: string}) {
  const steps = body.split("\n").map(line => line.trim()).filter(Boolean);
  const [done, setDone] = React.useState<number[]>([]);
  if (!steps.length || steps.some(x => !x.startsWith("• ") && !knowledgeLink.test(x) || x.startsWith("• ") && x.includes("](https://"))) return <KnowledgeText text={body} />;
  const total = steps.filter(x => x.startsWith("• ")).length;
  return <div className="mk-steps">
    {total > 0 && <div className="mk-progress">Проверь по шагам
      <span role="status">{done.length === total ? "Все шаги отмечены" : "Готово " + done.length + " из " + total}</span>
    </div>}
    {steps.map((line,i) => {
    if (knowledgeLink.test(line)) return <KnowledgeText key={i} text={line} />;
    const ticked = done.includes(i);
    return <label key={i} className="mk-step">
      <input type="checkbox" checked={ticked} onChange={() => setDone(old => old.includes(i) ? old.filter(x => x !== i) : [...old,i])} />
      <span className="mk-number" aria-hidden="true">{ticked ? "✓" : i+1}</span>
      <span>{knowledgeInline(line.slice(2))}</span>
    </label>;
  })}</div>;
}

function Chapters({ card, video, query, related }: {
  card: MemberKnowledgeCard; video: boolean; query: string; related: string[];
}) {
  const {intro, sections} = splitSections(card.description);
  const shared = sections.filter(s => /^(Важно|Если не помогло)$/u.test(s.name));
  const options = sections.filter(s => !shared.includes(s));
  const phrase = knowledgeSearch(query);
  const words = phrase.split(" ").filter(w => w.length>2);
  const match = options.find(s => words.length > 0 && words.every(w => knowledgeSearch(s.name + " " + s.body).includes(w)));
  const [selected, setSelected] = React.useState("");
  const pick = options.find(s => s.name === selected) ?? match ?? options[0];
  const ticket = !video && <a className="mk-ticket" href="/dashboard/support"><TopicIcon name="Техническая помощь" />Написать в поддержку <Icon name="arrow" width={15} height={15} /></a>;
  if (options.length < 2) return <>
    <KnowledgeText text={card.description} />
    {related.length > 0 && <KnowledgeText text={related.join("\n")} />}{ticket}
  </>;
  return <div className="mk-chapters" data-video={video}>
    {intro && <KnowledgeText text={intro} />}
    <div className="mk-tabs" role="group" aria-label={video ? "Тема видео" : "Что случилось?"}>
      {options.map(s => <button key={s.name} type="button" aria-pressed={pick === s} onClick={() => setSelected(s.name)}>
        {s.name}
        {video && <span>{s.body.split("\n").filter(l => knowledgeLink.test(l.replace(/^• /u,""))).length}</span>}
      </button>)}
    </div>
    <div key={pick.name} className="mk-solution">
      {video ? <KnowledgeText text={pick.body} /> : <>
        <Checklist body={pick.body} />
        {related.length > 0 && pick === options[0] && <KnowledgeText text={related.join("\n")} />}
      </>}
    </div>
    {shared.map(s => <div key={s.name} className="mk-note"><strong>{s.name}</strong><KnowledgeText text={s.body} /></div>)}
    {ticket}
  </div>;
}

function Loadouts({ channel, current, open }: {
  channel: MemberKnowledgeChannel; current: string; open: (id:string) => void;
}) {
  const layouts = channel.cards.filter(c => c.image_url && knowledgeImage.test(c.image_url) && /^\d+ кг/u.test(c.title))
    .sort((a,b) => parseInt(a.title,10)-parseInt(b.title,10));
  if (!layouts.length) return null;
  return <nav className="mk-weights" aria-label="Раскладки по весу">
    {["MCL и VZZ","Капт"].map(group => {
      const cards = layouts.filter(c => knowledgeSearch(c.title).includes(knowledgeSearch(group)));
      return cards.length ? <div key={group}><strong>{group}</strong>{cards.map(c =>
        <button type="button" key={c.id} aria-label={group+" · "+parseInt(c.title,10)+" кг"}
          aria-current={current === c.id ? "page" : undefined} onClick={() => open(c.id)}>
          {parseInt(c.title,10)} кг
        </button>)}</div> : null;
    })}
  </nav>;
}

export function MemberKnowledgePage() {
  const catalog = useResource<{ channels: MemberKnowledgeChannel[] }>("/api/me/knowledge", knowledgeRequest);
  const [params, setParams] = useSearchParams();
  const [query, setQuery] = React.useState("");
  const [filterId, setFilterId] = React.useState("");
  const inputRef = React.useRef<HTMLInputElement>(null);
  const typing = React.useRef(false);
  const selected = React.useRef<HTMLButtonElement>(null);
  const back = React.useRef<HTMLButtonElement>(null);
  const [lastRead, setLastRead] = React.useState("");
  const list = React.useRef<HTMLElement>(null);
  const requested = params.get("card");
  const channels = catalog.data?.channels.filter(channel => channel.cards.length) ?? [];
  const hasHome = channels.length >= 8;
  const currentTopic = channels.find(c => c.channel_id === params.get("topic"));
  const section = hasHome ? currentTopic?.channel_id ?? "" : filterId;
  const home = hasHome && !section && params.get("topic") !== "all" && !query && !requested;
  React.useLayoutEffect(() => {
    if (typing.current) inputRef.current?.focus({ preventScroll: true });
    typing.current = false;
  }, [home, query]);
  const tech = channels.find(isTech);
  const cover = tech?.cards.find(c => c.image_url && knowledgeImage.test(c.image_url))?.image_url;
  const results = findArticles(channels, section, query);
  const index = requested ? results.findIndex(({ card }) => card.id === requested)
    : Math.max(0, results.findIndex(({ card }) => card.id === lastRead));
  const active = results[index];
  const related = active?.channel === tech && tech && active.symptom
    ? channels.filter(c => c.name === "Видеоуроки").flatMap(c => c.cards).flatMap(c => c.description.split("\n"))
      .map(s => s.replace(/^•\s*/u, "").trim()).filter(s => knowledgeLink.test(s) &&
        ((active.symptom?.[3] === "Старт" && s.startsWith("[Чёрный экран при Alt + Tab]")) ||
         (active.symptom?.[3] === "Сеть" && s.startsWith("[Быстрое подключение к Majestic]"))))
    : [];

  React.useEffect(() => {
    if (requested) {
      setLastRead(requested);
      selected.current?.scrollIntoView?.({ block: "nearest" });
      if (back.current?.offsetWidth) back.current.focus({ preventScroll: true });
    } else if (lastRead && selected.current && !back.current?.offsetWidth) {
      selected.current.focus({ preventScroll: true });
      selected.current.scrollIntoView?.({ block: "nearest" });
    }
  }, [requested, catalog.data, lastRead]);

  function filter(id: string, text: string) {
    setFilterId(id);
    setQuery(text);
    setLastRead("");
    if (list.current) list.current.scrollTop = 0;
    if (hasHome) {
      const next = new URLSearchParams(params);
      next.delete("card");
      if (id) next.set("topic", id);
      else next.delete("topic");
      if (requested || (params.get("topic") ?? "") !== id) setParams(next, { replace: Boolean(requested || params.get("topic")) });
    } else selectCard();
  }

  function selectCard(id?: string) {
    if (!id && !requested) return;
    const next = new URLSearchParams(params);
    if (id) next.set("card", id);
    else {
      next.delete("card");
      if (hasHome && !query && !section) next.set("topic", "all");
    }
    setParams(next, { replace: Boolean(requested) });
  }

  if (catalog.error) return <ErrorState message={catalog.error} onRetry={() => void catalog.reload()} />;
  if (!catalog.data) return <LoadingState label="Загружаем статьи" />;
  if (!channels.length) return <div className="state" role="status"><strong>Пока нет статей</strong></div>;

  const search = <div className="mk-search">
      <Icon name="search" width={20} height={20} />
      <input ref={inputRef} type="search" aria-label="Поиск по разделам и статьям" placeholder={home ? "Найти статью или проблему" : "Поиск по базе"}
        value={query} onChange={event => { typing.current = true; filter("", event.currentTarget.value); }} />
    </div>;
  function chooseTopic(id: string, article?: string) {
    const channel = channels.find(c => c.channel_id === id);
    if (channel && (article || channel.cards.length === 1)) {
      const next = new URLSearchParams(params);
      next.set("card", article ?? channel.cards[0].id);
      next.set("topic", id);
      setQuery("");
      setParams(next, {replace: Boolean(requested || params.get("topic"))});
    } else filter(id, "");
  }
  if (home) return <LibraryHome channels={channels} search={search} cover={cover} choose={chooseTopic} />;
  const single = Boolean(hasHome && currentTopic?.cards.length === 1 && active && !query);
  return <div className="mk" data-open={Boolean(requested) || single} data-library={hasHome} data-single={single}>
    <h1 className="sr-only">База знаний</h1>
    {hasHome ? <header className="mk-bar">
      <button className="mk-return" type="button" aria-label="База знаний" onClick={() => filter("", "")}><Icon name="arrow" width={19} height={19} />Все темы</button>
      <select className="mk-switch" aria-label="Сменить раздел" value={section || "all"} onChange={event => chooseTopic(event.currentTarget.value)}>
        <option value="all">Все статьи</option>
        {channels.map(c => <option key={c.channel_id} value={c.channel_id}>{c.name}</option>)}
      </select>
      {search}
    </header> : <div className="mk-top">
    {search}
    {tech && <button className="mk-tech" type="button" aria-label={tech.name} aria-pressed={section === tech.channel_id}
      onClick={() => filter(section === tech.channel_id ? "" : tech.channel_id, "")}>
      {cover && <img alt="" src={cover} decoding="async" onError={e => { e.currentTarget.hidden = true; }} />}
      <span>{tech.name}<small>Запуск, сеть, звук и аккаунт</small></span>
      <Icon name={section === tech.channel_id ? "close" : "arrow"} width={19} height={19} />
    </button>}
    <div className="mk-tags" role="group" aria-label="Разделы">
      <button type="button" aria-pressed={!section} onClick={() => filter("", query)}>Все</button>
      {channels.filter(c => c !== tech).map(({ channel_id, name }) => <button key={channel_id} type="button" aria-pressed={section === channel_id}
        onClick={() => filter(section === channel_id ? "" : channel_id, query)}>
        {name}
      </button>)}
    </div>
    <select aria-label="Раздел" className="mk-picker" value={section} onChange={e => filter(e.target.value, query)}>
      <option value="">Все разделы</option>
      {channels.map(c => <option key={c.channel_id} value={c.channel_id}>{c.name}</option>)}
    </select>
    </div>}
    {results.length ? !single && <nav className="mk-list" aria-label="Статьи" ref={list}>
      {results.map(({ card, channel, line, symptom }, i) => <button key={card.id} type="button" aria-label={card.title}
        ref={index === i ? selected : undefined} aria-current={index === i ? "page" : undefined}
        onClick={() => selectCard(card.id)}>
        {hasHome && symptom ? <span className="mk-thumb"><TechArt kind={symptom[3]} cover={cover} /></span>
          : <span className="mk-badge" data-icon={directory[channel.name]?.[0]}><TopicIcon name={symptom?.[3] ?? channel.name} /></span>}
        <span>{!symptom && !section && <small>{channel.name}</small>}{card.title}
          {(line || symptom) && <span className="mk-snippet">{line || symptom?.[2]}</span>}</span>
        {channel !== tech && card.image_url && knowledgeImage.test(card.image_url)
          ? <img src={card.image_url} alt="" decoding="async" loading="lazy" onError={event => { event.currentTarget.hidden = true; }} />
          : <Icon name="arrow" width={17} height={17} />}
      </button>)}
    </nav> : <div role="status" className="mk-empty">
      <strong>Ничего не найдено</strong>
      <button type="button" onClick={() => filter("", "")}>Сбросить фильтры</button>
    </div>}
    {active ? <article className="mk-reader" aria-labelledby="mk-title">
      <div className="mk-topart" key={"art-" + active.card.id}>
        {hasHome && (active.channel === tech ? <TechArt kind={active.symptom?.[3]} cover={cover} /> : <TopicArt name={active.channel.name} />)}
        <div className="mk-tools">
        <button className="mk-back" ref={back} type="button" onClick={() => single ? filter("", "") : selectCard()}>
          <Icon name="arrow" width={18} height={18} />{single ? "Все темы" : "К списку"}
        </button>
        {!currentTopic && <span className="mk-channel"><TopicIcon name={active.channel.name} />{active.channel.name}</span>}
        {hasHome && <CopyArticle key={active.card.id} id={active.card.id} />}
        {!single && <><span className="mk-position" aria-live="polite">{index + 1} / {results.length}</span>
        <button type="button" aria-label="Предыдущая статья" disabled={index === 0} onClick={() => selectCard(results[index - 1].card.id)}>
          <Icon name="arrow" width={18} height={18} />
        </button>
        <button type="button" aria-label="Следующая статья" disabled={index === results.length - 1} onClick={() => selectCard(results[index + 1].card.id)}>
          <Icon name="arrow" width={18} height={18} />
        </button></>}
        </div>
        <h2 id="mk-title">{active.card.title}</h2>
      </div>
      <div className="mk-body" key={active.card.id} tabIndex={0} data-tech={active.channel === tech}>
        {hasHome && active.channel.name === "Сборки инвентаря" &&
          <Loadouts channel={active.channel} current={active.card.id} open={id => query ? chooseTopic(active.channel.channel_id,id) : selectCard(id)} />}
        {active.channel === tech || (hasHome && active.channel.name === "Видеоуроки")
          ? <Chapters key={query} card={active.card} video={active.channel !== tech} query={query} related={related} />
          : <KnowledgeText text={active.card.description} />}
        {active.card.image_url && knowledgeImage.test(active.card.image_url) && active.card.image_url !== cover
          ? <KnowledgeImage src={active.card.image_url} title={active.card.title} /> : null}
      </div>
    </article> : requested && <div className="mk-empty" role="status">
      <strong>Статья недоступна</strong>
      <button type="button" onClick={() => selectCard()}>К списку</button>
    </div>}
  </div>;
}

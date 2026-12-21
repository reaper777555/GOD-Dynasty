import { useEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import "./local-library.css";

type Section = "guides" | "animations" | "capture-map";
type Entry = { id: string; title: string; read: () => Promise<string>; url?: string };
type Sources = Record<string, () => Promise<string>>;

// Only passive formats are accepted. Markdown is displayed as plain text.
const guides = import.meta.glob<string>("../local-content/guides/*.{md,txt}", { query: "?raw", import: "default" });
const clips = import.meta.glob<string>("../local-content/animations/*.{mp4,webm}", { query: "?url", import: "default" });
const maps = import.meta.glob<string>("../local-content/maps/*.{png,jpg,jpeg,webp}", { query: "?url", import: "default" });

const sections = {
  guides: { label: "Гайды", source: guides, accept: ".txt,.md", limit: 1,
    description: "Открывай заметки и инструкции. Текст отображается без выполнения разметки." },
  animations: { label: "Анимации", source: clips, accept: ".mp4,.webm", limit: 256,
    description: "Выбери запись, чтобы посмотреть её в проигрывателе браузера." },
  "capture-map": { label: "Карта", source: maps, accept: ".png,.jpg,.jpeg,.webp", limit: 16,
    description: "Открой изображение карты и увеличь нужный участок." },
};

function titleOf(name: string) {
  return name.split("/").pop()!.replace(/\.[^.]+$/, "").replaceAll("_", " ");
}

function entries(source: Sources): Entry[] {
  return Object.entries(source).map(([id, read]) => ({ id, title: titleOf(id), read }))
    .sort((a, b) => a.title.localeCompare(b.title, "ru", { numeric: true }));
}

function readText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = reject;
    reader.readAsText(file, "utf-8");
  });
}

function Viewer({ item, section }: { item: Entry; section: Section }) {
  const [content, setContent] = useState<string>();
  const [error, setError] = useState(false);
  const [zoom, setZoom] = useState(1);
  useEffect(() => {
    let active = true;
    item.read().then(value => {
      if (active) setContent(value);
    }).catch(() => { if (active) setError(true); });
    return () => { active = false; };
  }, [item]);
  if (error) return <p role="alert">Файл не открылся. Проверь его формат и попробуй другой файл.</p>;
  if (content === undefined) return <p role="status">Открываем файл…</p>;
  if (section === "guides") return <article className="library-text">{content || "В файле нет текста."}</article>;
  if (section === "animations") return (
    <video src={content} controls playsInline preload="metadata" aria-label={item.title} onError={() => setError(true)} />
  );
  return <>
    <div className="library-zoom" role="group" aria-label="Масштаб карты">
      <button type="button" onClick={() => setZoom(value => value - 0.5)} disabled={zoom === 1} aria-label="Уменьшить">−</button>
      <output>{zoom * 100}%</output>
      <button type="button" onClick={() => setZoom(value => value + 0.5)} disabled={zoom === 4} aria-label="Увеличить">+</button>
      <button type="button" onClick={() => setZoom(1)} disabled={zoom === 1}>Сбросить</button>
    </div>
    <div className="library-map" tabIndex={0} role="region" aria-label="Просмотр карты">
      <img src={content} alt={item.title} className={"library-scale-" + zoom * 100} onError={() => setError(true)} />
    </div>
  </>;
}

function SectionLibrary({ section }: { section: Section }) {
  const config = sections[section];
  const [builtIn] = useState(() => entries(config.source));
  const [local, setLocal] = useState<Entry[]>([]);
  const [chosen, setChosen] = useState<string>();
  const [query, setQuery] = useState("");
  const [notice, setNotice] = useState("");
  const urls = useRef(new Set<string>());
  const available = [...builtIn, ...local];
  const visible = available.filter(item => item.title.toLowerCase().includes(query.trim().toLowerCase()));
  const current = visible.find(item => item.id === chosen) ?? visible[0];

  useEffect(() => {
    const pending = urls.current;
    return () => { for (const url of pending) URL.revokeObjectURL(url); };
  }, []);

  function add(files: FileList) {
    const added: Entry[] = [];
    for (const file of Array.from(files)) {
      const ext = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
      if (file.size === 0 || file.size > config.limit * 1024 ** 2 || !config.accept.split(",").includes(ext)) continue;
      if (local.length + added.length >= 24) break;
      const url = section === "guides" ? undefined : URL.createObjectURL(file);
      if (url) urls.current.add(url);
      added.push({ id: crypto.randomUUID(), title: titleOf(file.name), url,
        read: () => url ? Promise.resolve(url) : readText(file) });
    }
    setNotice(added.length === files.length ? "" : "Часть файлов не открыта. Проверь формат, размер и ограничение в 24 файла.");
    if (!added.length) return;
    setLocal(previous => [...previous, ...added]);
    setQuery("");
    setChosen(added[0].id);
  }

  function clear() {
    for (const url of urls.current) URL.revokeObjectURL(url);
    urls.current.clear();
    setLocal([]);
    setChosen(undefined);
    setQuery("");
    setNotice("");
  }

  return <section className="local-library" aria-labelledby="library-title">
    <Link reloadDocument to="/" className="library-back">← Главная</Link>
    <h1 id="library-title">{config.label}</h1>
    <p>{config.description}</p>
    <div className="library-panel">
      <aside>
        <label className="library-add">
          <span>Открыть свои файлы</span>
          <input type="file" multiple accept={config.accept} onChange={event => {
            if (event.currentTarget.files?.length) add(event.currentTarget.files);
            event.currentTarget.value = "";
          }} />
        </label>
        <small>{config.accept.replaceAll(".", "").replaceAll(",", ", ").toUpperCase()} · до {config.limit} МБ на файл</small>
        <small>Файлы остаются в этой вкладке. После выхода из раздела выбор сбросится.</small>
        {notice && <p role="alert">{notice}</p>}
        {local.length > 0 && <button className="library-reset" type="button" onClick={clear}>Закрыть свои файлы</button>}
        {available.length > 0 && <>
          <input type="search" aria-label="Найти по названию" placeholder="Поиск по названию" value={query}
            onChange={event => setQuery(event.target.value)} />
          <ul>{visible.map(item => <li key={item.id}>
            <button type="button" aria-pressed={item === current} onClick={() => setChosen(item.id)}>{item.title}</button>
          </li>)}</ul>
        </>}
      </aside>
      <div className="library-view">
        {current ? <>
          <h2>{current.title}</h2>
          <Viewer key={current.id} item={current} section={section} />
        </> : <div className="library-empty" role="status">
          <h2>{available.length ? "Совпадений нет" : "Материалов пока нет"}</h2>
          <p>{available.length ? "Попробуй другое название." : "Можно открыть свой файл с устройства. Используй материалы, на которые у тебя есть права."}</p>
        </div>}
      </div>
    </div>
  </section>;
}

export function LocalLibrary() {
  const path = useLocation().pathname.replace(/\.html$|\/$/g, "");
  const section = path === "/guides" ? "guides" : path === "/animations" ? "animations" : "capture-map";
  return <SectionLibrary key={section} section={section} />;
}

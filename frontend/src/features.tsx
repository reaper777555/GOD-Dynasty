import { createContext, useContext, useEffect, useState, type ReactNode } from "react";

export type Features = { discord: boolean; servers: boolean; market: boolean; unavailable?: boolean };
const disconnected: Features = { discord: false, servers: false, market: false, unavailable: true };
export const FeaturesContext = createContext<Features | null>(null);
export const useFeatures = () => useContext(FeaturesContext) ?? disconnected;

async function readFeatures(): Promise<Features> {
  try {
    const response = await fetch("/api/public/features", {
      credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(6000),
    });
    if (!response.ok) return disconnected;
    const value = await response.json();
    if (value?.ok !== true) return disconnected;
    return { discord: value.discord === true, servers: value.servers === true, market: value.market === true };
  } catch {
    return disconnected;
  }
}

let pending: Promise<Features> | undefined;
export function FeaturesProvider({ children }: { children: ReactNode }) {
  const [features, setFeatures] = useState<Features>();
  useEffect(() => {
    let active = true;
    pending ??= readFeatures();
    pending.then(next => {
      if (!active) return;
      // The standalone navigation script is shared across all entry points.
      document.documentElement.dataset.services = ["discord", "servers", "market"]
        .filter(key => next[key as keyof Features]).join(" ");
      document.dispatchEvent(new Event("god:services"));
      setFeatures(next);
    });
    return () => { active = false; };
  }, []);
  return features ? <FeaturesContext.Provider value={features}>{children}</FeaturesContext.Provider>
    : <p className="services-pending" role="status">Открываем сайт…</p>;
}

const services = {
  join: { name: "Вступление в GOD Dynasty", message: "Приём заявок пока закрыт. Вход через Discord на этом сайте не подключён." },
  account: { name: "Кабинет участника", message: "Вход через Discord на этом сайте пока не подключён." },
  market: { name: "Маркетплейс", message: "Источник цен пока не подключён. Каталог и поиск по рынку появятся после подключения." },
};

export function Disconnected({ service }: { service: keyof typeof services }) {
  const { unavailable } = useFeatures();
  const content = services[service];
  return <section className="service-info" aria-labelledby="service-title">
    <img src="/community.svg" width="104" height="104" alt="" />
    <div>
      <h1 id="service-title">{content.name}</h1>
      <p>{unavailable ? "Сейчас не удалось проверить доступность раздела. Локальные инструменты по-прежнему работают." : content.message}</p>
      <nav aria-label="Доступные разделы">
        <a href="/">На главную</a><a href="/guides">Открыть гайды</a>
      </nav>
    </div>
  </section>;
}

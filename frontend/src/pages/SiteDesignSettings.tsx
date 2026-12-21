import { useRef, useState, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { useAuth } from "../auth";
import { Icon } from "../components/icons";
import { Button, ErrorState, LoadingState, Notice, StatusMark } from "../components/ui";
import { useResource } from "../hooks";
import { getErrorMessage } from "../lib";
import {
  designAccents, designSeasons, normalizeSiteDesign, overviewSections, siteBrandAssets, useSiteDesign, winterArtwork,
  type OverviewSection, type PublishedDesign, type SiteDesign,
} from "../siteDesign";
import "./site-design-settings.css";

const apiPath = "/api/staff/site-design";

export function SiteDesignSettings() {
  const { me } = useAuth();
  const resource = useResource<PublishedDesign>(me?.permissions.site_design_admin ? apiPath : null);
  if (!me?.permissions.site_design_admin) return null;
  return <section className="staff-settings-section site-design-settings" aria-labelledby="site-design-title">
    <div className="staff-settings-heading"><h2 id="site-design-title">Оформление сайта</h2></div>
    {resource.error && !resource.data ? <ErrorState message={resource.error} onRetry={resource.reload} />
      : !resource.data ? <LoadingState label="Загружаем оформление" />
        : <DesignEditor source={resource.data} reload={resource.reload} />}
  </section>;
}

function DesignEditor({ source, reload }: { source: PublishedDesign; reload: () => Promise<void> }) {
  const { refresh } = useAuth();
  const { applyPublished } = useSiteDesign();
  const [saved, setSaved] = useState<PublishedDesign | null>(null);
  const [draft, setDraft] = useState<PublishedDesign | null>(null);
  const [confirmRevert, setConfirmRevert] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const lastRequest = useRef<{ signature: string; key: string } | null>(null);
  const activeRequest = useRef(false);
  const published = saved && saved.revision > source.revision ? saved : source;
  const applied = normalizeSiteDesign(published.design);
  const design = draft?.design ?? applied;
  const dirty = JSON.stringify(design) !== JSON.stringify(applied);
  const stale = Boolean(draft && draft.revision !== published.revision);

  function change<K extends keyof SiteDesign>(field: K, value: SiteDesign[K]) {
    setDraft({ revision: draft?.revision ?? published.revision, design: { ...design, [field]: value } });
    setMessage("");
    setError(null);
    setConfirmRevert(false);
  }

  function move(index: number, direction: -1 | 1) {
    const order = [...design.dashboard_order];
    const target = index + direction;
    if (target < 0 || target >= order.length) return;
    [order[index], order[target]] = [order[target], order[index]];
    change("dashboard_order", order);
  }

  async function write(action: "publish" | "revert") {
    if (activeRequest.current || stale || (action === "publish" && !dirty)) return;
    const body = JSON.stringify(action === "publish" ? { design, revision: published.revision } : { revision: published.revision });
    const signature = action + body;
    if (lastRequest.current?.signature !== signature) lastRequest.current = { signature, key: crypto.randomUUID() };
    activeRequest.current = true;
    setPending(true);
    setError(null);
    setMessage("");
    try {
      const result = await apiRequest<PublishedDesign>(action === "publish" ? apiPath : apiPath + "/revert", {
        method: action === "publish" ? "PUT" : "POST", body, headers: { "Idempotency-Key": lastRequest.current.key },
      });
      setSaved({ ...result, can_revert: result.can_revert ?? true });
      applyPublished(result);
      lastRequest.current = null;
      setDraft(null);
      setConfirmRevert(false);
      setMessage(action === "publish" ? "Оформление опубликовано." : "Предыдущее оформление восстановлено.");
      void reload();
    } catch (failure) {
      setError(getErrorMessage(failure));
      if (failure instanceof ApiError && failure.status === 409) await reload();
      else if (failure instanceof ApiError && (failure.status === 401 || failure.status === 403)) void refresh();
    } finally {
      activeRequest.current = false;
      setPending(false);
    }
  }

  function publish(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void write("publish");
  }

  return <div className="site-design-settings__grid">
    <form className="site-design-form" onSubmit={publish}>
      <fieldset disabled={pending} className="site-design-accents">
        <legend>Акцент</legend>
        <div>
          {Object.entries(designAccents).map(([value, label]) => <label key={value} data-god-accent={value}>
            <input type="radio" name="site-accent" value={value} checked={design.accent === value}
              onChange={() => change("accent", value as SiteDesign["accent"])} />
            <i aria-hidden="true" />{label}
          </label>)}
        </div>
      </fieldset>
      <label className="site-design-field">Сезон
        <select value={design.seasonal} disabled={pending}
          onChange={event => change("seasonal", event.currentTarget.value as SiteDesign["seasonal"])}>
          {Object.entries(designSeasons).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
      <label className="site-design-checkbox">
        <input type="checkbox" checked={design.onboarding_hint} disabled={pending} onChange={event => change("onboarding_hint", event.currentTarget.checked)} />
        Подсказка для кандидата на странице вступления
      </label>
      <fieldset className="site-design-order" disabled={pending}>
        <legend>Порядок в кабинете участника</legend>
        <ol>{design.dashboard_order.map((section, index) => <OrderItem key={section} section={section} index={index}
          total={design.dashboard_order.length} move={move} />)}</ol>
      </fieldset>
      {stale ? <Notice tone="warning">
        <strong>Оформление обновили в другой вкладке.</strong>
        <div className="site-design-actions">
          <Button type="button" variant="secondary" onClick={() => { setDraft(null); setError(null); }}>Показать опубликованное</Button>
          <Button type="button" variant="quiet" onClick={() => {
            setDraft({ design, revision: published.revision });
            setError(null);
          }}>Оставить мой вариант</Button>
        </div>
      </Notice> : null}
      {error && !stale ? <Notice tone="error">{error}</Notice> : null}
      {message ? <Notice tone="success">{message}</Notice> : null}
      <div className="site-design-actions">
        <Button type="submit" disabled={pending || stale || !dirty}>{pending ? "Сохраняем…" : "Опубликовать"}</Button>
        {dirty ? <Button type="button" variant="secondary" disabled={pending} onClick={() => {
          setDraft(null); setError(null); setMessage("");
        }}>Сбросить черновик</Button> : null}
        {published.can_revert && !dirty && !confirmRevert ? <Button type="button" variant="quiet" disabled={pending || stale}
          onClick={() => setConfirmRevert(true)}>Вернуть предыдущую версию</Button> : null}
      </div>
      {confirmRevert ? <div className="site-design-confirm">
        <p>На сайте снова появятся настройки, действовавшие до последней публикации.</p>
        <div className="site-design-actions">
          <Button type="button" variant="secondary" disabled={pending || stale} onClick={() => void write("revert")}>Вернуть оформление</Button>
          <Button type="button" variant="quiet" disabled={pending} onClick={() => setConfirmRevert(false)}>Отмена</Button>
        </div>
      </div> : null}
    </form>
    <DesignPreview design={design} dirty={dirty} />
  </div>;
}

function OrderItem({ section, index, total, move }: {
  section: OverviewSection; index: number; total: number; move: (index: number, direction: -1 | 1) => void;
}) {
  const label = overviewSections[section];
  return <li>
    <span>{label}</span>
    <button type="button" className="icon-button site-design-order__up" aria-label={"Поднять «" + label + "»"}
      disabled={index === 0} onClick={() => move(index, -1)}><Icon name="arrow" width="16" height="16" /></button>
    <button type="button" className="icon-button site-design-order__down" aria-label={"Опустить «" + label + "»"}
      disabled={index === total - 1} onClick={() => move(index, 1)}><Icon name="arrow" width="16" height="16" /></button>
  </li>;
}

function DesignPreview({ design, dirty }: { design: SiteDesign; dirty: boolean }) {
  return <section className="site-design-preview" data-god-accent={design.accent} aria-labelledby="site-design-preview-title">
    <header>
      <h3 id="site-design-preview-title">Предпросмотр</h3>
      {dirty ? <StatusMark label="Черновик" tone="warning" /> : <StatusMark label="Опубликовано" tone="success" />}
    </header>
    <div className="site-design-preview__hero">
      <img src={winterArtwork(design.seasonal, Date.now()) ? siteBrandAssets.winter : siteBrandAssets.mark} width="72" height="72" alt="" />
      <div>
        <strong>Семья GOD</strong>
        <span className="site-design-preview__action">Открыть кабинет</span>
      </div>
    </div>
    {design.onboarding_hint ? <p className="site-design-preview__hint">Если закрытый канал ещё не появился, проверь статус в канале заявок.</p> : null}
    <div className="site-design-preview__order">
      <h4>Кабинет участника</h4>
      <ol>{design.dashboard_order.map(section => <li key={section}>{overviewSections[section]}</li>)}</ol>
    </div>
  </section>;
}

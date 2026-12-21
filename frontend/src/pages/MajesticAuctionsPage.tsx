import { useEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import { createPortal } from "react-dom";
import { useAuth } from "../auth";
import { Icon } from "../components/icons";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle } from "../components/ui";
import { useResource } from "../hooks";
import "./majestic-auctions.css";

const officialPage = "https://id.majestic-rp.ru/RU15/auctions";
const endpoint = "/api/me/majestic-auctions";
const auctionPolling = { pollIntervalMs: 15_000, connectedPollIntervalMs: 60_000 };
const categoryLabels = { vehicle: "Транспорт", realEstate: "Недвижимость", business: "Бизнес", atm: "Банкоматы" } as const;
const categories = Object.keys(categoryLabels) as Array<keyof typeof categoryLabels>;
const pageSize = 12;
// Keep this fallback aligned with SNAPSHOT_STALE_AFTER in majestic_family.py.
const auctionSnapshotMaxAgeMs = 3 * 60_000;
const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const moscowDate = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "short", timeStyle: "short", timeZone: "Europe/Moscow",
});

type Category = keyof typeof categoryLabels;
type SnapshotStatus = "ready" | "stale" | "unavailable" | "awaiting_capture";
type Sort = "ending" | "higher" | "lower";
interface Bid {
  time: string;
  amount_minor_units: number | null;
  participant: string | null;
  kind: "bid" | "extended" | "end";
}
interface Detail {
  observed_at: string;
  fields: Array<{ label: string; value: string }>;
  bids: Bid[];
  bids_status: "ready" | "unavailable";
}
interface Lot {
  id: string;
  title: string;
  type: Category;
  class_name: string | null;
  price_minor_units: number;
  image_url: string | null;
  expires_in_seconds: number | null;
  detail?: Detail;
}
interface AuctionSnapshot {
  status: SnapshotStatus;
  observed_at: string | null;
  complete: boolean;
  lots: Lot[];
}
interface AuctionDetail {
  status: SnapshotStatus;
  observed_at: string | null;
  lot: Lot | null;
}

function isAuctionSnapshotStale(status: SnapshotStatus | undefined, observedAt: string | null, now: number) {
  return status === "stale" || (observedAt !== null && now - Date.parse(observedAt) > auctionSnapshotMaxAgeMs);
}

function formatPrice(minor: number) {
  return `$${number.format(minor / 100)}`;
}

function formatDate(value: string) {
  return `${moscowDate.format(new Date(value))} МСК`;
}

function formatRemaining(seconds: number) {
  const days = Math.floor(seconds / 86_400);
  const hours = Math.floor(seconds % 86_400 / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  if (days) return `${days} д ${hours} ч`;
  if (hours) return `${hours} ч ${minutes} мин`;
  if (minutes) return `${minutes} мин`;
  return `${seconds} сек`;
}

function LotCountdown({ seconds, observedAt, now }: { seconds: number | null; observedAt: string | null; now: number }) {
  if (seconds === null || observedAt === null) return null;
  const elapsed = Math.max(0, Math.floor((now - Date.parse(observedAt)) / 1_000));
  if (!Number.isFinite(elapsed)) return null;
  const remaining = seconds - elapsed;
  return <small className="god-auction-muted god-auction-countdown" title={remaining > 0 ? undefined : "Ожидаем подтверждения от Majestic ID"}>
    {remaining > 0 ? `≈ ${formatRemaining(remaining)}` : "Ждём статус"}
  </small>;
}

function LotImage({ lot }: { lot: Lot }) {
  const [failed, setFailed] = useState(false);
  return <div className="god-auction-photo" data-category={lot.type}>
    {lot.image_url && !failed ? <img src={lot.image_url} alt="" loading="lazy" decoding="async"
      referrerPolicy="no-referrer" onError={() => setFailed(true)} /> : <Icon name={lot.type === "vehicle" ? "orders" : "home"} />}
  </div>;
}

function LotCard({ lot, observedAt, now, onOpen }: {
  lot: Lot; observedAt: string; now: number; onOpen: (event: MouseEvent<HTMLButtonElement>) => void;
}) {
  return <li className="god-auction-card">
    <button type="button" className="god-auction-card__button" aria-haspopup="dialog" onClick={onOpen}>
      <LotImage key={lot.image_url} lot={lot} />
      <div className="god-auction-card__body">
        <small className="god-auction-muted">{categoryLabels[lot.type]}{lot.class_name ? ` · ${lot.class_name}` : ""}</small>
        <strong className="god-auction-card__title">{lot.title}</strong>
        <div className="god-auction-card__price">
          <span><small className="god-auction-muted">Текущая ставка</small><strong>{formatPrice(lot.price_minor_units)}</strong></span>
          <LotCountdown seconds={lot.expires_in_seconds} observedAt={observedAt} now={now} />
        </div>
      </div>
    </button>
  </li>;
}

function BidHistory({ detail }: { detail: Detail }) {
  return <section className="god-auction-bids">
    <h3>Последние ставки</h3>
    {detail.bids_status === "unavailable" ? <p className="god-auction-muted">История пока не загрузилась.</p>
      : !detail.bids.length ? <p className="god-auction-muted">Ставок пока нет.</p> : <ol>
        {detail.bids.map((bid, index) => <li key={`${bid.time}:${index}`}>
          <div>
            <strong>{bid.kind === "bid" ? bid.participant ?? "Игрок"
              : bid.kind === "extended" ? "Время аукциона продлено" : "Аукцион завершён"}</strong>
            <time dateTime={bid.time} className="god-auction-muted">{formatDate(bid.time)}</time>
          </div>
          {bid.amount_minor_units === null ? null : <strong className="god-auction-bids__price">{formatPrice(bid.amount_minor_units)}</strong>}
        </li>)}
      </ol>}
  </section>;
}

function LotDialog({ summary, summaryStatus, observedAt, now, onClose }: {
  summary: Lot;
  summaryStatus: SnapshotStatus;
  observedAt: string | null;
  now: number;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const details = useResource<AuctionDetail>(`${endpoint}/${encodeURIComponent(summary.id)}`, undefined, auctionPolling);
  const detailLot = details.data?.lot;
  const detailAt = details.data?.observed_at ?? null;
  const useDetailLot = detailLot && detailAt && (!observedAt || Date.parse(detailAt) >= Date.parse(observedAt));
  const lot = useDetailLot ? detailLot : summary;
  const quoteAt = useDetailLot ? detailAt : observedAt;
  const detail = detailLot?.detail;
  const missing = details.data?.status === "ready" && details.data.lot === null;
  const stale = isAuctionSnapshotStale(useDetailLot ? details.data?.status : summaryStatus, quoteAt, now);
  const historical = missing || stale;

  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (typeof element.showModal === "function") element.showModal();
    else element.open = true;
  }, []);

  return createPortal(<dialog ref={dialog} aria-labelledby="god-auction-dialog-title" className="god-auction-dialog"
    onCancel={(event) => { event.preventDefault(); onClose(); }}
    onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
    <section className="god-auction-dialog__surface">
      <header className="god-auction-dialog__header">
        <div>
          <small className="god-auction-muted">{categoryLabels[lot.type]}{lot.class_name ? ` · ${lot.class_name}` : ""}</small>
          <h2 id="god-auction-dialog-title">{lot.title}</h2>
        </div>
        <button type="button" className="god-auction-dialog__close" aria-label="Закрыть карточку" autoFocus onClick={onClose}>
          <Icon name="close" width="22" height="22" />
        </button>
      </header>
      <div className="god-auction-dialog__body">
        <section className="god-auction-dialog__facts">
          <LotImage key={lot.image_url} lot={lot} />
          <div className="god-auction-dialog__price">
            <span className="god-auction-muted">{historical ? "Последняя известная ставка" : "Текущая ставка"}</span>
            <strong aria-live="polite">{formatPrice(lot.price_minor_units)}</strong>
            {historical ? null : <LotCountdown seconds={lot.expires_in_seconds} observedAt={quoteAt} now={now} />}
          </div>
          {detail ? <dl className="god-auction-field-list">
            {detail.fields.map(({ label, value }) => <div key={label}>
              <dt>{label}</dt><dd>{label === "Начало" || label === "Окончание" ? formatDate(value) : value}</dd>
            </div>)}
          </dl> : null}
        </section>
        <div>
          {details.loading && !details.data ? <LoadingState label="Загружаем информацию о лоте" /> : null}
          {details.error ? <ErrorState message={details.error} onRetry={() => void details.reload()} /> : null}
          {missing ? <Notice tone="warning">Лот исчез из актуальной выгрузки.</Notice> : null}
          {stale ? <Notice tone="warning">Показана последняя сохранённая выгрузка.</Notice> : null}
          {detail ? <>
            <p className="god-auction-muted">Карточка проверена <time dateTime={detail.observed_at}>{formatDate(detail.observed_at)}</time></p>
            <BidHistory detail={detail} />
          </> : !details.loading && !details.error && !missing ? <EmptyState title="Подробности ещё обновляются">
            Стартовая ставка, шаг и история появятся после очередной проверки лота.
          </EmptyState> : null}
          <a className="god-auction-source" href={officialPage} target="_blank" rel="noreferrer">Открыть аукционы Majestic ID</a>
        </div>
      </div>
    </section>
  </dialog>, document.body);
}

function AuctionsWorkspace() {
  const snapshot = useResource<AuctionSnapshot>(endpoint, undefined, auctionPolling);
  const [category, setCategory] = useState<Category | "all">("all");
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState<Sort>("ending");
  const [expanded, setExpanded] = useState(false);
  const [selected, setSelected] = useState<{ lot: Lot; observedAt: string } | null>(null);
  const [now, setNow] = useState(Date.now);
  const trigger = useRef<HTMLButtonElement | null>(null);
  const rows = snapshot.data?.lots;
  const observedAt = snapshot.data?.observed_at ?? null;
  const stale = isAuctionSnapshotStale(snapshot.data?.status, observedAt, now);
  const liveSelection = selected && rows?.find((lot) => lot.id === selected.lot.id);
  const query = search.trim().toLocaleLowerCase("ru-RU");
  const visible = useMemo(() => (rows ?? []).filter((lot) => (category === "all" || lot.type === category)
    && (!query || `${lot.title} ${lot.class_name ?? ""}`.toLocaleLowerCase("ru-RU").includes(query)))
    .sort((left, right) => (sort === "higher" ? right.price_minor_units - left.price_minor_units
      : sort === "lower" ? left.price_minor_units - right.price_minor_units
      : (left.expires_in_seconds ?? Infinity) - (right.expires_in_seconds ?? Infinity)) || left.id.localeCompare(right.id)),
    [rows, category, query, sort]);

  useEffect(() => {
    if (!observedAt) return;
    const update = () => setNow(Date.now());
    update();
    const timer = window.setInterval(update, 1_000);
    return () => window.clearInterval(timer);
  }, [observedAt]);

  function closeLot() {
    setSelected(null);
    requestAnimationFrame(() => trigger.current?.focus({ preventScroll: true }));
  }

  return <section className="god-auctions" aria-label="Аукционы Phoenix">
    <PageTitle title="Аукционы" description="Активные лоты Phoenix · Обновляются автоматически" />
    {snapshot.loading && !snapshot.data ? <LoadingState label="Загружаем аукционы Phoenix" /> : null}
    {snapshot.error ? <ErrorState message={snapshot.error} onRetry={() => void snapshot.reload()} /> : null}
    {snapshot.data?.status === "awaiting_capture" ? <EmptyState title="Ждём первую выгрузку Phoenix">
      Лоты появятся после обновления данных из Majestic ID.
    </EmptyState> : null}
    {snapshot.data?.status === "unavailable" ? <EmptyState title="Аукционы временно недоступны"
      action={<Button type="button" variant="secondary" onClick={() => void snapshot.reload()}>Повторить</Button>}>
      Не удалось подтвердить список лотов Majestic ID.
    </EmptyState> : null}
    {stale ? <Notice tone="warning">Показана последняя сохранённая выгрузка.</Notice> : null}
    {snapshot.data && observedAt ? <>
      <div className="god-auction-toolbar">
        <div className="god-auction-filters" role="group" aria-label="Тип лота">
          <button type="button" aria-pressed={category === "all"}
            onClick={() => { setCategory("all"); setExpanded(false); }}>Все</button>
          {categories.map((value) => <button type="button" key={value} aria-pressed={category === value}
            onClick={() => { setCategory(value); setExpanded(false); }}>{categoryLabels[value]}</button>)}
        </div>
        <div className="god-auction-controls">
          <label className="god-auction-search"><Icon name="search" width="18" height="18" />
            <input type="search" aria-label="Поиск по лотам" placeholder="Модель, объект или номер"
              value={search} onChange={(event) => { setSearch(event.currentTarget.value); setExpanded(false); }} />
          </label>
          <select aria-label="Сортировка лотов" value={sort}
            onChange={(event) => { setSort(event.currentTarget.value as Sort); setExpanded(false); }}>
            <option value="ending">Скоро заканчиваются</option>
            <option value="higher">Сначала дороже</option>
            <option value="lower">Сначала дешевле</option>
          </select>
        </div>
      </div>
      <p className="god-auction-summary god-auction-muted">
        <span>{`Найдено ${visible.length} из ${snapshot.data.lots.length}`}</span>
        <span>Проверено <time dateTime={observedAt}>{formatDate(observedAt)}</time></span>
      </p>
      {!snapshot.data.complete ? <Notice tone="warning">Источник подтвердил часть списка. Следующие лоты добавятся после обновления.</Notice> : null}
      {visible.length ? <ul id="god-auction-lots" className="god-auction-cards" aria-label="Лоты Phoenix">
        {(expanded ? visible : visible.slice(0, pageSize)).map((lot) => <LotCard key={lot.id} lot={lot} observedAt={observedAt} now={now} onOpen={(event) => {
          trigger.current = event.currentTarget;
          setSelected({ lot, observedAt });
        }} />)}
      </ul> : <EmptyState title={snapshot.data.lots.length ? "Лоты не найдены" : "На Phoenix сейчас нет активных лотов"}>
        {snapshot.data.lots.length ? "Попробуй изменить поиск или тип лота." : null}
      </EmptyState>}
      {visible.length > pageSize ? <div className="god-auction-footer">
        <Button type="button" variant="secondary" aria-controls="god-auction-lots" aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}>{expanded ? "Свернуть" : `Показать все ${visible.length}`}</Button>
      </div> : null}
    </> : null}
    <a className="god-auction-source" href={officialPage} target="_blank" rel="noreferrer">Открыть аукционы Majestic ID</a>
    {selected && snapshot.data ? <LotDialog key={selected.lot.id} summary={liveSelection ?? selected.lot} summaryStatus={snapshot.data.status}
      observedAt={liveSelection ? observedAt : selected.observedAt} now={now} onClose={closeLot} /> : null}
  </section>;
}

export function MajesticAuctionsPage() {
  const { me, status } = useAuth();
  if (status === "loading") return <LoadingState label="Проверяем доступ" />;
  return me?.permissions.member ? <AuctionsWorkspace /> : <Notice tone="error">Аукционы доступны участникам семьи GOD.</Notice>;
}

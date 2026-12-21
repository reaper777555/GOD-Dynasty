import { godRankIcon } from "./rankIcons";
import { useVehicleLink } from "./vehicleLink";
import { useState } from "react";
import { Icon } from "../components/icons";
import { ArrowLink, Button, ErrorState, LoadingState } from "../components/ui";
import { useResource } from "../hooks";
import "./family-home.css";

type SnapshotStatus = "ready" | "stale" | "unavailable" | "awaiting_capture";
interface SnapshotMeta {
  status: SnapshotStatus;
  observed_at: string | null;
}
interface Vehicle {
  position: number;
  model: string;
  image_url?: string;
}
interface GarageSnapshot extends SnapshotMeta {
  floors: number[];
  vehicles: Vehicle[];
}
interface RankSnapshot extends SnapshotMeta {
  ranks: { name: string; level: number }[];
}
interface FamilyHighlights {
  ok: true;
  garage: GarageSnapshot;
  ranks: RankSnapshot;
}

const moscow = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "short", timeStyle: "short", timeZone: "Europe/Moscow",
});
const pageSize = 6;

function RankInsignia({ name }: { name: string }) {
  const src = godRankIcon(name);
  return <span className="fh-insignia" aria-hidden="true">{src && <img src={src} alt="" width={22} height={22} />}</span>;
}

function SnapshotTime({ snapshot, delayed }: { snapshot: SnapshotMeta; delayed: boolean }) {
  const observed = snapshot.observed_at && new Date(snapshot.observed_at);
  if (!observed || !Number.isFinite(observed.getTime())) return null;
  const stale = snapshot.status === "stale" || delayed;
  return <p className="family-home__time" data-stale={stale}>
    {stale ? "Последняя подтверждённая выгрузка" : "Проверено"}{" "}
    <time dateTime={snapshot.observed_at ?? undefined}>{moscow.format(observed)} МСК</time>
  </p>;
}

function unavailableText(status: SnapshotStatus) {
  if (status === "awaiting_capture") return "Ждём первую выгрузку из Majestic ID.";
  if (status === "unavailable") return "Данные Majestic ID временно недоступны.";
  return null;
}

function ShowMore({ expanded, total, controls, onToggle }: {
  expanded: boolean; total: number; controls: string; onToggle: () => void;
}) {
  if (total <= pageSize) return null;
  return <div className="family-home__more">
    <small aria-live="polite">Показано {expanded ? total : pageSize} из {total}</small>
    <Button type="button" variant="quiet" aria-controls={controls} aria-expanded={expanded} onClick={onToggle}>
      {expanded ? "Свернуть" : `Показать все ${total}`}
    </Button>
  </div>;
}

function GarageVehicle({ vehicle }: { vehicle: Vehicle }) {
  const [imageFailed, setImageFailed] = useState(false);
  const target = useVehicleLink(vehicle);
  return <li>
    <a className="fh-vehicle" href={target} aria-label={`Найти ${vehicle.model} в маркете`} title={`Найти в маркете · ${vehicle.model}`}>
    <div className="family-home__vehicle-image" aria-hidden="true">
      {vehicle.image_url && !imageFailed
        ? <img src={vehicle.image_url} alt="" loading="lazy" decoding="async" referrerPolicy="no-referrer"
          onError={() => setImageFailed(true)} />
        : <Icon name="orders" width="22" height="22" />}
    </div>
    <bdi>{vehicle.model}</bdi>
    <svg className="fh-go" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.5">
      <path d="M4 12 12 4M4 4h8v8"/>
    </svg></a>
  </li>;
}

function GarageCard({ snapshot, delayed }: { snapshot: GarageSnapshot; delayed: boolean }) {
  const [filter, setFilter] = useState("");
  const [expanded, setExpanded] = useState(false);
  const unavailable = unavailableText(snapshot.status);
  const query = filter.trim().toLocaleLowerCase("ru");
  const matches = snapshot.vehicles.filter(vehicle => vehicle.model.toLocaleLowerCase("ru").includes(query));

  return <section className="family-home__panel" aria-labelledby="family-home-garage">
    <header className="family-home__heading">
      <div>
        <h2 id="family-home-garage">Гараж семьи{!unavailable && <small aria-hidden="true">{snapshot.vehicles.length}</small>}</h2>
        <SnapshotTime snapshot={snapshot} delayed={delayed} />
      </div>
      <ArrowLink to="/dashboard/majestic-family?tab=garage">Весь гараж</ArrowLink>
    </header>
    {unavailable ? <p className="family-home__message">{unavailable}</p> : <>
      {snapshot.vehicles.length ? <>
        <label className="family-home__search">
          <Icon name="search" width="18" height="18" />
          <input type="search" aria-label="Поиск транспорта по модели" placeholder="Найти машину"
            value={filter} onChange={event => { setFilter(event.currentTarget.value); setExpanded(false); }} />
        </label>
        {matches.length ? <ul className="family-home__vehicles" id="family-home-vehicle-list" role="list" aria-label="Модели транспорта">
          {(expanded ? matches : matches.slice(0, pageSize)).map(vehicle => <GarageVehicle key={vehicle.position + ":" + (vehicle.image_url ?? "")} vehicle={vehicle} />)}
        </ul> : <p className="family-home__message" role="status">Транспорт с такой моделью не найден.</p>}
        <ShowMore expanded={expanded} total={matches.length} controls="family-home-vehicle-list" onToggle={() => setExpanded(!expanded)} />
      </> : <p className="family-home__message">В выгрузке нет транспорта.</p>}
    </>}
  </section>;
}

function RankCard({ snapshot, delayed }: { snapshot: RankSnapshot; delayed: boolean }) {
  const [expanded, setExpanded] = useState(false);
  const unavailable = unavailableText(snapshot.status);
  return <section className="family-home__panel" aria-labelledby="family-home-ranks">
    <header className="family-home__heading">
      <div>
        <h2 id="family-home-ranks">Игровые ранги{!unavailable && <small aria-hidden="true">{snapshot.ranks.length}</small>}</h2>
        <SnapshotTime snapshot={snapshot} delayed={delayed} />
      </div>
    </header>
    {unavailable ? <p className="family-home__message">{unavailable}</p> : snapshot.ranks.length ? <>
      <div className="family-home__rank-labels" aria-hidden="true"><span>Ранг</span><span>Уровень</span></div>
      <ol className="family-home__ranks" id="family-home-rank-list" role="list" aria-label="Иерархия рангов Majestic">
        {(expanded ? snapshot.ranks : snapshot.ranks.slice(0, pageSize)).map((rank, index) => <li key={rank.name + ":" + rank.level + ":" + index}>
          <RankInsignia name={rank.name} /><bdi>{rank.name}</bdi>
          <span className="family-home__rank-level"><span className="sr-only">Уровень </span>{rank.level}</span>
        </li>)}
      </ol>
      <ShowMore expanded={expanded} total={snapshot.ranks.length} controls="family-home-rank-list" onToggle={() => setExpanded(!expanded)} />
    </> : <p className="family-home__message">В выгрузке нет игровых рангов.</p>}
  </section>;
}

export default function FamilyHome() {
  const resource = useResource<FamilyHighlights>("/api/me/majestic-family/highlights", undefined, { pollIntervalMs: 60_000 });
  return <div className="public-section family-home">
    {resource.data?.ok ? <>
      <GarageCard snapshot={resource.data.garage} delayed={!!resource.error} />
      <RankCard snapshot={resource.data.ranks} delayed={!!resource.error} />
    </> : resource.loading ? <LoadingState label="Загружаем гараж и ранги семьи" />
      : <ErrorState message={resource.error || "Не удалось загрузить гараж и ранги семьи."} onRetry={() => void resource.reload()} />}
  </div>;
}

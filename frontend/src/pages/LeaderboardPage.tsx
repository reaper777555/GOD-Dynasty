import { useFeatures } from "../features";
import { useState } from "react";
import { useAuth } from "../auth";
import { Avatar, ErrorState, LoadingState } from "../components/ui";
import { useResource } from "../hooks";
import { formatNumber } from "../lib";
import type { LeaderboardResponse, LeaderboardRow, Period } from "../types";
import "./leaderboard.css";

const periods: ReadonlyArray<{ value: Period; label: string }> = [
  { value: "7d", label: "7 дней" },
  { value: "30d", label: "30 дней" },
  { value: "all", label: "За всё время" },
];
const rankingRequest: RequestInit = { cache: "no-store" };
const rankingRefresh = { pollIntervalMs: 60_000, connectedPollIntervalMs: 5 * 60_000 };
const rankingTime = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", day: "numeric", month: "long", hour: "2-digit", minute: "2-digit",
});

function RankingProfile({ row }: { row: LeaderboardRow }) {
  const [failedAvatar, setFailedAvatar] = useState("");
  const name = row.display_name?.trim();
  const hidden = row.profile_state === "hidden";
  const displayName = !hidden && row.profile_state !== "unavailable" && name
    && (row.profile_state === "available" || !/^Участник [0-9]{4}$/u.test(name)) ? name : null;

  if (!displayName) {
    return <span className="activity-ranking__profile activity-ranking__profile--unavailable">
      <span className="activity-ranking__avatar activity-ranking__avatar--empty" aria-hidden="true" />
      {hidden ? "Скрытый профиль" : "Профиль недоступен"}
    </span>;
  }

  return <span className="activity-ranking__profile">
    {row.avatar_url && row.avatar_url !== failedAvatar
      ? <img className="activity-ranking__avatar" src={row.avatar_url} alt="" loading="lazy"
        referrerPolicy="no-referrer" onError={() => setFailedAvatar(row.avatar_url)} />
      : <Avatar name={displayName} size="sm" />}
    <bdi>{displayName}</bdi>
  </span>;
}

function RankingResults({ period, anonymous, canSeeProfiles }: { period: Period; anonymous: boolean; canSeeProfiles: boolean }) {
  const { discord } = useFeatures();
  const resource = useResource<LeaderboardResponse>(`/api/public/leaderboard?period=${period}`, rankingRequest, rankingRefresh);

  if (resource.loading) return <LoadingState label="Загружаем рейтинг" />;
  if (resource.error) return <ErrorState message="Не удалось загрузить рейтинг." onRetry={() => void resource.reload()} />;
  const live = resource.data?.live;
  const updatedAt = live?.calculated_at ? new Date(live.calculated_at) : null;
  const rows: LeaderboardRow[] = (resource.data?.rows ?? []).map(row => canSeeProfiles ? row : {
    ...row, display_name: null, avatar_url: "", profile_state: "hidden",
  });

  return <>
    {live ? <p className="activity-ranking__privacy">
      Активность за сегодня учитывается по мере начисления баллов.
      После сброса очки считаются заново.
      {updatedAt && !Number.isNaN(updatedAt.getTime()) ? <> Обновлено <time dateTime={live.calculated_at}>{rankingTime.format(updatedAt)} МСК</time>.</> : null}
    </p> : null}
    {rows.some((row) => row.profile_state === "hidden") ? <p className="activity-ranking__privacy">
      {anonymous && discord ? <a href="/oauth/start?return_to=%2Fleaderboard">Войдите через Discord, чтобы увидеть ники</a>
        : "Ники видны участникам семьи."}
    </p> : null}
    {rows.length ? <table className="activity-ranking__table" aria-label="Места и баллы активности">
      <thead><tr>
        <th scope="col">Место</th>
        <th scope="col">Игрок</th>
        <th scope="col">Баллы</th>
      </tr></thead>
      <tbody>{rows.map((row) => <tr key={row.rank}>
        <td><span className="activity-ranking__rank" data-first={row.rank === 1 || undefined}>{row.rank}</span></td>
        <th scope="row"><RankingProfile row={row} /></th>
        <td className="activity-ranking__points">{formatNumber(row.score)}</td>
      </tr>)}</tbody>
    </table> : <p className="state activity-ranking__empty" role="status">Нет результатов за этот период</p>}
  </>;
}

export function LeaderboardPage() {
  const { me, status } = useAuth();
  const [period, setPeriod] = useState<Period>("7d");
  const canSeeProfiles = status === "authenticated" && me?.permissions?.roles_verified === true && me.permissions.member === true;

  return <div className="public-page activity-ranking">
    <header className="activity-ranking__header">
      <h1>Рейтинг активности</h1>
      <div className="activity-ranking__periods" role="group" aria-label="Период рейтинга">
        {periods.map(({ value, label }) => <button type="button" key={value}
          aria-pressed={value === period} onClick={() => setPeriod(value)}>{label}</button>)}
      </div>
    </header>
    <section className="activity-ranking__results" aria-label="Результаты рейтинга">
      {status === "loading" ? <LoadingState label="Загружаем рейтинг" />
        : <RankingResults key={`${status}:${me?.user.id ?? ""}:${period}:${canSeeProfiles}`} period={period}
          anonymous={status === "anonymous"} canSeeProfiles={canSeeProfiles} />}
    </section>
  </div>;
}

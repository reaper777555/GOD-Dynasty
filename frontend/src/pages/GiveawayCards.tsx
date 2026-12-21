import { useEffect, useState, type ReactNode } from "react";
import { StatusMark } from "../components/ui";
import { formatNumber } from "../lib";
import type { Giveaway, GiveawayWinner } from "../types";
import "./giveaways.css";

const moscowTime = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
});
const discordId = /^[1-9]\d{14,19}$/;

export function giveawayStatus(giveaway: Giveaway, now = Date.now()) {
  if (giveaway.status === "drawn") return { label: "Победитель выбран", tone: "success" as const };
  if (giveaway.status === "empty") return { label: "Завершён без победителя", tone: "neutral" as const };
  if (!giveaway.discord_message_id) return { label: "Ожидает публикации", tone: "warning" as const };
  if (Date.parse(giveaway.draw_at) <= now) return { label: "Подводим итоги", tone: "warning" as const };
  return { label: "Идёт набор", tone: "success" as const };
}

export function giveawayWinners(giveaway: Giveaway): GiveawayWinner[] {
  return giveaway.winners ?? (giveaway.winner_user_id ? [{ user_id: giveaway.winner_user_id, position: 1, fulfilled_at: giveaway.fulfilled_at }] : []);
}

export function giveawayPrizeKind(giveaway: Giveaway) {
  return giveaway.prize_kind ?? (giveaway.prize_points !== null ? "points" : giveaway.shop_item_id ? "shop" : "manual");
}

export function giveawayIsOpen(giveaway: Giveaway, now = Date.now()) {
  return giveaway.status === "open" && Date.parse(giveaway.draw_at) > now;
}

export function useGiveawayClock(active: boolean) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  return now;
}

function giveawayRemaining(drawAt: string, now: number) {
  const seconds = Math.max(0, Math.ceil((Date.parse(drawAt) - now) / 1000));
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds / 3600) % 24;
  const minutes = Math.floor(seconds / 60) % 60;
  const rest = seconds % 60;
  return days ? `${days} д ${hours} ч ${minutes} мин` : hours ? `${hours} ч ${minutes} мин` : `${minutes} мин ${rest} с`;
}

export function giveawayTime(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : `${moscowTime.format(date)} МСК`;
}

export function giveawayAnnouncement(giveaway: Giveaway) {
  const { guild_id, channel_id, discord_message_id } = giveaway;
  return discord_message_id && [guild_id, channel_id, discord_message_id].every(id => discordId.test(id))
    ? `https://discord.com/channels/${guild_id}/${channel_id}/${discord_message_id}` : null;
}

export function GiveawayCard({ giveaway, userId, channel, actions, now = Date.now(), winnerAction }: {
  giveaway: Giveaway;
  userId?: string;
  channel?: string;
  actions?: ReactNode;
  now?: number;
  winnerAction?: (winner: GiveawayWinner) => ReactNode;
}) {
  const { label, tone } = giveawayStatus(giveaway, now);
  const announcement = giveawayAnnouncement(giveaway);
  const winners = giveawayWinners(giveaway);
  const kind = giveawayPrizeKind(giveaway);
  const won = winners.some(winner => winner.user_id === userId);
  const open = giveawayIsOpen(giveaway, now);
  return <article className={open ? "panel giveaway-card giveaway-card--active" : "panel giveaway-card"}>
    <header className="giveaway-card__heading">
      <div><StatusMark label={won ? "Вы выиграли" : label} tone={tone} /><h2>{giveaway.prize_title}</h2></div>
      {open ? <div className="giveaway-card__countdown"><span>До итогов</span>
        <strong role="timer" aria-label="До итогов">{giveawayRemaining(giveaway.draw_at, now)}</strong>
      </div> : null}
    </header>
    {giveaway.prize_description ? <p className="giveaway-card__prize-description">{giveaway.prize_description}</p> : null}
    <dl className="giveaway-card__details">
      {kind === "points" && giveaway.prize_points !== null ? <div><dt>Приз каждому</dt><dd>{formatNumber(giveaway.prize_points)} баллов для бонусов</dd></div> : null}
      {kind === "shop" && giveaway.shop_item_name ? <div><dt>Приз каждому</dt><dd>{giveaway.shop_item_name}</dd></div> : null}
      <div><dt>Итоги по Москве</dt><dd><time dateTime={giveaway.draw_at}>{giveawayTime(giveaway.draw_at)}</time></dd></div>
      <div><dt>Участники</dt><dd>{formatNumber(giveaway.participant_count)}</dd></div>
      <div><dt>Победителей</dt><dd>{formatNumber(giveaway.winner_limit ?? 1)}</dd></div>
      {giveaway.eligible_count !== null && giveaway.eligible_count !== giveaway.participant_count
        ? <div><dt>Допущено к розыгрышу</dt><dd>{formatNumber(giveaway.eligible_count)}</dd></div> : null}
      {channel ? <div><dt>Канал Discord</dt><dd>{channel}</dd></div> : null}
    </dl>
    {winners.length ? <section className="giveaway-card__winners" aria-label="Победители">
      <h3>Победители</h3>
      <ol>{winners.map(winner => <li key={winner.user_id} value={winner.position}>
        <div><strong>{winner.user_id === userId ? "Вы" : discordId.test(winner.user_id) ? <a className="text-link"
          href={`https://discord.com/users/${winner.user_id}`} target="_blank" rel="noreferrer">Discord · {winner.user_id}</a> : "Участник"}</strong>
          <small>{kind === "points" ? "Баллы зачислены в кошелёк" : winner.fulfilled_at ? "Приз выдан" : "Приз ожидает выдачи"}</small>
        </div>
        {winnerAction?.(winner)}
      </li>)}</ol>
    </section> : null}
    {announcement || actions ? <div className="form-button-row giveaway-card__actions">
      {actions}
      {announcement ? <a className="text-link" href={announcement} target="_blank" rel="noreferrer">Открыть объявление в Discord</a> : null}
    </div> : null}
  </article>;
}

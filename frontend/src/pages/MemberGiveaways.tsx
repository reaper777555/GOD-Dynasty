import { useRef, useState } from "react";
import { ApiError, apiRequest } from "../api/client";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle, StatusMark } from "../components/ui";
import { useResource } from "../hooks";
import { getErrorMessage } from "../lib";
import type { Giveaway, GiveawaysResponse } from "../types";
import { GiveawayCard, giveawayIsOpen, useGiveawayClock } from "./GiveawayCards";

export function MemberGiveaways({ userId, canParticipate, refresh }: {
  userId: string;
  canParticipate: boolean;
  refresh: () => Promise<void>;
}) {
  const resource = useResource<GiveawaysResponse>(canParticipate ? "/api/me/giveaways" : null, undefined, {
    pollIntervalMs: 20_000, connectedPollIntervalMs: 60_000,
  });
  const rows = resource.data?.giveaways ?? [];
  const active = rows.filter(row => row.status === "open");
  const history = rows.filter(row => row.status !== "open");
  const now = useGiveawayClock(active.length > 0);
  const request = useRef(false);
  const [pendingId, setPendingId] = useState<string | null>(null);
  const [joined, setJoined] = useState<{ id: string; previous: GiveawaysResponse | null } | null>(null);
  const [error, setError] = useState<{ id: string; message: string } | null>(null);

  async function join(row: Giveaway) {
    if (request.current || !canParticipate || !giveawayIsOpen(row) || row.joined || (joined?.id === row.giveaway_id && joined.previous === resource.data)) return;
    request.current = true;
    setPendingId(row.giveaway_id);
    setError(null);
    try {
      const response = await apiRequest<{ ok: true; joined: true }>(`/api/me/giveaways/${encodeURIComponent(row.giveaway_id)}/join`, {
        method: "POST", signal: AbortSignal.timeout(15_000),
      });
      if (response?.ok !== true || response.joined !== true) throw new Error("Бот ещё не подтвердил участие. Участников можно обновить.");
      setJoined({ id: row.giveaway_id, previous: resource.data });
    } catch (failure) {
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) void refresh();
      setError({ id: row.giveaway_id, message: getErrorMessage(failure) });
    } finally {
      void resource.reload();
      setPendingId(null);
      request.current = false;
    }
  }

  return <>
    <PageTitle title="Розыгрыши GOD" description={canParticipate ? "Участвуйте на сайте или в объявлении Discord. Запись общая для обеих кнопок." : undefined} />
    {!canParticipate ? <Notice>Розыгрыши доступны участникам семьи GOD.</Notice> : null}
    {resource.loading && !resource.data ? <LoadingState /> : null}
    {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
    {resource.data && active.length === 0 ? <EmptyState title="Активных розыгрышей пока нет">Новые объявления появятся здесь после публикации в Discord.</EmptyState> : null}
    {active.length ? <section className="giveaway-list" aria-label="Активные розыгрыши">
      <h2>Сейчас идут</h2>
      {active.map(row => {
        const enrolled = row.joined || (joined?.id === row.giveaway_id && joined.previous === resource.data);
        const joinError = !enrolled && error?.id === row.giveaway_id ? error.message : null;
        return <div key={row.giveaway_id} className="giveaway-list">
          <GiveawayCard giveaway={row} userId={userId} now={now} actions={enrolled ? <StatusMark label="Вы участвуете" tone="success" /> :
            row.discord_message_id && giveawayIsOpen(row, now) ? <Button type="button" disabled={Boolean(pendingId) || resource.loading}
              onClick={() => void join(row)}>{pendingId === row.giveaway_id ? "Записываем…" : "Участвовать"}</Button> : null} />
          {joinError ? <Notice tone="error">{joinError}</Notice> : null}
        </div>;
      })}
    </section> : null}
    {history.length ? <section className="giveaway-list giveaway-list--past" aria-label="Прошлые розыгрыши">
      <h2>Мои прошлые розыгрыши</h2>
      {history.map(row => <GiveawayCard key={row.giveaway_id} giveaway={row} userId={userId} now={now} />)}
    </section> : null}
  </>;
}

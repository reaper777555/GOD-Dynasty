import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle } from "../components/ui";
import { useResource } from "../hooks";
import { formatNumber, getErrorMessage } from "../lib";
import type { Giveaway, GiveawaysResponse } from "../types";
import { GiveawayCard, giveawayPrizeKind, giveawayWinners, useGiveawayClock } from "./GiveawayCards";
import { createTaskSubmissionStore, isUncertainTaskRequest, taskSubmissionRequest } from "./taskSubmissions";

type GiveawayChannel = { id: string; name: string; category: string | null };
type StaffGiveawaysResponse = GiveawaysResponse & { shop_items: { item_id: string; name: string; stock: number | null }[] };
type GiveawayCreation = {
  prize_title: string;
  prize_kind: Giveaway["prize_kind"];
  prize_description: string;
  winner_limit: number;
  draw_at: string;
  channel_id: string;
  prize_points: number | null;
  shop_item_id: string | null;
};
type GiveawayFulfillment = { id: string; userId: string; key: string };

const staffGiveawaysPath = "/api/staff/giveaways";
const giveawaySubmissions = createTaskSubmissionStore<GiveawayCreation, Giveaway>({
  namespace: "giveaway",
  isUncertain: error => !(error instanceof ApiError && error.status === 409) && isUncertainTaskRequest(error),
});

function readGiveaway(value: Giveaway | null | undefined): Giveaway {
  if (!value || typeof value.giveaway_id !== "string" || !value.giveaway_id || !["open", "drawn", "empty"].includes(value.status)) {
    throw new Error("Сервер пока не подтвердил розыгрыш.");
  }
  return value;
}

export function StaffGiveaways({ actorId, refresh }: { actorId: string; refresh: () => Promise<void> }) {
  const { data, loading, error: listError, reload } = useResource<StaffGiveawaysResponse>(staffGiveawaysPath, undefined, {
    pollIntervalMs: 30_000, connectedPollIntervalMs: 60_000,
  });
  const channels = useResource<{ ok: true; channels: GiveawayChannel[]; default_channel_id: string }>(staffGiveawaysPath + "/channels", undefined, { live: false });
  const [prizeType, setPrizeType] = useState<Giveaway["prize_kind"] | "">("");
  const [channelChoice, setChannelChoice] = useState<string | null>(null);
  const [winnerLimit, setWinnerLimit] = useState("1");
  const [formKey, setFormKey] = useState(0);
  const [saved, setSaved] = useState<Giveaway | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [missingReceipt, setMissingReceipt] = useState<string | null>(null);
  const [fulfillment, setFulfillment] = useState<GiveawayFulfillment | null>(null);
  const [fulfilling, setFulfilling] = useState(false);
  const fulfillmentInFlight = useRef(false);
  const attempt = useSyncExternalStore(giveawaySubmissions.subscribe, () => giveawaySubmissions.get(actorId));
  const request = taskSubmissionRequest(attempt);
  const sending = request?.state === "sending";
  const unconfirmed = request?.state === "unconfirmed";
  const checking = attempt?.state === "checking";
  const recoverable = attempt?.state === "recoverable";
  const list = data?.giveaways ?? [];
  const confirmedFulfillment = fulfillment && list.some(row => row.giveaway_id === fulfillment.id &&
    giveawayWinners(row).some(winner => winner.user_id === fulfillment.userId && winner.fulfilled_at));
  const rows = saved && !list.some(row => row.giveaway_id === saved.giveaway_id) ? [saved, ...list] : list;
  const activeRows = rows.filter(row => row.status === "open");
  const pastRows = rows.filter(row => row.status !== "open");
  const now = useGiveawayClock(activeRows.length > 0);
  const channelId = channelChoice ?? channels.data?.default_channel_id ?? "";
  const shopItems = data?.shop_items.filter(item => item.stock === null || item.stock >= Number(winnerLimit)) ?? [];

  const checkReceipt = useCallback(async () => {
    setError(null);
    setMissingReceipt(null);
    const failure = await giveawaySubmissions.recover(actorId, async key => {
      const response = await apiRequest<{ ok: true; giveaway: Giveaway | null }>(staffGiveawaysPath + "/receipt", {
        headers: { "Idempotency-Key": key }, signal: AbortSignal.timeout(8_000),
      });
      if (response?.ok === true && response.giveaway === null) {
        setMissingReceipt(key);
        return null;
      }
      return readGiveaway(response?.ok === true ? response.giveaway : undefined);
    });
    if (failure) {
      if (failure.error instanceof ApiError && [401, 403].includes(failure.error.status)) void refresh();
      setError(getErrorMessage(failure.error));
    }
  }, [actorId, refresh]);

  useEffect(() => {
    if (giveawaySubmissions.get(actorId)?.state === "recoverable") void checkReceipt();
  }, [actorId, checkReceipt]);
  useEffect(() => {
    if (attempt?.state !== "confirmed" || !giveawaySubmissions.consume(actorId, attempt)) return;
    setSaved(attempt.result);
    setMessage("Розыгрыш создан.");
    setError(null);
    setMissingReceipt(null);
    setPrizeType("");
    setChannelChoice(null);
    setWinnerLimit("1");
    setFormKey(value => value + 1);
    void reload();
  }, [actorId, attempt, reload]);
  useEffect(() => {
    if (!confirmedFulfillment) return;
    setFulfillment(null);
    setError(null);
    setMessage("Выдача приза подтверждена.");
  }, [confirmedFulfillment]);

  async function transmitCreation(payload: GiveawayCreation) {
    setError(null);
    setMessage(null);
    setMissingReceipt(null);
    const failure = await giveawaySubmissions.send(actorId, payload, [], async submission => {
      const response = await apiRequest<{ ok: true; giveaway: Giveaway }>(staffGiveawaysPath, {
        method: "POST", body: JSON.stringify(submission.payload), headers: { "Idempotency-Key": submission.key },
        signal: AbortSignal.timeout(18_000),
      });
      return readGiveaway(response?.ok === true ? response.giveaway : undefined);
    });
    if (!failure) return;
    if (failure.error instanceof ApiError && [401, 403].includes(failure.error.status)) void refresh();
    if (!failure.uncertain) {
      setError(getErrorMessage(failure.error));
      if (failure.error instanceof ApiError && failure.error.status === 409) void reload();
    }
  }

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!prizeType || attempt || fulfillment || fulfillmentInFlight.current) return;
    const fields = new FormData(event.currentTarget);
    const title = String(fields.get("prize_title") ?? "").trim();
    const date = String(fields.get("draw_at") ?? "");
    const description = String(fields.get("prize_description") ?? "").trim();
    const limit = Number(fields.get("winner_limit"));
    const points = prizeType === "points" ? Number(fields.get("prize_points")) : null;
    const shopItem = prizeType === "shop" ? String(fields.get("shop_item_id") ?? "") : null;
    if (!title || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(date) || !channels.data?.channels.some(channel => channel.id === channelId) ||
      !Number.isInteger(limit) || limit < 1 || limit > 100 ||
      (points !== null && (!Number.isSafeInteger(points) || points < 1 || points > 1_000_000)) ||
      (prizeType === "shop" && !shopItems.some(item => item.item_id === shopItem))) {
      setError("Проверьте приз, число победителей, дату и канал.");
      return;
    }
    void transmitCreation({ prize_title: title, prize_kind: prizeType, prize_description: description, winner_limit: limit,
      draw_at: `${date}:00+03:00`, channel_id: channelId, prize_points: points, shop_item_id: shopItem });
  }

  async function fulfill(id: string, userId: string) {
    if (fulfillmentInFlight.current || giveawaySubmissions.get(actorId) || (fulfillment && (fulfillment.id !== id || fulfillment.userId !== userId))) return;
    const key = fulfillment?.key ?? crypto.randomUUID();
    fulfillmentInFlight.current = true;
    setFulfilling(true);
    setFulfillment({ id, userId, key });
    setError(null);
    setMessage(null);
    try {
      const response = await apiRequest<{ ok: true; giveaway: Giveaway }>(`${staffGiveawaysPath}/${encodeURIComponent(id)}/fulfill`, {
        method: "POST", headers: { "Idempotency-Key": key }, body: JSON.stringify({ winner_user_id: userId }), signal: AbortSignal.timeout(18_000),
      });
      const row = readGiveaway(response?.ok === true ? response.giveaway : undefined);
      if (!giveawayWinners(row).some(winner => winner.user_id === userId && winner.fulfilled_at)) throw new Error("Выдача приза пока не подтверждена.");
      setSaved(row);
      setFulfillment(null);
      setMessage("Выдача приза подтверждена.");
      void reload();
    } catch (failure) {
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) void refresh();
      if (!isUncertainTaskRequest(failure) || (failure instanceof ApiError && failure.status === 409)) {
        setFulfillment(null);
        setError(getErrorMessage(failure));
      }
      void reload();
    } finally {
      fulfillmentInFlight.current = false;
      setFulfilling(false);
    }
  }

  function startNewCreation() {
    if (!missingReceipt || !giveawaySubmissions.discardUnconfirmed(actorId, missingReceipt)) return;
    setError(null);
    setMissingReceipt(null);
  }

  function renderCard(item: Giveaway) {
    const confirmedWinners = saved?.giveaway_id === item.giveaway_id ? giveawayWinners(saved) : [];
    const row = { ...item, winners: giveawayWinners(item).map(winner => winner.fulfilled_at ? winner :
      confirmedWinners.find(confirmed => confirmed.user_id === winner.user_id && confirmed.fulfilled_at) ?? winner) };
    const channel = channels.data?.channels.find(entry => entry.id === row.channel_id);
    return <GiveawayCard key={row.giveaway_id} giveaway={row} now={now} channel={channel ? `#${channel.name}` : undefined}
      winnerAction={winner => {
        if (row.status !== "drawn" || giveawayPrizeKind(row) === "points" || winner.fulfilled_at) return null;
        const retry = fulfillment?.id === row.giveaway_id && fulfillment.userId === winner.user_id;
        return <div className="form-button-row">
          <Button variant="secondary" onClick={() => void fulfill(row.giveaway_id, winner.user_id)}
            disabled={Boolean(attempt) || fulfilling || Boolean(fulfillment && !retry)}>
            {fulfilling && retry ? "Сохраняем…" : retry ? "Повторить подтверждение" : "Отметить приз выданным"}
          </Button>
          {retry && !fulfilling ? <Button variant="quiet" onClick={() => void reload()}>Проверить выдачу</Button> : null}
        </div>;
      }} />;
  }

  return <section className="staff-raffle">
    <PageTitle title="Розыгрыши" description="Бот публикует объявление в выбранном канале. Участники записываются кнопкой в Discord." />
    <div className="giveaway-staff">
      <section className="panel staff-raffle__form" aria-labelledby="giveaway-create-title">
        <h2 id="giveaway-create-title">Новый розыгрыш</h2>
        {message ? <Notice tone="success">{message}</Notice> : null}
        {error ? <Notice tone="error">{error}</Notice> : null}
        {sending || checking ? <LoadingState label={sending ? "Сохраняем розыгрыш" : "Проверяем созданный розыгрыш"} /> : null}
        {unconfirmed || recoverable ? <>
          <Notice tone="warning">Создание пока не подтверждено. Проверьте результат перед новым розыгрышем.</Notice>
          <div className="form-button-row">
            <Button variant="secondary" onClick={() => void checkReceipt()}>Проверить результат создания</Button>
            {unconfirmed ? <Button onClick={() => void transmitCreation(request.payload)}>Повторить создание</Button> : null}
            {missingReceipt ? <Button variant="quiet" onClick={startNewCreation}>Новый розыгрыш</Button> : null}
          </div>
        </> : null}
        {fulfillment && !fulfilling ? <Notice tone="warning">Выдача приза пока не подтверждена. Её можно проверить или повторить в карточке розыгрыша.</Notice> : null}
        <div hidden={Boolean(attempt)}><form key={formKey} className="stack-form" onSubmit={create}>
          <label><span>Название приза</span><input name="prize_title" required maxLength={120} disabled={Boolean(fulfillment)} /></label>
          <label><span>Описание приза</span><textarea name="prize_description" rows={3} maxLength={500} disabled={Boolean(fulfillment)} /></label>
          <label><span>Дата и время итогов (МСК)</span><input className="giveaway-date" type="datetime-local" name="draw_at" required disabled={Boolean(fulfillment)} /></label>
          <label><span>Канал Discord</span><select name="channel_id" required disabled={channels.loading || !channels.data?.channels.length || Boolean(fulfillment)} value={channelId}
            onChange={event => setChannelChoice(event.target.value)}>
            <option value="">Выберите текстовый канал</option>
            {channels.data?.channels.map(channel => <option key={channel.id} value={channel.id}>
              {channel.category ? `${channel.category} · ` : ""}#{channel.name}
            </option>)}
          </select></label>
          {channels.error ? <ErrorState message={channels.error} onRetry={() => void channels.reload()} /> : null}
          {channels.data?.channels.length === 0 ? <Notice>У бота пока нет текстовых каналов для объявления.</Notice> : null}
          <label><span>Число победителей</span><input type="number" name="winner_limit" required min={1} max={100} step={1}
            disabled={Boolean(fulfillment)} value={winnerLimit} onChange={event => setWinnerLimit(event.target.value)} /></label>
          <label><span>Тип приза</span><select required value={prizeType} disabled={Boolean(fulfillment)} onChange={event => setPrizeType(event.target.value as typeof prizeType)}>
            <option value="">Выберите приз</option><option value="points">Баллы для бонусов</option><option value="shop">Бонус из каталога</option>
            <option value="manual">Ручной приз</option>
          </select></label>
          {prizeType === "points" ? <label><span>Баллов каждому победителю</span><input type="number" name="prize_points" required min={1} max={1_000_000} disabled={Boolean(fulfillment)} /></label> : null}
          {prizeType === "shop" ? <label><span>Бонус из каталога</span><select name="shop_item_id" required defaultValue="" disabled={!shopItems.length || Boolean(fulfillment)}>
            <option value="">Выберите бонус</option>
            {shopItems.map(item => <option key={item.item_id} value={item.item_id}>{item.name}{item.stock === null ? "" : ` · остаток ${formatNumber(item.stock)}`}</option>)}
          </select></label> : null}
          {prizeType === "shop" && data && !shopItems.length ? <Notice>В каталоге недостаточно бонусов для выбранного числа победителей.</Notice> : null}
          <div className="form-button-row"><Button type="submit" disabled={!channels.data?.channels.length || !prizeType ||
            (prizeType === "shop" && !shopItems.length) || Boolean(fulfillment)}>Создать розыгрыш</Button></div>
        </form></div>
      </section>
      <section className="giveaway-list" aria-labelledby="giveaway-list-title">
        <h2 id="giveaway-list-title">Объявления и итоги</h2>
        {loading && !data ? <LoadingState /> : null}
        {listError ? <ErrorState message={listError} onRetry={() => void reload()} /> : null}
        {data && !rows.length ? <EmptyState title="Розыгрышей пока нет">Создайте первый розыгрыш.</EmptyState> : null}
        {activeRows.length ? <section className="giveaway-list" aria-label="Активные розыгрыши"><h3>Активные</h3>{activeRows.map(renderCard)}</section> : null}
        {pastRows.length ? <section className="giveaway-list" aria-label="Завершённые розыгрыши"><h3>Завершённые</h3>{pastRows.map(renderCard)}</section> : null}
      </section>
    </div>
  </section>;
}

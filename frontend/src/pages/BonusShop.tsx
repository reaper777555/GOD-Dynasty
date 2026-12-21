import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Link } from "react-router-dom";
import { ApiError, apiRequest } from "../api/client";
import { accountReadStartedAt } from "../auth";
import { Icon } from "../components/icons";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle, StatusMark, TableScroll } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate, formatNumber, getErrorMessage, orderStatus } from "../lib";
import type { MeResponse, OrdersResponse, RewardsResponse, ShopItem, ShopOrder, ShopOrderReceipt } from "../types";
import { createTaskSubmissionStore, isUncertainTaskRequest, taskSubmissionRequest } from "./taskSubmissions";

type Quote = { item_id: string; quantity: 1; expected_unit_price: number };
const rejectionCodes = ["price_changed", "quote_required", "shop_item_unavailable", "insufficient_stock", "insufficient_balance"] as const;
type PurchaseRejection = { code: typeof rejectionCodes[number]; message: string };
type PurchaseResponse = { ok: true; order: ShopOrder | null; rejection?: PurchaseRejection };
type PurchaseResolution = { order: ShopOrder } | { rejection: PurchaseRejection };
type WalletCheck = { startedAt: number } & ({ status: "checking" | "unavailable" } | { status: "ready"; amount: number });

const purchasePath = "/api/shop/purchase";
const ordersPath = "/api/me/orders";
export const orderReceiptPath = (id: string) => `/shop?order=${encodeURIComponent(id)}`;

const statusLabel = (order: ShopOrder) => order.status === "pending" && order.delivery_requested_at === null
  ? "Ждёт запроса выдачи" : orderStatus[order.status] || order.status;

export function OrderReceipt({ orderId }: { orderId: string }) {
  const valid = /^[A-Za-z0-9][A-Za-z0-9-]{0,63}$/.test(orderId);
  const resource = useResource<{ ok: true; order: ShopOrderReceipt }>(valid ? `${ordersPath}/${orderId}` : null, undefined, {
    clearOnNotFound: true, pollIntervalMs: 30_000,
  });
  const order = resource.data?.order;
  const [sending, setSending] = useState(false);
  const [sent, setSent] = useState(false);
  const [deliveryError, setDeliveryError] = useState<string | null>(null);
  const deliveryInFlight = useRef(false);

  async function sendDeliveryRequest() {
    if (deliveryInFlight.current || !order?.can_request_delivery) return;
    deliveryInFlight.current = true;
    setSending(true);
    setDeliveryError(null);
    try {
      const result = await apiRequest<{ ok: true; order: ShopOrder }>(`${ordersPath}/${orderId}/delivery`, {
        method: "POST", body: "{}", signal: AbortSignal.timeout(10_000),
      });
      if (!result?.ok || result.order?.order_id !== orderId || !result.order.delivery_requested_at) {
        throw new Error("Сервер пока не подтвердил запрос выдачи.");
      }
      setSent(true);
    } catch (error) {
      setDeliveryError(getErrorMessage(error));
    } finally {
      await resource.reload();
      deliveryInFlight.current = false;
      setSending(false);
    }
  }

  return <>
    <PageTitle title="Чек заказа" actions={<Link className="button button--secondary" to="/shop">Все бонусы</Link>} />
    {!valid ? <EmptyState title="Заказ не найден">Проверьте ссылку или откройте свои бонусы.</EmptyState> : null}
    {resource.loading && !order ? <LoadingState label="Проверяем заказ" /> : null}
    {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
    {order ? <section className="panel member-order-receipt">
      <header className="panel__header"><h2>{order.item_name}</h2>
        <StatusMark label={statusLabel(order)} tone={order.status === "fulfilled" ? "success" : order.status === "refunded" ? "danger" : "warning"} />
      </header>
      <dl>
        <div><dt>Номер заказа</dt><dd>{order.order_id}</dd></div>
        <div><dt>Количество</dt><dd>{formatNumber(order.quantity)}</dd></div>
        <div><dt>Стоимость</dt><dd>{formatNumber(order.total_cost)} балл.</dd></div>
        <div><dt>Оформлен</dt><dd><time dateTime={order.created_at}>{formatDate(order.created_at, true)}</time></dd></div>
        <div><dt>Обновлён</dt><dd><time dateTime={order.updated_at}>{formatDate(order.updated_at, true)}</time></dd></div>
      </dl>
      <div><h3>Как получить бонус</h3><p>{order.delivery_instructions}</p></div>
      {sent && order.can_request_delivery ? <Notice tone="success">Запрос отправлен. Проверяем статус заказа.</Notice> : null}
      {deliveryError && order.can_request_delivery ? <Notice tone="error">{deliveryError}</Notice> : null}
      <div className="form-button-row">
        {order.can_request_delivery ? <Button type="button" disabled={sending || sent} onClick={() => void sendDeliveryRequest()}>
          {sending ? "Отправляем…" : "Запросить выдачу"}
        </Button> : null}
        {order.status !== "refunded" ? <Link className="button button--secondary" to="/dashboard/support">Открыть поддержку</Link> : null}
      </div>
    </section> : null}
  </>;
}

const purchaseSubmissions = createTaskSubmissionStore<Quote, PurchaseResolution>({
  namespace: "purchase",
  isUncertain: error => (error instanceof ApiError && [401, 403].includes(error.status)) || isUncertainTaskRequest(error),
});

function quoteStorageKey(actorId: string) {
  return `god.economy-receipt:purchase-quote:${actorId}`;
}

function rememberQuote(actorId: string, key?: string, quote?: Quote) {
  try {
    if (key && quote) sessionStorage.setItem(quoteStorageKey(actorId), JSON.stringify({ key, quote }));
    else sessionStorage.removeItem(quoteStorageKey(actorId));
  } catch {
    // The running tab keeps the original request even if storage is blocked.
  }
}

function readRememberedQuote(actorId: string, key: string): Quote | null {
  try {
    const saved = JSON.parse(sessionStorage.getItem(quoteStorageKey(actorId)) ?? "null") as { key: string; quote: Quote } | null;
    if (saved?.key !== key || !saved.quote) return null;
    const { item_id, quantity, expected_unit_price } = saved.quote;
    if (typeof item_id !== "string" || !/^[a-zA-Z0-9_.-]{1,64}$/.test(item_id) || quantity !== 1 ||
      !Number.isSafeInteger(expected_unit_price) || expected_unit_price < 1) return null;
    return { item_id, quantity, expected_unit_price };
  } catch {
    return null;
  }
}

function readOrder(order: ShopOrder | undefined | null, actorId: string, offer: Quote | null) {
  if (!order || typeof order.order_id !== "string" || !order.order_id || typeof order.item_name !== "string" ||
    (typeof order.user_id === "string" && order.user_id !== actorId) || !Number.isSafeInteger(order.unit_price) ||
    order.unit_price < 1 || order.quantity !== 1 || order.unit_price !== order.total_cost ||
    (offer && (order.item_id !== offer.item_id || order.unit_price !== offer.expected_unit_price))) {
    throw new Error("Сервер пока не подтвердил заказ по исходной цене.");
  }
  return order;
}

function readRejection(value: unknown): PurchaseRejection | null {
  const rejection = value as Partial<PurchaseRejection> | undefined;
  return rejection?.code && rejectionCodes.includes(rejection.code) && typeof rejection.message === "string" && rejection.message.trim()
    ? { code: rejection.code, message: rejection.message } : null;
}

export function BonusShop({ me, refresh }: { me: MeResponse; refresh: () => Promise<void> }) {
  const actorId = me.user.id;
  const items = useResource<RewardsResponse>("/api/public/rewards");
  const orders = useResource<OrdersResponse>(ordersPath);
  const reloadItems = items.reload;
  const reloadOrders = orders.reload;
  const attempt = useSyncExternalStore(purchaseSubmissions.subscribe, () => purchaseSubmissions.get(actorId));
  const request = taskSubmissionRequest(attempt);
  const sending = request?.state === "sending";
  const unconfirmed = request?.state === "unconfirmed";
  const recoverable = attempt?.state === "recoverable";
  const checkingOrder = attempt?.state === "checking";
  const [checkedKey, setCheckedKey] = useState<string | null>(null);
  const [receipt, setReceipt] = useState<ShopOrder | null>(null);
  const [wallet, setWallet] = useState<WalletCheck | null>(null);
  const [catalogConflict, setCatalogConflict] = useState<{ previous: RewardsResponse | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [priceChanged, setPriceChanged] = useState(false);
  const walletRequest = useRef<AbortController | null>(null);

  const previousQuote = request?.payload ?? (attempt?.state === "recoverable" && checkedKey === attempt.key
    ? readRememberedQuote(actorId, attempt.key) : null);
  const reviewedCatalog = !catalogConflict || (Boolean(items.data && items.data !== catalogConflict.previous) && !items.loading && !items.error);
  // A profile request already in flight when checkout completed can contain the old balance.
  const localWallet = wallet && accountReadStartedAt(me) <= wallet.startedAt ? wallet : null;
  const displayedWallet = localWallet === null ? me.balances.wallet : localWallet.status === "ready" ? localWallet.amount : null;
  const rows = orders.data?.orders ?? [];
  const visibleOrders = receipt && !rows.some(order => order.order_id === receipt.order_id) ? [receipt, ...rows] : rows;

  const reloadWallet = useCallback(async () => {
    walletRequest.current?.abort();
    const controller = new AbortController();
    walletRequest.current = controller;
    const startedAt = performance.now();
    setWallet({ status: "checking", startedAt });
    try {
      const response = await apiRequest<MeResponse>("/api/me", { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8_000)]), cache: "no-store" });
      if (controller.signal.aborted) return;
      if (response?.ok !== true || response.user.id !== actorId || !Number.isSafeInteger(response.balances.wallet) || response.balances.wallet < 0) {
        throw new Error("Сервер не подтвердил баланс кошелька.");
      }
      setWallet({ status: "ready", amount: response.balances.wallet, startedAt });
    } catch (failure) {
      if (controller.signal.aborted) return;
      setWallet({ status: "unavailable", startedAt });
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) void refresh();
    } finally {
      if (walletRequest.current === controller) walletRequest.current = null;
    }
  }, [actorId, refresh]);

  const checkReceipt = useCallback(async () => {
    setError(null);
    setCheckedKey(null);
    const failure = await purchaseSubmissions.recover(actorId, async key => {
      const response = await apiRequest<PurchaseResponse>(purchasePath + "/receipt", {
        headers: { "Idempotency-Key": key }, signal: AbortSignal.timeout(10_000), cache: "no-store",
      });
      if (response?.ok === true && response.order === null) {
        const rejection = readRejection(response.rejection);
        if (rejection) return { rejection };
        if (response.rejection) throw new Error("Сервер вернул неполный результат покупки.");
        setCheckedKey(key);
        return null;
      }
      return { order: readOrder(response?.ok === true ? response.order : undefined, actorId, readRememberedQuote(actorId, key)) };
    });
    if (failure) {
      if (failure.error instanceof ApiError && [401, 403].includes(failure.error.status)) void refresh();
      setError(getErrorMessage(failure.error));
    }
  }, [actorId, refresh]);

  useEffect(() => () => walletRequest.current?.abort(), []);
  useEffect(() => {
    if (purchaseSubmissions.get(actorId)?.state === "recoverable") void checkReceipt();
  }, [actorId, checkReceipt]);
  useEffect(() => {
    if (attempt?.state !== "confirmed" || !purchaseSubmissions.consume(actorId, attempt)) return;
    rememberQuote(actorId);
    if ("order" in attempt.result) {
      setReceipt(attempt.result.order);
      setPriceChanged(false);
      setError(null);
      void reloadWallet();
      void reloadOrders();
    } else {
      const { code, message } = attempt.result.rejection;
      setCatalogConflict({ previous: items.data });
      if (code === "price_changed" || code === "quote_required") setPriceChanged(true);
      else setError(message);
      if (code === "insufficient_balance") void reloadWallet();
    }
    void reloadItems();
  }, [actorId, attempt, items.data, reloadItems, reloadOrders, reloadWallet]);

  async function submit(quote: Quote) {
    setError(null);
    setCheckedKey(null);
    setPriceChanged(false);
    const failure = await purchaseSubmissions.send(actorId, quote, [], async submission => {
      rememberQuote(actorId, submission.key, submission.payload);
      try {
        const response = await apiRequest<PurchaseResponse>(purchasePath, {
          method: "POST", headers: { "Idempotency-Key": submission.key }, body: JSON.stringify(submission.payload),
          signal: AbortSignal.timeout(15_000),
        });
        return { order: readOrder(response?.ok === true ? response.order : undefined, actorId, submission.payload) };
      } catch (failure) {
        if (failure instanceof ApiError && failure.status === 409) {
          const rejection = readRejection(failure.payload);
          if (rejection) return { rejection };
        }
        throw failure;
      }
    });
    if (!failure) return;
    if (failure.error instanceof ApiError && [401, 403].includes(failure.error.status)) void refresh();
    if (failure.uncertain) {
      if (failure.error instanceof ApiError && failure.error.status === 409) void checkReceipt();
      return;
    }
    rememberQuote(actorId);
    setError(getErrorMessage(failure.error));
  }

  function purchase(item: ShopItem) {
    if (purchaseSubmissions.get(actorId) || !reviewedCatalog || displayedWallet === null || displayedWallet < item.price ||
      (item.stock !== null && item.stock < 1) || me.shadow_mode) return;
    setReceipt(null);
    void submit({ item_id: item.item_id, quantity: 1, expected_unit_price: item.price });
  }

  return <>
    <PageTitle title="Бонусы за активность" description="Обмен уменьшает только доступные баллы. Общий счёт и место в рейтинге сохраняются."
      actions={<div className="wallet-chip"><Icon name="wallet" width="19" height="19" /><span>Баллы</span>
        <strong>{displayedWallet === null ? "—" : formatNumber(displayedWallet)}</strong></div>} />
    {error ? <Notice tone="error">{error}</Notice> : null}
    {priceChanged ? <Notice tone="warning">Цена изменилась. Проверьте обновлённую карточку и нажмите «Получить бонус» ещё раз.</Notice> : null}
    {receipt ? <Notice tone="success">Заказ «{receipt.item_name}» оформлен. Стоимость — {formatNumber(receipt.total_cost)} баллов. <Link to={orderReceiptPath(receipt.order_id)}>Открыть чек</Link></Notice> : null}
    {localWallet?.status === "checking" ? <Notice>Уточняем баланс после заказа.</Notice> : null}
    {localWallet?.status === "unavailable" ? <Notice tone="warning">Баланс пока недоступен. <Button type="button" variant="quiet" onClick={() => void reloadWallet()}>Обновить баланс</Button></Notice> : null}
    {checkingOrder ? <LoadingState label="Проверяем результат покупки" /> : null}
    {unconfirmed || recoverable ? <Notice tone="warning">
      <p>Покупка пока не подтверждена. {previousQuote ? <>Исходная цена — {formatNumber(previousQuote.expected_unit_price)} баллов.</> : null}</p>
      <div className="form-button-row">
        <Button type="button" variant="secondary" onClick={() => void checkReceipt()}>Проверить результат покупки</Button>
        {previousQuote ? <Button type="button" onClick={() => void submit(previousQuote)}>Повторить ту же покупку</Button> : null}
      </div>
    </Notice> : null}
    {items.loading ? <LoadingState label="Загружаем бонусы" /> : null}
    {items.error ? <ErrorState message={items.error} onRetry={() => void reloadItems()} /> : null}
    {items.data?.items.length === 0 ? <EmptyState title="Бонусов пока нет">Доступные поощрения появятся после обновления списка.</EmptyState> : null}
    {items.data?.items.length ? <div className="shop-grid">{items.data.items.map(item => {
      const outOfStock = item.stock !== null && item.stock < 1;
      const missing = displayedWallet === null ? 0 : Math.max(0, item.price - displayedWallet);
      const insufficient = missing > 0;
      return <article className="shop-item" key={item.item_id}><div><h2>{item.name}</h2><p>{item.description}</p></div>
        <div className="shop-item__purchase"><div><strong>{formatNumber(item.price)}</strong><span>баллов</span>
          <small>{item.stock === null ? "Доступно" : "Количество ограничено"}</small>
          {!outOfStock && insufficient ? <small>До бонуса · {formatNumber(missing)} балл.</small> : null}</div>
          <Button disabled={Boolean(attempt) || !reviewedCatalog || displayedWallet === null || outOfStock || insufficient || me.shadow_mode} onClick={() => purchase(item)}>
            {sending && request.payload.item_id === item.item_id ? "Оформляем…" : outOfStock ? "Недоступно" : insufficient ? "Не хватает баллов" : "Получить бонус"}
          </Button>
        </div>
      </article>;
    })}</div> : null}

    <section className="panel orders-panel">
      <header className="panel__header"><div><h2>Мои бонусы</h2><p>Выдачу подтверждает руководство</p></div></header>
      {orders.loading ? <LoadingState /> : null}
      {orders.error ? <ErrorState message={orders.error} onRetry={() => void reloadOrders()} /> : null}
      {orders.data && !visibleOrders.length ? <EmptyState title="Бонусов ещё нет">Выберите доступное поощрение выше.</EmptyState> : null}
      {visibleOrders.length ? <TableScroll label="Мои бонусы"><table><thead><tr><th>Бонус</th><th>Дата</th><th>Баллы</th><th>Статус</th></tr></thead>
        <tbody>{visibleOrders.map(order => <tr key={order.order_id}><td><Link to={orderReceiptPath(order.order_id)}>{order.item_name}</Link><small> × {order.quantity}</small></td>
          <td>{formatDate(order.created_at, true)}</td><td>{formatNumber(order.total_cost)}</td>
          <td><StatusMark label={statusLabel(order)} tone={order.status === "fulfilled" ? "success" : order.status === "refunded" ? "danger" : "warning"} /></td>
        </tr>)}</tbody></table></TableScroll> : null}
    </section>
  </>;
}

import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { Button, EmptyState, ErrorState, LoadingState, Notice, StatusMark } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate } from "../lib";
import { pairingIdPattern, staffPairingsPath, type TradeHelperPairing } from "./tradehelperPairing";

type PendingPairing = Pick<TradeHelperPairing, "request_id" | "user_code" | "expires_at"> & {
  member_id: string;
  created_at: string;
  attachable_license_id?: string | null;
  approval_blocked?: boolean;
};
type PendingPairingsPage = { items: PendingPairing[]; next_offset: number | null };
type PairingAction = { kind: "approve"; duration_days: number } | { kind: "attach"; license_id: string };

function PairingRequest({ request, onApproved, onStale }: {
  request: PendingPairing;
  onApproved: (kind: PairingAction["kind"]) => void;
  onStale: () => void;
}) {
  const sending = useRef(false);
  const [pending, setPending] = useState(false);
  const [expired, setExpired] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmation, setConfirmation] = useState<string | null>(null);
  const licenseId = request.attachable_license_id;
  const blocked = request.approval_blocked === true;
  const canAttach = typeof licenseId === "string" && pairingIdPattern.test(licenseId) && /^[0-9]{6}$/.test(request.user_code);
  const offer = canAttach ? `${request.member_id}:${licenseId}:${request.user_code}` : null;
  const confirming = offer !== null && confirmation === offer;

  async function approve(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (blocked || licenseId != null) return;
    const days = Number(new FormData(event.currentTarget).get("duration_days"));
    if (!Number.isSafeInteger(days) || days < 1 || days > 365) {
      setError("Укажите срок лицензии от 1 до 365 дней.");
      return;
    }
    await submit({ kind: "approve", duration_days: days });
  }

  async function submit({ kind, ...body }: PairingAction) {
    if (sending.current || expired || !pairingIdPattern.test(request.request_id)) return;
    sending.current = true;
    setPending(true);
    setError(null);
    try {
      const result = await apiRequest<TradeHelperPairing>(`${staffPairingsPath}/${request.request_id}/${kind}`, {
        method: "POST", body: JSON.stringify(body),
      });
      if (result.request_id !== request.request_id || result.status !== "approved"
          || (kind === "attach" && result.user_code !== request.user_code)) throw new Error("Unexpected approval response");
      onApproved(kind);
    } catch (failure) {
      const status = failure instanceof ApiError ? failure.status : null;
      if (kind === "attach" && (status === 404 || status === 409 || status === 410)) {
        setConfirmation(null);
        onStale();
      } else if (status === 410) {
        setError("Заявка истекла. Обновите очередь, чтобы увидеть актуальные заявки.");
        setExpired(true);
      } else if (status === 401 || status === 403) setError("Проверьте вход и право на выдачу лицензий.");
      else if (status === 404 || status === 409) setError("Заявка больше недоступна. Обновите очередь.");
      else setError(kind === "attach" ? "Не удалось привязать лицензию. Попробуйте ещё раз."
        : "Не удалось одобрить заявку. Попробуйте ещё раз.");
    } finally {
      sending.current = false;
      setPending(false);
    }
  }

  return <li className="tradehelper-history__entry">
    <div className="tradehelper-history__identity">
      {/^[0-9]{17,20}$/.test(request.member_id)
        ? <a className="text-link" href={`https://discord.com/users/${request.member_id}`}
          target="_blank" rel="noopener noreferrer">Discord {request.member_id}</a>
        : <strong>Discord {request.member_id}</strong>}
      {expired ? <StatusMark label="Срок истёк" />
        : <StatusMark label={blocked ? "Есть действующая лицензия"
          : canAttach ? "Можно привязать лицензию" : "Ожидает одобрения"} tone="warning" />}
    </div>
    <dl className="tradehelper-history__facts">
      {/^[0-9]{6}$/.test(request.user_code) ? <div><dt>Код сверки</dt><dd><code>{request.user_code}</code></dd></div> : null}
      <div><dt>Подана</dt><dd><time dateTime={request.created_at}>{formatDate(request.created_at, true)}</time></dd></div>
      <div><dt>Заявка действует до</dt><dd><time dateTime={request.expires_at}>{formatDate(request.expires_at, true)}</time></dd></div>
    </dl>
    {blocked ? <Notice tone="warning">
      Попросите участника открыть новую ссылку из TradeHelper и войти в тот же аккаунт GOD, который он использовал при подключении TradeHelper.
      Если аккаунт верный, проверьте прежнюю лицензию.
    </Notice> : licenseId == null ? <form className="tradehelper-pairing-approve" onSubmit={approve}>
      <label className="support-field">Срок, дней
        <input name="duration_days" type="number" min={1} max={365} step={1} defaultValue={30} required disabled={pending || expired} />
      </label>
      <Button type="submit" disabled={pending || expired}>{pending ? "Одобряем…" : "Одобрить активацию"}</Button>
    </form> : canAttach ? <div className="tradehelper-pairing-attach">
      <Button type="button" variant="secondary" aria-expanded={confirming} disabled={pending}
        onClick={() => { setConfirmation(confirming ? null : offer); setError(null); }}>Привязать действующую лицензию</Button>
      {confirming ? <div className="tradehelper-pairing-attach__confirm">
        <p>Сверьте Discord <strong>{request.member_id}</strong> и код из карточки с окном TradeHelper участника. Срок лицензии сохранится.</p>
        <div className="support-actions">
          <Button type="button" disabled={pending} onClick={() => void submit({ kind: "attach", license_id: licenseId })}>
            {pending ? "Привязываем…" : "Подтвердить привязку"}
          </Button>
          <Button type="button" variant="secondary" disabled={pending} onClick={() => setConfirmation(null)}>Отмена</Button>
        </div>
      </div> : null}
    </div> : <Notice tone="error">Данные привязки изменились. Обновите заявки.</Notice>}
    {error ? <Notice tone="error">{error}</Notice> : null}
  </li>;
}

export function TradeHelperPairingQueue({ onApproved }: { onApproved: () => void }) {
  const [offsets, setOffsets] = useState([0]);
  const [feedback, setFeedback] = useState<PairingAction["kind"] | "stale" | null>(null);
  const offset = offsets.at(-1) ?? 0;
  const queue = useResource<PendingPairingsPage>(`${staffPairingsPath}?limit=20&offset=${offset}`, undefined, {
    pollIntervalMs: 10_000,
  });
  const [checkedAt, setCheckedAt] = useState<Date | null>(null);
  const next = queue.data?.next_offset;
  const hasNext = typeof next === "number" && Number.isSafeInteger(next) && next > offset;
  const items = queue.data?.items.filter(request => pairingIdPattern.test(request.request_id)) ?? [];
  useEffect(() => {
    if (queue.data && !queue.loading && !queue.error) setCheckedAt(new Date());
  }, [queue.data, queue.error, queue.loading]);

  function finishApproval(kind: PairingAction["kind"]) {
    setFeedback(kind);
    void queue.reload();
    onApproved();
  }

  function refreshStale() {
    setFeedback("stale");
    void queue.reload();
  }

  return <section className="support-panel tradehelper-pairing-queue" aria-labelledby="tradehelper-pairing-queue-title">
    <header className="support-panel__head tradehelper-pairing-queue__head">
      <div>
        <h2 id="tradehelper-pairing-queue-title">Заявки на активацию</h2>
        {queue.data && !queue.error ? <small className="muted">
          На странице: {items.length}{checkedAt ? <> · Проверено в <time dateTime={checkedAt.toISOString()}>
            {checkedAt.toLocaleTimeString("ru-RU")}</time></> : null}
        </small> : null}
      </div>
      <Button type="button" variant="secondary" disabled={queue.loading} onClick={() => void queue.reload()}>Обновить заявки</Button>
    </header>
    {feedback === "approve" ? <Notice tone="success">Заявка одобрена. TradeHelper подключится на компьютере участника.</Notice> : null}
    {feedback === "attach" ? <Notice tone="success">Лицензия привязана. Срок действия сохранён.</Notice> : null}
    {feedback === "stale" ? <Notice tone="error">Заявка или лицензия изменилась. Проверьте очередь перед повтором.</Notice> : null}
    {queue.error ? <ErrorState message={queue.error} onRetry={() => void queue.reload()} />
      : queue.loading && !queue.data ? <LoadingState label="Загружаем заявки TradeHelper" />
        : items.length ? <ul className="tradehelper-history__list">
          {items.map(request => <PairingRequest key={request.request_id} request={request} onApproved={finishApproval} onStale={refreshStale} />)}
        </ul> : <EmptyState title="Заявок пока нет">
          Участник открывает страницу GOD кнопкой в TradeHelper и подтверждает подключение в браузере.
          После этого заявка появится здесь автоматически.
        </EmptyState>}
    {!queue.error && (offsets.length > 1 || hasNext) ? <div className="support-actions support-pagination">
      <span>Страница {offsets.length}</span>
      <Button type="button" variant="secondary" disabled={queue.loading || offsets.length === 1}
        onClick={() => setOffsets(previous => previous.slice(0, -1))}>Предыдущие заявки</Button>
      <Button type="button" variant="secondary" disabled={queue.loading || !hasNext}
        onClick={() => { if (hasNext) setOffsets(previous => [...previous, next]); }}>Следующие заявки</Button>
    </div> : null}
  </section>;
}

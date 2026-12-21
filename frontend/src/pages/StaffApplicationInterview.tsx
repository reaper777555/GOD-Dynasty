import { useEffect, useRef, useState } from "react";
import { ApiError, apiRequest } from "../api/client";
import { Button, Notice } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate } from "../lib";
import type { ApplicationRecord } from "../types";

const deliveryLabels: Record<string, string> = {
  pending: "Ожидает отправки",
  checking: "Бот проверяет доставку",
  sent: "Доставлено",
  blocked: "Discord отклонил отправку",
  unavailable: "Недоступно",
  skipped: "Отправка не началась",
  uncertain: "Доставка не подтверждена",
};

const reasonLabels: Record<string, string> = {
  application_changed: "Заявка изменилась. Откройте актуальную карточку.",
  actor_access_changed: "У рекрутера изменились права на работу с заявкой.",
  voice_unavailable: "Войс удалён или больше не разрешён для обзвона.",
  voice_access_denied: "Кандидат не может подключиться к выбранному войсу.",
  applicant_unavailable: "Не удалось подтвердить кандидата на сервере Discord.",
  ticket_unavailable: "Закрытый тикет заявки недоступен.",
};

type InterviewReceipt = {
  id: string;
  status: "pending" | "finished" | "failed";
  queued_at: string;
  dm_delivery: string;
  ticket_delivery: string;
  reason: string | null;
};

type InterviewResponse = {
  ok: true;
  receipt: InterviewReceipt | null;
  channels?: { id: string; name: string }[];
};

export function StaffApplicationInterview({ application, onChanged, disabled }: {
  application: ApplicationRecord;
  onChanged: () => Promise<void>;
  disabled: boolean;
}) {
  const path = `/api/staff/applications/${encodeURIComponent(application.application_id)}/interview`;
  const [open, setOpen] = useState(false);
  const [voice, setVoice] = useState("");
  const [pending, setPending] = useState(false);
  const [sendError, setSendError] = useState<string | null>(null);
  const [saved, setSaved] = useState<InterviewReceipt | null>(null);
  const request = useRef<{ key: string; body: string } | null>(null);
  const options = useResource<InterviewResponse>(open ? `${path}?channels=1` : null, undefined, { live: false });
  const receiptId = saved?.id ?? options.data?.receipt?.id;
  const latest = useResource<InterviewResponse>(open && receiptId ? `${path}?receipt_id=${encodeURIComponent(receiptId)}` : null,
    undefined, { live: false, clearOnNotFound: true });
  const receipt = latest.data?.receipt ?? saved ?? options.data?.receipt;
  const reloadReceipt = latest.reload;
  const checking = open && !latest.error && receipt?.status === "pending";

  useEffect(() => {
    if (!checking || latest.loading) return;
    const timer = window.setTimeout(() => { void reloadReceipt(); }, 3000);
    return () => window.clearTimeout(timer);
  }, [checking, latest.loading, reloadReceipt]);

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (disabled || pending || !voice) return;
    const attempt = request.current ?? {
      key: crypto.randomUUID(),
      body: JSON.stringify({ voice_channel_id: voice, expected_version: application.version }),
    };
    request.current = attempt;
    setPending(true);
    setSendError(null);
    try {
      const result = await apiRequest<InterviewResponse>(path, {
        method: "POST", signal: AbortSignal.timeout(12_000),
        headers: { "Idempotency-Key": attempt.key }, body: attempt.body,
      });
      if (result.ok !== true || !result.receipt?.id) throw new Error("Сервер не подтвердил запрос.");
      request.current = null;
      setSaved(result.receipt);
      if (result.receipt.id === receiptId) void reloadReceipt();
    } catch (error) {
      if (error instanceof ApiError && error.status < 500 && ![408, 425, 429].includes(error.status)) {
        request.current = null;
        setSendError(error.message);
        if (error.status === 409) await Promise.all([options.reload(), onChanged()]);
      } else {
        setSendError("Не удалось подтвердить запрос. Повторите проверку той же отправки.");
      }
    } finally {
      setPending(false);
    }
  }

  const deliveryUncertain = receipt?.dm_delivery === "uncertain" || receipt?.ticket_delivery === "uncertain";
  return <details className="application-review__notes" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Вызвать на обзвон</summary>
    {open ? <>
      {options.error ? <Notice tone="error">{options.error} <Button type="button" variant="quiet" onClick={() => void options.reload()}>
        Обновить список</Button></Notice> : null}
      {latest.error ? <Notice tone="error">{latest.error} <Button type="button" variant="quiet" onClick={() => void reloadReceipt()}>
        Проверить доставку</Button></Notice> : null}
      {sendError ? <Notice tone="warning">{sendError}</Notice> : null}
      {receipt && !latest.error && !options.error ? <p role="status">
        Вызов от {formatDate(receipt.queued_at, true)}. Личка: {deliveryLabels[receipt.dm_delivery] ?? "—"}. Тикет: {deliveryLabels[receipt.ticket_delivery] ?? "—"}.
        {receipt.reason && reasonLabels[receipt.reason] ? ` ${reasonLabels[receipt.reason]}` : ""}
        {receipt.status === "failed" ? " Бот завершил проверку с ошибкой." : ""}
        {deliveryUncertain ? " Проверьте последнее приглашение в Discord." : ""}
      </p> : null}
      {options.data?.channels?.length ? <form className="review-fields" onSubmit={event => void submit(event)}>
        <label><span>Голосовой канал</span>
          <select value={voice} disabled={disabled || pending || Boolean(request.current) || receipt?.status === "pending"}
            onChange={event => setVoice(event.currentTarget.value)} required>
            <option value="">Выберите войс</option>
            {options.data.channels.map(channel => <option key={channel.id} value={channel.id}>{channel.name}</option>)}
          </select>
        </label>
        <div className="review-actions"><Button type="submit" variant="secondary"
          disabled={disabled || pending || !voice || Boolean(options.error || latest.error)
            || (!request.current && (receipt?.status === "pending" || deliveryUncertain))}>
          {pending ? "Отправляем…" : request.current ? "Повторить проверку" : receipt ? "Отправить новый вызов" : "Отправить приглашение"}
        </Button></div>
      </form> : options.loading ? <p role="status">Загружаем войсы…</p>
        : options.data?.channels ? <Notice>Разрешённых голосовых каналов нет.</Notice> : null}
    </> : null}
  </details>;
}

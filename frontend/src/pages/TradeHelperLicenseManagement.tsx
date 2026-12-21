import { useId, useRef, useState, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { Button, ErrorState, LoadingState, Notice, StatusMark } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate } from "../lib";

export const licensesPath = "/api/staff/tradehelper/licenses";

type LicenseManagement = {
  license_id: string;
  status: "active" | "expired" | "frozen" | "revoked";
  expires_at: string;
  frozen_at: string | null;
  activated_at: string | null;
  can_renew: boolean;
  allowed_actions?: ManagementAction[];
  revision: string;
};

const reasons = {
  customer_request: "Запрос пользователя",
  support_correction: "Исправление техподдержки",
  compensation: "Компенсация",
} as const;
type Reason = keyof typeof reasons;

const actions = {
  renew: { name: "Продлить", confirm: "Подтвердить продление", retry: "Повторить продление", pending: "Продлеваем…",
    reason: "Причина продления", success: "Лицензия продлена до", status: null },
  freeze: { name: "Заморозить", confirm: "Подтвердить заморозку", retry: "Повторить заморозку", pending: "Замораживаем…",
    reason: "Причина заморозки", success: "Лицензия заморожена.", status: "frozen" },
  unfreeze: { name: "Разморозить", confirm: "Подтвердить разморозку", retry: "Повторить разморозку", pending: "Размораживаем…",
    reason: "Причина разморозки", success: "Лицензия разморожена и действует до", status: "active" },
  revoke: { name: "Отозвать", confirm: "Подтвердить отзыв", retry: "Повторить отзыв", pending: "Отзываем…",
    reason: "Причина отзыва", success: "Лицензия отозвана.", status: "revoked" },
} as const;
type ManagementAction = keyof typeof actions;
type ManagementRequest = {
  request_id: string;
  expected_revision: string;
  reason_code: Reason;
} & ({ action: "renew"; duration_days: number } | { action: Exclude<ManagementAction, "renew"> });

type ManagementReceipt = {
  request_id: string;
  license_id: string;
  action: ManagementAction;
  previous_expires_at: string;
  expires_at: string;
  created_at: string;
  status?: "frozen" | "active" | "revoked";
};

const statuses = {
  active: { label: "Действует", tone: "success" },
  expired: { label: "Срок истёк", tone: "neutral" },
  frozen: { label: "Заморожена", tone: "warning" },
  revoked: { label: "Отозвана", tone: "danger" },
} as const;

export function TradeHelperLicenseManagement({ licenseId, onRenewed: onManaged }: {
  licenseId: string;
  onRenewed: () => void;
}) {
  const panelId = useId();
  const path = `${licensesPath}/${encodeURIComponent(licenseId)}/management`;
  const [open, setOpen] = useState(false);
  const management = useResource<LicenseManagement>(open ? path : null, undefined, { live: false });
  const sending = useRef(false);
  const [pending, setPending] = useState(false);
  const [days, setDays] = useState("30");
  const [preferred, setPreferred] = useState<ManagementAction>("renew");
  const [reason, setReason] = useState("");
  const [revokeConfirmed, setRevokeConfirmed] = useState(false);
  const [retry, setRetry] = useState<ManagementRequest | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [receipt, setReceipt] = useState<ManagementReceipt | null>(null);
  const current = management.data;
  const status = current && Object.hasOwn(statuses, current.status) && statuses[current.status];
  const valid = current?.license_id === licenseId && status && /^[0-9a-f]{64}$/.test(current.revision)
    && Number.isFinite(Date.parse(current.expires_at));
  const available: ManagementAction[] = current?.allowed_actions === undefined
    ? (current?.can_renew === true ? ["renew"] : [])
    : Array.isArray(current.allowed_actions) ? current.allowed_actions.filter(key => Object.hasOwn(actions, key)) : [];
  const action = retry?.action ?? (available.includes(preferred) ? preferred : available[0]);
  const selected = action ? actions[action] : null;

  function choose(next: ManagementAction) {
    if (next === action) return;
    setPreferred(next);
    setReason("");
    setRevokeConfirmed(false);
    setError(null);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending.current || management.loading || management.error || !valid) return;

    let operation = retry;
    if (!operation) {
      if (!action || !available.includes(action)) return;
      const duration = Number(days);
      if (action === "renew" && (!Number.isInteger(duration) || duration < 1 || duration > 365)) {
        setError("Укажите число дней от 1 до 365 и выберите причину.");
        return;
      }
      if (!Object.hasOwn(reasons, reason)) {
        setError("Выберите причину операции.");
        return;
      }
      if (action === "revoke" && !revokeConfirmed) return;
      const fields = { request_id: crypto.randomUUID(), expected_revision: current.revision, reason_code: reason as Reason };
      operation = action === "renew" ? { ...fields, action, duration_days: duration } : { ...fields, action };
    }

    sending.current = true;
    setPending(true);
    setError(null);
    setReceipt(null);
    try {
      const result = await apiRequest<ManagementReceipt>(path, {
        method: "POST",
        body: JSON.stringify(operation),
        headers: { "Idempotency-Key": operation.request_id },
      });
      if (result?.license_id !== licenseId || result.request_id !== operation.request_id || result.action !== operation.action
          || !Number.isFinite(Date.parse(result.expires_at))
          || (operation.action !== "renew" && result.status !== actions[operation.action].status)) {
        throw new Error("Invalid license receipt");
      }
      setRetry(null);
      setReceipt(result);
      setReason("");
      setRevokeConfirmed(false);
      onManaged();
      await management.reload();
    } catch (failure) {
      const code = failure instanceof ApiError ? failure.status : null;
      if (code === null || code >= 500 || code === 408 || code === 429) {
        setRetry(operation);
        setError("Не удалось получить результат. Повторите тот же запрос.");
      } else {
        setRetry(null);
        if (code === 409) {
          setRevokeConfirmed(false);
          setError("Проверьте актуальное состояние лицензии и подтвердите действие снова.");
          await management.reload();
        } else if (code === 401 || code === 403 || code === 404) {
          setError("Лицензия недоступна. Проверьте вход и право на управление лицензиями.");
          await management.reload();
        } else setError("Не удалось выполнить операцию. Проверьте параметры запроса.");
      }
    } finally {
      sending.current = false;
      setPending(false);
    }
  }

  return <div className="tradehelper-management">
    <Button type="button" variant="secondary" aria-expanded={open} aria-controls={panelId} disabled={pending}
      onClick={() => setOpen(value => !value)}>{open ? "Скрыть управление" : "Управление"}</Button>
    <section id={panelId} aria-label="Управление лицензией" className="tradehelper-management__panel" hidden={!open}>
      {open ? <>
        {receipt ? <Notice tone="success">{actions[receipt.action].success}
          {receipt.action === "renew" || receipt.action === "unfreeze" ? <>
            {" "}<time dateTime={receipt.expires_at}>{formatDate(receipt.expires_at, true)}</time>.
          </> : null}</Notice> : null}
        {error ? <Notice tone="error">{error}</Notice> : null}
        {management.loading ? <LoadingState label="Проверяем состояние лицензии" />
          : management.error ? <ErrorState message={management.error} onRetry={() => void management.reload()} />
            : !valid ? <ErrorState message="Не удалось проверить состояние лицензии." onRetry={() => void management.reload()} />
              : <>
                <div className="tradehelper-management__state">
                  <StatusMark {...status} />
                  {current.status === "frozen" && current.frozen_at
                    ? <span>Заморожена с <time dateTime={current.frozen_at}>{formatDate(current.frozen_at, true)}</time></span>
                    : <span>Срок до <time dateTime={current.expires_at}>{formatDate(current.expires_at, true)}</time></span>}
                </div>
                {available.length > 1 && !retry ? <div className="tradehelper-management__actions" role="group" aria-label="Действия с лицензией">
                  {available.map(key => <Button key={key} type="button" aria-pressed={key === action}
                    variant={key === action ? "primary" : "secondary"} disabled={pending}
                    onClick={() => choose(key)}>{actions[key].name}</Button>)}
                </div> : null}
                {selected ? <form className="tradehelper-management__form" onSubmit={submit}>
                  {action === "renew" ? <label className="support-field">Дней продления
                    <input name="duration_days" type="number" min={1} max={365} step={1} value={days} required
                      disabled={pending || Boolean(retry)} onChange={event => setDays(event.currentTarget.value)} />
                  </label> : null}
                  <label className="support-field">{selected.reason}
                    <select name="reason_code" value={reason} required disabled={pending || Boolean(retry)}
                      onChange={event => setReason(event.currentTarget.value)}>
                      <option value="">Выберите причину</option>
                      {Object.entries(reasons).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                    </select>
                  </label>
                  {action === "revoke" ? <div className="tradehelper-management__confirmation">
                    <p>Доступ прекратится при следующей онлайн-проверке.</p>
                    <label><input type="checkbox" checked={revokeConfirmed} required disabled={pending || Boolean(retry)}
                      onChange={event => setRevokeConfirmed(event.currentTarget.checked)} />Подтверждаю отзыв лицензии</label>
                  </div> : null}
                  <Button type="submit" variant={action === "revoke" ? "danger" : "primary"}
                    disabled={pending || (action === "revoke" && !revokeConfirmed && !retry)}>
                    {pending ? selected.pending : retry ? selected.retry : selected.confirm}
                  </Button>
                </form> : <p>{current.allowed_actions ? "Действия сейчас недоступны." : "Продление сейчас недоступно."}</p>}
              </>}
      </> : null}
    </section>
  </div>;
}

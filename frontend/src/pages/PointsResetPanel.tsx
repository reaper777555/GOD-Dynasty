import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { Button, LoadingState, Notice } from "../components/ui";
import { formatNumber, getErrorMessage } from "../lib";
import { createTaskSubmissionStore, isUncertainTaskRequest, taskSubmissionRequest } from "./taskSubmissions";
import "./points-reset.css";

type PointsResetLedger = "score" | "wallet";
type PointsResetScope = "member" | "family";

const ledgerLabels: Record<PointsResetLedger, string> = {
  score: "Баллы активности",
  wallet: "Баллы для бонусов",
};

type ResetEffect = {
  scope: PointsResetScope;
  ledger: PointsResetLedger;
  user_id: string | null;
  member_count: number;
  affected_count: number;
  total: number;
};
type ResetSelection = { scope: PointsResetScope; ledger: PointsResetLedger; user_id?: string };
type ResetPreview = ResetEffect & { revision: string };
type ResetCommit = ResetSelection & { reason: string; expected_revision: string };

const resetPath = "/api/staff/adjustments/reset";
const resetSubmissions = createTaskSubmissionStore<ResetCommit, ResetEffect>({
  namespace: "reset",
  isUncertain: error => !(error instanceof ApiError && error.status === 409) && isUncertainTaskRequest(error),
});

function readResetEffect(value: ResetEffect | null | undefined): ResetEffect {
  if (!value || (value.scope !== "member" && value.scope !== "family") || (value.ledger !== "score" && value.ledger !== "wallet") ||
    (value.scope === "member" ? !/^[1-9]\d{14,19}$/.test(value.user_id ?? "") : value.user_id !== null) ||
    ![value.member_count, value.affected_count, value.total].every(count => Number.isSafeInteger(count) && count >= 0) ||
    value.affected_count > value.member_count) {
    throw new Error("Сервер не подтвердил результат сброса.");
  }
  return value;
}

function ResetEffectSummary({ effect }: { effect: ResetEffect }) {
  return <dl className="points-reset__effect">
    <div><dt>Кого затрагивает</dt><dd>{effect.scope === "family" ? `Семья GOD · ${formatNumber(effect.member_count)} в составе` : `Discord ID ${effect.user_id}`}</dd></div>
    <div><dt>Что обнуляется</dt><dd>{ledgerLabels[effect.ledger]}</dd></div>
    <div><dt>Участников с баллами</dt><dd>{formatNumber(effect.affected_count)}</dd></div>
    <div><dt>Баллов к списанию</dt><dd>{formatNumber(effect.total)}</dd></div>
  </dl>;
}

export function PointsResetPanel({ actorId, canResetFamily, refresh }: {
  actorId: string;
  canResetFamily: boolean;
  refresh: () => Promise<void>;
}) {
  const attempt = useSyncExternalStore(resetSubmissions.subscribe, () => resetSubmissions.get(actorId));
  const request = taskSubmissionRequest(attempt);
  const recoverable = attempt?.state === "recoverable";
  const checking = attempt?.state === "checking";
  const sending = request?.state === "sending";
  const unconfirmed = request?.state === "unconfirmed";
  const [expanded, setExpanded] = useState(Boolean(attempt));
  const [scope, setScope] = useState<PointsResetScope | "">("");
  const [ledger, setLedger] = useState<PointsResetLedger | "">("");
  const [userId, setUserId] = useState("");
  const [reason, setReason] = useState("");
  const [accepted, setAccepted] = useState(false);
  const [loadingPreview, setLoadingPreview] = useState(false);
  const [preview, setPreview] = useState<ResetPreview | null>(null);
  const [result, setResult] = useState<ResetEffect | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [missingReceipt, setMissingReceipt] = useState<string | null>(null);
  const previewInFlight = useRef(false);
  const previewHeading = useRef<HTMLHeadingElement>(null);

  const checkReceipt = useCallback(async () => {
    setError(null);
    setMissingReceipt(null);
    const failure = await resetSubmissions.recover(actorId, async key => {
      const response = await apiRequest<{ ok: true; reset: ResetEffect | null }>(resetPath + "/receipt", {
        headers: { "Idempotency-Key": key }, signal: AbortSignal.timeout(8_000),
      });
      if (response?.ok === true && response.reset === null) {
        setMissingReceipt(key);
        return null;
      }
      return readResetEffect(response?.ok === true ? response.reset : undefined);
    });
    if (failure) {
      if (failure.error instanceof ApiError && [401, 403].includes(failure.error.status)) void refresh();
      setError(getErrorMessage(failure.error));
    }
  }, [actorId, refresh]);

  useEffect(() => {
    if (resetSubmissions.get(actorId)?.state === "recoverable") void checkReceipt();
  }, [actorId, checkReceipt]);
  useEffect(() => {
    if (attempt?.state !== "confirmed" || !resetSubmissions.consume(actorId, attempt)) return;
    setResult(attempt.result);
    setPreview(null);
    setScope("");
    setLedger("");
    setUserId("");
    setReason("");
    setAccepted(false);
    setMissingReceipt(null);
    setExpanded(true);
    void refresh();
  }, [actorId, attempt, refresh]);
  useEffect(() => {
    if (preview) previewHeading.current?.focus({ preventScroll: true });
  }, [preview]);

  function editSelection() {
    setPreview(null);
    setAccepted(false);
    setError(null);
  }

  async function loadPreview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!scope || !ledger || (scope === "family" && !canResetFamily) || previewInFlight.current || resetSubmissions.get(actorId)) return;
    const selection: ResetSelection = { scope, ledger, ...(scope === "member" ? { user_id: userId.trim() } : {}) };
    previewInFlight.current = true;
    setLoadingPreview(true);
    setAccepted(false);
    setError(null);
    setResult(null);
    try {
      const response = await apiRequest<{ ok: true; preview: ResetPreview }>(resetPath + "/preview", {
        method: "POST", body: JSON.stringify(selection), signal: AbortSignal.timeout(12_000),
      });
      const next = response?.ok === true ? response.preview : undefined;
      readResetEffect(next);
      if (!next || next.scope !== selection.scope || next.ledger !== selection.ledger || next.user_id !== (selection.user_id ?? null) ||
        !/^[a-f0-9]{64}$/.test(next.revision)) {
        throw new Error("Сервер не подтвердил выбранных участников и баланс.");
      }
      setPreview(next);
    } catch (failure) {
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) void refresh();
      setError(getErrorMessage(failure));
    } finally {
      previewInFlight.current = false;
      setLoadingPreview(false);
    }
  }

  async function commit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending || checking || recoverable || (request?.payload.scope === "family" && !canResetFamily)) return;
    const payload = request?.payload ?? (preview && preview.affected_count > 0 && accepted && reason.trim() &&
      (preview.scope !== "family" || canResetFamily) ? {
        scope: preview.scope,
        ledger: preview.ledger,
        ...(preview.user_id === null ? {} : { user_id: preview.user_id }),
        reason: reason.trim(),
        expected_revision: preview.revision,
      } : null);
    if (!payload) return;
    setError(null);
    setMissingReceipt(null);
    const failure = await resetSubmissions.send(actorId, payload, [], async submission => {
      const response = await apiRequest<{ ok: true; reset: ResetEffect }>(resetPath, {
        method: "POST", headers: { "Idempotency-Key": submission.key }, body: JSON.stringify(submission.payload),
        signal: AbortSignal.timeout(20_000),
      });
      return readResetEffect(response?.ok === true ? response.reset : undefined);
    });
    if (!failure) return;
    if (failure.error instanceof ApiError && [401, 403].includes(failure.error.status)) void refresh();
    if (failure.error instanceof ApiError && failure.error.status === 409) {
      if (failure.uncertain) {
        void checkReceipt();
        return;
      }
      editSelection();
      setError("Данные изменились. Проверьте новый предпросмотр перед сбросом.");
    } else if (!failure.uncertain) {
      setError(getErrorMessage(failure.error));
    }
  }

  function startNewPreview() {
    if (!missingReceipt || !resetSubmissions.discardUnconfirmed(actorId, missingReceipt)) return;
    setMissingReceipt(null);
    editSelection();
  }

  return <details className="panel points-reset" open={expanded} onToggle={event => setExpanded(event.currentTarget.open)}>
    <summary className="points-reset__toggle">Сброс баллов</summary>
    {expanded ? <div className="stack-form">
      {result ? <Notice tone="success">Сброс завершён. {ledgerLabels[result.ledger]}. {result.scope === "family" ? "Семья GOD." : `Discord ID ${result.user_id}.`} Списано {formatNumber(result.total)} баллов. Участников с изменённым балансом — {formatNumber(result.affected_count)}.</Notice> : null}
      {error ? <Notice tone="error">{error}</Notice> : null}
      {checking ? <LoadingState label="Проверяем результат сброса" /> : null}
      {unconfirmed || recoverable ? <>
        <Notice tone="warning">Результат сброса пока не подтверждён. {unconfirmed ? "Проверьте результат или повторите тот же запрос." : "Сверьте его с сервером перед новой операцией."}</Notice>
        <form className="form-button-row" onSubmit={event => void commit(event)}>
          <Button type="button" variant="secondary" onClick={() => void checkReceipt()}>Проверить результат сброса</Button>
          {unconfirmed && (request.payload.scope !== "family" || canResetFamily) ? <Button variant="danger" type="submit">Повторить сброс</Button> : null}
          {missingReceipt ? <Button type="button" variant="quiet" onClick={startNewPreview}>Новый предпросмотр</Button> : null}
        </form>
      </> : null}
      {sending ? <LoadingState label="Сохраняем сброс баллов" /> : null}
      {!attempt && !preview ? <form className="stack-form" aria-busy={loadingPreview} onSubmit={event => void loadPreview(event)}>
        <label><span>Кого затронет сброс</span><select required value={scope} disabled={loadingPreview}
          onChange={event => setScope(event.target.value as PointsResetScope | "")}>
          <option value="">Выберите участников</option><option value="member">Один участник</option>
          {canResetFamily ? <option value="family">Вся семья GOD</option> : null}
        </select></label>
        {scope === "member" ? <label><span>Discord ID для сброса</span><input required inputMode="numeric" pattern="[1-9][0-9]{14,19}"
          maxLength={20} disabled={loadingPreview} value={userId} onChange={event => setUserId(event.target.value)} /></label> : null}
        <label><span>Баланс для сброса</span><select required value={ledger} disabled={loadingPreview}
          onChange={event => setLedger(event.target.value as PointsResetLedger | "")}>
          <option value="">Выберите баланс</option><option value="score">Баллы активности — общий счёт</option>
          <option value="wallet">Баллы для бонусов — кошелёк</option>
        </select></label>
        <div className="form-button-row"><Button variant="secondary" type="submit" disabled={loadingPreview || !scope || !ledger || (scope === "member" && !/^[1-9]\d{14,19}$/.test(userId))}>
          {loadingPreview ? "Рассчитываем…" : "Показать, что изменится"}
        </Button></div>
      </form> : null}
      {!attempt && preview ? <form className="stack-form" onSubmit={event => void commit(event)}>
        <h2 ref={previewHeading} tabIndex={-1}>Предпросмотр сброса</h2>
        <ResetEffectSummary effect={preview} />
        {preview.affected_count > 0 ? <>
          <p>История начислений сохранится. Остаток на выбранном балансе станет нулевым.</p>
          <label><span>Причина сброса</span><textarea required maxLength={300} rows={3} value={reason}
            onChange={event => setReason(event.target.value)} /></label>
          <label className="check-field"><input type="checkbox" required checked={accepted} onChange={event => setAccepted(event.target.checked)} />
            <span>Я проверил участников, выбранный баланс и сумму</span></label>
        </> : <Notice>У выбранных участников нет баллов для списания.</Notice>}
        <div className="form-button-row">
          {preview.affected_count > 0 ? <Button variant="danger" type="submit" disabled={!accepted || !reason.trim() || (preview.scope === "family" && !canResetFamily)}>
            {preview.scope === "family" ? "Сбросить баллы всей семье" : "Сбросить баллы участника"}
          </Button> : null}
          <Button variant="secondary" type="button" onClick={editSelection}>Изменить выбор</Button>
        </div>
      </form> : null}
    </div> : null}
  </details>;
}

import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { useAuth } from "../auth";
import { Button, ErrorState, LoadingState, Notice } from "../components/ui";
import { useResource } from "../hooks";
import { formatNumber, getErrorMessage } from "../lib";
import { isUncertainTaskRequest } from "./taskSubmissions";
import "./application-cooldown.css";

type CooldownPolicy = { enabled: boolean; duration_hours: number; revision: string };
type CooldownResponse = { ok: true; cooldown: CooldownPolicy };
type CooldownDraft = { enabled: boolean; hours: string };
type CooldownIntent = { body: string; key: string };

const cooldownPath = "/api/staff/applications/cooldown";
const maxCooldownHours = 8760;
const russianDayForm = new Intl.PluralRules("ru-RU");

function cooldownDuration(hours: number) {
  if (hours % 24 !== 0) return `${formatNumber(hours)} ч`;
  const days = hours / 24;
  const form = russianDayForm.select(days);
  return `${formatNumber(days)} ${form === "one" ? "день" : form === "few" ? "дня" : "дней"} (${formatNumber(hours)} ч)`;
}

function isCooldownPolicy(value: CooldownPolicy | undefined): value is CooldownPolicy {
  return Boolean(value && typeof value.enabled === "boolean" && /^[a-f0-9]{64}$/.test(value.revision) &&
    Number.isInteger(value.duration_hours) && value.duration_hours >= 1 && value.duration_hours <= maxCooldownHours);
}

function readCooldown(response: CooldownResponse) {
  if (response?.ok !== true || !isCooldownPolicy(response.cooldown)) {
    throw new Error("Сервер не подтвердил настройки повторной подачи.");
  }
  return response.cooldown;
}

function CooldownDialog({ onClose, refresh }: { onClose: () => void; refresh: () => Promise<void> }) {
  const resource = useResource<CooldownResponse>(cooldownPath, undefined, { live: false });
  const [current, setCurrent] = useState<CooldownPolicy | null>(null);
  const [draft, setDraft] = useState<CooldownDraft | null>(null);
  const [pending, setPending] = useState<"save" | "reload" | null>(null);
  const [intent, setIntent] = useState<CooldownIntent | null>(null);
  const [conflict, setConflict] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const inFlight = useRef(false);
  const policy = current ?? (resource.data?.ok && isCooldownPolicy(resource.data.cooldown) ? resource.data.cooldown : null);

  useEffect(() => {
    const element = dialog.current;
    if (!element || element.open) return;
    if (element.showModal) element.showModal();
    else element.open = true;
    heading.current?.focus({ preventScroll: true });
  }, []);

  const enabled = draft?.enabled ?? policy?.enabled ?? false;
  const hours = enabled && draft ? draft.hours : String(policy?.duration_hours ?? "");
  const duration = Number(hours);
  const validHours = Number.isInteger(duration) && duration >= 1 && duration <= maxCooldownHours;
  const changed = policy && (enabled !== policy.enabled || duration !== policy.duration_hours);
  const locked = Boolean(pending || intent);

  function change(next: Partial<CooldownDraft>) {
    setDraft({ enabled, hours: draft?.hours ?? hours, ...next });
    setSaved(false);
  }

  async function reloadPolicy() {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending("reload");
    setError(null);
    try {
      const response = await apiRequest<CooldownResponse>(cooldownPath, { signal: AbortSignal.timeout(8_000) });
      setCurrent(readCooldown(response));
      setConflict(false);
    } catch (failure) {
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) void refresh();
      setError(getErrorMessage(failure));
    } finally {
      inFlight.current = false;
      setPending(null);
    }
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!policy || inFlight.current || conflict || (!intent && (!changed || !validHours))) return;
    const request = intent ?? {
      body: JSON.stringify({ enabled, duration_hours: duration, expected_revision: policy.revision }),
      key: crypto.randomUUID(),
    };
    inFlight.current = true;
    setPending("save");
    setError(null);
    setSaved(false);
    try {
      const response = await apiRequest<CooldownResponse>(cooldownPath, {
        method: "PUT", body: request.body, headers: { "Idempotency-Key": request.key }, signal: AbortSignal.timeout(12_000),
      });
      setCurrent(readCooldown(response));
      setDraft(null);
      setIntent(null);
      setSaved(true);
    } catch (failure) {
      if (failure instanceof ApiError && [401, 403].includes(failure.status)) void refresh();
      if (failure instanceof ApiError && failure.status === 409) {
        setConflict(true);
        setIntent(null);
      } else if (isUncertainTaskRequest(failure)) {
        setIntent(request);
      } else {
        setIntent(null);
        setError(getErrorMessage(failure));
      }
    } finally {
      inFlight.current = false;
      setPending(null);
    }
  }

  return <dialog ref={dialog} className="application-cooldown-dialog" aria-labelledby="application-cooldown-title" onClose={onClose}
    onCancel={event => { if (pending) event.preventDefault(); }}>
    <h2 id="application-cooldown-title" className="application-cooldown-dialog__heading" ref={heading} tabIndex={-1}>Повторная подача после отказа</h2>
    {!policy && resource.loading ? <LoadingState label="Загружаем правило" /> : null}
    {!policy && (resource.error || resource.data) ? <ErrorState message={resource.error ?? "Сервер вернул неполные настройки."}
      onRetry={() => void resource.reload()} /> : null}
    <form className="stack-form" aria-busy={Boolean(pending)} onSubmit={event => void save(event)}>
      {policy ? <>
        <p className="application-cooldown-dialog__status">{policy.enabled ? `Сейчас действует ожидание ${cooldownDuration(policy.duration_hours)}.` :
          `Повторная подача после отказа доступна сразу. Сохранённый срок — ${cooldownDuration(policy.duration_hours)}.`}</p>
        <label className="check-field"><input type="checkbox" checked={enabled} disabled={locked} onChange={event => change({ enabled: event.target.checked })} />
          <span>Ограничивать повторную подачу</span></label>
        <div>
          <label><span>Время ожидания, часов</span><input type="number" required min={1} max={maxCooldownHours} step={1} value={hours}
            disabled={locked || !enabled} onChange={event => change({ hours: event.target.value })} aria-describedby="application-cooldown-duration" /></label>
          <small id="application-cooldown-duration">24 часа — 1 день. Срок считается от даты отказа.</small>
        </div>
        {conflict ? <Notice tone="warning">Правило изменилось. Ваш ввод остался в форме. Загрузите действующее правило перед сохранением.</Notice> : null}
        {intent ? <Notice tone="warning">Сохранение пока не подтверждено. Повторите тот же запрос.</Notice> : null}
        {saved ? <Notice tone="success">Правило повторной подачи сохранено.</Notice> : null}
      </> : null}
      {error ? <Notice tone="error">{error}</Notice> : null}
      <div className="form-button-row">
        {policy ? <Button type="submit" disabled={Boolean(pending || conflict || (!intent && (!changed || !validHours)))}>
          {pending === "save" ? "Сохраняем…" : intent ? "Повторить сохранение" : "Сохранить правило"}
        </Button> : null}
        {conflict ? <Button type="button" variant="secondary" disabled={Boolean(pending)} onClick={() => void reloadPolicy()}>
          {pending === "reload" ? "Загружаем…" : "Загрузить действующее правило"}
        </Button> : null}
        <Button type="button" variant="quiet" disabled={Boolean(pending)} onClick={() => {
          if (dialog.current?.close) dialog.current.close();
          else onClose();
        }}>Закрыть</Button>
      </div>
    </form>
  </dialog>;
}

export function ApplicationCooldownSettings() {
  const { me, refresh } = useAuth();
  const [open, setOpen] = useState(false);
  if (!me?.permissions.application_cooldown_admin) return null;
  return <>
    <Button type="button" variant="quiet" aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(true)}>Повторная подача</Button>
    {open ? <CooldownDialog onClose={() => setOpen(false)} refresh={refresh} /> : null}
  </>;
}

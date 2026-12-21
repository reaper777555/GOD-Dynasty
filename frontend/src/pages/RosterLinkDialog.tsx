import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { Button, Notice } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate, getErrorMessage } from "../lib";

const endpoint = "/api/admin/majestic-roster-links";
const memberSupportPath = "/dashboard/support?category=static_id";
const discordIdPattern = /^[1-9]\d{14,19}$/;
const ticketIdPattern = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const requestTimeoutMs = 12_000;
const reasons: Record<string, string> = {
  actor_access_changed: "Доступ к управлению составом изменился.",
  target_left_discord: "Участник вышел с сервера Discord.",
  discord_membership_changed: "Участник повторно вошёл в Discord. Проверьте его аккаунт ещё раз.",
  family_role_unavailable: "Роль FQ недоступна на сервере Discord.",
  discord_role_permission_denied: "Discord не разрешил боту выдать роль FQ.",
  role_grant_disabled: "Выдача роли FQ сейчас отключена.",
  binding_or_source_changed: "Связь или состав Majestic изменились. Проверьте данные заново.",
  verification_unconfirmed: "Не удалось подтвердить выдачу роли FQ. Нужна ручная проверка роли в Discord.",
};

type Preview = {
  static_id: string;
  character_name: string;
  discord_user_id: string;
  discord_name: string;
  discord_joined_at: string;
  has_family_role: boolean;
  primary_static_id?: string | null;
};
type Link = {
  id: string;
  status: "pending" | "linked" | "failed";
  reason: string | null;
  character_kind?: "primary" | "secondary";
  nickname_status?: "pending" | "synced" | "blocked" | null;
};
type LinkResponse = { ok: true; link: Link };
type ConfirmedIntent = Readonly<{ key: string; body: string }>;
type LegacyIdentityConflict = { ticketId?: string; canReview: boolean; reviewIntent?: ConfirmedIntent; reviewError?: string };

function isTicketId(value: unknown): value is string {
  return typeof value === "string" && ticketIdPattern.test(value);
}

async function withDeadline<T>(controller: AbortController, message: string, send: () => Promise<T>): Promise<T> {
  let onAbort!: () => void;
  const interrupted = new Promise<never>((_, reject) => {
    onAbort = () => reject(controller.signal.reason);
    controller.signal.addEventListener("abort", onAbort, { once: true });
  });
  const timeout = window.setTimeout(() => controller.abort(new Error(message)), requestTimeoutMs);
  try {
    return await Promise.race([interrupted, send()]);
  } finally {
    window.clearTimeout(timeout);
    controller.signal.removeEventListener("abort", onAbort);
  }
}

function IdentityConflictActions({ conflict, busy, available, onOpenReview }: {
  conflict: LegacyIdentityConflict;
  busy: boolean;
  available: boolean;
  onOpenReview: () => void;
}) {
  const [shareStatus, setShareStatus] = useState<"ready" | "copied" | "manual">("ready");
  const memberLink = new URL(memberSupportPath, window.location.origin).href;

  async function copyMemberLink() {
    try {
      await navigator.clipboard.writeText(memberLink);
      setShareStatus("copied");
    } catch {
      setShareStatus("manual");
    }
  }

  return <>
    <Notice tone="error">
      <strong>У Discord-аккаунта есть спорная привязка.</strong>{" "}
      {conflict.ticketId ? "Откройте обращение. Когда руководство подтвердит Static ID, проверьте аккаунт снова."
        : conflict.canReview ? "Откройте проверку Static ID. Решение по привязке принимается в обращении."
        : "Передайте ссылку участнику. Попросите его открыть обращение по Static ID и сообщить номер руководству."}
    </Notice>
    <div className="majestic-roster-link__actions">
      {conflict.ticketId ? <a className="button button--secondary" href={`/staff/support/${conflict.ticketId}`}
          target="_blank" rel="noopener">Открыть обращение</a> : conflict.canReview ?
        <Button type="button" disabled={busy || (!available && !conflict.reviewIntent)} onClick={onOpenReview}>
          {busy ? "Открываем проверку…" : conflict.reviewIntent ? "Повторить открытие проверки" : "Открыть проверку"}
        </Button> : null}
      <Button type="button" variant="secondary" onClick={() => void copyMemberLink()}>Скопировать ссылку для участника</Button>
    </div>
    {conflict.reviewError ? <Notice tone="warning">{conflict.reviewError}</Notice> : null}
    {shareStatus === "copied" ? <p role="status" className="majestic-roster-link__hint">Ссылка скопирована.</p> : null}
    {shareStatus === "manual" ? <label className="majestic-roster-link__field">Ссылка для участника
      <input autoFocus readOnly value={memberLink} onFocus={event => event.currentTarget.select()} />
    </label> : null}
  </>;
}

export function RosterLinkDialog({ member, available, receiptId, canLinkSecondary = false, onClose, onLinked }: {
  member: { name: string; static_id: string };
  available: boolean;
  receiptId?: string;
  canLinkSecondary?: boolean;
  onClose: () => void;
  onLinked: () => void;
}) {
  const title = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const field = useRef<HTMLInputElement>(null);
  const request = useRef<AbortController | null>(null);
  const [discordId, setDiscordId] = useState("");
  const [preview, setPreview] = useState<{ account: Preview; key: string } | null>(null);
  const [intent, setIntent] = useState<ConfirmedIntent | null>(null);
  const [link, setLink] = useState<Link | null>(null);
  const [viewingReceipt, setViewingReceipt] = useState(Boolean(receiptId));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | LegacyIdentityConflict | null>(null);
  const conflict = typeof error === "object" ? error : null;
  const primaryStaticId = preview?.account.primary_static_id;
  const canSubmit = !viewingReceipt && !conflict?.reviewIntent && (!primaryStaticId || canLinkSecondary)
    && Boolean(intent || (available && discordIdPattern.test(discordId.trim())));
  const secondaryLink = link?.character_kind ? link.character_kind === "secondary" : Boolean(primaryStaticId);
  const waiting = link?.status === "pending" || (!secondaryLink && link?.status === "linked" && link.nickname_status === "pending");
  const lookupId = viewingReceipt && !link ? receiptId : waiting ? link?.id : undefined;
  const status = useResource<LinkResponse>(lookupId ? `${endpoint}/${encodeURIComponent(lookupId)}` : null,
    undefined, { pollIntervalMs: 3000 });
  const statusError = status.error || (status.data && status.data.link?.id !== lookupId
    ? "Не удалось подтвердить статус привязки. Повторите проверку." : null);

  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) {
      if (element.showModal) element.showModal();
      else element.open = true;
      field.current?.focus();
    }
    return () => {
      const pending = request.current;
      request.current = null;
      pending?.abort();
    };
  }, []);

  useEffect(() => {
    const updated = status.data?.link;
    if (updated && updated.id === lookupId) setLink(updated);
  }, [status.data, lookupId]);

  useEffect(() => {
    if (link?.status === "linked") onLinked();
  }, [link?.status, onLinked]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit || link || request.current) return;
    const userId = discordId.trim();
    const payload = { static_id: member.static_id, discord_user_id: userId };
    const kind = primaryStaticId ? { character_kind: "secondary", primary_static_id: primaryStaticId }
      : { character_kind: "primary" };
    const confirmation = intent ?? (preview ? {
      key: preview.key,
      body: JSON.stringify({ ...payload, discord_joined_at: preview.account.discord_joined_at, ...kind }),
    } : null);
    if (confirmation && !intent) setIntent(confirmation);
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError(null);
    try {
      if (confirmation) {
        const result = await withDeadline(controller, "Ответ на подтверждение задержался. Повторите подтверждение этой привязки.",
          () => apiRequest<LinkResponse>(endpoint, {
            method: "POST", signal: controller.signal, headers: { "Idempotency-Key": confirmation.key },
            body: confirmation.body,
          }));
        if (request.current === controller) setLink(result.link);
      } else {
        const account = await withDeadline(controller, "Проверка аккаунта занимает слишком долго. Попробуйте ещё раз.",
          () => apiRequest<Preview>(`${endpoint}/preview`, {
            method: "POST", signal: controller.signal, body: JSON.stringify(payload),
          }));
        if (account.static_id !== member.static_id || account.discord_user_id !== userId
          || !account.character_name || !account.discord_name || !Number.isFinite(Date.parse(account.discord_joined_at))
          || typeof account.has_family_role !== "boolean"
          || (account.primary_static_id != null && (typeof account.primary_static_id !== "string"
            || !/^[1-9]\d{0,9}$/.test(account.primary_static_id) || account.primary_static_id === member.static_id))) {
          throw new Error("Ответ о профиле Discord не удалось подтвердить. Выполните проверку ещё раз.");
        }
        if (request.current === controller) setPreview({ account, key: crypto.randomUUID() });
      }
    } catch (failure) {
      if (request.current === controller) {
        if (failure instanceof ApiError && failure.status === 409 && failure.payload?.code === "legacy_identity_conflict") {
          const ticketId = failure.payload.ticket_id;
          setPreview(null);
          setIntent(null);
          setError({ ticketId: isTicketId(ticketId) ? ticketId : undefined,
            canReview: failure.payload.eligible_staff_review === true });
        } else {
          setError(getErrorMessage(failure));
        }
      }
    } finally {
      if (request.current === controller) {
        request.current = null;
        setBusy(false);
      }
    }
  }

  async function openReview() {
    if (request.current || !conflict?.canReview || conflict.ticketId || (!available && !conflict.reviewIntent)) return;
    const review = conflict.reviewIntent ?? {
      key: crypto.randomUUID(), body: JSON.stringify({ static_id: member.static_id, discord_user_id: discordId.trim() }),
    };
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError({ ...conflict, reviewError: undefined });
    try {
      const result = await withDeadline(controller, "Ответ на открытие проверки задержался.",
        () => apiRequest<{ ok: true; ticket_id: string }>(`${endpoint}/legacy-review`, {
          method: "POST", signal: controller.signal, headers: { "Idempotency-Key": review.key }, body: review.body,
        }));
      if (result?.ok !== true || !isTicketId(result.ticket_id)) throw new Error("Не удалось подтвердить обращение.");
      if (request.current === controller) setError({ ticketId: result.ticket_id, canReview: false });
    } catch (failure) {
      if (request.current === controller) {
        const rejected = failure instanceof ApiError && [400, 401, 403, 404, 409, 422].includes(failure.status);
        setError({ ...conflict, canReview: !rejected, reviewIntent: rejected ? undefined : review,
          reviewError: rejected ? getErrorMessage(failure) : "Не удалось подтвердить открытие проверки. Повторите запрос." });
      }
    } finally {
      if (request.current === controller) {
        request.current = null;
        setBusy(false);
      }
    }
  }

  function close() {
    if (dialog.current?.close) dialog.current.close();
    else onClose();
  }

  function restartLink() {
    setViewingReceipt(false);
    setLink(null);
    setPreview(null);
    setIntent(null);
    setError(null);
  }

  return <dialog ref={dialog} className="majestic-roster-link" aria-labelledby={title}
    onCancel={event => { if (busy) event.preventDefault(); }} onClose={onClose}>
    <form className="majestic-roster-link__form" onSubmit={submit}>
      <h2 id={title}>{viewingReceipt ? "Статус привязки" : "Привязать Discord"}</h2>
      <p><bdi>{preview?.account.character_name ?? member.name}</bdi> · #{member.static_id}</p>
      {viewingReceipt && !link
        ? status.loading ? <p role="status">Загружаем статус привязки…</p> : null
        : !link ? <>
        {!available && !intent ? <Notice tone="warning">Состав изменился. Проверьте запись участника перед привязкой.</Notice> : null}
        <label className="majestic-roster-link__field">ID пользователя Discord
          <input ref={field} value={discordId} type="text" inputMode="numeric" autoComplete="off" maxLength={20}
            disabled={busy || Boolean(preview || conflict?.reviewIntent) || !available} required
            onChange={event => { setDiscordId(event.currentTarget.value); setError(null); }} />
        </label>
        {preview ? <dl className="majestic-roster-link__account">
          <div><dt>Аккаунт Discord</dt><dd><a href={`https://discord.com/users/${preview.account.discord_user_id}`}
              target="_blank" rel="noreferrer"><bdi>{preview.account.discord_name}</bdi></a></dd></div>
          <div><dt>На сервере с</dt><dd>{formatDate(preview.account.discord_joined_at, true)}</dd></div>
          {primaryStaticId ? <div><dt>Основной Static ID</dt><dd>#{primaryStaticId}</dd></div> : null}
          <div><dt>Роль FQ</dt><dd>{preview.account.has_family_role ? "Уже выдана" : "Будет выдана ботом"}</dd></div>
        </dl> : null}
        {primaryStaticId ? (
          canLinkSecondary
            ? <p className="majestic-roster-link__hint">У аккаунта сохранятся основной персонаж и текущий ник Discord.</p>
            : <Notice tone="warning">Привязку твинка может подтвердить руководство.</Notice>
        ) : preview ? <p className="majestic-roster-link__hint">Этот персонаж станет основным для аккаунта Discord.</p> : null}
      </> : link.status === "pending" ? <p role="status">{secondaryLink
        ? "Бот обрабатывает привязку твинка и роль FQ."
        : "Бот обрабатывает привязку, роль FQ и ник."}</p>
        : link.status === "linked" ? <>
          <Notice tone="success">{secondaryLink ? "Твинк привязан к аккаунту Discord." : "Основной персонаж привязан к Discord."}</Notice>
          {secondaryLink ? null : link.nickname_status === "pending" ? <p role="status">Ник ещё обновляется в Discord.</p>
            : link.nickname_status === "synced" ? <p role="status">Ник обновлён в Discord.</p>
            : link.nickname_status === "blocked" ? <Notice tone="warning">Discord не применил ник.</Notice> : null}
        </>
        : <Notice tone="error">Привязка не завершена. {(link.reason && reasons[link.reason]) || "Проверьте аккаунт и повторите привязку."}</Notice>}
      {conflict ? <IdentityConflictActions conflict={conflict} busy={busy} available={available}
          onOpenReview={() => void openReview()} /> : error || statusError
        ? <Notice tone="error">{typeof error === "string" ? error : statusError}</Notice> : null}
      <div className="majestic-roster-link__actions">
        {!link && !viewingReceipt ? <Button type="submit" disabled={busy || !canSubmit}>
          {busy ? "Проверяем…" : intent ? "Повторить подтверждение"
            : primaryStaticId ? "Добавить как твинка" : preview ? "Привязать как основного"
              : conflict ? "Проверить снова" : "Проверить аккаунт"}
        </Button> : null}
        {preview && !link ? <Button type="button" variant="quiet" disabled={busy || !available}
          onClick={() => { setPreview(null); setIntent(null); setError(null); }}>
          {intent ? "Начать новую проверку" : "Изменить ID"}
        </Button> : null}
        {lookupId ? <Button type="button" variant="quiet" disabled={status.loading}
          onClick={() => void status.reload()}>Проверить статус</Button> : null}
        {link?.status === "failed" && link.reason !== "verification_unconfirmed" && available && (!secondaryLink || canLinkSecondary)
          ? <Button type="button" onClick={restartLink}>Повторить привязку</Button> : null}
        <Button type="button" variant="secondary" disabled={busy} onClick={close}>Закрыть</Button>
      </div>
    </form>
  </dialog>;
}

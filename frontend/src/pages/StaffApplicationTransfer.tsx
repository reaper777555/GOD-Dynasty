import { useEffect, useRef, useState, type FormEvent } from "react";
import { apiRequest, jsonMutation } from "../api/client";
import { getErrorMessage } from "../lib";
import "./StaffApplicationTransfer.css";

export interface ApplicationIdentityTransfer {
  static_id: string;
  old_user_id: string;
  confirmed_at: number | null;
  old_secondary: boolean;
  leadership: boolean;
  can_confirm: boolean;
  recheck_required?: boolean;
}

interface Account {
  id: string;
  name: string | null;
  state: "clear" | "absent" | "unknown" | "blocked";
  roles: { id: string; name: string | null }[];
}

interface AccessCheck {
  old: Account;
  new: Account;
  exit_confirmed: boolean;
  auto_revoke?: boolean;
  manual_review?: boolean;
  ready: boolean;
  hint: string | null;
}

interface TransferResult {
  ok: boolean;
  partial?: boolean;
  hint?: string;
  error?: string;
}

function RecoveryAccount({ account, former, revoke = false }: { account: Account; former: boolean; revoke?: boolean }) {
  const [copied, setCopied] = useState(false);
  const number = useRef<HTMLElement>(null);
  const warning = account.state === "blocked" || (account.state === "absent" && !former);
  const label = { blocked: "Есть доступ", clear: "Без ролей GOD", absent: "Вне сервера", unknown: "Нет ответа" }[account.state];
  async function copy() {
    try {
      await navigator.clipboard.writeText(account.id);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      const selection = window.getSelection();
      if (number.current && selection) selection.selectAllChildren(number.current);
    }
  }
  return <div className="gr-account" data-warn={warning} data-unknown={account.state === "unknown"}>
    <div className="gr-line"><strong>{former ? "Старый Discord" : "Новый Discord"}</strong>
      <span className="gr-badge">{revoke ? "Роли к снятию" : label}</span></div>
    <a className="gr-link" href={`https://discord.com/users/${account.id}`} target="_blank" rel="noreferrer">
      <bdi>{account.name || "Профиль Discord"}</bdi> ↗
    </a>
    <button className="gr-copy" type="button" onClick={copy} title="Скопировать Discord ID"
      aria-label={`Скопировать ID ${former ? "старого" : "нового"} аккаунта`}>
      <span ref={number}>{account.id}</span>
      {copied ? "Скопировано" : <><svg width="14" height="14" fill="none" stroke="currentColor" strokeWidth="1.6" viewBox="0 0 20 20" aria-hidden="true">
        <rect x="7" y="7" width="10" height="10" rx="2"/><path d="M4 13H3a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v1"/>
      </svg>Копировать</>}
    </button>
    {account.roles.length > 0 && <div className="gr-roles">{account.roles.map(role =>
      <bdi key={role.id}>{role.name || `Роль ${role.id}`}</bdi>)}</div>}
  </div>;
}

export function StaffApplicationTransfer({ transfer, applicationId, applicantUserId, version, status, onResolved }: {
  transfer: ApplicationIdentityTransfer;
  applicationId: string;
  applicantUserId?: string | number;
  version: number;
  status: string;
  onResolved: () => Promise<void>;
}) {
  const [reason, setReason] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [check, setCheck] = useState<AccessCheck | null>(null);
  const [checking, setChecking] = useState(false);
  const [refetch, setRefetch] = useState(0);
  const [saved, setSaved] = useState<number | null>(null);
  const path = `/api/staff/applications/${encodeURIComponent(applicationId)}/identity-transfer`;
  const section = useRef<HTMLElement>(null);
  const preview = useRef<HTMLDialogElement>(null);
  const [seen, setSeen] = useState(false);
  const [available, setAvailable] = useState(false);
  const [imageError, setImageError] = useState(false);
  const [compared, setCompared] = useState(false);
  const [verified, setVerified] = useState(false);
  const manual = check?.manual_review === true;
  const proof = !manual || (seen && compared && verified && !imageError);
  const picture = `/api/staff/applications/${encodeURIComponent(applicationId)}/screenshot`;
  const recheck = transfer.recheck_required === true;
  const confirmed = (transfer.confirmed_at !== null && !recheck) || saved === version;
  const closed = !["new", "in_review", "interview", "needs_info"].includes(status);
  const eligible = transfer.leadership && transfer.can_confirm && !transfer.old_secondary && !confirmed && !closed;
  const auto = check?.auto_revoke === true;
  const revoke = auto && check.old.roles.length > 0;
  const ready = eligible && check?.ready === true && check.new.state === "clear" && check.new.roles.length === 0
    && (check.exit_confirmed || auto) && (check.old.state === "blocked" ? revoke
      : (check.old.state === "clear" || check.old.state === "absent") && check.old.roles.length === 0);
  const valid = reason.trim().length >= 10 && /\p{L}/u.test(reason);

  useEffect(() => { setReason(""); }, [path, version]);

  useEffect(() => {
    if (!eligible) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 15000);
    let active = true;
    setSeen(false);
    setAvailable(false);
    setImageError(false);
    setCompared(false);
    setVerified(false);
    setChecking(true);
    setCheck(null);
    setError(null);
    apiRequest<AccessCheck>(path, { signal: controller.signal, cache: "no-store" }).then(data => {
      if (!data?.old || !data.new || data.old.id !== transfer.old_user_id || data.new.id === data.old.id
        || (applicantUserId && String(data.new.id) !== String(applicantUserId))
        || !Array.isArray(data.old.roles) || !Array.isArray(data.new.roles)) throw new Error("Обновите заявку.");
      if (active) setCheck(data);
    }).catch(failure => {
      if (active) setError(controller.signal.aborted ? "Discord не ответил. Повторите проверку." : getErrorMessage(failure));
    }).finally(() => {
      window.clearTimeout(timer);
      if (active) setChecking(false);
    });
    return () => { active = false; window.clearTimeout(timer); controller.abort(); };
  }, [eligible, recheck, path, version, transfer.old_user_id, applicantUserId, refetch]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!check || !ready || !valid || !proof || checking || sending) return;
    setSending(true);
    setError(null);
    try {
      const result = await jsonMutation<TransferResult>(path, "POST", {
        expected_version: version, reason: reason.trim(),
        ...(manual ? { screenshot_checked: true, identity_confirmed: true } : {}),
        ...(auto ? { revoke_from: check.old.id, revoke_roles: check.old.roles.map(role => role.id) } : {}),
      });
      if (result?.partial || result?.ok !== true) {
        throw new Error(result?.hint || result?.error || "Перенос не подтверждён. Нажмите «Проверить снова», чтобы сверить роли.");
      }
      setSaved(version);
      setReason("");
      await onResolved();
    } catch (failure) {
      setCheck(null);
      setError(getErrorMessage(failure));
    } finally {
      setSending(false);
    }
  }

  function toDecision() {
    const review = section.current?.closest(".admin-detail")?.querySelector(".application-review");
    const button = Array.from(review?.querySelectorAll("button") ?? [])
      .find(b => /Одобрить|Вернуть в работу/.test(b.textContent ?? "") && !b.disabled);
    if (!button) {
      setError("Решение пока недоступно. Обновите карточку и проверьте назначение заявки.");
      return;
    }
    button.scrollIntoView({ block: "center" });
    button.focus({ preventScroll: true });
  }

  const instruction = manual && !seen ? "Откройте скриншот и сверьте ник и Static ID."
    : manual && !compared ? "Подтвердите, что ник и номер на снимке совпали."
    : manual && !verified ? "Подтвердите, что поговорили с владельцем персонажа."
    : !valid ? "Укажите, как проверили игрока. Минимум 10 символов с буквами."
    : "Одобрите заявку отдельным действием после проверки.";
  return <section ref={section} className="god-recovery gd-switch" data-pending={!confirmed} aria-label="Смена Discord">
    <div className="gr-line">
      <h3>{confirmed ? "Discord привязан" : recheck ? "Повторная проверка" : "Смена Discord"} <small>Static ID #{transfer.static_id}</small></h3>
      {eligible && !ready && <button className="gr-refresh" type="button" disabled={checking || sending}
        onClick={() => setRefetch(value => value + 1)}>{checking ? "Проверяем…" : "Проверить снова"}</button>}
    </div>
    {error && <div className="gr-alert" role="alert">{error}</div>}
    {confirmed ? <div className="gr-success" role="status">
      {closed ? "Персонаж привязан к новому Discord."
        : !transfer.leadership ? "Решение о приёме примет руководитель." : saved === version && (recheck || transfer.confirmed_at === null)
        ? "Перенос завершён. Обновите заявку." : status === "needs_info" ? "Нажмите «Вернуть в работу», затем одобрите заявку."
        : "Остался один шаг. Нажмите «Одобрить и выдать роль» в решении по заявке."}
      {!closed && transfer.leadership && !recheck && transfer.confirmed_at !== null && <button className="gr-confirm" type="button" onClick={toDecision}>К решению по заявке ↓</button>}
    </div> : !eligible ? <div>{closed ? "Заявка закрыта." : transfer.old_secondary
      ? "Это дополнительный персонаж. Проверьте его отдельно в составе GOD."
      : "Передайте ссылку на эту заявку руководителю GOD. Повторно заполнять анкету не нужно."}</div>
    : check ? <>
      {recheck && ready && <p className="gd-switch-intro"><strong>Discord уже привязан.</strong> Заявка изменилась. Сверьте личность и скриншот ещё раз, чтобы принять решение.</p>}
      {!recheck && manual && ready && <p className="gd-switch-intro"><strong>Игрока пока нет в составе Majestic.</strong> Сверьте данные и привяжите Discord. Затем одобрите заявку и пригласите игрока в игре.</p>}
      <div className="gr-pair">
        <RecoveryAccount account={check.old} former revoke={ready && revoke} />
        <span className="gr-arrow" aria-hidden="true">→</span>
        <RecoveryAccount account={check.new} former={false} />
      </div>
      {!ready ? <div className="gr-instruction" role="status">
        {check.hint || (check.new.state === "blocked" ? <>
          <strong>У нового аккаунта уже есть роли GOD</strong>
          <div>Проверьте выделенные роли у кандидата. Если доступ выдали по ошибке, снимите его в Discord и повторите проверку.</div>
        </> : "Проверка ещё не завершена. Нажмите «Проверить снова».")}
        {check.hint && /выгрузк|состав.*Majestic|состав.*игр/i.test(check.hint) &&
          <a className="gr-link" href="/staff/majestic-family?tab=members" target="_blank" rel="noreferrer">Посмотреть состав и время проверки ↗</a>}
      </div> : <form onSubmit={submit}>
        {auto && <div className="gr-preview" id="gr-preview">
          {revoke ? "Снимем отмеченные роли GOD с аккаунта " : "Отвяжем аккаунт "}
          «<bdi>{check.old.name || check.old.id}</bdi>» и привяжем персонажа к аккаунту «<bdi>{check.new.name || check.new.id}</bdi>».
        </div>}
        {manual && <div className="gd-switch-proof">
          <button type="button" className="gd-proof-view" onClick={() => {preview.current?.showModal(); if (available) setSeen(true);}}>
            <img src={picture} alt="Скриншот персонажа" onLoad={() => setAvailable(true)}
              onError={() => {setAvailable(false);setSeen(false);setCompared(false);setImageError(true);}}/>
            <span>{imageError ? "Снимок не загрузился" : "Открыть скриншот"}</span>
          </button>
          <dialog ref={preview} aria-label="Сверка персонажа" className="gd-proof-dialog" onClick={event => {
            if (event.target === event.currentTarget) preview.current?.close();
          }}>
            <div className="gr-line"><b>Сверьте Static ID #{transfer.static_id} и ник</b>
              <button type="button" onClick={() => preview.current?.close()}>Закрыть</button></div>
            <img src={picture} alt="Снимок персонажа из заявки" onLoad={() => {setAvailable(true); if (preview.current?.open) setSeen(true);}}/>
            {imageError && <p role="alert">Снимок недоступен. Попросите кандидата обновить его в заявке.</p>}
          </dialog>
          <div className="gd-switch-verify">
            <label><input type="checkbox" disabled={!seen || sending} checked={compared}
              onChange={e => setCompared(e.target.checked)}/>Ник и Static ID #{transfer.static_id} совпали со скриншотом</label>
            <label><input type="checkbox" disabled={sending} checked={verified}
              onChange={e => setVerified(e.target.checked)}/>Я проверил, что это Discord игрока</label>
          </div>
        </div>}
        <label htmlFor="gr-evidence">Как вы проверили владельца в игре?</label>
        <textarea id="gr-evidence" rows={2} maxLength={500} required value={reason} disabled={sending}
          onChange={event => setReason(event.target.value)} placeholder="Например, игрок показал персонажа на демонстрации экрана. Не указывайте пароли и коды." />
        <div className="gr-line">
          <span id="gd-switch-tip" aria-live="polite">{manual ? instruction : reason && !valid ? "Напишите словами, минимум 10 символов." : "Приём в семью нужно подтвердить отдельно."}</span>
          <button type="submit" className="gr-confirm" disabled={sending || !valid || checking || !proof}
            aria-describedby={auto ? "gr-preview gd-switch-tip" : "gd-switch-tip"}>
            {sending ? "Сохраняем…" : recheck ? "Подтвердить проверку" : revoke ? "Снять роли и перенести Discord" : auto ? "Перенести Discord" : "Привязать новый Discord"}
          </button>
        </div>
      </form>}
    </> : checking && <div role="status">Сверяем Discord и состав Majestic…</div>}
  </section>;
}

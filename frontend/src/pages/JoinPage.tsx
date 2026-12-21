import { Disconnected, useFeatures } from "../features";
import { useRef, useState } from "react";
import { useAuth } from "../auth";
import { Button } from "../components/ui";
import { type ResourceState, useResource } from "../hooks";
import { applicationStatus, formatDate } from "../lib";
import { staticCorrectionPath } from "../publicAccount";
import { useSiteDesign } from "../siteDesign";
import type { ApplicationStatus } from "../types";
import { BrowserNotificationSettings } from "./BrowserNotificationsPage";
import "./join-page.css";

const candidateSiteUrl = new URL("/join", location.origin).href;
const candidateLoginUrl = "/oauth/start?return_to=%2Fjoin";

type ApplicationEntry = { invite_url: string | null; channel_url: string | null };
type CandidateApplication = {
  application: { application_id: string; status: ApplicationStatus } | null;
  events?: {
    application_id: string;
    event_type: string;
    to_status: ApplicationStatus | null;
    detail: { public_reason?: string } | null;
  }[];
  next_action?: keyof typeof nextActions;
  ticket?: { state: "pending" | "ready" | "unavailable" | "closed"; url: string | null };
  retry_at?: string | null;
  return_case?: { number: string; can_apply: boolean };
};

const nextActions = {
  wait_for_ticket: "Заявка сохранена. Бот готовит закрытый канал.",
  wait_for_review: "Дождись ответа рекрутера.",
  reply_in_ticket: "Ответь рекрутеру в закрытом канале.",
  arrange_interview: "Согласуй обзвон с рекрутером в закрытом канале.",
  wait_for_role: "Заявка одобрена. Бот проверит или выдаст роль в Discord. Повторно подавать анкету не нужно.",
  open_dashboard: "Доступ к кабинету участника открыт.",
  family_role_inactive: "Сейчас у тебя нет роли семьи в Discord. Кабинет участника недоступен.",
  verify_family_role: "Не удалось подтвердить роль семьи в Discord. Сайт проверит её снова.",
  check_resubmission: "Условия повторной подачи можно проверить в канале заявок.",
  verify_return_presence: "Discord пока не подтвердил вход на сервер. Статус обновится после проверки.",
  join_discord_for_return: "Вступи на сервер Discord, чтобы продолжить возвращение.",
  wait_for_return_role_sync: "Бот сверяет текущую роль семьи. Статус обновится после проверки.",
  wait_for_previous_application: "Бот завершает предыдущую заявку. Когда она закроется, можно будет открыть новую анкету.",
  verify_return_in_discord: "Открой канал заявок, чтобы бот подтвердил твой вход в Discord.",
  start_return_application: "В канале «заявка-в-семью» нажми «Подать заявку», проверь имя персонажа и Static ID и приложи новый скриншот.",
};

function CandidateApplicationStatus({ applicationChannel, progress }: {
  applicationChannel?: string | null;
  progress: ResourceState<CandidateApplication>;
}) {
  const { me } = useAuth();
  const { data, loading, error, reload } = progress;
  if (error) return <>
    <p role="status">Не удалось проверить заявку.</p>
    <Button type="button" variant="secondary" onClick={() => void reload()}>Проверить снова</Button>
  </>;
  if (!data && loading) return <p role="status">Проверяем заявку…</p>;
  if (!data?.application && !data?.return_case) return <p>После отправки здесь появятся твоя заявка и ответ рекрутера.</p>;
  const applicationId = data.application?.application_id;
  const status = data.application?.status;
  const label = status ? applicationStatus[status]?.label : null;
  const reasonLabel = status === "rejected" ? "Причина отказа" : status === "needs_info" ? "Что нужно уточнить" : null;
  const decision = reasonLabel ? data.events?.slice().reverse().find((event) =>
    event.application_id === applicationId && event.event_type === "status_changed" && event.to_status === status,
  ) : undefined;
  const decisionReason = decision?.detail?.public_reason?.trim();
  const nextAction = data.next_action === "open_dashboard" && me?.permissions.roles_verified !== true
    ? "verify_family_role"
    : data.next_action;
  const canReturn = data.return_case?.can_apply && !data.retry_at;
  return <>
    {data.return_case && <p className="join-page__application-status"><strong>Возвращение №{data.return_case.number}</strong></p>}
    {label && <p className="join-page__application-status" role="status"><strong>{label}</strong></p>}
    {decisionReason && <p className="join-page__application-reason"><strong>{reasonLabel}</strong><br />{decisionReason}</p>}
    {canReturn ? <p aria-live="polite">{nextActions.start_return_application}</p> :
      nextAction && !(data.retry_at && ["start_return_application", "verify_return_in_discord", "check_resubmission"].includes(nextAction)) &&
        <p aria-live="polite">{nextActions[nextAction]}</p>}
    {data.retry_at && <p className="join-page__retry">Повторная подача доступна с {formatDate(data.retry_at, true)}.</p>}
    {canReturn && applicationChannel &&
      <a className="button button--primary" href={applicationChannel}>Подать заявку на возвращение</a>}
    {nextAction === "check_resubmission" && !data.return_case && !data.retry_at && applicationChannel &&
      <a className="button button--secondary" href={applicationChannel}>Подать новую заявку</a>}
    {data.ticket?.state === "unavailable" && <p>Ссылку на закрытый канал пока не удалось подтвердить.</p>}
    {data.ticket?.state === "ready" && data.ticket.url &&
      <a className="button button--secondary" href={data.ticket.url}>Открыть закрытый канал</a>}
    {nextAction === "open_dashboard" &&
      <a className="button button--secondary" href="/dashboard">Кабинет участника</a>}
  </>;
}

function JoinIcon({ name }: { name: "channel" | "out" | "copy" | "check" | "clock" | "arrow" | "bell" }) {
  const paths = {
    channel: "M5 9h15M4 15h15M10 4 7 20M17 4l-3 16",
    out: "M6 18 18 6M6 6h12v12",
    copy: "M8 8h12v13H8zM4 16H3V3h12v1",
    check: "M4 12l5 5L20 6",
    clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
    arrow: "M4 12h16m-6-6 6 6-6 6",
    bell: "M4 17h16l-2-3V9a6 6 0 0 0-12 0v5l-2 3m6 3h4",
  };
  return <svg className="gd-join__icon" width="20" height="20" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={paths[name]} />
  </svg>;
}

export function JoinPage() {
  return useFeatures().discord ? <ConnectedJoinPage /> : <Disconnected service="join" />;
}

function ConnectedJoinPage() {
  const auth = useAuth();
  return <JoinSession key={auth.me?.user.id ?? "guest"} />;
}

function JoinSession() {
  const auth = useAuth();
  const progress = useResource<CandidateApplication>(
    auth.status === "authenticated" && auth.me ? "/api/me/application" : null,
    undefined, { pollIntervalMs: 15_000 },
  );
  const { data } = progress;
  const returning = Boolean(data?.return_case);
  const waiting = Boolean(data?.application && !["accepted", "rejected", "check_refused", "withdrawn"].includes(data.application.status));
  const member = auth.me?.permissions.member === true && auth.me.permissions.roles_verified === true &&
    Boolean(data) && !returning && !waiting && data?.next_action !== "family_role_inactive" && data?.next_action !== "verify_family_role";
  const checking = auth.status === "loading" || (auth.status === "authenticated" && !data && !progress.error);
  const statusFirst = Boolean(returning || data?.application || progress.error);
  const needsServer = data?.next_action === "join_discord_for_return";
  const needsEntry = !checking && !member && !waiting && !progress.error && !data?.retry_at &&
    (!statusFirst || needsServer || data?.return_case?.can_apply || (!returning && data?.next_action === "check_resubmission"));
  const entry = useResource<ApplicationEntry>(needsEntry ? "/api/public/application-entry" : null);
  const { design } = useSiteDesign();
  const shareField = useRef<HTMLInputElement>(null);
  const [shareStatus, setShareStatus] = useState<"idle" | "copied" | "manual">("idle");
  const [notificationsOpen, setNotificationsOpen] = useState(false);

  async function copyPageAddress() {
    try {
      await navigator.clipboard.writeText(candidateSiteUrl);
      setShareStatus("copied");
    } catch {
      shareField.current?.focus();
      shareField.current?.select();
      setShareStatus("manual");
    }
  }

  if (checking) return <section className="join-page gd-join">
    <p role="status" className="gd-join__checking">Проверяем данные…</p>
  </section>;

  if (member) return (
    <section className="join-page gd-join gd-invite" aria-labelledby="join-title">
      <img className="gd-invite__mark" src="/community.svg" width={64} height={64} alt="" />
      <h1 id="join-title">Пригласить друга</h1>
      <p>Отправь ссылку другу, чтобы он мог вступить в Discord GOD Dynasty и подать заявку.</p>
      <div className="join-page__share">
        <label htmlFor="join-page-address">Ссылка на страницу вступления</label>
        <div className="join-page__share-line">
          <input id="join-page-address" ref={shareField} readOnly value={candidateSiteUrl}
            onFocus={(event) => event.currentTarget.select()} />
          <Button type="button" onClick={() => void copyPageAddress()}>
            <JoinIcon name={shareStatus === "copied" ? "check" : "copy"} />Скопировать приглашение
          </Button>
        </div>
        <p className="join-page__share-status" role="status">
          {shareStatus === "copied" ? "Ссылка скопирована." : shareStatus === "manual" ? "Скопируй выделенную ссылку вручную." : ""}
        </p>
      </div>
      <a className="text-link" href="/dashboard">Кабинет участника</a>
    </section>
  );

  const heading = returning ? "Возвращение в GOD Dynasty" :
    waiting || progress.error ? "Заявка в GOD Dynasty" : "Вступить в GOD Dynasty";
  const hasEntry = needsServer ? entry.data?.invite_url :
    statusFirst ? entry.data?.channel_url : entry.data?.channel_url || entry.data?.invite_url;
  return (
    <section className="join-page gd-join" aria-labelledby="join-title">
      <div className="join-page__banner">
        <div className="gd-join__art" aria-hidden="true">
          <img className="join-page__seal" src="/community.svg" width={448} height={448} alt="" />
        </div>
        <div className="join-page__intro">
          <h1 id="join-title">{heading}</h1>
          {statusFirst ? <div className="gd-join__current">
            <CandidateApplicationStatus progress={progress} applicationChannel={entry.data?.channel_url} />
          </div> : <p>
            В канале Discord <strong>«заявка-в-семью»</strong> нажми <strong>«Подать заявку»</strong>.{" "}
            Приложи скриншот списка персонажей при входе в игру или из Majestic ID, где видны имя персонажа и Static ID.{" "}
            Заполни анкету и нажми <strong>«Отправить»</strong> или вернись к черновику в течение 15 минут.
          </p>}
          {(!statusFirst || needsServer) && hasEntry && <div className="join-page__actions">
            {!needsServer && entry.data?.channel_url &&
              <a className="button button--primary" href={entry.data.channel_url}>
                <JoinIcon name="channel" />Открыть канал заявок в Discord
              </a>}
            {entry.data?.invite_url && <a className={!needsServer && entry.data.channel_url ? "button button--secondary" : "button button--primary"} href={entry.data.invite_url}>
              Вступить в Discord<JoinIcon name="out" />
            </a>}
          </div>}
          {entry.loading && !entry.data && <p role="status" className="gd-join__checking">Ищем ссылки Discord…</p>}
          {(entry.error || (entry.data && !hasEntry)) &&
            <p className="join-page__access" role="status">Ссылки пока недоступны.{" "}
              <button type="button" className="button button--secondary join-retry" onClick={() => void entry.reload()}>Повторить</button>
            </p>}
        </div>
      </div>

      <div className="join-page__guide">
        <div className="gd-join__side">
          <section aria-labelledby="application-status">
            <h2 id="application-status"><JoinIcon name={statusFirst ? "bell" : "clock"} />{statusFirst ? "Помощь по заявке" : "Статус заявки"}</h2>
            {auth.status === "authenticated" && auth.me
              ? <>
                {!statusFirst && <CandidateApplicationStatus progress={progress} applicationChannel={entry.data?.channel_url} />}
                <details className="join-page__notifications" onToggle={(event) => setNotificationsOpen(event.currentTarget.open)}>
                  <summary>Получать уведомления в браузере</summary>
                  {notificationsOpen && <BrowserNotificationSettings key={auth.me.user.id} applicationOnly />}
                </details>
              </>
              : <>
                <p>Войди с того же аккаунта, с которого отправил анкету.{design.onboarding_hint && " Бот откроет закрытый канал с рекрутером."}</p>
                <a className="button button--secondary" href={candidateLoginUrl}>Войти через Discord и проверить заявку</a>
              </>}
            <p><a className="text-link" href={staticCorrectionPath}>Исправить Static ID в заявке<JoinIcon name="arrow" /></a></p>
          </section>
        </div>
      </div>
    </section>
  );
}

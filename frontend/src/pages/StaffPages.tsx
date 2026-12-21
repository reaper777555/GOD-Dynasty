import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type FormEvent } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { useAuth } from "../auth";
import { ApiError, apiRequest, jsonMutation } from "../api/client";
import { Icon } from "../components/icons";
import { ImagePreview } from "../components/ImagePreview";
import { PointsResetPanel } from "./PointsResetPanel";
import { LeaveFineWarning } from "./LeaveMarker";
import { ApplicationCooldownSettings } from "./ApplicationCooldownSettings";
import { StaffApplicationInterview } from "./StaffApplicationInterview";
import { StaffApplicationTransfer, type ApplicationIdentityTransfer } from "./StaffApplicationTransfer";
import { StaffGiveaways } from "./StaffGiveaways";
import {
  Button,
  EmptyState,
  ErrorState,
  LoadingState,
  Notice,
  PageTitle,
  StatusMark,
  TableScroll,
} from "../components/ui";
import { useMutationState, useResource } from "../hooks";
import { visibleStaffNavigation } from "../layouts/AppLayout";
import { SiteDesignSettings } from "./SiteDesignSettings";
import {
  applicationStatus,
  cx,
  formatDate,
  formatNumber,
  getErrorMessage,
  orderStatus,
} from "../lib";
import type {
  ActivityRulesResponse,
  ActivityScoringRules,
  ApplicationRecord,
  ApplicationStatus,
  AuditEvent,
  AuditEventSource,
  AuditResponse,
  OrdersResponse,
  NewsArticle,
  NewsListResponse,
  ShopItem,
  ShopOrder,
  StaffApplicationsResponse,
} from "../types";
import { auditActionLabel, auditFacts, auditSourceLabel, auditSources } from "./auditEvents";
import { createTaskSubmissionStore, isUncertainTaskRequest, taskSubmissionRequest } from "./taskSubmissions";
import "./staff-applications.css";
import "./staff-tools.css";

type QueueFilter = "" | "action_required" | ApplicationStatus;

const applicationFilters: Array<{ value: "" | ApplicationStatus; label: string }> = [
  { value: "", label: "Любой статус" },
  { value: "new", label: "Новые" },
  { value: "in_review", label: "В работе" },
  { value: "needs_info", label: "Нужны сведения" },
  { value: "interview", label: "Обзвон" },
  { value: "accepted_pending_role", label: "Ожидают роль" },
  { value: "accepted", label: "Приняты" },
  { value: "rejected", label: "Отклонены" },
  { value: "check_refused", label: "Отказ от проверки" },
  { value: "withdrawn", label: "Отозваны" },
];

const applicationNextStep: Record<ApplicationStatus, string> = {
  new: "Взять заявку в работу",
  in_review: "Проверить анкету и назначить обзвон",
  needs_info: "Дождаться ответа кандидата в Discord",
  interview: "Провести обзвон и зафиксировать решение",
  accepted_pending_role: "Бот выдаёт роль в Discord",
  accepted: "Роль выдана",
  rejected: "Анкета закрыта после отказа",
  check_refused: "Анкета закрыта после отказа от проверки",
  withdrawn: "Кандидат отозвал анкету",
};

const candidateJoinUrl = new URL("/join", location.origin).href;
const closedApplicationStatuses: readonly ApplicationStatus[] = ["accepted", "rejected", "check_refused", "withdrawn"];

interface ApplicationDraft {
  reason: string;
  privateNote: string;
}

const emptyApplicationDraft: ApplicationDraft = { reason: "", privateNote: "" };
const ApplicationDrafts = createContext<Map<string, ApplicationDraft> | null>(null);

const applicationFields: [string, ...string[]][] = [
  ["Имя персонажа", "character_name", "game_nickname"],
  ["Static ID", "static_id"],
  ["Возраст", "age", "ooc_age"],
  ["Имя", "irl_name", "real_name"],
  ["Дата рождения", "birthday"],
  ["Город", "city"],
  ["О себе", "about"],
  ["Другие игры", "family_games", "games"],
  ["Онлайн", "online_time"],
  ["Часовой пояс", "timezone"],
  ["Причина вступления", "join_reason"],
  ["Как узнал о семье", "source", "referral_source"],
  ["Пригласивший", "recruiter_label", "recruiter"],
];

type PreviousApplication = Pick<ApplicationRecord, "application_id" | "submitted_at" | "status">;
type ApplicationQueueStatus = Pick<ApplicationRecord, "status" | "updated_at" | "version">;

const deliveryStatusLabels = {
  saved: "Сохранено",
  confirmed: "Роль FQ подтверждена Discord",
  delivered: "Сообщение доставлено в личку Discord",
  blocked: "Личка Discord кандидата закрыта",
  recipient_unavailable: "Аккаунт кандидата недоступен",
  closed: "Канал закрыт в Discord",
  archived: "Канал отмечен закрытым в Discord",
  queued: "В очереди",
  processing: "Выполняется",
  retrying: "Ожидает повторной попытки",
  failed: "Ошибка доставки",
  unconfirmed: "Нет подтверждения",
  needs_review: "Требуется проверка рекрутера",
  waiting_role: "После подтверждения FQ",
  waiting_cleanup: "Ожидает сверки канала. Бот проверяет его раз в минуту",
  not_needed: "Не требуется",
} as const;

type ApplicationDeliveryStep = {
  status: keyof typeof deliveryStatusLabels;
  confirmed_at?: string;
  next_retry_at?: string;
  can_retry?: boolean;
  retry_available_at?: string;
};
type ApplicationDelivery = Record<"decision" | "role" | "candidate" | "channel", ApplicationDeliveryStep>;

const returnExitLabel = {
  discord_departure: "Выход из Discord",
  discord_kick: "Исключение из Discord",
  discord_ban: "Бан в Discord",
  majestic_departure: "Выход из семьи в Majestic",
  majestic_expulsion: "Исключение из семьи в Majestic",
  fq_removed: "Снята семейная роль FQ",
};

interface ApplicationReturnCase {
  case_id: number;
  exit_kind: keyof typeof returnExitLabel;
  exit_at: number;
  exit_actor_id: string | null;
  exit_reason: string | null;
  returned_at: number | null;
  current: boolean;
  previous_decision: { application_id: string; status: ApplicationStatus; closed_at: string; public_reason?: string | null } | null;
  differences: { field: "character_name" | "static_id"; before: string; after: string }[];
  requires_leadership: boolean;
  can_decide: boolean;
  reviewer_user_id: string | null;
  due_at: string | null;
  reassigned_count: number;
  assignment_history?: { assigned_at: string; reviewer_user_id: string; previous_reviewer_user_id: string | null }[];
  roster_status: "ready" | "unverified";
  roster_observed_at: string | null;
  submitted_static_id: string;
  submitted_static_present: boolean | null;
  conflicting_discord_id: string | null;
  characters: { static_id: string; secondary: boolean; name: string | null; present: boolean | null }[];
  post_acceptance?: {
    nickname: "synced" | "pending" | "blocked" | "unverified";
    cabinet: "ready" | "unavailable" | "unverified";
  };
}

interface StaffApplicationDetailResponse {
  application: ApplicationRecord & {
    role_review_required?: boolean;
    role_approver_recheck_required?: boolean;
  };
  can_annul_application?: boolean;
  is_own_application?: boolean;
  admission_annulled?: boolean;
  delivery?: ApplicationDelivery | null;
  previous_applications: PreviousApplication[];
  timeline?: AuditEvent[];
  return_case?: ApplicationReturnCase;
  identity_transfer?: ApplicationIdentityTransfer;
}

function applicationAnswers(record: ApplicationRecord): Record<string, unknown> {
  const personal = record.personal_data ?? {};
  const answers = personal.answers && typeof personal.answers === "object" && !Array.isArray(personal.answers)
    ? personal.answers as Record<string, unknown> : personal;
  if (answers.birthday || !answers.birthday_day || !answers.birthday_month) return answers;
  const day = String(answers.birthday_day).padStart(2, "0");
  const month = String(answers.birthday_month).padStart(2, "0");
  return { ...answers, birthday: `${day}.${month}` };
}

function applicationName(record: ApplicationRecord) {
  const answers = applicationAnswers(record);
  return String(answers.character_name || answers.game_nickname || "Заявка в семью");
}

export function StaffApplicationsPage() {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const [drafts] = useState(() => new Map<string, ApplicationDraft>());
  const applicationId = params.get("application");
  const fromQueue = location.state?.applicationQueue === true;
  const select = (nextId: string) => {
    if (applicationId !== nextId) setParams({ application: nextId }, {
      preventScrollReset: true, replace: !!applicationId, state: { applicationQueue: true },
    });
  };
  const clear = () => {
    if (applicationId) setParams({}, { preventScrollReset: true, replace: true });
  };
  return <ApplicationDrafts.Provider value={drafts}>
    {applicationId && !fromQueue ? <section className="staff-applications staff-applications--direct">
      <PageTitle title="Заявка в семью" actions={<Link to="/staff/applications" className="button button--secondary">Все заявки</Link>} />
      <StaffApplicationPane key={applicationId} applicationId={applicationId} />
    </section> : <StaffApplicationsWorkspace selectedId={applicationId}
      onSelect={select} onClear={clear} onBack={() => void navigate(-1)} />}
  </ApplicationDrafts.Provider>;
}

function StaffApplicationsWorkspace({ selectedId, onSelect, onClear, onBack }: {
  selectedId: string | null;
  onSelect: (id: string) => void;
  onClear: () => void;
  onBack: () => void;
}) {
  const [view, setView] = useState<"active" | "all">("active");
  const [status, setStatus] = useState<ApplicationStatus | "">("");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [shareStatus, setShareStatus] = useState<"idle" | "copied" | "manual">("idle");
  const needle = search.trim();
  const filter: QueueFilter = status || (view === "active" && !query ? "action_required" : "");

  useEffect(() => {
    if (needle === query) return;
    const timer = window.setTimeout(() => setQuery(needle), 260);
    return () => window.clearTimeout(timer);
  }, [needle, query]);

  async function copyCandidateLink() {
    try {
      await navigator.clipboard.writeText(candidateJoinUrl);
      setShareStatus("copied");
    } catch {
      setShareStatus("manual");
    }
  }

  return (
    <section className={cx("staff-applications", selectedId && "staff-applications--selected")}>
      <div className="application-queue-heading">
        <PageTitle title="Заявки" actions={<><ApplicationCooldownSettings /><Button type="button" variant="quiet" className="application-share-link"
            icon={shareStatus === "copied" ? "check" : undefined} onClick={() => void copyCandidateLink()}>
            {shareStatus === "copied" ? "Ссылка скопирована" : "Копировать ссылку для кандидата"}
          </Button></>} />
        <form className="application-queue-tools" role="search" aria-label="Фильтры заявок"
          onSubmit={(event) => { event.preventDefault(); onClear(); setQuery(needle); }}>
          <div className="application-queue-tabs" role="group" aria-label="Раздел заявок">
            <button type="button" aria-pressed={view === "active" && !needle} onClick={() => {
              setView("active"); setStatus(""); setSearch(""); setQuery(""); onClear();
            }}>Требуют действия</button>
            <button type="button" aria-pressed={view === "all" || !!needle} onClick={() => {
              setView("all"); setStatus(""); onClear();
            }}>Все, включая архив</button>
          </div>
          <div className="application-queue-fields">
            <label className="application-queue-search">
              <Icon name="search" width="18" height="18" />
              <input aria-label="Поиск заявок" type="search" placeholder="Ник, Static ID или Discord ID" maxLength={80}
              title="Имя персонажа, Static ID, Discord ID или номер заявки"
              value={search} onChange={(event) => { onClear(); setSearch(event.currentTarget.value); }} />
            </label>
            <select aria-label="Фильтр по статусу" value={status} onChange={(event) => {
              const next = event.currentTarget.value as typeof status;
              if (next && closedApplicationStatuses.includes(next)) setView("all");
              onClear(); setStatus(next);
            }}>
              {applicationFilters.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
            </select>
          </div>
        </form>
        <span className="sr-only" role="status">{shareStatus === "copied" ? "Ссылка для кандидата скопирована" : ""}</span>
        {shareStatus === "manual" ? <label className="application-share-fallback">
          Скопируйте ссылку для кандидата вручную
          <input autoFocus readOnly value={candidateJoinUrl} onFocus={(event) => event.currentTarget.select()} />
        </label> : null}
      </div>
      {needle === query ? <StaffApplicationArchive key={JSON.stringify([query, filter])} query={query} filter={filter}
        selectedId={selectedId} onSelect={onSelect} onClear={onClear} onBack={onBack} />
        : <LoadingState label="Ищем в архиве…" />}
    </section>
  );
}

function StaffApplicationArchive({ query, filter, selectedId, onSelect, onClear, onBack }: {
  query: string; filter: QueueFilter; selectedId: string | null; onSelect: (id: string) => void;
  onClear: () => void; onBack: () => void;
}) {
  const [cursors, setCursors] = useState<Array<string | null>>([null]);
  const [skippedEmpty, setSkippedEmpty] = useState(false);
  const cursor = cursors[cursors.length - 1];
  const advanceEmpty = useCallback((next: string) => {
    setSkippedEmpty(true);
    setCursors((current) => [...current, next]);
  }, []);

  return <StaffApplicationResults
    key={cursor ?? ""}
    query={query}
    filter={filter}
    cursor={cursor}
    page={cursors.length}
    selectedId={selectedId}
    onSelect={onSelect}
    onBack={onBack}
    onPrevious={() => { onClear(); setCursors((current) => current.slice(0, -1)); }}
    onNext={(next) => { onClear(); setCursors((current) => [...current, next]); }}
    advanceEmpty={!selectedId && !skippedEmpty && query.length >= 2 && cursors.length === 1 ? advanceEmpty : undefined}
  />;
}

function useNarrowApplications() {
  const [narrow, setNarrow] = useState(() => window.innerWidth <= 960);
  useEffect(() => {
    const media = window.matchMedia?.("(max-width: 960px)");
    if (!media) return;
    const update = () => setNarrow(media.matches);
    update();
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  return narrow;
}

function StaffApplicationResults({ query, filter, cursor, page, selectedId, onSelect, onBack, onPrevious, onNext, advanceEmpty }: {
  query: string;
  filter: QueueFilter;
  cursor: string | null;
  page: number;
  selectedId: string | null;
  onSelect: (id: string) => void;
  onBack: () => void;
  onPrevious: () => void;
  onNext: (next: string) => void;
  advanceEmpty?: (next: string) => void;
}) {
  const { status } = useAuth();
  const narrow = useNarrowApplications();
  const request = useMemo<RequestInit>(() => ({
    method: "POST",
    body: JSON.stringify({
      q: query || undefined,
      status: filter === "action_required" ? undefined : filter || undefined,
      action_required: filter === "action_required" || undefined,
      cursor: cursor ?? undefined,
    }),
  }), [query, filter, cursor]);
  const resource = useResource<StaffApplicationsResponse>(status === "authenticated" ? "/api/staff/applications/search" : null, request);
  const [defaultId, setDefaultId] = useState<string | null>(null);
  const [viewedStatuses, setViewedStatuses] = useState<Record<string, ApplicationQueueStatus>>({});
  const detailPanel = useRef<HTMLDivElement>(null);
  const listPanel = useRef<HTMLElement>(null);
  const lastSelected = useRef<string | null>(null);
  const results = resource.data?.applications ?? [];
  const nextCursor = resource.data?.next_cursor;
  const firstId = query ? undefined : results[0]?.application_id;
  const activeId = selectedId ?? (narrow ? undefined : defaultId ?? firstId);

  useEffect(() => {
    if (firstId) setDefaultId(current => current ?? firstId);
  }, [firstId]);

  useEffect(() => {
    if (!advanceEmpty || !nextCursor || resource.loading || resource.error || results.length) return;
    const timer = window.setTimeout(() => advanceEmpty(nextCursor), 160);
    return () => window.clearTimeout(timer);
  }, [advanceEmpty, nextCursor, resource.loading, resource.error, results.length]);

  const rememberStatus = useCallback(({ application_id, status, updated_at, version }: ApplicationRecord) => {
    setViewedStatuses((current) => current[application_id]?.version >= version
      ? current
      : { ...current, [application_id]: { status, updated_at, version } });
  }, []);

  useLayoutEffect(() => {
    const panel = detailPanel.current;
    if (panel) panel.scrollTop = 0;
    if (narrow && selectedId && panel) {
      panel.focus({ preventScroll: true });
      panel.scrollIntoView({ behavior: "instant", block: "start" });
    } else if (narrow && lastSelected.current) {
      Array.from(listPanel.current?.querySelectorAll<HTMLButtonElement>("[data-application-id]") ?? [])
        .find(row => row.dataset.applicationId === lastSelected.current)?.focus({ preventScroll: true });
    }
    lastSelected.current = selectedId;
  }, [activeId, narrow, selectedId]);

  return (
    <>
      {(status === "loading" || resource.loading) && !resource.data
        ? <LoadingState label={query ? "Ищем в архиве…" : "Загружаем заявки…"} /> : null}
      {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
      {resource.data ? (
        <div className={cx("admin-master-detail", selectedId && "admin-master-detail--selected")}>
          <div className="application-queue">
            {page > 1 || nextCursor ? (
              <nav className="application-queue__pages" aria-label="Страницы заявок">
                {page > 1 ? <Button type="button" variant="quiet" onClick={onPrevious}>Назад</Button> : null}
                <span>Страница {page}</span>
                {nextCursor && (!advanceEmpty || results.length > 0) ? <Button type="button" variant="quiet" onClick={() => onNext(nextCursor)}>
                  {results.length ? "Дальше" : "Искать дальше"}
                </Button> : null}
              </nav>
            ) : null}
            <section className="admin-list" aria-label="Список заявок" ref={listPanel}>
              {results.length === 0 && nextCursor ? <EmptyState title="Здесь совпадений нет">
                {advanceEmpty ? "Проверяем следующую часть архива…" : "Поиск можно продолжить в следующей части архива."}
              </EmptyState> : null}
              {results.length === 0 && !nextCursor ? <EmptyState title={
                query ? (page === 1 ? "Заявки не найдены" : "Дальше совпадений нет") : "Очередь пуста"
              }>
                {query ? "Уточните запрос или выберите другой статус." : "На этой странице нет заявок с выбранным статусом."}
              </EmptyState> : null}
              {results.map((record) => {
                const viewed = viewedStatuses[record.application_id];
                const latest = viewed && viewed.version >= record.version ? viewed : record;
                const isSelected = activeId === record.application_id;
                return <button key={record.application_id} data-application-id={record.application_id}
                  className={cx("admin-list__item", isSelected && "is-selected")} type="button"
                  aria-pressed={isSelected} onClick={() => onSelect(record.application_id)}>
                  <div>
                    <strong>{record.character_name || "Заявка в семью"}</strong>
                    <div className="application-queue__meta">
                      {record.static_id ? <span>#{record.static_id}</span> : null}
                      <time dateTime={latest.updated_at}>{formatDate(latest.updated_at, true)}</time>
                    </div>
                  </div>
                  <StatusMark {...applicationStatus[latest.status]} />
                </button>;
              })}
            </section>
          </div>
          {activeId ? <div className="application-detail-panel" ref={detailPanel} tabIndex={-1} role="region" aria-label="Карточка заявки">
            {selectedId ? <Button type="button" variant="quiet" className="application-return" onClick={onBack}>
              К списку заявок
            </Button> : null}
            <StaffApplicationPane key={activeId} applicationId={activeId} onViewed={rememberStatus} onChanged={resource.reload} />
          </div> : !narrow && results.length > 0 ? <EmptyState title="Выберите заявку">Анкета откроется здесь.</EmptyState> : null}
        </div>
      ) : null}
    </>
  );
}

function StaffApplicationPane({ applicationId, onViewed, onChanged }: {
  applicationId: string;
  onViewed?: (record: ApplicationRecord) => void;
  onChanged?: () => Promise<void>;
}) {
  const { me } = useAuth();
  const mutation = useMutationState();
  const drafts = useContext(ApplicationDrafts);
  const [draft, setDraft] = useState(() => drafts?.get(applicationId) ?? emptyApplicationDraft);
  const { reason, privateNote } = draft;
  const reviewNotes = useRef<HTMLDetailsElement>(null);
  const reasonField = useRef<HTMLTextAreaElement>(null);
  const detail = useResource<StaffApplicationDetailResponse>(`/api/staff/applications/${encodeURIComponent(applicationId)}`, undefined, {
    live: !reason && !privateNote && !mutation.pending,
  });
  const selected = detail.data?.application;
  const updateDraft = (field: keyof ApplicationDraft, value: string) => {
    const updated = { ...draft, [field]: value };
    if (updated.reason || updated.privateNote) drafts?.set(applicationId, updated);
    else drafts?.delete(applicationId);
    setDraft(updated);
  };

  useEffect(() => {
    if (selected?.application_id === applicationId && !detail.error) onViewed?.(selected);
  }, [applicationId, detail.error, onViewed, selected]);

  const transition = async (record: ApplicationRecord, action: string, status?: ApplicationStatus) => {
    const result = await mutation.run(
      async () => {
        const signal = AbortSignal.timeout(12_000);
        try {
          const result = await apiRequest<{ ok: true; application: ApplicationRecord }>(
            `/api/staff/applications/${encodeURIComponent(record.application_id)}/transition`,
            {
              method: "POST", signal,
              body: JSON.stringify({ action, status, expected_version: record.version, reason, private_note: privateNote }),
            },
          );
          if (result?.ok !== true || result.application?.application_id !== record.application_id) {
            await Promise.all([detail.reload(), onChanged?.()]);
            throw new Error("Не удалось подтвердить изменение этой заявки.");
          }
          return result;
        } catch (error) {
          if (error instanceof ApiError && error.status === 409) await Promise.all([detail.reload(), onChanged?.()]);
          if (signal.aborted && !(error instanceof ApiError)) {
            await Promise.all([detail.reload(), onChanged?.()]);
            throw new Error("Сервер не подтвердил решение вовремя. Проверьте текущий статус заявки перед повтором.");
          }
          throw error;
        }
      },
      status === "accepted_pending_role"
        ? "Одобрение сохранено. Бот проверит выдачу роли в Discord."
        : "Статус заявки обновлён.",
    );
    if (result) {
      if (drafts?.get(applicationId) === draft) drafts.delete(applicationId);
      setDraft(emptyApplicationDraft);
      await Promise.all([detail.reload(), onChanged?.()]);
    }
  };

  const retryCandidateNotice = async (record: ApplicationRecord) => {
    await mutation.run(async () => {
      try {
        const result = await apiRequest<{ ok: true }>(
          `/api/staff/applications/${encodeURIComponent(record.application_id)}/retry-candidate-notice`,
          { method: "POST", signal: AbortSignal.timeout(12_000), body: JSON.stringify({ expected_version: record.version }) },
        );
        if (result?.ok !== true) throw new Error("Сервер не подтвердил повторную отправку.");
        return result;
      } finally {
        await detail.reload();
      }
    }, "Бот повторит доставку сообщения кандидату.");
  };

  if (detail.error || (selected && selected.application_id !== applicationId)) {
    return <ErrorState message={detail.error ?? "Не удалось открыть выбранную заявку."} onRetry={() => void detail.reload()} />;
  }
  if (!selected) return <LoadingState label="Загружаем заявку…" />;

  const returnCase = detail.data?.return_case;
  const transfer = detail.data?.identity_transfer;
  const hasDecisionPermission = me?.permissions.application_decisions === true;
  const ownApplication = detail.data?.is_own_application === true;
  const canReview = !ownApplication && (!transfer || transfer.leadership) && (!returnCase || returnCase.can_decide);
  const canDecide = hasDecisionPermission && canReview;
  const canApprove = canDecide && (!transfer || (transfer.confirmed_at !== null && !transfer.recheck_required)) && ["new", "in_review", "interview"].includes(selected.status);
  const canDecline = canDecide && ["new", "in_review", "needs_info", "interview"].includes(selected.status);
  const pendingRole = selected.status === "accepted_pending_role";
  const roleReview = pendingRole && selected.role_review_required === true;
  const approverRecheck = pendingRole && selected.role_approver_recheck_required === true;
  const admissionAnnulled = detail.data?.admission_annulled === true;
  return <section className="admin-detail" aria-label="Сохранённая заявка" aria-busy={detail.loading}>
    <header>
      <div className="application-heading__title">
        <h2>{applicationName(selected)}</h2>
        <StatusMark {...(roleReview ? { label: "Требуется сверка FQ", tone: "warning" }
          : approverRecheck ? { label: "Нужно подтвердить решение", tone: "warning" }
          : selected.status === "withdrawn" && selected.closure_reason
          ? { label: "Закрыта", tone: "neutral" }
          : applicationStatus[selected.status])} />
      </div>
      <div className="application-heading__meta">
        <p>Подана {formatDate(selected.submitted_at, true)}</p>
        <p>Последнее изменение {formatDate(selected.updated_at, true)}</p>
        <a className="text-link" href={`https://discord.com/users/${selected.applicant_user_id}`} target="_blank" rel="noreferrer">Профиль кандидата в Discord</a>
      </div>
    </header>
    {!selected.closed_at && (ownApplication || (selected.status === "new" && canApprove) || (transfer && !pendingRole)) ? null : <Notice tone={admissionAnnulled ? "success" : pendingRole ? "warning" : "info"}>
      {admissionAnnulled ? "Приём аннулирован, профиль отвязан"
        : roleReview ? "Выдача роли приостановлена. Проверьте роль FQ у кандидата. Если роль есть, нажмите «Принять» в карточке заявки в Discord."
        : approverRecheck ? "У сотрудника, одобрившего заявку, больше нет нужных прав. Рекрутеру или руководителю с правом принимать заявки нужно нажать «Принять» в карточке заявки в Discord."
        : (selected.status === "withdrawn" && selected.closure_reason) || applicationNextStep[selected.status]}
    </Notice>}
    {mutation.error ? <Notice tone="error">{mutation.error}</Notice> : null}
    {mutation.message ? <Notice tone="success">{mutation.message}</Notice> : null}
    {returnCase ? <StaffApplicationReturn dossier={returnCase} closed={selected.closed_at !== null} /> : null}
    {transfer ? <StaffApplicationTransfer key={selected.application_id} transfer={transfer} status={selected.status}
      applicationId={selected.application_id} applicantUserId={selected.applicant_user_id} version={selected.version}
      onResolved={async () => { await Promise.all([detail.reload(), onChanged?.()]); }} /> : null}
    {detail.data?.delivery ? <StaffApplicationDelivery delivery={detail.data.delivery}
      onRetry={hasDecisionPermission && !mutation.pending ? () => void retryCandidateNotice(selected) : undefined} /> : null}
    {selected.status === "accepted" && selected.closed_at !== null && detail.data?.can_annul_application === true
      ? <StaffApplicationAnnul applicationId={selected.application_id} version={selected.version}
          onResolved={async () => { await Promise.all([detail.reload(), onChanged?.()]); }} /> : null}
    {selected.closed_at === null && ownApplication && <p className="family-fast-review" role="status">
      Это твоя заявка. Её должен рассмотреть другой сотрудник.
    </p>}
    {selected.closed_at === null && !pendingRole && canReview ? <section className="application-review" aria-label="Решение по заявке">
        {canApprove && selected.status === "new" && <p className="family-fast-review">
          Уже проверили анкету и Static ID? Можно сразу одобрить заявку. Бот подтвердит роль и запишет решение. Если нужна беседа, возьмите заявку в работу.
        </p>}
      <div className="review-actions">
        {selected.status === "new" ? <Button disabled={mutation.pending} onClick={() => void transition(selected, "claim")}>Взять в работу</Button> : null}
        {selected.status === "needs_info" ? <Button disabled={mutation.pending} onClick={() => void transition(selected, "in_review", "in_review")}>Вернуть в работу</Button> : null}
        {selected.status === "in_review" ? <Button disabled={mutation.pending} onClick={() => void transition(selected, "interview", "interview")}>Перевести на этап обзвона</Button> : null}
        {selected.status === "in_review" ? <Button variant="secondary" disabled={mutation.pending} onClick={() => void transition(selected, "needs_info", "needs_info")}>{returnCase ? "Уточнить анкету" : "Запросить сведения"}</Button> : null}
        {canApprove ? <Button disabled={mutation.pending} onClick={() => void transition(selected, "accepted_pending_role", "accepted_pending_role")}>Одобрить и выдать роль</Button> : null}
        {canDecline ? <Button variant="quiet" disabled={mutation.pending} onClick={() => {
          if (reviewNotes.current) reviewNotes.current.open = true;
          reasonField.current?.focus();
        }}>Отклонить</Button> : null}
        {canDecline ? <Button variant="quiet" disabled={mutation.pending}
          onClick={() => void transition(selected, "check_refused", "check_refused")}>Зафиксировать отказ от проверки</Button> : null}
      </div>
      {canDecline ? <StaffApplicationInterview key={selected.application_id} application={selected} disabled={mutation.pending}
        onChanged={async () => { await Promise.all([detail.reload(), onChanged?.()]); }} /> : null}
      <details ref={reviewNotes} className="application-review__notes" open={reason || privateNote ? true : undefined}>
        <summary>Причина и закрытая заметка</summary>
        <div className="review-fields">
          <label><span>Причина для участника</span>
            <textarea ref={reasonField} rows={2} value={reason} disabled={mutation.pending}
              onChange={(event) => updateDraft("reason", event.currentTarget.value)} maxLength={1000} /></label>
          <label><span>Закрытая заметка</span>
            <textarea rows={2} value={privateNote} disabled={mutation.pending}
              onChange={(event) => updateDraft("privateNote", event.currentTarget.value)} maxLength={2000} /></label>
        </div>
        {canDecline ? <Button variant="danger"
          disabled={mutation.pending || !reason.trim()} onClick={() => void transition(selected, "rejected", "rejected")}>Отклонить заявку</Button> : null}
      </details>
    </section> : null}
    {selected.personal_data ? <StaffApplicationAnswers record={selected} /> : <Notice tone="warning">Персональная часть заявки удалена.</Notice>}
    <StaffApplicationTimeline events={detail.data?.timeline ?? []} />
    <StaffApplicationHistory previous={detail.data?.previous_applications ?? []} />
  </section>;
}

function StaffApplicationAnnul({ applicationId, version, onResolved }: {
  applicationId: string;
  version: number;
  onResolved: () => Promise<void>;
}) {
  const [reason, setReason] = useState("");
  const mutation = useMutationState();

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const confirmedReason = reason.trim();
    if (mutation.pending || !confirmedReason) return;
    if (!window.confirm("Аннулировать приём, отвязать профиль и снять семейную роль FQ?")) return;
    await mutation.run(async () => {
      const signal = AbortSignal.timeout(12_000);
      try {
        const result = await apiRequest<{ ok: true }>(`/api/staff/applications/${encodeURIComponent(applicationId)}/annul`, {
          method: "POST", signal, body: JSON.stringify({ expected_version: version, reason: confirmedReason }),
        });
        if (result?.ok !== true) throw new Error("Сервер не подтвердил аннулирование. Проверьте статус заявки.");
      } catch (error) {
        if (signal.aborted && !(error instanceof ApiError)) {
          throw new Error("Сервер не подтвердил аннулирование вовремя. Проверьте статус заявки перед повтором.");
        }
        throw error;
      } finally {
        await onResolved();
      }
    }, "");
  }

  return <details className="application-review__notes">
    <summary>Аннулировать приём и отвязать профиль</summary>
    <form onSubmit={submit}>
      <p>Семейная роль FQ будет снята. Участник останется на сервере Discord.</p>
      <div className="review-fields">
        <label><span>Причина аннулирования</span>
          <textarea value={reason} onChange={(event) => setReason(event.currentTarget.value)} rows={2}
            required maxLength={1000} disabled={mutation.pending} />
        </label>
      </div>
      {mutation.error ? <Notice tone="error">{mutation.error}</Notice> : null}
      <Button type="submit" variant="danger" disabled={mutation.pending || !reason.trim()}>Подтвердить аннулирование</Button>
    </form>
  </details>;
}

const applicationDeliveryDate = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow",
});

function StaffApplicationReturn({ dossier, closed }: { dossier: ApplicationReturnCase; closed: boolean }) {
  const previous = dossier.previous_decision;
  const activation = dossier.post_acceptance;
  const rosterPresence = (present: boolean | null) => present === null ? "Не проверено" : present ? "В составе" : "Нет в составе";
  const discordProfile = (id: string) => <a href={`https://discord.com/users/${id}`} target="_blank" rel="noreferrer">Discord · {id}</a>;
  return <section className="application-delivery" aria-label="Возвращение в семью">
    <h3>Возвращение в семью · №{dossier.case_id}</h3>
    {!closed && !dossier.current ? <Notice tone="warning">Заявка относится к прежнему входу. Найдите актуальную анкету кандидата.</Notice>
      : !closed && dossier.requires_leadership ? <Notice tone="warning">Решение по этому возвращению принимает руководство.</Notice> : null}
    <dl>
      <dt>Завершение прежнего участия</dt>
      <dd>{returnExitLabel[dossier.exit_kind]} · {formatDate(new Date(dossier.exit_at * 1000).toISOString(), true)}
        {dossier.exit_actor_id ? <> · {discordProfile(dossier.exit_actor_id)}</> : null}
        {dossier.exit_reason ? <p>{dossier.exit_reason}</p> : null}</dd>
      {dossier.returned_at ? <><dt>Возвращение подтверждено</dt>
        <dd>{formatDate(new Date(dossier.returned_at * 1000).toISOString(), true)}</dd></> : null}
      {previous ? <><dt>Предыдущая заявка</dt>
        <dd><Link className="text-link" to={`/staff/applications?application=${encodeURIComponent(previous.application_id)}`}>
          {applicationStatus[previous.status].label} · {formatDate(previous.closed_at, true)}
        </Link>{previous.public_reason ? <p>{previous.public_reason}</p> : null}</dd></> : null}
      {!closed ? <><dt>Ответственный</dt>
        <dd>{dossier.reviewer_user_id ? discordProfile(dossier.reviewer_user_id) : "Ожидает назначения"}
          {dossier.due_at ? <> · срок {applicationDeliveryDate.format(new Date(dossier.due_at))} МСК</> : null}
          {dossier.reassigned_count ? <> · передач {dossier.reassigned_count}</> : null}</dd></> : null}
      {dossier.assignment_history?.length ? <><dt>Назначения</dt><dd><ul>{dossier.assignment_history.map((assignment) =>
        <li key={assignment.assigned_at + assignment.reviewer_user_id}>
          {formatDate(assignment.assigned_at, true)} · {assignment.previous_reviewer_user_id
            ? <>{discordProfile(assignment.previous_reviewer_user_id)} → </> : null}{discordProfile(assignment.reviewer_user_id)}
        </li>)}</ul></dd></> : null}
      <dt>Состав Majestic</dt>
      <dd>{dossier.roster_status === "ready" ? "Состав подтверждён" : "Не проверено"}
        {dossier.roster_observed_at ? <> · снимок {applicationDeliveryDate.format(new Date(dossier.roster_observed_at))} МСК</> : null}</dd>
      {dossier.submitted_static_id ? <><dt>Static ID из новой заявки</dt><dd>#{dossier.submitted_static_id} · {rosterPresence(dossier.submitted_static_present)}</dd></> : null}
      {dossier.conflicting_discord_id ? <><dt>Привязка требует сверки</dt><dd>{discordProfile(dossier.conflicting_discord_id)}</dd></> : null}
      {dossier.characters.length ? <><dt>Привязанные персонажи</dt><dd><ul>{dossier.characters.map((character) => <li key={character.static_id}>
        {character.name ? `${character.name} · ` : ""}#{character.static_id} · {character.secondary ? "твинк" : "основной"} · {rosterPresence(character.present)}
      </li>)}</ul></dd></> : null}
      {dossier.differences.length ? <><dt>Изменения в новой анкете</dt><dd><ul>{dossier.differences.map((change) => <li key={change.field}>
        {change.field === "static_id" ? "Static ID" : "Игровой ник"} · {change.before} → {change.after}
      </li>)}</ul></dd></> : null}
      {activation ? <>
        <dt>Ник Discord</dt>
        <dd>{{ synced: "Обновлён", pending: "Ожидает синхронизации", blocked: "Discord заблокировал изменение", unverified: "Не проверено" }[activation.nickname]}</dd>
        <dt>Семейный кабинет</dt>
        <dd>{{ ready: "Доступ открыт", unavailable: "Семейный доступ закрыт", unverified: "Не проверено" }[activation.cabinet]}</dd>
      </> : null}
    </dl>
  </section>;
}

function StaffApplicationDelivery({ delivery, onRetry }: { delivery: ApplicationDelivery; onRetry?: () => void }) {
  const [unlocked, setUnlocked] = useState<string>();
  const retryAvailableAt = delivery.candidate.retry_available_at;
  useEffect(() => {
    if (!retryAvailableAt) return;
    const timer = window.setTimeout(() => setUnlocked(retryAvailableAt), Math.max(0, Date.parse(retryAvailableAt) - Date.now()));
    return () => window.clearTimeout(timer);
  }, [retryAvailableAt]);
  const rows = [
    ["Решение по заявке", delivery.decision], ["Роль в Discord", delivery.role],
    ["Уведомление кандидата", delivery.candidate], ["Канал заявки", delivery.channel],
  ] as const;
  return <section className="application-delivery" aria-label="Выполнение решения">
    <h3>Выполнение решения</h3>
    <dl className="application-delivery__steps">
      {rows.map(([label, step]) => <div key={label}>
        <dt>{label}</dt>
        <dd>
          <strong>{deliveryStatusLabels[step.status]}</strong>
          {step.confirmed_at ? <small>{applicationDeliveryDate.format(new Date(step.confirmed_at))} МСК</small> : null}
          {step.next_retry_at ? <small>Следующая попытка {applicationDeliveryDate.format(new Date(step.next_retry_at))} МСК</small> : null}
          {step.retry_available_at && step.retry_available_at !== unlocked ? <small>
            Повтор доступен с {applicationDeliveryDate.format(new Date(step.retry_available_at))} МСК
          </small> : null}
          {(step.can_retry || (step.retry_available_at && step.retry_available_at === unlocked)) && onRetry
            ? <Button type="button" variant="quiet" onClick={onRetry}>Повторить сообщение</Button> : null}
        </dd>
      </div>)}
    </dl>
  </section>;
}

function StaffApplicationAnswers({ record }: { record: ApplicationRecord }) {
  const answers = applicationAnswers(record);
  const screenshot = `/api/staff/applications/${encodeURIComponent(record.application_id)}/screenshot`;
  return <>
    <dl className="application-answers application-fields">{applicationFields.map(([label, ...keys]) => {
      const value = keys.map((key) => answers[key]).find((item) => (typeof item === "string" && item.trim()) || typeof item === "number");
      const wide = keys.some((key) => ["about", "family_games", "join_reason"].includes(key));
      return value !== undefined ? <div className={wide ? "application-field--wide" : undefined} key={label}><dt>{label}</dt><dd>{String(value)}</dd></div> : null;
    })}</dl>
    {record.screenshot_available ? <figure className="application-screenshot">
      <figcaption>Скриншот заявки</figcaption>
      <ImagePreview key={screenshot} src={screenshot} alt="Скриншот заявки" fallback={<p>Скриншот недоступен.</p>} />
    </figure> : null}
  </>;
}

function StaffApplicationTimeline({ events }: { events: AuditEvent[] }) {
  if (!events.length) return null;
  return <details className="application-history">
    <summary>История заявки</summary>
    <ol className="application-timeline">
      {events.map((event) => {
        const facts = auditFacts(event);
        return <li key={event.event_id}>
          <time dateTime={event.created_at}>{formatDate(event.created_at, true)}</time>
          <div>
            <strong>{auditActionLabel(event)}</strong>
            {facts.length ? <p>{facts.join(" · ")}</p> : null}
          </div>
        </li>;
      })}
    </ol>
  </details>;
}

function StaffApplicationHistory({ previous }: { previous: PreviousApplication[] }) {
  const location = useLocation();
  const fromQueue = location.state?.applicationQueue === true;
  return <details className="application-history">
    <summary>Предыдущие заявки</summary>
    {previous.length === 0 ? <p>У кандидата нет предыдущих заявок.</p> : null}
    {previous.length ? <dl className="application-answers">{previous.map((entry) => (
      <div key={entry.application_id}>
        <dt><Link to={`/staff/applications?application=${encodeURIComponent(entry.application_id)}`}
          replace={fromQueue} state={fromQueue ? { applicationQueue: true } : undefined} preventScrollReset={fromQueue}>
          <time dateTime={entry.submitted_at}>{formatDate(entry.submitted_at, true)}</time></Link></dt>
        <dd><StatusMark {...applicationStatus[entry.status]} /></dd>
      </div>
    ))}</dl> : null}
  </details>;
}

interface NewsDraft {
  slug: string;
  title: string;
  summary: string;
  body: string;
  cover_url: string;
  status: "draft" | "published";
}

const emptyNewsDraft: NewsDraft = {
  slug: "",
  title: "",
  summary: "",
  body: "",
  cover_url: "",
  status: "draft",
};

export function StaffNewsPage() {
  const resource = useResource<NewsListResponse>("/api/staff/news");
  const mutation = useMutationState();
  const [draft, setDraft] = useState<NewsDraft>(emptyNewsDraft);
  const editing = resource.data?.items.find((item) => item.slug === draft.slug);

  const choose = (article: NewsArticle) => setDraft({
    slug: article.slug,
    title: article.title,
    summary: article.summary,
    body: article.body || "",
    cover_url: article.cover_url || "",
    status: article.status,
  });

  const save = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const slug = draft.slug.trim().toLowerCase();
    const result = await mutation.run(
      () => jsonMutation<{ ok: true; article: NewsArticle }>(
        `/api/staff/news/${encodeURIComponent(slug)}`,
        "PUT",
        { title: draft.title, summary: draft.summary, body: draft.body, cover_url: draft.cover_url.trim() || null, status: draft.status },
      ),
      "Черновик сохранён.",
    );
    if (result) {
      await resource.reload();
      choose(result.article);
    }
  };

  const publish = async (article: NewsArticle, action: "publish" | "unpublish") => {
    const result = await mutation.run(
      () => jsonMutation<{ ok: true; article: NewsArticle }>(
        `/api/staff/news/${encodeURIComponent(article.slug)}/publish`,
        "POST",
        { action },
      ),
      action === "publish" ? "Новость опубликована." : "Новость снята с публикации.",
    );
    if (result) {
      await resource.reload();
      choose(result.article);
    }
  };

  return (
    <section className="staff-news">
      <PageTitle title="Новости" actions={<Button variant="secondary" onClick={() => setDraft(emptyNewsDraft)}>Новый черновик</Button>} />
      {mutation.error ? <Notice tone="error">{mutation.error}</Notice> : null}
      {mutation.message ? <Notice tone="success">{mutation.message}</Notice> : null}
      {resource.loading ? <LoadingState /> : null}
      {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
      {resource.data?.items.length ? <label className="staff-news__mobile-picker">
        <span>Публикация</span>
        <select value={editing?.slug ?? ""} onChange={(event) => {
          const article = resource.data?.items.find((item) => item.slug === event.currentTarget.value);
          if (article) choose(article);
          else setDraft(emptyNewsDraft);
        }}>
          <option value="">Новый черновик</option>
          {resource.data.items.map((article) => <option key={article.slug} value={article.slug}>{article.title}</option>)}
        </select>
      </label> : null}
      <div className="admin-master-detail admin-master-detail--news">
        <section className="admin-list" aria-label="Список новостей">
          {resource.data?.items.length === 0 ? <EmptyState title="Публикаций нет">Создайте первый черновик.</EmptyState> : null}
          {resource.data?.items.map((article) => <button key={article.slug} className={cx("admin-list__item", draft.slug === article.slug && "is-selected")} type="button" aria-pressed={draft.slug === article.slug} onClick={() => choose(article)}><strong>{article.title}</strong><StatusMark label={article.status === "published" ? "Опубликована" : "Черновик"} tone={article.status === "published" ? "success" : "neutral"} /><time dateTime={article.updated_at}>{formatDate(article.updated_at, true)}</time></button>)}
        </section>
        <section className="admin-detail">
          <header className="news-editor-heading"><h2>{editing ? "Редактирование" : "Новая публикация"}</h2><StatusMark label={editing?.status === "published" ? "Опубликована" : "Черновик"} tone={editing?.status === "published" ? "success" : "neutral"} /></header>
          <form className="stack-form news-editor" onSubmit={(event) => void save(event)}>
            <div className="news-editor__identity">
              <label><span>Заголовок</span><input required maxLength={160} value={draft.title} onChange={(event) => setDraft({ ...draft, title: event.target.value })} /></label>
              <label><span>Адрес (slug)</span><input required pattern="[a-z0-9]+(?:-[a-z0-9]+)*" maxLength={100} value={draft.slug} disabled={Boolean(editing)} onChange={(event) => setDraft({ ...draft, slug: event.target.value })} placeholder="weekly-briefing" /></label>
            </div>
            <label><span>Краткое описание</span><textarea required rows={3} maxLength={500} value={draft.summary} onChange={(event) => setDraft({ ...draft, summary: event.target.value })} /></label>
            <label><span>Текст</span><textarea required rows={8} maxLength={20000} value={draft.body} onChange={(event) => setDraft({ ...draft, body: event.target.value })} placeholder="Абзацы разделяются пустой строкой" /></label>
            <label><span>URL обложки</span><input type="url" value={draft.cover_url} onChange={(event) => setDraft({ ...draft, cover_url: event.target.value })} placeholder="Необязательно" /></label>
            <div className="form-button-row"><Button type="submit" disabled={mutation.pending}>{mutation.pending ? "Сохраняем…" : "Сохранить черновик"}</Button>{editing ? <Button type="button" variant={editing.status === "published" ? "danger" : "secondary"} disabled={mutation.pending} onClick={() => void publish(editing, editing.status === "published" ? "unpublish" : "publish")}>{editing.status === "published" ? "Снять с публикации" : "Опубликовать"}</Button> : null}</div>
          </form>
        </section>
      </div>
    </section>
  );
}

export function StaffOrdersPage() {
  const mutation = useMutationState();
  const [reason, setReason] = useState<Record<string, string>>({});
  const [filters, setFilters] = useState({ status: "pending", search: "", page: 1 });
  const inFlight = useRef(false);
  const attempts = useRef(new Map<string, { body: string; key: string }>());
  const query = new URLSearchParams({ status: filters.status, page: String(filters.page), q: filters.search.trim() });
  const resource = useResource<OrdersResponse & { pending_count: number; has_more: boolean }>(`/api/staff/orders?${query}`, undefined, {
    live: !mutation.pending && !Object.values(reason).some(Boolean),
  });
  const orders = resource.data?.orders ?? [];
  const pendingCount = resource.data?.pending_count;
  const transition = async (order: ShopOrder, action: "fulfill" | "refund") => {
    const note = reason[order.order_id]?.trim();
    if (inFlight.current || !note) return;
    const operation = `${order.order_id}/${action}`;
    const body = JSON.stringify({ action, reason: note });
    const previous = attempts.current.get(operation);
    const key = previous?.body === body ? previous.key : crypto.randomUUID();
    attempts.current.set(operation, { body, key });
    inFlight.current = true;
    try {
      const result = await mutation.run(
        () => apiRequest<{ ok: true; order: ShopOrder }>(`/api/staff/orders/${encodeURIComponent(order.order_id)}/transition`, {
          method: "POST", body, headers: { "Idempotency-Key": key }, signal: AbortSignal.timeout(12_000),
        }),
        action === "fulfill" ? "Заказ отмечен исполненным." : "Средства возвращены участнику.",
      );
      if (result) {
        attempts.current.delete(operation);
        setReason(current => {
          const remaining = { ...current };
          delete remaining[order.order_id];
          return remaining;
        });
        await resource.reload();
      }
    } finally {
      inFlight.current = false;
    }
  };
  return (
    <section className="staff-orders">
      <PageTitle title="Выдача заказов" />
      <div className="panel staff-orders__filters" role="search" aria-label="Фильтры заказов">
        <label><span>Статус</span><select disabled={mutation.pending} value={filters.status} onChange={(event) => setFilters({ ...filters, status: event.currentTarget.value, page: 1 })}>
          <option value="pending">{pendingCount === undefined ? "К выдаче" : `К выдаче (${pendingCount})`}</option><option value="all">Все заказы</option>
          <option value="fulfilled">Исполненные</option><option value="refunded">Возвраты</option><option value="cancelled">Отменённые</option>
        </select></label>
        <label><span>Поиск заказа</span><input type="search" placeholder="Название бонуса, Discord ID или номер заказа" maxLength={80}
          disabled={mutation.pending} value={filters.search} onChange={(event) => setFilters({ ...filters, search: event.currentTarget.value, page: 1 })} /></label>
      </div>
      {mutation.error ? <Notice tone="error">{mutation.error}</Notice> : null}
      {mutation.message ? <Notice tone="success">{mutation.message}</Notice> : null}
      {resource.loading ? <LoadingState /> : null}
      {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
      {resource.data && !orders.length ? <EmptyState title={filters.page > 1 ? "На этой странице нет заказов" : filters.search.trim() ? "Заказы не найдены" : filters.status === "pending" ? "Очередь выдачи пуста" : "Заказов нет"}>
        {filters.page > 1 ? "Вернитесь на предыдущую страницу." : filters.search.trim() ? "Проверьте запрос или выберите другой статус." : filters.status === "pending" ? "Исполненные заказы доступны в фильтре по статусу." : "Здесь появятся заказы с выбранным статусом."}
      </EmptyState> : null}
      {!!orders.length && <div className="order-admin-list">{orders.map((order) => (
        <article key={order.order_id}>
          <div className="order-admin-list__main">
            <div><h2>{order.item_name}</h2>
              <p>{/^[1-9]\d{14,19}$/u.test(String(order.user_id))
                ? <a className="text-link" href={`https://discord.com/users/${order.user_id}`} target="_blank" rel="noreferrer">{order.user_id}</a>
                : <span>{order.user_id}</span>}
                {` · ${order.quantity} × ${formatNumber(order.unit_price)} · ${formatDate(order.created_at, true)}`}</p></div>
            <div className="staff-order__status"><StatusMark label={orderStatus[order.status] || order.status} tone={order.status === "fulfilled" ? "success" : order.status === "pending" ? "warning" : "neutral"} />
              <strong>{formatNumber(order.total_cost)} балл.</strong></div>
          </div>
          {order.status === "pending" || order.status === "fulfilled" ? <div className="order-admin-list__actions">
            <label><span>Обязательная причина действия</span><input required maxLength={500} value={reason[order.order_id] || ""} onChange={(event) => setReason((current) => ({ ...current, [order.order_id]: event.target.value }))} /></label>
            {order.status === "pending" && <Button disabled={mutation.pending || !(reason[order.order_id] || "").trim()} onClick={() => void transition(order, "fulfill")}>Отметить выданным</Button>}
            <Button variant="danger" disabled={mutation.pending || !(reason[order.order_id] || "").trim()} onClick={() => void transition(order, "refund")}>Вернуть баллы</Button>
          </div> : null}
        </article>
      ))}</div>}
      {resource.data && (filters.page > 1 || resource.data.has_more) && <nav className="form-button-row" aria-label="Страницы заказов">
        <Button type="button" variant="secondary" disabled={mutation.pending || filters.page === 1} onClick={() => setFilters({ ...filters, page: filters.page - 1 })}>Назад</Button>
        <span>Страница {filters.page}</span>
        <Button type="button" variant="secondary" disabled={mutation.pending || !resource.data.has_more} onClick={() => setFilters({ ...filters, page: filters.page + 1 })}>Дальше</Button>
      </nav>}
    </section>
  );
}

interface ShopDraft {
  item_id: string;
  name: string;
  description: string;
  price: string;
  stock: string;
  active: boolean;
  reason: string;
}

const emptyShopDraft: ShopDraft = { item_id: "", name: "", description: "", price: "", stock: "", active: true, reason: "" };
const staffShopPath = "/api/staff/shop/items";
type StaffShopItem = ShopItem & { revision: string };
type StaffShopResponse = { ok: true; items: StaffShopItem[] };

export function StaffShopPage() {
  const resource = useResource<StaffShopResponse>(staffShopPath);
  const [draft, setDraft] = useState<ShopDraft>(emptyShopDraft);
  const [editing, setEditing] = useState<StaffShopItem | null>(null);
  const [pending, setPending] = useState<"save" | "load" | null>(null);
  const [conflict, setConflict] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const inFlight = useRef(false);
  const submission = useRef<{ body: string; key: string } | null>(null);

  function openItem(item: StaffShopItem | null) {
    setEditing(item);
    setDraft(item ? {
      item_id: item.item_id,
      name: item.name,
      description: item.description,
      price: String(item.price),
      stock: item.stock === null ? "" : String(item.stock),
      active: item.active,
      reason: "",
    } : emptyShopDraft);
    setConflict(null);
    setError(null);
    setSaved(false);
    submission.current = null;
  }

  async function loadCurrent() {
    if (!conflict || inFlight.current) return;
    inFlight.current = true;
    setPending("load");
    setError(null);
    try {
      const { items } = await apiRequest<StaffShopResponse>(staffShopPath, { signal: AbortSignal.timeout(8_000) });
      const current = items.find(item => item.item_id === conflict);
      if (!current || !/^[a-f0-9]{64}$/.test(current.revision)) {
        throw new Error("Не удалось загрузить текущую версию позиции. Введённые значения сохранены в форме.");
      }
      openItem(current);
      void resource.reload();
    } catch (requestError) {
      setError(getErrorMessage(requestError));
    } finally {
      inFlight.current = false;
      setPending(null);
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current || conflict) return;
    if (editing && !/^[a-f0-9]{64}$/.test(editing.revision)) {
      setConflict(editing.item_id);
      return;
    }
    const itemId = draft.item_id.trim();
    const stock = draft.stock === "" ? null : Number(draft.stock);
    const body = JSON.stringify({
      item_id: itemId,
      name: draft.name,
      description: draft.description,
      price: Number(draft.price),
      active: draft.active,
      reason: draft.reason,
      expected_revision: editing?.revision ?? null,
      ...(!editing ? { stock } : stock !== editing.stock ? { stock, expected_stock: editing.stock } : {}),
    });
    const key = submission.current?.body === body ? submission.current.key : crypto.randomUUID();
    submission.current = { body, key };
    inFlight.current = true;
    setPending("save");
    setError(null);
    setSaved(false);
    try {
      await apiRequest<{ ok: true; item: StaffShopItem }>(staffShopPath, {
        method: "PUT", body, headers: { "Idempotency-Key": key }, signal: AbortSignal.timeout(12_000),
      });
      openItem(null);
      setSaved(true);
      void resource.reload();
    } catch (requestError) {
      if (requestError instanceof ApiError && requestError.status === 409) setConflict(itemId);
      else setError(getErrorMessage(requestError));
    } finally {
      inFlight.current = false;
      setPending(null);
    }
  }

  return (
    <>
      <PageTitle title="Бонусы и бусты" description="Управляйте ценой, остатком и доступностью бонусов. Цена уже созданного заказа сохраняется." actions={<Button variant="secondary" disabled={Boolean(pending)} onClick={() => openItem(null)}>Добавить бонус</Button>} />
      <div className="admin-split">
        <section className="panel">
          <h2>{editing ? "Редактирование позиции" : "Новая позиция"}</h2>
          <form className="stack-form" aria-busy={Boolean(pending)} onSubmit={(event) => void submit(event)}>
            <label><span>ID позиции</span><input required maxLength={64} readOnly={Boolean(editing)} disabled={Boolean(pending)} value={draft.item_id} onChange={(event) => setDraft({ ...draft, item_id: event.target.value })} /></label>
            <label><span>Название</span><input required maxLength={120} disabled={Boolean(pending)} value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} /></label>
            <label><span>Описание</span><textarea rows={4} maxLength={1000} disabled={Boolean(pending)} value={draft.description} onChange={(event) => setDraft({ ...draft, description: event.target.value })} /></label>
            <div className="field-pair"><label><span>Цена</span><input type="number" min={1} max={1000000} required disabled={Boolean(pending)} value={draft.price} onChange={(event) => setDraft({ ...draft, price: event.target.value })} /></label><label><span>Остаток</span><input type="number" min={0} max={1000000} disabled={Boolean(pending)} value={draft.stock} placeholder="Без лимита" onChange={(event) => setDraft({ ...draft, stock: event.target.value })} /></label></div>
            <label className="check-field"><input type="checkbox" checked={draft.active} disabled={Boolean(pending)} onChange={(event) => setDraft({ ...draft, active: event.target.checked })} /><span>Бонус включён и доступен участникам</span></label>
            <label><span>Обязательная причина изменения</span><textarea required rows={3} maxLength={300} disabled={Boolean(pending)} value={draft.reason} onChange={(event) => setDraft({ ...draft, reason: event.target.value })} placeholder="Например: новый буст на неделю" /></label>
            {saved ? <Notice tone="success">Бонус сохранён.</Notice> : null}
            {error ? <Notice tone="error">{error}</Notice> : null}
            {conflict ? <Notice tone="warning">Позиция или остаток изменились. Ваши правки остались в форме. Загрузка текущей позиции заменит значения формы.</Notice> : null}
            <div className="form-button-row">
              <Button type="submit" disabled={Boolean(pending) || Boolean(conflict)}>{pending === "save" ? "Сохраняем…" : "Сохранить"}</Button>
              {conflict ? <Button type="button" variant="secondary" disabled={Boolean(pending)} onClick={() => void loadCurrent()}>{pending === "load" ? "Загружаем…" : "Загрузить текущую позицию"}</Button> : null}
              {draft.item_id ? <Button type="button" variant="quiet" disabled={Boolean(pending)} onClick={() => openItem(null)}>Сбросить</Button> : null}
            </div>
          </form>
        </section>
        <section className="panel">
          <h2>Все бонусы</h2>
          {resource.loading ? <LoadingState /> : null}
          {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
          {resource.data?.items.length === 0 ? <EmptyState title="Каталог пуст">Создайте первую позицию слева.</EmptyState> : null}
          {resource.data?.items.length ? <div className="catalog-admin-list">{resource.data.items.map((item) => <button key={item.item_id} type="button" disabled={Boolean(pending)} onClick={() => openItem(item)}><div><strong>{item.name}</strong><small>{item.item_id} · {item.stock === null ? "без лимита" : `остаток ${formatNumber(item.stock)}`}</small></div><span>{formatNumber(item.price)} баллов</span><StatusMark label={item.active ? "Включён" : "Отключён"} tone={item.active ? "success" : "neutral"} /></button>)}</div> : null}
        </section>
      </div>
    </>
  );
}

export function StaffRafflePage() {
  const { me, refresh } = useAuth();
  return me ? <StaffGiveaways key={me.user.id} actorId={me.user.id} refresh={refresh} /> : <LoadingState />;
}

const activityRuleGroups: readonly {
  title: string;
  description?: string;
  fields: readonly { key: keyof ActivityScoringRules; label: string; min: number; max: number }[];
}[] = [
  {
    title: "Текстовые каналы",
    fields: [
      { key: "text_messages_per_award", label: "Сообщений за начисление", min: 1, max: 10000 },
      { key: "text_points_per_award", label: "Баллов за начисление в чате", min: 0, max: 10000 },
      { key: "text_daily_cap", label: "Лимит баллов за чат в сутки", min: 0, max: 100000 },
    ],
  },
  {
    title: "Голосовые каналы",
    fields: [
      { key: "voice_minutes_per_award", label: "Минут за начисление", min: 1, max: 1440 },
      { key: "voice_points_per_award", label: "Баллов за начисление в голосе", min: 0, max: 10000 },
      { key: "voice_daily_cap", label: "Лимит баллов за голос в сутки", min: 0, max: 100000 },
    ],
  },
  {
    title: "Марафон GOD",
    description: "После начисления действует общая пауза 24 часа для фото и видео. Ставка 0 отключает баллы за выбранный формат.",
    fields: [
      { key: "marathon_photo_points", label: "Баллов за фото", min: 0, max: 10000 },
      { key: "marathon_video_points", label: "Баллов за видео", min: 0, max: 10000 },
    ],
  },
];

const activityRulesPath = "/api/staff/activity-rules";
const activityRevisionPattern = /^[a-f0-9]{64}$/;
const activityDayFormat = new Intl.DateTimeFormat("ru-RU", {
  day: "2-digit", month: "short", year: "numeric", timeZone: "UTC",
});

type ActivityRulesReceipt = Omit<ActivityRulesResponse, "active" | "text_cooldown_seconds" | "scheduled"> & {
  scheduled: ActivityScoringRules;
};

function formatActivityDay(value: string) {
  const date = new Date(value + "T00:00:00Z");
  return Number.isFinite(date.getTime()) ? activityDayFormat.format(date) : value;
}

function ActivityRulesEditor({ initial }: { initial: ActivityRulesResponse }) {
  const [data, setData] = useState(initial);
  const [formVersion, setFormVersion] = useState(0);
  const [confirmedDate, setConfirmedDate] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [conflict, setConflict] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const [retry, setRetry] = useState<{ key: string; body: string } | null>(null);
  const inFlight = useRef(false);
  const rules = data.scheduled ?? data.active;

  async function refreshRules() {
    setRefreshError(null);
    try {
      const current = await apiRequest<ActivityRulesResponse>(activityRulesPath, { signal: AbortSignal.timeout(8_000) });
      if (!current?.active || !activityRevisionPattern.test(current.revision)) {
        throw new Error("В ответе сервера нет подтверждённой версии правил.");
      }
      setData(current);
      setConflict(false);
      setError(null);
      setFormVersion(value => value + 1);
    } catch (failure) {
      setRefreshError(getErrorMessage(failure));
    }
  }

  async function reloadRules() {
    if (inFlight.current || retry) return;
    inFlight.current = true;
    setPending(true);
    try {
      await refreshRules();
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current || conflict || !activityRevisionPattern.test(data.revision)) return;
    const fields = new FormData(event.currentTarget);
    const values = Object.fromEntries(activityRuleGroups.flatMap(({ fields: group }) =>
      group.map(({ key }) => [key, Number(fields.get(key))]),
    ));
    const request = retry ?? {
      key: crypto.randomUUID(),
      body: JSON.stringify({ ...values, reason: fields.get("reason"), expected_revision: data.revision }),
    };
    inFlight.current = true;
    setPending(true);
    setError(null);
    setRefreshError(null);
    setConfirmedDate(null);
    try {
      const receipt = await apiRequest<ActivityRulesReceipt>(activityRulesPath, {
        method: "PUT", headers: { "Idempotency-Key": request.key }, body: request.body,
      });
      if (receipt?.ok !== true || !receipt.scheduled || !activityRevisionPattern.test(receipt.revision) ||
          !/^\d{4}-\d{2}-\d{2}$/.test(receipt.effective_date)) {
        throw new Error("Сервер пока не подтвердил сохранение правил.");
      }
      setData(current => ({ ...current, ...receipt }));
      setConfirmedDate(receipt.effective_date);
      setRetry(null);
      setFormVersion(value => value + 1);
      await refreshRules();
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) {
        setRetry(null);
        setConflict(true);
      } else if (isUncertainTaskRequest(failure) || retry) {
        setRetry(request);
      } else {
        setError(getErrorMessage(failure));
      }
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  return <div className="adjustment-layout">
    <form className="panel stack-form" key={formVersion} onSubmit={(event) => void submit(event)} aria-busy={pending}>
      {activityRuleGroups.map(({ title, description, fields }) => (
        <fieldset key={title} className="activity-rule-group stack-form" disabled={pending || Boolean(retry)}>
          <legend>{title}</legend>
          {description ? <small>{description}</small> : null}
          {fields.map(({ key, label, min, max }) => (
            <label key={key}>
              <span>{label}</span>
              <input type="number" name={key} min={min} max={max} step={1} required defaultValue={rules[key]} />
            </label>
          ))}
        </fieldset>
      ))}
      <label>
        <span>Причина изменения</span>
        <textarea name="reason" required maxLength={300} rows={2} disabled={pending || Boolean(retry)} />
      </label>
      {error ? <Notice tone="error">{error}</Notice> : null}
      {retry ? <Notice tone="warning">Сохранение пока не подтверждено. Повторите тот же запрос.</Notice> : null}
      {conflict ? <Notice tone="warning">
        Правила или дата начала изменились. Ваши поля сохранены в форме. Сверьте их перед загрузкой текущих правил.
      </Notice> : null}
      {confirmedDate ? <Notice tone="success">
        <strong>Правила начисления сохранены.</strong> Дата начала {formatActivityDay(confirmedDate)} в 00:00 МСК.
      </Notice> : null}
      {refreshError ? <Notice tone="warning">Не удалось обновить состояние правил. {refreshError}</Notice> : null}
      <div className="form-button-row">
        <Button type="submit" disabled={pending || conflict || !activityRevisionPattern.test(data.revision)}>
          {pending ? "Подождите…" : retry ? "Повторить сохранение" : "Сохранить правила"}
        </Button>
        {conflict || refreshError ? <Button type="button" variant="secondary" disabled={pending || Boolean(retry)}
          onClick={() => void reloadRules()}>Загрузить текущие правила</Button> : null}
      </div>
    </form>
    <aside className="adjustment-rules">
      <h2>Действующие правила</h2>
      <ul>
        <li>Чат — {data.active.text_points_per_award} балл. за {data.active.text_messages_per_award} сообщ., до {data.active.text_daily_cap} в сутки.</li>
        <li>Голос — {data.active.voice_points_per_award} балл. за {data.active.voice_minutes_per_award} мин, до {data.active.voice_daily_cap} в сутки.</li>
        <li>Марафон GOD — {data.active.marathon_photo_points} балл. за фото и {data.active.marathon_video_points} балл. за видео.</li>
        <li>В счёт идут сообщения с интервалом от {data.text_cooldown_seconds} сек. В активности видны все сообщения в учитываемых каналах.</li>
      </ul>
      <p>{data.scheduled
        ? `Новые правила вступят в силу ${formatActivityDay(data.effective_date)} в 00:00 МСК.`
        : `Дата вступления после сохранения — ${formatActivityDay(data.effective_date)} в 00:00 МСК.`}</p>
    </aside>
  </div>;
}

export function StaffActivityPage() {
  const resource = useResource<ActivityRulesResponse>(activityRulesPath, undefined, { live: false });
  return (
    <>
      <PageTitle title="Начисление баллов" description="Настройте начисления за чат, время в голосе и участие в марафоне GOD." />
      {resource.loading ? <LoadingState /> : null}
      {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
      {resource.data ? <ActivityRulesEditor initial={resource.data} /> : null}
    </>
  );
}

type AdjustmentPayload = { user_id: string; ledger: string; adjustment_type: string; amount: number; reason: string };
type AdjustmentReceipt = { ledger: "wallet" | "score"; delta: number; balance: number };
const adjustmentsPath = "/api/staff/adjustments";
const adjustmentSubmissions = createTaskSubmissionStore<AdjustmentPayload, AdjustmentReceipt>({ namespace: "adjustment" });

function assertAdjustmentReceipt(receipt: AdjustmentReceipt | undefined): AdjustmentReceipt {
  if (!receipt || (receipt.ledger !== "wallet" && receipt.ledger !== "score") ||
      !Number.isSafeInteger(receipt.delta) || !receipt.delta || !Number.isSafeInteger(receipt.balance) || receipt.balance < 0) {
    throw new Error("Сервер пока не подтвердил изменение баланса.");
  }
  return receipt;
}

function AdjustmentEditor({ actorId, refresh }: { actorId: string; refresh: () => Promise<void> }) {
  const attempt = useSyncExternalStore(adjustmentSubmissions.subscribe, () => adjustmentSubmissions.get(actorId));
  const request = taskSubmissionRequest(attempt);
  const checking = attempt?.state === "checking";
  const recoverable = attempt?.state === "recoverable";
  const sending = request?.state === "sending";
  const locked = Boolean(attempt && !recoverable);
  const [formKey, setFormKey] = useState(0);
  const [resultSummary, setResultSummary] = useState<AdjustmentReceipt | null>(null);
  const [error, setError] = useState<string | null>(null);
  const checkReceipt = useCallback(async () => {
    setError(null);
    const failure = await adjustmentSubmissions.recover(actorId, async key => {
      const response = await apiRequest<{ ok: true; adjustment: AdjustmentReceipt | null }>(adjustmentsPath + "/receipt", {
        headers: { "Idempotency-Key": key }, signal: AbortSignal.timeout(8_000),
      });
      if (response?.ok === true && response.adjustment === null) return null;
      return assertAdjustmentReceipt(response?.ok === true ? response.adjustment ?? undefined : undefined);
    });
    if (failure?.error instanceof ApiError && [401, 403].includes(failure.error.status)) void refresh();
    else if (failure) setError(getErrorMessage(failure.error));
  }, [actorId, refresh]);

  useEffect(() => {
    if (adjustmentSubmissions.get(actorId)?.state === "recoverable") void checkReceipt();
  }, [actorId, checkReceipt]);
  useEffect(() => {
    if (attempt?.state !== "confirmed" || !adjustmentSubmissions.consume(actorId, attempt)) return;
    setResultSummary(attempt.result);
    setFormKey(value => value + 1);
  }, [actorId, attempt]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending || checking || attempt?.state === "confirmed") return;
    const data = new FormData(event.currentTarget);
    const payload = request?.payload ?? {
      user_id: String(data.get("user_id") ?? ""), ledger: String(data.get("ledger") ?? ""),
      adjustment_type: String(data.get("adjustment_type") ?? ""), amount: Number(data.get("amount")),
      reason: String(data.get("reason") ?? ""),
    };
    setError(null);
    setResultSummary(null);
    const failure = await adjustmentSubmissions.send(actorId, payload, [], async submission => {
      const response = await apiRequest<AdjustmentReceipt & { ok: true }>(adjustmentsPath, {
        method: "POST", headers: { "Idempotency-Key": submission.key }, body: JSON.stringify(submission.payload),
      });
      return assertAdjustmentReceipt(response?.ok === true ? response : undefined);
    });
    if (failure?.error instanceof ApiError && [401, 403].includes(failure.error.status)) void refresh();
    else if (failure && (!failure.uncertain || (recoverable && !isUncertainTaskRequest(failure.error)))) {
      setError(getErrorMessage(failure.error));
    }
  }

  return (
    <>
      <PageTitle title="Баллы и штрафы" description="Кошелёк — расходуемые баллы для бонусов. Общий счёт — постоянный рейтинг. Каждая операция добавляет новую аудит-запись." />
      {resultSummary ? <Notice tone="success">Изменение: {resultSummary.delta > 0 ? "+" : ""}{formatNumber(resultSummary.delta)}. Новый баланс {resultSummary.ledger === "wallet" ? "кошелька" : "общего счёта"}: {formatNumber(resultSummary.balance)}.</Notice> : null}
      <div className="adjustment-layout">
        <form className="panel stack-form" key={formKey} onSubmit={(event) => void submit(event)} aria-busy={sending || checking}>
          <h2>Новая операция</h2>
          <label><span>Discord ID участника</span>
            <input name="user_id" required inputMode="numeric" pattern="[0-9]+" disabled={locked} defaultValue={request?.payload.user_id} />
          </label>
          <label><span>Затрагиваемый баланс</span>
            <select name="ledger" required disabled={locked} defaultValue={request?.payload.ledger ?? "wallet"}>
              <option value="wallet">Кошелёк — расходуемые баллы</option>
              <option value="score">Общий счёт — постоянный рейтинг</option>
            </select>
          </label>
          <label><span>Тип операции</span>
            <select name="adjustment_type" required disabled={locked} defaultValue={request?.payload.adjustment_type ?? "grant"}>
              <option value="grant">Начислить</option><option value="deduct">Списать</option><option value="fine">Штраф</option>
            </select>
          </label>
          <LeaveFineWarning />
          <label><span>Сумма</span>
            <input type="number" name="amount" required min={1} max={100000} step={1} placeholder="Например, 25"
              disabled={locked} defaultValue={request?.payload.amount} />
          </label>
          <label><span>Обязательная причина</span>
            <textarea name="reason" required maxLength={300} rows={4} placeholder="Конкретно опишите основание для аудита"
              disabled={locked} defaultValue={request?.payload.reason} />
          </label>
          {error ? <Notice tone="error">{error}</Notice> : null}
          {checking ? <LoadingState label="Проверяем результат операции" /> : null}
          {request?.state === "unconfirmed" ? <Notice tone="warning">Операция пока не подтверждена. Проверьте результат или повторите тот же запрос.</Notice> : null}
          {recoverable ? <Notice tone="warning">Операция пока не подтверждена. Проверьте снова или введите прежние данные для повтора.</Notice> : null}
          <div className="form-button-row">
            <Button type="submit" disabled={sending || checking || attempt?.state === "confirmed"}>
              {sending ? "Сохраняем…" : checking ? "Проверяем…" : request || recoverable ? "Повторить операцию" : "Подтвердить операцию"}
            </Button>
            {recoverable || request?.state === "unconfirmed" ? <Button type="button" variant="secondary"
              onClick={() => void checkReceipt()}>Проверить результат</Button> : null}
          </div>
        </form>
        <aside className="adjustment-rules"><h2>Перед подтверждением</h2>
          <ul>
            <li>Проверьте Discord ID и выбранный баланс.</li>
            <li>Выберите тип операции: начисление, списание или штраф.</li>
            <li>Сумма вводится без минуса. Знак определяет сервер.</li>
            <li>После списания баланс должен остаться неотрицательным.</li>
            <li>Причина войдёт в журнал операций.</li>
          </ul>
        </aside>
      </div>
    </>
  );
}

export function StaffAdjustmentsPage() {
  const { me, refresh } = useAuth();
  if (!me) return <LoadingState />;
  return <>
    <AdjustmentEditor key={me.user.id} actorId={me.user.id} refresh={refresh} />
    {me.permissions.economy_admin && !me.shadow_mode ? <PointsResetPanel key={me.user.id}
      actorId={me.user.id} canResetFamily={me.permissions.economy_reset_family === true} refresh={refresh} /> : null}
  </>;
}

export function StaffAuditPage() {
  const [query, setQuery] = useState("");
  const [source, setSource] = useState<AuditEventSource | "">("");
  const resource = useResource<AuditResponse>(`/api/staff/audit?limit=150${source ? `&source=${source}` : ""}`);
  const delivery = resource.data?.delivery;
  const rows = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return resource.data?.events || [];
    return (resource.data?.events || []).filter((event) => [
      auditActionLabel(event), auditSourceLabel(event), event.action, event.target_id, event.actor_user_id, event.subject_user_id,
    ].some((value) => value?.toLowerCase().includes(needle)));
  }, [query, resource.data]);
  return (
    <section className="staff-audit">
      <PageTitle title="Журнал событий" actions={<div className="audit-filters">
        <select aria-label="Источник событий" value={source} onChange={(event) => setSource(event.target.value as AuditEventSource | "")}>
          <option value="">Все источники</option>
          {Object.entries(auditSources).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
        <input className="search-input" type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Поиск по действию или ID" aria-label="Поиск в журнале" />
      </div>} />
      {delivery ? <Notice tone={delivery.state === "delayed" ? "warning" : "info"}>
        {delivery.state === "delayed" ? "Доставка в Discord задерживается." : "Очередь Discord под контролем."}
        {delivery.last_delivery_at ? ` Последняя отправка ${formatDate(delivery.last_delivery_at, true)}.` : ""}
        {delivery.oldest_pending_seconds > 120
          ? ` Самая старая запись ждёт ${Math.floor(delivery.oldest_pending_seconds / 60)} мин.` : ""}
      </Notice> : null}
      {resource.loading ? <LoadingState /> : null}
      {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
      {resource.data && rows.length === 0 ? <EmptyState title="События не найдены">
        {source || query.trim() ? "Смените источник или уточните поиск." : "Новые записи появятся в этом журнале."}
      </EmptyState> : null}
      {rows.length ? <section className="panel"><TableScroll label="Журнал событий"><table>
        <thead><tr><th>Время</th><th>Действие</th><th>Объект</th><th>Исполнитель</th><th>Детали</th></tr></thead>
        <tbody>{rows.map((event) => {
          const applicationId = event.application_id ?? (event.target_type === "application" ? event.target_id : null);
          const facts = auditFacts(event);
          return <tr key={event.event_id}>
            <td><time dateTime={event.created_at}>{formatDate(event.created_at, true)}</time></td>
            <td><strong>{auditActionLabel(event)}</strong><small className="audit-source">{auditSourceLabel(event)}</small></td>
            <td>{applicationId ? <Link className="text-link" to={`/staff/applications?application=${encodeURIComponent(applicationId)}`}>Открыть заявку</Link> : <>{event.subject_user_id ?? event.target_id}</>}</td>
            <td>{event.actor_user_id ?? "Система"}</td>
            <td className="audit-detail">
              {facts.map((fact) => <div key={fact}>{fact}</div>)}
              {(!event.source || event.source === "web") && Object.keys(event.detail).length ? (
                <details><summary>Поля записи</summary><pre>{JSON.stringify(event.detail, null, 2)}</pre></details>
              ) : !facts.length ? "—" : null}
            </td>
          </tr>;
        })}</tbody>
      </table></TableScroll></section> : null}
    </section>
  );
}

export function StaffSettingsPage() {
  const { me, refresh } = useAuth();
  const [refreshing, setRefreshing] = useState(false);
  if (!me) return null;
  const settings = visibleStaffNavigation(me.permissions.economy_admin, me.permissions.superadmin, me.permissions.leadership)
    .filter((item) => item.settingsDescription);
  const checks = [
    { label: "Роли Discord", value: me.permissions.roles_verified, ok: "Подтверждены", bad: "Проверка недоступна", warning: true },
    { label: "Начисления", value: !me.shadow_mode, ok: "Активны", bad: "Безопасный режим", warning: true },
    { label: "Права состава", value: me.permissions.staff, ok: "Есть доступ", bad: "Нет доступа" },
    { label: "Права руководства", value: me.permissions.leadership, ok: "Есть доступ", bad: "Нет доступа" },
    { label: "Управление экономикой", value: me.permissions.economy_admin, ok: "Есть доступ", bad: "Нет доступа" },
  ];

  async function refreshAccess() {
    if (refreshing) return;
    setRefreshing(true);
    try {
      await refresh();
    } finally {
      setRefreshing(false);
    }
  }

  return (
    <div className="staff-settings">
      <PageTitle title="Настройки" />
      <div className={cx("staff-settings-board", settings.length > 0 && "staff-settings-board--split")}>
        {settings.length > 0 ? (
          <section className="staff-settings-section">
            <h2 id="staff-settings-controls">Доступные параметры</h2>
            <nav className="settings-grid" aria-labelledby="staff-settings-controls">
              {settings.map((item) => (
                <Link className="settings-card" key={item.to} to={item.to}>
                  <span className="settings-card__icon"><Icon name={item.icon} width="22" height="22" /></span>
                  <span className="settings-card__copy">
                    <strong>{item.label}</strong>
                    <small>{item.settingsDescription}</small>
                  </span>
                  <Icon name="arrow" className="settings-card__arrow" width="18" height="18" />
                </Link>
              ))}
            </nav>
          </section>
        ) : null}
        <section className="staff-settings-section staff-settings-section--access" aria-labelledby="staff-settings-access" aria-busy={refreshing}>
          <div className="staff-settings-heading">
            <h2 id="staff-settings-access">Доступ и состояние</h2>
            <Button variant="secondary" icon="refresh" onClick={() => void refreshAccess()} disabled={refreshing}>
              {refreshing ? "Проверяем…" : "Обновить проверку"}
            </Button>
          </div>
          <dl className="settings-status">
            {checks.map((check) => (
              <div key={check.label}>
                <dt>{check.label}</dt>
                <dd><StatusMark label={check.value ? check.ok : check.bad} tone={check.value ? "success" : check.warning ? "warning" : "neutral"} /></dd>
              </div>
            ))}
          </dl>
        </section>
      </div>
      {me.permissions.site_design_admin ? <SiteDesignSettings /> : null}
    </div>
  );
}

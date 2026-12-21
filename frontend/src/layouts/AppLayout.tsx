import { useEffect, useRef, useState, type ReactNode } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { Disconnected, useFeatures } from "../features";
import { useAuth } from "../auth";
import { Icon, type IconName } from "../components/icons";
import { Avatar, Brand, Button, ErrorState, LoadingState, Notice } from "../components/ui";
import { cx } from "../lib";
import "./staff-shell.css";
import "./cabinet-shell.css";

export const staffSections = ["Состав", "Публикации", "Экономика", "TradeHelper", "Система"] as const;

interface NavItem {
  to: string;
  label: string;
  icon: IconName;
  end?: boolean;
  economyAdmin?: boolean;
  leadership?: boolean;
  roster?: boolean;
  taskBoard?: boolean;
  tradeHelperIssuer?: boolean;
  departureReviews?: boolean;
  captureReplays?: boolean;
  memberOnly?: boolean;
  settingsDescription?: string;
  section?: (typeof staffSections)[number];
}

const memberNav: NavItem[] = [
  { to: "/dashboard", label: "Обзор", icon: "home", end: true },
  { to: "/operations.html", label: "Мероприятия", icon: "check", memberOnly: true },
  { to: "/roster?tab=majestic", label: "Состав семьи", icon: "applications", memberOnly: true },
  { to: "/birthdays", label: "Дни рождения", icon: "raffle", memberOnly: true },
  { to: "/dashboard/leave", label: "Отпуска", icon: "check", memberOnly: true },
  { to: "/dashboard/knowledge", label: "База знаний", icon: "file", memberOnly: true },
  { to: "/staff/capture-replays", label: "Откаты с каптов", icon: "file", memberOnly: true, captureReplays: true },
  { to: "/dashboard/majestic-family", label: "Банк и гараж", icon: "wallet", memberOnly: true },
  { to: "/auctions", label: "Аукционы", icon: "shop", memberOnly: true },
  { to: "/activity", label: "Активность", icon: "activity" },
  { to: "/wallet", label: "Счета", icon: "wallet" },
  { to: "/shop", label: "Бонусы", icon: "shop" },
  { to: "/raffle", label: "Розыгрыш", icon: "raffle" },
  { to: "/dashboard/support", label: "Поддержка", icon: "file" },
  { to: "/dashboard/notifications", label: "Уведомления", icon: "settings", memberOnly: true },
];

const helpPaths = new Set(["/dashboard/support", "/dashboard/notifications"]);

const staffNav: NavItem[] = [
  { to: "/staff/roster", label: "Состав семьи", icon: "applications", section: "Состав", roster: true },
  { to: "/staff/departure-reviews", label: "Проверки выходов", icon: "audit", section: "Состав", departureReviews: true },
  { to: "/staff/gatherings", label: "Сборы", icon: "check", section: "Состав", leadership: true },
  { to: "/dashboard/leave", label: "Отпуска", icon: "check", section: "Состав", leadership: true },
  { to: "/operations.html?staff=1", label: "Мероприятия", icon: "check", section: "Состав", leadership: true },
  { to: "/staff/ranks", label: "Игровые ранги", icon: "settings", section: "Состав", leadership: true },
  { to: "/staff/captures", label: "Капты", icon: "activity", section: "Состав", leadership: true },
  { to: "/staff/capture-replays", label: "Откаты с каптов", icon: "file", section: "Состав" },
  { to: "/staff/applications", label: "Заявки", icon: "applications", section: "Состав" },
  { to: "/staff/support", label: "Обращения в поддержку", icon: "file", section: "Состав", leadership: true },
  { to: "/staff/recruitment", label: "Работа рекрутеров", icon: "activity", section: "Состав" },
  { to: "/staff/news", label: "Новости", icon: "file", section: "Публикации" },
  { to: "/staff/knowledge", label: "База знаний", icon: "file", section: "Публикации", leadership: true },
  { to: "/staff/orders", label: "Выдача", icon: "orders", section: "Экономика", economyAdmin: true },
  { to: "/staff/shop", label: "Бонусы и бусты", icon: "shop", section: "Экономика", economyAdmin: true, settingsDescription: "Цены, остатки и доступность позиций." },
  { to: "/staff/raffle", label: "Розыгрыш", icon: "raffle", section: "Экономика", economyAdmin: true, settingsDescription: "Приз, дата и запуск розыгрыша." },
  { to: "/staff/activity", label: "Начисление баллов", icon: "activity", section: "Экономика", economyAdmin: true, settingsDescription: "Начисления за чат и голос, дневные лимиты." },
  { to: "/staff/adjustments", label: "Баллы и штрафы", icon: "adjust", section: "Экономика", economyAdmin: true },
  { to: "/staff/majestic-family", label: "Банк и гараж", icon: "wallet", section: "Экономика", leadership: true },
  { to: "/staff/tradehelper", label: "Лицензии", icon: "file", section: "TradeHelper", tradeHelperIssuer: true },
  { to: "/staff/audit", label: "Аудит", icon: "audit", section: "Система" },
  { to: "/staff/tasks", label: "Задачи команды", icon: "applications", section: "Система", taskBoard: true },
  { to: "/staff/reports", label: "Ежедневная сводка", icon: "file", section: "Система", leadership: true, settingsDescription: "Итоги дня и отправка в Discord." },
  { to: "/staff/notifications", label: "Уведомления", icon: "settings", section: "Система" },
  { to: "/staff/settings", label: "Настройки", icon: "settings", section: "Система" },
];

export function visibleStaffNavigation(economyAdmin: boolean, superadmin = false, leadership = false,
  taskBoard = false, tradeHelperIssuer = false, rosterLinkPrimary = false, departureReviews = false): NavItem[] {
  return staffNav.filter((item) => (!item.economyAdmin || economyAdmin)
    && (!item.leadership || leadership || superadmin) && (!item.taskBoard || taskBoard)
    && (!item.departureReviews || departureReviews)
    && (!item.tradeHelperIssuer || tradeHelperIssuer) && (!item.roster || leadership || superadmin || rosterLinkPrimary));
}

function LoginGate({ support = false }: { support?: boolean }) {
  const location = useLocation();
  if (!useFeatures().discord) return <Disconnected service="account" />;
  const href = `/oauth/start?return_to=${encodeURIComponent(location.pathname + location.search)}`;
  return (
    <main className="auth-gate">
      <Brand />
      <h1>{support ? "Вход в поддержку GOD" : "Войдите в личный кабинет"}</h1>
      <p>{support ? "Если нужно исправить Static ID, войди через тот же аккаунт Discord, с которого заполнял заявку."
        : "Доступ проверяется по вашей роли в Discord. Пароль на сайте не нужен."}</p>
      <a className="button button--primary" href={href}>Войти через Discord</a>
      <NavLink className="text-link" to="/">Вернуться на главную</NavLink>
    </main>
  );
}

function AccessDenied({ staff = false, support = false, canCorrectStaticId = false }: {
  staff?: boolean; support?: boolean; canCorrectStaticId?: boolean;
}) {
  return (
    <main className="auth-gate">
      <Brand />
      <h1>{staff ? "Недостаточно прав" : support ? "Поддержка GOD" : "Кабинет семьи GOD"}</h1>
      <p>{staff ? "Раздел доступен составу GOD Dynasty." : support
        ? "Кандидат может исправить Static ID через аккаунт Discord, с которого подана активная заявка в GOD."
        : canCorrectStaticId ? "Кабинет семьи доступен после принятия заявки. Если в ней ошибка, отправь правильный Static ID в поддержку."
        : "Для входа нужна роль семьи. Чтобы вступить, заполни анкету в Discord."}</p>
      {canCorrectStaticId && <NavLink className="button button--primary" to="/dashboard/support?category=static_id">Исправить Static ID</NavLink>}
      {!staff && <NavLink className={cx("button", canCorrectStaticId ? "button--secondary" : "button--primary")} to="/join">
        Как вступить в семью
      </NavLink>}
      <NavLink className="button button--secondary" to="/">На главную</NavLink>
    </main>
  );
}

function AppNav({ items, staff, showStaffOverview, onNavigate }: {
  items: NavItem[]; staff: boolean; showStaffOverview: boolean; onNavigate: () => void;
}) {
  const nav = useRef<HTMLElement>(null);
  const { pathname } = useLocation();

  useEffect(() => {
    // The enhanced navigation reveals the link after expanding its group.
    if (!nav.current || nav.current.querySelector(".gc-group")) return;
    const active = nav.current.querySelector('[aria-current="page"]');
    if (!active) return;
    const bounds = nav.current.getBoundingClientRect();
    const current = active.getBoundingClientRect();
    if (current.top < bounds.top) nav.current.scrollTop += current.top - bounds.top;
    else if (current.bottom > bounds.bottom) nav.current.scrollTop += current.bottom - bounds.bottom;
  }, [pathname, staff]);

  const links = (entries: NavItem[]) => entries.map((item) => (
    <NavLink key={item.to} to={item.to} end={item.end} onClick={onNavigate}
      reloadDocument={item.to.startsWith("/operations.html")}
      className={({ isActive }) => cx("app-nav__link", isActive && "is-active")}>
      <Icon name={item.icon} width="20" height="20" />
      <span>{item.label}</span>
    </NavLink>
  ));
  const groups = staff ? staffSections.map(label => ({ label, entries: items.filter(item => item.section === label) })) : [
    { label: "Семья", entries: items.filter(item => (item.end || item.memberOnly) && !helpPaths.has(item.to)) },
    { label: "Активность и бонусы", entries: items.filter(item => !item.end && !item.memberOnly && !helpPaths.has(item.to)) },
    { label: "Помощь", entries: items.filter(item => helpPaths.has(item.to)) },
  ];

  return <nav ref={nav} className={cx("app-nav", staff && "app-nav--staff")}
    aria-label={staff ? "Разделы управления" : "Навигация личного кабинета"}>
    {showStaffOverview ? links([{ to: "/staff", label: "Обзор", icon: "home", end: true }]) : null}
    {groups.map(({ label, entries }) => entries.length > 0 ? <div className="staff-nav-group" key={label} role="group" aria-label={label}>
      <div className="staff-nav-group__title" aria-hidden="true">{label}</div>
      {links(entries)}
    </div> : null)}
  </nav>;
}

function Shell({ staff = false }: { staff?: boolean }) {
  const { me, logout } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [menuOpen, setMenuOpen] = useState(false);
  const openButton = useRef<HTMLButtonElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const logoutButton = useRef<HTMLButtonElement>(null);

  useEffect(() => setMenuOpen(false), [location.key]);

  function dismissMenu() {
    setMenuOpen(false);
    window.requestAnimationFrame(() => openButton.current?.focus({ preventScroll: true }));
  }

  useEffect(() => {
    if (!menuOpen) return;
    // The shared header lives outside the React root, next to the cabinet.
    const mast = document.querySelector(".gn-mast");
    const makeInert = mast && !mast.hasAttribute("inert");
    if (makeInert) mast.setAttribute("inert", "");
    closeButton.current?.focus({ preventScroll: true });
    const mobile = window.matchMedia?.("(max-width: 920px)");
    function onLayoutChange(event: MediaQueryListEvent) {
      if (!event.matches) setMenuOpen(false);
    }
    function onKeyDown(event: KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || document.querySelector("dialog[open]")) return;
      if (event.key === "Escape") {
        event.preventDefault();
        dismissMenu();
      } else if (event.key === "Tab") {
        const first = mast ? closeButton.current : closeButton.current?.parentElement?.querySelector("a");
        const last = logoutButton.current;
        if (event.target !== (event.shiftKey ? first : last)) return;
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    }
    mobile?.addEventListener("change", onLayoutChange);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      if (makeInert) mast.removeAttribute("inert");
      mobile?.removeEventListener("change", onLayoutChange);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [menuOpen]);

  const onLogout = async () => {
    await logout();
    navigate("/");
  };

  if (!me) return null;
  const permissions = me.permissions;
  const navigation = staff ? (permissions.staff ? visibleStaffNavigation(
    permissions.economy_admin, permissions.superadmin, permissions.leadership, permissions.task_board,
    permissions.tradehelper_license_issuer === true, permissions.roster_link_primary === true,
    permissions.departure_reviews === true,
  ) : staffNav.filter(item => (item.departureReviews && permissions.departure_reviews)
    || (item.to === "/staff/capture-replays" && permissions.capture_replays)))
    : memberNav.filter(item => (!item.memberOnly || permissions.member)
      && (!item.captureReplays || (!permissions.staff && permissions.capture_replays)));
  return (
    <div className={cx("app-shell", staff && "app-shell--staff")}>
      <a className="skip-link" href="#app-content" tabIndex={menuOpen ? -1 : undefined}>К содержанию</a>
      <aside className={cx("sidebar", menuOpen && "is-open")} id={staff ? "staff-sidebar" : "member-sidebar"}
        role={menuOpen ? "dialog" : undefined} aria-label={staff ? "Управление GOD Dynasty" : "Кабинет участника GOD Dynasty"}
        aria-modal={menuOpen ? true : undefined}>
        <div className="sidebar__brand-row">
          <Brand compact />
          <button className="icon-button sidebar__close" type="button" ref={closeButton} onClick={dismissMenu} aria-label="Закрыть меню">
            <Icon name="close" width="22" height="22" />
          </button>
        </div>
        <div className="sidebar__section-title">{staff ? "Управление" : "Личный кабинет"}</div>
        {staff && (permissions.member || permissions.staff) ? <NavLink className="sidebar__switch" to="/dashboard">
          <Icon name="home" width="17" height="17" />Кабинет участника</NavLink> : null}
        {!staff && permissions.staff ? <NavLink className="sidebar__switch" to="/staff">
          <Icon name="settings" width="17" height="17" />Управление GOD</NavLink> : null}
        {!staff && !permissions.staff && permissions.departure_reviews ? <NavLink className="sidebar__switch" to="/staff/departure-reviews">
          <Icon name="audit" width="17" height="17" />Проверки выходов</NavLink> : null}
        <AppNav staff={staff} items={navigation} showStaffOverview={staff && permissions.staff} onNavigate={() => { if (menuOpen) dismissMenu(); }} />
        <div className="sidebar__profile">
          <Avatar name={me.user.display_name} src={me.user.avatar_url} size="sm" />
          <div><strong>{me.user.display_name}</strong><small>{permissions.capture_replays && !permissions.staff
            ? "KOLLER" : staff ? "Состав GOD" : "Участник GOD"}</small></div>
          <button type="button" ref={logoutButton} onClick={() => void onLogout()} aria-label="Выйти">
            <Icon name="logout" width="19" height="19" />
          </button>
        </div>
      </aside>
      {menuOpen ? <button className="sidebar-scrim" type="button" aria-label="Закрыть меню" tabIndex={-1} onClick={dismissMenu} /> : null}
      <section className="app-stage" inert={menuOpen ? true : undefined}>
        <header className="mobile-app-header">
          <button className="icon-button" type="button" ref={openButton} onClick={() => setMenuOpen(true)} aria-label="Открыть меню"
            aria-controls={staff ? "staff-sidebar" : "member-sidebar"} aria-expanded={menuOpen} aria-haspopup="dialog">
            <Icon name="menu" width="23" height="23" />
          </button>
          <Brand compact />
          <Avatar name={me.user.display_name} src={me.user.avatar_url} size="sm" />
        </header>
        {me.shadow_mode ? <Notice tone="warning">Система работает в безопасном режиме. Покупки и начисления временно недоступны.</Notice> : null}
        <main id="app-content" className="app-content"><Outlet key={me.user.id} /></main>
      </section>
    </div>
  );
}

function CandidateSupportShell() {
  const { me, logout } = useAuth();
  return <div className="support-candidate-shell">
    <a className="skip-link" href="#candidate-content">К содержанию</a>
    <header className="support-candidate-shell__header">
      <Brand compact />
      <div>
        <NavLink className="text-link" to="/join">Вступление в семью</NavLink>
        <Button type="button" variant="quiet" onClick={() => void logout()}>Выйти</Button>
      </div>
    </header>
    <main id="candidate-content"><Outlet key={me?.user.id} /></main>
  </div>;
}

function Guard({ staff = false, support = false, departureReviews = false, captureReplays = false, children }: {
  staff?: boolean; support?: boolean; departureReviews?: boolean; captureReplays?: boolean; children: ReactNode;
}) {
  const { status, me, error, refresh } = useAuth();
  if (status === "loading") return <div className="auth-gate"><LoadingState label="Проверяем сессию" /></div>;
  if (status === "error") return <div className="auth-gate"><ErrorState message={error || "Сервис авторизации недоступен."} onRetry={() => void refresh()} /></div>;
  if (status === "anonymous") return <LoginGate support={support} />;
  if (captureReplays && me?.permissions.capture_replays && !me.permissions.staff) {
    return <Shell staff={!me.permissions.member} />;
  }
  if (departureReviews && me?.permissions.departure_reviews) return children;
  if (!me?.permissions.member && !me?.permissions.staff) {
    if (support && me?.permissions.support_static_only) return <CandidateSupportShell />;
    return <AccessDenied support={support} canCorrectStaticId={me?.permissions.support_static_only} />;
  }
  if (staff && !me.permissions.staff) return <AccessDenied staff />;
  return children;
}

export function MemberLayout() {
  return <Guard><Shell /></Guard>;
}

export function MemberSupportLayout() {
  return <Guard support><Shell /></Guard>;
}

export function StaffLayout({ departureReviews = false, captureReplays = false }: {
  departureReviews?: boolean; captureReplays?: boolean;
}) {
  return <Guard staff departureReviews={departureReviews} captureReplays={captureReplays}><Shell staff /></Guard>;
}

export function StaffEconomyLayout() {
  const { me } = useAuth();
  if (!me?.permissions.economy_admin) {
    return (
      <section className="panel">
        <h1>Недостаточно прав</h1>
        <p>Баллы, бонусы, заказы и призы могут менять только лидер, заместитель или супер-администратор.</p>
        <NavLink className="button button--secondary" to="/staff/applications">К заявкам</NavLink>
      </section>
    );
  }
  return <Outlet />;
}

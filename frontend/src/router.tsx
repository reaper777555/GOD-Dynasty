import {
  Link,
  Navigate,
  Outlet,
  ScrollRestoration,
  createBrowserRouter,
  isRouteErrorResponse,
  useRouteError,
} from "react-router-dom";
import { Brand, LoadingState } from "./components/ui";
import { MemberLayout, MemberSupportLayout, StaffEconomyLayout, StaffLayout } from "./layouts/AppLayout";
import { PublicLayout } from "./layouts/PublicLayout";
import { LandingPage, NewsDetailPage, NewsPage } from "./pages/PublicPages";

const loadMemberPages = () => import("./pages/MemberPages");
const loadStaffPages = () => import("./pages/StaffPages");
const loadReports = () => import("./pages/FamilyReportsPage");

function RootFrame() {
  return (
    <>
      <Outlet />
      <ScrollRestoration />
    </>
  );
}

function RouteErrorPage() {
  const error = useRouteError();
  const message = isRouteErrorResponse(error)
    ? error.status === 404
      ? "Такой страницы нет."
      : error.statusText
    : error instanceof Error
      ? error.message
      : "Не удалось открыть страницу.";
  return (
    <main className="route-error">
      <Brand />
      <h1>Страница не открылась</h1>
      <p>{message}</p>
      <Link className="button button--primary" to="/">На главную</Link>
    </main>
  );
}

function NotFoundPage() {
  return (
    <main className="route-error">
      <Brand />
      <h1>Такой страницы нет</h1>
      <p>Проверьте адрес или вернитесь на главную GOD Dynasty.</p>
      <Link className="button button--primary" to="/">На главную</Link>
    </main>
  );
}

export const router = createBrowserRouter([
  {
    element: <RootFrame />,
    errorElement: <RouteErrorPage />,
    hydrateFallbackElement: <div className="auth-gate"><LoadingState label="Открываем раздел" /></div>,
    children: [
      { path: "marketplace/:kind?/:itemId?", lazy: { Component: async () =>
        (await import("./pages/marketplace/MarketplacePage")).MarketplacePage } },
      { path: "operations", lazy: { Component: async () => (await import("./pages/OperationsPage")).OperationsPage } },
      { path: "dashboard/tradehelper/connect/:requestId", lazy: { Component: async () =>
        (await import("./pages/TradeHelperActivationPage")).TradeHelperActivationPage } },
      {
        element: <PublicLayout />,
        children: [
          { index: true, element: <LandingPage /> },
          { path: "join", lazy: { Component: async () => (await import("./pages/JoinPage")).JoinPage } },
          ...["guides", "animations", "capture-map"].flatMap(section =>
            [section, section + ".html"].map(path => ({
              path, lazy: { Component: async () => (await import("./pages/LocalLibrary")).LocalLibrary },
            }))),
          { path: "news", element: <NewsPage /> },
          { path: "news/:slug", element: <NewsDetailPage /> },
          { path: "leaderboard", lazy: { Component: async () => (await import("./pages/LeaderboardPage")).LeaderboardPage } },
          { path: "tradehelper", lazy: { Component: async () => (await import("./pages/TradeHelperPublicPage")).TradeHelperPublicPage } },
          { path: "rewards", element: <Navigate to="/shop" replace /> },
        ],
      },
      {
        element: <MemberSupportLayout />,
        children: [
          { path: "dashboard/support/:ticketId?", lazy: { Component: async () => (await import("./pages/SupportPage")).MemberSupportPage } },
        ],
      },
      {
        element: <MemberLayout />,
        children: [
          { path: "dashboard", lazy: { Component: async () => (await loadMemberPages()).DashboardPage } },
          { path: "dashboard/notifications", lazy: { Component: async () => (await import("./pages/BrowserNotificationsPage")).BrowserNotificationsPage } },
          { path: "dashboard/majestic-family", lazy: { element: async () => {
            const { MajesticFamilyPage } = await import("./pages/MajesticFamilyPage");
            return <MajesticFamilyPage scope="member" />;
          } } },
          { path: "auctions", lazy: { Component: async () => (await import("./pages/MajesticAuctionsPage")).MajesticAuctionsPage } },
          { path: "roster", lazy: { Component: async () => (await import("./pages/RosterPage")).RosterPage } },
          { path: "birthdays", lazy: { Component: async () => (await import("./pages/FamilyBirthdaysPage")).FamilyBirthdaysPage } },
          { path: "dashboard/leave", lazy: { Component: async () => (await import("./pages/FamilyLeavePage")).default } },
          { path: "dashboard/knowledge", lazy: { Component: async () => (await import("./pages/MemberKnowledgePage")).MemberKnowledgePage } },
          { path: "activity", lazy: { Component: async () => (await loadMemberPages()).ActivityPage } },
          { path: "wallet", lazy: { Component: async () => (await loadMemberPages()).WalletPage } },
          { path: "shop", lazy: { Component: async () => (await loadMemberPages()).ShopPage } },
          { path: "raffle", lazy: { Component: async () => (await loadMemberPages()).RafflePage } },
          { path: "application", element: <Navigate to="/dashboard" replace /> },
          { path: "application/new", element: <Navigate to="/dashboard" replace /> },
        ],
      },
      {
        element: <StaffLayout departureReviews />,
        children: [{ path: "staff/departure-reviews/:reviewId?", lazy: { Component: async () =>
          (await import("./pages/StaffDepartureReviewsPage")).StaffDepartureReviewsPage } }],
      },
      {
        element: <StaffLayout captureReplays />,
        children: [{ path: "staff/capture-replays", lazy: { Component: async () =>
          (await import("./pages/CaptureReplaysPage")).CaptureReplaysPage } }],
      },
      {
        element: <StaffLayout />,
        children: [
          { path: "staff", lazy: { Component: async () => (await import("./pages/StaffOverviewPage")).StaffOverviewPage } },
          { path: "staff/applications", lazy: { Component: async () => (await loadStaffPages()).StaffApplicationsPage } },
          { path: "staff/support/:ticketId?", lazy: { Component: async () => (await import("./pages/SupportPage")).StaffSupportPage } },
          { path: "staff/tradehelper", lazy: { Component: async () => (await import("./pages/StaffTradeHelperPage")).StaffTradeHelperPage } },
          { path: "staff/tasks/:taskId?", lazy: { Component: async () => (await import("./pages/StaffTasksPage")).StaffTasksPage } },
          { path: "staff/gatherings/:gatheringId?", lazy: { Component: async () => (await import("./pages/StaffGatheringsPage")).StaffGatheringsPage } },
          { path: "staff/recruitment", lazy: { Component: async () => (await loadReports()).RecruitmentReportPage } },
          { path: "staff/roster", lazy: { element: async () => {
            const { RosterPage } = await import("./pages/RosterPage");
            return <RosterPage scope="staff" />;
          } } },
          { path: "staff/ranks", lazy: { Component: async () => (await import("./pages/MajesticRanksPage")).MajesticRanksPage } },
          { path: "staff/captures", lazy: { Component: async () => (await import("./pages/MajesticCapturesPage")).MajesticCapturesPage } },
          { path: "staff/reports", lazy: { Component: async () => (await loadReports()).FamilyReportsPage } },
          { path: "staff/notifications", lazy: { Component: async () => (await import("./pages/BrowserNotificationsPage")).BrowserNotificationsPage } },
          { path: "staff/news", lazy: { Component: async () => (await loadStaffPages()).StaffNewsPage } },
          { path: "staff/knowledge", lazy: { Component: async () => (await import("./pages/KnowledgeBasePage")).KnowledgeBasePage } },
          { path: "staff/majestic-family", lazy: { Component: async () => (await import("./pages/MajesticFamilyPage")).MajesticFamilyPage } },
          {
            element: <StaffEconomyLayout />,
            children: [
              { path: "staff/orders", lazy: { Component: async () => (await loadStaffPages()).StaffOrdersPage } },
              { path: "staff/shop", lazy: { Component: async () => (await loadStaffPages()).StaffShopPage } },
              { path: "staff/raffle", lazy: { Component: async () => (await loadStaffPages()).StaffRafflePage } },
              { path: "staff/activity", lazy: { Component: async () => (await loadStaffPages()).StaffActivityPage } },
              { path: "staff/adjustments", lazy: { Component: async () => (await loadStaffPages()).StaffAdjustmentsPage } },
            ],
          },
          { path: "staff/audit", lazy: { Component: async () => (await loadStaffPages()).StaffAuditPage } },
          { path: "staff/settings", lazy: { Component: async () => (await loadStaffPages()).StaffSettingsPage } },
        ],
      },
      { path: "*", element: <NotFoundPage /> },
    ],
  },
]);

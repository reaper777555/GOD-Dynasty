import { FeaturesProvider } from "./features";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter, redirectDocument, RouterProvider } from "react-router-dom";
import { Brand } from "./components/ui";
import { TradeHelperActivationPage } from "./pages/TradeHelperActivationPage";
import { TradeHelperPublicPage } from "./pages/TradeHelperPublicPage";
import { SiteDesignProvider } from "./siteDesign";
import "./styles.css";
import "./public-density.css";
import "./site-design.css";

function DownloadPage() {
  return <div className="public-shell">
    <a className="skip-link" href="#main-content">К содержанию</a>
    <header className="public-header">
      <Brand compact className="public-wordmark" />
      <a className="public-nav__action" href="/">На сайт GOD</a>
    </header>
    <main id="main-content"><TradeHelperPublicPage /></main>
  </div>;
}

const router = createBrowserRouter([
  { path: "/", loader: () => redirectDocument("/") },
  { path: "/tradehelper.html", element: <DownloadPage /> },
  { path: "/tradehelper", element: <DownloadPage /> },
  { path: "/dashboard/tradehelper/connect/:requestId", element: <TradeHelperActivationPage /> },
  { path: "*", loader: () => redirectDocument("/tradehelper") },
]);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <FeaturesProvider>
      <SiteDesignProvider><RouterProvider router={router} /></SiteDesignProvider>
    </FeaturesProvider>
  </StrictMode>,
);

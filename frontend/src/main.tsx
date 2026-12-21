import { FeaturesProvider } from "./features";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { RouterProvider } from "react-router-dom";
import { AuthProvider } from "./auth";
import { router } from "./router";
import { SiteDesignProvider } from "./siteDesign";
import "./styles.css";
import "./public-density.css";
import "./site-design.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <FeaturesProvider>
      <AuthProvider>
        <SiteDesignProvider><RouterProvider router={router} /></SiteDesignProvider>
      </AuthProvider>
    </FeaturesProvider>
  </StrictMode>,
);

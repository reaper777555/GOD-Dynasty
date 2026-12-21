import { FeaturesProvider } from "./features";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { AuthProvider } from "./auth";
import { OperationsPage } from "./pages/OperationsPage";
import "./styles.css";

createRoot(document.getElementById("root")!).render(<StrictMode>
  <FeaturesProvider>
    <AuthProvider><OperationsPage /></AuthProvider>
  </FeaturesProvider>
</StrictMode>);

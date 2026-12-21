import { FeaturesProvider } from "./features";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { MarketplacePage } from "./pages/marketplace/MarketplacePage";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <FeaturesProvider>
      <BrowserRouter>
        <Routes>
          <Route path="/marketplace.html" element={<MarketplacePage />} />
          <Route path="/marketplace/:kind?/:itemId?" element={<MarketplacePage />} />
        </Routes>
      </BrowserRouter>
    </FeaturesProvider>
  </StrictMode>,
);

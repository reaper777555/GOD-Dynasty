import { useEffect, useRef } from "react";
import { mountStudio } from "./studio-mount.js";
import studioStyles from "./studio-surface.css?url";

export default function MarketplaceEditor() {
  const surfaceRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const surface = surfaceRef.current;
    if (!surface) return;

    const shadow = surface.shadowRoot ?? surface.attachShadow({ mode: "open" });
    const styles = document.createElement("link");
    styles.rel = "stylesheet";
    styles.href = studioStyles;

    const status = document.createElement("p");
    status.id = "studio-status";
    status.setAttribute("role", "status");
    status.textContent = "Загружаем редактор…";

    const workspace = document.createElement("div");
    workspace.id = "god-screenshot-studio-root";
    workspace.tabIndex = -1;
    let studio: ReturnType<typeof mountStudio>;

    const start = () => {
      studio = mountStudio(workspace);
      if (studio) {
        status.remove();
        workspace.focus({ preventScroll: true });
      }
    };
    const showError = () => {
      status.textContent = "Редактор временно недоступен. Обновите страницу и попробуйте снова.";
    };
    styles.addEventListener("load", start, { once: true });
    styles.addEventListener("error", showError, { once: true });
    shadow.replaceChildren(styles, status, workspace);

    return () => {
      styles.removeEventListener("load", start);
      styles.removeEventListener("error", showError);
      studio?.destroy();
      shadow.replaceChildren();
    };
  }, []);

  return <div ref={surfaceRef} role="region" aria-label="Редактор изображений GOD" />;
}

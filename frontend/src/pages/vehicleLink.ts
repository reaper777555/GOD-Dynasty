import { defaultServer } from "./marketplace/catalog";
import { useEffect, useState } from "react";

// Use the same public catalogue key as marketplace_archive.market_item_id.
// Majestic's display aliases can differ from the model names in the market.
export function useVehicleLink(vehicle: { image_url?: string; model: string }) {
  const code = vehicle.image_url?.match(/^(?:\/garage\/vehicles\/v1\/|https:\/\/cdn\.majestic-files\.net\/public\/master\/static\/img\/vehicles\/)([a-z0-9_-]+)\.png$/i)?.[1];
  const [link, setLink] = useState<{ code: string; path: string }>();
  useEffect(() => {
    if (!code || !globalThis.crypto?.subtle) return;
    let active = true;
    const key = new TextEncoder().encode("vehicles\u001f" + code);
    crypto.subtle.digest("SHA-256", key).then(buffer => {
      if (!active) return;
      const id = Array.from(new Uint8Array(buffer, 0, 10), byte => byte.toString(16).padStart(2, "0")).join("");
      setLink({ code, path: "/marketplace/vehicles/market-vehicles-" + id + "?server_id=" + defaultServer });
    }).catch(() => { /* Keep search available when the browser cannot derive the key. */ });
    return () => { active = false; };
  }, [code]);
  if (link && link.code === code) return link.path;
  const name = vehicle.model.replace(/^\[RL\]\s*/i, "").trim() || vehicle.model;
  return "/marketplace/vehicles?server_id=" + defaultServer + "&q=" + encodeURIComponent(name);
}

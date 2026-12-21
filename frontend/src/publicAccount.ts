import type { MeResponse } from "./types";

export const staticCorrectionPath = "/dashboard/support?category=static_id";
export const discordLoginPath = "/oauth/start?return_to=%2Fdashboard";

export function publicAccountAction(me: MeResponse | null) {
  if (me?.permissions.member) return { label: "Открыть кабинет", path: "/dashboard", kind: "cabinet" } as const;
  if (me?.permissions.staff) return { label: "Открыть кабинет", path: "/staff", kind: "cabinet" } as const;
  if (me?.permissions.support_static_only) return { label: "Исправить Static ID", path: staticCorrectionPath, kind: "correction" } as const;
  return null;
}

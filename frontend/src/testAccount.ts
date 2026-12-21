import type { MeResponse } from "./types";

// Only imported by tests. API requests in the application always use the backend.
export const testAccount: MeResponse = {
  ok: true,
  user: { id: "42", display_name: "Player", avatar_url: "" },
  permissions: {
    member: true, staff: true, roles_verified: true, leadership: true, application_decisions: true,
    application_cooldown_admin: true, economy_admin: true, giveaways_member: true,
  },
  balances: { score: 30, wallet: 5 },
  csrf_token: "unit-test-only",
  shadow_mode: false,
};

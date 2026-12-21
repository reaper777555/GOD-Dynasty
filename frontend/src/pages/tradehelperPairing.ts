export const pairingIdPattern = /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/i;
export const memberPairingsPath = "/api/me/tradehelper/pairings";
export const staffPairingsPath = "/api/staff/tradehelper/pairings";

export interface TradeHelperPairing {
  request_id: string;
  user_code: string;
  status: "waiting_for_member" | "pending_review" | "approved";
  expires_at: string;
}

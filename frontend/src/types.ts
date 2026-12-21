export type Period = "7d" | "30d" | "all";

export interface LeaderboardRow {
  rank: number;
  user_id?: string;
  display_name: string | null;
  avatar_url: string;
  profile_state?: "available" | "hidden" | "unavailable";
  score: number;
}

export interface ShopItem {
  item_id: string;
  id?: string;
  sku?: string;
  name: string;
  description: string;
  price: number;
  stock: number | null;
  active: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface GiveawayWinner {
  user_id: string;
  position: number;
  fulfilled_at: string | null;
  fulfilled_by?: string | null;
}

export interface Giveaway {
  giveaway_id: string;
  guild_id: string;
  channel_id: string;
  discord_message_id: string | null;
  result_message_id?: string | null;
  winner_user_id: string | null;
  prize_title: string;
  prize_kind: "points" | "shop" | "manual";
  prize_description: string;
  prize_points: number | null;
  shop_item_id: string | null;
  shop_item_name: string | null;
  draw_at: string;
  status: "open" | "drawn" | "empty";
  participant_count: number;
  winner_limit: number;
  winners: GiveawayWinner[];
  joined?: boolean;
  eligible_count: number | null;
  fulfilled_at: string | null;
}

export interface GiveawaysResponse {
  ok: true;
  giveaways: Giveaway[];
}

export interface MeResponse {
  ok: true;
  user: {
    id: string;
    display_name: string;
    avatar_url: string;
  };
  permissions: {
    member: boolean;
    return_pending?: boolean;
    staff: boolean;
    leadership: boolean;
    application_decisions?: boolean;
    application_cooldown_admin?: boolean;
    economy_admin: boolean;
    economy_reset_family?: boolean;
    giveaways_member?: boolean;
    gatherings_member?: boolean;
    superadmin?: boolean;
    tech_support_agent?: boolean;
    tradehelper_license_issuer?: boolean;
    task_board?: boolean;
    support_identity_admin?: boolean;
    roster_link_primary?: boolean;
    roster_link_secondary?: boolean;
    support_static_only?: boolean;
    site_design_admin?: boolean;
    majestic_recovery?: boolean;
    departure_reviews?: boolean;
    capture_replays?: boolean;
    roles_verified: boolean;
  };
  balances: {
    score: number;
    wallet: number;
  };
  csrf_token: string;
  shadow_mode: boolean;
}

export interface ActivityRow {
  activity_date: string;
  text_score: number;
  voice_score: number;
  total_score: number;
  text_messages: number;
  voice_seconds: number;
}

export interface LedgerEntry {
  entry_id: string;
  user_id: number | string;
  amount: number;
  reason: string;
  reference_type: string;
  reference_id: string;
  created_at: string;
}

export interface ShopOrder {
  order_id: string;
  user_id: number | string;
  item_id: string;
  item_name: string;
  quantity: number;
  unit_price: number;
  total_cost: number;
  status: string;
  idempotency_key?: string;
  created_at: string;
  fulfilled_at: string | null;
  refunded_at: string | null;
  delivery_requested_at?: string | null;
}

export interface ShopOrderReceipt extends ShopOrder {
  updated_at: string;
  delivery_instructions: string;
  can_request_delivery: boolean;
}

export type ApplicationStatus =
  | "new"
  | "in_review"
  | "needs_info"
  | "interview"
  | "accepted_pending_role"
  | "accepted"
  | "rejected"
  | "check_refused"
  | "withdrawn";

export interface ApplicationRecord {
  application_id: string;
  applicant_user_id: number | string;
  status: ApplicationStatus;
  reviewer_user_id: number | null;
  submitted_at: string;
  updated_at: string;
  rejected_at: string | null;
  closed_at: string | null;
  closure_reason?: string | null;
  redacted_at: string | null;
  version: number;
  personal_data: Record<string, unknown> | null;
  screenshot_available?: boolean;
}

export interface ApplicationEvent {
  event_id: string;
  application_id: string;
  event_type: string;
  from_status: ApplicationStatus | null;
  to_status: ApplicationStatus | null;
  actor_user_id: number | null;
  created_at: string;
  detail: Record<string, unknown> | null;
}

export interface RaffleConfig {
  week_start: string;
  draw_date: string;
  prize_title: string;
  prize_amount: number;
  enabled: boolean;
  updated_by: number;
  updated_at: string;
}

export interface RaffleDraw {
  draw_id: string;
  week_start: string;
  draw_date: string;
  winning_ticket_id: string | null;
  winner_user_id: number | null;
  ticket_count: number;
  prize_title: string;
  prize_amount: number;
  state: string;
  drawn_at: string;
}

export type AuditEventSource = "application" | "interview" | "discord" | "moderation" | "web";

export interface AuditEvent {
  event_id: string;
  actor_user_id: string | null;
  action: string;
  target_type: string;
  target_id: string;
  detail: Record<string, unknown>;
  created_at: string;
  source?: AuditEventSource;
  application_id?: string | null;
  subject_user_id?: string | null;
}

export interface LeaderboardResponse {
  ok: true;
  period: Period;
  rows: LeaderboardRow[];
  live?: { activity_date: string; calculated_at: string };
}

export interface RewardsResponse {
  ok: true;
  items: ShopItem[];
}

export type ServerHealth = "online" | "degraded" | "offline" | "unknown";

export interface ServerStatusItem {
  id?: string;
  name: "GOD Core" | "GOD Bot" | string;
  status: ServerHealth;
  updated_at?: string;
}

export interface GameServerProjectStatus {
  id: "majestic" | "russiaonline" | string;
  name: string;
  status: ServerHealth;
  players: number | null;
  queued_players: number | null;
  servers: number | null;
  online_servers: number | null;
}

export interface GameServerStatus {
  id: string;
  name: string;
  project_id: "majestic" | "russiaonline";
  status: ServerHealth | "maintenance";
  players: number | null;
  queued_players: number | null;
  player_capacity: number | null;
}

export interface GameServersStatus {
  status: ServerHealth;
  updated_at: string | null;
  players: number | null;
  queued_players: number | null;
  servers: number | null;
  online_servers: number | null;
  projects: GameServerProjectStatus[];
  data_delayed?: boolean;
  items?: GameServerStatus[];
}

export interface ServerStatusResponse {
  ok: boolean;
  updated_at: string | null;
  services: ServerStatusItem[];
  game_servers?: GameServersStatus;
}

export type NewsStatus = "draft" | "published";

export interface NewsArticle {
  slug: string;
  title: string;
  summary: string;
  body?: string;
  cover_url: string | null;
  status: NewsStatus;
  published_at: string | null;
  updated_at: string;
  project?: string;
  source_type?: string;
  source_name?: string;
  source_url?: string | null;
  source?: {
    type?: string;
    name?: string;
    url?: string | null;
  };
}

export interface NewsListResponse {
  ok: true;
  items: NewsArticle[];
}

export interface NewsDetailResponse {
  ok: true;
  article: NewsArticle;
}

export interface ActivityResponse {
  ok: true;
  period: Period;
  rows: ActivityRow[];
  today: ActivityRow;
  progress?: { text: ActivityAwardProgress; voice: ActivityAwardProgress } | null;
}

export interface ActivityAwardProgress {
  eligible: number;
  earned: number;
  daily_cap: number;
  remaining_points: number;
  units_per_award: number;
  next_units: number | null;
  next_points: number;
  enabled: boolean;
}

export interface ActivityScoringRules {
  text_messages_per_award: number;
  text_points_per_award: number;
  text_daily_cap: number;
  voice_minutes_per_award: number;
  voice_points_per_award: number;
  voice_daily_cap: number;
  marathon_photo_points: number;
  marathon_video_points: number;
}

export interface ActivityRulesResponse {
  ok: true;
  active: ActivityScoringRules;
  scheduled: ActivityScoringRules | null;
  effective_date: string;
  revision: string;
  text_cooldown_seconds: number;
}

export interface LedgerResponse {
  ok: true;
  points: LedgerEntry[];
  wallet: LedgerEntry[];
}

export interface OrdersResponse {
  ok: true;
  orders: ShopOrder[];
}

export interface ApplicationResponse {
  ok: true;
  application: ApplicationRecord | null;
  events: ApplicationEvent[];
}

export interface RaffleResponse {
  ok: true;
  week_start: string;
  ticket_count: number;
  config: RaffleConfig | null;
  draw: RaffleDraw | null;
}

export interface StaffApplicationSummary extends Pick<
  ApplicationRecord,
  "application_id" | "status" | "submitted_at" | "updated_at" | "version"
> {
  applicant_user_id: string;
  character_name: string | null;
  static_id: string | null;
}

export interface StaffApplicationsResponse {
  ok: true;
  applications: StaffApplicationSummary[];
  next_cursor: string | null;
}

export interface StaffRaffleResponse {
  ok: true;
  config: RaffleConfig | null;
  draw: RaffleDraw | null;
  entrants: number;
}

export interface AuditResponse {
  ok: true;
  events: AuditEvent[];
  delivery?: {
    checked_at: string | null;
    last_delivery_at: string | null;
    oldest_pending_seconds: number;
    state: "online" | "delayed";
  };
}

export interface ApplicationSubmission {
  upload_id: string;
  game_nickname: string;
  static_id: string;
  ooc_age: number;
  real_name: string;
  birthday: string;
  city: string;
  about: string;
  games: string;
  online_time: string;
  timezone: string;
  join_reason: string;
  referral_source: string;
  recruiter?: string;
  consent: true;
}

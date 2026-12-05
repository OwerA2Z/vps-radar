export type DataMode = "all" | "real" | "demo";
export type TabId = "overview" | "trends" | "traders" | "timeline" | "admin";
export type PriceMetric = "net_premium" | "ask_price";

export interface SyncMeta {
  last_sync_at: string | null;
  status: string;
  last_added: number;
  last_total: number;
  error_message: string;
}

export interface FeaturedVendorCard {
  vendor: string;
  display_name: string;
  trade_count: number;
  ask_count: number;
  bid_count: number;
  median_premium_cny: number | null;
  hot_sku: {
    sku_key: string;
    sku_label: string;
    count: number;
  } | null;
}

export interface OverviewResponse {
  stats: {
    total_posts: number;
    vps_trades: number;
    suspect_traders: number;
    unread_alerts: number;
    flip_pairs: number;
    real_posts: number;
    demo_posts: number;
  };
  alert_keys?: string[];
  featured_vendors: FeaturedVendorCard[];
  sync_meta: SyncMeta;
  llm_enabled: boolean;
  llm_model: string | null;
  public_mode?: boolean;
  db_backend?: string;
}

export interface VendorMeta {
  id: string;
  name: string;
  display_name: string;
  priority: number;
  sku_count: number;
}

export interface SkuSummary {
  vendor: string;
  vendor_priority: number;
  sku_key: string;
  sku_label: string;
  region: string;
  total_count: number;
  ask_count: number;
  bid_count: number;
  latest_premium_cny: number | null;
  median_ask_premium_cny: number | null;
  median_bid_premium_cny: number | null;
  median_ask_price_cny: number | null;
  latest_pub_date: string;
  is_watched: boolean;
}

export interface TrendPoint {
  date: string;
  timestamp: string;
  value: number;
  post_id: string;
  title: string;
  creator: string;
  link: string;
  price_mode: string;
  ask_price_cny: number | null;
  net_premium_cny: number | null;
  expire_date: string | null;
  transfer_type: string;
  is_demo: boolean;
}

export interface DailyMedianPoint {
  date: string;
  midday_iso?: string;
  median: number;
  count: number;
}

export interface TradeRecordItem {
  post_id: string;
  title: string;
  link: string;
  creator: string;
  direction: string;
  price_mode: string;
  ask_price_cny: number | null;
  net_premium_cny: number | null;
  residual_value_cny: number | null;
  renew_price: number | null;
  renew_currency: string | null;
  billing_cycle: string | null;
  expire_date: string | null;
  transfer_type: string;
  parse_source: string;
  confidence: number;
  pub_date: string;
  is_demo: boolean;
}

export interface SkuTrendResponse {
  sku: {
    sku_key: string;
    sku_label: string;
    vendor: string;
    region: string;
    total_count: number;
    ask_median: number | null;
    bid_median: number | null;
    latest_ask: number | null;
    delta_cny: number | null;
    is_watched: boolean;
  };
  metric: PriceMetric;
  timezone?: string;
  ask_points: TrendPoint[];
  bid_points: TrendPoint[];
  ask_daily_median: DailyMedianPoint[];
  bid_daily_median: DailyMedianPoint[];
  records: TradeRecordItem[];
}

export interface ScoreBreakdown {
  flip_score: number;
  ratio_score: number;
  freq_score: number;
  premium_score: number;
}

export interface TraderItem {
  creator: string;
  score: number;
  risk_level: "high" | "medium" | "low";
  breakdown: ScoreBreakdown;
  flip_count: number;
  est_profit_cny: number;
  total_posts: number;
  vps_trade_posts: number;
  trade_ratio: number;
  recent_30d_buys: number;
  recent_30d_sells: number;
  avg_premium_deviation: number;
  tags: string[];
  top_vendors: string[];
  latest_pub_date: string | null;
  is_watched: boolean;
}

export interface FlipPairItem {
  id: number;
  sku_key: string;
  sku_label: string;
  buy_post_id: string;
  sell_post_id: string;
  buy_title: string;
  sell_title: string;
  buy_link: string;
  sell_link: string;
  buy_price_cny: number | null;
  sell_price_cny: number | null;
  buy_premium_cny: number | null;
  sell_premium_cny: number | null;
  profit_cny: number;
  hold_days: number;
  buy_date: string;
  sell_date: string;
  is_demo: boolean;
}

export interface TimelinePostItem {
  post_id: string;
  title: string;
  category: string;
  category_label: string;
  link: string;
  pub_date: string;
  is_demo: boolean;
  direction: string | null;
  asset_type: string | null;
  vendor: string | null;
  sku_key: string | null;
  sku_label: string | null;
  price_mode: string | null;
  ask_price_cny: number | null;
  net_premium_cny: number | null;
  expire_date: string | null;
  transfer_type: string | null;
}

export interface UserProfileResponse {
  profile: TraderItem;
  category_breakdown: { category: string; label: string; count: number }[];
  flip_pairs: FlipPairItem[];
  timeline: TimelinePostItem[];
}

export interface AlertItem {
  id: number;
  alert_key?: string;
  alert_type: "flip_loop" | "high_freq_trader" | "price_spike" | "bargain_drop";
  severity: "high" | "medium" | "low";
  creator: string | null;
  sku_key: string | null;
  post_id: string | null;
  title: string;
  summary: string;
  detail: Record<string, unknown>;
  is_read: boolean;
  created_at: string;
  is_demo: boolean;
}

export interface UserSearchItem {
  creator: string;
  post_count: number;
  latest_pub: string;
}

export interface AdminAuthStatus {
  public_mode: boolean;
  admin_token_configured: boolean;
  authenticated: boolean;
}

export interface AISettingsResponse {
  enabled: boolean;
  base_url: string;
  model: string;
  timeout_seconds: number;
  has_api_key: boolean;
  api_key_masked: string;
  source: "db" | "env" | "none" | "error";
  updated_at: string | null;
}

export interface AISettingsUpdatePayload {
  enabled: boolean;
  base_url: string;
  api_key?: string | null;
  clear_api_key?: boolean;
  model: string;
  timeout_seconds: number;
}

export interface AITestPayload {
  base_url?: string;
  api_key?: string;
  model?: string;
  timeout_seconds?: number;
}

export interface AITestResponse {
  ok: boolean;
  latency_ms: number;
  model: string;
  message: string;
}

export interface AdminSkuConfig {
  sku_key: string;
  label: string;
  region: string;
  default_renew_price?: number | null;
  default_renew_currency?: string | null;
  default_billing_cycle?: string | null;
  patterns: string[];
  standalone_patterns: string[];
  negative_patterns?: string[];
}

export interface AdminVendorConfig {
  vendor_id: string;
  name: string;
  display_name: string;
  priority: number;
  enabled: boolean;
  aliases: string[];
  skus: AdminSkuConfig[];
  updated_at: string | null;
}

export interface AdminVendorCreatePayload {
  vendor_id: string;
  name: string;
  display_name?: string;
  priority: number;
  enabled: boolean;
  aliases: string[];
  skus: AdminSkuConfig[];
}

export interface AdminVendorUpdatePayload {
  name: string;
  display_name?: string;
  priority: number;
  enabled: boolean;
  aliases: string[];
  skus: AdminSkuConfig[];
}

export interface ReparseResponse {
  status: string;
  op_id?: string;
  parser_version: string;
  total: number;
  applied: number;
  updated_trades?: number;
  skipped_stale: number;
  stale_catalog?: boolean;
  lease_lost?: boolean;
  catalog_revision?: number;
  parsed_trades: number;
  removed_trades: number;
  flip_pairs: number;
  alerts: number;
  traders?: number;
}

export interface AdminTrackedOpState {
  op_id: string;
  found: boolean;
  running: boolean;
  status: "idle" | "running" | "ok" | "error" | "not_found";
  message: string;
  result: Record<string, unknown> | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface AdminOpState {
  running: boolean;
  op_id: string | null;
  started_at: string | null;
  heartbeat_at?: string | null;
  finished_at: string | null;
  status: "idle" | "running" | "ok" | "error";
  message: string;
  result: Record<string, unknown> | null;
  tracked?: AdminTrackedOpState | null;
}

export interface AdminOpsStatusResponse {
  sync: AdminOpState;
  reparse: AdminOpState;
}

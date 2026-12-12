export type DataMode = "all" | "real" | "demo";
export type TabId =
  | "overview"
  | "trends"
  | "deals"
  | "traders"
  | "timeline"
  | "watchlist"
  | "assets"
  | "calculator"
  | "admin";
export type PriceMetric = "net_premium" | "ask_price";
export type TrendDays = 7 | 30 | 90 | 0;
export type SkuSortKey = "count" | "latest" | "premium_desc" | "premium_asc";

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

export interface MarketPulse {
  days: { date: string; count: number }[];
  hot: PulseEntry[];
  movers: PulseEntry[];
  bargains: PulseEntry[];
  changes?: Record<string, MarketUpdate[]>;
  latest?: MarketUpdate[];
  drops?: MarketUpdate[];
}

export interface MarketUpdate extends Omit<PulseEntry, "value"> {
  value: number | null;
  region?: string;
  saved?: number;
  cuts?: number;
  last_cut?: string;
  samples?: number;
  prior_samples?: number;
  heat?: number;
  count?: number;
  total?: boolean;
  previous?: number | null;
  title?: string;
}

export interface PulseEntry {
  link?: string | null;
  sku_key: string;
  sku_label: string;
  vendor: string;
  value: number;
  posted?: string;
}

export interface OverviewResponse {
  pulse?: MarketPulse;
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
  alert_keys_total?: number;
  alert_keys_truncated?: boolean;
  featured_vendors: FeaturedVendorCard[];
  sync_meta: SyncMeta;
  llm_enabled: boolean;
  llm_model: string | null;
  public_mode?: boolean;
  db_backend?: string;
  sync_interval_seconds?: number;
  rss_sync_enabled?: boolean;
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
  active_low?: number | null;
  week_posts?: number;
  ask_change_cny?: number | null;
  median_ask_premium_cny: number | null;
  median_bid_premium_cny: number | null;
  median_ask_price_cny: number | null;
  baseline_window_days?: number | null;
  baseline_sample_count?: number;
  baseline_fallback?: string | null;
  outliers_removed?: number;
  latest_pub_date: string;
  is_watched: boolean;
}

export type TradeStatus = "active" | "closed";

export interface TrendPoint {
  date: string;
  timestamp: string;
  value: number;
  post_id: string;
  title: string;
  creator: string;
  link: string;
  trade_status?: TradeStatus;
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
  open?: boolean;
  quote_history?: {at: string; before: number; after: number}[];
  previous_quote_cny?: number | null;
  local_day?: string;
  post_id: string;
  title: string;
  link: string;
  creator: string;
  direction: string;
  trade_status?: TradeStatus;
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
  manual_override?: boolean;
  manual_fields?: string[];
  manual_note?: string | null;
  manual_edited_by?: string | null;
  manual_edited_at?: string | null;
}

export type TradeRecordAssociationAction = "keep" | "rebind" | "unlink" | "mark_non_vps";
export type TradeRecordPriceMode = "premium" | "residual_plus" | "total" | "unknown";
export type TradeRecordDirection = "sell" | "buy" | "unknown";

export interface AdminTradeRecordUpdatePayload {
  association_action?: TradeRecordAssociationAction;
  sku_key?: string | null;
  price_mode?: TradeRecordPriceMode;
  net_premium_cny?: number | null;
  ask_price_cny?: number | null;
  residual_value_cny?: number | null;
  direction?: TradeRecordDirection;
  trade_status?: TradeStatus;
  manual_note?: string | null;
}

export interface AdminTradeRecordDetail extends TradeRecordItem {
  asset_type: string;
  vendor: string;
  sku_key: string;
  sku_label: string;
  region: string;
  manual_override: boolean;
  manual_fields: string[];
  manual_note: string | null;
  manual_edited_by: string | null;
  manual_edited_at: string | null;
}

export interface AdminTradeRecordUpdateResponse {
  status: string;
  record: AdminTradeRecordDetail;
}

export interface AdminTradeRecordResetResponse {
  status: string;
  post_id: string;
  deleted: boolean;
  record: AdminTradeRecordDetail | null;
}

export type ManualRecordCategoryFilter = "all" | "vps" | "unknown" | "non_vps";

export interface AdminManualTradeRecordsResponse {
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
  items: AdminTradeRecordDetail[];
}

export interface SkuTrendResponse {
  daily_ranges?: Record<"ask" | "bid", Record<string, {low: number; high: number}>>;
  market?: {
    history_count?: number; history_low?: number; history_high?: number; history_rank?: number | null;
    ask: number | null; bid: number | null; asks: number; bids: number;
    low: number | null; high: number | null; median: number | null;
    count: number; rank: number | null;
  };
  sku: {
    sku_key: string;
    sku_label: string;
    vendor: string;
    region: string;
    total_count: number;
    ask_median: number | null;
    bid_median: number | null;
    latest_ask: number | null;
    latest_bid?: number | null;
    ask_low?: number | null;
    ask_high?: number | null;
    delta_cny: number | null;
    baseline_median_cny?: number | null;
    baseline_window_days?: number | null;
    baseline_sample_count?: number;
    baseline_fallback?: string | null;
    outliers_removed?: number;
    is_watched: boolean;
  };
  metric: PriceMetric;
  timezone?: string;
  total_records_in_window?: number;
  returned_records?: number;
  truncated?: boolean;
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
  latest_trade?: {
    sku_label: string;
    direction: string;
    pub_date: string;
    net_premium_cny: number | null;
    trade_status: TradeStatus;
  };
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

export interface CalendarDay {
  count:number;
  offers:{sku:string; label:string; vendor:string; demo:boolean; median:number; low:number;
    count:number; delta:number|null; gap:number|null}[];
}

export interface TimelinePostItem {
  quote_history?: {at:string; before:number; after:number}[];
  open?:boolean;
  post_id: string;
  title: string;
  category: string;
  category_label: string;
  link: string;
  pub_date: string;
  is_demo: boolean;
  direction: string | null;
  trade_status?: TradeStatus | null;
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

export type AdminAuthMethod = "session" | "token" | "local_bypass" | null;

export interface AdminAuthStatus {
  public_mode: boolean;
  admin_token_configured: boolean;
  admin_account_configured: boolean;
  authenticated: boolean;
  auth_method: AdminAuthMethod;
  username: string | null;
  can_setup_account: boolean;
  must_change_password: boolean;
}

export interface AdminLoginPayload {
  username: string;
  password: string;
}

export interface AdminSetupPayload {
  username: string;
  password: string;
}

export interface AdminChangePasswordPayload {
  current_password?: string;
  new_password: string;
  new_username?: string;
}

export interface AdminChangePasswordResponse extends AdminAuthStatus {
  sessions_revoked?: boolean;
}

export type AIJsonMode = "auto" | "on" | "off";

export interface AISettingsResponse {
  enabled: boolean;
  base_url: string;
  model: string;
  timeout_seconds: number;
  json_mode?: AIJsonMode;
  max_calls_per_round?: number;
  max_calls_per_day?: number;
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
  json_mode?: AIJsonMode;
  max_calls_per_round?: number;
  max_calls_per_day?: number;
}

export interface AIUsageMetrics {
  calls: number;
  success_calls: number;
  failed_calls: number;
  json_fallback_calls: number;
  quota_skipped: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  total_latency_ms: number;
  success_rate: number;
  avg_latency_ms: number;
}

export interface AIUsageDayItem extends AIUsageMetrics {
  day: string;
}

export interface AIUsageResponse {
  timezone: string;
  days: number;
  limits: {
    json_mode: AIJsonMode;
    max_calls_per_round: number;
    max_calls_per_day: number;
  };
  today: AIUsageDayItem & {
    remaining_calls_today: number | null;
  };
  summary: AIUsageMetrics;
  daily: AIUsageDayItem[];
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

export type ParserIssueScope = "all" | "unknown" | "general" | "low_confidence" | "missing_price";

export interface ReparseRequestOptions {
  scope?: ParserIssueScope;
  days?: number;
  vendor?: string | null;
  limit?: number;
}

export interface ReparseResponse {
  status: string;
  op_id?: string;
  parser_version: string;
  scope?: ParserIssueScope;
  days?: number;
  vendor?: string | null;
  limit?: number;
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

export interface ParserUnmatchedTerm {
  term: string;
  count: number;
  sample_titles: string[];
}

export type ReviewIssue = ParserIssueScope | "price_alert" | "duplicate";

export interface ParserQualitySample extends TradeRecordItem {
  issues: ReviewIssue[];
  sku_label: string;
  description_snippet: string;
  vendor: string;
  sku_key: string;
  trade_status: TradeStatus;
}

export interface ParserQualityResponse {
  days: number;
  is_demo: number;
  issue: ReviewIssue;
  sample_total: number;
  health: {
    attempts: number; successes: number; last_sync: string | null; latest_post: string | null;
    duplicates: number; price_alerts: number; complete: number;
  };
  target_posts: number;
  funnel: {
    total_posts: number;
    trade_posts: number;
    vps_posts: number;
    non_vps_posts: number;
    unknown_asset_posts: number;
    closed_posts: number;
  };
  quality: {
    concrete_sku_count: number;
    concrete_sku_rate: number;
    general_count: number;
    general_rate: number;
    unknown_sku_count: number;
    unknown_sku_rate: number;
    missing_price_count: number;
    missing_price_rate: number;
    low_confidence_count: number;
    low_confidence_rate: number;
  };
  by_source: {
    rules: { count: number; rate: number; avg_confidence: number };
    llm: { count: number; rate: number; avg_confidence: number };
  };
  top_unmatched_terms: ParserUnmatchedTerm[];
  samples: ParserQualitySample[];
}

export interface ParserTestPayload {
  title: string;
  description?: string;
  category?: string;
  pub_date?: string | null;
  allow_llm?: boolean;
}

export interface ParserTestTrace {
  is_trade_post: { matched: boolean; reason: string };
  vendor: {
    matched: string;
    vendor_id: string | null;
    alias: string | null;
    location: string | null;
  };
  sku: {
    sku_key: string;
    sku_label: string;
    match_type: string;
    matched_pattern: string | null;
    location: string | null;
    excluded_skus: { sku_key: string; negative_pattern: string }[];
  };
  asset_type: { value: string; reason: string };
  direction: { value: string; reason: string };
  trade_status: { value: string; reason: string };
  pricing: {
    price_mode: string;
    matched_rule: string;
    renew_price: number | null;
    renew_currency: string | null;
    billing_cycle: string | null;
    used_default_renew: boolean;
    expire_date: string | null;
    residual_value_cny: number | null;
    ask_price_cny: number | null;
    net_premium_cny: number | null;
  } | null;
  needs_llm: boolean;
  needs_llm_reasons: string[];
  llm_called: boolean;
  llm_status: string | null;
  llm_json_fallback?: boolean;
  latency_ms: number;
}

export interface ParserTestResponse {
  is_trade_post: boolean;
  result: Record<string, unknown> | null;
  trace: ParserTestTrace;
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

export type NotifyChannelId = "telegram" | "bark" | "feishu" | "webhook";
export type NotifyAlertType = "bargain_drop" | "price_spike" | "flip_loop" | "high_freq_trader";
export type NotifyMinSeverity = "info" | "medium" | "high";
export type NotifySubDirection = "sell" | "buy" | "any";

export interface NotifyCustomSubscription {
  id: string;
  name: string;
  enabled: boolean;
  sku_key: string;
  direction: NotifySubDirection;
  max_net_premium_cny: number | null;
  historical_low?: boolean;
  region?: string;
  min_net_premium_cny?: number | null;
  min_residual_cny?: number | null;
  min_discount_below_median_cny: number | null;
}

export interface NotifyRulesConfig {
  alert_types: NotifyAlertType[];
  min_severity: NotifyMinSeverity;
  max_per_round: number;
  quiet_hours_enabled: boolean;
  quiet_hours_start: string;
  quiet_hours_end: string;
  custom_subscriptions: NotifyCustomSubscription[];
}

export interface NotifyTelegramPublicConfig {
  enabled: boolean;
  api_base: string;
  chat_id: string;
  has_bot_token: boolean;
  bot_token_masked: string;
}

export interface NotifyBarkPublicConfig {
  enabled: boolean;
  server_url: string;
  group: string;
  sound: string;
  has_device_key: boolean;
  device_key_masked: string;
}

export interface NotifyFeishuPublicConfig {
  enabled: boolean;
  has_webhook_url: boolean;
  webhook_url_masked: string;
  has_secret: boolean;
  secret_masked: string;
}

export interface NotifyWebhookPublicConfig {
  enabled: boolean;
  has_url: boolean;
  url_masked: string;
  has_bearer_token: boolean;
  bearer_token_masked: string;
}

export interface NotifySettingsResponse {
  enabled: boolean;
  source: "db" | "default" | "error";
  updated_at: string | null;
  notify_allow_private_urls?: boolean;
  channels: {
    telegram: NotifyTelegramPublicConfig;
    bark: NotifyBarkPublicConfig;
    feishu: NotifyFeishuPublicConfig;
    webhook: NotifyWebhookPublicConfig;
  };
  rules: NotifyRulesConfig;
}

export interface NotifySettingsUpdatePayload {
  enabled: boolean;
  channels: {
    telegram?: {
      enabled: boolean;
      api_base: string;
      chat_id: string;
      bot_token?: string | null;
      clear_bot_token?: boolean;
    };
    bark?: {
      enabled: boolean;
      server_url: string;
      group: string;
      sound: string;
      device_key?: string | null;
      clear_device_key?: boolean;
    };
    feishu?: {
      enabled: boolean;
      webhook_url?: string | null;
      clear_webhook_url?: boolean;
      secret?: string | null;
      clear_secret?: boolean;
    };
    webhook?: {
      enabled: boolean;
      url?: string | null;
      clear_url?: boolean;
      bearer_token?: string | null;
      clear_bearer_token?: boolean;
    };
  };
  rules: NotifyRulesConfig;
}

export interface NotifyTestPayload {
  channel: NotifyChannelId;
  config?: Record<string, unknown>;
}

export interface NotifyTestResponse {
  ok: boolean;
  channel: NotifyChannelId;
  latency_ms: number;
  message: string;
}

export interface NotifyLogItem {
  id: number;
  alert_key: string;
  channel_id: string;
  channel_type: string;
  status: "sent" | "failed" | "pending" | string;
  error_message: string | null;
  attempt_count?: number;
  next_retry_at?: string | null;
  created_at: string;
}

// ==================== 残值计算器与动态汇率/非 VPS 过滤词 ====================

export type BillingCycleKey =
  | "monthly"
  | "quarterly"
  | "semi_annual"
  | "yearly"
  | "biennial"
  | "triennial";

export interface BillingCycleOption {
  key: BillingCycleKey;
  label: string;
  days: number;
}

export interface CalculatorSkuPreset {
  sku_key: string;
  vendor: string;
  label: string;
  region: string;
  default_renew_price: number | null;
  default_renew_currency: string | null;
  default_billing_cycle: string | null;
}

export interface CalculatorMetaResponse {
  fx_rates: Record<string, number>;
  fx_source: "db" | "env" | "default" | "error";
  fx_updated_at: string | null;
  billing_cycles: BillingCycleOption[];
  sku_presets: CalculatorSkuPreset[];
}

export interface SavedPost {
  post_id: string; title: string; link: string; sku_key: string; price_mode: string;
  ask_price_cny: number | null; net_premium_cny: number | null; trade_status?: string;
  expire_date?: string | null; is_demo: boolean | number;
}

export interface OwnedAsset {
  id?: string; name: string; sku_key: string; cost: number; renew_price: number;
  renew_currency: string; billing_cycle: BillingCycleKey; expire_date: string; remind: boolean;
}

export interface MarketOffer extends CalculatorPrefill {
  open: boolean;
  sku_key: string; sku_label: string; vendor: string; region: string;
  creator: string; post_id: string; pub_date: string; link: string; title: string;
  net_premium_cny: number; trade_status: string; is_demo: number;
}
export interface Deal extends MarketOffer {
  updated: string;
  median: number; gap: number; count: number; discount: number | null; timestamp: number;
}
export interface EstimateBand {
  prices: number[];
  demo: boolean; count: number; low: number | null; median: number | null;
  high: number | null; refs: MarketOffer[];
}
export interface CalculatorPrefill {
  price_mode?: string;
  net_premium_cny?: number | null;
  post_id?: string;
  is_demo?: number;
  sku_key?: string | null;
  ask_price_cny?: number | null;
  expire_date?: string | null;
  renew_price?: number | null;
  renew_currency?: string | null;
  billing_cycle?: string | null;
  title?: string | null;
}

export interface AdminFxSettingsResponse {
  rates: Record<string, number>;
  defaults: Record<string, number>;
  source: "db" | "env" | "default" | "error";
  updated_at: string | null;
  write_committed?: boolean;
}

export interface AdminNonVpsKeywordsResponse {
  keywords: string[];
  defaults: string[];
  source: "db" | "default" | "error";
  updated_at: string | null;
  write_committed?: boolean;
}

// ==================== C-3：我的关注与多 SKU 走势对比 ====================

export interface WatchlistRecord {
  id?: number;
  target_type: "user" | "sku";
  target_value: string;
  note: string;
  created_at: string;
}

export interface WatchlistResponse {
  items: WatchlistRecord[];
  storage: "server" | "browser_local";
}

export type WatchlistImportMode = "merge" | "replace";

export interface WatchlistImportResponse {
  items: WatchlistRecord[];
  items_redacted?: boolean;
  storage: "server";
  imported_skus: number;
  imported_users: number;
}

export interface SkuCompareSeriesItem {
  spec?: {text: string; link: string} | null;
  sku_key: string;
  sku_label: string;
  vendor: string;
  region: string;
  total_count: number;
  ask_count: number;
  bid_count: number;
  ask_median: number | null;
  bid_median: number | null;
  latest_ask: number | null;
  delta_cny: number | null;
  baseline_median_cny: number | null;
  baseline_window_days: number | null;
  baseline_sample_count: number;
  baseline_fallback: string | null;
  outliers_removed: number;
  is_watched: boolean;
  ask_daily_median: DailyMedianPoint[];
  bid_daily_median: DailyMedianPoint[];
}

export interface SkuCompareResponse {
  metric: PriceMetric;
  days: number;
  timezone?: string;
  series: SkuCompareSeriesItem[];
}

// ==================== D-1：倒爷评分榜分页与精准查询 ====================

export type TraderRiskFilter = "all" | "high" | "medium" | "low";
export type TraderSortKey =
  | "score_desc"
  | "flip_desc"
  | "sells_desc"
  | "premium_desc"
  | "active_desc";

export interface TradersQueryParams {
  mode: DataMode;
  only_watched?: boolean;
  q?: string;
  risk_level?: TraderRiskFilter;
  sort?: TraderSortKey;
  creators?: string[];
  page?: number;
  page_size?: number;
}

export interface TradersResponse {
  items: TraderItem[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

// ==================== D-2：行情日报 / 周报简报 ====================

export type DigestPeriodType = "daily" | "weekly";

export interface DigestHotSku {
  sku_key: string;
  sku_label: string;
  vendor: string;
  count: number;
  ask_count: number;
  bid_count: number;
  median_premium_cny: number | null;
}

export interface DigestPriceMover {
  sku_key: string;
  sku_label: string;
  vendor: string;
  window_median_cny: number;
  baseline_median_cny: number;
  delta_cny: number;
  sample_count: number;
}

export interface DigestFeaturedAlert {
  alert_key: string;
  alert_type: string;
  severity: string;
  sku_key: string | null;
  title: string;
  summary: string;
  created_at: string;
}

export interface DigestTopFlip {
  creator: string;
  sku_key: string;
  sku_label: string;
  profit_cny: number;
  hold_days: number;
  sell_date: string;
}

export interface MarketDigestStats {
  period_label?: string;
  window_days?: number;
  volume?: {
    total_trades: number;
    ask_count: number;
    bid_count: number;
    closed_count: number;
    active_vendors: number;
    new_alerts: number;
    new_flips: number;
  };
  hot_skus?: DigestHotSku[];
  price_movers?: {
    risers: DigestPriceMover[];
    fallers: DigestPriceMover[];
  };
  featured_alerts?: DigestFeaturedAlert[];
  top_flips?: DigestTopFlip[];
}

export interface MarketDigestItem {
  id: number;
  digest_key: string;
  period_type: DigestPeriodType;
  is_demo: number;
  period_start: string;
  period_end: string;
  title: string;
  summary_md: string;
  stats: MarketDigestStats;
  source: "rules" | "llm" | string;
  ai_model: string | null;
  pushed_at: string | null;
  created_at: string;
  ai_fallback_reason?: string | null;
}

export interface DigestSettingsResponse {
  auto_daily_enabled: boolean;
  daily_hour: number;
  auto_weekly_enabled: boolean;
  weekly_weekday: number;
  weekly_hour: number;
  auto_use_ai: boolean;
  auto_push: boolean;
  source: "db" | "default" | "error";
  updated_at: string | null;
  write_committed?: boolean;
}

export interface DigestSettingsUpdatePayload {
  auto_daily_enabled: boolean;
  daily_hour: number;
  auto_weekly_enabled: boolean;
  weekly_weekday: number;
  weekly_hour: number;
  auto_use_ai: boolean;
  auto_push: boolean;
}

export interface DigestPushResponse {
  ok: boolean;
  skipped: boolean;
  reason?: string;
  message?: string;
  sent: number;
  failed: number;
  pushed_at?: string | null;
  results: { channel: string; ok: boolean; latency_ms: number; message: string }[];
}

export type SchedulerEffectiveRunner = "external_worker" | "web_scheduler" | "none" | "unknown";

export interface RssSyncSettingsResponse {
  enabled: boolean;
  interval_seconds: number;
  source: "db" | "env" | "default";
  env_default_interval_seconds: number;
  scheduler_enabled: boolean;
  effective_runner: SchedulerEffectiveRunner;
  worker_alive: boolean;
  worker_last_heartbeat_at: string | null;
  runtime_status_error?: boolean;
  updated_at: string | null;
}

export interface RssSyncSettingsUpdatePayload {
  enabled: boolean;
  interval_seconds: number;
}

export interface AdminRuntimeSettingsDefaults {
  median_window_days: number;
  rss_url: string;
  display_timezone: string;
  session_ttl_hours: number;
}

export interface AdminRuntimeSettingsResponse {
  median_window_days: number;
  rss_url: string;
  display_timezone: string;
  session_ttl_hours: number;
  source: "db" | "env" | "default";
  env_defaults: AdminRuntimeSettingsDefaults;
  updated_at: string | null;
}

export interface AdminRuntimeSettingsUpdatePayload {
  median_window_days: number;
  rss_url: string;
  display_timezone: string;
  session_ttl_hours: number;
}

// ==================== 服务模块与 API 接口访问控制中心 ====================

export type ServiceAccessMode = "public" | "admin_only" | "disabled";
export type ServiceMinAccessMode = "public" | "admin_only";

export interface PublicServiceModuleStatus {
  enabled: boolean;
  frontend_tab: TabId | null;
  label: string;
  accessible: boolean;
  effective_access: ServiceAccessMode;
}

export interface WatchlistCapability {
  readable: boolean;
  can_create: boolean;
  can_import: boolean;
  can_delete: boolean;
  use_server_storage: boolean;
}

export interface AlertsReadCapability {
  use_server_storage: boolean;
  can_mark_read: boolean;
  can_mark_all_read: boolean;
}

export interface ServiceCapabilities {
  watchlist: WatchlistCapability;
  alerts_read: AlertsReadCapability;
  digest_card_visible: boolean;
}

export interface ServicesStatusResponse {
  is_admin: boolean;
  public_mode: boolean;
  revision: number;
  modules: Record<string, PublicServiceModuleStatus>;
  capabilities?: ServiceCapabilities;
}

export interface AdminServiceModuleItem {
  module_id: string;
  label: string;
  description: string;
  category: "frontend" | "ops" | "core";
  frontend_tab: TabId | null;
  enabled: boolean;
  default_enabled: boolean;
  protected: boolean;
  customized: boolean;
  route_count: number;
  customized_route_count: number;
}

export interface AdminServiceRouteItem {
  key: string;
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE" | string;
  path: string;
  module_id: string;
  module_label: string;
  module_enabled: boolean;
  label: string;
  description: string;
  default_access: ServiceMinAccessMode;
  override_access: ServiceAccessMode | null;
  effective_access: ServiceAccessMode;
  min_access: ServiceMinAccessMode;
  protected: boolean;
  customized: boolean;
  local_state_write: boolean;
}

export interface AdminServicesSummary {
  total_modules: number;
  disabled_modules: number;
  total_routes: number;
  customized_modules: number;
  customized_routes: number;
  customized_total: number;
  disabled_routes: number;
  admin_only_routes: number;
  public_routes: number;
}

export interface AdminServicesResponse {
  revision: number;
  updated_at: string | null;
  source: "default" | "db" | "error";
  corrupted?: boolean;
  public_mode: boolean;
  summary: AdminServicesSummary;
  modules: AdminServiceModuleItem[];
  routes: AdminServiceRouteItem[];
}

export interface AdminServiceBulkUpdatePayload {
  modules: Record<string, boolean>;
  routes: Record<string, ServiceAccessMode | null>;
}

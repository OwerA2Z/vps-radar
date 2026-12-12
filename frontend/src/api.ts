import type {
  AdminAuthStatus,
  Deal, EstimateBand, OwnedAsset, SavedPost, CalendarDay,
  AdminChangePasswordPayload,
  AdminChangePasswordResponse,
  AdminFxSettingsResponse,
  AdminManualTradeRecordsResponse,
  AdminNonVpsKeywordsResponse,
  AdminOpsStatusResponse,
  AdminRuntimeSettingsResponse,
  AdminRuntimeSettingsUpdatePayload,
  AdminServiceBulkUpdatePayload,
  AdminServicesResponse,
  AdminTradeRecordResetResponse,
  AdminTradeRecordUpdatePayload,
  AdminTradeRecordUpdateResponse,
  AdminVendorConfig,
  AdminVendorCreatePayload,
  AdminVendorUpdatePayload,
  AISettingsResponse,
  AISettingsUpdatePayload,
  AITestPayload,
  AITestResponse,
  AIUsageResponse,
  AlertItem,
  CalculatorMetaResponse,
  DataMode,
  DigestPeriodType,
  DigestPushResponse,
  DigestSettingsResponse,
  DigestSettingsUpdatePayload,
  ManualRecordCategoryFilter,
  MarketDigestItem,
  NotifyLogItem,
  NotifySettingsResponse,
  NotifySettingsUpdatePayload,
  NotifyTestPayload,
  NotifyTestResponse,
  OverviewResponse,
  ParserQualityResponse,
  ReviewIssue,
  ParserTestPayload,
  ParserTestResponse,
  PriceMetric,
  ReparseRequestOptions,
  ReparseResponse,
  RssSyncSettingsResponse,
  RssSyncSettingsUpdatePayload,
  ServiceAccessMode,
  ServicesStatusResponse,
  SkuCompareResponse,
  SkuSummary,
  SkuTrendResponse,
  TraderItem,
  TradersQueryParams,
  TradersResponse,
  TrendDays,
  UserProfileResponse,
  UserSearchItem,
  VendorMeta,
  WatchlistImportMode,
  WatchlistImportResponse,
  WatchlistResponse,
} from "./types";

const ADMIN_TOKEN_KEY = "vps_radar_admin_token";
const DEFAULT_TIMEOUT_MS = 15_000;
const LONG_TIMEOUT_MS = 65_000;
const ADMIN_LONG_TIMEOUT_MS = 180_000;

// 模块级认证 Cookie 变更请求串行队列：跨组件卸载/重挂载严格串行执行 login/logout/setup/change-password，
// 防止迟到的 logout 响应头 Set-Cookie 乱序覆盖新登录的 Session Cookie
let authCookieRequestQueue: Promise<unknown> = Promise.resolve();

function enqueueAuthCookieRequest<T>(task: () => Promise<T>): Promise<T> {
  const run = authCookieRequestQueue.then(task, task);
  authCookieRequestQueue = run.then(
    () => undefined,
    () => undefined
  );
  return run;
}

export class ApiError extends Error {
  status: number;
  isTimeout: boolean;
  errorCode?: string;

  constructor(message: string, status: number, isTimeout = false, errorCode?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.isTimeout = isTimeout;
    this.errorCode = errorCode;
  }
}

export function isAbortError(err: unknown): boolean {
  if (!err || typeof err !== "object") return false;
  return (err as { name?: unknown }).name === "AbortError";
}

function createAbortError(): Error {
  if (typeof DOMException !== "undefined") {
    return new DOMException("请求已取消", "AbortError");
  }
  const err = new Error("请求已取消");
  err.name = "AbortError";
  return err;
}

export function getAdminToken(): string {
  try {
    return window.sessionStorage.getItem(ADMIN_TOKEN_KEY) || "";
  } catch {
    return "";
  }
}

export function setAdminToken(token: string): void {
  try {
    const trimmed = token.trim();
    if (trimmed) {
      window.sessionStorage.setItem(ADMIN_TOKEN_KEY, trimmed);
    } else {
      window.sessionStorage.removeItem(ADMIN_TOKEN_KEY);
    }
  } catch {
    // 隐私模式或禁用 sessionStorage 时静默忽略
  }
}

export function clearAdminToken(): void {
  try {
    window.sessionStorage.removeItem(ADMIN_TOKEN_KEY);
  } catch {
    // ignore
  }
}

export function generateOperationId(prefix: "sync" | "reparse"): string {
  try {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return `${prefix}_${crypto.randomUUID().replace(/-/g, "").slice(0, 24)}`;
    }
  } catch {
    // fallback below
  }
  const ts = Date.now().toString(36);
  const rand = Math.random().toString(36).slice(2, 12);
  return `${prefix}_${ts}_${rand}`.slice(0, 48);
}

function shouldAttachAdminToken(url: string): boolean {
  return url.startsWith("/api/");
}

function extractErrorDetail(rawText: string, status: number): string {
  const trimmed = rawText.trim();
  if (!trimmed) return `请求失败 (${status})`;
  try {
    const parsed = JSON.parse(trimmed) as {
      detail?: unknown;
      message?: unknown;
      error?: unknown;
    };
    if (parsed && typeof parsed === "object") {
      if (typeof parsed.detail === "string" && parsed.detail.trim()) {
        return parsed.detail.trim();
      }
      if (Array.isArray(parsed.detail) && parsed.detail.length > 0) {
        const msgs = parsed.detail
          .map((item) => {
            if (typeof item === "string") return item;
            if (item && typeof item === "object") {
              const rec = item as { loc?: unknown[]; msg?: unknown };
              const loc = Array.isArray(rec.loc)
                ? rec.loc.filter((x) => x !== "body").join(".")
                : "";
              const msg = typeof rec.msg === "string" ? rec.msg : "";
              return loc && msg ? `${loc}: ${msg}` : msg || loc;
            }
            return "";
          })
          .filter(Boolean);
        if (msgs.length > 0) return msgs.join("；");
      }
      if (typeof parsed.message === "string" && parsed.message.trim()) {
        return parsed.message.trim();
      }
      if (typeof parsed.error === "string" && parsed.error.trim()) {
        return parsed.error.trim();
      }
      return `请求失败 (${status})`;
    }
  } catch {
    // 非 JSON 错误响应
  }
  if (trimmed.startsWith("<")) {
    return `服务暂时不可用 (${status})`;
  }
  return trimmed.slice(0, 240);
}

function extractErrorCode(rawText: string): string | undefined {
  const trimmed = rawText.trim();
  if (!trimmed) return undefined;
  try {
    const parsed = JSON.parse(trimmed) as { error_code?: unknown };
    if (parsed && typeof parsed === "object" && typeof parsed.error_code === "string") {
      const code = parsed.error_code.trim();
      if (code) return code;
    }
  } catch {
    // 非 JSON 错误响应
  }
  return undefined;
}

interface RequestOptions extends RequestInit {
  timeoutMs?: number;
}

async function requestJson<T>(url: string, options?: RequestOptions): Promise<T> {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, signal: externalSignal, ...init } = options || {};

  if (externalSignal?.aborted) {
    throw createAbortError();
  }

  const headers = new Headers(init.headers || {});
  const method = (init.method || "GET").toUpperCase();
  if (
    method !== "GET" &&
    method !== "HEAD" &&
    method !== "OPTIONS" &&
    !headers.has("X-Requested-With")
  ) {
    headers.set("X-Requested-With", "XMLHttpRequest");
  }
  const hasBody = init.body !== undefined && init.body !== null;
  if (hasBody && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (shouldAttachAdminToken(url) && !headers.has("Authorization")) {
    const token = getAdminToken();
    if (token) {
      headers.set("Authorization", `Bearer ${token}`);
    }
  }

  const controller = new AbortController();
  let externalAborted = false;
  let timedOut = false;

  const onExternalAbort = () => {
    externalAborted = true;
    controller.abort();
  };

  if (externalSignal) {
    externalSignal.addEventListener("abort", onExternalAbort, { once: true });
  }

  const timer =
    timeoutMs > 0
      ? window.setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs)
      : null;

  try {
    const resp = await fetch(url, {
      ...init,
      credentials: init.credentials ?? "same-origin",
      headers,
      signal: controller.signal,
    });
    if (!resp.ok) {
      let text = "";
      try {
        text = await resp.text();
      } catch (readErr) {
        if (externalAborted || timedOut || isAbortError(readErr)) {
          throw readErr;
        }
        text = "";
      }
      throw new ApiError(
        extractErrorDetail(text, resp.status),
        resp.status,
        false,
        extractErrorCode(text)
      );
    }
    return (await resp.json()) as T;
  } catch (err) {
    if (err instanceof ApiError) {
      throw err;
    }
    if (externalAborted || (!timedOut && isAbortError(err))) {
      throw createAbortError();
    }
    if (timedOut) {
      throw new ApiError("请求超时，请检查网络连接或稍后重试", 408, true);
    }
    throw new ApiError("网络连接异常，无法连接服务端，请稍后重试", 0);
  } finally {
    if (timer !== null) {
      window.clearTimeout(timer);
    }
    if (externalSignal) {
      externalSignal.removeEventListener("abort", onExternalAbort);
    }
  }
}

export const TRADER_CREATOR_BATCH_MAX_COUNT = 50;
export const TRADER_CREATOR_QUERY_MAX_BYTES = 1800;

export interface BatchedTradersResult {
  items: TraderItem[];
  failedBatches: number;
  totalBatches: number;
  firstError: string | null;
}

/**
 * 将关注用户名列表按双重约束安全分批：
 * - 单批人数 <= maxCount（默认 50）
 * - 单批 URL 编码后的 query 总字节数 <= maxQueryBytes（默认 1800 字节）
 */
export function splitCreatorBatches(
  creators: string[],
  maxCount = TRADER_CREATOR_BATCH_MAX_COUNT,
  maxQueryBytes = TRADER_CREATOR_QUERY_MAX_BYTES,
  baseQueryBytes = 0
): string[][] {
  const unique: string[] = [];
  const seen = new Set<string>();
  for (const raw of creators) {
    const trimmed = raw.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    unique.push(trimmed);
  }
  const effectiveBudget = Math.max(128, maxQueryBytes - Math.max(0, baseQueryBytes));
  const batches: string[][] = [];
  let current: string[] = [];
  let currentBytes = 0;

  for (const name of unique) {
    const segment = new URLSearchParams([["creator", name]]).toString();
    const segmentBytes = segment.length + 1; // 含前置 '&'
    if (
      current.length > 0 &&
      (current.length >= maxCount || currentBytes + segmentBytes > effectiveBudget)
    ) {
      batches.push(current);
      current = [];
      currentBytes = 0;
    }
    current.push(name);
    currentBytes += segmentBytes;
  }
  if (current.length > 0) {
    batches.push(current);
  }
  return batches;
}

/**
 * 复用分批策略拉取指定用户名集合的人物评分：
 * - 任一批次失败时不丢弃其余成功批次的结果，返回 failedBatches/totalBatches 供调用方局部提示。
 */
export async function queryTradersByCreatorsBatched(
  params: Omit<TradersQueryParams, "creators" | "page" | "page_size"> & {
    creators: string[];
  },
  signal?: AbortSignal
): Promise<BatchedTradersResult> {
  const baseQs = new URLSearchParams({
    mode: params.mode,
    only_watched: String(Boolean(params.only_watched)),
  });
  if (params.q && params.q.trim()) baseQs.set("q", params.q.trim());
  if (params.risk_level && params.risk_level !== "all") baseQs.set("risk_level", params.risk_level);
  if (params.sort && params.sort !== "score_desc") baseQs.set("sort", params.sort);

  const batches = splitCreatorBatches(
    params.creators,
    TRADER_CREATOR_BATCH_MAX_COUNT,
    TRADER_CREATOR_QUERY_MAX_BYTES,
    baseQs.toString().length
  );
  if (batches.length === 0) {
    return { items: [], failedBatches: 0, totalBatches: 0, firstError: null };
  }

  // 限制分批查询并发度为 3，防止大关注列表瞬间发出过多并发请求触发限流
  const MAX_BATCH_CONCURRENCY = 3;
  const settled: PromiseSettledResult<TradersResponse>[] = new Array(batches.length);
  let nextIdx = 0;

  const runWorker = async () => {
    while (nextIdx < batches.length) {
      if (signal?.aborted) {
        return;
      }
      const curIdx = nextIdx;
      nextIdx += 1;
      try {
        const value = await api.queryTraders(
          {
            mode: params.mode,
            only_watched: params.only_watched,
            q: params.q,
            risk_level: params.risk_level,
            sort: params.sort,
            creators: batches[curIdx],
          },
          signal
        );
        settled[curIdx] = { status: "fulfilled", value };
      } catch (reason) {
        settled[curIdx] = { status: "rejected", reason };
        if (isAbortError(reason)) {
          return;
        }
      }
    }
  };

  const workerCount = Math.min(MAX_BATCH_CONCURRENCY, batches.length);
  await Promise.all(Array.from({ length: workerCount }, () => runWorker()));

  if (signal?.aborted) {
    throw createAbortError();
  }

  const merged: TraderItem[] = [];
  const seen = new Set<string>();
  let failedBatches = 0;
  let firstError: string | null = null;

  for (const res of settled) {
    if (res.status === "fulfilled") {
      for (const item of res.value.items || []) {
        if (!seen.has(item.creator)) {
          seen.add(item.creator);
          merged.push(item);
        }
      }
    } else {
      if (isAbortError(res.reason)) {
        throw res.reason;
      }
      failedBatches += 1;
      if (firstError === null) {
        firstError = res.reason instanceof Error ? res.reason.message : "加载关注用户评分失败";
      }
    }
  }

  return {
    items: merged,
    failedBatches,
    totalBatches: batches.length,
    firstError,
  };
}

export const api = {
  getOverview(mode: DataMode, signal?: AbortSignal): Promise<OverviewResponse> {
    return requestJson(`/api/overview?mode=${encodeURIComponent(mode)}`, { signal });
  },

  syncRss(options?: { opId?: string; signal?: AbortSignal }): Promise<{
    status: string;
    op_id?: string;
    fetched: number;
    added: number;
    parsed_trades: number;
    lease_lost?: boolean;
    error?: string;
  }> {
    const headers: Record<string, string> = {};
    if (options?.opId) {
      headers["X-Operation-Id"] = options.opId;
    }
    return requestJson("/api/sync", {
      method: "POST",
      headers,
      timeoutMs: ADMIN_LONG_TIMEOUT_MS,
      signal: options?.signal,
    });
  },

  loadDemo(signal?: AbortSignal): Promise<{
    status: string;
    fetched: number;
    added: number;
    parsed_trades: number;
    flip_pairs: number;
    alerts: number;
  }> {
    return requestJson("/api/demo/load", {
      method: "POST",
      timeoutMs: LONG_TIMEOUT_MS,
      signal,
    });
  },

  clearDemo(signal?: AbortSignal): Promise<{
    status: string;
    deleted_posts: number;
  }> {
    return requestJson("/api/demo", {
      method: "DELETE",
      timeoutMs: LONG_TIMEOUT_MS,
      signal,
    });
  },

  getVendors(signal?: AbortSignal): Promise<{ vendors: VendorMeta[] }> {
    return requestJson("/api/vendors", { signal });
  },

  getCalculatorMeta(signal?: AbortSignal): Promise<CalculatorMetaResponse> {
    return requestJson("/api/calculator/meta", { signal });
  },

  calendar(mode:DataMode, month:string, signal:AbortSignal): Promise<{days:Record<string,CalendarDay>}> {
    return requestJson("/api/skus/calendar?"+new URLSearchParams({mode,month}),{signal});
  },
  savedPosts(mode:DataMode, ids:string[], signal:AbortSignal): Promise<{items:SavedPost[]}> {
    return requestJson("/api/skus/saved-posts?mode="+mode,{method:"POST",body:JSON.stringify({ids}),signal});
  },
  assets(signal: AbortSignal): Promise<{items: OwnedAsset[]; channels:boolean; scheduler:boolean}> {
    return requestJson("/api/admin/assets", {signal});
  },
  saveAsset(asset: OwnedAsset): Promise<{id:string}> {
    return requestJson("/api/admin/assets", {method:"PUT", body:JSON.stringify(asset)});
  },
  removeAsset(id:string) {
    return requestJson("/api/admin/assets/" + encodeURIComponent(id), {method:"DELETE"});
  },

  getOffers(mode: DataMode, signal: AbortSignal, sku?: string, exclude?: string): Promise<{items: Deal[]; estimates: EstimateBand[]}> {
    const qs = new URLSearchParams({mode});
    if (sku) qs.set("sku", sku);
    if (exclude) qs.set("exclude", exclude);
    return requestJson("/api/skus/offers?" + qs, {signal});
  },

  getSkus(mode: DataMode, vendor?: string, signal?: AbortSignal): Promise<{ items: SkuSummary[] }> {
    const qs = new URLSearchParams({ mode });
    if (vendor && vendor !== "ALL") qs.set("vendor", vendor);
    return requestJson(`/api/skus?${qs.toString()}`, { signal });
  },

  watchActivity(mode: DataMode, skus: string[], signal: AbortSignal) {
    return requestJson<{items: Record<string, [string, string][]>}>(`/api/skus/activity?mode=${mode}`, {
      method: "POST", body: JSON.stringify({ skus }), signal,
    });
  },

  getSkusCompare(
    skuKeys: string[],
    mode: DataMode,
    metric: PriceMetric,
    days: TrendDays = 90,
    signal?: AbortSignal
  ): Promise<SkuCompareResponse> {
    const qs = new URLSearchParams({
      skus: skuKeys.join(","),
      mode,
      metric,
      days: String(days),
    });
    if (days === 7) qs.set("calendar_week", "true");
    return requestJson(`/api/skus/compare?${qs.toString()}`, { signal });
  },

  getSkuTrend(
    skuKey: string,
    mode: DataMode,
    metric: PriceMetric,
    days: TrendDays = 90,
    signal?: AbortSignal,
    recordDay?: string
  ): Promise<SkuTrendResponse> {
    const qs = new URLSearchParams({ mode, metric, days: String(days) });
    if (days === 7) qs.set("calendar_week", "true");
    if (recordDay) {
      qs.set("record_day", recordDay);
      qs.set("limit", "2000");
    }
    return requestJson(`/api/skus/${encodeURIComponent(skuKey)}/trend?${qs.toString()}`, { signal });
  },

  getTraders(
    mode: DataMode,
    onlyWatched: boolean,
    q = "",
    signal?: AbortSignal
  ): Promise<TradersResponse> {
    return api.queryTraders({ mode, only_watched: onlyWatched, q }, signal);
  },

  queryTraders(params: TradersQueryParams, signal?: AbortSignal): Promise<TradersResponse> {
    const qs = new URLSearchParams({
      mode: params.mode,
      only_watched: String(Boolean(params.only_watched)),
    });
    if (params.q && params.q.trim()) qs.set("q", params.q.trim());
    if (params.risk_level && params.risk_level !== "all") qs.set("risk_level", params.risk_level);
    if (params.sort && params.sort !== "score_desc") qs.set("sort", params.sort);
    if (params.creators && params.creators.length > 0) {
      for (const name of params.creators) {
        const trimmed = name.trim();
        if (trimmed) qs.append("creator", trimmed);
      }
    }
    if (params.page !== undefined) qs.set("page", String(params.page));
    if (params.page_size !== undefined) qs.set("page_size", String(params.page_size));
    return requestJson(`/api/traders?${qs.toString()}`, { signal });
  },

  getLatestDigest(
    period: DigestPeriodType,
    mode: DataMode,
    signal?: AbortSignal
  ): Promise<{ item: MarketDigestItem | null }> {
    const qs = new URLSearchParams({ period, mode });
    return requestJson(`/api/digests/latest?${qs.toString()}`, { signal });
  },

  getDigests(
    period: "all" | DigestPeriodType,
    mode: DataMode,
    limit = 10,
    signal?: AbortSignal
  ): Promise<{ items: MarketDigestItem[] }> {
    const qs = new URLSearchParams({ period, mode, limit: String(limit) });
    return requestJson(`/api/digests?${qs.toString()}`, { signal });
  },

  searchUsers(
    mode: DataMode,
    q: string,
    signal?: AbortSignal
  ): Promise<{ items: UserSearchItem[] }> {
    const qs = new URLSearchParams({ mode, q });
    return requestJson(`/api/users/search?${qs.toString()}`, { signal });
  },

  getUserProfile(
    creator: string,
    mode: DataMode,
    signal?: AbortSignal
  ): Promise<UserProfileResponse> {
    return requestJson(
      `/api/users/${encodeURIComponent(creator)}?mode=${encodeURIComponent(mode)}`,
      { signal }
    );
  },

  matchingAlerts(mode: DataMode, skus: string[], users: string[], offset: number, signal: AbortSignal) {
    return requestJson<{items: AlertItem[]; total: number}>(`/api/alerts/matching?mode=${mode}&offset=${offset}`, {
      method: "POST", body: JSON.stringify({ skus, users }), signal,
    });
  },

  getAlerts(
    mode: DataMode,
    filters: { alert_type?: string; severity?: string; is_read?: string; offset?: number; limit?: number },
    signal?: AbortSignal
  ): Promise<{ items: AlertItem[]; unread_count: number; total?: number }> {
    const qs = new URLSearchParams({ mode });
    if (filters.alert_type && filters.alert_type !== "all") qs.set("alert_type", filters.alert_type);
    if (filters.severity && filters.severity !== "all") qs.set("severity", filters.severity);
    if (filters.is_read && filters.is_read !== "all") qs.set("is_read", filters.is_read);
    if (filters.offset) qs.set("offset", String(filters.offset));
    if (filters.limit) qs.set("limit", String(filters.limit));
    return requestJson(`/api/alerts?${qs.toString()}`, { signal });
  },

  markAlertRead(alertId: number, isRead = true): Promise<{ status: string }> {
    return requestJson(`/api/alerts/${alertId}/read`, {
      method: "POST",
      body: JSON.stringify({ is_read: isRead }),
    });
  },

  markAllAlertsRead(mode: DataMode): Promise<{ status: string; updated: number }> {
    return requestJson(`/api/alerts/read-all?mode=${encodeURIComponent(mode)}`, {
      method: "POST",
    });
  },

  getWatchlist(
    options?: { minRevision?: number; signal?: AbortSignal } | AbortSignal
  ): Promise<WatchlistResponse> {
    const isSignal = options instanceof AbortSignal;
    const signal = isSignal ? options : options?.signal;
    const minRevision = isSignal ? undefined : options?.minRevision;
    const qs = new URLSearchParams();
    if (typeof minRevision === "number" && Number.isFinite(minRevision) && minRevision > 0) {
      qs.set("min_revision", String(Math.floor(minRevision)));
    }
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return requestJson(`/api/watchlist${suffix}`, { signal });
  },

  importWatchlist(payload: {
    mode: WatchlistImportMode;
    skus?: string[];
    users?: string[];
  }): Promise<WatchlistImportResponse> {
    return requestJson("/api/watchlist/import", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  addWatch(targetType: "user" | "sku", targetValue: string, note = ""): Promise<{ status: string }> {
    return requestJson("/api/watchlist", {
      method: "POST",
      body: JSON.stringify({ target_type: targetType, target_value: targetValue, note }),
    });
  },

  removeWatch(targetType: "user" | "sku", targetValue: string): Promise<{ status: string }> {
    const qs = new URLSearchParams({
      target_type: targetType,
      target_value: targetValue,
    });
    return requestJson(`/api/watchlist?${qs.toString()}`, { method: "DELETE" });
  },

  // ==================== 管理后台 API ====================

  getAdminAuthStatus(signal?: AbortSignal): Promise<AdminAuthStatus> {
    return requestJson("/api/admin/auth/status", { signal });
  },

  verifyAdminToken(token?: string): Promise<{ authenticated: boolean }> {
    const headers: Record<string, string> = {};
    if (token !== undefined && token.trim()) {
      headers.Authorization = `Bearer ${token.trim()}`;
    }
    return requestJson("/api/admin/auth/verify", {
      method: "POST",
      headers,
    });
  },

  loginAdmin(username: string, password: string): Promise<AdminAuthStatus> {
    return enqueueAuthCookieRequest(() =>
      requestJson<AdminAuthStatus>("/api/admin/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      })
    );
  },

  logoutAdmin(): Promise<{ authenticated: boolean }> {
    return enqueueAuthCookieRequest(() =>
      requestJson<{ authenticated: boolean }>("/api/admin/auth/logout", {
        method: "POST",
      })
    );
  },

  setupAdminAccount(username: string, password: string): Promise<AdminAuthStatus> {
    return enqueueAuthCookieRequest(() =>
      requestJson<AdminAuthStatus>("/api/admin/auth/setup", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      })
    );
  },

  changeAdminPassword(payload: AdminChangePasswordPayload): Promise<AdminChangePasswordResponse> {
    return enqueueAuthCookieRequest(() =>
      requestJson<AdminChangePasswordResponse>("/api/admin/auth/change-password", {
        method: "POST",
        body: JSON.stringify(payload),
      })
    );
  },

  getAISettings(signal?: AbortSignal): Promise<AISettingsResponse> {
    return requestJson("/api/admin/settings/ai", { signal });
  },

  updateAISettings(payload: AISettingsUpdatePayload): Promise<AISettingsResponse> {
    return requestJson("/api/admin/settings/ai", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  testAISettings(payload: AITestPayload): Promise<AITestResponse> {
    return requestJson("/api/admin/settings/ai/test", {
      method: "POST",
      body: JSON.stringify(payload),
      timeoutMs: LONG_TIMEOUT_MS,
    });
  },

  getAdminAIUsage(days = 7, signal?: AbortSignal): Promise<AIUsageResponse> {
    const qs = new URLSearchParams({ days: String(days) });
    return requestJson(`/api/admin/ai/usage?${qs.toString()}`, { signal });
  },

  getAdminParserQuality(
    params: {
      days?: number;
      isDemo?: number;
      issue?: ReviewIssue;
      offset?: number;
      limit?: number;
    } = {},
    signal?: AbortSignal
  ): Promise<ParserQualityResponse> {
    const qs = new URLSearchParams();
    if (params.days !== undefined) qs.set("days", String(params.days));
    if (params.isDemo !== undefined) qs.set("is_demo", String(params.isDemo));
    if (params.issue) qs.set("issue", params.issue);
    if (params.offset) qs.set("offset", String(params.offset));
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    return requestJson(`/api/admin/parser/quality?${qs.toString()}`, { signal });
  },

  testAdminParser(payload: ParserTestPayload): Promise<ParserTestResponse> {
    return requestJson("/api/admin/parser/test", {
      method: "POST",
      body: JSON.stringify(payload),
      timeoutMs: LONG_TIMEOUT_MS,
    });
  },

  getAdminVendors(signal?: AbortSignal): Promise<{ vendors: AdminVendorConfig[] }> {
    return requestJson("/api/admin/vendors", { signal });
  },

  createAdminVendor(
    payload: AdminVendorCreatePayload
  ): Promise<{ status: string; vendor: AdminVendorConfig }> {
    return requestJson("/api/admin/vendors", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  updateAdminVendor(
    vendorId: string,
    payload: AdminVendorUpdatePayload
  ): Promise<{ status: string; vendor: AdminVendorConfig }> {
    return requestJson(`/api/admin/vendors/${encodeURIComponent(vendorId)}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  deleteAdminVendor(vendorId: string): Promise<{ status: string; deleted: string }> {
    return requestJson(`/api/admin/vendors/${encodeURIComponent(vendorId)}`, {
      method: "DELETE",
    });
  },

  resetAdminVendors(
    mode: "merge" | "replace"
  ): Promise<{ status: string; mode: string; affected: number; vendors: AdminVendorConfig[] }> {
    return requestJson("/api/admin/vendors/reset-defaults", {
      method: "POST",
      body: JSON.stringify({ mode }),
      timeoutMs: LONG_TIMEOUT_MS,
    });
  },

  getAdminOpsStatus(options?: {
    syncOpId?: string | null;
    reparseOpId?: string | null;
    signal?: AbortSignal;
  }): Promise<AdminOpsStatusResponse> {
    const qs = new URLSearchParams();
    if (options?.syncOpId) qs.set("sync_op_id", options.syncOpId);
    if (options?.reparseOpId) qs.set("reparse_op_id", options.reparseOpId);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return requestJson(`/api/admin/ops/status${suffix}`, { signal: options?.signal });
  },

  reparsePosts(
    allowLlm = false,
    isDemo = 0,
    opId?: string,
    options?: ReparseRequestOptions
  ): Promise<ReparseResponse> {
    const headers: Record<string, string> = {};
    if (opId) {
      headers["X-Operation-Id"] = opId;
    }
    const body: Record<string, unknown> = {
      allow_llm: allowLlm,
      is_demo: isDemo,
    };
    if (options?.scope) body.scope = options.scope;
    if (options?.days !== undefined) body.days = options.days;
    if (options?.vendor) body.vendor = options.vendor;
    if (options?.limit !== undefined) body.limit = options.limit;
    return requestJson("/api/admin/reparse", {
      method: "POST",
      headers,
      body: JSON.stringify(body),
      timeoutMs: ADMIN_LONG_TIMEOUT_MS,
    });
  },

  setPriceTarget(sku_key: string, ceiling: number): Promise<{ok: boolean}> {
    return requestJson("/api/admin/settings/notify/target", {
      method: "PUT", body: JSON.stringify({sku_key, ceiling}),
    });
  },

  getAdminNotifySettings(signal?: AbortSignal): Promise<NotifySettingsResponse> {
    return requestJson("/api/admin/settings/notify", { signal });
  },

  saveAdminNotifySettings(payload: NotifySettingsUpdatePayload): Promise<NotifySettingsResponse> {
    return requestJson("/api/admin/settings/notify", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  testAdminNotifyChannel(payload: NotifyTestPayload): Promise<NotifyTestResponse> {
    return requestJson("/api/admin/settings/notify/test", {
      method: "POST",
      body: JSON.stringify(payload),
      timeoutMs: LONG_TIMEOUT_MS,
    });
  },

  getAdminNotifyLogs(limit = 50, signal?: AbortSignal): Promise<{ items: NotifyLogItem[] }> {
    const qs = new URLSearchParams({ limit: String(limit) });
    return requestJson(`/api/admin/notify/logs?${qs.toString()}`, { signal });
  },

  getAdminFxSettings(signal?: AbortSignal): Promise<AdminFxSettingsResponse> {
    return requestJson("/api/admin/settings/fx", { signal });
  },

  saveAdminFxSettings(rates: Record<string, number>): Promise<AdminFxSettingsResponse> {
    return requestJson("/api/admin/settings/fx", {
      method: "PUT",
      body: JSON.stringify({ rates }),
    });
  },

  resetAdminFxSettings(): Promise<AdminFxSettingsResponse> {
    return requestJson("/api/admin/settings/fx/reset", {
      method: "POST",
    });
  },

  getAdminNonVpsKeywords(signal?: AbortSignal): Promise<AdminNonVpsKeywordsResponse> {
    return requestJson("/api/admin/settings/non-vps-keywords", { signal });
  },

  saveAdminNonVpsKeywords(keywords: string[]): Promise<AdminNonVpsKeywordsResponse> {
    return requestJson("/api/admin/settings/non-vps-keywords", {
      method: "PUT",
      body: JSON.stringify({ keywords }),
    });
  },

  resetAdminNonVpsKeywords(): Promise<AdminNonVpsKeywordsResponse> {
    return requestJson("/api/admin/settings/non-vps-keywords/reset", {
      method: "POST",
    });
  },

  getAdminDigestSettings(signal?: AbortSignal): Promise<DigestSettingsResponse> {
    return requestJson("/api/admin/settings/digest", { signal });
  },

  saveAdminDigestSettings(payload: DigestSettingsUpdatePayload): Promise<DigestSettingsResponse> {
    return requestJson("/api/admin/settings/digest", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  generateAdminDigest(payload: {
    period_type: DigestPeriodType;
    mode?: "real" | "demo";
    is_demo?: number;
    use_ai?: boolean;
    anchor?: "auto" | "latest_data";
  }): Promise<{ item: MarketDigestItem }> {
    return requestJson("/api/admin/digests/generate", {
      method: "POST",
      body: JSON.stringify(payload),
      timeoutMs: LONG_TIMEOUT_MS,
    });
  },

  pushAdminDigest(digestId: number): Promise<DigestPushResponse> {
    return requestJson(`/api/admin/digests/${digestId}/push`, {
      method: "POST",
      timeoutMs: LONG_TIMEOUT_MS,
    });
  },

  getAdminRssSyncSettings(signal?: AbortSignal): Promise<RssSyncSettingsResponse> {
    return requestJson("/api/admin/settings/rss-sync", { signal });
  },

  updateAdminRssSyncSettings(
    payload: RssSyncSettingsUpdatePayload
  ): Promise<RssSyncSettingsResponse> {
    return requestJson("/api/admin/settings/rss-sync", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  toggleAdminRssSyncEnabled(enabled: boolean): Promise<RssSyncSettingsResponse> {
    return requestJson("/api/admin/settings/rss-sync/enabled", {
      method: "PATCH",
      body: JSON.stringify({ enabled }),
    });
  },

  resetAdminRssSyncSettings(): Promise<RssSyncSettingsResponse> {
    return requestJson("/api/admin/settings/rss-sync", {
      method: "DELETE",
    });
  },

  getAdminRuntimeSettings(signal?: AbortSignal): Promise<AdminRuntimeSettingsResponse> {
    return requestJson("/api/admin/settings/runtime", { signal });
  },

  updateAdminRuntimeSettings(
    payload: AdminRuntimeSettingsUpdatePayload
  ): Promise<AdminRuntimeSettingsResponse> {
    return requestJson("/api/admin/settings/runtime", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  resetAdminRuntimeSettings(): Promise<AdminRuntimeSettingsResponse> {
    return requestJson("/api/admin/settings/runtime", {
      method: "DELETE",
    });
  },

  getServicesStatus(
    options?: { minRevision?: number; signal?: AbortSignal } | AbortSignal
  ): Promise<ServicesStatusResponse> {
    const isSignal = options instanceof AbortSignal;
    const signal = isSignal ? options : options?.signal;
    const minRevision = isSignal ? undefined : options?.minRevision;
    const qs = new URLSearchParams();
    if (typeof minRevision === "number" && Number.isFinite(minRevision) && minRevision > 0) {
      qs.set("min_revision", String(Math.floor(minRevision)));
    }
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return requestJson(`/api/services/status${suffix}`, { signal });
  },

  getAdminServices(signal?: AbortSignal): Promise<AdminServicesResponse> {
    return requestJson("/api/admin/settings/services", { signal });
  },

  saveAdminServices(payload: AdminServiceBulkUpdatePayload): Promise<AdminServicesResponse> {
    return requestJson("/api/admin/settings/services", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  toggleAdminServiceModule(moduleId: string, enabled: boolean): Promise<AdminServicesResponse> {
    return requestJson(`/api/admin/settings/services/modules/${encodeURIComponent(moduleId)}`, {
      method: "PATCH",
      body: JSON.stringify({ enabled }),
    });
  },

  updateAdminServiceRoute(payload: {
    method: string;
    path: string;
    access_mode: ServiceAccessMode | null;
  }): Promise<AdminServicesResponse> {
    return requestJson("/api/admin/settings/services/routes", {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
  },

  resetAdminServices(): Promise<AdminServicesResponse> {
    return requestJson("/api/admin/settings/services/reset", {
      method: "POST",
    });
  },

  getAdminManualTradeRecords(
    options: {
      mode?: DataMode;
      limit?: number;
      offset?: number;
      category?: ManualRecordCategoryFilter;
      q?: string;
      signal?: AbortSignal;
    } = {}
  ): Promise<AdminManualTradeRecordsResponse> {
    const {
      mode = "all",
      limit = 50,
      offset = 0,
      category = "all",
      q,
      signal,
    } = options;
    const qs = new URLSearchParams({
      mode,
      limit: String(limit),
      offset: String(Math.max(0, Math.floor(offset))),
      category,
    });
    const cleanedQ = (q || "").trim();
    if (cleanedQ) {
      qs.set("q", cleanedQ);
    }
    return requestJson(`/api/admin/trade-records/manual?${qs.toString()}`, { signal });
  },

  updateAdminTradeRecord(
    postId: string,
    payload: AdminTradeRecordUpdatePayload
  ): Promise<AdminTradeRecordUpdateResponse> {
    return requestJson("/api/admin/trade-records/override", {
      method: "PATCH",
      body: JSON.stringify({ post_id: postId, ...payload }),
    });
  },

  resetAdminTradeRecord(postId: string): Promise<AdminTradeRecordResetResponse> {
    return requestJson("/api/admin/trade-records/reset", {
      method: "POST",
      body: JSON.stringify({ post_id: postId }),
    });
  },
};

export function formatCny(val: number | null | undefined, showSign = false): string {
  if (val == null || !Number.isFinite(val)) return "—";
  // 先按绝对值取到角，再统一把符号放在币种之前，避免出现 -¥0。
  const rounded = Math.round(Math.abs(val) * 10) / 10;
  const sign = !rounded ? "" : val < 0 ? "-" : showSign ? "+" : "";
  return `${sign}¥${rounded}`;
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function formatShortDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function priceModeLabel(mode: string | null | undefined): string {
  switch (mode) {
    case "premium":
      return "纯溢价";
    case "residual_plus":
      return "残值+溢价";
    case "total":
      return "一口总价";
    default:
      return "未知";
  }
}

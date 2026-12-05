import type {
  AdminAuthStatus,
  AdminOpsStatusResponse,
  AdminVendorConfig,
  AdminVendorCreatePayload,
  AdminVendorUpdatePayload,
  AISettingsResponse,
  AISettingsUpdatePayload,
  AITestPayload,
  AITestResponse,
  AlertItem,
  DataMode,
  OverviewResponse,
  PriceMetric,
  ReparseResponse,
  SkuSummary,
  SkuTrendResponse,
  TraderItem,
  UserProfileResponse,
  UserSearchItem,
  VendorMeta,
} from "./types";

const ADMIN_TOKEN_KEY = "vps_radar_admin_token";
const DEFAULT_TIMEOUT_MS = 15_000;
const LONG_TIMEOUT_MS = 65_000;
const ADMIN_LONG_TIMEOUT_MS = 180_000;

export class ApiError extends Error {
  status: number;
  isTimeout: boolean;

  constructor(message: string, status: number, isTimeout = false) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.isTimeout = isTimeout;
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
  return (
    url.startsWith("/api/admin/") ||
    url.startsWith("/api/sync") ||
    url.startsWith("/api/seed") ||
    url.startsWith("/api/demo")
  );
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

interface RequestOptions extends RequestInit {
  timeoutMs?: number;
}

async function requestJson<T>(url: string, options?: RequestOptions): Promise<T> {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, signal: externalSignal, ...init } = options || {};

  if (externalSignal?.aborted) {
    throw createAbortError();
  }

  const headers = new Headers(init.headers || {});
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
      throw new ApiError(extractErrorDetail(text, resp.status), resp.status);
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

  getSkus(mode: DataMode, vendor?: string, signal?: AbortSignal): Promise<{ items: SkuSummary[] }> {
    const qs = new URLSearchParams({ mode });
    if (vendor && vendor !== "ALL") qs.set("vendor", vendor);
    return requestJson(`/api/skus?${qs.toString()}`, { signal });
  },

  getSkuTrend(
    skuKey: string,
    mode: DataMode,
    metric: PriceMetric,
    signal?: AbortSignal
  ): Promise<SkuTrendResponse> {
    const qs = new URLSearchParams({ mode, metric });
    return requestJson(`/api/skus/${encodeURIComponent(skuKey)}/trend?${qs.toString()}`, { signal });
  },

  getTraders(
    mode: DataMode,
    onlyWatched: boolean,
    q = "",
    signal?: AbortSignal
  ): Promise<{ items: TraderItem[] }> {
    const qs = new URLSearchParams({
      mode,
      only_watched: String(onlyWatched),
    });
    if (q.trim()) qs.set("q", q.trim());
    return requestJson(`/api/traders?${qs.toString()}`, { signal });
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

  getAlerts(
    mode: DataMode,
    filters: { alert_type?: string; severity?: string; is_read?: string },
    signal?: AbortSignal
  ): Promise<{ items: AlertItem[]; unread_count: number }> {
    const qs = new URLSearchParams({ mode });
    if (filters.alert_type && filters.alert_type !== "all") qs.set("alert_type", filters.alert_type);
    if (filters.severity && filters.severity !== "all") qs.set("severity", filters.severity);
    if (filters.is_read && filters.is_read !== "all") qs.set("is_read", filters.is_read);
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

  reparsePosts(allowLlm = false, isDemo = 0, opId?: string): Promise<ReparseResponse> {
    const headers: Record<string, string> = {};
    if (opId) {
      headers["X-Operation-Id"] = opId;
    }
    return requestJson("/api/admin/reparse", {
      method: "POST",
      headers,
      body: JSON.stringify({ allow_llm: allowLlm, is_demo: isDemo }),
      timeoutMs: ADMIN_LONG_TIMEOUT_MS,
    });
  },
};

export function formatCny(val: number | null | undefined, showSign = false): string {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  const rounded = Math.round(val * 10) / 10;
  const sign = showSign && rounded > 0 ? "+" : "";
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

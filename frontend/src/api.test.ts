import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, api, formatCny, clearAdminToken, getAdminToken, setAdminToken } from "./api";

class MemoryStorage implements Storage {
  private map = new Map<string, string>();
  get length(): number {
    return this.map.size;
  }
  clear(): void {
    this.map.clear();
  }
  getItem(key: string): string | null {
    return this.map.has(key) ? this.map.get(key)! : null;
  }
  key(index: number): string | null {
    return Array.from(this.map.keys())[index] ?? null;
  }
  removeItem(key: string): void {
    this.map.delete(key);
  }
  setItem(key: string, value: string): void {
    this.map.set(key, String(value));
  }
}

describe("api auth requests, credentials and CSRF headers", () => {
  const origWindow = globalThis.window;
  const origFetch = globalThis.fetch;
  let sessionStorageMock: MemoryStorage;
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    sessionStorageMock = new MemoryStorage();
    Object.defineProperty(globalThis, "window", {
      value: {
        sessionStorage: sessionStorageMock,
        setTimeout: globalThis.setTimeout.bind(globalThis),
        clearTimeout: globalThis.clearTimeout.bind(globalThis),
      },
      configurable: true,
      writable: true,
    });

    fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ authenticated: true }),
      text: async () => JSON.stringify({ authenticated: true }),
    }));
    Object.defineProperty(globalThis, "fetch", {
      value: fetchMock,
      configurable: true,
      writable: true,
    });
  });

  it("周榜单机与对比使用相同自然周窗口，日线回查固定日期", async () => {
    await api.getSkuTrend("a", "demo", "net_premium", 7, undefined, "2026-12-08");
    await api.getSkusCompare(["a", "b"], "demo", "net_premium", 7);
    await api.getSkuTrend("a", "demo", "net_premium", 90);
    const urls = fetchMock.mock.calls.map(([url]) => new URL(url, "https://example.org").searchParams);
    expect(urls.map(q => q.get("calendar_week"))).toEqual(["true", "true", null]);
    expect(urls[0].get("record_day")).toBe("2026-12-08");
  });

  it("关注名单放在请求体中，翻页保留数据模式", async () => {
    await api.matchingAlerts("real", ["a"], ["张三"], 10, new AbortController().signal);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/alerts/matching?mode=real&offset=10");
    expect(JSON.parse(init.body)).toEqual({ skus: ["a"], users: ["张三"] });
  });

  afterEach(() => {
    clearAdminToken();
    if (origWindow === undefined) {
      Reflect.deleteProperty(globalThis, "window");
    } else {
      Object.defineProperty(globalThis, "window", {
        value: origWindow,
        configurable: true,
        writable: true,
      });
    }
    if (origFetch === undefined) {
      Reflect.deleteProperty(globalThis, "fetch");
    } else {
      Object.defineProperty(globalThis, "fetch", {
        value: origFetch,
        configurable: true,
        writable: true,
      });
    }
  });

  it("sends credentials=same-origin on all requests and X-Requested-With on non-GET requests", async () => {
    await api.getAdminAuthStatus();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [getUrl, getInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(getUrl).toBe("/api/admin/auth/status");
    expect(getInit.credentials).toBe("same-origin");
    expect((getInit.headers as Headers).get("X-Requested-With")).toBeNull();

    await api.loginAdmin("admin", "StrongPass#2026");
    const [loginUrl, loginInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(loginUrl).toBe("/api/admin/auth/login");
    expect(loginInit.method).toBe("POST");
    expect(loginInit.credentials).toBe("same-origin");
    expect((loginInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
    expect((loginInit.headers as Headers).get("Content-Type")).toBe("application/json");
    expect(loginInit.body).toBe(JSON.stringify({ username: "admin", password: "StrongPass#2026" }));

    await api.logoutAdmin();
    const [logoutUrl, logoutInit] = fetchMock.mock.calls[2] as [string, RequestInit];
    expect(logoutUrl).toBe("/api/admin/auth/logout");
    expect(logoutInit.method).toBe("POST");
    expect(logoutInit.credentials).toBe("same-origin");
    expect((logoutInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");

    await api.setupAdminAccount("admin", "StrongPass#2026");
    const [setupUrl, setupInit] = fetchMock.mock.calls[3] as [string, RequestInit];
    expect(setupUrl).toBe("/api/admin/auth/setup");
    expect(setupInit.method).toBe("POST");
    expect((setupInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");

    await api.changeAdminPassword({
      current_password: "OldPassword#1",
      new_password: "NewPassword#2",
      new_username: "new_admin",
    });
    const [chgUrl, chgInit] = fetchMock.mock.calls[4] as [string, RequestInit];
    expect(chgUrl).toBe("/api/admin/auth/change-password");
    expect(chgInit.method).toBe("POST");
    expect(chgInit.credentials).toBe("same-origin");
    expect((chgInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
    expect(chgInit.body).toBe(
      JSON.stringify({
        current_password: "OldPassword#1",
        new_password: "NewPassword#2",
        new_username: "new_admin",
      })
    );
  });

  it("attaches Bearer token when stored in sessionStorage for protected admin endpoints", async () => {
    setAdminToken("my-ops-token");
    await api.clearDemo();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/demo");
    expect(init.method).toBe("DELETE");
    expect((init.headers as Headers).get("Authorization")).toBe("Bearer my-ops-token");
    expect((init.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
  });

  it("serializes cookie-mutating auth requests so late logout cannot race with newer login", async () => {
    const callOrder: string[] = [];
    let resolveLogout!: () => void;
    let rejectSecondLogout!: (err: Error) => void;

    fetchMock.mockImplementation((url: string) => {
      callOrder.push(url);
      if (url === "/api/admin/auth/logout" && callOrder.length === 1) {
        return new Promise((resolve) => {
          resolveLogout = () =>
            resolve({
              ok: true,
              status: 200,
              json: async () => ({ authenticated: false }),
              text: async () => JSON.stringify({ authenticated: false }),
            });
        });
      }
      if (url === "/api/admin/auth/logout") {
        return new Promise((_resolve, reject) => {
          rejectSecondLogout = reject;
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({ authenticated: true, auth_method: "session" }),
        text: async () => JSON.stringify({ authenticated: true, auth_method: "session" }),
      });
    });

    // 1. 发起延迟返回的 logoutAdmin，紧接着新实例发起 loginAdmin
    const pLogout = api.logoutAdmin();
    const pLogin = api.loginAdmin("admin", "StrongPass#2026");

    // 刷新微任务队列，确认 loginAdmin 严格等待 logoutAdmin 完成后才发出 fetch
    await Promise.resolve();
    await Promise.resolve();
    expect(callOrder).toEqual(["/api/admin/auth/logout"]);

    // logoutAdmin 返回后，loginAdmin 才发出并成功完成
    resolveLogout();
    await pLogout;
    const loginRes = await pLogin;
    expect(loginRes.authenticated).toBe(true);
    expect(callOrder).toEqual(["/api/admin/auth/logout", "/api/admin/auth/login"]);

    // 2. 前序认证请求失败后队列自动恢复，不阻塞后续 loginAdmin
    const pFailLogout = api.logoutAdmin();
    const pNextLogin = api.loginAdmin("admin", "StrongPass#2026");
    await Promise.resolve();
    await Promise.resolve();
    expect(callOrder).toEqual([
      "/api/admin/auth/logout",
      "/api/admin/auth/login",
      "/api/admin/auth/logout",
    ]);
    rejectSecondLogout(new Error("network down"));
    await expect(pFailLogout).rejects.toThrow();
    const nextRes = await pNextLogin;
    expect(nextRes.authenticated).toBe(true);
    expect(callOrder).toEqual([
      "/api/admin/auth/logout",
      "/api/admin/auth/login",
      "/api/admin/auth/logout",
      "/api/admin/auth/login",
    ]);
  });

  it("does not mutate sessionStorage token inside loginAdmin or setupAdminAccount directly", async () => {
    setAdminToken("managed-by-component");
    await api.loginAdmin("admin", "StrongPass#2026");
    expect(getAdminToken()).toBe("managed-by-component");

    await api.setupAdminAccount("admin", "StrongPass#2026");
    expect(getAdminToken()).toBe("managed-by-component");
  });

  it("calls GET/PUT/DELETE /api/admin/settings/rss-sync with expected headers and payload", async () => {
    setAdminToken("rss-ops-token");

    await api.getAdminRssSyncSettings();
    const [getUrl, getInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(getUrl).toBe("/api/admin/settings/rss-sync");
    expect(getInit.method).toBeUndefined();
    expect(getInit.credentials).toBe("same-origin");
    expect((getInit.headers as Headers).get("Authorization")).toBe("Bearer rss-ops-token");
    expect((getInit.headers as Headers).get("X-Requested-With")).toBeNull();

    await api.updateAdminRssSyncSettings({ enabled: false, interval_seconds: 300 });
    const [putUrl, putInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(putUrl).toBe("/api/admin/settings/rss-sync");
    expect(putInit.method).toBe("PUT");
    expect(putInit.credentials).toBe("same-origin");
    expect((putInit.headers as Headers).get("Authorization")).toBe("Bearer rss-ops-token");
    expect((putInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
    expect((putInit.headers as Headers).get("Content-Type")).toBe("application/json");
    expect(putInit.body).toBe(JSON.stringify({ enabled: false, interval_seconds: 300 }));

    await api.resetAdminRssSyncSettings();
    const [delUrl, delInit] = fetchMock.mock.calls[2] as [string, RequestInit];
    expect(delUrl).toBe("/api/admin/settings/rss-sync");
    expect(delInit.method).toBe("DELETE");
    expect(delInit.credentials).toBe("same-origin");
    expect((delInit.headers as Headers).get("Authorization")).toBe("Bearer rss-ops-token");
    expect((delInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");

    await api.toggleAdminRssSyncEnabled(false);
    const [patchUrl, patchInit] = fetchMock.mock.calls[3] as [string, RequestInit];
    expect(patchUrl).toBe("/api/admin/settings/rss-sync/enabled");
    expect(patchInit.method).toBe("PATCH");
    expect(patchInit.credentials).toBe("same-origin");
    expect((patchInit.headers as Headers).get("Authorization")).toBe("Bearer rss-ops-token");
    expect((patchInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
    expect((patchInit.headers as Headers).get("Content-Type")).toBe("application/json");
    expect(patchInit.body).toBe(JSON.stringify({ enabled: false }));
  });

  it("calls GET/PUT/DELETE /api/admin/settings/runtime with expected headers and payload", async () => {
    setAdminToken("runtime-ops-token");

    await api.getAdminRuntimeSettings();
    const [getUrl, getInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(getUrl).toBe("/api/admin/settings/runtime");
    expect(getInit.method).toBeUndefined();
    expect(getInit.credentials).toBe("same-origin");
    expect((getInit.headers as Headers).get("Authorization")).toBe("Bearer runtime-ops-token");
    expect((getInit.headers as Headers).get("X-Requested-With")).toBeNull();

    const payload = {
      median_window_days: 45,
      rss_url: "https://rss.example.com/feed.xml",
      display_timezone: "UTC",
      session_ttl_hours: 72,
    };
    await api.updateAdminRuntimeSettings(payload);
    const [putUrl, putInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(putUrl).toBe("/api/admin/settings/runtime");
    expect(putInit.method).toBe("PUT");
    expect(putInit.credentials).toBe("same-origin");
    expect((putInit.headers as Headers).get("Authorization")).toBe("Bearer runtime-ops-token");
    expect((putInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
    expect((putInit.headers as Headers).get("Content-Type")).toBe("application/json");
    expect(putInit.body).toBe(JSON.stringify(payload));

    await api.resetAdminRuntimeSettings();
    const [delUrl, delInit] = fetchMock.mock.calls[2] as [string, RequestInit];
    expect(delUrl).toBe("/api/admin/settings/runtime");
    expect(delInit.method).toBe("DELETE");
    expect(delInit.credentials).toBe("same-origin");
    expect((delInit.headers as Headers).get("Authorization")).toBe("Bearer runtime-ops-token");
    expect((delInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
  });

  it("parses structured error_code on ApiError to distinguish config_corrupted from storage_unavailable", async () => {
    fetchMock.mockResolvedValueOnce({
      ok: false,
      status: 503,
      text: async () =>
        JSON.stringify({
          detail: "数据库中 RSS 定时采集配置内容已损坏",
          error_code: "config_corrupted",
        }),
    });
    try {
      await api.getAdminRssSyncSettings();
      expect.unreachable("should have thrown ApiError");
    } catch (err) {
      expect(err).toBeInstanceOf(ApiError);
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(503);
      expect(apiErr.errorCode).toBe("config_corrupted");
      expect(apiErr.message).toContain("已损坏");
    }

    fetchMock.mockResolvedValueOnce({
      ok: false,
      status: 503,
      text: async () =>
        JSON.stringify({
          detail: "数据库暂不可用",
          error_code: "storage_unavailable",
        }),
    });
    try {
      await api.getAdminRuntimeSettings();
      expect.unreachable("should have thrown ApiError");
    } catch (err) {
      expect(err).toBeInstanceOf(ApiError);
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(503);
      expect(apiErr.errorCode).toBe("storage_unavailable");
    }

    fetchMock.mockResolvedValueOnce({
      ok: false,
      status: 503,
      text: async () => "<html>Bad Gateway</html>",
    });
    try {
      await api.getAdminRssSyncSettings();
      expect.unreachable("should have thrown ApiError");
    } catch (err) {
      expect(err).toBeInstanceOf(ApiError);
      const apiErr = err as ApiError;
      expect(apiErr.status).toBe(503);
      expect(apiErr.errorCode).toBeUndefined();
    }
  });

  it("calls service access control endpoints with expected headers and payload", async () => {
    setAdminToken("svc-ops-token");

    await api.getServicesStatus();
    const [stUrl, stInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(stUrl).toBe("/api/services/status");
    expect(stInit.credentials).toBe("same-origin");
    expect((stInit.headers as Headers).get("Authorization")).toBe("Bearer svc-ops-token");
    expect((stInit.headers as Headers).get("X-Requested-With")).toBeNull();

    await api.getAdminServices();
    const [getUrl, getInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(getUrl).toBe("/api/admin/settings/services");
    expect((getInit.headers as Headers).get("Authorization")).toBe("Bearer svc-ops-token");

    await api.toggleAdminServiceModule("traders", false);
    const [modUrl, modInit] = fetchMock.mock.calls[2] as [string, RequestInit];
    expect(modUrl).toBe("/api/admin/settings/services/modules/traders");
    expect(modInit.method).toBe("PATCH");
    expect((modInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
    expect(modInit.body).toBe(JSON.stringify({ enabled: false }));

    await api.updateAdminServiceRoute({
      method: "POST",
      path: "/api/watchlist",
      access_mode: "admin_only",
    });
    const [rtUrl, rtInit] = fetchMock.mock.calls[3] as [string, RequestInit];
    expect(rtUrl).toBe("/api/admin/settings/services/routes");
    expect(rtInit.method).toBe("PATCH");
    expect((rtInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
    expect(rtInit.body).toBe(
      JSON.stringify({ method: "POST", path: "/api/watchlist", access_mode: "admin_only" })
    );

    await api.resetAdminServices();
    const [rstUrl, rstInit] = fetchMock.mock.calls[4] as [string, RequestInit];
    expect(rstUrl).toBe("/api/admin/settings/services/reset");
    expect(rstInit.method).toBe("POST");
    expect((rstInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");

    await api.getServicesStatus({ minRevision: 5 });
    const [stMinUrl] = fetchMock.mock.calls[5] as [string, RequestInit];
    expect(stMinUrl).toBe("/api/services/status?min_revision=5");

    await api.getWatchlist({ minRevision: 5 });
    const [wlMinUrl] = fetchMock.mock.calls[6] as [string, RequestInit];
    expect(wlMinUrl).toBe("/api/watchlist?min_revision=5");
  });

  it("calls fixed admin trade record endpoints with raw post_id in JSON body and CSRF headers", async () => {
    setAdminToken("trade-ops-token");

    await api.getAdminManualTradeRecords({
      mode: "real",
      limit: 50,
      offset: 200,
      category: "non_vps",
      q: "manual-old-001",
    });
    const [listUrl, listInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(listUrl).toBe(
      "/api/admin/trade-records/manual?mode=real&limit=50&offset=200&category=non_vps&q=manual-old-001"
    );
    expect((listInit.headers as Headers).get("Authorization")).toBe("Bearer trade-ops-token");
    expect((listInit.headers as Headers).get("X-Requested-With")).toBeNull();

    const specialIds = ["10001/../10002", "foo/./bar", "raw%2Fid", "10001/reset"];
    for (const pid of specialIds) {
      fetchMock.mockClear();
      await api.updateAdminTradeRecord(pid, {
        association_action: "rebind",
        sku_key: "dmit:lax-pro-malibu",
        net_premium_cny: 120,
        ask_price_cny: null,
        manual_note: "人工核对",
      });
      const [patchUrl, patchInit] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(patchUrl).toBe("/api/admin/trade-records/override");
      expect(patchInit.method).toBe("PATCH");
      expect(patchInit.credentials).toBe("same-origin");
      expect((patchInit.headers as Headers).get("Authorization")).toBe("Bearer trade-ops-token");
      expect((patchInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
      expect((patchInit.headers as Headers).get("Content-Type")).toBe("application/json");
      expect(patchInit.body).toBe(
        JSON.stringify({
          post_id: pid,
          association_action: "rebind",
          sku_key: "dmit:lax-pro-malibu",
          net_premium_cny: 120,
          ask_price_cny: null,
          manual_note: "人工核对",
        })
      );

      await api.resetAdminTradeRecord(pid);
      const [resetUrl, resetInit] = fetchMock.mock.calls[1] as [string, RequestInit];
      expect(resetUrl).toBe("/api/admin/trade-records/reset");
      expect(resetInit.method).toBe("POST");
      expect(resetInit.credentials).toBe("same-origin");
      expect((resetInit.headers as Headers).get("Authorization")).toBe("Bearer trade-ops-token");
      expect((resetInit.headers as Headers).get("X-Requested-With")).toBe("XMLHttpRequest");
      expect(resetInit.body).toBe(JSON.stringify({ post_id: pid }));
    }
  });
});

it("金额在币种前标注正负号，不把缺失报价显示为零", () => {
  expect(formatCny(-85, true)).toBe("-¥85");
  expect(formatCny(100, true)).toBe("+¥100");
  expect(formatCny(-0.01, true)).toBe("¥0");
  expect(formatCny(null)).toBe("—");
});

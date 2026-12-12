import { describe, expect, it } from "vitest";
import type { ServicesStatusResponse } from "../types";
import {
  evaluateWatchlistWriteGuard,
  isPolicyRejectionErrorCode,
  resolveActiveTabRenderMode,
  resolveAlertsReadCapability,
  resolveDigestCardVisible,
  resolveWatchlistCapability,
  shouldAcceptServicesStatusSnapshot,
} from "./serviceAccess";

function makeStatus(overrides: Partial<ServicesStatusResponse> = {}): ServicesStatusResponse {
  return {
    is_admin: false,
    public_mode: true,
    revision: 1,
    modules: {
      overview: {
        enabled: true,
        frontend_tab: "overview",
        label: "总览与预警",
        accessible: true,
        effective_access: "public",
      },
      trends: {
        enabled: true,
        frontend_tab: "trends",
        label: "行情与价格趋势",
        accessible: true,
        effective_access: "public",
      },
      digests: {
        enabled: true,
        frontend_tab: null,
        label: "行情简报",
        accessible: true,
        effective_access: "public",
      },
    },
    capabilities: {
      watchlist: {
        readable: true,
        can_create: false,
        can_import: false,
        can_delete: false,
        use_server_storage: false,
      },
      alerts_read: {
        use_server_storage: false,
        can_mark_read: false,
        can_mark_all_read: false,
      },
      digest_card_visible: true,
    },
    ...overrides,
  };
}

describe("serviceAccess capabilities and boot render flow", () => {
  it("switches watchlist and alerts storage according to backend capabilities even in publicMode", () => {
    const anonStatus = makeStatus();
    expect(resolveWatchlistCapability(true, anonStatus)).toEqual({
      readable: true,
      can_create: false,
      can_import: false,
      can_delete: false,
      use_server_storage: false,
    });
    expect(resolveAlertsReadCapability(true, anonStatus)).toEqual({
      use_server_storage: false,
      can_mark_read: false,
      can_mark_all_read: false,
    });

    // 公网模式下管理员启用了 admin_only 服务端写入（仅开放新增和单条已读，未开放导入和全读）
    const adminOverrideStatus = makeStatus({
      is_admin: true,
      capabilities: {
        watchlist: {
          readable: true,
          can_create: true,
          can_import: false,
          can_delete: true,
          use_server_storage: true,
        },
        alerts_read: {
          use_server_storage: true,
          can_mark_read: true,
          can_mark_all_read: false,
        },
        digest_card_visible: false,
      },
    });

    const wlCap = resolveWatchlistCapability(true, adminOverrideStatus);
    expect(wlCap.use_server_storage).toBe(true);
    expect(wlCap.can_create).toBe(true);
    expect(wlCap.can_import).toBe(false);
    expect(wlCap.can_delete).toBe(true);

    const alCap = resolveAlertsReadCapability(true, adminOverrideStatus);
    expect(alCap.use_server_storage).toBe(true);
    expect(alCap.can_mark_read).toBe(true);
    expect(alCap.can_mark_all_read).toBe(false);

    // digest_card_visible 优先跟随 capabilities 字段
    expect(resolveDigestCardVisible(adminOverrideStatus)).toBe(false);
  });

  it("allows ?tab=trends to render immediately once services status loads even when overview has a plain 503 outage", () => {
    const status = makeStatus();
    // 冷启动等待 services/status 时处于 booting
    expect(
      resolveActiveTabRenderMode({
        activeTab: "trends",
        servicesLoaded: false,
        servicesStatus: null,
      })
    ).toBe("booting");

    // /api/services/status 返回后，即便 /api/overview 发生普通 503 故障导致 overview=null，trends 页照常渲染
    expect(
      resolveActiveTabRenderMode({
        activeTab: "trends",
        servicesLoaded: true,
        servicesStatus: status,
      })
    ).toBe("render_tab");

    // 区分策略 503 error_code 与普通后端 503（无 errorCode）
    expect(isPolicyRejectionErrorCode("service_module_disabled")).toBe(true);
    expect(isPolicyRejectionErrorCode("service_route_disabled")).toBe(true);
    expect(isPolicyRejectionErrorCode(undefined)).toBe(false);
    expect(isPolicyRejectionErrorCode("storage_unavailable")).toBe(false);
  });

  it("distinguishes disabled vs admin_only blocked tabs while keeping admin tab always accessible", () => {
    const status = makeStatus({
      modules: {
        overview: {
          enabled: false,
          frontend_tab: "overview",
          label: "总览与预警",
          accessible: false,
          effective_access: "disabled",
        },
        trends: {
          enabled: true,
          frontend_tab: "trends",
          label: "行情与价格趋势",
          accessible: false,
          effective_access: "admin_only",
        },
      },
    });

    expect(
      resolveActiveTabRenderMode({
        activeTab: "overview",
        servicesLoaded: true,
        servicesStatus: status,
      })
    ).toBe("blocked_disabled");

    expect(
      resolveActiveTabRenderMode({
        activeTab: "trends",
        servicesLoaded: true,
        servicesStatus: status,
      })
    ).toBe("blocked_admin_only");

    expect(
      resolveActiveTabRenderMode({
        activeTab: "admin",
        servicesLoaded: false,
        servicesStatus: null,
      })
    ).toBe("render_tab");
  });

  it("enforces monotonic min_revision acceptance and blocks watchlist writes on storage source mismatch", () => {
    // 低于已知最小 revision 的旧跨 Worker 快照必须被拒收
    expect(shouldAcceptServicesStatusSnapshot(4, 5)).toBe(false);
    expect(shouldAcceptServicesStatusSnapshot(5, 5)).toBe(true);
    expect(shouldAcceptServicesStatusSnapshot(6, 5)).toBe(true);

    // 预期服务端存储，但实际加载到的是本地存储（命中旧 Worker 返回 browser_local）-> 必须锁定覆盖导入/删除
    const mismatchGuard = evaluateWatchlistWriteGuard({
      expectedStorage: "server",
      loadedStorage: "local",
      loading: false,
    });
    expect(mismatchGuard.allowed).toBe(false);
    expect(mismatchGuard.mismatch).toBe(true);
    expect(mismatchGuard.reason).toContain("已暂停修改");
    expect(mismatchGuard.reason).toContain("刷新列表");

    // 加载中同样禁止写入
    const loadingGuard = evaluateWatchlistWriteGuard({
      expectedStorage: "server",
      loadedStorage: null,
      loading: true,
    });
    expect(loadingGuard.allowed).toBe(false);
    expect(loadingGuard.mismatch).toBe(false);

    // 来源对齐后才放行
    const alignedGuard = evaluateWatchlistWriteGuard({
      expectedStorage: "server",
      loadedStorage: "server",
      loading: false,
    });
    expect(alignedGuard.allowed).toBe(true);
    expect(alignedGuard.mismatch).toBe(false);
    expect(alignedGuard.reason).toBeNull();
  });
});

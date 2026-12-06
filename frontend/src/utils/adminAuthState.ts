import type { AdminAuthStatus } from "../types";

export type AuthActionKind = "login" | "logout" | "setup" | "change-password";

export interface AuthCoordinatorState {
  authEpoch: number;
  probeSeq: number;
  activeAction: AuthActionKind | null;
  mounted: boolean;
}

// 跨组件卸载/重挂载共享的模块级全局认证代次源，杜绝旧已卸载实例的迟到 401/403 污染新实例会话或令牌
let globalAuthGeneration = 0;

export function getGlobalAuthGeneration(): number {
  return globalAuthGeneration;
}

export function nextGlobalAuthGeneration(): number {
  globalAuthGeneration += 1;
  return globalAuthGeneration;
}

export function createAuthCoordinatorState(): AuthCoordinatorState {
  return {
    authEpoch: nextGlobalAuthGeneration(),
    probeSeq: 0,
    activeAction: null,
    mounted: true,
  };
}

/**
 * 标记组件已挂载并推进全局认证代次（兼容 React StrictMode 重挂载）。
 */
export function markAuthCoordinatorMounted(state: AuthCoordinatorState): number {
  state.mounted = true;
  state.authEpoch = nextGlobalAuthGeneration();
  return state.authEpoch;
}

/**
 * 标记组件已卸载并推进全局认证代次：
 * 卸载后旧实例的所有未完成异步回调一律失效，绝不再调用 clearAdminToken 或更新状态。
 */
export function unmountAuthCoordinator(state: AuthCoordinatorState): number {
  state.mounted = false;
  state.activeAction = null;
  state.authEpoch = nextGlobalAuthGeneration();
  return state.authEpoch;
}

/**
 * 推进认证代次：用于将旧代次残留的后台请求（迟到 401/403、过期探针）彻底失效。
 */
export function advanceAuthEpoch(state: AuthCoordinatorState): number {
  state.authEpoch = nextGlobalAuthGeneration();
  return state.authEpoch;
}

/**
 * 开启一次独占认证写操作（登录 / 退出 / 初始化 / 改密）：
 * 若组件已卸载或已有认证写操作进行中，返回 null 阻止并发提交；
 * 否则锁定互斥态并推进全局 authEpoch，隔离所有旧代次后台回调。
 */
export function beginAuthAction(
  state: AuthCoordinatorState,
  action: AuthActionKind
): number | null {
  if (!state.mounted || state.activeAction !== null) {
    return null;
  }
  state.activeAction = action;
  state.authEpoch = nextGlobalAuthGeneration();
  return state.authEpoch;
}

/**
 * 校验正在进行的认证写操作是否仍属于当前已挂载且未过期的全局代次。
 */
export function isAuthActionStillCurrent(
  state: AuthCoordinatorState,
  actionEpoch: number
): boolean {
  return (
    state.mounted &&
    state.authEpoch === actionEpoch &&
    globalAuthGeneration === actionEpoch
  );
}

/**
 * 结束当前独占认证写操作，并再次推进全局 authEpoch：
 * 将「操作前代次 N」「操作过渡期代次 N+1」「操作完成后稳定代次 N+2」彻底隔离，
 * 避免过渡期发出的旧 Cookie 后台请求在操作结束后返回 401/403 误伤新会话。
 */
export function finishAuthAction(
  state: AuthCoordinatorState,
  action: AuthActionKind
): number | null {
  if (state.activeAction !== action) {
    return null;
  }
  state.activeAction = null;
  state.authEpoch = nextGlobalAuthGeneration();
  return state.authEpoch;
}

export const endAuthAction = finishAuthAction;

/**
 * 开启一次状态探针（checkAuth）：仅递增 probeSeq，记录发起时的 authEpoch，绝不干扰正在进行的认证写操作。
 */
export function beginAuthProbe(state: AuthCoordinatorState): {
  probeSeq: number;
  startEpoch: number;
} {
  state.probeSeq += 1;
  return {
    probeSeq: state.probeSeq,
    startEpoch: state.authEpoch,
  };
}

/**
 * 判定状态探针结果是否仍可写入 authStatus / 清理令牌：
 * 须同时满足：① 组件仍挂载；② 仍为最新 probeSeq；③ 无活跃认证写操作；④ 期间未发生全局或本地 authEpoch 变更。
 */
export function canApplyAuthProbeResult(
  state: AuthCoordinatorState,
  probeSeq: number,
  startEpoch: number
): boolean {
  return (
    state.mounted &&
    state.probeSeq === probeSeq &&
    state.activeAction === null &&
    state.authEpoch === startEpoch &&
    globalAuthGeneration === startEpoch
  );
}

/**
 * 判定探针结束时是否应清除 authLoading：
 * 只要组件仍挂载且为最新 probeSeq 即允许结束加载态，避免被迟到 403 或并发写操作卡死 loading。
 */
export function canClearAuthLoading(
  state: AuthCoordinatorState,
  probeSeq: number
): boolean {
  return state.mounted && state.probeSeq === probeSeq;
}

/**
 * 判定后台请求的迟到 401/403 是否允许修改当前认证状态或清理共享 sessionStorage 令牌：
 * 若组件已卸载、认证写操作进行中，或请求发起时的 capturedEpoch 已落后于当前本地/全局代次，直接静默忽略。
 */
export function shouldApplyBackgroundAuthError(
  state: AuthCoordinatorState,
  capturedEpoch: number
): boolean {
  return (
    state.mounted &&
    state.activeAction === null &&
    state.authEpoch === capturedEpoch &&
    globalAuthGeneration === capturedEpoch
  );
}

/**
 * 判定后台 403 触发的状态复核回调是否仍有效（同样严禁触碰 probeSeq）。
 */
export function shouldApply403RefreshResult(
  state: AuthCoordinatorState,
  capturedEpoch: number
): boolean {
  return (
    state.mounted &&
    state.activeAction === null &&
    state.authEpoch === capturedEpoch &&
    globalAuthGeneration === capturedEpoch
  );
}

/**
 * 判断首次状态探针携带了旧 sessionStorage 令牌且未认证时，是否需要在清理旧令牌后补探一次。
 */
export function shouldRetryCheckAuthAfterClearingToken(
  hadStoredToken: boolean,
  status: AdminAuthStatus
): boolean {
  return hadStoredToken && !status.authenticated;
}

export interface ChangePassword422Resolution {
  kind: "switched_to_session" | "lost_auth" | "validation_error";
  preserveDrafts: boolean;
  message: string;
}

export const TOKEN_FALLBACK_SESSION_CHANGE_PWD_MSG =
  "检测到管理员令牌已失效，当前已切换为账号密码会话，请补充输入当前密码后重新提交";

/**
 * 当以 token 模式渲染改密表单提交后收到 422 时，结合重新探测的 authStatus 决定前端切换动作：
 * - 若服务端已回退到 session 认证：切换表单展示「当前密码」输入框，保留用户已填的新密码草稿，不自动重放；
 * - 若已完全失去认证：切回未登录门禁；
 * - 否则视为普通字段校验错误，保留草稿并展示服务端错误文案。
 */
export function resolveChangePassword422Fallback(params: {
  wasTokenAuth: boolean;
  errorStatus: number;
  errorMessage: string;
  refreshedStatus: AdminAuthStatus | null;
}): ChangePassword422Resolution {
  const { wasTokenAuth, errorStatus, errorMessage, refreshedStatus } = params;
  if (wasTokenAuth && errorStatus === 422 && refreshedStatus) {
    if (refreshedStatus.authenticated && refreshedStatus.auth_method === "session") {
      return {
        kind: "switched_to_session",
        preserveDrafts: true,
        message: TOKEN_FALLBACK_SESSION_CHANGE_PWD_MSG,
      };
    }
    if (!refreshedStatus.authenticated) {
      return {
        kind: "lost_auth",
        preserveDrafts: true,
        message: "管理员登录状态已失效，请重新登录",
      };
    }
  }
  return {
    kind: "validation_error",
    preserveDrafts: true,
    message: errorMessage || "修改管理员密码失败",
  };
}

export type RssSyncOpKind = "loading" | "saving" | "resetting";

export interface RssSyncOpState {
  activeOp: RssSyncOpKind | null;
  activeSeq: number;
  activeEpoch: number;
}

export function createIdleRssSyncOpState(): RssSyncOpState {
  return {
    activeOp: null,
    activeSeq: 0,
    activeEpoch: 0,
  };
}

export function beginRssSyncOp(
  op: RssSyncOpKind,
  seq: number,
  epoch: number
): RssSyncOpState {
  return {
    activeOp: op,
    activeSeq: seq,
    activeEpoch: epoch,
  };
}

export function isRssSyncOpCurrent(
  coord: AuthCoordinatorState,
  latestSeq: number,
  reqSeq: number,
  reqEpoch: number
): boolean {
  return (
    coord.mounted &&
    coord.authEpoch === reqEpoch &&
    globalAuthGeneration === reqEpoch &&
    latestSeq === reqSeq
  );
}

export function finishRssSyncOp(
  state: RssSyncOpState,
  reqSeq: number,
  reqEpoch: number
): RssSyncOpState {
  if (state.activeSeq === reqSeq && state.activeEpoch === reqEpoch) {
    return createIdleRssSyncOpState();
  }
  return state;
}

/**
 * 结合当前认证代次返回仍生效的 RSS 操作态：
 * 一旦发生登出/重新登录推进 authEpoch，旧代次遗留的 saving/resetting/loading 自动失效（返回 null），
 * 绝不跨会话锁死新会话的表单。
 */
export function getEffectiveRssSyncOp(
  state: RssSyncOpState,
  currentAuthEpoch: number
): RssSyncOpKind | null {
  if (state.activeOp === null || state.activeEpoch !== currentAuthEpoch) {
    return null;
  }
  return state.activeOp;
}

/** 通用后台设置异步操作状态机别名（与 RssSyncOpState 共用同一代次/序号隔离语义）。 */
export type AdminSettingsOpKind = RssSyncOpKind;
export type AdminSettingsOpState = RssSyncOpState;
export const createIdleAdminSettingsOpState = createIdleRssSyncOpState;
export const beginAdminSettingsOp = beginRssSyncOp;
export const isAdminSettingsOpCurrent = isRssSyncOpCurrent;
export const finishAdminSettingsOp = finishRssSyncOp;
export const getEffectiveAdminSettingsOp = getEffectiveRssSyncOp;

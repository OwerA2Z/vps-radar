import { describe, expect, it } from "vitest";
import type { AdminAuthStatus } from "../types";
import {
  advanceAuthEpoch,
  beginAdminSettingsOp,
  beginAuthAction,
  beginAuthProbe,
  beginRssSyncOp,
  canApplyAuthProbeResult,
  canClearAuthLoading,
  createAuthCoordinatorState,
  createIdleAdminSettingsOpState,
  createIdleRssSyncOpState,
  finishAdminSettingsOp,
  finishAuthAction,
  finishRssSyncOp,
  getEffectiveAdminSettingsOp,
  getEffectiveRssSyncOp,
  isAdminSettingsOpCurrent,
  isAuthActionStillCurrent,
  isRssSyncOpCurrent,
  markAuthCoordinatorMounted,
  resolveChangePassword422Fallback,
  shouldApply403RefreshResult,
  shouldApplyBackgroundAuthError,
  shouldRetryCheckAuthAfterClearingToken,
  TOKEN_FALLBACK_SESSION_CHANGE_PWD_MSG,
  unmountAuthCoordinator,
} from "./adminAuthState";

describe("adminAuthState coordinator & concurrency guards", () => {
  it("ignores late 401/403 errors from previous auth epoch after new login", () => {
    const state = createAuthCoordinatorState();

    // 旧代次发起后台请求
    const staleReqEpoch = state.authEpoch;
    expect(shouldApplyBackgroundAuthError(state, staleReqEpoch)).toBe(true);

    // 用户完成新一轮登录：进入过渡期，完成后进入新稳定代次
    const loginTransitionEpoch = beginAuthAction(state, "login");
    expect(loginTransitionEpoch).toBe(staleReqEpoch + 1);
    // 登录进行中，并发启动其他认证操作被互斥拦截
    expect(beginAuthAction(state, "logout")).toBeNull();
    expect(shouldApplyBackgroundAuthError(state, staleReqEpoch)).toBe(false);
    const stableEpoch = finishAuthAction(state, "login");
    expect(stableEpoch).toBe(loginTransitionEpoch! + 1);

    // 登录后旧请求迟到返回 401/403：因 epoch 落后，必须忽略，绝不覆盖新会话
    expect(shouldApplyBackgroundAuthError(state, staleReqEpoch)).toBe(false);
    expect(shouldApply403RefreshResult(state, staleReqEpoch)).toBe(false);

    // 新稳定代次发起的真实 401/403 才允许生效
    expect(shouldApplyBackgroundAuthError(state, stableEpoch!)).toBe(true);
    expect(shouldApply403RefreshResult(state, stableEpoch!)).toBe(true);
  });

  it("ignores background 401/403 started during auth action transition after action finishes", () => {
    const state = createAuthCoordinatorState();
    const initialEpoch = state.authEpoch;

    // 1. 用户提交改密进入过渡期
    const transitionEpoch = beginAuthAction(state, "change-password");
    expect(transitionEpoch).toBe(initialEpoch + 1);

    // 2. 改密过渡期内恰好有一条带旧 Cookie 的后台请求发出，捕获了 transitionEpoch
    const duringActionReqEpoch = state.authEpoch;
    expect(duringActionReqEpoch).toBe(transitionEpoch);

    // 3. 改密完成换发新 Cookie，finishAuthAction 推进至新稳定代次
    const postActionStableEpoch = finishAuthAction(state, "change-password");
    expect(postActionStableEpoch).toBe(transitionEpoch! + 1);
    expect(state.activeAction).toBeNull();

    // 4. 过渡期发出的旧 Cookie 后台请求此时返回 401/403：必须被忽略，绝不误踢新会话
    expect(shouldApplyBackgroundAuthError(state, duringActionReqEpoch)).toBe(false);
    expect(shouldApply403RefreshResult(state, duringActionReqEpoch)).toBe(false);

    // 5. 重复调用 finishAuthAction 幂等返回 null，不额外推进代次
    expect(finishAuthAction(state, "change-password")).toBeNull();
    expect(state.authEpoch).toBe(postActionStableEpoch);

    // 6. 新稳定代次发起的后台请求若 401/403 才允许处理
    expect(shouldApplyBackgroundAuthError(state, postActionStableEpoch!)).toBe(true);
  });

  it("blocks late 401/403 from an unmounted AdminTab instance after a new instance mounts and logs in", () => {
    // 模拟共享 sessionStorage 令牌
    let sharedSessionToken: string | null = "old-token";
    const clearSharedToken = () => {
      sharedSessionToken = null;
    };

    // 1. 实例 A 挂载并发起未取消的手动请求 + 状态探针
    const instanceA = createAuthCoordinatorState();
    const epochA = markAuthCoordinatorMounted(instanceA);
    const probeA = beginAuthProbe(instanceA);

    // 2. 用户切走导致实例 A 卸载
    unmountAuthCoordinator(instanceA);
    expect(instanceA.mounted).toBe(false);

    // 3. 用户切回导致实例 B 挂载并用新令牌登录
    const instanceB = createAuthCoordinatorState();
    markAuthCoordinatorMounted(instanceB);
    const loginEpochB = beginAuthAction(instanceB, "login");
    expect(loginEpochB).not.toBeNull();
    expect(isAuthActionStillCurrent(instanceB, loginEpochB!)).toBe(true);
    sharedSessionToken = "fresh-new-token";
    const stableEpochB = finishAuthAction(instanceB, "login");
    expect(stableEpochB).not.toBeNull();

    // 4. 实例 A 的迟到 401 / 403 / 探针返回：全部被判定忽略，绝不清理实例 B 的共享令牌！
    if (shouldApplyBackgroundAuthError(instanceA, epochA)) {
      clearSharedToken();
    }
    if (shouldApply403RefreshResult(instanceA, epochA)) {
      clearSharedToken();
    }
    if (canApplyAuthProbeResult(instanceA, probeA.probeSeq, probeA.startEpoch)) {
      clearSharedToken();
    }
    expect(canClearAuthLoading(instanceA, probeA.probeSeq)).toBe(false);
    expect(isAuthActionStillCurrent(instanceA, epochA)).toBe(false);
    expect(sharedSessionToken).toBe("fresh-new-token");

    // 5. 实例 B 当前稳定代次仍正常工作
    expect(shouldApplyBackgroundAuthError(instanceB, stableEpochB!)).toBe(true);
  });

  it("does not drop logout result or wedge authLoading when late 403 arrives during logout/probe", () => {
    const state = createAuthCoordinatorState();
    const startEpoch = state.authEpoch;

    // 1. 页面初始化探针开始
    const probe = beginAuthProbe(state);
    expect(probe).toEqual({ probeSeq: 1, startEpoch });

    // 2. 后台迟到 403 触发（与 probeSeq 隔离，绝不递增 probeSeq）
    const bgEpoch = state.authEpoch;
    expect(shouldApplyBackgroundAuthError(state, bgEpoch)).toBe(true);

    // 3. 此时用户点击退出登录：推进 epoch 并锁定 activeAction="logout"
    const logoutEpoch = beginAuthAction(state, "logout");
    expect(logoutEpoch).toBe(startEpoch + 1);

    // 4. 迟到 403 复核回调到达：因 activeAction="logout" 且 epoch 落后，被直接忽略，不干扰退出结果
    expect(shouldApply403RefreshResult(state, bgEpoch)).toBe(false);
    expect(state.authEpoch).toBe(logoutEpoch);
    expect(state.probeSeq).toBe(1);

    // 5. 原探针结束：虽因 epoch 变化不再覆盖 authStatus，但 probeSeq 未被污染，authLoading 可正常清除（绝不卡死）
    expect(canApplyAuthProbeResult(state, probe.probeSeq, probe.startEpoch)).toBe(false);
    expect(canClearAuthLoading(state, probe.probeSeq)).toBe(true);

    // 6. 退出完成后状态恢复空闲并推进稳定代次
    expect(finishAuthAction(state, "logout")).toBe(logoutEpoch! + 1);
    expect(state.activeAction).toBeNull();
  });

  it("switches change-password form to session mode and preserves drafts on token rotation 422", () => {
    const sessionStatus: AdminAuthStatus = {
      public_mode: true,
      admin_token_configured: true,
      admin_account_configured: true,
      authenticated: true,
      auth_method: "session",
      username: "admin",
      can_setup_account: false,
      must_change_password: false,
    };

    // Token 轮换失效后后端回退 Session 返回 422「必须提供当前密码」
    const resFallback = resolveChangePassword422Fallback({
      wasTokenAuth: true,
      errorStatus: 422,
      errorMessage: "修改密码时必须提供当前密码",
      refreshedStatus: sessionStatus,
    });
    expect(resFallback).toEqual({
      kind: "switched_to_session",
      preserveDrafts: true,
      message: TOKEN_FALLBACK_SESSION_CHANGE_PWD_MSG,
    });

    // 若重新探测仍为 token 模式，则作为普通密码格式校验错误处理，同样保留草稿
    const tokenStatus: AdminAuthStatus = {
      ...sessionStatus,
      auth_method: "token",
    };
    const resNormal422 = resolveChangePassword422Fallback({
      wasTokenAuth: true,
      errorStatus: 422,
      errorMessage: "密码长度须为 8~128 个字符",
      refreshedStatus: tokenStatus,
    });
    expect(resNormal422).toEqual({
      kind: "validation_error",
      preserveDrafts: true,
      message: "密码长度须为 8~128 个字符",
    });

    // 若重新探测已完全未认证，切回未登录门禁
    const unauthStatus: AdminAuthStatus = {
      ...sessionStatus,
      authenticated: false,
      auth_method: null,
      username: null,
    };
    const resLost = resolveChangePassword422Fallback({
      wasTokenAuth: true,
      errorStatus: 422,
      errorMessage: "修改密码时必须提供当前密码",
      refreshedStatus: unauthStatus,
    });
    expect(resLost.kind).toBe("lost_auth");
    expect(resLost.preserveDrafts).toBe(true);
  });

  it("retries checkAuth once only when stale stored token was sent and probe returned unauthenticated", () => {
    const unauth: AdminAuthStatus = {
      public_mode: true,
      admin_token_configured: true,
      admin_account_configured: true,
      authenticated: false,
      auth_method: null,
      username: null,
      can_setup_account: false,
      must_change_password: false,
    };
    const authed: AdminAuthStatus = {
      ...unauth,
      authenticated: true,
      auth_method: "session",
      username: "admin",
    };
    expect(shouldRetryCheckAuthAfterClearingToken(true, unauth)).toBe(true);
    expect(shouldRetryCheckAuthAfterClearingToken(false, unauth)).toBe(false);
    expect(shouldRetryCheckAuthAfterClearingToken(true, authed)).toBe(false);

    // 验证 advanceAuthEpoch 单调推进
    const s = createAuthCoordinatorState();
    const e0 = s.authEpoch;
    expect(advanceAuthEpoch(s)).toBe(e0 + 1);
    expect(advanceAuthEpoch(s)).toBe(e0 + 2);
  });

  it("does not wedge RSS sync saving/resetting state across logout, re-login, and late PUT/DELETE finally", () => {
    const coord = createAuthCoordinatorState();
    let latestSeq = 0;
    let opState = createIdleRssSyncOpState();

    // 1. 会话 1 发起 PUT 保存（尚未返回）
    const session1Epoch = coord.authEpoch;
    const stalePutSeq = ++latestSeq;
    opState = beginRssSyncOp("saving", stalePutSeq, session1Epoch);
    expect(getEffectiveRssSyncOp(opState, session1Epoch)).toBe("saving");
    expect(isRssSyncOpCurrent(coord, latestSeq, stalePutSeq, session1Epoch)).toBe(true);

    // 2. PUT 在途时用户点击退出登录 -> 推进认证代次，旧 saving 立刻失效
    const logoutTransition = beginAuthAction(coord, "logout");
    expect(logoutTransition).not.toBeNull();
    expect(getEffectiveRssSyncOp(opState, coord.authEpoch)).toBeNull();
    const afterLogoutEpoch = finishAuthAction(coord, "logout");
    expect(afterLogoutEpoch).not.toBeNull();
    expect(getEffectiveRssSyncOp(opState, coord.authEpoch)).toBeNull();

    // 3. 用户重新登录并进入新会话 2 -> 发起新 GET 并成功结束
    const loginTransition = beginAuthAction(coord, "login");
    expect(loginTransition).not.toBeNull();
    const session2Epoch = finishAuthAction(coord, "login")!;
    const freshGetSeq = ++latestSeq;
    opState = beginRssSyncOp("loading", freshGetSeq, session2Epoch);
    expect(getEffectiveRssSyncOp(opState, session2Epoch)).toBe("loading");
    expect(isRssSyncOpCurrent(coord, latestSeq, freshGetSeq, session2Epoch)).toBe(true);

    // 新 GET 成功返回并结束 loading
    opState = finishRssSyncOp(opState, freshGetSeq, session2Epoch);
    expect(getEffectiveRssSyncOp(opState, session2Epoch)).toBeNull();

    // 4. 会话 1 迟到的 PUT 返回并执行 finally：绝不覆盖新会话结果，也不锁死新会话表单
    expect(isRssSyncOpCurrent(coord, latestSeq, stalePutSeq, session1Epoch)).toBe(false);
    opState = finishRssSyncOp(opState, stalePutSeq, session1Epoch);
    const effectiveAfterLatePut = getEffectiveRssSyncOp(opState, session2Epoch);
    expect(effectiveAfterLatePut).toBeNull();
    expect(effectiveAfterLatePut === "saving").toBe(false);
    expect(effectiveAfterLatePut === "resetting").toBe(false);

    // 5. 同理验证在途 DELETE 跨登出/重登后同样不会锁死新会话表单
    const staleResetSeq = ++latestSeq;
    opState = beginRssSyncOp("resetting", staleResetSeq, session2Epoch);
    expect(getEffectiveRssSyncOp(opState, session2Epoch)).toBe("resetting");

    const session3Epoch = advanceAuthEpoch(coord);
    expect(getEffectiveRssSyncOp(opState, session3Epoch)).toBeNull();

    const freshGetSeq3 = ++latestSeq;
    opState = beginRssSyncOp("loading", freshGetSeq3, session3Epoch);
    // 旧 DELETE 迟到 finally 绝不提前清掉会话 3 的 loading
    opState = finishRssSyncOp(opState, staleResetSeq, session2Epoch);
    expect(getEffectiveRssSyncOp(opState, session3Epoch)).toBe("loading");

    // 会话 3 GET 完成后表单完全可操作
    opState = finishRssSyncOp(opState, freshGetSeq3, session3Epoch);
    expect(getEffectiveRssSyncOp(opState, session3Epoch)).toBeNull();
  });

  it("isolates runtime settings saving/resetting across logout and re-login", () => {
    const coord = createAuthCoordinatorState();
    let latestSeq = 0;
    let rtState = createIdleAdminSettingsOpState();

    const s1Epoch = coord.authEpoch;
    const putSeq = ++latestSeq;
    rtState = beginAdminSettingsOp("saving", putSeq, s1Epoch);
    expect(getEffectiveAdminSettingsOp(rtState, s1Epoch)).toBe("saving");
    expect(isAdminSettingsOpCurrent(coord, latestSeq, putSeq, s1Epoch)).toBe(true);

    // 登出并重新登录推进认证代次
    beginAuthAction(coord, "logout");
    finishAuthAction(coord, "logout");
    beginAuthAction(coord, "login");
    const s2Epoch = finishAuthAction(coord, "login")!;

    expect(getEffectiveAdminSettingsOp(rtState, s2Epoch)).toBeNull();
    expect(isAdminSettingsOpCurrent(coord, latestSeq, putSeq, s1Epoch)).toBe(false);

    // 新会话发起加载，旧会话 PUT 迟到 finally 绝不清除新会话的 loading
    const getSeq = ++latestSeq;
    rtState = beginAdminSettingsOp("loading", getSeq, s2Epoch);
    rtState = finishAdminSettingsOp(rtState, putSeq, s1Epoch);
    expect(getEffectiveAdminSettingsOp(rtState, s2Epoch)).toBe("loading");

    // 新会话加载完成，释放操作态
    rtState = finishAdminSettingsOp(rtState, getSeq, s2Epoch);
    expect(getEffectiveAdminSettingsOp(rtState, s2Epoch)).toBeNull();
  });
});

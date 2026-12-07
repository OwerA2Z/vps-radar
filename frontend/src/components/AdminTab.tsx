import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Beaker,
  Bell,
  CheckCircle2,
  Database,
  KeyRound,
  Lock,
  LogOut,
  Newspaper,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  Server,
  Shield,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  Wrench,
  XCircle,
} from "lucide-react";
import { AdminDigestSection } from "./AdminDigestSection";
import { AdminNotifySection } from "./AdminNotifySection";
import { AdminParserSection } from "./AdminParserSection";
import { AdminRuntimeRulesSection } from "./AdminRuntimeRulesSection";
import { AdminServicesSection } from "./AdminServicesSection";
import {
  AI_PROVIDER_PRESETS,
  type AIProviderPreset,
  inspectAiBaseUrl,
  isLikelyReasoningModel,
  matchProviderPreset,
  normalizeAiBaseUrlForMatch,
} from "../aiPresets";
import {
  ApiError,
  api,
  clearAdminToken,
  formatDateTime,
  generateOperationId,
  getAdminToken,
  isAbortError,
  setAdminToken,
} from "../api";
import type {
  AdminAuthStatus,
  AdminOpState,
  AdminRuntimeSettingsResponse,
  AdminSkuConfig,
  AdminVendorConfig,
  AIJsonMode,
  AISettingsResponse,
  AITestResponse,
  AIUsageResponse,
  DigestSettingsResponse,
  OverviewResponse,
  ParserIssueScope,
  ReparseResponse,
  RssSyncSettingsResponse,
  SchedulerEffectiveRunner,
} from "../types";
import {
  type AdminSettingsOpState,
  advanceAuthEpoch,
  type AuthActionKind,
  type AuthCoordinatorState,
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
  type RssSyncOpState,
  shouldApply403RefreshResult,
  shouldApplyBackgroundAuthError,
  shouldRetryCheckAuthAfterClearingToken,
  unmountAuthCoordinator,
} from "../utils/adminAuthState";

interface AdminTabProps {
  publicMode: boolean;
  overview: OverviewResponse | null;
  syncBusy: boolean;
  syncPending: boolean;
  syncTrackUnmatched: boolean;
  syncPendingNotice: string | null;
  syncChecking: boolean;
  onSyncRss: (onError?: (err: unknown, fallback: string) => void) => Promise<void>;
  onCheckSyncStatus: (onError?: (err: unknown, fallback: string) => void) => Promise<void>;
  onClearSyncPending: () => void;
  onSyncOpStateObserved: (op: AdminOpState) => void;
  onDataChanged: () => void;
  onServicePolicyChanged?: (nextRevision?: number) => void;
  onAuthChanged?: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

interface EditableSku {
  sku_key: string;
  label: string;
  region: string;
  default_renew_price: string;
  default_renew_currency: string;
  default_billing_cycle: string;
  patternsText: string;
  standalonePatternsText: string;
  negativePatternsText: string;
}

interface EditableVendor {
  vendor_id: string;
  name: string;
  display_name: string;
  priority: number;
  enabled: boolean;
  aliasesText: string;
  skus: EditableSku[];
}

function splitLines(raw: string): string[] {
  return raw
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function splitAliases(raw: string): string[] {
  return raw
    .split(/[\r\n,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function vendorToEditable(v: AdminVendorConfig): EditableVendor {
  return {
    vendor_id: v.vendor_id,
    name: v.name,
    display_name: v.display_name || v.name,
    priority: v.priority,
    enabled: v.enabled,
    aliasesText: (v.aliases || []).join(", "),
    skus: (v.skus || []).map((s) => ({
      sku_key: s.sku_key,
      label: s.label,
      region: s.region || "",
      default_renew_price:
        s.default_renew_price !== null && s.default_renew_price !== undefined
          ? String(s.default_renew_price)
          : "",
      default_renew_currency: s.default_renew_currency || "",
      default_billing_cycle: s.default_billing_cycle || "",
      patternsText: (s.patterns || []).join("\n"),
      standalonePatternsText: (s.standalone_patterns || []).join("\n"),
      negativePatternsText: (s.negative_patterns || []).join("\n"),
    })),
  };
}

function editableToSkus(skus: EditableSku[]): AdminSkuConfig[] {
  return skus.map((s) => {
    const rpTrim = s.default_renew_price.trim();
    const renewPrice = rpTrim !== "" ? Number(rpTrim) : null;
    return {
      sku_key: s.sku_key.trim(),
      label: s.label.trim(),
      region: s.region.trim(),
      default_renew_price:
        renewPrice !== null && Number.isFinite(renewPrice) ? renewPrice : null,
      default_renew_currency: s.default_renew_currency.trim() || null,
      default_billing_cycle: s.default_billing_cycle.trim() || null,
      patterns: splitLines(s.patternsText),
      standalone_patterns: splitLines(s.standalonePatternsText),
      negative_patterns: splitLines(s.negativePatternsText),
    };
  });
}

function emptyVendorDraft(): EditableVendor {
  return {
    vendor_id: "",
    name: "",
    display_name: "",
    priority: 2,
    enabled: true,
    aliasesText: "",
    skus: [],
  };
}

const RSS_SYNC_INTERVAL_PRESETS = [
  { label: "1 分钟 (60s)", seconds: 60 },
  { label: "2 分钟 (120s)", seconds: 120 },
  { label: "5 分钟 (300s)", seconds: 300 },
  { label: "10 分钟 (600s)", seconds: 600 },
  { label: "30 分钟 (1800s)", seconds: 1800 },
  { label: "1 小时 (3600s)", seconds: 3600 },
] as const;

const RUNTIME_MEDIAN_WINDOW_PRESETS = [
  { label: "7 天", days: 7 },
  { label: "14 天", days: 14 },
  { label: "30 天", days: 30 },
  { label: "60 天", days: 60 },
  { label: "90 天", days: 90 },
] as const;

const RUNTIME_TIMEZONE_PRESETS = [
  "Asia/Shanghai",
  "UTC",
  "Asia/Tokyo",
  "Asia/Singapore",
  "America/New_York",
  "America/Los_Angeles",
  "Europe/London",
] as const;

const RUNTIME_SESSION_TTL_PRESETS = [
  { label: "24h (1天)", hours: 24 },
  { label: "72h (3天)", hours: 72 },
  { label: "168h (7天)", hours: 168 },
  { label: "720h (30天)", hours: 720 },
] as const;

type AdminSectionKey =
  | "ops"
  | "system"
  | "digest"
  | "notify"
  | "vendors"
  | "parser"
  | "services"
  | "security";

function formatSessionTtlHint(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "请输入 1 ~ 2160 之间的整数小时";
  const num = Number(trimmed);
  if (!Number.isInteger(num)) return "请输入整数小时（1 ~ 2160）";
  if (num < 1 || num > 2160) return "合法范围为 1 ~ 2160 小时（1 小时 ~ 90 天）";
  if (num < 24) return `约 ${num} 小时`;
  const days = Math.floor(num / 24);
  const remHours = num % 24;
  return remHours === 0 ? `约 ${days} 天` : `约 ${days} 天 ${remHours} 小时`;
}

function formatRssSyncIntervalHint(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "请输入 30 ~ 86400 之间的整数秒";
  const num = Number(trimmed);
  if (!Number.isInteger(num)) return "请输入整数秒（30 ~ 86400）";
  if (num < 30 || num > 86400) return "合法范围为 30 ~ 86400 秒（30 秒 ~ 24 小时）";
  if (num < 60) return `约 ${num} 秒`;
  if (num < 3600) {
    const mins = Math.floor(num / 60);
    const secs = num % 60;
    return secs === 0 ? `约 ${mins} 分钟` : `约 ${mins} 分 ${secs} 秒`;
  }
  const hours = Math.floor(num / 3600);
  const remainMins = Math.floor((num % 3600) / 60);
  return remainMins === 0 ? `约 ${hours} 小时` : `约 ${hours} 小时 ${remainMins} 分钟`;
}

export function AdminTab({
  publicMode,
  overview,
  syncBusy,
  syncPending,
  syncTrackUnmatched,
  syncPendingNotice,
  syncChecking,
  onSyncRss,
  onCheckSyncStatus,
  onClearSyncPending,
  onSyncOpStateObserved,
  onDataChanged,
  onServicePolicyChanged,
  onAuthChanged,
  onNotify,
}: AdminTabProps) {
  const [authStatus, setAuthStatus] = useState<AdminAuthStatus | null>(null);
  const lastAuthSigRef = useRef<string | null>(null);

  useEffect(() => {
    if (!authStatus) return;
    const sig = `${Boolean(authStatus.authenticated)}:${authStatus.auth_method ?? "none"}:${Boolean(authStatus.must_change_password)}`;
    if (lastAuthSigRef.current !== null && lastAuthSigRef.current !== sig) {
      onAuthChanged?.();
    }
    lastAuthSigRef.current = sig;
  }, [authStatus, onAuthChanged]);
  const [authLoading, setAuthLoading] = useState(true);
  const [authError, setAuthError] = useState("");
  const [loginMode, setLoginMode] = useState<"password" | "token">("password");
  const [usernameInput, setUsernameInput] = useState("");
  const [passwordInput, setPasswordInput] = useState("");
  const [tokenInput, setTokenInput] = useState("");
  const [authAction, setAuthAction] = useState<AuthActionKind | null>(null);
  const authCoordRef = useRef<AuthCoordinatorState | null>(null);
  if (authCoordRef.current === null) {
    authCoordRef.current = createAuthCoordinatorState();
  }
  const [authEpoch, setAuthEpoch] = useState(() => authCoordRef.current!.authEpoch);
  const authActionBusy = authAction !== null;
  const loginBusy = authAction === "login";
  const logoutBusy = authAction === "logout";
  const setupBusy = authAction === "setup";
  const changePwdBusy = authAction === "change-password";
  const [loginError, setLoginError] = useState("");
  const [adminSection, setAdminSection] = useState<AdminSectionKey>("ops");
  const [digestSettingsSummary, setDigestSettingsSummary] =
    useState<DigestSettingsResponse | null>(null);

  // 账号与安全状态（初始化管理员 / 修改密码与用户名）
  const [setupUsername, setSetupUsername] = useState("admin");
  const [setupPassword, setSetupPassword] = useState("");
  const [setupConfirmPassword, setSetupConfirmPassword] = useState("");
  const [setupError, setSetupError] = useState("");
  const [newUsernameInput, setNewUsernameInput] = useState("admin");
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmNewPassword, setConfirmNewPassword] = useState("");
  const [changePwdError, setChangePwdError] = useState("");

  // AI 配置状态
  const [aiSettings, setAiSettings] = useState<AISettingsResponse | null>(null);
  const [aiSettingsLoaded, setAiSettingsLoaded] = useState(false);
  const [aiSettingsLoading, setAiSettingsLoading] = useState(false);
  const [aiSettingsLoadError, setAiSettingsLoadError] = useState<string | null>(null);
  const [aiSaveReadbackError, setAiSaveReadbackError] = useState(false);
  const [aiForceOverwrite, setAiForceOverwrite] = useState(false);
  const [aiEnabled, setAiEnabled] = useState(false);
  const [aiBaseUrl, setAiBaseUrl] = useState("");
  const [aiApiKeyInput, setAiApiKeyInput] = useState("");
  const [aiApiKeyTarget, setAiApiKeyTarget] = useState<string | null>(null);
  const [aiKeyAutoClearedNotice, setAiKeyAutoClearedNotice] = useState<string | null>(null);
  const [aiClearKey, setAiClearKey] = useState(false);
  const [aiModel, setAiModel] = useState("");
  const [aiTimeout, setAiTimeout] = useState("15");
  const [aiJsonMode, setAiJsonMode] = useState<AIJsonMode>("auto");
  const [aiMaxCallsPerRound, setAiMaxCallsPerRound] = useState("20");
  const [aiMaxCallsPerDay, setAiMaxCallsPerDay] = useState("200");
  const [aiSaving, setAiSaving] = useState(false);
  const [aiTesting, setAiTesting] = useState(false);
  const [aiTestResult, setAiTestResult] = useState<AITestResponse | null>(null);
  const [aiUsage, setAiUsage] = useState<AIUsageResponse | null>(null);
  const [aiUsageLoading, setAiUsageLoading] = useState(false);
  const [customPresetFocused, setCustomPresetFocused] = useState(false);
  const aiTestSeqRef = useRef(0);

  // 厂家词典状态
  const [vendors, setVendors] = useState<AdminVendorConfig[]>([]);
  const [vendorSearch, setVendorSearch] = useState("");
  const [selectedVendorId, setSelectedVendorId] = useState<string | null>(null);
  const [isCreatingVendor, setIsCreatingVendor] = useState(false);
  const [draft, setDraft] = useState<EditableVendor>(emptyVendorDraft());
  const [vendorSaving, setVendorSaving] = useState(false);
  const [togglingVendorId, setTogglingVendorId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [resetMenuOpen, setResetMenuOpen] = useState(false);
  const [resetBusy, setResetBusy] = useState(false);

  // 运维操作状态
  const [reparseBusy, setReparseBusy] = useState(false);
  const [reparsePending, setReparsePending] = useState(false);
  const [reparsePendingOpId, setReparsePendingOpId] = useState<string | null>(null);
  const [reparseTrackUnmatched, setReparseTrackUnmatched] = useState(false);
  const [reparsePendingNotice, setReparsePendingNotice] = useState<string | null>(null);
  const [reparseChecking, setReparseChecking] = useState(false);
  const [reparseAllowLlm, setReparseAllowLlm] = useState(false);
  const [reparseScope, setReparseScope] = useState<ParserIssueScope>("all");
  const [reparseDays, setReparseDays] = useState<string>("0");
  const [reparseVendor, setReparseVendor] = useState<string>("");
  const [reparseLimit, setReparseLimit] = useState<string>("0");
  const [lastReparse, setLastReparse] = useState<ReparseResponse | null>(null);
  const [reparseFinishSeq, setReparseFinishSeq] = useState(0);
  const [demoBusy, setDemoBusy] = useState(false);

  // RSS 定时自动采集配置状态（单归属操作态绑定 reqSeq + authEpoch，同步 ref 锁防快速连点竞态）
  const [rssSyncSettings, setRssSyncSettings] = useState<RssSyncSettingsResponse | null>(null);
  const [rssSyncLoaded, setRssSyncLoaded] = useState(false);
  const [rssSyncLoadError, setRssSyncLoadError] = useState<string | null>(null);
  const [rssSyncLoadErrorCode, setRssSyncLoadErrorCode] = useState<string | null>(null);
  const [rssSyncEnabled, setRssSyncEnabled] = useState(true);
  const [rssSyncInterval, setRssSyncInterval] = useState("120");
  const [rssRunnerRefreshing, setRssRunnerRefreshing] = useState(false);
  const rssRunnerRefreshSeqRef = useRef(0);
  const [rssSyncOp, setRssSyncOp] = useState<RssSyncOpState>(() => createIdleRssSyncOpState());
  const rssSyncOpRef = useRef<RssSyncOpState>(createIdleRssSyncOpState());
  const rssSyncReqSeqRef = useRef(0);
  const rssSyncEffectiveOp = getEffectiveRssSyncOp(rssSyncOp, authEpoch);
  const rssSyncLoading = rssSyncEffectiveOp === "loading";
  const rssSyncSaving = rssSyncEffectiveOp === "saving";
  const rssSyncResetting = rssSyncEffectiveOp === "resetting";

  // 系统运行参数热配置状态（独立代次/序号隔离状态机 + 同步 ref 锁）
  const [runtimeSettings, setRuntimeSettings] = useState<AdminRuntimeSettingsResponse | null>(null);
  const [runtimeLoaded, setRuntimeLoaded] = useState(false);
  const [runtimeLoadError, setRuntimeLoadError] = useState<string | null>(null);
  const [runtimeLoadErrorCode, setRuntimeLoadErrorCode] = useState<string | null>(null);
  const [runtimeMedianWindow, setRuntimeMedianWindow] = useState("30");
  const [runtimeRssUrl, setRuntimeRssUrl] = useState("https://rss.nodeseek.com/");
  const [runtimeTimezone, setRuntimeTimezone] = useState("Asia/Shanghai");
  const [runtimeSessionTtl, setRuntimeSessionTtl] = useState("168");
  const [runtimeOp, setRuntimeOp] = useState<AdminSettingsOpState>(() =>
    createIdleAdminSettingsOpState()
  );
  const runtimeOpRef = useRef<AdminSettingsOpState>(createIdleAdminSettingsOpState());
  const runtimeReqSeqRef = useRef(0);
  const runtimeEffectiveOp = getEffectiveAdminSettingsOp(runtimeOp, authEpoch);
  const runtimeLoading = runtimeEffectiveOp === "loading";
  const runtimeSaving = runtimeEffectiveOp === "saving";
  const runtimeResetting = runtimeEffectiveOp === "resetting";

  const updateRssSyncOp = useCallback(
    (next: RssSyncOpState | ((cur: RssSyncOpState) => RssSyncOpState)) => {
      if (typeof next === "function") {
        setRssSyncOp((cur) => {
          const resolved = next(cur);
          rssSyncOpRef.current = resolved;
          return resolved;
        });
      } else {
        rssSyncOpRef.current = next;
        setRssSyncOp(next);
      }
    },
    []
  );

  const updateRuntimeOp = useCallback(
    (next: AdminSettingsOpState | ((cur: AdminSettingsOpState) => AdminSettingsOpState)) => {
      if (typeof next === "function") {
        setRuntimeOp((cur) => {
          const resolved = next(cur);
          runtimeOpRef.current = resolved;
          return resolved;
        });
      } else {
        runtimeOpRef.current = next;
        setRuntimeOp(next);
      }
    },
    []
  );

  const reparsePendingOpIdRef = useRef<string | null>(reparsePendingOpId);
  reparsePendingOpIdRef.current = reparsePendingOpId;

  const handleBackgroundAuthError = useCallback(
    (err: unknown, fallback: string, capturedEpoch: number) => {
      if (err instanceof ApiError && err.status === 401) {
        if (!shouldApplyBackgroundAuthError(authCoordRef.current!, capturedEpoch)) {
          return;
        }
        const nextEpoch = advanceAuthEpoch(authCoordRef.current!);
        setAuthEpoch(nextEpoch);
        clearAdminToken();
        setAuthStatus((prev) =>
          prev
            ? {
                ...prev,
                authenticated: false,
                auth_method: null,
                username: null,
                can_setup_account: false,
                must_change_password: false,
              }
            : prev
        );
        onNotify("管理员登录状态已失效，请重新登录", true);
        return;
      }
      if (err instanceof ApiError && err.status === 403) {
        if (!shouldApplyBackgroundAuthError(authCoordRef.current!, capturedEpoch)) {
          return;
        }
        onNotify(err.message || "管理接口权限受限，正在重新校验服务端状态", true);
        void api
          .getAdminAuthStatus()
          .then((status) => {
            if (!shouldApply403RefreshResult(authCoordRef.current!, capturedEpoch)) {
              return;
            }
            if (!status.authenticated || status.auth_method !== "token") {
              clearAdminToken();
            }
            if (!status.authenticated) {
              const nextEpoch = advanceAuthEpoch(authCoordRef.current!);
              setAuthEpoch(nextEpoch);
            }
            setAuthStatus(status);
          })
          .catch(() => {
            if (!shouldApply403RefreshResult(authCoordRef.current!, capturedEpoch)) {
              return;
            }
            const nextEpoch = advanceAuthEpoch(authCoordRef.current!);
            setAuthEpoch(nextEpoch);
            clearAdminToken();
            setAuthStatus((prev) =>
              prev
                ? {
                    ...prev,
                    authenticated: false,
                    auth_method: null,
                    username: null,
                    can_setup_account: false,
                    must_change_password: false,
                  }
                : prev
            );
          });
        return;
      }
      if (!authCoordRef.current!.mounted) {
        return;
      }
      onNotify(err instanceof Error ? err.message : fallback, true);
    },
    [onNotify]
  );

  // 透传给子分区的错误回调绑定当前渲染代次，彻底隔离旧会话迟到 401/403
  const childAuthErrorHandler = useCallback(
    (err: unknown, fallback: string) => {
      handleBackgroundAuthError(err, fallback, authEpoch);
    },
    [handleBackgroundAuthError, authEpoch]
  );

  const applyAiSettings = useCallback((cfg: AISettingsResponse) => {
    aiTestSeqRef.current += 1;
    setAiSettings(cfg);
    setAiEnabled(cfg.enabled);
    setAiBaseUrl(cfg.base_url);
    setAiModel(cfg.model);
    setAiTimeout(String(cfg.timeout_seconds));
    setAiJsonMode(cfg.json_mode ?? "auto");
    setAiMaxCallsPerRound(String(cfg.max_calls_per_round ?? 20));
    setAiMaxCallsPerDay(String(cfg.max_calls_per_day ?? 200));
    setAiApiKeyInput("");
    setAiApiKeyTarget(null);
    setAiKeyAutoClearedNotice(null);
    setAiClearKey(false);
    setCustomPresetFocused(false);
    setAiTesting(false);
    setAiTestResult(null);
  }, []);

  const loadAiUsage = useCallback(async (signal?: AbortSignal) => {
    setAiUsageLoading(true);
    try {
      const res = await api.getAdminAIUsage(7, signal);
      if (!signal?.aborted) {
        setAiUsage(res);
      }
    } catch (err) {
      if (isAbortError(err)) return;
      // 与 AI 配置加载解耦：统计条失败静默处理，不干扰配置保存
    } finally {
      if (!signal?.aborted) {
        setAiUsageLoading(false);
      }
    }
  }, []);

  const loadAiSettings = useCallback(
    async (signal?: AbortSignal) => {
      const reqEpoch = authCoordRef.current!.authEpoch;
      setAiSettingsLoading(true);
      try {
        const aiRes = await api.getAISettings(signal);
        if (signal?.aborted) return;
        if (aiRes.source === "error") {
          // 配置读取异常或损坏：不以回退默认值覆盖当前表单草稿，并锁定常规保存/测试
          setAiSettings(aiRes);
          setAiSettingsLoaded(false);
          setAiSaveReadbackError(false);
          setAiForceOverwrite(false);
          setAiSettingsLoadError(
            "读取数据库中的 AI 配置时发生异常或内容损坏，系统已自动安全降级为纯规则模式（已禁用 AI 调用）。为防误覆盖，已锁定保存与测试；请重试加载或确认后显式覆盖。"
          );
          return;
        }
        applyAiSettings(aiRes);
        setAiSettingsLoaded(true);
        setAiSettingsLoadError(null);
        setAiSaveReadbackError(false);
        setAiForceOverwrite(false);
      } catch (err) {
        if (isAbortError(err)) return;
        const msg = err instanceof Error ? err.message : "加载 AI 配置失败";
        setAiSettingsLoaded(false);
        setAiSaveReadbackError(false);
        setAiForceOverwrite(false);
        setAiSettingsLoadError(`加载 AI 配置失败：${msg}。为防止使用默认值误覆盖服务端配置，已锁定保存与测试，请点击「重新加载配置」。`);
        handleBackgroundAuthError(err, "加载 AI 配置失败", reqEpoch);
      } finally {
        if (!signal?.aborted) {
          setAiSettingsLoading(false);
        }
      }
    },
    [applyAiSettings, handleBackgroundAuthError]
  );

  const applyRssSyncSettings = useCallback((cfg: RssSyncSettingsResponse) => {
    setRssSyncSettings(cfg);
    setRssSyncEnabled(Boolean(cfg.enabled));
    setRssSyncInterval(String(cfg.interval_seconds));
  }, []);

  const isRssSyncReqStillCurrent = useCallback((reqSeq: number, reqEpoch: number): boolean => {
    return isRssSyncOpCurrent(authCoordRef.current!, rssSyncReqSeqRef.current, reqSeq, reqEpoch);
  }, []);

  const loadRssSyncSettings = useCallback(
    async (signal?: AbortSignal) => {
      const reqEpoch = authCoordRef.current!.authEpoch;
      const reqSeq = ++rssSyncReqSeqRef.current;
      updateRssSyncOp(beginRssSyncOp("loading", reqSeq, reqEpoch));
      setRssSyncLoadError(null);
      setRssSyncLoadErrorCode(null);
      try {
        const cfg = await api.getAdminRssSyncSettings(signal);
        if (signal?.aborted || !isRssSyncReqStillCurrent(reqSeq, reqEpoch)) {
          return;
        }
        applyRssSyncSettings(cfg);
        setRssSyncLoaded(true);
        setRssSyncLoadError(null);
        setRssSyncLoadErrorCode(null);
      } catch (err) {
        if (isAbortError(err) || signal?.aborted || !isRssSyncReqStillCurrent(reqSeq, reqEpoch)) {
          return;
        }
        const msg = err instanceof Error ? err.message : "加载定时采集设置失败";
        const errCode = err instanceof ApiError ? (err.errorCode ?? null) : null;
        setRssSyncLoaded(false);
        setRssSyncLoadErrorCode(errCode);
        setRssSyncLoadError(
          errCode === "config_corrupted"
            ? `加载定时采集设置失败：${msg}。数据库中的配置记录已损坏，已锁定修改，请点击「重试加载」或在确认后「恢复默认配置」。`
            : `加载定时采集设置失败：${msg}。服务端或数据库暂时不可用，已锁定修改以保护现有配置，请稍后点击「重试加载」。`
        );
        handleBackgroundAuthError(err, "加载定时采集设置失败", reqEpoch);
      } finally {
        if (!signal?.aborted && authCoordRef.current!.mounted) {
          updateRssSyncOp((cur) => finishRssSyncOp(cur, reqSeq, reqEpoch));
        }
      }
    },
    [applyRssSyncSettings, handleBackgroundAuthError, isRssSyncReqStillCurrent, updateRssSyncOp]
  );

  const applyRuntimeSettings = useCallback((cfg: AdminRuntimeSettingsResponse) => {
    setRuntimeSettings(cfg);
    setRuntimeMedianWindow(String(cfg.median_window_days));
    setRuntimeRssUrl(cfg.rss_url);
    setRuntimeTimezone(cfg.display_timezone);
    setRuntimeSessionTtl(String(cfg.session_ttl_hours));
  }, []);

  const isRuntimeReqStillCurrent = useCallback((reqSeq: number, reqEpoch: number): boolean => {
    return isAdminSettingsOpCurrent(
      authCoordRef.current!,
      runtimeReqSeqRef.current,
      reqSeq,
      reqEpoch
    );
  }, []);

  const loadRuntimeSettings = useCallback(
    async (signal?: AbortSignal) => {
      const reqEpoch = authCoordRef.current!.authEpoch;
      const reqSeq = ++runtimeReqSeqRef.current;
      updateRuntimeOp(beginAdminSettingsOp("loading", reqSeq, reqEpoch));
      setRuntimeLoadError(null);
      setRuntimeLoadErrorCode(null);
      try {
        const cfg = await api.getAdminRuntimeSettings(signal);
        if (signal?.aborted || !isRuntimeReqStillCurrent(reqSeq, reqEpoch)) {
          return;
        }
        applyRuntimeSettings(cfg);
        setRuntimeLoaded(true);
        setRuntimeLoadError(null);
        setRuntimeLoadErrorCode(null);
      } catch (err) {
        if (isAbortError(err) || signal?.aborted || !isRuntimeReqStillCurrent(reqSeq, reqEpoch)) {
          return;
        }
        const msg = err instanceof Error ? err.message : "加载系统运行参数失败";
        const errCode = err instanceof ApiError ? (err.errorCode ?? null) : null;
        setRuntimeLoaded(false);
        setRuntimeLoadErrorCode(errCode);
        setRuntimeLoadError(
          errCode === "config_corrupted"
            ? `加载系统运行参数失败：${msg}。数据库中的配置记录已损坏，已锁定修改，请点击「重试加载」或在确认后「恢复默认配置」。`
            : `加载系统运行参数失败：${msg}。服务端或数据库暂时不可用，已锁定修改以保护现有配置，请稍后点击「重试加载」。`
        );
        handleBackgroundAuthError(err, "加载系统运行参数失败", reqEpoch);
      } finally {
        if (!signal?.aborted && authCoordRef.current!.mounted) {
          updateRuntimeOp((cur) => finishAdminSettingsOp(cur, reqSeq, reqEpoch));
        }
      }
    },
    [applyRuntimeSettings, handleBackgroundAuthError, isRuntimeReqStillCurrent, updateRuntimeOp]
  );

  const loadAdminData = useCallback(async (signal?: AbortSignal) => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    void loadAiUsage(signal);
    const aiPromise = loadAiSettings(signal);
    const rssSyncPromise = loadRssSyncSettings(signal);
    const runtimePromise = loadRuntimeSettings(signal);
    try {
      const [vendorsRes, opsRes] = await Promise.all([
        api.getAdminVendors(signal),
        api.getAdminOpsStatus({ signal }),
      ]);
      if (signal?.aborted) return;
      setVendors(vendorsRes.vendors);
      setSelectedVendorId((cur) => {
        if (cur && vendorsRes.vendors.some((v) => v.vendor_id === cur)) {
          return cur;
        }
        return vendorsRes.vendors[0]?.vendor_id ?? null;
      });
      onSyncOpStateObserved(opsRes.sync);
      if (!reparsePendingOpIdRef.current) {
        if (opsRes.reparse.running) {
          setReparsePending(true);
          setReparseTrackUnmatched(false);
          setReparsePendingNotice(
            "服务端已有历史重解析任务正在后台执行中，结果待确认。请勿重复提交，点击「刷新状态」查看最新进度。"
          );
        } else {
          setReparsePending(false);
          setReparseTrackUnmatched(false);
          setReparsePendingNotice(null);
        }
      }
    } catch (err) {
      if (isAbortError(err)) return;
      handleBackgroundAuthError(err, "加载管理后台数据失败", reqEpoch);
    }
    await Promise.all([aiPromise, rssSyncPromise, runtimePromise]);
  }, [
    handleBackgroundAuthError,
    loadAiSettings,
    loadAiUsage,
    loadRssSyncSettings,
    loadRuntimeSettings,
    onSyncOpStateObserved,
  ]);

  const checkAuth = useCallback(async (signal?: AbortSignal) => {
    const coord = authCoordRef.current!;
    const { probeSeq, startEpoch } = beginAuthProbe(coord);
    setAuthLoading(true);
    setAuthError("");
    try {
      const hadStoredToken = Boolean(getAdminToken());
      let status = await api.getAdminAuthStatus(signal);
      if (signal?.aborted || !canApplyAuthProbeResult(coord, probeSeq, startEpoch)) {
        return;
      }
      if (!status.authenticated || status.auth_method !== "token") {
        clearAdminToken();
      }
      if (shouldRetryCheckAuthAfterClearingToken(hadStoredToken, status)) {
        status = await api.getAdminAuthStatus(signal);
        if (signal?.aborted || !canApplyAuthProbeResult(coord, probeSeq, startEpoch)) {
          return;
        }
        if (!status.authenticated || status.auth_method !== "token") {
          clearAdminToken();
        }
      }
      setAuthStatus(status);
      if (status.username) {
        setNewUsernameInput(status.username);
      }
      if (status.authenticated && !(status.must_change_password && status.auth_method === "session")) {
        await loadAdminData(signal);
      }
    } catch (err) {
      if (isAbortError(err) || !canApplyAuthProbeResult(coord, probeSeq, startEpoch)) {
        return;
      }
      const msg = err instanceof Error ? err.message : "检查管理权限状态失败";
      setAuthStatus(null);
      setAuthError(msg);
      onNotify(msg, true);
    } finally {
      if (!signal?.aborted && canClearAuthLoading(coord, probeSeq)) {
        setAuthLoading(false);
      }
    }
  }, [loadAdminData, onNotify]);

  useEffect(() => {
    const coord = authCoordRef.current!;
    const mountedEpoch = markAuthCoordinatorMounted(coord);
    setAuthEpoch(mountedEpoch);
    const controller = new AbortController();
    void checkAuth(controller.signal);
    return () => {
      controller.abort();
      unmountAuthCoordinator(coord);
    };
  }, [checkAuth]);

  const completeAuthAction = useCallback((action: AuthActionKind): number | null => {
    const coord = authCoordRef.current!;
    const nextEpoch = finishAuthAction(coord, action);
    if (nextEpoch !== null && coord.mounted) {
      setAuthEpoch(nextEpoch);
      setAuthAction(null);
    }
    return nextEpoch;
  }, []);

  // 同步当前选中厂家到编辑草稿
  useEffect(() => {
    if (isCreatingVendor) return;
    if (!selectedVendorId) {
      setDraft(emptyVendorDraft());
      return;
    }
    const found = vendors.find((v) => v.vendor_id === selectedVendorId);
    if (found) {
      setDraft(vendorToEditable(found));
    }
  }, [selectedVendorId, vendors, isCreatingVendor]);

  const filteredVendors = useMemo(() => {
    const q = vendorSearch.trim().toLowerCase();
    if (!q) return vendors;
    return vendors.filter(
      (v) =>
        v.vendor_id.toLowerCase().includes(q) ||
        v.name.toLowerCase().includes(q) ||
        (v.display_name || "").toLowerCase().includes(q) ||
        v.aliases.some((a) => a.toLowerCase().includes(q))
    );
  }, [vendors, vendorSearch]);

  const handlePasswordLogin = async (e: FormEvent) => {
    e.preventDefault();
    const cleanedUser = usernameInput.trim();
    if (!cleanedUser) {
      setLoginError("请输入管理员用户名");
      return;
    }
    if (!passwordInput) {
      setLoginError("请输入管理员密码");
      return;
    }
    const coord = authCoordRef.current!;
    const actionEpoch = beginAuthAction(coord, "login");
    if (actionEpoch === null) return;
    setAuthEpoch(actionEpoch);
    setAuthAction("login");
    setLoginError("");
    try {
      const status = await api.loginAdmin(cleanedUser, passwordInput);
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      clearAdminToken();
      setPasswordInput("");
      setAuthStatus(status);
      if (status.username) {
        setNewUsernameInput(status.username);
      }
      // 先结束写操作推进至新稳定代次，再在新稳定代次下触发后台数据加载
      completeAuthAction("login");
      if (status.must_change_password) {
        setCurrentPassword("");
        setNewPassword("");
        setConfirmNewPassword("");
        setChangePwdError("");
        onNotify("首次登录请先修改初始密码");
      } else {
        void loadAdminData();
        onNotify("管理员登录成功");
      }
    } catch (err) {
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      setLoginError(err instanceof Error ? err.message : "登录失败，请检查用户名与密码");
    } finally {
      completeAuthAction("login");
    }
  };

  const handleTokenLogin = async (e: FormEvent) => {
    e.preventDefault();
    const cleaned = tokenInput.trim();
    if (!cleaned) {
      setLoginError("请输入管理员令牌");
      return;
    }
    const coord = authCoordRef.current!;
    const actionEpoch = beginAuthAction(coord, "login");
    if (actionEpoch === null) return;
    setAuthEpoch(actionEpoch);
    setAuthAction("login");
    setLoginError("");
    try {
      await api.verifyAdminToken(cleaned);
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      setAdminToken(cleaned);
      setTokenInput("");
      const status = await api.getAdminAuthStatus();
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      setAuthStatus(status);
      if (status.username) {
        setNewUsernameInput(status.username);
      }
      completeAuthAction("login");
      if (status.authenticated && !(status.must_change_password && status.auth_method === "session")) {
        void loadAdminData();
      }
      onNotify("管理员令牌验证成功");
    } catch (err) {
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      setLoginError(err instanceof Error ? err.message : "令牌验证失败");
    } finally {
      completeAuthAction("login");
    }
  };

  const handleLogout = async () => {
    const coord = authCoordRef.current!;
    const actionEpoch = beginAuthAction(coord, "logout");
    if (actionEpoch === null) return;
    setAuthEpoch(actionEpoch);
    setAuthAction("logout");
    try {
      await api.logoutAdmin();
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      clearAdminToken();
      const status = await api.getAdminAuthStatus();
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      if (status.authenticated && status.auth_method !== "local_bypass") {
        setAuthStatus(status);
        onNotify("退出登录失败，请重试", true);
        return;
      }
      setAuthStatus(status);
      setAiTestResult(null);
      rssSyncReqSeqRef.current += 1;
      updateRssSyncOp(createIdleRssSyncOpState());
      setRssSyncLoaded(false);
      setRssSyncLoadError(null);
      runtimeReqSeqRef.current += 1;
      updateRuntimeOp(createIdleAdminSettingsOpState());
      setRuntimeLoaded(false);
      setRuntimeLoadError(null);
      setDigestSettingsSummary(null);
      setPasswordInput("");
      setTokenInput("");
      setCurrentPassword("");
      setNewPassword("");
      setConfirmNewPassword("");
      setChangePwdError("");
      onNotify("已退出管理员登录");
    } catch (err) {
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      const msg = err instanceof Error ? err.message : "退出登录失败，请重试";
      onNotify(`退出登录失败：${msg}`, true);
    } finally {
      completeAuthAction("logout");
    }
  };

  const handleSetupAdminAccount = async (e: FormEvent) => {
    e.preventDefault();
    setSetupError("");
    const cleanedUser = setupUsername.trim();
    if (cleanedUser.length < 3 || cleanedUser.length > 64 || !/^[A-Za-z0-9_.@-]{3,64}$/.test(cleanedUser)) {
      setSetupError("用户名须为 3~64 位，仅允许字母、数字、_、-、.、@");
      return;
    }
    const pwdCodePoints = Array.from(setupPassword).length;
    if (pwdCodePoints < 8 || pwdCodePoints > 128 || !setupPassword.trim()) {
      setSetupError("密码须为 8~128 位且不能仅包含空白字符");
      return;
    }
    if (setupPassword !== setupConfirmPassword) {
      setSetupError("两次输入的密码不一致");
      return;
    }
    const coord = authCoordRef.current!;
    const actionEpoch = beginAuthAction(coord, "setup");
    if (actionEpoch === null) return;
    setAuthEpoch(actionEpoch);
    setAuthAction("setup");
    try {
      const nextStatus = await api.setupAdminAccount(cleanedUser, setupPassword);
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      clearAdminToken();
      const syncedStatus =
        nextStatus.auth_method === "token"
          ? await api.getAdminAuthStatus().catch(() => ({
              ...nextStatus,
              auth_method: "session" as const,
            }))
          : nextStatus;
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      setAuthStatus(syncedStatus);
      if (syncedStatus.username) {
        setNewUsernameInput(syncedStatus.username);
      }
      setSetupPassword("");
      setSetupConfirmPassword("");
      setSetupError("");
      onNotify(`管理员账号「${syncedStatus.username || cleanedUser}」已创建并自动保持登录`);
    } catch (err) {
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      const msg = err instanceof Error ? err.message : "初始化管理员账号失败";
      setSetupError(msg);
      if (err instanceof ApiError && err.status === 401) {
        clearAdminToken();
        setAuthStatus((prev) =>
          prev
            ? {
                ...prev,
                authenticated: false,
                auth_method: null,
                username: null,
                can_setup_account: false,
                must_change_password: false,
              }
            : prev
        );
        onNotify("管理员登录状态已失效，请重新登录", true);
      } else if (err instanceof ApiError && err.status === 403) {
        onNotify(msg, true);
        try {
          const refreshed = await api.getAdminAuthStatus();
          if (isAuthActionStillCurrent(coord, actionEpoch)) {
            if (!refreshed.authenticated || refreshed.auth_method !== "token") {
              clearAdminToken();
            }
            setAuthStatus(refreshed);
          }
        } catch {
          // 保留错误提示
        }
      } else {
        onNotify(msg, true);
      }
    } finally {
      completeAuthAction("setup");
    }
  };

  const handleChangeAdminPassword = async (e: FormEvent) => {
    e.preventDefault();
    setChangePwdError("");
    const isTokenAuth = authStatus?.auth_method === "token";
    const wasForcedFirstChange = Boolean(authStatus?.must_change_password && authStatus?.auth_method === "session");
    const trimmedNewUser = newUsernameInput.trim();
    if (
      trimmedNewUser &&
      (trimmedNewUser.length < 3 ||
        trimmedNewUser.length > 64 ||
        !/^[A-Za-z0-9_.@-]{3,64}$/.test(trimmedNewUser))
    ) {
      setChangePwdError("用户名须为 3~64 位，仅允许字母、数字、_、-、.、@");
      return;
    }
    if (!isTokenAuth && !currentPassword) {
      setChangePwdError(wasForcedFirstChange ? "请输入当前初始密码" : "请输入当前密码");
      return;
    }
    const newPwdCodePoints = Array.from(newPassword).length;
    if (newPwdCodePoints < 8 || newPwdCodePoints > 128 || !newPassword.trim()) {
      setChangePwdError("新密码须为 8~128 位且不能仅包含空白字符");
      return;
    }
    if (wasForcedFirstChange && newPassword === currentPassword) {
      setChangePwdError("新密码不能与初始密码相同，请设置新的密码");
      return;
    }
    if (newPassword !== confirmNewPassword) {
      setChangePwdError("两次输入的新密码不一致");
      return;
    }
    const coord = authCoordRef.current!;
    const actionEpoch = beginAuthAction(coord, "change-password");
    if (actionEpoch === null) return;
    setAuthEpoch(actionEpoch);
    setAuthAction("change-password");
    try {
      const payload = {
        ...(isTokenAuth ? {} : { current_password: currentPassword }),
        new_password: newPassword,
        ...(trimmedNewUser ? { new_username: trimmedNewUser } : {}),
      };
      const nextStatus = await api.changeAdminPassword(payload);
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      setAuthStatus(nextStatus);
      if (nextStatus.username) {
        setNewUsernameInput(nextStatus.username);
      }
      setCurrentPassword("");
      setNewPassword("");
      setConfirmNewPassword("");
      setChangePwdError("");
      // 先结束写操作推进稳定代次，彻底隔离改密过渡期发出的旧 Cookie 后台请求
      completeAuthAction("change-password");
      if (wasForcedFirstChange && !nextStatus.must_change_password) {
        void loadAdminData();
        onNotify(`安全设置已完成（账号：${nextStatus.username || trimmedNewUser || "admin"}），已进入管理后台`);
      } else {
        onNotify("管理员账号密码已更新，其他设备的登录会话已全部退出");
      }
    } catch (err) {
      if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
      const msg = err instanceof Error ? err.message : "修改管理员密码失败";

      // P1-4 收尾：Token 轮换失效后后端回退 Session 返回 422 时，自动清理旧令牌并切换为账号密码改密表单，保留新密码草稿
      if (isTokenAuth && err instanceof ApiError && err.status === 422) {
        if (err.message.includes("当前密码")) {
          clearAdminToken();
        }
        let refreshed: AdminAuthStatus | null = null;
        try {
          refreshed = await api.getAdminAuthStatus();
        } catch {
          refreshed = null;
        }
        if (!isAuthActionStillCurrent(coord, actionEpoch)) return;
        const resolution = resolveChangePassword422Fallback({
          wasTokenAuth: true,
          errorStatus: err.status,
          errorMessage: msg,
          refreshedStatus: refreshed,
        });
        if (resolution.kind === "switched_to_session" && refreshed) {
          clearAdminToken();
          setAuthStatus(refreshed);
          setChangePwdError(resolution.message);
          onNotify(resolution.message, true);
          return;
        }
        if (resolution.kind === "lost_auth" && refreshed) {
          clearAdminToken();
          setAuthStatus(refreshed);
          setChangePwdError(resolution.message);
          onNotify(resolution.message, true);
          return;
        }
        setChangePwdError(resolution.message);
        onNotify(resolution.message, true);
        return;
      }

      setChangePwdError(msg);
      if (
        err instanceof ApiError &&
        err.status === 401 &&
        !isTokenAuth &&
        err.message.includes("当前密码")
      ) {
        // 当前密码错误仅在表单内提示，不强制踢出当前已登录会话
        onNotify(msg, true);
      } else if (err instanceof ApiError && err.status === 401) {
        clearAdminToken();
        setAuthStatus((prev) =>
          prev
            ? {
                ...prev,
                authenticated: false,
                auth_method: null,
                username: null,
                can_setup_account: false,
                must_change_password: false,
              }
            : prev
        );
        onNotify("管理员登录状态已失效，请重新登录", true);
      } else if (err instanceof ApiError && err.status === 403) {
        onNotify(msg, true);
        try {
          const refreshed = await api.getAdminAuthStatus();
          if (isAuthActionStillCurrent(coord, actionEpoch)) {
            if (!refreshed.authenticated || refreshed.auth_method !== "token") {
              clearAdminToken();
            }
            setAuthStatus(refreshed);
          }
        } catch {
          // 保留错误提示
        }
      } else {
        onNotify(msg, true);
      }
    } finally {
      completeAuthAction("change-password");
    }
  };

  // ==================== AI 配置操作 ====================

  const baseUrlInspection = useMemo(() => inspectAiBaseUrl(aiBaseUrl), [aiBaseUrl]);
  const hasValidBaseUrl = Boolean(baseUrlInspection.normalized && !baseUrlInspection.error);
  const matchedPreset = useMemo(() => matchProviderPreset(aiBaseUrl), [aiBaseUrl]);
  const activePreset = useMemo(() => {
    if (baseUrlInspection.error) return null;
    if (!customPresetFocused) return matchedPreset;
    return AI_PROVIDER_PRESETS.find((p) => p.isCustom) || matchedPreset;
  }, [baseUrlInspection.error, customPresetFocused, matchedPreset]);

  const isProviderSwitched = useMemo(() => {
    if (!aiSettings?.has_api_key || !aiSettings.base_url) return false;
    if (aiApiKeyInput.trim() || aiClearKey) return false;
    const curNorm = baseUrlInspection.normalized;
    const savedNorm = normalizeAiBaseUrlForMatch(aiSettings.base_url);
    return Boolean(curNorm && savedNorm && curNorm !== savedNorm);
  }, [aiSettings, aiApiKeyInput, aiClearKey, baseUrlInspection.normalized]);

  const isReasoningModelHint = useMemo(() => isLikelyReasoningModel(aiModel), [aiModel]);

  const invalidatePendingAiTest = () => {
    aiTestSeqRef.current += 1;
    setAiTesting(false);
    setAiTestResult(null);
  };

  const applyBaseUrlDraftChange = (nextRawUrl: string) => {
    const prevNorm = normalizeAiBaseUrlForMatch(aiBaseUrl);
    const nextNorm = normalizeAiBaseUrlForMatch(nextRawUrl);
    const targetChanged = prevNorm !== nextNorm;

    setAiBaseUrl(nextRawUrl);

    if (targetChanged) {
      invalidatePendingAiTest();
      // 双保险：只要草稿 Key 非空且绑定目标与新规范化目标不一致（含原目标为空/无效），一律清空并提示重填
      if (aiApiKeyInput.trim() && nextNorm !== aiApiKeyTarget) {
        setAiApiKeyInput("");
        setAiApiKeyTarget(null);
        setAiKeyAutoClearedNotice(
          "已切换服务商目标，已自动清空原 API Key 输入，请填写新服务商的 API Key"
        );
      }
    }
  };

  const applyModelDraftChange = (nextModel: string) => {
    if (nextModel !== aiModel) {
      invalidatePendingAiTest();
    }
    setAiModel(nextModel);
  };

  const handleSelectPreset = (preset: AIProviderPreset) => {
    if (preset.isCustom) {
      setCustomPresetFocused(true);
      return;
    }
    setCustomPresetFocused(false);
    applyBaseUrlDraftChange(preset.baseUrl);
    applyModelDraftChange(preset.defaultModel);
    invalidatePendingAiTest();
  };

  const ensureDraftKeyBoundToTarget = (): boolean => {
    if (!aiApiKeyInput.trim()) return true;
    if (!hasValidBaseUrl || aiApiKeyTarget !== baseUrlInspection.normalized) {
      onNotify("API Key 与当前服务商地址未绑定，请重新填写当前服务商的 API Key", true);
      return false;
    }
    return true;
  };

  const handleSaveAi = async (e: FormEvent) => {
    e.preventDefault();
    const canOverwriteBroken = aiSettings?.source === "error" && !aiSaveReadbackError && aiForceOverwrite;
    if (!aiSettingsLoaded && !canOverwriteBroken) {
      onNotify("AI 配置尚未成功加载，已禁止保存覆盖，请先重新加载配置", true);
      return;
    }
    if (!ensureDraftKeyBoundToTarget()) {
      return;
    }
    const timeoutNum = Number(aiTimeout);
    if (!Number.isFinite(timeoutNum) || timeoutNum < 3 || timeoutNum > 60) {
      onNotify("超时时间需为 3~60 之间的数字", true);
      return;
    }
    const maxRoundNum = Number(aiMaxCallsPerRound);
    if (!Number.isInteger(maxRoundNum) || maxRoundNum < 0 || maxRoundNum > 500) {
      onNotify("单轮调用上限需为 0~500 之间的整数（0 表示不限）", true);
      return;
    }
    const maxDayNum = Number(aiMaxCallsPerDay);
    if (!Number.isInteger(maxDayNum) || maxDayNum < 0 || maxDayNum > 50000) {
      onNotify("每日调用上限需为 0~50000 之间的整数（0 表示不限）", true);
      return;
    }
    const reqEpoch = authCoordRef.current!.authEpoch;
    setAiSaving(true);
    try {
      const updated = await api.updateAISettings({
        enabled: aiEnabled,
        base_url: aiBaseUrl.trim(),
        api_key: aiApiKeyInput.trim() ? aiApiKeyInput.trim() : null,
        clear_api_key: aiClearKey,
        model: aiModel.trim(),
        timeout_seconds: timeoutNum,
        json_mode: aiJsonMode,
        max_calls_per_round: maxRoundNum,
        max_calls_per_day: maxDayNum,
      });
      if (updated.source === "error") {
        // 写入已提交，但读回校验失败：保留当前表单草稿与 API Key 输入，禁止清空或误报生效，且不展示「覆盖损坏配置」入口
        setAiSettings(updated);
        setAiSettingsLoaded(false);
        setAiSaveReadbackError(true);
        setAiForceOverwrite(false);
        setAiSettingsLoadError(
          "AI 配置写入已提交，但读回校验失败，当前生效状态待确认。为防草稿丢失已保留当前输入，请点击「重新加载配置」核对。"
        );
        onNotify("写入已提交，但读回校验失败，当前生效状态待确认，请点击「重新加载配置」核对", true);
        return;
      }
      applyAiSettings(updated);
      setAiSettingsLoaded(true);
      setAiSettingsLoadError(null);
      setAiSaveReadbackError(false);
      setAiForceOverwrite(false);
      void loadAiUsage();
      onNotify("AI API 配置已保存并实时生效");
      onDataChanged();
    } catch (err) {
      handleBackgroundAuthError(err, "保存 AI 配置失败", reqEpoch);
    } finally {
      setAiSaving(false);
    }
  };

  const handleTestAi = async () => {
    const canOverwriteBroken = aiSettings?.source === "error" && !aiSaveReadbackError && aiForceOverwrite;
    if (!aiSettingsLoaded && !canOverwriteBroken) {
      onNotify("AI 配置尚未成功加载，已禁止连通性测试，请先重新加载配置", true);
      return;
    }
    if (!ensureDraftKeyBoundToTarget()) {
      return;
    }
    const reqEpoch = authCoordRef.current!.authEpoch;
    const seq = ++aiTestSeqRef.current;
    const timeoutNum = Number(aiTimeout);
    setAiTesting(true);
    setAiTestResult(null);
    try {
      const res = await api.testAISettings({
        base_url: aiBaseUrl.trim() || undefined,
        api_key: aiApiKeyInput.trim() || undefined,
        model: aiModel.trim() || undefined,
        timeout_seconds: Number.isFinite(timeoutNum) ? timeoutNum : undefined,
      });
      if (aiTestSeqRef.current === seq) {
        setAiTestResult(res);
      }
    } catch (err) {
      if (aiTestSeqRef.current === seq) {
        handleBackgroundAuthError(err, "AI 连通性测试失败", reqEpoch);
      }
    } finally {
      if (aiTestSeqRef.current === seq) {
        setAiTesting(false);
      }
    }
  };

  // ==================== 厂家词典操作 ====================

  const handleStartCreateVendor = () => {
    setIsCreatingVendor(true);
    setConfirmDeleteId(null);
    setDraft(emptyVendorDraft());
  };

  const handleSelectVendor = (vendorId: string) => {
    setIsCreatingVendor(false);
    setConfirmDeleteId(null);
    setSelectedVendorId(vendorId);
  };

  const handleQuickToggleVendor = async (v: AdminVendorConfig) => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    setTogglingVendorId(v.vendor_id);
    try {
      const res = await api.updateAdminVendor(v.vendor_id, {
        name: v.name,
        display_name: v.display_name,
        priority: v.priority,
        enabled: !v.enabled,
        aliases: v.aliases,
        skus: v.skus,
      });
      setVendors((prev) =>
        prev.map((item) =>
          item.vendor_id === v.vendor_id ? res.vendor : item
        )
      );
      onNotify(
        `已${res.vendor.enabled ? "启用" : "停用"}厂家 ${res.vendor.name}`
      );
      onDataChanged();
    } catch (err) {
      handleBackgroundAuthError(err, "切换厂家状态失败", reqEpoch);
    } finally {
      setTogglingVendorId(null);
    }
  };

  const handleAddSkuRow = () => {
    const prefix = draft.vendor_id.trim() || "vendor";
    setDraft((prev) => ({
      ...prev,
      skus: [
        ...prev.skus,
        {
          sku_key: `${prefix}:`,
          label: "",
          region: "",
          default_renew_price: "",
          default_renew_currency: "USD",
          default_billing_cycle: "yearly",
          patternsText: "",
          standalonePatternsText: "",
          negativePatternsText: "",
        },
      ],
    }));
  };

  const handleUpdateSkuField = (
    idx: number,
    field: keyof EditableSku,
    value: string
  ) => {
    setDraft((prev) => ({
      ...prev,
      skus: prev.skus.map((s, i) => (i === idx ? { ...s, [field]: value } : s)),
    }));
  };

  const handleRemoveSkuRow = (idx: number) => {
    setDraft((prev) => ({
      ...prev,
      skus: prev.skus.filter((_, i) => i !== idx),
    }));
  };

  const handleSaveVendor = async (e: FormEvent) => {
    e.preventDefault();
    const vid = draft.vendor_id.trim();
    const name = draft.name.trim();
    if (!vid || !name) {
      onNotify("厂家 ID 与厂家名称不能为空", true);
      return;
    }

    const aliases = splitAliases(draft.aliasesText);
    const skus = editableToSkus(draft.skus);

    const reqEpoch = authCoordRef.current!.authEpoch;
    setVendorSaving(true);
    try {
      if (isCreatingVendor) {
        const res = await api.createAdminVendor({
          vendor_id: vid,
          name,
          display_name: draft.display_name.trim() || name,
          priority: draft.priority,
          enabled: draft.enabled,
          aliases,
          skus,
        });
        const listRes = await api.getAdminVendors();
        setVendors(listRes.vendors);
        setIsCreatingVendor(false);
        setSelectedVendorId(res.vendor.vendor_id);
        onNotify(`已新增厂家「${res.vendor.name}」，可点击「执行历史重解析」回刷历史帖子`);
      } else {
        const res = await api.updateAdminVendor(vid, {
          name,
          display_name: draft.display_name.trim() || name,
          priority: draft.priority,
          enabled: draft.enabled,
          aliases,
          skus,
        });
        const listRes = await api.getAdminVendors();
        setVendors(listRes.vendors);
        setSelectedVendorId(res.vendor.vendor_id);
        onNotify(`已保存厂家「${res.vendor.name}」配置（含 ${res.vendor.skus.length} 个机型）`);
      }
      onDataChanged();
    } catch (err) {
      handleBackgroundAuthError(err, "保存厂家配置失败", reqEpoch);
    } finally {
      setVendorSaving(false);
    }
  };

  const handleDeleteVendor = async (vendorId: string) => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    setVendorSaving(true);
    try {
      await api.deleteAdminVendor(vendorId);
      const listRes = await api.getAdminVendors();
      setVendors(listRes.vendors);
      setConfirmDeleteId(null);
      setIsCreatingVendor(false);
      setSelectedVendorId(listRes.vendors[0]?.vendor_id ?? null);
      onNotify(`已删除厂家 ${vendorId}`);
      onDataChanged();
    } catch (err) {
      handleBackgroundAuthError(err, "删除厂家失败", reqEpoch);
    } finally {
      setVendorSaving(false);
    }
  };

  const handleResetDefaults = async (mode: "merge" | "replace") => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    setResetBusy(true);
    try {
      const res = await api.resetAdminVendors(mode);
      setVendors(res.vendors);
      setResetMenuOpen(false);
      setIsCreatingVendor(false);
      if (res.vendors.length > 0) {
        setSelectedVendorId(res.vendors[0].vendor_id);
      }
      onNotify(
        mode === "merge"
          ? `已补充缺失的默认厂家（新增 ${res.affected} 家）`
          : `已全量重置为系统默认词典（共 ${res.vendors.length} 家）`
      );
      onDataChanged();
    } catch (err) {
      handleBackgroundAuthError(err, "恢复默认词典失败", reqEpoch);
    } finally {
      setResetBusy(false);
    }
  };

  // ==================== 运维操作 ====================

  const handleSyncRss = () => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    void onSyncRss((err, fallback) => handleBackgroundAuthError(err, fallback, reqEpoch));
  };

  const handleSaveRssSyncSettings = async (e: FormEvent) => {
    e.preventDefault();
    const reqEpoch = authCoordRef.current!.authEpoch;
    if (
      !rssSyncLoaded ||
      rssSyncLoading ||
      rssSyncSaving ||
      rssSyncResetting ||
      getEffectiveRssSyncOp(rssSyncOpRef.current, reqEpoch) !== null
    ) {
      return;
    }
    const trimmed = rssSyncInterval.trim();
    const parsed = Number(trimmed);
    if (!trimmed || !Number.isInteger(parsed) || parsed < 30 || parsed > 86400) {
      onNotify("采集间隔必须是 30 ~ 86400 之间的整数秒", true);
      return;
    }
    const reqSeq = ++rssSyncReqSeqRef.current;
    updateRssSyncOp(beginRssSyncOp("saving", reqSeq, reqEpoch));
    try {
      const saved = await api.updateAdminRssSyncSettings({
        enabled: rssSyncEnabled,
        interval_seconds: parsed,
      });
      if (!isRssSyncReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      applyRssSyncSettings(saved);
      setRssSyncLoaded(true);
      setRssSyncLoadError(null);
      onDataChanged();
      if (!saved.enabled) {
        onNotify("已暂停定时自动采集");
      } else {
        const runner = saved.effective_runner ?? "unknown";
        if (runner === "none") {
          onNotify("配置已保存，但当前未检测到运行中的调度器，暂不会自动执行", true);
        } else if (runner === "unknown") {
          onNotify("配置已保存（运行状态暂未确认）");
        } else {
          onNotify(`已保存：每 ${saved.interval_seconds} 秒自动采集，调度器将热生效`);
        }
      }
    } catch (err) {
      if (!isRssSyncReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      handleBackgroundAuthError(err, "保存定时采集设置失败", reqEpoch);
    } finally {
      if (authCoordRef.current!.mounted) {
        updateRssSyncOp((cur) => finishRssSyncOp(cur, reqSeq, reqEpoch));
      }
    }
  };

  const handleResetRssSyncSettings = async (opts?: { forceFromError?: boolean }) => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    const allowFromError = Boolean(
      opts?.forceFromError && rssSyncLoadError && rssSyncLoadErrorCode === "config_corrupted"
    );
    if (
      (!rssSyncLoaded && !allowFromError) ||
      rssSyncLoading ||
      rssSyncSaving ||
      rssSyncResetting ||
      getEffectiveRssSyncOp(rssSyncOpRef.current, reqEpoch) !== null
    ) {
      return;
    }
    if (
      allowFromError &&
      !window.confirm("确认清空数据库中的异常 RSS 采集配置并恢复系统默认值吗？")
    ) {
      return;
    }
    const reqSeq = ++rssSyncReqSeqRef.current;
    updateRssSyncOp(beginRssSyncOp("resetting", reqSeq, reqEpoch));
    try {
      const reset = await api.resetAdminRssSyncSettings();
      if (!isRssSyncReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      applyRssSyncSettings(reset);
      setRssSyncLoaded(true);
      setRssSyncLoadError(null);
      setRssSyncLoadErrorCode(null);
      onDataChanged();
      const resetRunner = reset.effective_runner ?? "unknown";
      if (resetRunner === "none") {
        onNotify("已恢复默认配置，但当前未检测到运行中的调度器，暂不会自动执行", true);
      } else if (resetRunner === "unknown") {
        onNotify("已恢复默认配置（运行状态暂未确认）");
      } else {
        onNotify(`已恢复默认：每 ${reset.interval_seconds} 秒自动采集，调度器将热生效`);
      }
    } catch (err) {
      if (!isRssSyncReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      handleBackgroundAuthError(err, "恢复默认采集设置失败", reqEpoch);
    } finally {
      if (authCoordRef.current!.mounted) {
        updateRssSyncOp((cur) => finishRssSyncOp(cur, reqSeq, reqEpoch));
      }
    }
  };

  const handleQuickToggleRssSync = async (nextEnabled: boolean) => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    if (
      !rssSyncLoaded ||
      !rssSyncSettings ||
      rssSyncLoading ||
      rssSyncSaving ||
      rssSyncResetting ||
      getEffectiveRssSyncOp(rssSyncOpRef.current, reqEpoch) !== null
    ) {
      return;
    }
    const prevSavedInterval = String(rssSyncSettings.interval_seconds);
    const reqSeq = ++rssSyncReqSeqRef.current;
    updateRssSyncOp(beginRssSyncOp("saving", reqSeq, reqEpoch));
    try {
      const saved = await api.toggleAdminRssSyncEnabled(nextEnabled);
      if (!isRssSyncReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      // 仅更新已保存配置与启停开关，绝不覆盖用户下方表单中尚未保存的自定义采集间隔草稿
      setRssSyncSettings(saved);
      setRssSyncEnabled(Boolean(saved.enabled));
      setRssSyncInterval((cur) =>
        cur.trim() === prevSavedInterval ? String(saved.interval_seconds) : cur
      );
      setRssSyncLoaded(true);
      setRssSyncLoadError(null);
      onDataChanged();
      if (!saved.enabled) {
        onNotify("已暂停定时自动采集");
      } else {
        const runner = saved.effective_runner ?? "unknown";
        if (runner === "none") {
          onNotify("配置已保存，但当前未检测到运行中的调度器，暂不会自动执行", true);
        } else if (runner === "unknown") {
          onNotify("配置已保存（运行状态暂未确认）");
        } else {
          onNotify(`已开启定时自动采集（每 ${saved.interval_seconds} 秒），调度器将热生效`);
        }
      }
    } catch (err) {
      if (!isRssSyncReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      handleBackgroundAuthError(err, "切换定时采集开关失败", reqEpoch);
    } finally {
      if (authCoordRef.current!.mounted) {
        updateRssSyncOp((cur) => finishRssSyncOp(cur, reqSeq, reqEpoch));
      }
    }
  };

  const handleRefreshRssRunnerStatus = async () => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    if (rssRunnerRefreshing || !rssSyncLoaded) {
      return;
    }
    const seq = ++rssRunnerRefreshSeqRef.current;
    setRssRunnerRefreshing(true);
    try {
      const latest = await api.getAdminRssSyncSettings();
      if (
        !authCoordRef.current!.mounted ||
        authCoordRef.current!.authEpoch !== reqEpoch ||
        rssRunnerRefreshSeqRef.current !== seq
      ) {
        return;
      }
      // 仅刷新调度器运行态元数据，绝不覆盖用户正在编辑的采集开关或间隔草稿
      setRssSyncSettings((prev) =>
        prev
          ? {
              ...prev,
              scheduler_enabled: latest.scheduler_enabled,
              effective_runner: latest.effective_runner,
              worker_alive: latest.worker_alive,
              worker_last_heartbeat_at: latest.worker_last_heartbeat_at,
              runtime_status_error: latest.runtime_status_error,
            }
          : latest
      );
    } catch (err) {
      if (
        !authCoordRef.current!.mounted ||
        authCoordRef.current!.authEpoch !== reqEpoch ||
        rssRunnerRefreshSeqRef.current !== seq
      ) {
        return;
      }
      // 刷新运行态失败时将执行器置为 unknown，绝不保留过时的绿标，也不覆盖用户草稿
      setRssSyncSettings((prev) =>
        prev
          ? {
              ...prev,
              effective_runner: "unknown",
              runtime_status_error: true,
            }
          : prev
      );
      handleBackgroundAuthError(err, "刷新调度器运行状态失败", reqEpoch);
    } finally {
      if (authCoordRef.current!.mounted && rssRunnerRefreshSeqRef.current === seq) {
        setRssRunnerRefreshing(false);
      }
    }
  };

  const handleSaveRuntimeSettings = async (e: FormEvent) => {
    e.preventDefault();
    const reqEpoch = authCoordRef.current!.authEpoch;
    if (
      !runtimeLoaded ||
      runtimeLoading ||
      runtimeSaving ||
      runtimeResetting ||
      getEffectiveAdminSettingsOp(runtimeOpRef.current, reqEpoch) !== null
    ) {
      return;
    }

    const windowTrimmed = runtimeMedianWindow.trim();
    const windowNum = Number(windowTrimmed);
    if (!windowTrimmed || !Number.isInteger(windowNum) || windowNum < 7 || windowNum > 365) {
      onNotify("行情中位数窗口天数须为 7 ~ 365 之间的整数", true);
      return;
    }

    const urlTrimmed = runtimeRssUrl.trim();
    if (!urlTrimmed || (!urlTrimmed.startsWith("http://") && !urlTrimmed.startsWith("https://"))) {
      onNotify("RSS 采集源地址须以 http:// 或 https:// 开头", true);
      return;
    }

    const tzTrimmed = runtimeTimezone.trim();
    if (!tzTrimmed) {
      onNotify("展示与日聚合时区不能为空", true);
      return;
    }

    const ttlTrimmed = runtimeSessionTtl.trim();
    const ttlNum = Number(ttlTrimmed);
    if (!ttlTrimmed || !Number.isInteger(ttlNum) || ttlNum < 1 || ttlNum > 2160) {
      onNotify("管理员登录有效期须为 1 ~ 2160 之间的整数小时", true);
      return;
    }

    const reqSeq = ++runtimeReqSeqRef.current;
    updateRuntimeOp(beginAdminSettingsOp("saving", reqSeq, reqEpoch));
    try {
      const saved = await api.updateAdminRuntimeSettings({
        median_window_days: windowNum,
        rss_url: urlTrimmed,
        display_timezone: tzTrimmed,
        session_ttl_hours: ttlNum,
      });
      if (!isRuntimeReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      applyRuntimeSettings(saved);
      setRuntimeLoaded(true);
      setRuntimeLoadError(null);
      onDataChanged();
      onNotify("系统运行参数已保存并实时热生效");
    } catch (err) {
      if (!isRuntimeReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      handleBackgroundAuthError(err, "保存系统运行参数失败", reqEpoch);
    } finally {
      if (authCoordRef.current!.mounted) {
        updateRuntimeOp((cur) => finishAdminSettingsOp(cur, reqSeq, reqEpoch));
      }
    }
  };

  const handleResetRuntimeSettings = async (opts?: { forceFromError?: boolean }) => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    const allowFromError = Boolean(
      opts?.forceFromError && runtimeLoadError && runtimeLoadErrorCode === "config_corrupted"
    );
    if (
      (!runtimeLoaded && !allowFromError) ||
      runtimeLoading ||
      runtimeSaving ||
      runtimeResetting ||
      getEffectiveAdminSettingsOp(runtimeOpRef.current, reqEpoch) !== null
    ) {
      return;
    }
    if (
      allowFromError &&
      !window.confirm("确认清空数据库中的异常系统运行参数并恢复系统默认值吗？")
    ) {
      return;
    }
    const reqSeq = ++runtimeReqSeqRef.current;
    updateRuntimeOp(beginAdminSettingsOp("resetting", reqSeq, reqEpoch));
    try {
      const reset = await api.resetAdminRuntimeSettings();
      if (!isRuntimeReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      applyRuntimeSettings(reset);
      setRuntimeLoaded(true);
      setRuntimeLoadError(null);
      onDataChanged();
      onNotify("系统运行参数已恢复默认并实时生效");
    } catch (err) {
      if (!isRuntimeReqStillCurrent(reqSeq, reqEpoch)) {
        return;
      }
      handleBackgroundAuthError(err, "恢复默认运行参数失败", reqEpoch);
    } finally {
      if (authCoordRef.current!.mounted) {
        updateRuntimeOp((cur) => finishAdminSettingsOp(cur, reqSeq, reqEpoch));
      }
    }
  };

  const handleCheckSyncStatus = () => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    void onCheckSyncStatus((err, fallback) => handleBackgroundAuthError(err, fallback, reqEpoch));
  };

  const handleClearReparsePending = () => {
    setReparsePending(false);
    setReparsePendingOpId(null);
    setReparseTrackUnmatched(false);
    setReparsePendingNotice(null);
    onDataChanged();
  };

  const executeReparse = async (opts: {
    allowLlm: boolean;
    isDemo?: number;
    scope?: ParserIssueScope;
    days?: number;
    vendor?: string | null;
    limit?: number;
  }) => {
    if (reparseBusy || reparsePending) return;
    const reqEpoch = authCoordRef.current!.authEpoch;
    const opId = generateOperationId("reparse");
    setReparseBusy(true);
    setReparsePendingNotice(null);
    setReparseTrackUnmatched(false);
    try {
      const res = await api.reparsePosts(opts.allowLlm, opts.isDemo ?? 0, opId, {
        scope: opts.scope ?? "all",
        days: opts.days ?? 0,
        vendor: opts.vendor || null,
        limit: opts.limit ?? 0,
      });
      setReparsePending(false);
      setReparsePendingOpId(null);
      setReparseTrackUnmatched(false);
      setLastReparse(res);
      setReparseFinishSeq((n) => n + 1);
      if (res.lease_lost) {
        onNotify("历史重解析任务租约已失效，已跳过陈旧写回，请重新点击执行重解析。", true);
      } else if (res.stale_catalog) {
        onNotify("重解析期间厂家词典发生变更，已自动跳过陈旧写回，请重新点击执行重解析。", true);
      } else {
        onNotify(
          `历史帖子重解析完成：处理 ${res.applied}/${res.total} 帖，有效交易 ${res.parsed_trades} 条，闭环 ${res.flip_pairs} 组。`
        );
      }
      void loadAiUsage();
      onDataChanged();
    } catch (err) {
      if (err instanceof ApiError && (err.isTimeout || err.status === 409)) {
        setReparsePending(true);
        setReparseTrackUnmatched(false);
        if (err.isTimeout) {
          setReparsePendingOpId(opId);
        } else {
          setReparsePendingOpId(null);
        }
        setReparsePendingNotice(
          err.status === 409
            ? "服务端已有历史重解析任务正在后台执行中，请勿重复提交，点击「刷新状态」核对最新进度。"
            : "历史重解析请求等待超时，后台任务可能仍在执行中，结果待确认。请勿重复提交，点击「刷新状态」核对本次提交的精确状态。"
        );
        onNotify(
          err.status === 409
            ? "已有历史重解析任务在后台执行中，请勿重复提交"
            : "历史重解析仍在后台执行，结果待确认，请勿重复提交"
        );
        return;
      }
      handleBackgroundAuthError(err, "历史重解析失败", reqEpoch);
    } finally {
      setReparseBusy(false);
    }
  };

  const handleReparse = async () => {
    const daysNum = Number(reparseDays);
    const limitNum = Number(reparseLimit);
    if (!Number.isInteger(daysNum) || daysNum < 0 || daysNum > 3650) {
      onNotify("时间窗天数需为 0~3650 的整数（0 表示全部）", true);
      return;
    }
    if (!Number.isInteger(limitNum) || limitNum < 0 || limitNum > 5000) {
      onNotify("条数上限需为 0~5000 的整数（0 表示不限）", true);
      return;
    }
    await executeReparse({
      allowLlm: reparseAllowLlm,
      isDemo: 0,
      scope: reparseScope,
      days: daysNum,
      vendor: reparseVendor || null,
      limit: limitNum,
    });
  };

  const handleCheckReparseStatus = async () => {
    if (reparseChecking) return;
    const reqEpoch = authCoordRef.current!.authEpoch;
    setReparseChecking(true);
    try {
      const targetOpId = reparsePendingOpIdRef.current;
      const ops = await api.getAdminOpsStatus({ reparseOpId: targetOpId });
      onSyncOpStateObserved(ops.sync);
      const op = ops.reparse;

      if (targetOpId) {
        const tracked = op.tracked;
        if (tracked && tracked.found) {
          if (tracked.running) {
            setReparsePending(true);
            setReparseTrackUnmatched(false);
            setReparsePendingNotice(
              "本次历史重解析任务仍在后台执行中，请勿重复提交，可稍后再次点击「刷新状态」。"
            );
            onNotify("本次历史重解析仍在后台执行中，请稍候再次刷新");
          } else {
            setReparsePending(false);
            setReparsePendingOpId(null);
            setReparseTrackUnmatched(false);
            setReparsePendingNotice(null);
            if (tracked.result && typeof tracked.result.total === "number") {
              setLastReparse(tracked.result as unknown as ReparseResponse);
            }
            setReparseFinishSeq((n) => n + 1);
            if (tracked.status === "ok") {
              onNotify(tracked.message || "本次历史重解析已完成");
            } else {
              onNotify(tracked.message || "本次历史重解析执行失败", true);
            }
            onDataChanged();
          }
        } else {
          setReparsePending(true);
          setReparseTrackUnmatched(true);
          const unmatchedMsg =
            "未查到该次提交的终态记录，请核对最新同步时间后决定是否重新发起。";
          setReparsePendingNotice(unmatchedMsg);
          onNotify(unmatchedMsg, true);
          onDataChanged();
        }
        return;
      }

      if (op.running) {
        setReparsePending(true);
        setReparseTrackUnmatched(false);
        setReparsePendingNotice(
          "历史重解析任务仍在后台执行中，请勿重复提交，可稍后再次点击「刷新状态」。"
        );
        onNotify("历史重解析仍在后台执行中，请稍候再次刷新");
      } else {
        setReparsePending(false);
        setReparseTrackUnmatched(false);
        setReparsePendingNotice(null);
        if (op.result && typeof op.result.total === "number") {
          setLastReparse(op.result as unknown as ReparseResponse);
        }
        setReparseFinishSeq((n) => n + 1);
        if (op.status === "ok") {
          onNotify(op.message || "历史重解析已完成");
        } else if (op.status === "error") {
          onNotify(op.message || "最近一次历史重解析失败", true);
        } else {
          onNotify("当前无进行中的历史重解析任务");
        }
        onDataChanged();
      }
    } catch (err) {
      handleBackgroundAuthError(err, "查询历史重解析状态失败", reqEpoch);
    } finally {
      setReparseChecking(false);
    }
  };

  const handleLoadDemo = async () => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    setDemoBusy(true);
    try {
      const res = await api.loadDemo();
      onNotify(
        `已导入演示数据：${res.fetched} 帖 / ${res.parsed_trades} 条交易 / ${res.flip_pairs} 组低收高出记录。`
      );
      onDataChanged();
    } catch (err) {
      handleBackgroundAuthError(err, "导入演示数据失败", reqEpoch);
    } finally {
      setDemoBusy(false);
    }
  };

  const handleClearDemo = async () => {
    const reqEpoch = authCoordRef.current!.authEpoch;
    setDemoBusy(true);
    try {
      const res = await api.clearDemo();
      onNotify(`已清空演示数据（移除 ${res.deleted_posts} 帖），真实数据未受影响。`);
      onDataChanged();
    } catch (err) {
      handleBackgroundAuthError(err, "清空演示数据失败", reqEpoch);
    } finally {
      setDemoBusy(false);
    }
  };

  // ==================== 渲染鉴权门禁 ====================

  if (authLoading) {
    return (
      <div className="panel">
        <div className="empty-state">正在检查管理后台权限状态...</div>
      </div>
    );
  }

  if (authError || !authStatus) {
    return (
      <div className="admin-auth-wrap">
        <div className="panel admin-auth-card">
          <div className="admin-auth-icon warn">
            <XCircle size={24} />
          </div>
          <h2 className="admin-auth-title">无法获取管理后台权限状态</h2>
          <p className="admin-auth-desc">
            {authError || "服务端状态探针暂不可达，请确认后端 API 正常运行后重试。"}
          </p>
          <button
            type="button"
            className="btn btn-primary admin-auth-submit"
            onClick={() => void checkAuth()}
          >
            <RefreshCw size={14} />
            重试检查权限
          </button>
        </div>
      </div>
    );
  }

  if (!authStatus.authenticated) {
    if (!authStatus.admin_account_configured && !authStatus.admin_token_configured) {
      return (
        <div className="admin-auth-wrap">
          <div className="panel admin-auth-card">
            <div className="admin-auth-icon warn">
              <Lock size={24} />
            </div>
            <h2 className="admin-auth-title">管理后台未启用（公开模式）</h2>
            <p className="admin-auth-desc">
              当前实例运行在公开模式（<code>PUBLIC_MODE=1</code>），尚未初始化管理员账号，也未配置{" "}
              <code>ADMIN_TOKEN</code>，因此已自动锁定全部管理接口。
            </p>
            <div className="admin-code-box mono">
              <div># 方式 1：在 .env 或 Docker 环境变量中配置首次启动引导账号：</div>
              <div>ADMIN_USERNAME=admin</div>
              <div>ADMIN_PASSWORD=your-strong-password</div>
              <div style={{ marginTop: 6 }}># 方式 2：通过命令行初始化管理员账号：</div>
              <div>python -m app.admin_cli init-admin --username admin</div>
              <div style={{ marginTop: 6 }}># 方式 3：或配置 API/运维令牌：</div>
              <div>ADMIN_TOKEN=your-strong-random-token</div>
            </div>
          </div>
        </div>
      );
    }

    const canUsePassword = Boolean(authStatus.admin_account_configured);
    const canUseToken = Boolean(authStatus.admin_token_configured);
    const activeLoginMode: "password" | "token" = canUsePassword
      ? canUseToken
        ? loginMode
        : "password"
      : "token";

    return (
      <div className="admin-auth-wrap">
        <div className="panel admin-auth-card">
          <div className="admin-auth-icon">
            {activeLoginMode === "password" ? <ShieldCheck size={24} /> : <KeyRound size={24} />}
          </div>
          <h2 className="admin-auth-title">管理员登录</h2>

          {canUsePassword && canUseToken && (
            <div className="segmented admin-auth-switcher">
              <button
                type="button"
                className={activeLoginMode === "password" ? "active" : ""}
                onClick={() => {
                  setLoginMode("password");
                  setLoginError("");
                }}
              >
                账号密码登录
              </button>
              <button
                type="button"
                className={activeLoginMode === "token" ? "active" : ""}
                onClick={() => {
                  setLoginMode("token");
                  setLoginError("");
                }}
              >
                改用 ADMIN_TOKEN 登录
              </button>
            </div>
          )}

          {activeLoginMode === "password" ? (
            <form className="admin-form" onSubmit={handlePasswordLogin}>
              <p className="admin-auth-desc">
                请使用管理员用户名和密码登录。登录成功后由服务端签发安全的 HttpOnly 会话 Cookie，无需在浏览器存储明文密钥。
              </p>
              <div className="admin-field">
                <label htmlFor="admin-username-input">管理员用户名</label>
                <input
                  id="admin-username-input"
                  name="username"
                  type="text"
                  className="text-input"
                  placeholder="请输入管理员用户名..."
                  value={usernameInput}
                  onChange={(e) => setUsernameInput(e.target.value)}
                  autoComplete="username"
                />
              </div>
              <div className="admin-field">
                <label htmlFor="admin-password-input">管理员密码</label>
                <input
                  id="admin-password-input"
                  name="password"
                  type="password"
                  className="text-input"
                  placeholder="请输入管理员密码..."
                  value={passwordInput}
                  onChange={(e) => setPasswordInput(e.target.value)}
                  autoComplete="current-password"
                />
              </div>
              {loginError && <div className="admin-inline-error">{loginError}</div>}
              <button
                type="submit"
                className="btn btn-primary admin-auth-submit"
                disabled={authActionBusy}
              >
                <ShieldCheck size={14} />
                {loginBusy ? "登录中..." : "登录管理后台"}
              </button>
            </form>
          ) : (
            <form className="admin-form" onSubmit={handleTokenLogin}>
              <p className="admin-auth-desc">
                当前服务端已配置 <code>ADMIN_TOKEN</code>，验证通过后可管理 AI API 配置、厂家词典与运维任务。令牌仅保存在当前标签页会话（sessionStorage）中。
              </p>
              <div className="admin-field">
                <label htmlFor="admin-token-input">管理员令牌（ADMIN_TOKEN）</label>
                <input
                  id="admin-token-input"
                  type="password"
                  className="text-input"
                  placeholder="请输入管理员令牌..."
                  value={tokenInput}
                  onChange={(e) => setTokenInput(e.target.value)}
                  autoComplete="current-password"
                />
              </div>
              {loginError && <div className="admin-inline-error">{loginError}</div>}
              <button
                type="submit"
                className="btn btn-primary admin-auth-submit"
                disabled={authActionBusy}
              >
                <KeyRound size={14} />
                {loginBusy ? "验证中..." : "验证并进入管理后台"}
              </button>
            </form>
          )}
        </div>
      </div>
    );
  }

  // 首次登录强制改密门禁（Session 认证且 must_change_password=true 时拦截普通后台视图）
  if (authStatus.must_change_password && authStatus.auth_method === "session") {
    return (
      <div className="admin-auth-wrap">
        <div className="panel admin-auth-card">
          <div className="admin-auth-icon warn">
            <ShieldCheck size={24} />
          </div>
          <h2 className="admin-auth-title">首次登录安全设置</h2>
          <p className="admin-auth-desc">
            当前管理员账号使用的是首次启动自动生成的一次性随机初始密码。为保障站点安全，请先修改密码（可同时修改管理员用户名），保存后将自动进入管理后台。
          </p>
          <form className="admin-form" onSubmit={handleChangeAdminPassword}>
            <div className="admin-field">
              <label htmlFor="first-change-username">新用户名（可修改或保持默认）</label>
              <input
                id="first-change-username"
                name="username"
                type="text"
                className="text-input"
                placeholder="例如：admin"
                value={newUsernameInput}
                onChange={(e) => setNewUsernameInput(e.target.value)}
                autoComplete="username"
              />
              <div className="admin-field-hint">
                3~64 位，仅允许字母、数字、<code>_</code>、<code>-</code>、<code>.</code>、<code>@</code>。
              </div>
            </div>
            <div className="admin-field">
              <label htmlFor="first-current-password">当前初始密码</label>
              <input
                id="first-current-password"
                type="password"
                className="text-input"
                placeholder="请输入启动日志中的一次性初始密码..."
                value={currentPassword}
                onChange={(e) => setCurrentPassword(e.target.value)}
                autoComplete="current-password"
              />
            </div>
            <div className="admin-field">
              <label htmlFor="first-new-password">新密码（8~128 位，不可与初始密码相同）</label>
              <input
                id="first-new-password"
                type="password"
                className="text-input"
                placeholder="请设置高强度新密码..."
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                autoComplete="new-password"
              />
            </div>
            <div className="admin-field">
              <label htmlFor="first-confirm-password">确认新密码</label>
              <input
                id="first-confirm-password"
                type="password"
                className="text-input"
                placeholder="再次输入新密码..."
                value={confirmNewPassword}
                onChange={(e) => setConfirmNewPassword(e.target.value)}
                autoComplete="new-password"
              />
            </div>
            {changePwdError && <div className="admin-inline-error">{changePwdError}</div>}
            <button
              type="submit"
              className="btn btn-primary admin-auth-submit"
              disabled={authActionBusy}
            >
              <Save size={14} />
              {changePwdBusy ? "保存中..." : "保存并进入管理后台"}
            </button>
            <button
              type="button"
              className="btn btn-ghost admin-auth-submit"
              onClick={() => void handleLogout()}
              disabled={authActionBusy}
            >
              <LogOut size={14} />
              {logoutBusy ? "退出中..." : "退出登录"}
            </button>
          </form>
        </div>
      </div>
    );
  }

  // ==================== 管理后台主界面 ====================

  const effectivePublic = Boolean(authStatus.public_mode ?? publicMode);
  const authMethod = authStatus.auth_method;
  const isLocalBypass = authMethod === "local_bypass";
  const authBadgeText =
    authMethod === "session"
      ? `账号密码已登录（${authStatus.username || "admin"}）`
      : authMethod === "token"
        ? "管理员令牌已认证"
        : "本地模式 · 免登录直通";
  const hasDemo = (overview?.stats.demo_posts ?? 0) > 0;
  const parsedAliasesPreview = splitAliases(draft.aliasesText);
  const aiSourceError = aiSettings?.source === "error";
  const aiCanForceOverwrite = aiSourceError && !aiSaveReadbackError;
  const aiActionLocked = !aiSettingsLoaded && !(aiCanForceOverwrite && aiForceOverwrite);
  const sourceLabel = aiSaveReadbackError
    ? "保存后读回异常（待核对）"
    : !aiSettingsLoaded && aiSettingsLoadError && !aiSourceError
      ? "加载失败（已锁定）"
      : aiSettings?.source === "db"
        ? "数据库配置"
        : aiSettings?.source === "env"
          ? "环境变量回退"
          : aiSettings?.source === "error"
            ? "读取异常（已安全降级禁用）"
            : "未配置";

  const rssSyncControlsDisabled =
    !rssSyncLoaded || rssSyncLoading || rssSyncSaving || rssSyncResetting;
  const runtimeControlsDisabled =
    !runtimeLoaded || runtimeLoading || runtimeSaving || runtimeResetting;
  const runtimeSourceLabel = runtimeLoadError
    ? "读取失败"
    : runtimeLoading && !runtimeLoaded
      ? "加载中..."
      : runtimeSettings?.source === "db"
        ? "数据库热配置"
        : runtimeSettings?.source === "env"
          ? "环境变量默认"
          : "系统默认";

  const digestOverviewText = (() => {
    if (!digestSettingsSummary) return "读取中...";
    if (digestSettingsSummary.source === "error") return "配置异常";
    const daily = digestSettingsSummary.auto_daily_enabled;
    const weekly = digestSettingsSummary.auto_weekly_enabled;
    if (daily && weekly) {
      return `日报 ${digestSettingsSummary.daily_hour}:00 · 周报开启`;
    }
    if (daily) return `自动日报开启（${digestSettingsSummary.daily_hour}:00）`;
    if (weekly) return "自动周报开启";
    return "自动简报未开启";
  })();

  const aiOverviewText = aiSourceError
    ? "读取异常（已降级）"
    : aiSettingsLoadError && !aiSettingsLoaded
      ? "加载失败"
      : !aiSettingsLoaded && aiSettingsLoading
        ? "读取中..."
        : aiSettings?.enabled
          ? `已启用 · ${aiSettings.model || "未指定模型"}`
          : "纯规则模式";

  const securityOverviewText =
    authMethod === "session"
      ? `账号密码 · ${authStatus.username || "admin"}`
      : authMethod === "token"
        ? "管理员令牌"
        : "本地免登录";

  const rssEffectiveRunner: SchedulerEffectiveRunner =
    rssSyncSettings?.runtime_status_error
      ? "unknown"
      : (rssSyncSettings?.effective_runner ?? "unknown");
  const rssRunnerMissing =
    rssSyncLoaded && Boolean(rssSyncSettings) && rssEffectiveRunner === "none";
  const rssRunnerUnknown =
    rssSyncLoaded &&
    Boolean(rssSyncSettings) &&
    (rssEffectiveRunner === "unknown" || Boolean(rssSyncSettings?.runtime_status_error));
  const rssEnabledWithoutRunner = rssRunnerMissing && Boolean(rssSyncSettings?.enabled);
  const rssEnabledUnknownRunner = rssRunnerUnknown && Boolean(rssSyncSettings?.enabled);
  const rssFormEnabledWithoutRunner =
    rssRunnerMissing && (rssSyncEnabled || Boolean(rssSyncSettings?.enabled));
  const rssRunnerStatusText =
    rssEffectiveRunner === "external_worker"
      ? "独立 Worker 运行中（约 5 秒内热生效）"
      : rssEffectiveRunner === "web_scheduler"
        ? "Web 内置调度器运行中（实时热生效）"
        : rssEffectiveRunner === "none"
          ? "未检测到运行中的调度器"
          : "运行状态未知";

  return (
    <div className="admin-page">
      {/* 顶部模式状态栏 */}
      <div className="admin-banner">
        <div className="admin-banner-left">
          {effectivePublic && <span className="badge badge-info">公开模式</span>}
          <span className={`badge ${isLocalBypass ? "badge-low" : "badge-info"}`}>
            {authBadgeText}
          </span>
          <span className="admin-banner-hint">
            配置修改持久化至数据库，Web 与独立 Worker 进程无需重启即可实时同步生效。
          </span>
        </div>
        {!isLocalBypass && (
          <button
            className="btn btn-danger btn-sm"
            onClick={() => void handleLogout()}
            disabled={authActionBusy}
          >
            <LogOut size={13} />
            {logoutBusy ? "退出中..." : "退出登录"}
          </button>
        )}
      </div>

      {/* 顶部运行状态总览条（4 格速览卡） */}
      <div className="admin-status-grid">
        {/* 卡片 1：RSS 自动采集（标题跳转按钮与 Toggle 开关平级兄弟布局，避免 Space 键冲突） */}
        <div
          className={`admin-status-card admin-status-card-split ${
            adminSection === "ops" ? "active" : ""
          }`}
        >
          <div className="admin-status-card-head">
            <button
              type="button"
              className="admin-status-card-label admin-status-card-trigger"
              onClick={() => setAdminSection("ops")}
            >
              <Activity size={13} color="var(--accent-emerald)" />
              RSS 自动采集
            </button>
            <label
              className="toggle-switch"
              title={
                rssSyncControlsDisabled
                  ? "加载完成且无进行中操作时可一键切换"
                  : rssSyncEnabled
                    ? "点击立即暂停定时自动采集"
                    : "点击立即开启定时自动采集"
              }
            >
              <input
                type="checkbox"
                aria-label="一键切换 RSS 定时自动采集"
                checked={rssSyncLoaded ? rssSyncEnabled : false}
                disabled={rssSyncControlsDisabled}
                onChange={(e) => void handleQuickToggleRssSync(e.target.checked)}
              />
              <span className="toggle-slider" />
            </label>
          </div>
          <button
            type="button"
            className="admin-status-card-body-trigger"
            onClick={() => setAdminSection("ops")}
          >
            <div className="admin-status-card-value mono">
              {rssSyncLoading && !rssSyncLoaded ? (
                "读取中..."
              ) : rssSyncLoadError ? (
                <span className="status-text-danger">读取异常</span>
              ) : rssSyncLoaded && rssSyncSettings ? (
                rssSyncSettings.enabled ? (
                  rssEnabledWithoutRunner ? (
                    <span className="status-text-danger">已开启 · 未检测到调度器</span>
                  ) : rssEnabledUnknownRunner ? (
                    <span className="status-text-warn">已开启 · 运行状态未知</span>
                  ) : (
                    <span className="status-text-ok">
                      定时运行中 · 每 {rssSyncSettings.interval_seconds} 秒
                    </span>
                  )
                ) : (
                  <span className="status-text-warn">定时已暂停</span>
                )
              ) : (
                "读取中..."
              )}
            </div>
            <div className="admin-status-card-meta">
              <span className="mono">
                上次同步：
                {overview?.sync_meta?.last_sync_at
                  ? formatDateTime(overview.sync_meta.last_sync_at)
                  : "暂无"}
              </span>
              <span className={rssEnabledWithoutRunner ? "status-text-danger" : undefined}>
                {rssRunnerStatusText}
              </span>
            </div>
          </button>
        </div>

        {/* 卡片 2：AI 辅助解析 */}
        <button
          type="button"
          className={`admin-status-card admin-status-card-btn ${
            adminSection === "system" ? "active" : ""
          }`}
          onClick={() => setAdminSection("system")}
        >
          <div className="admin-status-card-head">
            <span className="admin-status-card-label">
              <Sparkles size={13} color="var(--accent-cyan)" />
              AI 辅助解析
            </span>
            <span
              className={`badge ${
                aiSourceError || (aiSettingsLoadError && !aiSettingsLoaded)
                  ? "badge-high"
                  : aiSettings?.enabled
                    ? "badge-low"
                    : "badge-neutral"
              }`}
            >
              {aiSettings?.enabled ? "已开启" : "规则模式"}
            </span>
          </div>
          <div className="admin-status-card-value mono" title={aiOverviewText}>
            {aiOverviewText}
          </div>
          <div className="admin-status-card-meta">
            <span className="mono">
              今日调用：
              {aiUsage
                ? `${aiUsage.today.calls}${
                    aiUsage.limits.max_calls_per_day > 0
                      ? ` / ${aiUsage.limits.max_calls_per_day}`
                      : " / 不限"
                  }`
                : aiUsageLoading
                  ? "读取中..."
                  : "0"}
            </span>
            <span>前往「AI 与运行参数」配置</span>
          </div>
        </button>

        {/* 卡片 3：行情简报 */}
        <button
          type="button"
          className={`admin-status-card admin-status-card-btn ${
            adminSection === "digest" ? "active" : ""
          }`}
          onClick={() => setAdminSection("digest")}
        >
          <div className="admin-status-card-head">
            <span className="admin-status-card-label">
              <Newspaper size={13} color="var(--accent-violet)" />
              行情简报
            </span>
            <span
              className={`badge ${
                digestSettingsSummary?.source === "error"
                  ? "badge-high"
                  : digestSettingsSummary?.auto_daily_enabled ||
                      digestSettingsSummary?.auto_weekly_enabled
                    ? "badge-low"
                    : "badge-neutral"
              }`}
            >
              {digestSettingsSummary?.auto_daily_enabled ||
              digestSettingsSummary?.auto_weekly_enabled
                ? "自动运行"
                : "手动模式"}
            </span>
          </div>
          <div className="admin-status-card-value">{digestOverviewText}</div>
          <div className="admin-status-card-meta">
            <span>
              {digestSettingsSummary?.auto_push
                ? "已开启自动推送"
                : "支持手动一键生成与推送"}
            </span>
            <span>前往「行情简报」管理</span>
          </div>
        </button>

        {/* 卡片 4：账号与安全 */}
        <button
          type="button"
          className={`admin-status-card admin-status-card-btn ${
            adminSection === "security" ? "active" : ""
          }`}
          onClick={() => setAdminSection("security")}
        >
          <div className="admin-status-card-head">
            <span className="admin-status-card-label">
              <ShieldCheck size={13} color="var(--accent-cyan)" />
              账号与安全
            </span>
            <span
              className={`badge ${
                authStatus.admin_account_configured ? "badge-low" : "badge-neutral"
              }`}
            >
              {authStatus.admin_account_configured ? "密码保护" : "未设密码"}
            </span>
          </div>
          <div className="admin-status-card-value mono" title={securityOverviewText}>
            {securityOverviewText}
          </div>
          <div className="admin-status-card-meta">
            <span>
              {runtimeLoaded && runtimeSettings
                ? `登录有效期 ${runtimeSettings.session_ttl_hours} 小时`
                : "HttpOnly 会话安全保护"}
            </span>
            <span>
              {authStatus.can_setup_account
                ? "前往初始化管理员账号"
                : "前往修改密码 / 用户名"}
            </span>
          </div>
        </button>
      </div>

      {/* 管理后台 7 个聚焦子导航 Tab */}
      <div className="admin-subnav">
        <div className="segmented admin-subnav-tabs">
          <button
            type="button"
            className={adminSection === "ops" ? "active" : ""}
            onClick={() => setAdminSection("ops")}
          >
            <Wrench size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
            采集与运维
          </button>
          <button
            type="button"
            className={adminSection === "system" ? "active" : ""}
            onClick={() => setAdminSection("system")}
          >
            <SlidersHorizontal size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
            AI 与运行参数
          </button>
          <button
            type="button"
            className={adminSection === "digest" ? "active" : ""}
            onClick={() => setAdminSection("digest")}
          >
            <Newspaper size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
            行情简报
          </button>
          <button
            type="button"
            className={adminSection === "notify" ? "active" : ""}
            onClick={() => setAdminSection("notify")}
          >
            <Bell size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
            推送通知与订阅
          </button>
          <button
            type="button"
            className={adminSection === "vendors" ? "active" : ""}
            onClick={() => setAdminSection("vendors")}
          >
            <Server size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
            厂家与机型词典
          </button>
          <button
            type="button"
            className={adminSection === "parser" ? "active" : ""}
            onClick={() => setAdminSection("parser")}
          >
            <Beaker size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
            解析质量与调试
          </button>
          <button
            type="button"
            className={adminSection === "services" ? "active" : ""}
            onClick={() => setAdminSection("services")}
          >
            <Shield size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
            服务开关与白名单
          </button>
          <button
            type="button"
            className={adminSection === "security" ? "active" : ""}
            onClick={() => setAdminSection("security")}
          >
            <ShieldCheck size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
            账号与安全
          </button>
        </div>
      </div>

      {/* 子页 1（默认首屏）：采集与运维 */}
      <div
        className="admin-grid-top"
        style={{ display: adminSection === "ops" ? undefined : "none" }}
      >
        {/* 左侧：定时自动采集控制卡 */}
        <section className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <Activity size={16} color="var(--accent-emerald)" />
              定时自动采集控制
            </div>
            <div className="rss-sync-badges">
              {rssSyncLoading && !rssSyncLoaded ? (
                <span className="badge badge-neutral">加载中...</span>
              ) : rssSyncLoadError ? (
                <span className="badge badge-high">读取失败</span>
              ) : rssSyncLoaded && rssSyncSettings ? (
                <>
                  <span
                    className={`badge ${
                      rssEnabledWithoutRunner
                        ? "badge-high"
                        : rssEnabledUnknownRunner
                          ? "badge-neutral"
                          : rssSyncSettings.enabled
                            ? "badge-low"
                            : "badge-medium"
                    } mono`}
                  >
                    {rssEnabledWithoutRunner
                      ? "已开启 · 未检测到调度器"
                      : rssEnabledUnknownRunner
                        ? "已开启 · 运行状态未知"
                        : rssSyncSettings.enabled
                          ? `定时运行中 · 每 ${rssSyncSettings.interval_seconds} 秒`
                          : "定时已暂停"}
                  </span>
                  <span className="badge badge-info">
                    {rssSyncSettings.source === "db"
                      ? "数据库热配置"
                      : rssSyncSettings.source === "env"
                        ? "环境变量兜底"
                        : "系统默认"}
                  </span>
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={() => void handleRefreshRssRunnerStatus()}
                    disabled={rssRunnerRefreshing || rssSyncLoading}
                    title="仅刷新调度器运行状态，不覆盖正在编辑的草稿"
                  >
                    <RefreshCw size={12} className={rssRunnerRefreshing ? "spin" : ""} />
                    {rssRunnerRefreshing ? "刷新中..." : "刷新状态"}
                  </button>
                </>
              ) : (
                <span className="badge badge-neutral">待加载</span>
              )}
            </div>
          </div>

          {rssSyncLoadError && (
            <div className="test-result-box error" style={{ marginBottom: 12 }}>
              <XCircle size={15} style={{ flexShrink: 0, marginTop: 1 }} />
              <div className="test-result-body">
                <div className="test-result-msg">{rssSyncLoadError}</div>
                <div className="tag-row" style={{ marginTop: 6 }}>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => void loadRssSyncSettings()}
                    disabled={rssSyncLoading || rssSyncResetting}
                  >
                    <RefreshCw size={12} className={rssSyncLoading ? "spin" : ""} />
                    {rssSyncLoading ? "加载中..." : "重试加载"}
                  </button>
                  {rssSyncLoadErrorCode === "config_corrupted" && (
                    <button
                      type="button"
                      className="btn btn-danger btn-sm"
                      onClick={() => void handleResetRssSyncSettings({ forceFromError: true })}
                      disabled={rssSyncLoading || rssSyncSaving || rssSyncResetting}
                    >
                      <RotateCcw size={12} className={rssSyncResetting ? "spin" : ""} />
                      {rssSyncResetting ? "恢复中..." : "恢复默认配置"}
                    </button>
                  )}
                </div>
              </div>
            </div>
          )}

          <form className="admin-form" onSubmit={handleSaveRssSyncSettings}>
            <div className="admin-toggle-row">
              <div>
                <div className="admin-toggle-label">启用定时自动采集</div>
                <div className="admin-field-hint">
                  在线控制后台 RSS 自动拉取启停与频次；当前状态：{rssRunnerStatusText}
                  ，也可直接在顶部总览卡一键切换开关。
                </div>
              </div>
              <label className="toggle-switch">
                <input
                  type="checkbox"
                  checked={rssSyncEnabled}
                  onChange={(e) => setRssSyncEnabled(e.target.checked)}
                  disabled={rssSyncControlsDisabled}
                />
                <span className="toggle-slider" />
              </label>
            </div>

            {rssFormEnabledWithoutRunner && (
              <div className="test-result-box error">
                <AlertTriangle size={15} style={{ flexShrink: 0, marginTop: 1 }} />
                <div className="test-result-body">
                  <div className="test-result-msg">
                    当前未检测到活跃的采集调度器或独立 Worker 进程，定时采集暂不会自动执行（请确认已使用最新配置重建启动 web 或 worker 服务）。
                  </div>
                </div>
              </div>
            )}

            {rssRunnerUnknown && !rssSyncLoadError && (
              <div className="test-result-box warn">
                <AlertTriangle size={15} style={{ flexShrink: 0, marginTop: 1 }} />
                <div className="test-result-body">
                  <div className="test-result-msg">
                    调度器运行状态暂不可读，当前定时采集配置未受影响，请稍后点击右上角「刷新状态」重试。
                  </div>
                </div>
              </div>
            )}

            {rssSyncLoaded && !rssSyncEnabled && (
              <div className="test-result-box warn">
                <AlertTriangle size={15} style={{ flexShrink: 0, marginTop: 1 }} />
                <div className="test-result-body">
                  <div className="test-result-msg">
                    暂停后将停止后台自动拉取，但仍可随时点击右侧「立即同步 RSS」，且不会影响容器健康检查与定时简报。
                  </div>
                </div>
              </div>
            )}

            <div className="admin-field">
              <label>快捷频次选择</label>
              <div className="rss-sync-preset-row">
                {RSS_SYNC_INTERVAL_PRESETS.map((preset) => {
                  const active =
                    rssSyncLoaded && Number(rssSyncInterval.trim()) === preset.seconds;
                  return (
                    <button
                      key={preset.seconds}
                      type="button"
                      className={`btn btn-sm rss-sync-preset-btn ${active ? "active" : ""}`}
                      onClick={() => setRssSyncInterval(String(preset.seconds))}
                      disabled={rssSyncControlsDisabled}
                    >
                      {preset.label}
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="admin-field">
              <label htmlFor="rss-sync-interval-input">自定义采集间隔（秒，30 ~ 86400）</label>
              <div className="rss-sync-input-row">
                <input
                  id="rss-sync-interval-input"
                  type="number"
                  className="text-input mono rss-sync-number-input"
                  min={30}
                  max={86400}
                  step={1}
                  value={rssSyncInterval}
                  onChange={(e) => setRssSyncInterval(e.target.value)}
                  disabled={rssSyncControlsDisabled}
                />
                <span className="admin-field-hint mono">
                  {rssSyncLoaded
                    ? formatRssSyncIntervalHint(rssSyncInterval)
                    : rssSyncLoading
                      ? "正在加载服务端采集配置..."
                      : "加载完成后可编辑"}
                </span>
              </div>
            </div>

            <div className="admin-actions-row">
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => void handleResetRssSyncSettings()}
                disabled={rssSyncControlsDisabled || rssSyncSettings?.source !== "db"}
              >
                <RotateCcw size={13} className={rssSyncResetting ? "spin" : ""} />
                {rssSyncResetting
                  ? "恢复中..."
                  : `恢复默认（${rssSyncSettings?.env_default_interval_seconds ?? 120} 秒）`}
              </button>
              <button
                type="submit"
                className="btn btn-primary"
                disabled={rssSyncControlsDisabled}
              >
                <Save size={13} />
                {rssSyncSaving ? "保存中..." : "保存采集设置"}
              </button>
            </div>
          </form>

          {rssSyncLoaded && rssSyncSettings && (
            <div className="admin-meta-foot mono" style={{ marginTop: 10 }}>
              {rssSyncSettings.updated_at
                ? `最近配置更新：${formatDateTime(rssSyncSettings.updated_at)} · `
                : ""}
              调度执行器：{rssRunnerStatusText}
              {rssSyncSettings.worker_alive && rssSyncSettings.worker_last_heartbeat_at
                ? ` · Worker 心跳：${formatDateTime(rssSyncSettings.worker_last_heartbeat_at)}`
                : ""}
            </div>
          )}
        </section>

        {/* 右侧：手动采集、重解析与演示数据运维 */}
        <section className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <Wrench size={16} color="var(--accent-emerald)" />
              手动采集与数据运维
            </div>
            <span className="badge badge-neutral mono">
              真实 {overview?.stats.real_posts ?? 0} 帖 · 演示{" "}
              {overview?.stats.demo_posts ?? 0} 帖
            </span>
          </div>

          <div className="admin-ops-list">
            {/* RSS 立即同步 */}
            <div className="admin-op-card">
              <div className="admin-op-head">
                <div>
                  <div className="admin-op-title">手动触发 RSS 采集</div>
                  <div className="admin-field-hint">
                    立即拉取当前配置的 RSS 源并按最新词典与 AI 配置增量解析入库。
                  </div>
                </div>
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={handleSyncRss}
                  disabled={syncBusy || syncPending}
                >
                  <RefreshCw size={13} className={syncBusy ? "spin" : ""} />
                  {syncBusy ? "同步中..." : syncPending ? "同步待确认" : "立即同步 RSS"}
                </button>
              </div>
              {overview?.sync_meta?.last_sync_at && (
                <div className="admin-meta-foot mono">
                  上次同步：{formatDateTime(overview.sync_meta.last_sync_at)} · 状态：
                  {overview.sync_meta.status}
                </div>
              )}
              {(syncPending || syncPendingNotice) && (
                <div className="test-result-box warn">
                  <AlertTriangle size={15} style={{ flexShrink: 0, marginTop: 1 }} />
                  <div className="test-result-body">
                    <div>
                      <strong>后台仍在执行，结果待确认</strong>
                    </div>
                    <div className="test-result-msg">
                      {syncPendingNotice || "RSS 同步任务状态待确认，请点击刷新状态核对服务端结果。"}
                    </div>
                    <div className="tag-row" style={{ marginTop: 6 }}>
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={syncChecking}
                        onClick={handleCheckSyncStatus}
                      >
                        <RefreshCw size={12} className={syncChecking ? "spin" : ""} />
                        {syncChecking ? "查询中..." : "刷新状态"}
                      </button>
                      {syncTrackUnmatched && (
                        <button
                          type="button"
                          className="btn btn-ghost btn-sm"
                          onClick={onClearSyncPending}
                        >
                          清除待确认状态
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              )}
            </div>

            {/* 历史帖子重解析 */}
            <div className="admin-op-card">
              <div className="admin-op-head">
                <div>
                  <div className="admin-op-title">重解析历史真实帖子</div>
                  <div className="admin-field-hint">
                    仅作用于真实交易帖子（不含演示数据）。修改厂家/SKU 规则或行情窗口后，可立即回刷历史原帖并重算中位数、闭环配对与预警。
                  </div>
                </div>
                <button
                  type="button"
                  className="btn"
                  onClick={() => void handleReparse()}
                  disabled={reparseBusy || reparsePending}
                >
                  <RotateCcw size={13} className={reparseBusy ? "spin" : ""} />
                  {reparseBusy ? "重解析中..." : reparsePending ? "重解析待确认" : "执行重解析"}
                </button>
              </div>
              <div className="reparse-filter-grid">
                <div className="admin-field">
                  <label htmlFor="reparse-scope">范围（scope）</label>
                  <select
                    id="reparse-scope"
                    className="select-input"
                    value={reparseScope}
                    onChange={(e) => setReparseScope(e.target.value as ParserIssueScope)}
                  >
                    <option value="all">全量真实帖</option>
                    <option value="unknown">仅未识别 SKU (unknown)</option>
                    <option value="general">仅通用兜底 (*:general)</option>
                    <option value="low_confidence">仅低置信度 (&lt;0.78)</option>
                    <option value="missing_price">仅缺价帖子</option>
                  </select>
                </div>
                <div className="admin-field">
                  <label htmlFor="reparse-days">时间窗</label>
                  <select
                    id="reparse-days"
                    className="select-input"
                    value={reparseDays}
                    onChange={(e) => setReparseDays(e.target.value)}
                  >
                    <option value="0">全部时间</option>
                    <option value="7">近 7 天</option>
                    <option value="30">近 30 天</option>
                    <option value="90">近 90 天</option>
                  </select>
                </div>
                <div className="admin-field">
                  <label htmlFor="reparse-vendor">限定商家</label>
                  <select
                    id="reparse-vendor"
                    className="select-input"
                    value={reparseVendor}
                    onChange={(e) => setReparseVendor(e.target.value)}
                  >
                    <option value="">全部商家</option>
                    {vendors.map((v) => (
                      <option key={v.vendor_id} value={v.name}>
                        {v.name}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="admin-field">
                  <label htmlFor="reparse-limit">条数上限（0 不限）</label>
                  <input
                    id="reparse-limit"
                    type="number"
                    min={0}
                    max={5000}
                    step={10}
                    className="text-input mono"
                    value={reparseLimit}
                    onChange={(e) => setReparseLimit(e.target.value)}
                  />
                </div>
              </div>
              <label className="admin-checkbox-line">
                <input
                  type="checkbox"
                  checked={reparseAllowLlm}
                  onChange={(e) => setReparseAllowLlm(e.target.checked)}
                />
                <span>重解析时允许调用 AI 提纯（默认关闭，仅使用本地规则高速回刷）</span>
              </label>
              {(reparsePending || reparsePendingNotice) && (
                <div className="test-result-box warn">
                  <AlertTriangle size={15} style={{ flexShrink: 0, marginTop: 1 }} />
                  <div className="test-result-body">
                    <div>
                      <strong>后台仍在执行，结果待确认</strong>
                    </div>
                    <div className="test-result-msg">
                      {reparsePendingNotice || "历史重解析任务状态待确认，请点击刷新状态核对服务端结果。"}
                    </div>
                    <div className="tag-row" style={{ marginTop: 6 }}>
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={reparseChecking}
                        onClick={() => void handleCheckReparseStatus()}
                      >
                        <RefreshCw size={12} className={reparseChecking ? "spin" : ""} />
                        {reparseChecking ? "查询中..." : "刷新状态"}
                      </button>
                      {reparseTrackUnmatched && (
                        <button
                          type="button"
                          className="btn btn-ghost btn-sm"
                          onClick={handleClearReparsePending}
                        >
                          清除待确认状态
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              )}
              {lastReparse && (
                <div className="test-result-box ok">
                  <CheckCircle2 size={15} />
                  <div className="test-result-body mono">
                    扫描 {lastReparse.total} 帖 · 应用 {lastReparse.applied} 帖 · 交易{" "}
                    {lastReparse.parsed_trades} 条 · 清理 {lastReparse.removed_trades} 条 · 闭环{" "}
                    {lastReparse.flip_pairs} 组 · 预警 {lastReparse.alerts} 条
                  </div>
                </div>
              )}
            </div>

            {/* 本地模式演示数据管理 */}
            {!effectivePublic && (
              <div className="admin-op-card">
                <div className="admin-op-head">
                  <div>
                    <div className="admin-op-title">演示数据管理（本地模式）</div>
                    <div className="admin-field-hint">
                      演示数据与真实 RSS 数据完全隔离存储，可随时导入或一键清理。
                    </div>
                  </div>
                  <div className="tag-row">
                    {!hasDemo ? (
                      <button
                        type="button"
                        className="btn"
                        onClick={handleLoadDemo}
                        disabled={demoBusy}
                      >
                        <Database size={13} />
                        导入演示数据
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-danger"
                        onClick={handleClearDemo}
                        disabled={demoBusy}
                      >
                        <Trash2 size={13} />
                        清空演示数据
                      </button>
                    )}
                  </div>
                </div>
              </div>
            )}
          </div>
        </section>
      </div>

      {/* 子页 2：AI 与运行参数 */}
      <div
        className="admin-grid-top"
        style={{ display: adminSection === "system" ? undefined : "none" }}
      >
        {/* 左侧：系统运行参数热配置 */}
        <section className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <SlidersHorizontal size={16} color="var(--accent-cyan)" />
              系统运行参数
            </div>
            <div className="rss-sync-badges">
              <span
                className={`badge ${
                  runtimeLoadError
                    ? "badge-high"
                    : runtimeSettings?.source === "db"
                      ? "badge-info"
                      : "badge-neutral"
                }`}
              >
                {runtimeSourceLabel}
              </span>
            </div>
          </div>

          {runtimeLoadError && (
            <div className="test-result-box error" style={{ marginBottom: 12 }}>
              <XCircle size={15} style={{ flexShrink: 0, marginTop: 1 }} />
              <div className="test-result-body">
                <div className="test-result-msg">{runtimeLoadError}</div>
                <div className="tag-row" style={{ marginTop: 6 }}>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => void loadRuntimeSettings()}
                    disabled={runtimeLoading || runtimeResetting}
                  >
                    <RefreshCw size={12} className={runtimeLoading ? "spin" : ""} />
                    {runtimeLoading ? "加载中..." : "重试加载"}
                  </button>
                  {runtimeLoadErrorCode === "config_corrupted" && (
                    <button
                      type="button"
                      className="btn btn-danger btn-sm"
                      onClick={() => void handleResetRuntimeSettings({ forceFromError: true })}
                      disabled={runtimeLoading || runtimeSaving || runtimeResetting}
                    >
                      <RotateCcw size={12} className={runtimeResetting ? "spin" : ""} />
                      {runtimeResetting ? "恢复中..." : "恢复默认配置"}
                    </button>
                  )}
                </div>
              </div>
            </div>
          )}

          <form className="admin-form" onSubmit={handleSaveRuntimeSettings}>
            {/* 1. 行情中位数窗口天数 */}
            <div className="admin-field">
              <label htmlFor="runtime-median-window">行情中位数窗口天数（7 ~ 365 天）</label>
              <div className="rss-sync-preset-row">
                {RUNTIME_MEDIAN_WINDOW_PRESETS.map((preset) => {
                  const active =
                    runtimeLoaded && Number(runtimeMedianWindow.trim()) === preset.days;
                  return (
                    <button
                      key={preset.days}
                      type="button"
                      className={`btn btn-sm rss-sync-preset-btn ${active ? "active" : ""}`}
                      onClick={() => setRuntimeMedianWindow(String(preset.days))}
                      disabled={runtimeControlsDisabled}
                    >
                      {preset.label}
                    </button>
                  );
                })}
              </div>
              <div className="rss-sync-input-row">
                <input
                  id="runtime-median-window"
                  type="number"
                  min={7}
                  max={365}
                  step={1}
                  className="text-input mono rss-sync-number-input"
                  value={runtimeMedianWindow}
                  onChange={(e) => setRuntimeMedianWindow(e.target.value)}
                  disabled={runtimeControlsDisabled}
                />
                <span className="admin-field-hint">
                  保存后趋势/对比/概览即时生效；如需按新窗口重算历史预警，可在「采集与运维」执行重解析。
                </span>
              </div>
            </div>

            {/* 2. RSS 采集源地址 */}
            <div className="admin-field">
              <label htmlFor="runtime-rss-url">RSS 采集源地址</label>
              <input
                id="runtime-rss-url"
                type="url"
                className="text-input mono"
                placeholder="https://rss.nodeseek.com/"
                value={runtimeRssUrl}
                onChange={(e) => setRuntimeRssUrl(e.target.value)}
                disabled={runtimeControlsDisabled}
              />
              <div className="admin-field-hint">
                须为 <code>http://</code> / <code>https://</code> 公开地址（最长 2048 字符），默认禁止私网/本机及重定向至内网以防 SSRF；若需使用固定内网 RSS 反代，请在服务器 <code>.env</code> 中通过 <code>NODESEEK_RSS_URL</code> 显式指定。
              </div>
            </div>

            {/* 3. 展示与日聚合时区 */}
            <div className="admin-field">
              <label htmlFor="runtime-display-timezone">展示与日聚合时区（IANA）</label>
              <div className="rss-sync-preset-row">
                {RUNTIME_TIMEZONE_PRESETS.map((tz) => {
                  const active = runtimeLoaded && runtimeTimezone.trim() === tz;
                  return (
                    <button
                      key={tz}
                      type="button"
                      className={`btn btn-sm rss-sync-preset-btn mono ${active ? "active" : ""}`}
                      onClick={() => setRuntimeTimezone(tz)}
                      disabled={runtimeControlsDisabled}
                    >
                      {tz}
                    </button>
                  );
                })}
              </div>
              <input
                id="runtime-display-timezone"
                type="text"
                className="text-input mono"
                placeholder="Asia/Shanghai"
                value={runtimeTimezone}
                onChange={(e) => setRuntimeTimezone(e.target.value)}
                disabled={runtimeControlsDisabled}
              />
              <div className="admin-field-hint">
                控制趋势日线聚合、简报期次归属、推送静默时段与 AI 日配额统计自然日；支持直接输入任意合法 IANA 时区名。
              </div>
            </div>

            {/* 4. 管理员登录有效期 */}
            <div className="admin-field">
              <label htmlFor="runtime-session-ttl">管理员登录有效期（1 ~ 2160 小时）</label>
              <div className="rss-sync-preset-row">
                {RUNTIME_SESSION_TTL_PRESETS.map((preset) => {
                  const active =
                    runtimeLoaded && Number(runtimeSessionTtl.trim()) === preset.hours;
                  return (
                    <button
                      key={preset.hours}
                      type="button"
                      className={`btn btn-sm rss-sync-preset-btn ${active ? "active" : ""}`}
                      onClick={() => setRuntimeSessionTtl(String(preset.hours))}
                      disabled={runtimeControlsDisabled}
                    >
                      {preset.label}
                    </button>
                  );
                })}
              </div>
              <div className="rss-sync-input-row">
                <input
                  id="runtime-session-ttl"
                  type="number"
                  min={1}
                  max={2160}
                  step={1}
                  className="text-input mono rss-sync-number-input"
                  value={runtimeSessionTtl}
                  onChange={(e) => setRuntimeSessionTtl(e.target.value)}
                  disabled={runtimeControlsDisabled}
                />
                <span className="admin-field-hint mono">
                  {runtimeLoaded
                    ? `${formatSessionTtlHint(runtimeSessionTtl)}（对新登录与改密后的会话立即生效）`
                    : runtimeLoading
                      ? "正在加载服务端运行参数..."
                      : "加载完成后可编辑"}
                </span>
              </div>
            </div>

            <div className="admin-actions-row">
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => void handleResetRuntimeSettings()}
                disabled={runtimeControlsDisabled || runtimeSettings?.source !== "db"}
              >
                <RotateCcw size={13} className={runtimeResetting ? "spin" : ""} />
                {runtimeResetting ? "恢复中..." : "恢复默认"}
              </button>
              <button
                type="submit"
                className="btn btn-primary"
                disabled={runtimeControlsDisabled}
              >
                <Save size={13} />
                {runtimeSaving ? "保存中..." : "保存运行参数"}
              </button>
            </div>
          </form>

          {runtimeLoaded && runtimeSettings?.updated_at && (
            <div className="admin-meta-foot mono" style={{ marginTop: 10 }}>
              最近配置更新：{formatDateTime(runtimeSettings.updated_at)}
            </div>
          )}
        </section>

        {/* 右侧：AI API 配置 */}
        <section className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <Sparkles size={16} color="var(--accent-cyan)" />
              AI API 配置
            </div>
            <div className="tag-row">
              <span
                className={`badge ${
                  aiSourceError || Boolean(aiSettingsLoadError)
                    ? "badge-high"
                    : aiSettings?.enabled
                      ? "badge-low"
                      : "badge-neutral"
                }`}
              >
                {aiSaveReadbackError
                  ? "状态待确认"
                  : aiSourceError
                    ? "故障降级"
                    : aiSettingsLoadError
                      ? "加载失败"
                      : aiSettings?.enabled
                        ? "已生效"
                        : "已停用"}
              </span>
              <span
                className={`badge ${
                  aiSourceError || Boolean(aiSettingsLoadError) ? "badge-high" : "badge-info"
                }`}
              >
                来源：{sourceLabel}
              </span>
            </div>
          </div>

          {(aiSourceError || aiSettingsLoadError) && (
            <div className="admin-inline-error" style={{ marginBottom: 12 }}>
              <div>
                {aiSettingsLoadError ||
                  "读取数据库中的 AI 配置时发生异常或内容损坏，系统已自动安全降级为纯规则模式（已禁用 AI 调用）。请检查服务端日志或重试加载。"}
              </div>
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 12,
                  flexWrap: "wrap",
                  marginTop: 8,
                }}
              >
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={aiSettingsLoading}
                  onClick={() => void loadAiSettings()}
                >
                  <RefreshCw size={12} className={aiSettingsLoading ? "spin" : ""} />
                  {aiSettingsLoading ? "重新加载中..." : "重新加载配置"}
                </button>
                {aiCanForceOverwrite && (
                  <label className="admin-checkbox-line" style={{ margin: 0 }}>
                    <input
                      type="checkbox"
                      checked={aiForceOverwrite}
                      onChange={(e) => setAiForceOverwrite(e.target.checked)}
                    />
                    <span>确认以当前表单覆盖损坏配置（将替换库内异常记录）</span>
                  </label>
                )}
              </div>
            </div>
          )}

          <form className="admin-form" onSubmit={handleSaveAi}>
            <div className="admin-toggle-row">
              <div>
                <div className="admin-toggle-label">启用 AI 辅助解析</div>
                <div className="admin-field-hint">
                  关闭后将强制使用纯规则模式，不再调用任何 AI 接口。
                </div>
              </div>
              <label className="toggle-switch">
                <input
                  type="checkbox"
                  checked={aiEnabled}
                  onChange={(e) => setAiEnabled(e.target.checked)}
                />
                <span className="toggle-slider" />
              </label>
            </div>

            <div className="ai-preset-section">
              <div className="ai-preset-header">
                <span className="ai-preset-title">快速选择服务商</span>
                <span className="admin-field-hint">一键填入官方兼容地址与推荐模型</span>
              </div>
              <div className="ai-preset-grid">
                {AI_PROVIDER_PRESETS.map((preset) => {
                  const isActive = activePreset?.id === preset.id;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      className={`ai-preset-btn ${isActive ? "active" : ""}`}
                      onClick={() => handleSelectPreset(preset)}
                    >
                      <span className="ai-preset-name">{preset.name}</span>
                      {preset.badge && (
                        <span
                          className={`ai-preset-badge ${
                            preset.badge === "低成本" ? "emerald" : "cyan"
                          }`}
                        >
                          {preset.badge}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
              <div className="ai-preset-hint">
                {activePreset
                  ? activePreset.hint
                  : "当前 Base URL 格式无效，请修正为合法的 https:// 服务商基础地址。"}
              </div>
            </div>

            <div className="admin-field">
              <label htmlFor="ai-base-url">API Base URL（OpenAI 兼容接口）</label>
              <input
                id="ai-base-url"
                type="text"
                className="text-input mono"
                placeholder="https://api.deepseek.com 或 https://api.openai.com/v1"
                value={aiBaseUrl}
                onChange={(e) => {
                  setCustomPresetFocused(false);
                  applyBaseUrlDraftChange(e.target.value);
                }}
              />
              {baseUrlInspection.error ? (
                <div className="admin-inline-error">{baseUrlInspection.error}</div>
              ) : (
                <div className="admin-field-hint">
                  填写服务商基础地址即可；若误粘末尾 <code>/chat/completions</code> 保存时会自动修正。
                </div>
              )}
            </div>

            <div className="admin-field">
              <label htmlFor="ai-api-key">API Key</label>
              <input
                id="ai-api-key"
                type="password"
                className="text-input mono"
                disabled={!hasValidBaseUrl}
                placeholder={
                  !hasValidBaseUrl
                    ? "请先在上方选择服务商或填写有效的 API Base URL"
                    : aiSettings?.has_api_key
                      ? `当前已配置：${aiSettings.api_key_masked}（留空则保持不变）`
                      : "输入新的 API Key（如 sk-...）"
                }
                value={aiApiKeyInput}
                onChange={(e) => {
                  const nextVal = e.target.value;
                  invalidatePendingAiTest();
                  setAiApiKeyInput(nextVal);
                  if (nextVal.trim() && hasValidBaseUrl) {
                    setAiApiKeyTarget(baseUrlInspection.normalized);
                    setAiKeyAutoClearedNotice(null);
                    setAiClearKey(false);
                  } else {
                    setAiApiKeyTarget(null);
                  }
                }}
                autoComplete="new-password"
              />
              {aiKeyAutoClearedNotice ? (
                <div className="admin-inline-warn">{aiKeyAutoClearedNotice}</div>
              ) : (
                isProviderSwitched && (
                  <div className="admin-inline-warn">
                    已切换服务商地址，为防密钥误发请填写新服务商的 API Key 后再测试或保存
                  </div>
                )
              )}
              {aiSettings?.has_api_key && (
                <label className="admin-checkbox-line">
                  <input
                    type="checkbox"
                    checked={aiClearKey}
                    onChange={(e) => {
                      setAiClearKey(e.target.checked);
                      if (e.target.checked) {
                        setAiApiKeyInput("");
                        setAiApiKeyTarget(null);
                      }
                    }}
                  />
                  <span>保存时清空数据库中已保存的 API Key</span>
                </label>
              )}
            </div>

            <div className="admin-form-grid-2">
              <div className="admin-field">
                <label htmlFor="ai-model">Model 名称</label>
                <input
                  id="ai-model"
                  type="text"
                  className="text-input mono"
                  placeholder="deepseek-flash / gpt-6-luna"
                  value={aiModel}
                  onChange={(e) => applyModelDraftChange(e.target.value)}
                />
                {activePreset && activePreset.models.length > 0 && (
                  <div className="ai-model-chips">
                    <span className="ai-model-chips-label">常用模型：</span>
                    {activePreset.models.map((m) => (
                      <button
                        key={m}
                        type="button"
                        className={`ai-model-chip mono ${
                          aiModel.trim() === m ? "active" : ""
                        }`}
                        onClick={() => applyModelDraftChange(m)}
                      >
                        {m}
                      </button>
                    ))}
                  </div>
                )}
                {isReasoningModelHint && (
                  <div className="admin-inline-info">
                    检测到推理类模型，帖子解析建议优先使用非推理高速模型，速度更快且成本更低。
                  </div>
                )}
              </div>
              <div className="admin-field">
                <label htmlFor="ai-timeout">请求超时（3~60 秒）</label>
                <input
                  id="ai-timeout"
                  type="number"
                  min={3}
                  max={60}
                  step={1}
                  className="text-input mono"
                  value={aiTimeout}
                  onChange={(e) => {
                    invalidatePendingAiTest();
                    setAiTimeout(e.target.value);
                  }}
                />
              </div>
            </div>

            <div className="admin-form-grid-3">
              <div className="admin-field">
                <label htmlFor="ai-json-mode">JSON Mode 策略</label>
                <select
                  id="ai-json-mode"
                  className="select-input"
                  value={aiJsonMode}
                  onChange={(e) => setAiJsonMode(e.target.value as AIJsonMode)}
                >
                  <option value="auto">自动（遇 400/422 降级）</option>
                  <option value="on">强制开启（不支持仍降级）</option>
                  <option value="off">关闭</option>
                </select>
              </div>
              <div className="admin-field">
                <label htmlFor="ai-max-round">单轮调用上限（0 不限）</label>
                <input
                  id="ai-max-round"
                  type="number"
                  min={0}
                  max={500}
                  step={1}
                  className="text-input mono"
                  value={aiMaxCallsPerRound}
                  onChange={(e) => setAiMaxCallsPerRound(e.target.value)}
                />
              </div>
              <div className="admin-field">
                <label htmlFor="ai-max-day">每日调用上限（0 不限）</label>
                <input
                  id="ai-max-day"
                  type="number"
                  min={0}
                  max={50000}
                  step={1}
                  className="text-input mono"
                  value={aiMaxCallsPerDay}
                  onChange={(e) => setAiMaxCallsPerDay(e.target.value)}
                />
              </div>
            </div>

            {/* 解耦加载的今日与近 7 日 AI 调用统计条 */}
            <div className="ai-usage-strip">
              <div className="ai-usage-strip-head">
                <span className="ai-usage-title">AI 调用用量统计（今日 / 近 7 日）</span>
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  disabled={aiUsageLoading}
                  onClick={() => void loadAiUsage()}
                >
                  <RefreshCw size={11} className={aiUsageLoading ? "spin" : ""} />
                  刷新统计
                </button>
              </div>
              {aiUsage ? (
                <div className="ai-usage-metrics mono">
                  <div>
                    <span className="ai-usage-k">今日调用</span>
                    <span className="ai-usage-v">
                      {aiUsage.today.calls}
                      {aiUsage.limits.max_calls_per_day > 0
                        ? ` / ${aiUsage.limits.max_calls_per_day}`
                        : " / 不限"}
                    </span>
                  </div>
                  <div>
                    <span className="ai-usage-k">近7日成功率</span>
                    <span className="ai-usage-v" style={{ color: "var(--accent-emerald)" }}>
                      {(aiUsage.summary.success_rate * 100).toFixed(1)}%
                    </span>
                  </div>
                  <div>
                    <span className="ai-usage-k">平均耗时</span>
                    <span className="ai-usage-v">{aiUsage.summary.avg_latency_ms} ms</span>
                  </div>
                  <div>
                    <span className="ai-usage-k">近7日 Token</span>
                    <span className="ai-usage-v">
                      {aiUsage.summary.total_tokens.toLocaleString()}
                    </span>
                  </div>
                  <div>
                    <span className="ai-usage-k">JSON降级 / 配额跳过</span>
                    <span className="ai-usage-v">
                      {aiUsage.summary.json_fallback_calls} / {aiUsage.summary.quota_skipped}
                    </span>
                  </div>
                </div>
              ) : (
                <div className="admin-field-hint">
                  {aiUsageLoading ? "正在加载 AI 调用统计..." : "暂无调用统计数据"}
                </div>
              )}
            </div>

            {aiTestResult && (
              <div
                className={`test-result-box ${aiTestResult.ok ? "ok" : "error"}`}
              >
                {aiTestResult.ok ? (
                  <CheckCircle2 size={15} />
                ) : (
                  <XCircle size={15} />
                )}
                <div className="test-result-body">
                  <div>
                    <strong>{aiTestResult.ok ? "连通成功" : "连通失败"}</strong>
                    {aiTestResult.latency_ms > 0 && (
                      <span className="mono"> · {aiTestResult.latency_ms} ms</span>
                    )}
                    {aiTestResult.model && (
                      <span className="mono"> · {aiTestResult.model}</span>
                    )}
                  </div>
                  <div className="test-result-msg">{aiTestResult.message}</div>
                </div>
              </div>
            )}

            <div className="admin-actions-row">
              <button
                type="button"
                className="btn"
                onClick={handleTestAi}
                disabled={aiTesting || aiSaving || aiSettingsLoading || aiActionLocked}
                title={aiActionLocked ? "请先成功加载 AI 配置或勾选确认覆盖损坏配置" : undefined}
              >
                <RefreshCw size={13} className={aiTesting ? "spin" : ""} />
                {aiTesting ? "测试中..." : "测试连通性"}
              </button>
              <button
                type="submit"
                className="btn btn-primary"
                disabled={aiSaving || aiTesting || aiSettingsLoading || aiActionLocked}
                title={aiActionLocked ? "请先成功加载 AI 配置或勾选确认覆盖损坏配置" : undefined}
              >
                <Save size={13} />
                {aiSaving ? "保存中..." : "保存 AI 配置"}
              </button>
            </div>
            {aiSettings?.updated_at && (
              <div className="admin-meta-foot mono">
                最近更新：{formatDateTime(aiSettings.updated_at)}
              </div>
            )}
          </form>
        </section>

        {/* 子页 2 结束 */}
      </div>

      {/* 子页 3：行情简报 */}
      <div style={{ display: adminSection === "digest" ? undefined : "none" }}>
        <AdminDigestSection
          onNotify={onNotify}
          onDataChanged={onDataChanged}
          onSettingsChange={setDigestSettingsSummary}
        />
      </div>

      {/* 子页 4：推送通知与订阅 */}
      <div style={{ display: adminSection === "notify" ? undefined : "none" }}>
        <AdminNotifySection
          vendors={vendors}
          onAuthError={childAuthErrorHandler}
          onNotify={onNotify}
        />
      </div>

      {/* 子页 7：账号与安全 */}
      <div
        className="admin-grid-top"
        style={{ display: adminSection === "security" ? undefined : "none" }}
      >
        {/* 账号与安全 */}
        <section className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <ShieldCheck size={16} color="var(--accent-cyan)" />
              账号与安全
            </div>
            <div className="tag-row">
              <span
                className={`badge ${
                  authStatus.admin_account_configured ? "badge-low" : "badge-neutral"
                }`}
              >
                {authStatus.admin_account_configured ? "已启用账号密码" : "未设置账号密码"}
              </span>
              {authStatus.admin_token_configured && (
                <span className="badge badge-info">已配置 ADMIN_TOKEN</span>
              )}
            </div>
          </div>

          {authStatus.can_setup_account ? (
            <form className="admin-form" onSubmit={handleSetupAdminAccount}>
              <div className="admin-inline-info">
                {isLocalBypass
                  ? "当前处于本地免登录直通模式。设置管理员账号密码后，管理后台及受保护写接口将切换为账号密码保护，并自动为当前浏览器签发登录会话。"
                  : "当前使用 ADMIN_TOKEN 登录，尚未初始化管理员账号密码。创建后即可直接使用账号密码登录后台，原有 ADMIN_TOKEN 仍可作为 API/运维令牌保留使用。"}
              </div>
              <div className="admin-field">
                <label htmlFor="setup-admin-username">管理员用户名（3~64 位）</label>
                <input
                  id="setup-admin-username"
                  type="text"
                  className="text-input"
                  placeholder="例如：admin"
                  value={setupUsername}
                  onChange={(e) => setSetupUsername(e.target.value)}
                  autoComplete="username"
                />
                <div className="admin-field-hint">
                  仅允许字母、数字、<code>_</code>、<code>-</code>、<code>.</code>、<code>@</code>。
                </div>
              </div>
              <div className="admin-form-grid-2">
                <div className="admin-field">
                  <label htmlFor="setup-admin-password">设置密码（8~128 位）</label>
                  <input
                    id="setup-admin-password"
                    type="password"
                    className="text-input"
                    placeholder="请输入高强度密码..."
                    value={setupPassword}
                    onChange={(e) => setSetupPassword(e.target.value)}
                    autoComplete="new-password"
                  />
                </div>
                <div className="admin-field">
                  <label htmlFor="setup-admin-confirm">确认密码</label>
                  <input
                    id="setup-admin-confirm"
                    type="password"
                    className="text-input"
                    placeholder="再次输入密码..."
                    value={setupConfirmPassword}
                    onChange={(e) => setSetupConfirmPassword(e.target.value)}
                    autoComplete="new-password"
                  />
                </div>
              </div>
              {setupError && <div className="admin-inline-error">{setupError}</div>}
              <div className="admin-actions-row">
                <button
                  type="submit"
                  className="btn btn-primary"
                  disabled={authActionBusy}
                >
                  <ShieldCheck size={13} />
                  {setupBusy ? "初始化中..." : "初始化管理员账号"}
                </button>
              </div>
            </form>
          ) : authStatus.admin_account_configured ? (
            <form className="admin-form" onSubmit={handleChangeAdminPassword}>
              <div className="admin-toggle-row">
                <div>
                  <div className="admin-toggle-label">
                    当前管理员账号：<span className="mono">{authStatus.username || "admin"}</span>
                  </div>
                  <div className="admin-field-hint">
                    密码使用 scrypt 加盐哈希存储于数据库；修改密码后将自动吊销其他设备的全部存量登录会话。
                  </div>
                </div>
              </div>

              <div className="admin-field">
                <label htmlFor="change-admin-username">管理员用户名（可选修改，3~64 位）</label>
                <input
                  id="change-admin-username"
                  type="text"
                  className="text-input"
                  placeholder="留空则保持当前用户名不变"
                  value={newUsernameInput}
                  onChange={(e) => setNewUsernameInput(e.target.value)}
                  autoComplete="username"
                />
              </div>

              {authMethod === "token" ? (
                <div className="admin-inline-info">
                  当前通过 <code>ADMIN_TOKEN</code> 认证，可直接重置管理员新密码与用户名（无需输入旧密码）。
                </div>
              ) : (
                <div className="admin-field">
                  <label htmlFor="change-current-password">当前密码</label>
                  <input
                    id="change-current-password"
                    type="password"
                    className="text-input"
                    placeholder="请输入当前管理员密码..."
                    value={currentPassword}
                    onChange={(e) => setCurrentPassword(e.target.value)}
                    autoComplete="current-password"
                  />
                </div>
              )}

              <div className="admin-form-grid-2">
                <div className="admin-field">
                  <label htmlFor="change-new-password">新密码（8~128 位）</label>
                  <input
                    id="change-new-password"
                    type="password"
                    className="text-input"
                    placeholder="请输入新密码..."
                    value={newPassword}
                    onChange={(e) => setNewPassword(e.target.value)}
                    autoComplete="new-password"
                  />
                </div>
                <div className="admin-field">
                  <label htmlFor="change-confirm-password">确认新密码</label>
                  <input
                    id="change-confirm-password"
                    type="password"
                    className="text-input"
                    placeholder="再次输入新密码..."
                    value={confirmNewPassword}
                    onChange={(e) => setConfirmNewPassword(e.target.value)}
                    autoComplete="new-password"
                  />
                </div>
              </div>

              {changePwdError && <div className="admin-inline-error">{changePwdError}</div>}
              <div className="admin-actions-row">
                <button
                  type="submit"
                  className="btn btn-primary"
                  disabled={authActionBusy}
                >
                  <Save size={13} />
                  {changePwdBusy
                    ? "保存中..."
                    : authMethod === "token"
                      ? "重置管理员密码"
                      : "修改管理员密码"}
                </button>
              </div>
              <div className="admin-meta-foot">
                忘记密码时，可在服务器执行{" "}
                <code>python -m app.admin_cli reset-password</code> 重置。
              </div>
            </form>
          ) : null}
        </section>

        {/* 认证与会话安全说明 */}
        <section className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <KeyRound size={16} color="var(--accent-emerald)" />
              认证与会话安全说明
            </div>
            <span className="badge badge-info">安全基线</span>
          </div>
          <div className="admin-ops-list">
            <div className="admin-op-card">
              <div className="admin-op-title">当前会话与凭据机制</div>
              <div className="admin-field-hint">
                管理员密码采用 <code>scrypt</code> 随机盐哈希存储；登录会话采用 <code>HttpOnly</code> +{" "}
                <code>SameSite=Lax</code> Cookie，数据库仅保存 SHA-256 摘要，写请求强制校验同源与 CSRF 头。
              </div>
              <div className="admin-meta-foot mono">
                当前认证方式：{authBadgeText}
                {runtimeLoaded && runtimeSettings
                  ? ` · 新会话有效期：${runtimeSettings.session_ttl_hours} 小时`
                  : ""}
              </div>
              <div className="tag-row" style={{ marginTop: 4 }}>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => setAdminSection("system")}
                >
                  <SlidersHorizontal size={12} />
                  调整登录有效期
                </button>
              </div>
            </div>

            <div className="admin-op-card">
              <div className="admin-op-title">服务器运维 CLI 常用命令</div>
              <div className="admin-field-hint">
                如忘记密码或需在无浏览器环境下查看账号状态，可在服务端直接执行：
              </div>
              <div className="admin-code-box mono">
                <div># 强制重置密码并吊销全部存量登录会话</div>
                <div>python -m app.admin_cli reset-password</div>
                <div style={{ marginTop: 6 }}># 查看初始化状态与活跃会话数量</div>
                <div>python -m app.admin_cli status</div>
              </div>
            </div>
          </div>
        </section>
      </div>

      {/* 分区 2：监听的 VPS 厂家与机型词典 */}
      <section
        className="panel"
        style={{ display: adminSection === "vendors" ? undefined : "none" }}
      >
        <div className="panel-header">
          <div className="panel-title">
            <Server size={16} color="var(--accent-violet)" />
            监听的 VPS 厂家与机型词典
            <span className="badge badge-neutral mono">共 {vendors.length} 家</span>
          </div>
          <div className="filter-row">
            <button
              type="button"
              className="btn btn-primary btn-sm"
              onClick={handleStartCreateVendor}
            >
              <Plus size={13} />
              新增厂家
            </button>
            <div className="admin-reset-wrap">
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => setResetMenuOpen((o) => !o)}
                disabled={resetBusy}
              >
                <RotateCcw size={13} />
                恢复默认词典
              </button>
              {resetMenuOpen && (
                <div className="admin-reset-popover">
                  <div className="admin-reset-title">选择恢复模式</div>
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={resetBusy}
                    onClick={() => void handleResetDefaults("merge")}
                  >
                    补充缺失默认厂家（保留自定义）
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger btn-sm"
                    disabled={resetBusy}
                    onClick={() => void handleResetDefaults("replace")}
                  >
                    全量重置为内置词典（覆盖全部）
                  </button>
                </div>
              )}
            </div>
          </div>
        </div>

        <div className="admin-vendor-layout">
          {/* 左侧厂家列表 */}
          <div className="admin-vendor-sidebar">
            <div className="admin-search-input-wrap">
              <Search size={14} className="admin-search-icon" />
              <input
                type="text"
                className="text-input admin-search-input"
                placeholder="搜索厂家名、ID 或别名..."
                value={vendorSearch}
                onChange={(e) => setVendorSearch(e.target.value)}
              />
            </div>

            <div className="admin-vendor-list">
              {filteredVendors.length === 0 ? (
                <div className="empty-state">无匹配厂家</div>
              ) : (
                filteredVendors.map((v) => {
                  const active = !isCreatingVendor && selectedVendorId === v.vendor_id;
                  return (
                    <div
                      key={v.vendor_id}
                      className={`admin-vendor-item ${active ? "active" : ""} ${
                        !v.enabled ? "disabled-item" : ""
                      }`}
                      onClick={() => handleSelectVendor(v.vendor_id)}
                      role="button"
                      tabIndex={0}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          handleSelectVendor(v.vendor_id);
                        }
                      }}
                    >
                      <div className="admin-vendor-item-top">
                        <div className="admin-vendor-item-name">
                          <span>{v.name}</span>
                          <span className="admin-vendor-id mono">{v.vendor_id}</span>
                        </div>
                        <button
                          type="button"
                          className={`badge ${v.enabled ? "badge-low" : "badge-neutral"}`}
                          title="点击快速启用/停用该厂家"
                          disabled={togglingVendorId === v.vendor_id}
                          onClick={(e) => {
                            e.stopPropagation();
                            void handleQuickToggleVendor(v);
                          }}
                        >
                          {v.enabled ? "启用" : "停用"}
                        </button>
                      </div>
                      <div className="admin-vendor-item-meta">
                        <span className={`badge ${v.priority === 1 ? "badge-info" : "badge-neutral"}`}>
                          P{v.priority}
                        </span>
                        <span className="mono">{v.skus.length} 机型</span>
                        <span className="mono">{v.aliases.length} 别名</span>
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </div>

          {/* 右侧编辑区 */}
          <div className="admin-vendor-editor">
            {!isCreatingVendor && !selectedVendorId ? (
              <div className="empty-state">
                请从左侧选择一个厂家编辑，或点击右上角「新增厂家」。
              </div>
            ) : (
              <form className="admin-form" onSubmit={handleSaveVendor}>
                <div className="admin-editor-head">
                  <div>
                    <div className="admin-editor-title">
                      {isCreatingVendor ? "新增 VPS 厂家" : `编辑厂家：${draft.name || draft.vendor_id}`}
                    </div>
                    <div className="admin-field-hint">
                      停用厂家后将不再参与规则匹配、具体 SKU 白名单及前台行情筛选。
                    </div>
                  </div>
                  <label className="toggle-switch" title="启用/停用此厂家">
                    <input
                      type="checkbox"
                      checked={draft.enabled}
                      onChange={(e) =>
                        setDraft((prev) => ({ ...prev, enabled: e.target.checked }))
                      }
                    />
                    <span className="toggle-slider" />
                  </label>
                </div>

                <div className="admin-form-grid-3">
                  <div className="admin-field">
                    <label htmlFor="vendor-id-input">厂家 ID（唯一标识）</label>
                    <input
                      id="vendor-id-input"
                      type="text"
                      className="text-input mono"
                      placeholder="例如：mycloud"
                      value={draft.vendor_id}
                      disabled={!isCreatingVendor}
                      onChange={(e) =>
                        setDraft((prev) => ({ ...prev, vendor_id: e.target.value.toLowerCase() }))
                      }
                    />
                  </div>
                  <div className="admin-field">
                    <label htmlFor="vendor-name-input">厂家标准名</label>
                    <input
                      id="vendor-name-input"
                      type="text"
                      className="text-input"
                      placeholder="例如：MyCloud"
                      value={draft.name}
                      onChange={(e) =>
                        setDraft((prev) => ({ ...prev, name: e.target.value }))
                      }
                    />
                  </div>
                  <div className="admin-field">
                    <label htmlFor="vendor-priority-select">优先级</label>
                    <select
                      id="vendor-priority-select"
                      className="select-input"
                      value={draft.priority}
                      onChange={(e) =>
                        setDraft((prev) => ({ ...prev, priority: Number(e.target.value) }))
                      }
                    >
                      <option value={1}>P1 · 重点监控优先</option>
                      <option value={2}>P2 · 常规监控</option>
                      <option value={3}>P3 · 低优先级</option>
                    </select>
                  </div>
                </div>

                <div className="admin-form-grid-2">
                  <div className="admin-field">
                    <label htmlFor="vendor-display-input">前台展示名称（可选）</label>
                    <input
                      id="vendor-display-input"
                      type="text"
                      className="text-input"
                      placeholder="例如：DMIT（大妈）"
                      value={draft.display_name}
                      onChange={(e) =>
                        setDraft((prev) => ({ ...prev, display_name: e.target.value }))
                      }
                    />
                  </div>
                  <div className="admin-field">
                    <label htmlFor="vendor-aliases-input">匹配别名（逗号或换行分隔）</label>
                    <input
                      id="vendor-aliases-input"
                      type="text"
                      className="text-input"
                      placeholder="例如：mycloud, 麦云, mc"
                      value={draft.aliasesText}
                      onChange={(e) =>
                        setDraft((prev) => ({ ...prev, aliasesText: e.target.value }))
                      }
                    />
                  </div>
                </div>

                {parsedAliasesPreview.length > 0 && (
                  <div className="tag-row">
                    {parsedAliasesPreview.map((alias) => (
                      <span key={alias} className="badge badge-neutral">
                        {alias}
                      </span>
                    ))}
                  </div>
                )}

                {/* SKU 列表编辑 */}
                <div className="admin-sku-section">
                  <div className="admin-sku-section-head">
                    <div className="admin-op-title">
                      机型 SKU 词典（{draft.skus.length} 项）
                    </div>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={handleAddSkuRow}
                    >
                      <Plus size={13} />
                      添加机型 SKU
                    </button>
                  </div>

                  {draft.skus.length === 0 ? (
                    <div className="admin-empty-mini">
                      暂未配置具体 SKU，命中商家别名时将归类为「{draft.name || "该厂家"} 通用机型」。
                    </div>
                  ) : (
                    <div className="admin-sku-list">
                      {draft.skus.map((sku, idx) => (
                        <div key={idx} className="admin-sku-card">
                          <div className="admin-sku-card-head">
                            <span className="badge badge-info mono">SKU #{idx + 1}</span>
                            <button
                              type="button"
                              className="btn btn-ghost btn-sm"
                              onClick={() => handleRemoveSkuRow(idx)}
                            >
                              <Trash2 size={12} />
                              移除
                            </button>
                          </div>

                          <div className="admin-form-grid-3">
                            <div className="admin-field">
                              <label>SKU Key（格式：vendor_id:model）</label>
                              <input
                                type="text"
                                className="text-input mono"
                                placeholder={`${draft.vendor_id || "vendor"}:model-name`}
                                value={sku.sku_key}
                                onChange={(e) =>
                                  handleUpdateSkuField(idx, "sku_key", e.target.value)
                                }
                              />
                            </div>
                            <div className="admin-field">
                              <label>显示名称</label>
                              <input
                                type="text"
                                className="text-input"
                                placeholder="例如：MyCloud LAX Pro"
                                value={sku.label}
                                onChange={(e) =>
                                  handleUpdateSkuField(idx, "label", e.target.value)
                                }
                              />
                            </div>
                            <div className="admin-field">
                              <label>地区代码（可选）</label>
                              <input
                                type="text"
                                className="text-input mono"
                                placeholder="LAX / TYO / HKG / SIN"
                                value={sku.region}
                                onChange={(e) =>
                                  handleUpdateSkuField(idx, "region", e.target.value)
                                }
                              />
                            </div>
                          </div>

                          <div className="admin-form-grid-3">
                            <div className="admin-field">
                              <label>默认续费价（可选）</label>
                              <input
                                type="number"
                                step="0.01"
                                className="text-input mono"
                                placeholder="如 39.9"
                                value={sku.default_renew_price}
                                onChange={(e) =>
                                  handleUpdateSkuField(idx, "default_renew_price", e.target.value)
                                }
                              />
                            </div>
                            <div className="admin-field">
                              <label>默认币种</label>
                              <select
                                className="select-input"
                                value={sku.default_renew_currency}
                                onChange={(e) =>
                                  handleUpdateSkuField(idx, "default_renew_currency", e.target.value)
                                }
                              >
                                <option value="">不指定</option>
                                <option value="USD">USD</option>
                                <option value="CNY">CNY</option>
                                <option value="CAD">CAD</option>
                                <option value="EUR">EUR</option>
                                <option value="HKD">HKD</option>
                                <option value="JPY">JPY</option>
                              </select>
                            </div>
                            <div className="admin-field">
                              <label>默认周期</label>
                              <select
                                className="select-input"
                                value={sku.default_billing_cycle}
                                onChange={(e) =>
                                  handleUpdateSkuField(idx, "default_billing_cycle", e.target.value)
                                }
                              >
                                <option value="">不指定</option>
                                <option value="monthly">月付 (monthly)</option>
                                <option value="quarterly">季付 (quarterly)</option>
                                <option value="semi_annual">半年付 (semi_annual)</option>
                                <option value="yearly">年付 (yearly)</option>
                                <option value="biennial">两年付 (biennial)</option>
                                <option value="triennial">三年付 (triennial)</option>
                              </select>
                            </div>
                          </div>

                          <div className="admin-form-grid-2">
                            <div className="admin-field">
                              <label>匹配正则（patterns，每行一条）</label>
                              <textarea
                                className="text-input admin-textarea mono"
                                rows={3}
                                placeholder="例如：lax[\s._-]*pro"
                                value={sku.patternsText}
                                onChange={(e) =>
                                  handleUpdateSkuField(idx, "patternsText", e.target.value)
                                }
                              />
                            </div>
                            <div className="admin-field">
                              <label>独立匹配正则（standalone_patterns，无需商家名，每行一条）</label>
                              <textarea
                                className="text-input admin-textarea mono"
                                rows={3}
                                placeholder="仅填写高辨识度独占型号，避免误匹配"
                                value={sku.standalonePatternsText}
                                onChange={(e) =>
                                  handleUpdateSkuField(
                                    idx,
                                    "standalonePatternsText",
                                    e.target.value
                                  )
                                }
                              />
                            </div>
                          </div>

                          <div className="admin-field">
                            <label>排除正则（negative_patterns，可选，每行一条）</label>
                            <textarea
                              className="text-input admin-textarea mono"
                              rows={2}
                              placeholder="命中这些正则时跳过此 SKU"
                              value={sku.negativePatternsText}
                              onChange={(e) =>
                                handleUpdateSkuField(idx, "negativePatternsText", e.target.value)
                              }
                            />
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                <div className="admin-editor-footer">
                  <div className="tag-row">
                    {!isCreatingVendor && selectedVendorId && (
                      confirmDeleteId === selectedVendorId ? (
                        <>
                          <button
                            type="button"
                            className="btn btn-danger btn-sm"
                            disabled={vendorSaving}
                            onClick={() => void handleDeleteVendor(selectedVendorId)}
                          >
                            确认删除 {selectedVendorId}
                          </button>
                          <button
                            type="button"
                            className="btn btn-ghost btn-sm"
                            onClick={() => setConfirmDeleteId(null)}
                          >
                            取消
                          </button>
                        </>
                      ) : (
                        <button
                          type="button"
                          className="btn btn-danger"
                          disabled={vendorSaving}
                          onClick={() => setConfirmDeleteId(selectedVendorId)}
                        >
                          <Trash2 size={13} />
                          删除厂家
                        </button>
                      )
                    )}
                  </div>

                  <div className="tag-row">
                    {isCreatingVendor && (
                      <button
                        type="button"
                        className="btn"
                        onClick={() => {
                          setIsCreatingVendor(false);
                          if (!selectedVendorId && vendors.length > 0) {
                            setSelectedVendorId(vendors[0].vendor_id);
                          }
                        }}
                      >
                        取消新增
                      </button>
                    )}
                    <button
                      type="submit"
                      className="btn btn-primary"
                      disabled={vendorSaving}
                    >
                      <Save size={13} />
                      {vendorSaving
                        ? "保存中..."
                        : isCreatingVendor
                          ? "创建厂家"
                          : "保存厂家配置"}
                    </button>
                  </div>
                </div>
              </form>
            )}
          </div>
        </div>
      </section>

      {/* 子页 6：解析质量与调试（含动态汇率与非 VPS 过滤词） */}
      <div
        className="admin-stack-section"
        style={{ display: adminSection === "parser" ? undefined : "none" }}
      >
        <AdminParserSection
          vendors={vendors}
          reparseBusy={reparseBusy}
          reparsePending={reparsePending}
          reparsePendingNotice={reparsePendingNotice}
          reparseChecking={reparseChecking}
          lastReparse={lastReparse}
          reparseFinishSeq={reparseFinishSeq}
          onTriggerReparse={executeReparse}
          onCheckReparseStatus={handleCheckReparseStatus}
          onAuthError={childAuthErrorHandler}
          onNotify={onNotify}
        />
        <AdminRuntimeRulesSection
          onAuthError={childAuthErrorHandler}
          onDataChanged={onDataChanged}
          onNotify={onNotify}
        />
      </div>

      {/* 子页 8：服务开关与 API 访问白名单 */}
      {adminSection === "services" && (
        <AdminServicesSection
          onAuthError={childAuthErrorHandler}
          onServicePolicyChanged={onServicePolicyChanged}
          onNotify={onNotify}
        />
      )}
    </div>
  );
}

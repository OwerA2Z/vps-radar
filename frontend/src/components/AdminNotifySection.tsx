import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Bell,
  CheckCircle2,
  Plus,
  RefreshCw,
  Save,
  Send,
  Trash2,
  XCircle,
} from "lucide-react";
import { api, formatDateTime, isAbortError } from "../api";
import type {
  AdminVendorConfig,
  NotifyAlertType,
  NotifyChannelId,
  NotifyCustomSubscription,
  NotifyLogItem,
  NotifyMinSeverity,
  NotifySettingsResponse,
  NotifySettingsUpdatePayload,
  NotifySubDirection,
  NotifyTestResponse,
} from "../types";

interface AdminNotifySectionProps {
  vendors: AdminVendorConfig[];
  onAuthError: (err: unknown, fallback: string) => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

interface EditableSub {
  id: string;
  name: string;
  enabled: boolean;
  sku_key: string;
  direction: NotifySubDirection;
  max_net_premium_cny: string;
  historical_low: boolean;
  region: string;
  min_net_premium_cny: string;
  min_residual_cny: string;
  min_discount_below_median_cny: string;
}

const ALERT_TYPE_OPTIONS: { value: NotifyAlertType; label: string; desc: string }[] = [
  { value: "bargain_drop", label: "低价漏油", desc: "挂单显著低于同机型基准中位数" },
  { value: "price_spike", label: "高溢价偏离", desc: "挂单显著高于同机型基准中位数" },
  { value: "flip_loop", label: "同机低收高出", desc: "同账号短期内低收高出形成闭环" },
  { value: "high_freq_trader", label: "高频出货", desc: "近 30 天内同一账号频繁出货" },
];

function subToEditable(s: NotifyCustomSubscription): EditableSub {
  return {
    id: s.id,
    name: s.name,
    enabled: s.enabled,
    sku_key: s.sku_key,
    direction: s.direction,
    historical_low: !!s.historical_low,
    region: s.region || "",
    min_net_premium_cny: String(s.min_net_premium_cny ?? ""),
    min_residual_cny: String(s.min_residual_cny ?? ""),
    max_net_premium_cny:
      s.max_net_premium_cny !== null && s.max_net_premium_cny !== undefined
        ? String(s.max_net_premium_cny)
        : "",
    min_discount_below_median_cny:
      s.min_discount_below_median_cny !== null && s.min_discount_below_median_cny !== undefined
        ? String(s.min_discount_below_median_cny)
        : "",
  };
}

function makeSubId(): string {
  return `sub_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
}

export function AdminNotifySection({
  vendors,
  onAuthError,
  onNotify,
}: AdminNotifySectionProps) {
  // 配置加载与日志加载彻底解耦，避免日志失败导致配置未回填或误保存覆盖服务端配置
  const [settingsLoading, setSettingsLoading] = useState(true);
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [settingsError, setSettingsError] = useState<string | null>(null);
  const [settings, setSettings] = useState<NotifySettingsResponse | null>(null);
  const [saving, setSaving] = useState(false);

  // 全局与通道草稿状态
  const [enabled, setEnabled] = useState(false);

  const [tgEnabled, setTgEnabled] = useState(false);
  const [tgApiBase, setTgApiBase] = useState("https://api.telegram.org");
  const [tgChatId, setTgChatId] = useState("");
  const [tgBotToken, setTgBotToken] = useState("");
  const [tgClearToken, setTgClearToken] = useState(false);

  const [barkEnabled, setBarkEnabled] = useState(false);
  const [barkServerUrl, setBarkServerUrl] = useState("https://api.day.app");
  const [barkDeviceKey, setBarkDeviceKey] = useState("");
  const [barkClearKey, setBarkClearKey] = useState(false);
  const [barkGroup, setBarkGroup] = useState("VPS Radar");
  const [barkSound, setBarkSound] = useState("");

  const [feishuEnabled, setFeishuEnabled] = useState(false);
  const [feishuWebhookUrl, setFeishuWebhookUrl] = useState("");
  const [feishuClearUrl, setFeishuClearUrl] = useState(false);
  const [feishuSecret, setFeishuSecret] = useState("");
  const [feishuClearSecret, setFeishuClearSecret] = useState(false);

  const [whEnabled, setWhEnabled] = useState(false);
  const [whUrl, setWhUrl] = useState("");
  const [whClearUrl, setWhClearUrl] = useState(false);
  const [whBearerToken, setWhBearerToken] = useState("");
  const [whClearToken, setWhClearToken] = useState(false);

  // 预警规则与自定义订阅状态
  const [alertTypes, setAlertTypes] = useState<NotifyAlertType[]>([
    "bargain_drop",
    "price_spike",
    "flip_loop",
    "high_freq_trader",
  ]);
  const [minSeverity, setMinSeverity] = useState<NotifyMinSeverity>("info");
  const [maxPerRound, setMaxPerRound] = useState("10");
  const [quietEnabled, setQuietEnabled] = useState(false);
  const [quietStart, setQuietStart] = useState("23:00");
  const [quietEnd, setQuietEnd] = useState("08:00");
  const [subscriptions, setSubscriptions] = useState<EditableSub[]>([]);

  // 通道测试状态（按通道维护序号，草稿修改立即作废旧测试结果）
  const [testingChannel, setTestingChannel] = useState<NotifyChannelId | null>(null);
  const [testResults, setTestResults] = useState<Partial<Record<NotifyChannelId, NotifyTestResponse>>>({});
  const testSeqRef = useRef<Record<NotifyChannelId, number>>({
    telegram: 0,
    bark: 0,
    feishu: 0,
    webhook: 0,
  });

  // 推送日志独立状态
  const [logs, setLogs] = useState<NotifyLogItem[]>([]);
  const [logsLoading, setLogsLoading] = useState(false);
  const [logsError, setLogsError] = useState<string | null>(null);

  const invalidateChannelTest = useCallback((channel: NotifyChannelId) => {
    testSeqRef.current[channel] += 1;
    setTestResults((prev) => {
      if (!prev[channel]) return prev;
      const next = { ...prev };
      delete next[channel];
      return next;
    });
  }, []);

  const skuOptions = useMemo(() => {
    const opts: { value: string; label: string }[] = [];
    for (const v of vendors) {
      for (const s of v.skus || []) {
        opts.push({
          value: s.sku_key,
          label: `${v.name} · ${s.label} (${s.sku_key})`,
        });
      }
    }
    return opts;
  }, [vendors]);

  const applySettings = useCallback((cfg: NotifySettingsResponse) => {
    testSeqRef.current = {
      telegram: testSeqRef.current.telegram + 1,
      bark: testSeqRef.current.bark + 1,
      feishu: testSeqRef.current.feishu + 1,
      webhook: testSeqRef.current.webhook + 1,
    };
    setTestResults({});
    setSettings(cfg);
    setSettingsLoaded(true);
    setSettingsError(null);
    setEnabled(cfg.enabled);

    setTgEnabled(cfg.channels.telegram.enabled);
    setTgApiBase(cfg.channels.telegram.api_base || "https://api.telegram.org");
    setTgChatId(cfg.channels.telegram.chat_id || "");
    setTgBotToken("");
    setTgClearToken(false);

    setBarkEnabled(cfg.channels.bark.enabled);
    setBarkServerUrl(cfg.channels.bark.server_url || "https://api.day.app");
    setBarkDeviceKey("");
    setBarkClearKey(false);
    setBarkGroup(cfg.channels.bark.group || "");
    setBarkSound(cfg.channels.bark.sound || "");

    setFeishuEnabled(cfg.channels.feishu.enabled);
    setFeishuWebhookUrl("");
    setFeishuClearUrl(false);
    setFeishuSecret("");
    setFeishuClearSecret(false);

    setWhEnabled(cfg.channels.webhook.enabled);
    setWhUrl("");
    setWhClearUrl(false);
    setWhBearerToken("");
    setWhClearToken(false);

    setAlertTypes(cfg.rules.alert_types || []);
    setMinSeverity(cfg.rules.min_severity || "info");
    setMaxPerRound(String(cfg.rules.max_per_round ?? 10));
    setQuietEnabled(Boolean(cfg.rules.quiet_hours_enabled));
    setQuietStart(cfg.rules.quiet_hours_start || "23:00");
    setQuietEnd(cfg.rules.quiet_hours_end || "08:00");
    setSubscriptions((cfg.rules.custom_subscriptions || []).map(subToEditable));
  }, []);

  const loadSettings = useCallback(
    async (signal?: AbortSignal) => {
      setSettingsLoading(true);
      setSettingsError(null);
      try {
        const cfg = await api.getAdminNotifySettings(signal);
        if (signal?.aborted) return;
        if (cfg.source === "error") {
          setSettings(cfg);
          setSettingsLoaded(false);
          setSettingsError(
            "读取服务端推送配置失败，为防止默认空白配置覆盖已有配置，已锁定保存与测试，请检查数据库后重试"
          );
          return;
        }
        applySettings(cfg);
      } catch (err) {
        if (isAbortError(err)) return;
        const msg = err instanceof Error ? err.message : "加载推送配置失败";
        setSettingsLoaded(false);
        setSettingsError(msg);
        onAuthError(err, "加载推送配置失败");
      } finally {
        if (!signal?.aborted) {
          setSettingsLoading(false);
        }
      }
    },
    [applySettings, onAuthError]
  );

  const loadLogs = useCallback(
    async (signal?: AbortSignal) => {
      setLogsLoading(true);
      setLogsError(null);
      try {
        const res = await api.getAdminNotifyLogs(50, signal);
        if (!signal?.aborted) {
          setLogs(res.items);
        }
      } catch (err) {
        if (isAbortError(err)) return;
        const msg = err instanceof Error ? err.message : "加载推送记录失败";
        setLogsError(msg);
        onAuthError(err, "加载推送记录失败");
      } finally {
        if (!signal?.aborted) {
          setLogsLoading(false);
        }
      }
    },
    [onAuthError]
  );

  useEffect(() => {
    const settingsController = new AbortController();
    const logsController = new AbortController();
    void loadSettings(settingsController.signal);
    void loadLogs(logsController.signal);
    return () => {
      settingsController.abort();
      logsController.abort();
    };
  }, [loadSettings, loadLogs]);

  const toggleAlertType = (t: NotifyAlertType) => {
    setAlertTypes((prev) =>
      prev.includes(t) ? prev.filter((item) => item !== t) : [...prev, t]
    );
  };

  const handleAddSubscription = () => {
    setSubscriptions((prev) => [
      ...prev,
      {
        id: makeSubId(),
        name: `订阅规则 ${prev.length + 1}`,
        enabled: true,
        sku_key: "watched",
        direction: "sell",
        max_net_premium_cny: "",
        historical_low: false, region:"", min_net_premium_cny:"", min_residual_cny:"",
        min_discount_below_median_cny: "",
      },
    ]);
  };

  const updateSub = (index: number, patch: Partial<EditableSub>) => {
    setSubscriptions((prev) =>
      prev.map((item, idx) => (idx === index ? { ...item, ...patch } : item))
    );
  };

  const removeSub = (index: number) => {
    setSubscriptions((prev) => prev.filter((_, idx) => idx !== index));
  };

  const buildChannelDraft = (channel: NotifyChannelId): Record<string, unknown> => {
    if (channel === "telegram") {
      return {
        enabled: tgEnabled,
        api_base: tgApiBase.trim() || "https://api.telegram.org",
        chat_id: tgChatId.trim(),
        bot_token: tgBotToken.trim() || null,
        clear_bot_token: tgClearToken,
      };
    }
    if (channel === "bark") {
      return {
        enabled: barkEnabled,
        server_url: barkServerUrl.trim() || "https://api.day.app",
        device_key: barkDeviceKey.trim() || null,
        clear_device_key: barkClearKey,
        group: barkGroup.trim(),
        sound: barkSound.trim(),
      };
    }
    if (channel === "feishu") {
      return {
        enabled: feishuEnabled,
        webhook_url: feishuWebhookUrl.trim() || null,
        clear_webhook_url: feishuClearUrl,
        secret: feishuSecret.trim() || null,
        clear_secret: feishuClearSecret,
      };
    }
    return {
      enabled: whEnabled,
      url: whUrl.trim() || null,
      clear_url: whClearUrl,
      bearer_token: whBearerToken.trim() || null,
      clear_bearer_token: whClearToken,
    };
  };

  const handleTestChannel = async (channel: NotifyChannelId) => {
    if (!settingsLoaded || testingChannel) return;
    const seq = ++testSeqRef.current[channel];
    setTestingChannel(channel);
    setTestResults((prev) => {
      const next = { ...prev };
      delete next[channel];
      return next;
    });
    try {
      const res = await api.testAdminNotifyChannel({
        channel,
        config: buildChannelDraft(channel),
      });
      if (testSeqRef.current[channel] !== seq) return;
      setTestResults((prev) => ({ ...prev, [channel]: res }));
      onNotify(
        res.ok ? `${channel} 测试发送成功（${res.latency_ms} ms）` : `${channel} 测试失败：${res.message}`,
        !res.ok
      );
    } catch (err) {
      if (testSeqRef.current[channel] !== seq) return;
      const msg = err instanceof Error ? err.message : "测试推送失败";
      setTestResults((prev) => ({
        ...prev,
        [channel]: { ok: false, channel, latency_ms: 0, message: msg },
      }));
      onAuthError(err, "测试推送失败");
    } finally {
      setTestingChannel((cur) => (cur === channel ? null : cur));
    }
  };

  const handleSave = async (e: FormEvent) => {
    e.preventDefault();
    if (!settingsLoaded || saving) return;

    const mpr = Number(maxPerRound);
    if (!Number.isInteger(mpr) || mpr < 1 || mpr > 50) {
      onNotify("单轮推送上限必须为 1~50 之间的整数", true);
      return;
    }

    const parsedSubs: NotifyCustomSubscription[] = [];
    for (const s of subscriptions) {
      const name = s.name.trim();
      const skuKey = s.sku_key.trim();
      if (!name || !skuKey) {
        onNotify("自定义订阅规则的名称与目标机型不能为空", true);
        return;
      }
      const maxPremStr = s.max_net_premium_cny.trim();
      const minDiscStr = s.min_discount_below_median_cny.trim();
      const maxPrem = maxPremStr !== "" ? Number(maxPremStr) : null;
      const minDisc = minDiscStr !== "" ? Number(minDiscStr) : null;
      if (maxPrem !== null && !Number.isFinite(maxPrem)) {
        onNotify(`订阅规则「${name}」的净溢价上限必须为数字`, true);
        return;
      }
      if (minDisc !== null && (!Number.isFinite(minDisc) || minDisc < 0)) {
        onNotify(`订阅规则「${name}」的低于中位数幅度必须为非负数字`, true);
        return;
      }
      parsedSubs.push({
        id: s.id || makeSubId(),
        name,
        enabled: s.enabled,
        sku_key: skuKey,
        direction: s.direction,
        max_net_premium_cny: maxPrem,
        historical_low: s.historical_low,
        region: s.region.trim(),
        min_net_premium_cny: s.min_net_premium_cny ? Number(s.min_net_premium_cny) : null,
        min_residual_cny: s.min_residual_cny ? Number(s.min_residual_cny) : null,
        min_discount_below_median_cny: minDisc,
      });
    }

    const payload: NotifySettingsUpdatePayload = {
      enabled,
      channels: {
        telegram: {
          enabled: tgEnabled,
          api_base: tgApiBase.trim() || "https://api.telegram.org",
          chat_id: tgChatId.trim(),
          bot_token: tgBotToken.trim() || null,
          clear_bot_token: tgClearToken,
        },
        bark: {
          enabled: barkEnabled,
          server_url: barkServerUrl.trim() || "https://api.day.app",
          group: barkGroup.trim(),
          sound: barkSound.trim(),
          device_key: barkDeviceKey.trim() || null,
          clear_device_key: barkClearKey,
        },
        feishu: {
          enabled: feishuEnabled,
          webhook_url: feishuWebhookUrl.trim() || null,
          clear_webhook_url: feishuClearUrl,
          secret: feishuSecret.trim() || null,
          clear_secret: feishuClearSecret,
        },
        webhook: {
          enabled: whEnabled,
          url: whUrl.trim() || null,
          clear_url: whClearUrl,
          bearer_token: whBearerToken.trim() || null,
          clear_bearer_token: whClearToken,
        },
      },
      rules: {
        alert_types: alertTypes,
        min_severity: minSeverity,
        max_per_round: mpr,
        quiet_hours_enabled: quietEnabled,
        quiet_hours_start: quietStart.trim() || "23:00",
        quiet_hours_end: quietEnd.trim() || "08:00",
        custom_subscriptions: parsedSubs,
      },
    };

    setSaving(true);
    try {
      const updated = await api.saveAdminNotifySettings(payload);
      applySettings(updated);
      onNotify("推送通道与订阅规则已保存并实时生效");
    } catch (err) {
      onAuthError(err, "保存推送配置失败");
    } finally {
      setSaving(false);
    }
  };

  const renderTestBox = (channel: NotifyChannelId) => {
    const res = testResults[channel];
    if (!res) return null;
    return (
      <div className={`test-result-box ${res.ok ? "ok" : "error"}`}>
        {res.ok ? <CheckCircle2 size={14} /> : <XCircle size={14} />}
        <div className="test-result-body">
          <div>
            <strong>{res.ok ? "测试成功" : "测试失败"}</strong>
            {res.latency_ms > 0 && <span className="mono"> · {res.latency_ms} ms</span>}
          </div>
          <div className="test-result-msg">{res.message}</div>
        </div>
      </div>
    );
  };

  const hasWatchedSub = subscriptions.some((s) => s.sku_key.trim() === "watched");

  return (
    <div className="notify-admin-wrap">
      {!settingsLoaded ? (
        <section className="panel">
          {settingsLoading ? (
            <div className="empty-state">正在加载实时推送配置...</div>
          ) : (
            <div className="empty-state">
              <div className="admin-inline-error" style={{ maxWidth: 520, margin: "0 auto 12px" }}>
                推送配置加载失败：{settingsError || "无法读取当前配置"}。为防止空白默认值覆盖服务端已有配置，已禁用保存操作。
              </div>
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => void loadSettings()}
              >
                <RefreshCw size={13} />
                重新加载配置
              </button>
            </div>
          )}
        </section>
      ) : (
        <form className="admin-form" onSubmit={handleSave}>
          {/* 全局开关 */}
          <section className="panel">
            <div className="panel-header">
              <div className="panel-title">
                <Bell size={16} color="var(--accent-cyan)" />
                实时推送总控与通道配置
              </div>
              <div className="tag-row">
                <span className={`badge ${enabled ? "badge-low" : "badge-neutral"}`}>
                  {enabled ? "已开启推送" : "已关闭推送"}
                </span>
                {settings?.source === "error" && (
                  <span className="badge badge-high">读取异常（已安全关闭）</span>
                )}
                <button
                  type="submit"
                  className="btn btn-primary btn-sm"
                  disabled={!settingsLoaded || saving}
                >
                  <Save size={13} />
                  {saving ? "保存中..." : "保存全部推送配置"}
                </button>
              </div>
            </div>

            <div className="admin-toggle-row" style={{ marginBottom: 14 }}>
              <div>
                <div className="admin-toggle-label">启用实时推送通知</div>
                <div className="admin-field-hint">
                  仅在真实 RSS 增量同步提交后触发（首次冷启动、演示数据、历史重解析均不会触发推送）；所有敏感凭据与含令牌 URL 仅后端脱敏回显。
                </div>
              </div>
              <label className="toggle-switch">
                <input
                  type="checkbox"
                  checked={enabled}
                  onChange={(e) => setEnabled(e.target.checked)}
                />
                <span className="toggle-slider" />
              </label>
            </div>

            {/* 4 大通道配置卡片 */}
            <div className="notify-channel-grid">
              {/* Telegram */}
              <div className="notify-channel-card">
                <div className="notify-channel-head">
                  <div>
                    <div className="admin-op-title">Telegram Bot</div>
                    <div className="admin-field-hint">通过 sendMessage 接口推送至个人或群组</div>
                  </div>
                  <label className="toggle-switch">
                    <input
                      type="checkbox"
                      checked={tgEnabled}
                      onChange={(e) => setTgEnabled(e.target.checked)}
                    />
                    <span className="toggle-slider" />
                  </label>
                </div>

                <div className="admin-field">
                  <label>Bot Token</label>
                  <input
                    type="password"
                    className="text-input mono"
                    placeholder={
                      settings?.channels.telegram.has_bot_token
                        ? `已配置：${settings.channels.telegram.bot_token_masked}（留空保持不变）`
                        : "输入 BotFather 颁发的 Bot Token"
                    }
                    value={tgBotToken}
                    onChange={(e) => {
                      invalidateChannelTest("telegram");
                      setTgBotToken(e.target.value);
                      if (e.target.value.trim()) setTgClearToken(false);
                    }}
                    autoComplete="new-password"
                  />
                  {settings?.channels.telegram.has_bot_token && (
                    <label className="admin-checkbox-line">
                      <input
                        type="checkbox"
                        checked={tgClearToken}
                        onChange={(e) => {
                          invalidateChannelTest("telegram");
                          setTgClearToken(e.target.checked);
                          if (e.target.checked) setTgBotToken("");
                        }}
                      />
                      <span>清空已保存的 Bot Token</span>
                    </label>
                  )}
                </div>

                <div className="admin-form-grid-2">
                  <div className="admin-field">
                    <label>Chat ID</label>
                    <input
                      type="text"
                      className="text-input mono"
                      placeholder="如 123456789 或 -100..."
                      value={tgChatId}
                      onChange={(e) => {
                        invalidateChannelTest("telegram");
                        setTgChatId(e.target.value);
                      }}
                    />
                  </div>
                  <div className="admin-field">
                    <label>API Base URL</label>
                    <input
                      type="text"
                      className="text-input mono"
                      placeholder="https://api.telegram.org"
                      value={tgApiBase}
                      onChange={(e) => {
                        invalidateChannelTest("telegram");
                        setTgApiBase(e.target.value);
                      }}
                    />
                  </div>
                </div>

                {renderTestBox("telegram")}
                <div className="admin-actions-row">
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={!settingsLoaded || testingChannel !== null}
                    onClick={() => void handleTestChannel("telegram")}
                  >
                    <Send size={12} />
                    {testingChannel === "telegram" ? "测试中..." : "发送测试消息"}
                  </button>
                </div>
              </div>

              {/* Bark */}
              <div className="notify-channel-card">
                <div className="notify-channel-head">
                  <div>
                    <div className="admin-op-title">Bark (iOS)</div>
                    <div className="admin-field-hint">支持官方 api.day.app 或自建 Bark 服务端</div>
                  </div>
                  <label className="toggle-switch">
                    <input
                      type="checkbox"
                      checked={barkEnabled}
                      onChange={(e) => setBarkEnabled(e.target.checked)}
                    />
                    <span className="toggle-slider" />
                  </label>
                </div>

                <div className="admin-field">
                  <label>Device Key</label>
                  <input
                    type="password"
                    className="text-input mono"
                    placeholder={
                      settings?.channels.bark.has_device_key
                        ? `已配置：${settings.channels.bark.device_key_masked}（留空保持不变）`
                        : "输入 Bark App 中的设备 Key"
                    }
                    value={barkDeviceKey}
                    onChange={(e) => {
                      invalidateChannelTest("bark");
                      setBarkDeviceKey(e.target.value);
                      if (e.target.value.trim()) setBarkClearKey(false);
                    }}
                    autoComplete="new-password"
                  />
                  {settings?.channels.bark.has_device_key && (
                    <label className="admin-checkbox-line">
                      <input
                        type="checkbox"
                        checked={barkClearKey}
                        onChange={(e) => {
                          invalidateChannelTest("bark");
                          setBarkClearKey(e.target.checked);
                          if (e.target.checked) setBarkDeviceKey("");
                        }}
                      />
                      <span>清空已保存的 Device Key</span>
                    </label>
                  )}
                </div>

                <div className="admin-field">
                  <label>Server URL</label>
                  <input
                    type="text"
                    className="text-input mono"
                    placeholder="https://api.day.app"
                    value={barkServerUrl}
                    onChange={(e) => {
                      invalidateChannelTest("bark");
                      setBarkServerUrl(e.target.value);
                    }}
                  />
                </div>

                <div className="admin-form-grid-2">
                  <div className="admin-field">
                    <label>通知分组（Group）</label>
                    <input
                      type="text"
                      className="text-input"
                      placeholder="VPS Radar"
                      value={barkGroup}
                      onChange={(e) => {
                        invalidateChannelTest("bark");
                        setBarkGroup(e.target.value);
                      }}
                    />
                  </div>
                  <div className="admin-field">
                    <label>提示音（Sound，可选）</label>
                    <input
                      type="text"
                      className="text-input mono"
                      placeholder="如 bell / minuet"
                      value={barkSound}
                      onChange={(e) => {
                        invalidateChannelTest("bark");
                        setBarkSound(e.target.value);
                      }}
                    />
                  </div>
                </div>

                {renderTestBox("bark")}
                <div className="admin-actions-row">
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={!settingsLoaded || testingChannel !== null}
                    onClick={() => void handleTestChannel("bark")}
                  >
                    <Send size={12} />
                    {testingChannel === "bark" ? "测试中..." : "发送测试消息"}
                  </button>
                </div>
              </div>

              {/* 飞书机器人 */}
              <div className="notify-channel-card">
                <div className="notify-channel-head">
                  <div>
                    <div className="admin-op-title">飞书群机器人</div>
                    <div className="admin-field-hint">支持交互卡片与可选 HMAC-SHA256 签名校验</div>
                  </div>
                  <label className="toggle-switch">
                    <input
                      type="checkbox"
                      checked={feishuEnabled}
                      onChange={(e) => setFeishuEnabled(e.target.checked)}
                    />
                    <span className="toggle-slider" />
                  </label>
                </div>

                <div className="admin-field">
                  <label>Webhook URL</label>
                  <input
                    type="password"
                    className="text-input mono"
                    placeholder={
                      settings?.channels.feishu.has_webhook_url
                        ? `已配置：${settings.channels.feishu.webhook_url_masked}（留空保持不变）`
                        : "https://open.feishu.cn/open-apis/bot/v2/hook/..."
                    }
                    value={feishuWebhookUrl}
                    onChange={(e) => {
                      invalidateChannelTest("feishu");
                      setFeishuWebhookUrl(e.target.value);
                      if (e.target.value.trim()) setFeishuClearUrl(false);
                    }}
                    autoComplete="new-password"
                  />
                  {settings?.channels.feishu.has_webhook_url && (
                    <label className="admin-checkbox-line">
                      <input
                        type="checkbox"
                        checked={feishuClearUrl}
                        onChange={(e) => {
                          invalidateChannelTest("feishu");
                          setFeishuClearUrl(e.target.checked);
                          if (e.target.checked) setFeishuWebhookUrl("");
                        }}
                      />
                      <span>清空已保存的 Webhook URL</span>
                    </label>
                  )}
                </div>

                <div className="admin-field">
                  <label>签名密钥（Secret，可选）</label>
                  <input
                    type="password"
                    className="text-input mono"
                    placeholder={
                      settings?.channels.feishu.has_secret
                        ? `已配置：${settings.channels.feishu.secret_masked}（留空保持不变）`
                        : "若机器人开启了签名校验请填写"
                    }
                    value={feishuSecret}
                    onChange={(e) => {
                      invalidateChannelTest("feishu");
                      setFeishuSecret(e.target.value);
                      if (e.target.value.trim()) setFeishuClearSecret(false);
                    }}
                    autoComplete="new-password"
                  />
                  {settings?.channels.feishu.has_secret && (
                    <label className="admin-checkbox-line">
                      <input
                        type="checkbox"
                        checked={feishuClearSecret}
                        onChange={(e) => {
                          invalidateChannelTest("feishu");
                          setFeishuClearSecret(e.target.checked);
                          if (e.target.checked) setFeishuSecret("");
                        }}
                      />
                      <span>清空已保存的签名密钥</span>
                    </label>
                  )}
                </div>

                {renderTestBox("feishu")}
                <div className="admin-actions-row">
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={!settingsLoaded || testingChannel !== null}
                    onClick={() => void handleTestChannel("feishu")}
                  >
                    <Send size={12} />
                    {testingChannel === "feishu" ? "测试中..." : "发送测试消息"}
                  </button>
                </div>
              </div>

              {/* 通用 Webhook */}
              <div className="notify-channel-card">
                <div className="notify-channel-head">
                  <div>
                    <div className="admin-op-title">通用 Webhook</div>
                    <div className="admin-field-hint">发送结构化 JSON POST，可选 Bearer 鉴权头</div>
                  </div>
                  <label className="toggle-switch">
                    <input
                      type="checkbox"
                      checked={whEnabled}
                      onChange={(e) => setWhEnabled(e.target.checked)}
                    />
                    <span className="toggle-slider" />
                  </label>
                </div>

                <div className="admin-field">
                  <label>目标 URL（支持查询参数，已脱敏保护）</label>
                  <input
                    type="password"
                    className="text-input mono"
                    placeholder={
                      settings?.channels.webhook.has_url
                        ? `已配置：${settings.channels.webhook.url_masked}（留空保持不变）`
                        : "https://example.com/hooks/vps-radar"
                    }
                    value={whUrl}
                    onChange={(e) => {
                      invalidateChannelTest("webhook");
                      setWhUrl(e.target.value);
                      if (e.target.value.trim()) setWhClearUrl(false);
                    }}
                    autoComplete="new-password"
                  />
                  {settings?.channels.webhook.has_url && (
                    <label className="admin-checkbox-line">
                      <input
                        type="checkbox"
                        checked={whClearUrl}
                        onChange={(e) => {
                          invalidateChannelTest("webhook");
                          setWhClearUrl(e.target.checked);
                          if (e.target.checked) setWhUrl("");
                        }}
                      />
                      <span>清空已保存的目标 URL</span>
                    </label>
                  )}
                </div>

                <div className="admin-field">
                  <label>Bearer Token（可选）</label>
                  <input
                    type="password"
                    className="text-input mono"
                    placeholder={
                      settings?.channels.webhook.has_bearer_token
                        ? `已配置：${settings.channels.webhook.bearer_token_masked}（留空保持不变）`
                        : "留空则不附带 Authorization 头"
                    }
                    value={whBearerToken}
                    onChange={(e) => {
                      invalidateChannelTest("webhook");
                      setWhBearerToken(e.target.value);
                      if (e.target.value.trim()) setWhClearToken(false);
                    }}
                    autoComplete="new-password"
                  />
                  {settings?.channels.webhook.has_bearer_token && (
                    <label className="admin-checkbox-line">
                      <input
                        type="checkbox"
                        checked={whClearToken}
                        onChange={(e) => {
                          invalidateChannelTest("webhook");
                          setWhClearToken(e.target.checked);
                          if (e.target.checked) setWhBearerToken("");
                        }}
                      />
                      <span>清空已保存的 Bearer Token</span>
                    </label>
                  )}
                </div>

                {renderTestBox("webhook")}
                <div className="admin-actions-row">
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={!settingsLoaded || testingChannel !== null}
                    onClick={() => void handleTestChannel("webhook")}
                  >
                    <Send size={12} />
                    {testingChannel === "webhook" ? "测试中..." : "发送测试消息"}
                  </button>
                </div>
              </div>
            </div>

            {settings?.updated_at && (
              <div className="admin-meta-foot mono" style={{ marginTop: 10 }}>
                最近更新：{formatDateTime(settings.updated_at)}
                {settings.notify_allow_private_urls
                  ? " · 已通过 NOTIFY_ALLOW_PRIVATE_URLS=1 放行内网推送地址"
                  : " · 默认启用 SSRF 防护（IP 绑定校验 + 禁用隐式代理）"}
              </div>
            )}
          </section>

          {/* 预警过滤与静默规则 */}
          <section className="panel">
            <div className="panel-header">
              <div className="panel-title">预警过滤与静默时段</div>
            </div>

            <div className="admin-field" style={{ marginBottom: 12 }}>
              <label>推送的系统预警类型</label>
              <div className="notify-type-grid">
                {ALERT_TYPE_OPTIONS.map((opt) => (
                  <label key={opt.value} className="notify-type-card">
                    <input
                      type="checkbox"
                      checked={alertTypes.includes(opt.value)}
                      onChange={() => toggleAlertType(opt.value)}
                    />
                    <div>
                      <div className="notify-type-name">{opt.label}</div>
                      <div className="admin-field-hint">{opt.desc}</div>
                    </div>
                  </label>
                ))}
              </div>
            </div>

            <div className="admin-form-grid-3">
              <div className="admin-field">
                <label>最低推送严重度</label>
                <select
                  className="select-input"
                  value={minSeverity}
                  onChange={(e) => setMinSeverity(e.target.value as NotifyMinSeverity)}
                >
                  <option value="info">全部（含低优 / 提示）</option>
                  <option value="medium">中危及以上（medium / high）</option>
                  <option value="high">仅高危（high）</option>
                </select>
              </div>
              <div className="admin-field">
                <label>单轮单通道推送上限（1~50）</label>
                <input
                  type="number"
                  min={1}
                  max={50}
                  className="text-input mono"
                  value={maxPerRound}
                  onChange={(e) => setMaxPerRound(e.target.value)}
                />
                <div className="admin-field-hint">超出时自动合并为 1 条汇总提醒</div>
              </div>
              <div className="admin-field">
                <label>静默免打扰时段（按展示时区）</label>
                <div className="notify-quiet-row">
                  <label className="admin-checkbox-line" style={{ marginTop: 0 }}>
                    <input
                      type="checkbox"
                      checked={quietEnabled}
                      onChange={(e) => setQuietEnabled(e.target.checked)}
                    />
                    <span>启用</span>
                  </label>
                  <input
                    type="time"
                    className="text-input mono"
                    value={quietStart}
                    disabled={!quietEnabled}
                    onChange={(e) => setQuietStart(e.target.value)}
                  />
                  <span style={{ color: "var(--text-muted)" }}>至</span>
                  <input
                    type="time"
                    className="text-input mono"
                    value={quietEnd}
                    disabled={!quietEnabled}
                    onChange={(e) => setQuietEnd(e.target.value)}
                  />
                </div>
              </div>
            </div>
          </section>

          {/* 自定义机型订阅规则 */}
          <section className="panel">
            <div className="panel-header">
              <div className="panel-title">
                自定义机型订阅规则
                <span className="badge badge-neutral mono">{subscriptions.length} 条</span>
              </div>
              <button type="button" className="btn btn-sm" onClick={handleAddSubscription}>
                <Plus size={13} />
                新增订阅规则
              </button>
            </div>

            <p className="admin-field-hint">启用推送后，采集到符合全部条件的挂单时会通过已配置渠道通知，无需打开网页。每条规则对同一帖只通知一次。</p>
            {hasWatchedSub && (
              <div className="admin-inline-info" style={{ marginBottom: 12 }}>
                说明：目标机型设为 <code>watched</code>（已关注机型）时，仅读取服务端关注列表（watchlist），公开模式下访客浏览器本地星标不会驱动服务端推送。
              </div>
            )}

            <datalist id="notify-sku-datalist">
              <option value="*">全部机型 (*)</option>
              <option value="watched">已关注机型 (watched · 仅服务端关注列表)</option>
              {skuOptions.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </datalist>

            {subscriptions.length === 0 ? (
              <div className="empty-state">
                暂未配置自定义机型订阅。可针对特定机型设置“净溢价上限”或“低于中位数幅度”条件，新帖命中即刻推送。
              </div>
            ) : (
              <div className="notify-sub-list">
                {subscriptions.map((sub, idx) => (
                  <div key={sub.id} className="notify-sub-card">
                    <div className="notify-sub-head">
                      <div className="notify-sub-head-left">
                        <label className="toggle-switch">
                          <input
                            type="checkbox"
                            checked={sub.enabled}
                            onChange={(e) => updateSub(idx, { enabled: e.target.checked })}
                          />
                          <span className="toggle-slider" />
                        </label>
                        <input
                          type="text"
                          className="text-input notify-sub-name-input"
                          placeholder="规则名称"
                          value={sub.name}
                          onChange={(e) => updateSub(idx, { name: e.target.value })}
                        />
                      </div>
                      <button
                        type="button"
                        className="btn btn-danger btn-sm"
                        onClick={() => removeSub(idx)}
                      >
                        <Trash2 size={12} />
                        删除
                      </button>
                    </div>

                    <div className="notify-sub-grid">
                      <div className="admin-field">
                        <label>目标机型（* / watched / sku_key）</label>
                        <input
                          type="text"
                          list="notify-sku-datalist"
                          className="text-input mono"
                          placeholder="watched 或 dmit:lax-eb-wee"
                          value={sub.sku_key}
                          onChange={(e) => updateSub(idx, { sku_key: e.target.value })}
                        />
                        {sub.sku_key.trim() === "watched" && (
                          <div className="admin-field-hint">
                            仅读取服务端关注列表，公开模式本地星标不生效
                          </div>
                        )}
                      </div>
                      <div className="admin-field">
                        <label>交易方向</label>
                        <select
                          className="select-input"
                          value={sub.direction}
                          onChange={(e) =>
                            updateSub(idx, { direction: e.target.value as NotifySubDirection, historical_low: false })
                          }
                        >
                          <option value="sell">仅卖单 (Ask)</option>
                          <option value="buy">仅求购 (Bid)</option>
                          <option value="any">买卖不限</option>
                        </select>
                        {sub.direction === "sell" && <>
                          <label><input type="checkbox" checked={sub.historical_low}
                            onChange={e => updateSub(idx, { historical_low: e.target.checked })} /> 仅历史低价</label>
                          <div className="admin-field-hint">净溢价不高于此前同款最低值，至少 3 位其他卖家，每人取最低价，满 5 位后过滤异常报价。</div>
                        </>}
                      </div>
                      <div className="admin-field">
                        <label>地区（选填）</label>
                        <input className="text-input" placeholder="如 LAX" maxLength={32} value={sub.region}
                          onChange={e=>updateSub(idx,{region:e.target.value})}/>
                      </div>
                      <div className="admin-field">
                        <label>最低发帖残值 (¥)</label>
                        <input className="text-input" type="number" placeholder="不限" min="0" step=".01" value={sub.min_residual_cny}
                          onChange={e=>updateSub(idx,{min_residual_cny:e.target.value})}/>
                      </div>
                      <div className="admin-field">
                        <label>净溢价下限 (¥)</label>
                        <input className="text-input" type="number" placeholder="不限" step=".01" value={sub.min_net_premium_cny}
                          onChange={e=>updateSub(idx,{min_net_premium_cny:e.target.value})}/>
                      </div>
                      <div className="admin-field">
                        <label>到价提醒 · 净溢价上限 (¥，留空不限)</label>
                        <input
                          type="number"
                          step="any"
                          className="text-input mono"
                          placeholder="如 100"
                          value={sub.max_net_premium_cny}
                          onChange={(e) =>
                            updateSub(idx, { max_net_premium_cny: e.target.value })
                          }
                        />
                      </div>
                      <div className="admin-field">
                        <label>低于中位数幅度 (¥，留空不限)</label>
                        <input
                          type="number"
                          min={0}
                          step="any"
                          className="text-input mono"
                          placeholder="如 30"
                          value={sub.min_discount_below_median_cny}
                          onChange={(e) =>
                            updateSub(idx, { min_discount_below_median_cny: e.target.value })
                          }
                        />
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}

            <div className="admin-actions-row" style={{ marginTop: 14 }}>
              <button
                type="submit"
                className="btn btn-primary"
                disabled={!settingsLoaded || saving}
              >
                <Save size={13} />
                {saving ? "保存中..." : "保存推送配置与订阅规则"}
              </button>
            </div>
          </section>
        </form>
      )}

      {/* 最近推送记录日志（完全独立于配置加载与保存） */}
      <section className="panel">
        <div className="panel-header">
          <div className="panel-title">
            最近推送记录
            <span className="badge badge-neutral mono">{logs.length} 条</span>
          </div>
          <button
            type="button"
            className="btn btn-sm"
            disabled={logsLoading}
            onClick={() => void loadLogs()}
          >
            <RefreshCw size={12} className={logsLoading ? "spin" : ""} />
            {logsLoading ? "刷新中..." : "刷新日志"}
          </button>
        </div>

        {logsError ? (
          <div className="empty-state">
            <div className="admin-inline-error" style={{ maxWidth: 480, margin: "0 auto 10px" }}>
              推送日志加载失败：{logsError}（不影响上方配置查看与保存）
            </div>
            <button type="button" className="btn btn-sm" onClick={() => void loadLogs()}>
              <RefreshCw size={12} />
              重试加载日志
            </button>
          </div>
        ) : logs.length === 0 ? (
          <div className="empty-state">暂无推送投递记录</div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>通道</th>
                  <th>预警标识</th>
                  <th>状态</th>
                  <th>错误信息</th>
                </tr>
              </thead>
              <tbody>
                {logs.map((item) => (
                  <tr key={item.id}>
                    <td className="mono" style={{ whiteSpace: "nowrap", fontSize: 12 }}>
                      {formatDateTime(item.created_at)}
                    </td>
                    <td>
                      <span className="badge badge-info mono">{item.channel_id}</span>
                    </td>
                    <td className="mono" style={{ fontSize: 12, maxWidth: 320, wordBreak: "break-all" }}>
                      {item.alert_key}
                    </td>
                    <td>
                      <span
                        className={`badge ${
                          item.status === "sent"
                            ? "badge-low"
                            : item.status === "pending"
                              ? "badge-medium"
                              : "badge-high"
                        }`}
                      >
                        {item.status === "sent"
                          ? "已发送"
                          : item.status === "pending"
                            ? "发送中"
                            : "失败"}
                      </span>
                    </td>
                    <td style={{ fontSize: 12, color: "var(--text-secondary)", maxWidth: 320 }}>
                      {item.error_message || "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

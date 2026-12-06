import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Newspaper,
  RefreshCw,
  Save,
  Send,
  Sparkles,
} from "lucide-react";
import { api, formatDateTime, isAbortError } from "../api";
import type {
  DigestPeriodType,
  DigestSettingsResponse,
  DigestSettingsUpdatePayload,
  MarketDigestItem,
} from "../types";

interface AdminDigestSectionProps {
  onNotify: (msg: string, isError?: boolean) => void;
  onDataChanged: () => void;
  onSettingsChange?: (cfg: DigestSettingsResponse | null) => void;
}

const WEEKDAY_OPTIONS = [
  { value: 0, label: "周一" },
  { value: 1, label: "周二" },
  { value: 2, label: "周三" },
  { value: 3, label: "周四" },
  { value: 4, label: "周五" },
  { value: 5, label: "周六" },
  { value: 6, label: "周日" },
];

const DEFAULT_FORM: DigestSettingsUpdatePayload = {
  auto_daily_enabled: false,
  daily_hour: 21,
  auto_weekly_enabled: false,
  weekly_weekday: 6,
  weekly_hour: 21,
  auto_use_ai: true,
  auto_push: false,
};

export const AdminDigestSection: React.FC<AdminDigestSectionProps> = ({
  onNotify,
  onDataChanged,
  onSettingsChange,
}) => {
  const [settings, setSettings] = useState<DigestSettingsResponse | null>(null);
  const [form, setForm] = useState<DigestSettingsUpdatePayload>(DEFAULT_FORM);
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [readLocked, setReadLocked] = useState(false);
  const [loadingSettings, setLoadingSettings] = useState(false);
  const [savingSettings, setSavingSettings] = useState(false);

  const loadSeqRef = useRef(0);
  const savingRef = useRef(false);

  const [digests, setDigests] = useState<MarketDigestItem[]>([]);
  const [loadingList, setLoadingList] = useState(false);
  const [genUseAi, setGenUseAi] = useState(true);
  const [genAnchor, setGenAnchor] = useState<"auto" | "latest_data">("auto");
  const [generatingPeriod, setGeneratingPeriod] = useState<DigestPeriodType | null>(null);
  const [pushingId, setPushingId] = useState<number | null>(null);

  const loadSettings = useCallback(
    async (signal?: AbortSignal) => {
      if (savingRef.current) return;
      const reqSeq = ++loadSeqRef.current;
      setLoadingSettings(true);
      try {
        const res = await api.getAdminDigestSettings(signal);
        // 丢弃在保存期间发起或早于最新请求代次的过期 GET 响应，防止覆盖草稿或解开读回锁
        if (reqSeq !== loadSeqRef.current || savingRef.current) return;
        setSettings(res);
        onSettingsChange?.(res);
        if (res.source === "error") {
          setSettingsLoaded(false);
          setReadLocked(true);
        } else {
          setSettingsLoaded(true);
          setReadLocked(false);
          setForm({
            auto_daily_enabled: res.auto_daily_enabled,
            daily_hour: res.daily_hour,
            auto_weekly_enabled: res.auto_weekly_enabled,
            weekly_weekday: res.weekly_weekday,
            weekly_hour: res.weekly_hour,
            auto_use_ai: res.auto_use_ai,
            auto_push: res.auto_push,
          });
        }
      } catch (err) {
        if (isAbortError(err)) return;
        if (reqSeq !== loadSeqRef.current || savingRef.current) return;
        setSettingsLoaded(false);
        setReadLocked(true);
        onSettingsChange?.(null);
        onNotify(err instanceof Error ? err.message : "加载行情简报配置失败", true);
      } finally {
        if (!signal?.aborted && reqSeq === loadSeqRef.current) {
          setLoadingSettings(false);
        }
      }
    },
    [onNotify, onSettingsChange]
  );

  const loadDigests = useCallback(
    async (signal?: AbortSignal) => {
      setLoadingList(true);
      try {
        const res = await api.getDigests("all", "all", 15, signal);
        setDigests(res.items || []);
      } catch (err) {
        if (isAbortError(err)) return;
        onNotify(err instanceof Error ? err.message : "加载历史简报列表失败", true);
      } finally {
        if (!signal?.aborted) setLoadingList(false);
      }
    },
    [onNotify]
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadSettings(controller.signal);
    void loadDigests(controller.signal);
    return () => controller.abort();
  }, [loadSettings, loadDigests]);

  const handleSaveSettings = async () => {
    if (savingRef.current || !settingsLoaded || readLocked || loadingSettings) return;
    savingRef.current = true;
    loadSeqRef.current += 1; // 失效所有尚未返回的旧 GET 请求
    setSavingSettings(true);
    try {
      const res = await api.saveAdminDigestSettings(form);
      setSettings(res);
      onSettingsChange?.(res);
      if (res.source === "error") {
        setSettingsLoaded(false);
        setReadLocked(true);
        onNotify(
          res.write_committed
            ? "定时简报配置已写入数据库，但保存后读回校验异常；已保留当前编辑草稿，请刷新复核"
            : "保存定时简报配置后状态异常，请刷新重试",
          true
        );
      } else {
        setSettingsLoaded(true);
        setReadLocked(false);
        setForm({
          auto_daily_enabled: res.auto_daily_enabled,
          daily_hour: res.daily_hour,
          auto_weekly_enabled: res.auto_weekly_enabled,
          weekly_weekday: res.weekly_weekday,
          weekly_hour: res.weekly_hour,
          auto_use_ai: res.auto_use_ai,
          auto_push: res.auto_push,
        });
        onNotify("定时行情简报配置已保存");
      }
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "保存定时简报配置失败", true);
    } finally {
      savingRef.current = false;
      setSavingSettings(false);
    }
  };

  const handleGenerate = async (periodType: DigestPeriodType) => {
    setGeneratingPeriod(periodType);
    try {
      const res = await api.generateAdminDigest({
        period_type: periodType,
        mode: "real",
        use_ai: genUseAi,
        anchor: genAnchor,
      });
      const item = res.item;
      const fallbackNote =
        genUseAi && item.source !== "llm" && item.ai_fallback_reason
          ? `（AI 回退纯规则：${item.ai_fallback_reason}）`
          : "";
      onNotify(`已生成${periodType === "daily" ? "日报" : "周报"}：${item.title}${fallbackNote}`);
      await loadDigests();
      onDataChanged();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "生成行情简报失败", true);
    } finally {
      setGeneratingPeriod(null);
    }
  };

  const handlePush = async (digest: MarketDigestItem) => {
    setPushingId(digest.id);
    try {
      const res = await api.pushAdminDigest(digest.id);
      if (res.skipped) {
        onNotify(res.message || "推送已跳过，请检查通知通道配置", true);
      } else if (res.ok) {
        onNotify(`简报已推送：成功 ${res.sent} 个通道，失败 ${res.failed} 个通道`);
        await loadDigests();
        onDataChanged();
      } else {
        const failMsg = res.results.find((r) => !r.ok)?.message || "全部通道推送失败";
        onNotify(`简报推送失败：${failMsg}`, true);
      }
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "推送行情简报失败", true);
    } finally {
      setPushingId(null);
    }
  };

  return (
    <div className="panel admin-card" style={{ gridColumn: "1 / -1" }}>
      <div className="panel-header">
        <div className="panel-title">
          <Newspaper size={16} color="var(--accent-cyan)" />
          行情日报 / 周报简报中心
          {settings && (
            <span
              className={`badge ${
                settings.source === "error"
                  ? "badge-high"
                  : settings.source === "db"
                    ? "badge-low"
                    : "badge-neutral"
              }`}
            >
              {settings.source === "db"
                ? "数据库配置"
                : settings.source === "error"
                  ? "读取异常"
                  : "默认关闭"}
            </span>
          )}
        </div>
        <button
          className="btn btn-sm"
          onClick={() => {
            void loadSettings();
            void loadDigests();
          }}
          disabled={loadingSettings || loadingList || savingSettings}
        >
          <RefreshCw size={12} className={loadingSettings || loadingList ? "spin" : ""} />
          刷新
        </button>
      </div>

      {/* 手动一键生成栏 */}
      <div className="digest-admin-bar">
        <div className="filters-row">
          <label className="digest-inline-check">
            <input
              type="checkbox"
              checked={genUseAi}
              onChange={(e) => setGenUseAi(e.target.checked)}
            />
            <Sparkles size={13} />
            启用 AI 润色（未启用/超配额自动回退纯规则）
          </label>
          <select
            className="select"
            value={genAnchor}
            onChange={(e) => setGenAnchor(e.target.value as "auto" | "latest_data")}
            title="统计窗口终点锚点"
          >
            <option value="auto">锚点：当前时刻（默认）</option>
            <option value="latest_data">锚点：最新数据时刻</option>
          </select>
        </div>

        <div className="filters-row">
          <button
            className="btn btn-primary btn-sm"
            onClick={() => void handleGenerate("daily")}
            disabled={generatingPeriod !== null}
          >
            <Newspaper size={13} />
            {generatingPeriod === "daily" ? "生成日报中..." : "立即生成日报 (24h)"}
          </button>
          <button
            className="btn btn-primary btn-sm"
            onClick={() => void handleGenerate("weekly")}
            disabled={generatingPeriod !== null}
          >
            <Newspaper size={13} />
            {generatingPeriod === "weekly" ? "生成周报中..." : "立即生成周报 (7D)"}
          </button>
        </div>
      </div>

      {/* 自动定时生成/推送配置 */}
      <div className="admin-sub-box">
        <div className="admin-sub-title">Worker 自动定时简报设置（默认全关闭）</div>

        {readLocked && (
          <div className="test-result-box error" style={{ marginBottom: 10 }}>
            <AlertTriangle size={14} />
            <div className="test-result-body">
              <div>当前简报配置读取异常，已锁定保存按钮防误覆盖；请点击右上角「刷新」恢复后再保存。</div>
            </div>
          </div>
        )}

        <div className="admin-form-grid">
          <label className="digest-inline-check">
            <input
              type="checkbox"
              checked={form.auto_daily_enabled}
              onChange={(e) => setForm((f) => ({ ...f, auto_daily_enabled: e.target.checked }))}
            />
            自动生成日报
          </label>

          <div className="form-field">
            <label>日报触发小时（0-23，展示时区）</label>
            <input
              type="number"
              className="input mono"
              min={0}
              max={23}
              value={form.daily_hour}
              onChange={(e) =>
                setForm((f) => ({ ...f, daily_hour: Math.max(0, Math.min(23, Number(e.target.value) || 0)) }))
              }
            />
          </div>

          <label className="digest-inline-check">
            <input
              type="checkbox"
              checked={form.auto_weekly_enabled}
              onChange={(e) => setForm((f) => ({ ...f, auto_weekly_enabled: e.target.checked }))}
            />
            自动生成周报
          </label>

          <div className="form-field">
            <label>周报触发星期</label>
            <select
              className="select"
              value={form.weekly_weekday}
              onChange={(e) => setForm((f) => ({ ...f, weekly_weekday: Number(e.target.value) }))}
            >
              {WEEKDAY_OPTIONS.map((w) => (
                <option key={w.value} value={w.value}>
                  {w.label}
                </option>
              ))}
            </select>
          </div>

          <div className="form-field">
            <label>周报触发小时（0-23）</label>
            <input
              type="number"
              className="input mono"
              min={0}
              max={23}
              value={form.weekly_hour}
              onChange={(e) =>
                setForm((f) => ({ ...f, weekly_hour: Math.max(0, Math.min(23, Number(e.target.value) || 0)) }))
              }
            />
          </div>

          <label className="digest-inline-check">
            <input
              type="checkbox"
              checked={form.auto_use_ai}
              onChange={(e) => setForm((f) => ({ ...f, auto_use_ai: e.target.checked }))}
            />
            定时生成时尝试 AI 润色
          </label>

          <label className="digest-inline-check">
            <input
              type="checkbox"
              checked={form.auto_push}
              onChange={(e) => setForm((f) => ({ ...f, auto_push: e.target.checked }))}
            />
            生成后自动推送至已启用通知通道
          </label>
        </div>

        <div className="admin-actions-row" style={{ marginTop: 10 }}>
          {settings?.updated_at && (
            <span className="admin-meta-foot mono">
              最近保存：{formatDateTime(settings.updated_at)}
            </span>
          )}
          <button
            className="btn btn-primary btn-sm"
            onClick={() => void handleSaveSettings()}
            disabled={savingSettings || loadingSettings || !settingsLoaded || readLocked}
          >
            <Save size={13} />
            {savingSettings
              ? "保存中..."
              : !settingsLoaded && !readLocked
                ? "加载配置中..."
                : "保存定时简报配置"}
          </button>
        </div>
      </div>

      {/* 历史简报列表与一键推送 */}
      <div style={{ marginTop: 14 }}>
        <div className="admin-sub-title" style={{ marginBottom: 8 }}>
          历史已生成简报（最近 {digests.length} 期）
        </div>
        {digests.length === 0 ? (
          <div className="admin-empty-mini">暂无已生成的行情简报，点击上方按钮即可生成。</div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>标题</th>
                  <th>周期</th>
                  <th>来源</th>
                  <th>体量</th>
                  <th>生成时间</th>
                  <th>推送状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {digests.map((d) => (
                  <tr key={d.id}>
                    <td>
                      <div style={{ fontWeight: 600 }}>{d.title}</div>
                      <div className="mono" style={{ fontSize: 11, color: "var(--text-muted)" }}>
                        {d.digest_key}
                      </div>
                    </td>
                    <td>
                      <span className="badge badge-neutral">
                        {d.period_type === "daily" ? "日报" : "周报"}
                      </span>
                    </td>
                    <td>
                      <span className={`badge ${d.source === "llm" ? "badge-info" : "badge-neutral"}`}>
                        {d.source === "llm" ? `AI (${d.ai_model || "LLM"})` : "纯规则"}
                      </span>
                    </td>
                    <td className="mono" style={{ fontSize: 12 }}>
                      {d.stats?.volume?.total_trades ?? 0} 交易 / {d.stats?.volume?.new_alerts ?? 0} 预警
                    </td>
                    <td className="mono" style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                      {formatDateTime(d.created_at)}
                    </td>
                    <td className="mono" style={{ fontSize: 12 }}>
                      {d.pushed_at ? (
                        <span style={{ color: "var(--status-ok-text)" }}>
                          已推送 {formatDateTime(d.pushed_at)}
                        </span>
                      ) : (
                        <span style={{ color: "var(--text-muted)" }}>未推送</span>
                      )}
                    </td>
                    <td>
                      <button
                        className="btn btn-sm"
                        onClick={() => void handlePush(d)}
                        disabled={pushingId === d.id}
                      >
                        <Send size={12} />
                        {pushingId === d.id ? "推送中..." : "一键推送"}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
};

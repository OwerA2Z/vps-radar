import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, Coins, Filter, RefreshCw, RotateCcw, Save } from "lucide-react";
import { api, formatDateTime, isAbortError } from "../api";
import type { AdminFxSettingsResponse, AdminNonVpsKeywordsResponse } from "../types";

interface AdminRuntimeRulesSectionProps {
  onAuthError: (err: unknown, fallback: string) => void;
  onDataChanged: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

const EDITABLE_CURRENCIES = ["USD", "CAD", "EUR", "HKD", "JPY"] as const;

const CURRENCY_LABELS: Record<(typeof EDITABLE_CURRENCIES)[number], string> = {
  USD: "美元 (USD)",
  CAD: "加元 (CAD)",
  EUR: "欧元 (EUR)",
  HKD: "港币 (HKD)",
  JPY: "日元 (JPY)",
};

function fxSourceLabel(source?: AdminFxSettingsResponse["source"]): string {
  switch (source) {
    case "db":
      return "数据库自定义";
    case "env":
      return "环境变量回退";
    case "error":
      return "读取异常（已锁定）";
    default:
      return "系统默认";
  }
}

function nvkSourceLabel(source?: AdminNonVpsKeywordsResponse["source"]): string {
  switch (source) {
    case "db":
      return "数据库自定义";
    case "error":
      return "读取异常（已锁定）";
    default:
      return "内置 vendors.json 默认";
  }
}

function splitKeywordsInput(raw: string): string[] {
  return raw
    .split(/[\r\n,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export function AdminRuntimeRulesSection({
  onAuthError,
  onDataChanged,
  onNotify,
}: AdminRuntimeRulesSectionProps) {
  // ===== 动态汇率状态 =====
  const [fxMeta, setFxMeta] = useState<AdminFxSettingsResponse | null>(null);
  const [fxDraft, setFxDraft] = useState<Record<string, string>>({
    USD: "7.25",
    CAD: "5.25",
    EUR: "7.85",
    HKD: "0.93",
    JPY: "0.048",
  });
  const [fxLoaded, setFxLoaded] = useState(false);
  const [fxLoading, setFxLoading] = useState(false);
  const [fxError, setFxError] = useState<string | null>(null);
  const [fxReadbackErr, setFxReadbackErr] = useState(false);
  const [fxForceOverwrite, setFxForceOverwrite] = useState(false);
  const [fxSaving, setFxSaving] = useState(false);
  const fxLoadSeqRef = useRef(0);

  // ===== 非 VPS 过滤词状态 =====
  const [nvkMeta, setNvkMeta] = useState<AdminNonVpsKeywordsResponse | null>(null);
  const [nvkDraftText, setNvkDraftText] = useState("");
  const [nvkLoaded, setNvkLoaded] = useState(false);
  const [nvkLoading, setNvkLoading] = useState(false);
  const [nvkError, setNvkError] = useState<string | null>(null);
  const [nvkReadbackErr, setNvkReadbackErr] = useState(false);
  const [nvkForceOverwrite, setNvkForceOverwrite] = useState(false);
  const [nvkSaving, setNvkSaving] = useState(false);
  const nvkLoadSeqRef = useRef(0);

  const applyFxResponse = useCallback((res: AdminFxSettingsResponse) => {
    setFxMeta(res);
    const nextDraft: Record<string, string> = {};
    for (const cur of EDITABLE_CURRENCIES) {
      const val = res.rates[cur] ?? res.defaults[cur] ?? 1;
      nextDraft[cur] = String(val);
    }
    setFxDraft(nextDraft);
  }, []);

  const loadFx = useCallback(
    async (signal?: AbortSignal) => {
      const seq = ++fxLoadSeqRef.current;
      setFxLoading(true);
      try {
        const res = await api.getAdminFxSettings(signal);
        if (signal?.aborted || seq !== fxLoadSeqRef.current) return;
        if (res.source === "error") {
          setFxMeta(res);
          setFxLoaded(false);
          setFxForceOverwrite(false);
          setFxError(
            "读取数据库动态汇率配置异常或 JSON 损坏，解析器已安全回退默认汇率。为防误覆盖，已锁定保存操作；请排查数据库后重试加载。"
          );
          return;
        }
        applyFxResponse(res);
        setFxLoaded(true);
        setFxError(null);
        // 仅在真正拿到可信非 error 配置时才解除读回锁
        setFxReadbackErr(false);
        setFxForceOverwrite(false);
      } catch (err) {
        if (isAbortError(err) || seq !== fxLoadSeqRef.current) return;
        const msg = err instanceof Error ? err.message : "加载动态汇率失败";
        setFxLoaded(false);
        setFxForceOverwrite(false);
        // 网络/服务异常时绝不清除已有的 fxReadbackErr
        setFxError(`加载动态汇率失败：${msg}。已锁定保存，请点击「重新加载」。`);
        onAuthError(err, "加载动态汇率失败");
      } finally {
        if (!signal?.aborted && seq === fxLoadSeqRef.current) setFxLoading(false);
      }
    },
    [applyFxResponse, onAuthError]
  );

  const loadNvk = useCallback(
    async (signal?: AbortSignal) => {
      const seq = ++nvkLoadSeqRef.current;
      setNvkLoading(true);
      try {
        const res = await api.getAdminNonVpsKeywords(signal);
        if (signal?.aborted || seq !== nvkLoadSeqRef.current) return;
        if (res.source === "error") {
          setNvkMeta(res);
          setNvkLoaded(false);
          setNvkForceOverwrite(false);
          setNvkError(
            "读取数据库非 VPS 过滤词异常或 JSON 损坏，解析器已安全回退默认过滤词。为防误覆盖，已锁定保存操作；请排查数据库后重试加载。"
          );
          return;
        }
        setNvkMeta(res);
        setNvkDraftText(res.keywords.join("\n"));
        setNvkLoaded(true);
        setNvkError(null);
        // 仅在真正拿到可信非 error 配置时才解除读回锁
        setNvkReadbackErr(false);
        setNvkForceOverwrite(false);
      } catch (err) {
        if (isAbortError(err) || seq !== nvkLoadSeqRef.current) return;
        const msg = err instanceof Error ? err.message : "加载非 VPS 过滤词失败";
        setNvkLoaded(false);
        setNvkForceOverwrite(false);
        setNvkError(`加载非 VPS 过滤词失败：${msg}。已锁定保存，请点击「重新加载」。`);
        onAuthError(err, "加载非 VPS 过滤词失败");
      } finally {
        if (!signal?.aborted && seq === nvkLoadSeqRef.current) setNvkLoading(false);
      }
    },
    [onAuthError]
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadFx(controller.signal);
    void loadNvk(controller.signal);
    return () => controller.abort();
  }, [loadFx, loadNvk]);

  const fxSourceError = fxMeta?.source === "error";
  const fxLocked = !fxLoaded && !(fxSourceError && !fxReadbackErr && fxForceOverwrite);

  const nvkSourceError = nvkMeta?.source === "error";
  const nvkLocked = !nvkLoaded && !(nvkSourceError && !nvkReadbackErr && nvkForceOverwrite);

  const handleSaveFx = async () => {
    if (fxSaving || fxLocked) return;
    const rates: Record<string, number> = {};
    for (const cur of EDITABLE_CURRENCIES) {
      const raw = (fxDraft[cur] ?? "").trim();
      const num = Number(raw);
      if (!raw || !Number.isFinite(num) || num < 0.001 || num > 100) {
        onNotify(`${cur} 汇率需为 0.001 ~ 100 之间的有效数值`, true);
        return;
      }
      rates[cur] = Math.round(num * 10000) / 10000;
    }

    // 写入开始立即递增 loadSeq，拦截所有晚到的旧 GET 响应覆盖草稿或解除读回锁
    fxLoadSeqRef.current += 1;
    setFxLoading(false);
    setFxSaving(true);
    try {
      const res = await api.saveAdminFxSettings(rates);
      if (res.source === "error") {
        // 写入已提交但读回校验失败：不覆写草稿，立即锁定普通保存与重置，等待重新加载核对
        setFxMeta(res);
        setFxLoaded(false);
        setFxReadbackErr(true);
        setFxForceOverwrite(false);
        setFxError(
          res.write_committed
            ? "动态汇率写入已提交，但读回校验失败，当前生效状态待确认，已保留草稿并锁定操作；请点击「重新加载」核对。"
            : "汇率保存后读回校验异常，当前保留编辑草稿并锁定操作，请点击「重新加载」核对服务端状态。"
        );
        onNotify("写入已提交，但读回校验失败，请点击「重新加载」核对", true);
        return;
      }
      applyFxResponse(res);
      setFxLoaded(true);
      setFxError(null);
      setFxReadbackErr(false);
      setFxForceOverwrite(false);
      onDataChanged();
      onNotify("动态汇率已保存并热生效；如需更新历史帖子残值，可在运维区执行定向重解析。");
    } catch (err) {
      onAuthError(err, "保存动态汇率失败");
    } finally {
      setFxSaving(false);
    }
  };

  const handleResetFx = async () => {
    if (fxSaving || fxReadbackErr) return;
    fxLoadSeqRef.current += 1;
    setFxLoading(false);
    setFxSaving(true);
    try {
      const res = await api.resetAdminFxSettings();
      if (res.source === "error") {
        setFxMeta(res);
        setFxLoaded(false);
        setFxReadbackErr(true);
        setFxForceOverwrite(false);
        setFxError(
          res.write_committed
            ? "恢复默认汇率操作已提交，但读回校验失败，当前生效状态待确认，已锁定操作；请点击「重新加载」核对。"
            : "重置后读回校验异常，请点击「重新加载」核对。"
        );
        onNotify("重置已提交，但读回校验失败，请点击「重新加载」核对", true);
        return;
      }
      applyFxResponse(res);
      setFxLoaded(true);
      setFxError(null);
      setFxReadbackErr(false);
      setFxForceOverwrite(false);
      onDataChanged();
      onNotify("已恢复默认/环境变量汇率并热生效");
    } catch (err) {
      onAuthError(err, "恢复默认汇率失败");
    } finally {
      setFxSaving(false);
    }
  };

  const handleSaveNvk = async () => {
    if (nvkSaving || nvkLocked) return;
    const keywords = splitKeywordsInput(nvkDraftText);
    if (keywords.length > 300) {
      onNotify("非 VPS 过滤词最多允许 300 条", true);
      return;
    }
    nvkLoadSeqRef.current += 1;
    setNvkLoading(false);
    setNvkSaving(true);
    try {
      const res = await api.saveAdminNonVpsKeywords(keywords);
      if (res.source === "error") {
        setNvkMeta(res);
        setNvkLoaded(false);
        setNvkReadbackErr(true);
        setNvkForceOverwrite(false);
        setNvkError(
          res.write_committed
            ? "非 VPS 过滤词写入已提交，但读回校验失败，当前生效状态待确认，已保留草稿并锁定操作；请点击「重新加载」核对。"
            : "非 VPS 过滤词保存后读回校验异常，当前保留编辑草稿并锁定操作，请点击「重新加载」核对。"
        );
        onNotify("写入已提交，但读回校验失败，请点击「重新加载」核对", true);
        return;
      }
      setNvkMeta(res);
      setNvkDraftText(res.keywords.join("\n"));
      setNvkLoaded(true);
      setNvkError(null);
      setNvkReadbackErr(false);
      setNvkForceOverwrite(false);
      onDataChanged();
      onNotify(
        `已保存 ${res.keywords.length} 条非 VPS 过滤词并热生效；如需回刷历史误判帖，可执行定向重解析。`
      );
    } catch (err) {
      onAuthError(err, "保存非 VPS 过滤词失败");
    } finally {
      setNvkSaving(false);
    }
  };

  const handleResetNvk = async () => {
    if (nvkSaving || nvkReadbackErr) return;
    nvkLoadSeqRef.current += 1;
    setNvkLoading(false);
    setNvkSaving(true);
    try {
      const res = await api.resetAdminNonVpsKeywords();
      if (res.source === "error") {
        setNvkMeta(res);
        setNvkLoaded(false);
        setNvkReadbackErr(true);
        setNvkForceOverwrite(false);
        setNvkError(
          res.write_committed
            ? "恢复默认过滤词操作已提交，但读回校验失败，当前生效状态待确认，已锁定操作；请点击「重新加载」核对。"
            : "重置后读回校验异常，请点击「重新加载」核对。"
        );
        onNotify("重置已提交，但读回校验失败，请点击「重新加载」核对", true);
        return;
      }
      setNvkMeta(res);
      setNvkDraftText(res.keywords.join("\n"));
      setNvkLoaded(true);
      setNvkError(null);
      setNvkReadbackErr(false);
      setNvkForceOverwrite(false);
      onDataChanged();
      onNotify("已恢复内置默认非 VPS 过滤词并热生效");
    } catch (err) {
      onAuthError(err, "恢复默认非 VPS 过滤词失败");
    } finally {
      setNvkSaving(false);
    }
  };

  const previewKeywordCount = splitKeywordsInput(nvkDraftText).length;

  return (
    <div className="admin-runtime-rules-grid">
      {/* 卡片 1：动态汇率设置 */}
      <section className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Coins size={16} color="#f59e0b" />
            动态汇率设置（对 CNY）
            <span className={`badge ${fxSourceError ? "badge-high" : "badge-info"}`}>
              {fxSourceLabel(fxMeta?.source)}
            </span>
          </div>
          <div className="tag-row">
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              disabled={fxLoading || fxSaving}
              onClick={() => void loadFx()}
            >
              <RefreshCw size={12} className={fxLoading ? "spin" : ""} />
              重新加载
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={fxSaving || fxLoading || fxReadbackErr}
              onClick={() => void handleResetFx()}
            >
              <RotateCcw size={12} />
              恢复默认
            </button>
          </div>
        </div>

        <p style={{ fontSize: 12, color: "var(--text-muted)", margin: "0 0 12px" }}>
          用于解析新帖续费残值、外币溢价换算以及公开「残值计算器」。CNY 固定为 1.0；保存后 Web 与 Worker 实时同步，历史帖子如需重算残值请前往「基础配置与运维」执行定向重解析。
        </p>

        {fxError && (
          <div className="admin-inline-error" style={{ marginBottom: 12 }}>
            <AlertTriangle size={14} style={{ flexShrink: 0 }} />
            <div>
              <div>{fxError}</div>
              {fxSourceError && !fxReadbackErr && (
                <label className="admin-checkbox-line" style={{ marginTop: 6 }}>
                  <input
                    type="checkbox"
                    checked={fxForceOverwrite}
                    onChange={(e) => setFxForceOverwrite(e.target.checked)}
                  />
                  <span>我已确认覆盖数据库中损坏的汇率配置</span>
                </label>
              )}
            </div>
          </div>
        )}

        <div className="admin-fx-grid">
          {EDITABLE_CURRENCIES.map((cur) => (
            <div key={cur} className="admin-field">
              <label htmlFor={`admin-fx-${cur}`}>{CURRENCY_LABELS[cur]}</label>
              <input
                id={`admin-fx-${cur}`}
                type="number"
                step="0.0001"
                min="0.001"
                max="100"
                className="text-input mono"
                value={fxDraft[cur] ?? ""}
                onChange={(e) => setFxDraft((prev) => ({ ...prev, [cur]: e.target.value }))}
              />
              <span style={{ fontSize: 11, color: "var(--text-muted)" }}>
                默认：{fxMeta?.defaults?.[cur] ?? "—"}
              </span>
            </div>
          ))}
        </div>

        <div className="admin-editor-footer" style={{ marginTop: 14 }}>
          <span className="mono" style={{ fontSize: 11, color: "var(--text-muted)" }}>
            上次更新：{fxMeta?.updated_at ? formatDateTime(fxMeta.updated_at) : "未自定义"}
          </span>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            disabled={fxSaving || fxLoading || fxLocked}
            onClick={() => void handleSaveFx()}
          >
            <Save size={13} />
            {fxSaving ? "保存中..." : "保存动态汇率"}
          </button>
        </div>
      </section>

      {/* 卡片 2：非 VPS 过滤词维护 */}
      <section className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Filter size={16} color="#a78bfa" />
            非 VPS 过滤词热维护
            <span className={`badge ${nvkSourceError ? "badge-high" : "badge-info"}`}>
              {nvkSourceLabel(nvkMeta?.source)}
            </span>
            <span className="badge badge-neutral mono">{previewKeywordCount} / 300 词</span>
          </div>
          <div className="tag-row">
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              disabled={nvkLoading || nvkSaving}
              onClick={() => void loadNvk()}
            >
              <RefreshCw size={12} className={nvkLoading ? "spin" : ""} />
              重新加载
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={nvkSaving || nvkLoading || nvkReadbackErr}
              onClick={() => void handleResetNvk()}
            >
              <RotateCcw size={12} />
              恢复默认
            </button>
          </div>
        </div>

        <p style={{ fontSize: 12, color: "var(--text-muted)", margin: "0 0 12px" }}>
          每行或用逗号分隔一条关键词（保存时自动转小写去重，允许清空为空列表）。当未知商家帖子命中过滤词时将自动归类为 <code>non_vps</code> 剔除；保存后实时热生效，可在定向重解析中回刷历史帖子。
        </p>

        {nvkError && (
          <div className="admin-inline-error" style={{ marginBottom: 12 }}>
            <AlertTriangle size={14} style={{ flexShrink: 0 }} />
            <div>
              <div>{nvkError}</div>
              {nvkSourceError && !nvkReadbackErr && (
                <label className="admin-checkbox-line" style={{ marginTop: 6 }}>
                  <input
                    type="checkbox"
                    checked={nvkForceOverwrite}
                    onChange={(e) => setNvkForceOverwrite(e.target.checked)}
                  />
                  <span>我已确认覆盖数据库中损坏的过滤词配置</span>
                </label>
              )}
            </div>
          </div>
        )}

        <textarea
          className="text-input admin-textarea mono"
          rows={7}
          placeholder="每行一条，例如：&#10;礼品卡&#10;拼车&#10;netflix"
          value={nvkDraftText}
          onChange={(e) => setNvkDraftText(e.target.value)}
        />

        <div className="admin-editor-footer" style={{ marginTop: 14 }}>
          <span className="mono" style={{ fontSize: 11, color: "var(--text-muted)" }}>
            上次更新：{nvkMeta?.updated_at ? formatDateTime(nvkMeta.updated_at) : "沿用默认词典"}
          </span>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            disabled={nvkSaving || nvkLoading || nvkLocked}
            onClick={() => void handleSaveNvk()}
          >
            <Save size={13} />
            {nvkSaving ? "保存中..." : "保存非 VPS 过滤词"}
          </button>
        </div>
      </section>
    </div>
  );
}

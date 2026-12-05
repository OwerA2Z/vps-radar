import { useEffect, useMemo, useState } from "react";
import { Calculator, Copy, RefreshCw, TrendingUp } from "lucide-react";
import { api, formatCny, formatDateTime, isAbortError } from "../api";
import type {
  BillingCycleKey,
  CalculatorMetaResponse,
  CalculatorPrefill,
  DataMode,
  SkuSummary,
} from "../types";
import {
  buildListingCopyText,
  computeCalculatorResult,
  DEFAULT_CYCLES,
  formatUtcDateOffset,
  SUPPORTED_CURRENCIES,
} from "../utils/calculator";

interface CalculatorTabProps {
  mode: DataMode;
  prefill: CalculatorPrefill | null;
  refreshKey: number;
  onNavigateSku: (vendor: string, skuKey?: string) => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

function fxSourceBadgeText(source: CalculatorMetaResponse["fx_source"] | undefined): string {
  if (source === "db") return "后台自定义汇率";
  if (source === "env") return "环境变量汇率";
  if (source === "error") return "汇率回退默认";
  return "系统默认汇率";
}

function formatBaselineLabel(summary: SkuSummary | null): string {
  if (!summary) return "市场基准";
  if (summary.baseline_fallback === "ineligible") return "非标准机型";
  if (summary.baseline_window_days && summary.baseline_window_days > 0) {
    return summary.baseline_fallback === "90d"
      ? `${summary.baseline_window_days}D 基准（已回退）`
      : `${summary.baseline_window_days}D 基准`;
  }
  return summary.baseline_fallback === "all" ? "全历史基准（已回退）" : "全历史基准";
}

export function CalculatorTab({
  mode,
  prefill,
  refreshKey,
  onNavigateSku,
  onNotify,
}: CalculatorTabProps) {
  const [meta, setMeta] = useState<CalculatorMetaResponse | null>(null);
  const [skus, setSkus] = useState<SkuSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const [selectedSkuKey, setSelectedSkuKey] = useState<string>("");
  const [renewPriceText, setRenewPriceText] = useState<string>(() => (prefill ? "" : "39.9"));
  const [renewCurrency, setRenewCurrency] = useState<string>("USD");
  const [billingCycle, setBillingCycle] = useState<BillingCycleKey>("yearly");
  const [expireDate, setExpireDate] = useState<string>(() =>
    prefill ? "" : formatUtcDateOffset(180)
  );
  const [askPriceText, setAskPriceText] = useState<string>("");
  const [customTitle, setCustomTitle] = useState<string>("");

  // 每分钟刷新当前精确 UTC 时刻，与后端 calculate_residual_value 保持同一参考时钟语义
  useEffect(() => {
    const timer = window.setInterval(() => setNowMs(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    Promise.all([
      api.getCalculatorMeta(controller.signal),
      api.getSkus(mode, "ALL", controller.signal),
    ])
      .then(([metaRes, skusRes]) => {
        if (controller.signal.aborted) return;
        setMeta(metaRes);
        setSkus(skusRes.items);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        onNotify(err instanceof Error ? err.message : "加载计算器元数据失败", true);
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [mode, refreshKey, onNotify]);

  // 从趋势明细带入时：帖子缺项严格留空，绝不套用 39.9 / +180天 假值误导评估
  useEffect(() => {
    if (!prefill) return;
    setNowMs(Date.now());
    const nextSkuKey = prefill.sku_key ?? "";
    setSelectedSkuKey(nextSkuKey);
    const matched = nextSkuKey
      ? meta?.sku_presets.find((p) => p.sku_key === nextSkuKey) ?? null
      : null;

    if (prefill.renew_price !== undefined && prefill.renew_price !== null) {
      setRenewPriceText(String(prefill.renew_price));
    } else if (matched?.default_renew_price !== undefined && matched?.default_renew_price !== null) {
      setRenewPriceText(String(matched.default_renew_price));
    } else {
      setRenewPriceText("");
    }

    if (prefill.renew_currency) {
      setRenewCurrency(prefill.renew_currency.toUpperCase());
    } else if (matched?.default_renew_currency) {
      setRenewCurrency(matched.default_renew_currency.toUpperCase());
    } else {
      setRenewCurrency("USD");
    }

    if (prefill.billing_cycle) {
      setBillingCycle(prefill.billing_cycle as BillingCycleKey);
    } else if (matched?.default_billing_cycle) {
      setBillingCycle(matched.default_billing_cycle as BillingCycleKey);
    } else {
      setBillingCycle("yearly");
    }

    setExpireDate(prefill.expire_date ? prefill.expire_date : "");
    setAskPriceText(
      prefill.ask_price_cny !== undefined && prefill.ask_price_cny !== null
        ? String(prefill.ask_price_cny)
        : ""
    );
    setCustomTitle(prefill.title || "");
  }, [prefill, meta]);

  const presets = meta?.sku_presets ?? [];
  const cycles = meta?.billing_cycles?.length ? meta.billing_cycles : DEFAULT_CYCLES;
  const fxRates = meta?.fx_rates ?? {
    CNY: 1,
    USD: 7.25,
    CAD: 5.25,
    EUR: 7.85,
    HKD: 0.93,
    JPY: 0.048,
  };

  const presetsByVendor = useMemo(() => {
    const groups = new Map<string, typeof presets>();
    for (const p of presets) {
      const list = groups.get(p.vendor) || [];
      list.push(p);
      groups.set(p.vendor, list);
    }
    return Array.from(groups.entries());
  }, [presets]);

  const selectedPreset = useMemo(
    () => presets.find((p) => p.sku_key === selectedSkuKey) ?? null,
    [presets, selectedSkuKey]
  );

  const marketSummary = useMemo(
    () => (selectedSkuKey ? skus.find((s) => s.sku_key === selectedSkuKey) ?? null : null),
    [skus, selectedSkuKey]
  );

  const handleSelectPreset = (skuKey: string) => {
    setNowMs(Date.now());
    setSelectedSkuKey(skuKey);
    const preset = presets.find((p) => p.sku_key === skuKey);
    if (!preset) return;
    if (preset.default_renew_price !== null && preset.default_renew_price !== undefined) {
      setRenewPriceText(String(preset.default_renew_price));
    }
    if (preset.default_renew_currency) {
      setRenewCurrency(preset.default_renew_currency);
    }
    if (preset.default_billing_cycle) {
      setBillingCycle(preset.default_billing_cycle as BillingCycleKey);
    }
  };

  // 核心实时折算（抽离至 utils/calculator.ts，与后端 calculate_residual_value 精确十进制 ROUND_HALF_UP 对齐）
  const calc = useMemo(
    () =>
      computeCalculatorResult({
        renewPriceText,
        renewCurrency,
        billingCycle,
        expireDate,
        askPriceText,
        fxRates,
        cycles,
        nowMs,
      }),
    [renewPriceText, renewCurrency, billingCycle, expireDate, askPriceText, fxRates, cycles, nowMs]
  );

  const baselineLabel = formatBaselineLabel(marketSummary);

  // 对比市场基准中位数评估（参数缺失时不强行给评级）
  const verdict = useMemo(() => {
    const med = marketSummary?.median_ask_premium_cny;
    const sampleCnt = marketSummary?.baseline_sample_count ?? 0;

    if (calc.isInvalidDate) {
      return {
        label: "日期无效",
        badgeClass: "badge-high",
        desc: "到期日期不是有效的日历日期（例如 2 月 30 日不存在），请修正后再进行残值评估。",
        diff: null as number | null,
        marketMedian: med ?? null,
        sampleCnt,
      };
    }

    if (calc.residualCny === null) {
      return {
        label: "待补全参数",
        badgeClass: "badge-neutral",
        desc: "请先完整填写有效的官方续费价与未过期到期日期，系统将按 UTC 精确折算剩余价值。",
        diff: null as number | null,
        marketMedian: med ?? null,
        sampleCnt,
      };
    }

    if (!selectedSkuKey || med === null || med === undefined || sampleCnt < 2) {
      return {
        label: "样本不足",
        badgeClass: "badge-neutral",
        desc: selectedSkuKey
          ? `该机型当前（${baselineLabel}）有效卖盘基准样本不足（< 2 条），暂无法自动定级。`
          : "选择上方 SKU 预设并填写卖家一口价，可自动对比市场卖盘基准净溢价中位数。",
        diff: null as number | null,
        marketMedian: med ?? null,
        sampleCnt,
      };
    }
    if (calc.netPremiumCny === null) {
      return {
        label: "待填一口价",
        badgeClass: "badge-info",
        desc: `当前市场（${baselineLabel}）卖盘净溢价中位数为 ${formatCny(med, true)}（${sampleCnt} 样本），输入卖家一口总价后即时给出溢价评级。`,
        diff: null as number | null,
        marketMedian: med,
        sampleCnt,
      };
    }
    const diff = Math.round((calc.netPremiumCny - med) * 100) / 100;
    const isBargain = diff <= -30 || (med > 0 && diff / med <= -0.25);
    const isHigh = diff >= 50 || (med > 0 && diff / med >= 0.4);
    if (isBargain) {
      return {
        label: "捡漏",
        badgeClass: "badge-low",
        desc: `低于市场中位数（${baselineLabel}）${formatCny(Math.abs(diff))}，具备较高性价比，建议核验交割方式与线路状态。`,
        diff,
        marketMedian: med,
        sampleCnt,
      };
    }
    if (isHigh) {
      return {
        label: "偏高",
        badgeClass: "badge-high",
        desc: `高于市场中位数（${baselineLabel}）${formatCny(diff, true)}，溢价偏高，建议结合近期趋势图谨慎评估。`,
        diff,
        marketMedian: med,
        sampleCnt,
      };
    }
    return {
      label: "合理",
      badgeClass: "badge-info",
      desc: `与市场中位数（${baselineLabel}）偏差 ${formatCny(diff, true)}，处于当前合理行情区间。`,
      diff,
      marketMedian: med,
      sampleCnt,
    };
  }, [selectedSkuKey, marketSummary, baselineLabel, calc.residualCny, calc.netPremiumCny]);

  // 标准挂单文案：原生兼容后端 parser.py 的 nodeseek_calculator / 续费 / 到期 / 明盘一口价规则
  const listingCopyText = useMemo(() => {
    const skuText = selectedPreset
      ? `${selectedPreset.vendor} ${selectedPreset.label}`
      : customTitle.trim() || "VPS 机器";
    return buildListingCopyText({
      skuText,
      renewCurrency,
      expireDate,
      nowMs,
      calc,
    });
  }, [selectedPreset, customTitle, renewCurrency, calc, expireDate, nowMs]);

  const handleCopyListing = async () => {
    try {
      await navigator.clipboard.writeText(listingCopyText);
      onNotify("已复制标准挂单残值文案到剪贴板");
    } catch {
      onNotify("复制失败，请手动选中下方文案复制", true);
    }
  };

  return (
    <div className="calc-layout">
      {/* 左侧参数输入区 */}
      <div className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Calculator size={16} color="var(--accent-cyan)" />
            残值 & 溢价评估计算器
          </div>
          <span className="badge badge-info">
            {loading ? (
              <>
                <RefreshCw size={11} className="spin" /> 加载汇率中
              </>
            ) : (
              fxSourceBadgeText(meta?.fx_source)
            )}
          </span>
        </div>

        <div className="admin-field" style={{ marginBottom: 14 }}>
          <label htmlFor="calc-sku-select">选择热门机型预设（自动填充官方续费与周期，并联动市场基准）</label>
          <select
            id="calc-sku-select"
            className="select-input"
            style={{ width: "100%" }}
            value={selectedSkuKey}
            onChange={(e) => handleSelectPreset(e.target.value)}
          >
            <option value="">自定义机型（手工填写参数）</option>
            {presetsByVendor.map(([vendorName, list]) => (
              <optgroup key={vendorName} label={vendorName}>
                {list.map((p) => (
                  <option key={p.sku_key} value={p.sku_key}>
                    {p.label}
                    {p.region ? ` [${p.region}]` : ""}
                    {p.default_renew_price
                      ? ` · ${p.default_renew_price} ${p.default_renew_currency || "USD"}`
                      : ""}
                  </option>
                ))}
              </optgroup>
            ))}
          </select>
        </div>

        <div className="admin-form-grid-3" style={{ marginBottom: 14 }}>
          <div className="admin-field">
            <label htmlFor="calc-renew-price">官方续费价</label>
            <input
              id="calc-renew-price"
              type="number"
              step="0.01"
              min="0"
              className="text-input mono"
              value={renewPriceText}
              onChange={(e) => setRenewPriceText(e.target.value)}
              placeholder="请输入续费价（如 39.9）"
            />
          </div>

          <div className="admin-field">
            <label htmlFor="calc-currency">续费币种</label>
            <select
              id="calc-currency"
              className="select-input"
              value={renewCurrency}
              onChange={(e) => setRenewCurrency(e.target.value)}
            >
              {SUPPORTED_CURRENCIES.map((cur) => (
                <option key={cur} value={cur}>
                  {cur}（1 {cur} = {fxRates[cur] ?? 1} CNY）
                </option>
              ))}
            </select>
          </div>

          <div className="admin-field">
            <label htmlFor="calc-cycle">计费周期</label>
            <select
              id="calc-cycle"
              className="select-input"
              value={billingCycle}
              onChange={(e) => setBillingCycle(e.target.value as BillingCycleKey)}
            >
              {cycles.map((c) => (
                <option key={c.key} value={c.key}>
                  {c.label}（{c.days} 天）
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="admin-form-grid-2" style={{ marginBottom: 14 }}>
          <div className="admin-field">
            <label htmlFor="calc-expire-date">到期日期（按 UTC 00:00 与当前时刻精确折算）</label>
            <input
              id="calc-expire-date"
              type="date"
              className="text-input mono"
              value={expireDate}
              onChange={(e) => {
                setNowMs(Date.now());
                setExpireDate(e.target.value);
              }}
            />
            <div className="tag-row" style={{ marginTop: 6 }}>
              {[30, 90, 180, 365].map((d) => (
                <button
                  key={d}
                  type="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() => {
                    setNowMs(Date.now());
                    setExpireDate(formatUtcDateOffset(d));
                  }}
                >
                  +{d}天
                </button>
              ))}
            </div>
          </div>

          <div className="admin-field">
            <label htmlFor="calc-ask-price">卖家一口总价（CNY，选填）</label>
            <input
              id="calc-ask-price"
              type="number"
              step="0.01"
              min="0"
              className="text-input mono"
              value={askPriceText}
              onChange={(e) => setAskPriceText(e.target.value)}
              placeholder="输入总价自动计算净溢价与评级"
            />
            <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 6 }}>
              汇率更新时间：{meta?.fx_updated_at ? formatDateTime(meta.fx_updated_at) : "沿用默认/环境变量"}
            </div>
          </div>
        </div>

        {calc.isInvalidDate && (
          <div className="admin-inline-error" style={{ marginBottom: 12 }}>
            到期日期「{expireDate}」不是合法的日历日期（例如 2 月 30 日不存在），请修改后重新评估。
          </div>
        )}
        {calc.isExpired && (
          <div className="admin-inline-error" style={{ marginBottom: 12 }}>
            到期日期（UTC 00:00）早于当前时刻（已过期 {Math.abs(calc.remainingDays ?? 0).toFixed(1)} 天），残值为空。
          </div>
        )}
        {calc.capped && (
          <div className="admin-inline-info" style={{ marginBottom: 12 }}>
            剩余天数已按 2 倍计费周期上限（{calc.cycleDays * 2} 天）封顶，与后端解析口径一致。
          </div>
        )}

        {/* 挂单文案预览 */}
        <div className="calc-copy-box">
          <div className="panel-header" style={{ marginBottom: 8 }}>
            <span style={{ fontSize: 12, fontWeight: 600, color: "var(--text-secondary)" }}>
              论坛挂单残值文案模板（兼容本雷达解析器标准格式）
            </span>
            <button type="button" className="btn btn-sm btn-primary" onClick={() => void handleCopyListing()}>
              <Copy size={13} />
              一键复制文案
            </button>
          </div>
          <pre className="calc-copy-pre mono">{listingCopyText}</pre>
        </div>
      </div>

      {/* 右侧实时估值与市场对标卡片 */}
      <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div className="panel">
          <div className="panel-title" style={{ marginBottom: 12 }}>
            实时折算结果
          </div>

          <div className="calc-result-grid">
            <div className="stat-mini">
              <div className="stat-mini-label">剩余天数 (UTC)</div>
              <div className="stat-mini-value mono">
                {calc.remainingDays !== null && !calc.isExpired
                  ? `${calc.remainingDays.toFixed(1)} 天`
                  : "—"}
              </div>
            </div>
            <div className="stat-mini">
              <div className="stat-mini-label">当前汇率 (1 {renewCurrency})</div>
              <div className="stat-mini-value mono" style={{ color: "var(--accent-cyan)" }}>
                ¥{calc.rate}
              </div>
            </div>
            <div className="stat-mini">
              <div className="stat-mini-label">周期续费折合</div>
              <div className="stat-mini-value mono">{formatCny(calc.renewCny)}</div>
            </div>
            <div className="stat-mini">
              <div className="stat-mini-label">估算剩余价值</div>
              <div className="stat-mini-value mono" style={{ color: "var(--status-ok-text)", fontSize: 20 }}>
                {formatCny(calc.residualCny)}
              </div>
            </div>
            <div className="stat-mini">
              <div className="stat-mini-label">净溢价</div>
              <div
                className="stat-mini-value mono"
                style={{
                  fontSize: 20,
                  color:
                    calc.netPremiumCny !== null
                      ? calc.netPremiumCny > 0
                        ? "var(--status-ask-text)"
                        : "var(--status-bid-text)"
                      : undefined,
                }}
              >
                {formatCny(calc.netPremiumCny, true)}
              </div>
            </div>
            <div className="stat-mini">
              <div className="stat-mini-label">溢价率（相对残值）</div>
              <div className="stat-mini-value mono">
                {calc.premiumRatioPct !== null
                  ? `${calc.premiumRatioPct > 0 ? "+" : ""}${calc.premiumRatioPct}%`
                  : "—"}
              </div>
            </div>
          </div>
        </div>

        {/* 市场对标徽章卡 */}
        <div className="panel">
          <div className="panel-header" style={{ marginBottom: 10 }}>
            <div className="panel-title">
              市场行情对标评估
              <span className={`badge ${verdict.badgeClass}`}>{verdict.label}</span>
              {marketSummary && (
                <span className="badge badge-neutral mono">{baselineLabel}</span>
              )}
            </div>
            {selectedPreset && (
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => onNavigateSku(selectedPreset.vendor, selectedPreset.sku_key)}
              >
                <TrendingUp size={13} />
                看历史趋势
              </button>
            )}
          </div>

          <p style={{ margin: "0 0 12px", fontSize: 13, color: "var(--text-secondary)" }}>
            {verdict.desc}
          </p>

          {marketSummary && (
            <div className="stat-strip" style={{ marginBottom: 0 }}>
              <div className="stat-mini">
                <div className="stat-mini-label">市场卖盘基准中位数（{baselineLabel}）</div>
                <div className="stat-mini-value mono" style={{ color: "var(--accent-cyan)" }}>
                  {formatCny(marketSummary.median_ask_premium_cny, true)}
                </div>
              </div>
              <div className="stat-mini">
                <div className="stat-mini-label">相对市场偏差</div>
                <div
                  className="stat-mini-value mono"
                  style={{
                    color:
                      verdict.diff !== null
                        ? verdict.diff < 0
                          ? "var(--status-ok-text)"
                          : verdict.diff > 0
                            ? "var(--status-ask-text)"
                            : undefined
                        : undefined,
                  }}
                >
                  {formatCny(verdict.diff, true)}
                </div>
              </div>
              <div className="stat-mini">
                <div className="stat-mini-label">基准有效样本</div>
                <div className="stat-mini-value mono">
                  {marketSummary.baseline_sample_count ?? 0} 条
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

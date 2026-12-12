import { useEffect, useMemo, useState } from "react";
import { Calculator, Copy, RefreshCw, TrendingUp } from "lucide-react";
import { safeHttpUrl } from "../utils/sanitize";
import { api, formatCny, formatDateTime, formatShortDate, isAbortError } from "../api";
import type {
  BillingCycleKey,
  CalculatorMetaResponse,
  CalculatorPrefill,
  DataMode,
  EstimateBand,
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
  if (source === "db") return "自定义汇率";
  if (source === "env") return "预设汇率";
  if (source === "error") return "汇率加载失败，使用默认值";
  return "默认汇率";
}

// 同价按中秩计算，避免所有卖家同价时显示为历史极值。
export function PricePosition({band, premium}: {band: EstimateBand; premium: number | null}) {
  if (band.low == null || band.high == null || band.median == null) return null;
  const prices = band.prices;
  const rank = premium == null ? null : Math.round(100 * prices.reduce((n,p) =>
    n + (p < premium ? 1 : p === premium ? 0.5 : 0), 0) / prices.length);
  const diff = premium == null ? null : Math.round((band.median - premium) * 100) / 100;
  return <div className="price-position">
    <div className="quote-head">
      <span>净溢价中位数 <b>{formatCny(band.median,true)}</b></span>
      <span>样本可信度 · {band.count >= 10 ? "较高" : band.count >= 5 ? "中等" : "有限"}</span>
    </div>
    <div className="price-track" aria-label="近90天净溢价分布">
      {rank != null && <i style={{left:rank+"%"}} />}
    </div>
    <div className="price-labels"><span>偏低</span><span>常见区间</span><span>偏高</span></div>
    {rank != null && diff != null ? <p>当前报价 · 第 {rank} 百分位 · <b>{diff === 0 ? "与中位数持平" :
      (diff > 0 ? "比中位数省 " : "高于中位数 ") + formatCny(Math.abs(diff))}</b></p> :
      <p>填写卖家总价及续费信息，查看报价在同款中的位置。</p>}
  </div>;
}

export function CalculatorTab({
  mode,
  prefill,
  refreshKey,
  onNavigateSku,
  onNotify,
}: CalculatorTabProps) {
  const [meta, setMeta] = useState<CalculatorMetaResponse | null>(null);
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
  const [quotedPremium, setQuotedPremium] = useState<number | null>(null);
  const [customTitle, setCustomTitle] = useState<string>("");

  // 每分钟刷新当前精确 UTC 时刻，与后端 calculate_residual_value 保持同一参考时钟语义
  useEffect(() => {
    const timer = window.setInterval(() => setNowMs(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    api.getCalculatorMeta(controller.signal)
      .then(metaRes => {
        if (!controller.signal.aborted) setMeta(metaRes);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        onNotify(err instanceof Error ? err.message : "计算器加载失败", true);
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
    const premium = prefill.price_mode === "premium" || prefill.price_mode === "residual_plus"
      ? prefill.net_premium_cny ?? null : null;
    setQuotedPremium(premium);
    setAskPriceText(
      premium == null && prefill.ask_price_cny !== undefined && prefill.ask_price_cny !== null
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

  const handleSelectPreset = (skuKey: string) => {
    setNowMs(Date.now());
    setSelectedSkuKey(skuKey);
    setQuotedPremium(null);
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
        askPriceText, quotedPremium,
        fxRates,
        cycles,
        nowMs,
      }),
    [renewPriceText, renewCurrency, billingCycle, expireDate, askPriceText, quotedPremium, fxRates, cycles, nowMs]
  );

  // 从原帖进入时排除同一卖家。数据域切换或选择其他机型后不沿用旧报价。
  const [bands, setBands] = useState<EstimateBand[]>();
  const [estimateError, setEstimateError] = useState(false);
  const [retryEstimate, setRetryEstimate] = useState(0);
  const source = prefill?.sku_key === selectedSkuKey ? prefill : null;
  const estimateMode = mode === "all" && source?.is_demo != null ? (source.is_demo ? "demo" : "real") : mode;
  useEffect(() => {
    setBands(undefined);
    setEstimateError(false);
    if (!selectedSkuKey) return;
    const controller = new AbortController();
    api.getOffers(estimateMode, controller.signal, selectedSkuKey, source?.post_id).then(result => {
      if (!controller.signal.aborted) setBands(result.estimates);
    }).catch(() => { if (!controller.signal.aborted) setEstimateError(true); });
    return () => controller.abort();
  }, [selectedSkuKey, estimateMode, source?.post_id, refreshKey, retryEstimate]);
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
            残值计算器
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
          <label htmlFor="calc-sku-select">选择机型，自动填写续费金额和周期</label>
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
              value={quotedPremium == null ? askPriceText : calc.askNum ?? ""}
              onChange={(e) => { setQuotedPremium(null); setAskPriceText(e.target.value); }}
              placeholder="输入总价自动计算净溢价与评级"
            />
            <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 6 }}>
              {quotedPremium != null ? "按当前残值与原帖净溢价 " + formatCny(quotedPremium,true) + " 折算，手动输入可改为一口价"
                : "汇率更新时间：" + (meta?.fx_updated_at ? formatDateTime(meta.fx_updated_at) : "使用默认汇率")}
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
            剩余天数已按 2 倍计费周期上限（{calc.cycleDays * 2} 天）封顶。
          </div>
        )}

        {/* 挂单文案预览 */}
        <div className="calc-copy-box">
          <div className="panel-header" style={{ marginBottom: 8 }}>
            <span style={{ fontSize: 12, fontWeight: 600, color: "var(--text-secondary)" }}>
              挂单文案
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

        <section className="panel estimate" aria-label="智能估价">
          <div className="quote-head">
            <h2 className="panel-title">智能估价</h2>
            {selectedPreset && <button type="button" className="btn btn-sm"
              onClick={() => onNavigateSku(selectedPreset.vendor, selectedPreset.sku_key)}>
              <TrendingUp size={13} /> 看历史趋势
            </button>}
          </div>
          {!selectedSkuKey ? <p>选择机型后，按近期同款挂单估算买入和挂牌总价。</p> :
            estimateError ? <button className="btn btn-sm" onClick={() => setRetryEstimate(n => n+1)}>行情加载失败 · 重试</button> :
            !bands ? <p>正在核对同款报价…</p> : !bands.length ? <p>近 90 天暂无可参考的其他卖家挂单。</p> :
            bands.map(band => {
              const residual = calc.residualCny;
              return <div key={String(band.demo)}>
                <p>{band.demo ? "演示数据" : "真实行情"} · 近 90 天 · {band.count} 位卖家{source?.post_id && " · 排除原卖家"}</p>
                {band.low == null || band.high == null || band.median == null ?
                  <p>少于 3 位卖家，仅展示参考帖。</p> : <>
                  <div className="estimate-prices">
                    <span>参考买入总价<b>{residual != null && residual + band.low > 0 ? formatCny(residual + band.low) : "—"}</b></span>
                    <span>参考挂牌总价<b>{residual != null && residual + band.median > 0 ? formatCny(residual + band.median) : "—"}</b></span>
                  </div>
                  <PricePosition band={band} premium={calc.netPremiumCny} />
                  <p>常见净溢价 {formatCny(band.low,true)} ～ {formatCny(band.high,true)}（中间 50%）</p>
                  <p>{residual == null ? "请填写有效续费金额、周期和到期日以计算总价。" :
                    "买入按残值加下四分位溢价，挂牌按残值加中位溢价。参考挂单，非成交价。"}</p>
                </>}
                {band.refs.map(ref => {
                  const link = safeHttpUrl(ref.link);
                  return <div className="estimate-ref" key={ref.post_id}>
                    <small>{formatShortDate(ref.pub_date)} · {ref.open ? "在售" : ref.trade_status === "closed" ? "已完结" : "已到期"}</small>
                    {link ? <a href={link} target="_blank" rel="noopener noreferrer">{ref.title} ↗</a> : <span>{ref.title}</span>}
                    <b>{formatCny(ref.net_premium_cny,true)}</b>
                  </div>;
                })}
              </div>;
            })}
        </section>

      </div>
    </div>
  );
}

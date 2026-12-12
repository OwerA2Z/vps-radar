import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Beaker,
  CheckCircle2,
  ExternalLink,
  FlaskConical,
  Play,
  RefreshCw,
  RotateCcw,
  Sparkles,
  Tag,
} from "lucide-react";
import { TradeRecordEditModal } from "./TradeRecordEditModal";
import { api, formatDateTime, formatCny, formatShortDate, isAbortError, priceModeLabel } from "../api";
import type {
  AdminVendorConfig,
  ParserIssueScope,
  ReviewIssue,
  ParserQualityResponse,
  ParserQualitySample,
  ParserTestResponse,
  ReparseResponse,
} from "../types";
import { safeHttpUrl } from "../utils/sanitize";

interface AdminParserSectionProps {
  active: boolean;
  onDataChanged: () => void;
  vendors: AdminVendorConfig[];
  reparseBusy: boolean;
  reparsePending: boolean;
  reparsePendingNotice: string | null;
  reparseChecking: boolean;
  lastReparse: ReparseResponse | null;
  reparseFinishSeq: number;
  onTriggerReparse: (opts: {
    allowLlm: boolean;
    isDemo?: number;
    scope?: ParserIssueScope;
    days?: number;
    vendor?: string | null;
    limit?: number;
  }) => Promise<void>;
  onCheckReparseStatus: () => Promise<void>;
  onAuthError: (err: unknown, fallback: string) => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

const QUALITY_DAYS_OPTIONS: { value: number; label: string }[] = [
  { value: 7, label: "7D" },
  { value: 30, label: "30D" },
  { value: 90, label: "90D" },
  { value: 0, label: "全部" },
];

const ISSUE_OPTIONS: { value: ReviewIssue; label: string }[] = [
  { value: "all", label: "全部异常" },
  { value: "price_alert", label: "价格预警" },
  { value: "duplicate", label: "疑似重复" },
  { value: "unknown", label: "未识别机型" },
  { value: "general", label: "仅识别商家" },
  { value: "low_confidence", label: "低置信度" },
  { value: "missing_price", label: "缺价" },
];

function formatPct(rate: number | null | undefined): string {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) return "0.0%";
  return `${(rate * 100).toFixed(1)}%`;
}

export function AdminParserSection({
  active,
  onDataChanged,
  vendors,
  reparseBusy,
  reparsePending,
  reparsePendingNotice,
  reparseChecking,
  lastReparse,
  reparseFinishSeq,
  onTriggerReparse,
  onCheckReparseStatus,
  onAuthError,
  onNotify,
}: AdminParserSectionProps) {
  const [days, setDays] = useState<number>(30);
  const [isDemo, setIsDemo] = useState<number>(0);
  const [issue, setIssue] = useState<ReviewIssue>("all");
  const [offset, setOffset] = useState(0);
  const [editing, setEditing] = useState<ParserQualitySample | null>(null);
  const review = useRef<HTMLElement>(null);
  const pageSize = 15;
  const manualOnly = issue === "duplicate" || issue === "price_alert";
  // 人工核对类型只控制列表，不允许传给批量重解析。
  const scope: ParserIssueScope = issue === "all" || issue === "duplicate" || issue === "price_alert" ? "unknown" : issue;
  function selectIssue(next: ReviewIssue) {
    setIssue(next);
    setOffset(0);
    review.current?.scrollIntoView({block: "start"});
  }
  const [report, setReport] = useState<ParserQualityResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadSeq, setReloadSeq] = useState<number>(0);

  // 快捷定向重解析商家筛选（可选）
  const [quickVendor, setQuickVendor] = useState<string>("");

  // 在线测试沙箱状态
  const [sbTitle, setSbTitle] = useState<string>("");
  const [sbDesc, setSbDesc] = useState<string>("");
  const [sbFromSnippet, setSbFromSnippet] = useState<boolean>(false);
  const [sbCategory, setSbCategory] = useState<string>("trade");
  const [sbPubDate, setSbPubDate] = useState<string>("");
  const [sbAllowLlm, setSbAllowLlm] = useState<boolean>(false);
  const [sbTesting, setSbTesting] = useState<boolean>(false);
  const [sbResult, setSbResult] = useState<ParserTestResponse | null>(null);
  const sandboxRef = useRef<HTMLElement | null>(null);
  const sbSeqRef = useRef<number>(0);

  const loadQuality = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setLoadError(null);
      // 翻页时保留上方指标高度，不让手机端筛选栏随加载跳动。
      setReport(old => old && old.days === days && old.is_demo === isDemo ? old : null);
      try {
        const res = await api.getAdminParserQuality(
          { days, isDemo, issue, limit: pageSize, offset },
          signal
        );
        if (!signal?.aborted) {
          if (offset && offset >= res.sample_total) setOffset(Math.max(0, offset - pageSize));
          else setReport(res);
        }
      } catch (err) {
        if (signal?.aborted || isAbortError(err)) return;
        setReport(null);
        const msg = err instanceof Error ? err.message : "加载解析质量看板失败";
        setLoadError(msg);
        onAuthError(err, "加载解析质量看板失败");
      } finally {
        if (!signal?.aborted) {
          setLoading(false);
        }
      }
    },
    [days, isDemo, issue, offset, onAuthError]
  );

  const requestQualityReload = useCallback(() => {
    setReloadSeq((prev) => prev + 1);
  }, []);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    void loadQuality(controller.signal);
    return () => {
      controller.abort();
    };
  }, [active, loadQuality, reloadSeq, reparseFinishSeq]);

  const handleBringSampleToSandbox = (sample: ParserQualitySample) => {
    sbSeqRef.current += 1;
    setSbTesting(false);
    setSbTitle(sample.title);
    setSbDesc(sample.description_snippet || "");
    setSbFromSnippet(Boolean(sample.description_snippet));
    setSbCategory("trade");
    setSbPubDate(sample.pub_date || "");
    setSbResult(null);
    sandboxRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    onNotify("已将样本标题与前 180 字正文摘要带入规则测试沙箱");
  };

  const handleTestSandbox = async (e: FormEvent) => {
    e.preventDefault();
    const cleanedTitle = sbTitle.trim();
    if (!cleanedTitle) {
      onNotify("请输入待测试帖子标题", true);
      return;
    }
    const seq = ++sbSeqRef.current;
    setSbTesting(true);
    try {
      const res = await api.testAdminParser({
        title: cleanedTitle,
        description: sbDesc,
        category: sbCategory.trim() || "trade",
        pub_date: sbPubDate.trim() || null,
        allow_llm: sbAllowLlm,
      });
      if (sbSeqRef.current === seq) {
        setSbResult(res);
      }
    } catch (err) {
      if (sbSeqRef.current === seq) {
        onAuthError(err, "规则测试执行失败");
      }
    } finally {
      if (sbSeqRef.current === seq) {
        setSbTesting(false);
      }
    }
  };

  const handleQuickReparse = async (scope: ParserIssueScope, allowLlm: boolean, limit = 0) => {
    await onTriggerReparse({
      allowLlm,
      isDemo,
      scope,
      days,
      vendor: quickVendor || null,
      limit,
    });
    // 同步终态与超时后轮询终态均由 reparseFinishSeq 统一触发可取消刷新，无需在此重复发起裸请求
  };

  function finishEdit(message: string) {
    setEditing(null);
    requestQualityReload();
    onDataChanged();
    onNotify(message);
  }
  const health = report?.health;
  const q = report?.quality;
  const f = report?.funnel;
  const src = report?.by_source;

  return (
    <div className="parser-admin-wrap">
      {/* 1. 解析质量看板 */}
      <section className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Beaker size={16} color="var(--accent-cyan)" />
            数据健康
            {report && (
              <span className="badge badge-neutral mono">
                待分析帖子 {report.target_posts} 条
              </span>
            )}
          </div>
          <div className="filter-row">
            <div className="segmented" title="切换统计时间窗口">
              {QUALITY_DAYS_OPTIONS.map((opt) => (
                <button
                  key={opt.value}
                  type="button"
                  className={days === opt.value ? "active" : ""}
                  onClick={() => { setOffset(0); setDays(opt.value); }}
                >
                  {opt.label}
                </button>
              ))}
            </div>
            <div className="segmented" title="切换真实/演示数据域">
              <button
                type="button"
                className={isDemo === 0 ? "active" : ""}
                onClick={() => { setOffset(0); setIsDemo(0); }}
              >
                真实数据
              </button>
              <button
                type="button"
                className={isDemo === 1 ? "active" : ""}
                onClick={() => { setOffset(0); setIsDemo(1); }}
              >
                演示数据
              </button>
            </div>
            <button
              type="button"
              className="btn btn-sm"
              disabled={loading}
              onClick={requestQualityReload}
            >
              <RefreshCw size={12} className={loading ? "spin" : ""} />
              刷新
            </button>
          </div>
        </div>

        {loadError && (
          <div className="admin-inline-error" style={{ marginBottom: 12 }}>
            {loadError} <button className="btn btn-sm" onClick={requestQualityReload}>重试</button>
          </div>
        )}

        {loading && !report && <p role="status">正在统计…</p>}
        {report && health && <>
        <div className="health-summary">
          <div>
            <span>{isDemo ? "演示数据" : "采集成功率"}</span>
            <strong>{isDemo ? "离线样本" : health.attempts ? formatPct(health.successes / health.attempts) : "暂无记录"}</strong>
            <small>{isDemo ? "不计入真实采集" : health.attempts ? "最近 " + health.attempts + " 次 · 成功 " + health.successes + " 次" : "最多统计最近 30 次"}</small>
          </div>
          <div>
            <span>{isDemo ? "最新发帖" : "最近采集"}</span>
            <strong>{(isDemo ? health.latest_post : health.last_sync) ? formatShortDate((isDemo ? health.latest_post : health.last_sync)!) : "—"}</strong>
            <small>{isDemo ? "按发帖时间统计" : health.latest_post ? "最新帖子 " + formatDateTime(health.latest_post) : "暂无帖子"}</small>
          </div>
          <button onClick={() => selectIssue("price_alert")}>
            <span>价格预警 ↘</span><strong>{health.price_alerts}</strong><small>高溢价或低价挂单</small>
          </button>
          <button onClick={() => selectIssue("duplicate")}>
            <span>疑似重复 ↘</span><strong>{health.duplicates}</strong><small>同一作者、相同标题</small>
          </button>
        </div>
        <div className="quality-complete">
          <strong>报价解析完整率　{report.target_posts ? formatPct(health.complete / report.target_posts) : "—"}</strong>
          <span>{health.complete} / {report.target_posts} 条已识别机型、方向和价格</span>
        </div>
        {/* KPI 指标网格 */}
        <div className="parser-kpi-grid">
          <div className="parser-kpi-card">
            <div className="parser-kpi-label">总扫描 / 交易帖</div>
            <div className="parser-kpi-value mono">
              {f?.total_posts ?? 0} <span className="parser-kpi-sub">/ {f?.trade_posts ?? 0}</span>
            </div>
            <div className="parser-kpi-foot">
              VPS {f?.vps_posts ?? 0} · 非VPS {f?.non_vps_posts ?? 0} · 已完结 {f?.closed_posts ?? 0}
            </div>
          </div>

          <div className="parser-kpi-card">
            <div className="parser-kpi-label">机型识别率</div>
            <div className="parser-kpi-value mono" style={{ color: "var(--accent-emerald)" }}>
              {report.target_posts ? formatPct(q?.concrete_sku_rate) : "—"}
            </div>
            <div className="parser-kpi-foot">
              命中 {q?.concrete_sku_count ?? 0} 条具体注册机型
            </div>
          </div>

          <div className="parser-kpi-card">
            <div className="parser-kpi-label">仅识别商家 / 未识别</div>
            <div className="parser-kpi-value mono" style={{ color: "var(--accent-amber)" }}>
              {formatPct(q?.general_rate)}{" "}
              <span className="parser-kpi-sub">/ {formatPct(q?.unknown_sku_rate)}</span>
            </div>
            <div className="parser-kpi-foot">
              通用 {q?.general_count ?? 0} · 未识别 {q?.unknown_sku_count ?? 0}
            </div>
          </div>

          <div className="parser-kpi-card">
            <div className="parser-kpi-label">缺价率 / 低置信率</div>
            <div className="parser-kpi-value mono" style={{ color: "var(--status-danger-text)" }}>
              {formatPct(q?.missing_price_rate)}{" "}
              <span className="parser-kpi-sub">/ {formatPct(q?.low_confidence_rate)}</span>
            </div>
            <div className="parser-kpi-foot">
              缺价 {q?.missing_price_count ?? 0} · 置信度&lt;0.78 共 {q?.low_confidence_count ?? 0}
            </div>
          </div>
        </div>

        {/* 规则 vs LLM 对比条 + 定向重解析快捷入口 */}
        <div className="parser-source-bar">
          <div className="parser-source-metrics mono">
            <span className="badge badge-info">
              规则解析：{src?.rules.count ?? 0} 条 ({formatPct(src?.rules.rate)}) · 均分{" "}
              {(src?.rules.avg_confidence ?? 0).toFixed(2)}
            </span>
            <span className="badge badge-low">
              AI 辅助：{src?.llm.count ?? 0} 条 ({formatPct(src?.llm.rate)}) · 均分{" "}
              {(src?.llm.avg_confidence ?? 0).toFixed(2)}
            </span>
          </div>

          {!manualOnly && <div className="parser-quick-reparse">
            <select
              className="select-input parser-quick-vendor-select"
              value={quickVendor}
              onChange={(e) => setQuickVendor(e.target.value)}
              aria-label="定向重解析限定商家"
            >
              <option value="">全部商家</option>
              {vendors.map((v) => (
                <option key={v.vendor_id} value={v.name}>
                  {v.name}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="btn btn-sm"
              disabled={reparseBusy || reparsePending}
              onClick={() =>
                void handleQuickReparse(scope, false, 0)
              }
            >
              <RotateCcw size={12} className={reparseBusy ? "spin" : ""} />
              定向重解析（{issue === "all" ? "未识别机型" : ISSUE_OPTIONS.find((x) => x.value === issue)?.label}·规则）
            </button>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={reparseBusy || reparsePending}
              onClick={() =>
                void handleQuickReparse(scope, true, 50)
              }
            >
              <Sparkles size={12} />
              AI 定向补全（限 50 条）
            </button>
          </div>}
        </div>
        </>}

        {(reparsePending || reparsePendingNotice) && (
          <div className="test-result-box warn" style={{ marginTop: 10 }}>
            <AlertTriangle size={15} style={{ flexShrink: 0, marginTop: 1 }} />
            <div className="test-result-body">
              <div className="test-result-msg">
                {reparsePendingNotice || "重解析任务仍在后台执行中，请点击刷新状态查看进度。"}
              </div>
              <div className="tag-row" style={{ marginTop: 6 }}>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={reparseChecking}
                  onClick={() => void onCheckReparseStatus()}
                >
                  <RefreshCw size={12} className={reparseChecking ? "spin" : ""} />
                  {reparseChecking ? "查询中..." : "刷新重解析状态"}
                </button>
              </div>
            </div>
          </div>
        )}

        {lastReparse && (
          <div className="test-result-box ok" style={{ marginTop: 10 }}>
            <CheckCircle2 size={15} />
            <div className="test-result-body mono">
              最近重解析（scope={lastReparse.scope || "all"}）：扫描 {lastReparse.total} 帖 · 应用{" "}
              {lastReparse.applied} 帖 · 交易 {lastReparse.parsed_trades} 条 · 清理{" "}
              {lastReparse.removed_trades} 条
            </div>
          </div>
        )}
      </section>

      {/* 2. 高频未收录候选词 Top 20 */}
      <section className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Tag size={15} color="var(--accent-amber)" />
            高频未收录候选词 Top 20
            <span className="badge badge-neutral mono">
              {report?.top_unmatched_terms.length ?? 0} 词
            </span>
          </div>
          <span className="admin-field-hint">
            从未匹配到具体机型的帖子中提取，点击可测试解析
          </span>
        </div>

        {!report || report.top_unmatched_terms.length === 0 ? (
          <div className="admin-empty-mini">
            {loading ? "正在统计…" : loadError ? "词条暂不可用" : "暂未发现高频未收录词条。"}
          </div>
        ) : (
          <div className="unmatched-term-wall">
            {report.top_unmatched_terms.map((item) => (
              <button
                key={item.term}
                type="button"
                className="unmatched-term-chip"
                title={
                  item.sample_titles.length > 0
                    ? `示例：${item.sample_titles.join(" / ")}`
                    : item.term
                }
                onClick={() => {
                  const sampleTitle = item.sample_titles[0] || `【出】${item.term} 溢价50出`;
                  setSbTitle(sampleTitle);
                  setSbDesc("");
                  setSbResult(null);
                  sandboxRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
                }}
              >
                <span className="mono">{item.term}</span>
                <span className="unmatched-term-count mono">{item.count}</span>
              </button>
            ))}
          </div>
        )}
      </section>

      <section ref={review} className="panel quality-review">
        <div className="panel-header">
          <div className="panel-title">
            异常排查
            <span className="badge badge-neutral mono">{report?.sample_total ?? 0} 条</span>
          </div>
          <div className="segmented quality-scopes" role="group" aria-label="异常类型">
            {ISSUE_OPTIONS.map((opt) => (
              <button
                key={opt.value}
                type="button"
                aria-pressed={issue === opt.value}
                className={issue === opt.value ? "active" : ""}
                onClick={() => selectIssue(opt.value)}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>

        {issue === "duplicate" && <p>同名帖子可能是重新挂单，请核对作者和原帖，不会自动删除。</p>}
        {report && report.sample_total > pageSize && <div className="tag-row">
          <button className="btn btn-sm" disabled={loading || !offset} onClick={() => setOffset(offset - pageSize)}>上一页</button>
          {offset / pageSize + 1} / {Math.ceil(report.sample_total / pageSize)}
          <button className="btn btn-sm" disabled={loading || offset + pageSize >= report.sample_total} onClick={() => setOffset(offset + pageSize)}>下一页</button>
        </div>}
        {loadError ? <button className="btn" onClick={requestQualityReload}>加载失败，重试</button> : loading ? (
          <div className="empty-state">加载待审样本中...</div>
        ) : !report || report.samples.length === 0 ? (
          <div className="empty-state">当前筛选下暂无异常</div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>方向 / 状态</th>
                  <th>标题</th>
                  <th>商家 / 机型</th>
                  <th>价格</th>
                  <th>置信度 / 来源</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {report.samples.map((s) => {
                  const safeHref = safeHttpUrl(s.link);
                  return (
                    <tr key={s.post_id}>
                      <td className="mono" style={{ whiteSpace: "nowrap", fontSize: 12 }}>
                        {formatShortDate(s.pub_date)}
                      </td>
                      <td>
                        <div className="tag-row" style={{ flexWrap: "nowrap" }}>
                          <span
                            className={`badge ${
                              s.direction === "sell"
                                ? "badge-sell"
                                : s.direction === "buy"
                                  ? "badge-buy"
                                  : "badge-neutral"
                            }`}
                          >
                            {s.direction === "sell"
                              ? "出"
                              : s.direction === "buy"
                                ? "收"
                                : "未知"}
                          </span>
                          {s.trade_status === "closed" && (
                            <span className="badge badge-closed">
                              {s.direction === "buy" ? "已收" : s.direction === "sell" ? "已出" : "已完结"}
                            </span>
                          )}
                        </div>
                      </td>
                      <td style={{ maxWidth: 320 }}>
                        <div>
                          {safeHref ? (
                            <a
                              href={safeHref}
                              target="_blank"
                              rel="noreferrer noopener"
                              style={{ color: "var(--text-primary)" }}
                            >
                              {s.title}{" "}
                              <ExternalLink
                                size={11}
                                style={{ verticalAlign: "middle", opacity: 0.7 }}
                              />
                            </a>
                          ) : (
                            <span>{s.title}</span>
                          )}
                        </div>
                        <div className="tag-row">
                          {s.creator}
                          {s.issues.map(key => <span key={key} className="badge badge-medium">
                            {ISSUE_OPTIONS.find(i => i.value === key)?.label}
                          </span>)}
                          {s.manual_override && <span className="badge badge-info">已校准</span>}
                        </div>
                        {s.description_snippet && (
                          <div className="parser-sample-snippet">{s.description_snippet}</div>
                        )}
                      </td>
                      <td className="mono" style={{ fontSize: 12 }}>
                        <div>{s.vendor}</div>
                        <div style={{ color: "var(--text-muted)" }}>{s.sku_label || "未识别"}</div>
                      </td>
                      <td className="mono" style={{ fontSize: 12, whiteSpace: "nowrap" }}>
                        <div>溢价 {formatCny(s.net_premium_cny, true)}</div>
                        <div style={{ color: "var(--text-muted)" }}>
                          总价 {formatCny(s.ask_price_cny)}
                        </div>
                      </td>
                      <td className="mono" style={{ fontSize: 12, whiteSpace: "nowrap" }}>
                        <span
                          className={`badge ${
                            s.confidence < 0.78 ? "badge-medium" : "badge-low"
                          }`}
                        >
                          {s.confidence.toFixed(2)}
                        </span>{" "}
                        <span className="badge badge-neutral">{s.parse_source === "llm" ? "AI" : "规则"}</span>
                      </td>
                      <td>
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => handleBringSampleToSandbox(s)}
                        >
                          <FlaskConical size={12} />
                          测试解析
                        </button>
                        <button className="btn btn-sm btn-primary" onClick={() => setEditing(s)}>校准</button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {editing && active && <TradeRecordEditModal record={editing} currentSkuKey={editing.sku_key}
        currentSkuLabel={editing.sku_label || editing.sku_key} currentVendor={editing.vendor}
        onClose={() => setEditing(null)} onSaved={() => finishEdit("校准已保存")}
        onReset={() => finishEdit("已恢复自动解析")} />}
      {/* 4. 规则在线测试沙箱 */}
      <section className="panel" ref={sandboxRef}>
        <div className="panel-header">
          <div className="panel-title">
            <FlaskConical size={16} color="var(--accent-violet)" />
            规则在线测试沙箱（不写帖子库 · 不发通知）
          </div>
        </div>

        <form className="admin-form" onSubmit={handleTestSandbox}>
          <div className="admin-field">
            <label htmlFor="sb-title">帖子标题（必填）</label>
            <input
              id="sb-title"
              type="text"
              className="text-input"
              placeholder="例如：【已出】DMIT LAX.EB.WEE 年付39.9刀 剩余价值+120出 带原油"
              value={sbTitle}
              onChange={(e) => setSbTitle(e.target.value)}
            />
          </div>

          <div className="admin-field">
            <label htmlFor="sb-desc">帖子正文（可选，支持 HTML 或纯文本）</label>
            <textarea
              id="sb-desc"
              className="text-input admin-textarea"
              rows={3}
              placeholder="输入正文内容用于测试续费/到期日/残值与完结守卫..."
              value={sbDesc}
              onChange={(e) => {
                setSbDesc(e.target.value);
                if (sbFromSnippet) setSbFromSnippet(false);
              }}
            />
            {sbFromSnippet && (
              <div className="admin-field-hint">
                提示：当前正文为异常样本列表自动带入的前 180 字截断摘要，如需完整上下文排查请点击原帖链接粘贴全文。
              </div>
            )}
          </div>

          <div className="admin-form-grid-3">
            <div className="admin-field">
              <label htmlFor="sb-category">板块（category）</label>
              <input
                id="sb-category"
                type="text"
                className="text-input mono"
                value={sbCategory}
                onChange={(e) => setSbCategory(e.target.value)}
                placeholder="trade"
              />
            </div>
            <div className="admin-field">
              <label htmlFor="sb-pubdate">参考发布时间（可选 ISO）</label>
              <input
                id="sb-pubdate"
                type="text"
                className="text-input mono"
                value={sbPubDate}
                onChange={(e) => setSbPubDate(e.target.value)}
                placeholder="留空默认当前时间，如 2026-12-05T10:00:00Z"
              />
            </div>
            <div className="admin-field" style={{ justifyContent: "flex-end" }}>
              <label className="admin-checkbox-line" style={{ marginTop: 18 }}>
                <input
                  type="checkbox"
                  checked={sbAllowLlm}
                  onChange={(e) => setSbAllowLlm(e.target.checked)}
                />
                <span>允许试跑 AI 提纯（消耗当日配额并计入统计）</span>
              </label>
            </div>
          </div>

          {sbAllowLlm && (
            <div className="admin-inline-warn">
              注意：启用 AI 试跑会消耗当日 AI 调用配额并写入用量统计，但不写入帖子库或触发推送。
            </div>
          )}

          <div className="admin-actions-row">
            <button
              type="button"
              className="btn"
              onClick={() => {
                sbSeqRef.current += 1;
                setSbTesting(false);
                setSbTitle("");
                setSbDesc("");
                setSbFromSnippet(false);
                setSbPubDate("");
                setSbResult(null);
              }}
            >
              清空
            </button>
            <button type="submit" className="btn btn-primary" disabled={sbTesting}>
              <Play size={13} />
              {sbTesting ? "解析中..." : "试跑解析"}
            </button>
          </div>
        </form>

        {sbResult && (
          <div className="sandbox-result-box">
            <div className="sandbox-result-head">
              <div className="tag-row">
                <span
                  className={`badge ${sbResult.is_trade_post ? "badge-low" : "badge-neutral"}`}
                >
                  {sbResult.is_trade_post ? "判定为交易帖" : "非交易帖（忽略）"}
                </span>
                <span className="badge badge-neutral mono">
                  耗时 {sbResult.trace.latency_ms} ms
                </span>
                {sbResult.trace.needs_llm && (
                  <span className="badge badge-info">
                    满足 AI 提纯条件：{sbResult.trace.needs_llm_reasons.join(", ")}
                  </span>
                )}
                {sbResult.trace.llm_called && (
                  <span className="badge badge-low">
                    已调用 AI ({sbResult.trace.llm_status})
                  </span>
                )}
              </div>
            </div>

            {sbResult.result && (
              <div className="sandbox-summary-grid mono">
                <div>
                  <span className="sandbox-kv-label">资产类型</span>
                  <span>{String(sbResult.result.asset_type ?? "—")}</span>
                </div>
                <div>
                  <span className="sandbox-kv-label">方向 / 状态</span>
                  <span>
                    {String(sbResult.result.direction ?? "—")} /{" "}
                    {String(sbResult.result.trade_status ?? "active")}
                  </span>
                </div>
                <div>
                  <span className="sandbox-kv-label">厂家 / SKU</span>
                  <span>
                    {String(sbResult.result.vendor ?? "—")} ·{" "}
                    {String(sbResult.result.sku_key ?? "—")}
                  </span>
                </div>
                <div>
                  <span className="sandbox-kv-label">价格模式</span>
                  <span>{priceModeLabel(String(sbResult.result.price_mode ?? ""))}</span>
                </div>
                <div>
                  <span className="sandbox-kv-label">净溢价 / 总价</span>
                  <span>
                    {formatCny(sbResult.result.net_premium_cny as number | null, true)} /{" "}
                    {formatCny(sbResult.result.ask_price_cny as number | null)}
                  </span>
                </div>
                <div>
                  <span className="sandbox-kv-label">残值 / 到期日</span>
                  <span>
                    {formatCny(sbResult.result.residual_value_cny as number | null)} ·{" "}
                    {String(sbResult.result.expire_date ?? "—")}
                  </span>
                </div>
                <div>
                  <span className="sandbox-kv-label">置信度 / 来源</span>
                  <span>
                    {String(sbResult.result.confidence ?? "—")} ·{" "}
                    {String(sbResult.result.parse_source ?? "rules")}
                  </span>
                </div>
                <div>
                  <span className="sandbox-kv-label">过户方式</span>
                  <span>{String(sbResult.result.transfer_type || "—")}</span>
                </div>
              </div>
            )}

            <div className="sandbox-trace-grid">
              <div className="sandbox-trace-item">
                <div className="sandbox-trace-title">1. 交易帖与资产判定</div>
                <div className="mono sandbox-trace-body">
                  <div>is_trade_post: {sbResult.trace.is_trade_post.reason}</div>
                  <div>
                    asset_type: {sbResult.trace.asset_type.value} (
                    {sbResult.trace.asset_type.reason})
                  </div>
                </div>
              </div>

              <div className="sandbox-trace-item">
                <div className="sandbox-trace-title">2. 商家与 SKU 命中详情</div>
                <div className="mono sandbox-trace-body">
                  <div>
                    vendor: {sbResult.trace.vendor.matched}
                    {sbResult.trace.vendor.alias
                      ? ` · 别名 "${sbResult.trace.vendor.alias}" (${sbResult.trace.vendor.location})`
                      : sbResult.trace.vendor.location
                        ? ` (${sbResult.trace.vendor.location})`
                        : ""}
                  </div>
                  <div>
                    sku: {sbResult.trace.sku.sku_key} · type={sbResult.trace.sku.match_type}
                    {sbResult.trace.sku.matched_pattern
                      ? ` · pattern=/${sbResult.trace.sku.matched_pattern}/`
                      : ""}
                  </div>
                  {sbResult.trace.sku.excluded_skus.length > 0 && (
                    <div style={{ color: "var(--accent-amber)" }}>
                      negative_patterns 排除：
                      {sbResult.trace.sku.excluded_skus
                        .map((ex) => `${ex.sku_key}(/${ex.negative_pattern}/)`)
                        .join("；")}
                    </div>
                  )}
                </div>
              </div>

              <div className="sandbox-trace-item">
                <div className="sandbox-trace-title">3. 方向与生命周期守卫</div>
                <div className="mono sandbox-trace-body">
                  <div>
                    direction: {sbResult.trace.direction.value} ({sbResult.trace.direction.reason})
                  </div>
                  <div>
                    trade_status: {sbResult.trace.trade_status.value} (
                    {sbResult.trace.trade_status.reason})
                  </div>
                </div>
              </div>

              <div className="sandbox-trace-item">
                <div className="sandbox-trace-title">4. 价格与 LLM 触发中间量</div>
                <div className="mono sandbox-trace-body">
                  {sbResult.trace.pricing ? (
                    <>
                      <div>
                        rule: {sbResult.trace.pricing.matched_rule} · renew:{" "}
                        {sbResult.trace.pricing.renew_price ?? "—"}{" "}
                        {sbResult.trace.pricing.renew_currency || ""}{" "}
                        {sbResult.trace.pricing.billing_cycle || ""}
                        {sbResult.trace.pricing.used_default_renew ? " (SKU 默认续费)" : ""}
                      </div>
                      <div>
                        residual: {formatCny(sbResult.trace.pricing.residual_value_cny)} · ask:{" "}
                        {formatCny(sbResult.trace.pricing.ask_price_cny)} · premium:{" "}
                        {formatCny(sbResult.trace.pricing.net_premium_cny, true)}
                      </div>
                    </>
                  ) : (
                    <div>pricing: 未计算</div>
                  )}
                  <div>
                    llm: needs={String(sbResult.trace.needs_llm)}, called=
                    {String(sbResult.trace.llm_called)}, status=
                    {sbResult.trace.llm_status || "—"}
                  </div>
                </div>
              </div>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}

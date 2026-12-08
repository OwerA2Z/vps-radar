import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertCircle,
  Edit3,
  ExternalLink,
  RefreshCw,
  RotateCcw,
  Search,
  ShieldCheck,
  X,
} from "lucide-react";
import { api, formatCny, formatDateTime, isAbortError, priceModeLabel } from "../api";
import type {
  AdminTradeRecordDetail,
  AdminTradeRecordResetResponse,
  DataMode,
  ManualRecordCategoryFilter,
} from "../types";
import { safeHttpUrl } from "../utils/sanitize";
import { MANUAL_FIELD_LABELS } from "../utils/tradeRecordEdit";

const PAGE_SIZE = 50;
const SEARCH_DEBOUNCE_MS = 300;

export function classifyManualRecord(
  item: AdminTradeRecordDetail
): Exclude<ManualRecordCategoryFilter, "all"> {
  if (item.asset_type === "non_vps" || item.sku_key === "non_vps") {
    return "non_vps";
  }
  if (item.sku_key === "unknown") {
    return "unknown";
  }
  return "vps";
}

export interface ManualTradeRecordsListProps {
  items: AdminTradeRecordDetail[];
  total?: number;
  hasMore?: boolean;
  loadingMore?: boolean;
  busyPostId?: string | null;
  confirmResetPostId?: string | null;
  onEditItem: (item: AdminTradeRecordDetail) => void;
  onRequestReset: (postId: string | null) => void;
  onConfirmReset: (item: AdminTradeRecordDetail) => void;
  onLoadMore?: () => void;
}

export function ManualTradeRecordsList({
  items,
  total,
  hasMore = false,
  loadingMore = false,
  busyPostId = null,
  confirmResetPostId = null,
  onEditItem,
  onRequestReset,
  onConfirmReset,
  onLoadMore,
}: ManualTradeRecordsListProps) {
  if (items.length === 0) {
    return <div className="empty-state">当前筛选下暂无已人工校准的交易记录</div>;
  }

  const effectiveTotal = total !== undefined ? total : items.length;

  return (
    <div className="manual-records-list">
      {items.map((item) => {
        const category = classifyManualRecord(item);
        const safeHref = safeHttpUrl(item.link);
        const isBusy = busyPostId === item.post_id;
        const isConfirming = confirmResetPostId === item.post_id;
        const lockedLabels = (item.manual_fields || []).map((f) => MANUAL_FIELD_LABELS[f] || f);

        return (
          <div key={item.post_id} className="manual-record-card">
            <div className="manual-record-card-top">
              <div className="manual-record-badges">
                {category === "non_vps" ? (
                  <span className="badge badge-danger">非 VPS（已剔除）</span>
                ) : category === "unknown" ? (
                  <span className="badge badge-neutral">未归类（已解除关联）</span>
                ) : (
                  <span className="badge badge-info">
                    {item.vendor} · {item.sku_label}
                  </span>
                )}
                <span
                  className={`badge ${
                    item.direction === "sell"
                      ? "badge-sell"
                      : item.direction === "buy"
                        ? "badge-buy"
                        : "badge-neutral"
                  }`}
                >
                  {item.direction === "sell"
                    ? "出 Ask"
                    : item.direction === "buy"
                      ? "收 Bid"
                      : "未知"}
                </span>
                {item.trade_status === "closed" && (
                  <span className="badge badge-closed">已完结</span>
                )}
                <span className="badge badge-neutral">{priceModeLabel(item.price_mode)}</span>
              </div>

              <div className="manual-record-prices mono">
                <span style={{ color: "var(--accent-cyan)", fontWeight: 600 }}>
                  溢价 {formatCny(item.net_premium_cny, true)}
                </span>
                <span>总价 {formatCny(item.ask_price_cny)}</span>
              </div>
            </div>

            <div className="manual-record-title">
              {safeHref ? (
                <a href={safeHref} target="_blank" rel="noreferrer noopener">
                  {item.title || `#${item.post_id}`}{" "}
                  <ExternalLink size={11} style={{ verticalAlign: "middle", opacity: 0.7 }} />
                </a>
              ) : (
                <span>{item.title || `#${item.post_id}`}</span>
              )}
            </div>

            <div className="manual-record-meta mono">
              <span>#{item.post_id}</span>
              <span>作者：{item.creator}</span>
              <span>发布：{formatDateTime(item.pub_date)}</span>
              <span>
                校准：{item.manual_edited_by || "admin"}
                {item.manual_edited_at ? ` @ ${formatDateTime(item.manual_edited_at)}` : ""}
              </span>
              {lockedLabels.length > 0 && <span>锁定：{lockedLabels.join("、")}</span>}
            </div>

            {item.manual_note && (
              <div className="manual-record-note">备注：{item.manual_note}</div>
            )}

            <div className="manual-record-actions">
              <button
                type="button"
                className="btn btn-sm"
                disabled={Boolean(busyPostId)}
                onClick={() => onEditItem(item)}
              >
                <Edit3 size={12} />
                修正
              </button>

              {!isConfirming ? (
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  disabled={Boolean(busyPostId)}
                  onClick={() => onRequestReset(item.post_id)}
                >
                  <RotateCcw size={12} />
                  恢复自动解析
                </button>
              ) : (
                <div className="trade-edit-confirm-reset">
                  <span style={{ fontSize: 12, color: "var(--status-warn-text)" }}>
                    确认恢复自动解析？
                  </span>
                  <button
                    type="button"
                    className="btn btn-sm btn-danger"
                    disabled={isBusy}
                    onClick={() => onConfirmReset(item)}
                  >
                    {isBusy ? "恢复中..." : "确认恢复"}
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    disabled={isBusy}
                    onClick={() => onRequestReset(null)}
                  >
                    取消
                  </button>
                </div>
              )}
            </div>
          </div>
        );
      })}

      {hasMore && onLoadMore && (
        <div style={{ display: "flex", justifyContent: "center", paddingTop: 4 }}>
          <button
            type="button"
            className="btn btn-sm"
            disabled={loadingMore || Boolean(busyPostId)}
            onClick={onLoadMore}
          >
            {loadingMore
              ? "正在加载更多..."
              : `加载更多（当前显示 ${items.length} / 共 ${effectiveTotal} 条）`}
          </button>
        </div>
      )}
    </div>
  );
}

interface ManualTradeRecordsModalProps {
  mode: DataMode;
  refreshTick: number;
  suspendEscape?: boolean;
  onClose: () => void;
  onEditItem: (item: AdminTradeRecordDetail) => void;
  onRecordReset: (res: AdminTradeRecordResetResponse, item: AdminTradeRecordDetail) => void;
}

export function ManualTradeRecordsModal({
  mode,
  refreshTick,
  suspendEscape = false,
  onClose,
  onEditItem,
  onRecordReset,
}: ManualTradeRecordsModalProps) {
  const [items, setItems] = useState<AdminTradeRecordDetail[]>([]);
  const [total, setTotal] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [categoryFilter, setCategoryFilter] = useState<ManualRecordCategoryFilter>("all");
  const [queryInput, setQueryInput] = useState("");
  const [committedQuery, setCommittedQuery] = useState("");
  const [reloadSeq, setReloadSeq] = useState(0);
  const [confirmResetPostId, setConfirmResetPostId] = useState<string | null>(null);
  const [busyPostId, setBusyPostId] = useState<string | null>(null);

  const requestSeqRef = useRef(0);
  const loadMoreAbortRef = useRef<AbortController | null>(null);

  // 搜索输入防抖同步到服务端查询关键字
  useEffect(() => {
    const trimmed = queryInput.trim();
    if (trimmed === committedQuery) return;
    const timer = window.setTimeout(() => {
      setCommittedQuery(trimmed);
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [queryInput, committedQuery]);

  // 服务端首页加载（分类 / 搜索词 / mode / 外部刷新变更时重新拉取）
  useEffect(() => {
    loadMoreAbortRef.current?.abort();
    loadMoreAbortRef.current = null;
    setLoadingMore(false);

    const controller = new AbortController();
    const reqId = ++requestSeqRef.current;
    setLoading(true);
    setErrorMsg(null);
    setConfirmResetPostId(null);

    api
      .getAdminManualTradeRecords({
        mode,
        limit: PAGE_SIZE,
        offset: 0,
        category: categoryFilter,
        q: committedQuery,
        signal: controller.signal,
      })
      .then((res) => {
        if (controller.signal.aborted || reqId !== requestSeqRef.current) return;
        setItems(res.items || []);
        setTotal(res.total ?? (res.items || []).length);
        setHasMore(Boolean(res.has_more));
      })
      .catch((err) => {
        if (isAbortError(err) || reqId !== requestSeqRef.current) return;
        setErrorMsg(err instanceof Error ? err.message : "加载已校准记录失败");
      })
      .finally(() => {
        if (!controller.signal.aborted && reqId === requestSeqRef.current) {
          setLoading(false);
        }
      });

    return () => {
      controller.abort();
    };
  }, [mode, categoryFilter, committedQuery, refreshTick, reloadSeq]);

  // 组件卸载时中止残留分页请求
  useEffect(() => {
    return () => {
      loadMoreAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (suspendEscape) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busyPostId) {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [busyPostId, suspendEscape, onClose]);

  const handleLoadMore = useCallback(() => {
    if (loading || loadingMore || !hasMore || busyPostId) return;
    loadMoreAbortRef.current?.abort();
    const controller = new AbortController();
    loadMoreAbortRef.current = controller;
    const reqId = ++requestSeqRef.current;
    const nextOffset = items.length;
    setLoadingMore(true);
    setErrorMsg(null);

    api
      .getAdminManualTradeRecords({
        mode,
        limit: PAGE_SIZE,
        offset: nextOffset,
        category: categoryFilter,
        q: committedQuery,
        signal: controller.signal,
      })
      .then((res) => {
        if (controller.signal.aborted || reqId !== requestSeqRef.current) return;
        const nextItems = res.items || [];
        setItems((prev) => {
          const seen = new Set(prev.map((x) => x.post_id));
          const merged = [...prev];
          for (const it of nextItems) {
            if (!seen.has(it.post_id)) {
              seen.add(it.post_id);
              merged.push(it);
            }
          }
          return merged;
        });
        setTotal(res.total ?? nextOffset + nextItems.length);
        setHasMore(Boolean(res.has_more));
      })
      .catch((err) => {
        if (isAbortError(err) || reqId !== requestSeqRef.current) return;
        setErrorMsg(err instanceof Error ? err.message : "加载更多记录失败");
      })
      .finally(() => {
        if (!controller.signal.aborted && reqId === requestSeqRef.current) {
          setLoadingMore(false);
        }
      });
  }, [loading, loadingMore, hasMore, busyPostId, items.length, mode, categoryFilter, committedQuery]);

  const handleSearchSubmit = useCallback(() => {
    const trimmed = queryInput.trim();
    if (trimmed === committedQuery) {
      setReloadSeq((s) => s + 1);
    } else {
      setCommittedQuery(trimmed);
    }
  }, [queryInput, committedQuery]);

  const handleConfirmReset = useCallback(
    async (item: AdminTradeRecordDetail) => {
      if (busyPostId) return;
      setBusyPostId(item.post_id);
      setErrorMsg(null);
      try {
        const res = await api.resetAdminTradeRecord(item.post_id);
        setConfirmResetPostId(null);
        setItems((prev) => prev.filter((x) => x.post_id !== item.post_id));
        setTotal((prev) => Math.max(0, prev - 1));
        onRecordReset(res, item);
      } catch (err) {
        setErrorMsg(err instanceof Error ? err.message : "恢复自动解析失败");
      } finally {
        setBusyPostId(null);
      }
    },
    [busyPostId, onRecordReset]
  );

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="manual-records-modal-title"
      onClick={() => {
        if (!busyPostId) onClose();
      }}
    >
      <div className="modal-card modal-card-wide" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div className="modal-header-main">
            <h3 id="manual-records-modal-title" className="modal-title">
              <ShieldCheck size={16} color="var(--accent-violet)" />
              已人工校准记录
              <span className="badge badge-manual mono">{total} 条</span>
            </h3>
            <div className="modal-subtitle">
              支持服务端分类筛选、按 post_id/标题/备注全量检索与分页加载（含已解除关联「未归类」与已剔除「非 VPS」记录）
            </div>
          </div>
          <div className="tag-row">
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              disabled={loading || loadingMore || Boolean(busyPostId)}
              onClick={() => setReloadSeq((s) => s + 1)}
              title="刷新列表"
            >
              <RefreshCw size={13} className={loading ? "spin" : ""} />
              刷新
            </button>
            <button
              type="button"
              className="btn btn-sm btn-ghost modal-close-btn"
              onClick={onClose}
              disabled={Boolean(busyPostId)}
              aria-label="关闭弹窗"
            >
              <X size={16} />
            </button>
          </div>
        </div>

        <div className="modal-body">
          <div className="manual-records-toolbar">
            <div className="segmented" role="tablist" aria-label="已校准记录分类筛选">
              <button
                type="button"
                className={categoryFilter === "all" ? "active" : ""}
                onClick={() => setCategoryFilter("all")}
              >
                全部
              </button>
              <button
                type="button"
                className={categoryFilter === "vps" ? "active" : ""}
                onClick={() => setCategoryFilter("vps")}
              >
                VPS 机型
              </button>
              <button
                type="button"
                className={categoryFilter === "unknown" ? "active" : ""}
                onClick={() => setCategoryFilter("unknown")}
              >
                未归类
              </button>
              <button
                type="button"
                className={categoryFilter === "non_vps" ? "active" : ""}
                onClick={() => setCategoryFilter("non_vps")}
              >
                非 VPS
              </button>
            </div>

            <div className="tag-row" style={{ flex: 1, minWidth: 220, flexWrap: "nowrap" }}>
              <div className="admin-search-input-wrap" style={{ flex: 1 }}>
                <Search size={13} className="admin-search-icon" />
                <input
                  type="text"
                  className="text-input admin-search-input"
                  placeholder="搜 post_id / 标题 / 作者 / 机型 / 备注（回车立即查）..."
                  value={queryInput}
                  onChange={(e) => setQueryInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleSearchSubmit();
                    }
                  }}
                />
              </div>
              {queryInput && (
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() => {
                    setQueryInput("");
                    setCommittedQuery("");
                  }}
                >
                  清空
                </button>
              )}
            </div>
          </div>

          {errorMsg && (
            <div className="trade-edit-error-banner" role="alert">
              <AlertCircle size={14} />
              <span>{errorMsg}</span>
            </div>
          )}

          {loading ? (
            <div className="empty-state">正在加载已人工校准记录...</div>
          ) : (
            <ManualTradeRecordsList
              items={items}
              total={total}
              hasMore={hasMore}
              loadingMore={loadingMore}
              busyPostId={busyPostId}
              confirmResetPostId={confirmResetPostId}
              onEditItem={onEditItem}
              onRequestReset={setConfirmResetPostId}
              onConfirmReset={(item) => void handleConfirmReset(item)}
              onLoadMore={handleLoadMore}
            />
          )}
        </div>

        <div className="modal-footer">
          <div className="modal-footer-left" style={{ fontSize: 12, color: "var(--text-muted)" }}>
            当前显示 {items.length} / 共 {total} 条
            {hasMore ? "（可点击「加载更多」或输入关键字精确检索）" : ""}
          </div>
          <div className="modal-footer-right">
            <button type="button" className="btn" disabled={Boolean(busyPostId)} onClick={onClose}>
              关闭
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

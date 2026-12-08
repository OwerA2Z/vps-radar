import { useEffect, useMemo, useState } from "react";
import {
  AlertCircle,
  Calculator,
  ExternalLink,
  RotateCcw,
  Save,
  Search,
  ShieldCheck,
  X,
} from "lucide-react";
import { api, formatDateTime, isAbortError } from "../api";
import type {
  AdminTradeRecordResetResponse,
  AdminTradeRecordUpdateResponse,
  AdminVendorConfig,
  TradeRecordAssociationAction,
  TradeRecordDirection,
  TradeRecordItem,
  TradeRecordPriceMode,
  TradeStatus,
} from "../types";
import { safeHttpUrl } from "../utils/sanitize";
import {
  buildRebindSkuOptions,
  buildTradeRecordUpdatePayload,
  computeAskFromResidualAndPremium,
  computeNetPremiumFromAskAndResidual,
  createInitialTradeRecordForm,
  MANUAL_FIELD_LABELS,
  type TradeRecordEditFormState,
} from "../utils/tradeRecordEdit";

interface TradeRecordEditModalProps {
  record: TradeRecordItem;
  currentSkuKey: string;
  currentSkuLabel: string;
  currentVendor: string;
  onClose: () => void;
  onSaved: (res: AdminTradeRecordUpdateResponse, movedAway: boolean) => void;
  onReset: (res: AdminTradeRecordResetResponse, movedAway: boolean) => void;
}

const ASSOCIATION_OPTIONS: { value: TradeRecordAssociationAction; label: string }[] = [
  { value: "keep", label: "保持当前机型" },
  { value: "rebind", label: "改绑到其他机型" },
  { value: "unlink", label: "解除关联（未归类）" },
  { value: "mark_non_vps", label: "标记非 VPS（剔除）" },
];

export function TradeRecordEditModal({
  record,
  currentSkuKey,
  currentSkuLabel,
  currentVendor,
  onClose,
  onSaved,
  onReset,
}: TradeRecordEditModalProps) {
  const [form, setForm] = useState<TradeRecordEditFormState>(() =>
    createInitialTradeRecordForm(record)
  );
  const [vendors, setVendors] = useState<AdminVendorConfig[]>([]);
  const [loadingVendors, setLoadingVendors] = useState(false);
  const [vendorsError, setVendorsError] = useState<string | null>(null);
  const [vendorReloadTick, setVendorReloadTick] = useState(0);
  const [selectedVendorId, setSelectedVendorId] = useState<string>("ALL");
  const [skuQuery, setSkuQuery] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [confirmReset, setConfirmReset] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const busy = submitting || resetting;

  // 切换记录时重置表单状态
  useEffect(() => {
    setForm(createInitialTradeRecordForm(record));
    setSelectedVendorId("ALL");
    setSkuQuery("");
    setConfirmReset(false);
    setErrorMsg(null);
  }, [record]);

  // Esc 关闭（提交/恢复进行中禁止误关）
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busy) {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [busy, onClose]);

  // 加载完整启用厂家词典（用于改绑选择，包含各厂家 :general 通用项）
  useEffect(() => {
    const controller = new AbortController();
    setLoadingVendors(true);
    setVendorsError(null);
    api
      .getAdminVendors(controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return;
        setVendors(res.vendors || []);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        setVendorsError(err instanceof Error ? err.message : "加载厂家与机型词典失败");
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoadingVendors(false);
        }
      });
    return () => {
      controller.abort();
    };
  }, [vendorReloadTick]);

  const enabledVendors = useMemo(
    () =>
      [...vendors]
        .filter((v) => v.enabled)
        .sort((a, b) => (a.priority !== b.priority ? a.priority - b.priority : a.name.localeCompare(b.name))),
    [vendors]
  );

  const allRebindOptions = useMemo(() => buildRebindSkuOptions(vendors), [vendors]);

  const filteredRebindOptions = useMemo(() => {
    const q = skuQuery.trim().toLowerCase();
    return allRebindOptions.filter((opt) => {
      if (selectedVendorId !== "ALL" && opt.vendorId !== selectedVendorId) {
        return false;
      }
      if (!q) return true;
      return (
        opt.label.toLowerCase().includes(q) ||
        opt.skuKey.toLowerCase().includes(q) ||
        opt.vendorName.toLowerCase().includes(q) ||
        opt.vendorDisplayName.toLowerCase().includes(q) ||
        opt.region.toLowerCase().includes(q)
      );
    });
  }, [allRebindOptions, selectedVendorId, skuQuery]);

  const computedPremium = useMemo(
    () => computeNetPremiumFromAskAndResidual(form.askPriceInput, form.residualValueInput),
    [form.askPriceInput, form.residualValueInput]
  );

  const computedAsk = useMemo(
    () => computeAskFromResidualAndPremium(form.residualValueInput, form.netPremiumInput),
    [form.residualValueInput, form.netPremiumInput]
  );

  const safeHref = safeHttpUrl(record.link);

  const handleSave = async () => {
    if (busy) return;
    setErrorMsg(null);
    const { payload, error } = buildTradeRecordUpdatePayload(record, currentSkuKey, form);
    if (error || !payload) {
      setErrorMsg(error || "未检测到任何修改内容");
      return;
    }

    setSubmitting(true);
    try {
      const res = await api.updateAdminTradeRecord(record.post_id, payload);
      const movedAway =
        res.record.asset_type !== "vps" || res.record.sku_key !== currentSkuKey;
      onSaved(res, movedAway);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "保存修正失败");
    } finally {
      setSubmitting(false);
    }
  };

  const handleConfirmReset = async () => {
    if (busy) return;
    setErrorMsg(null);
    setResetting(true);
    try {
      const res = await api.resetAdminTradeRecord(record.post_id);
      const movedAway =
        res.deleted ||
        !res.record ||
        res.record.asset_type !== "vps" ||
        res.record.sku_key !== currentSkuKey;
      onReset(res, movedAway);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "恢复自动解析失败");
    } finally {
      setResetting(false);
    }
  };

  const lockedFieldLabels = (record.manual_fields || []).map(
    (f) => MANUAL_FIELD_LABELS[f] || f
  );

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="trade-edit-modal-title"
      onClick={() => {
        if (!busy) onClose();
      }}
    >
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div className="modal-header-main">
            <h3 id="trade-edit-modal-title" className="modal-title">
              修正交易记录
              {record.manual_override && (
                <span className="badge badge-manual">
                  <ShieldCheck size={11} />
                  已人工校准
                </span>
              )}
            </h3>
            <div className="modal-subtitle mono">
              #{record.post_id} · {currentVendor} · {currentSkuLabel}
            </div>
          </div>
          <button
            type="button"
            className="btn btn-sm btn-ghost modal-close-btn"
            onClick={onClose}
            disabled={busy}
            aria-label="关闭弹窗"
          >
            <X size={16} />
          </button>
        </div>

        <div className="modal-body">
          {/* 原帖摘要 */}
          <div className="trade-edit-source-box">
            <div className="trade-edit-source-title">
              {safeHref ? (
                <a href={safeHref} target="_blank" rel="noreferrer noopener">
                  {record.title}{" "}
                  <ExternalLink size={12} style={{ verticalAlign: "middle", opacity: 0.75 }} />
                </a>
              ) : (
                <span>{record.title}</span>
              )}
            </div>
            <div className="trade-edit-source-meta mono">
              <span>作者：{record.creator}</span>
              <span>发布：{formatDateTime(record.pub_date)}</span>
              <span>来源：{record.parse_source}</span>
              {record.manual_override && (
                <span>
                  上次校准：{record.manual_edited_by || "admin"}
                  {record.manual_edited_at ? ` @ ${formatDateTime(record.manual_edited_at)}` : ""}
                  {lockedFieldLabels.length > 0 ? `（锁定：${lockedFieldLabels.join("、")}）` : ""}
                </span>
              )}
            </div>
          </div>

          {/* 区块 1：归属与关联修正 */}
          <div className="trade-edit-section">
            <div className="trade-edit-section-title">1. 归属与关联修正</div>
            <div className="trade-edit-action-grid" role="radiogroup" aria-label="归属处理方式">
              {ASSOCIATION_OPTIONS.map((opt) => {
                const active = form.associationAction === opt.value;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    className={`trade-edit-action-btn ${active ? "active" : ""}`}
                    disabled={busy}
                    onClick={() => {
                      setForm((prev) => ({ ...prev, associationAction: opt.value }));
                      setErrorMsg(null);
                    }}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>

            {form.associationAction === "rebind" && (
              <div className="trade-edit-rebind-box">
                <div className="trade-edit-rebind-filters">
                  <select
                    className="select-input"
                    value={selectedVendorId}
                    disabled={busy || loadingVendors}
                    onChange={(e) => setSelectedVendorId(e.target.value)}
                    aria-label="筛选目标厂家"
                  >
                    <option value="ALL">全部启用厂家（{enabledVendors.length}）</option>
                    {enabledVendors.map((v) => (
                      <option key={v.vendor_id} value={v.vendor_id}>
                        {v.name}
                        {v.display_name && v.display_name !== v.name ? ` (${v.display_name})` : ""}
                      </option>
                    ))}
                  </select>
                  <div className="admin-search-input-wrap" style={{ flex: 1 }}>
                    <Search size={13} className="admin-search-icon" />
                    <input
                      type="text"
                      className="text-input admin-search-input"
                      placeholder="搜索目标机型名称 / sku_key / 地区..."
                      value={skuQuery}
                      disabled={busy}
                      onChange={(e) => setSkuQuery(e.target.value)}
                    />
                  </div>
                </div>

                {loadingVendors ? (
                  <div className="trade-edit-hint">正在加载启用厂家与机型词典...</div>
                ) : vendorsError ? (
                  <div className="trade-edit-inline-error">
                    <span>{vendorsError}</span>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => setVendorReloadTick((k) => k + 1)}
                    >
                      重试
                    </button>
                  </div>
                ) : filteredRebindOptions.length === 0 ? (
                  <div className="trade-edit-hint">当前筛选条件下暂无可选机型</div>
                ) : (
                  <div className="trade-edit-sku-list" role="listbox" aria-label="目标机型列表">
                    {filteredRebindOptions.map((opt) => {
                      const isCurrent = opt.skuKey === currentSkuKey;
                      const isPicked = form.targetSkuKey === opt.skuKey;
                      return (
                        <button
                          key={opt.skuKey}
                          type="button"
                          role="option"
                          aria-selected={isPicked}
                          disabled={busy || isCurrent}
                          className={`trade-edit-sku-option ${isPicked ? "active" : ""} ${
                            isCurrent ? "current" : ""
                          }`}
                          onClick={() => {
                            setForm((prev) => ({ ...prev, targetSkuKey: opt.skuKey }));
                            setErrorMsg(null);
                          }}
                        >
                          <div className="trade-edit-sku-option-main">
                            <span>{opt.label}</span>
                            {opt.isGeneral && <span className="badge badge-neutral">通用</span>}
                            {isCurrent && <span className="badge badge-info">当前机型</span>}
                          </div>
                          <div className="trade-edit-sku-option-sub mono">
                            {opt.vendorName}
                            {opt.region ? ` · ${opt.region}` : ""} · {opt.skuKey}
                          </div>
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            )}

            {form.associationAction === "unlink" && (
              <div className="trade-edit-hint">
                保存后将把该记录移至「未知机型（unknown）」，从当前机型走势与中位数统计中移出，且定时重解析不会覆盖。
              </div>
            )}

            {form.associationAction === "mark_non_vps" && (
              <div className="trade-edit-hint">
                保存后将把该记录标记为「非 VPS 交易（non_vps）」，移出全部 VPS 行情统计与走势图。
              </div>
            )}
          </div>

          {/* 区块 2：价格与交易属性修正 */}
          <div className="trade-edit-section">
            <div className="trade-edit-section-title">2. 价格与交易属性修正</div>

            <div className="trade-edit-form-grid">
              <label className="trade-edit-field">
                <span className="trade-edit-label">价格模式</span>
                <select
                  className="select-input"
                  value={form.priceMode}
                  disabled={busy}
                  onChange={(e) =>
                    setForm((prev) => ({
                      ...prev,
                      priceMode: e.target.value as TradeRecordPriceMode,
                    }))
                  }
                >
                  <option value="premium">纯溢价 (premium)</option>
                  <option value="residual_plus">残值+溢价 (residual_plus)</option>
                  <option value="total">一口总价 (total)</option>
                  <option value="unknown">未知 (unknown)</option>
                </select>
              </label>

              <label className="trade-edit-field">
                <span className="trade-edit-label">交易方向</span>
                <select
                  className="select-input"
                  value={form.direction}
                  disabled={busy}
                  onChange={(e) =>
                    setForm((prev) => ({
                      ...prev,
                      direction: e.target.value as TradeRecordDirection,
                    }))
                  }
                >
                  <option value="sell">出 Ask（卖盘）</option>
                  <option value="buy">收 Bid（求购）</option>
                  <option value="unknown">未知</option>
                </select>
              </label>

              <label className="trade-edit-field">
                <span className="trade-edit-label">交易状态</span>
                <select
                  className="select-input"
                  value={form.tradeStatus}
                  disabled={busy}
                  onChange={(e) =>
                    setForm((prev) => ({
                      ...prev,
                      tradeStatus: e.target.value as TradeStatus,
                    }))
                  }
                >
                  <option value="active">活跃（未完结）</option>
                  <option value="closed">已完结（已出 / 已收）</option>
                </select>
              </label>

              <label className="trade-edit-field">
                <span className="trade-edit-label">净溢价 CNY（可负 / 0 / 留空清空）</span>
                <input
                  type="number"
                  step="0.01"
                  className="text-input mono"
                  placeholder="留空表示无净溢价"
                  value={form.netPremiumInput}
                  disabled={busy}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, netPremiumInput: e.target.value }))
                  }
                />
              </label>

              <label className="trade-edit-field">
                <span className="trade-edit-label">一口总价 CNY（非负 / 留空清空）</span>
                <input
                  type="number"
                  step="0.01"
                  min="0"
                  className="text-input mono"
                  placeholder="留空表示无一口总价"
                  value={form.askPriceInput}
                  disabled={busy}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, askPriceInput: e.target.value }))
                  }
                />
              </label>

              <label className="trade-edit-field">
                <span className="trade-edit-label">残值 CNY（非负 / 留空清空）</span>
                <input
                  type="number"
                  step="0.01"
                  min="0"
                  className="text-input mono"
                  placeholder="留空表示无残值"
                  value={form.residualValueInput}
                  disabled={busy}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, residualValueInput: e.target.value }))
                  }
                />
              </label>
            </div>

            {/* 一键互算辅助 */}
            <div className="trade-edit-helper-row">
              <span className="trade-edit-helper-label">
                <Calculator size={12} />
                快捷互算：
              </span>
              <button
                type="button"
                className="btn btn-sm"
                disabled={busy || computedPremium === null}
                title="根据当前一口总价减去残值自动填入净溢价"
                onClick={() => {
                  if (computedPremium !== null) {
                    setForm((prev) => ({ ...prev, netPremiumInput: computedPremium }));
                  }
                }}
              >
                总价 − 残值 → 净溢价{computedPremium !== null ? ` (${computedPremium})` : ""}
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={busy || computedAsk === null}
                title="根据当前残值加上净溢价自动填入一口总价"
                onClick={() => {
                  if (computedAsk !== null) {
                    setForm((prev) => ({ ...prev, askPriceInput: computedAsk }));
                  }
                }}
              >
                残值 + 溢价 → 总价{computedAsk !== null ? ` (${computedAsk})` : ""}
              </button>
            </div>

            <label className="trade-edit-field" style={{ marginTop: 10 }}>
              <span className="trade-edit-label">
                修正备注（可选，{form.manualNote.trim().length} / 300）
              </span>
              <input
                type="text"
                className="text-input"
                maxLength={300}
                placeholder="例如：原帖为续费价误识别为总价，按正文更正"
                value={form.manualNote}
                disabled={busy}
                onChange={(e) => setForm((prev) => ({ ...prev, manualNote: e.target.value }))}
              />
            </label>
          </div>

          {errorMsg && (
            <div className="trade-edit-error-banner" role="alert">
              <AlertCircle size={14} />
              <span>{errorMsg}</span>
            </div>
          )}
        </div>

        <div className="modal-footer">
          <div className="modal-footer-left">
            {record.manual_override &&
              (!confirmReset ? (
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  disabled={busy}
                  onClick={() => {
                    setConfirmReset(true);
                    setErrorMsg(null);
                  }}
                >
                  <RotateCcw size={13} />
                  恢复自动解析
                </button>
              ) : (
                <div className="trade-edit-confirm-reset">
                  <span style={{ fontSize: 12, color: "var(--status-warn-text)" }}>
                    确认撤销人工校准？
                  </span>
                  <button
                    type="button"
                    className="btn btn-sm btn-danger"
                    disabled={busy}
                    onClick={() => void handleConfirmReset()}
                  >
                    {resetting ? "恢复中..." : "确认恢复"}
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    disabled={busy}
                    onClick={() => setConfirmReset(false)}
                  >
                    取消
                  </button>
                </div>
              ))}
          </div>

          <div className="modal-footer-right">
            <button type="button" className="btn" disabled={busy} onClick={onClose}>
              取消
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy}
              onClick={() => void handleSave()}
            >
              <Save size={13} />
              {submitting ? "保存中..." : "保存修正"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

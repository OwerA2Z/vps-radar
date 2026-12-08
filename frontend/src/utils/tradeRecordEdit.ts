import type {
  AdminTradeRecordUpdatePayload,
  AdminVendorConfig,
  TradeRecordAssociationAction,
  TradeRecordDirection,
  TradeRecordItem,
  TradeRecordPriceMode,
  TradeStatus,
} from "../types";

export interface RebindSkuOption {
  vendorId: string;
  vendorName: string;
  vendorDisplayName: string;
  skuKey: string;
  label: string;
  region: string;
  isGeneral: boolean;
}

export interface TradeRecordEditFormState {
  associationAction: TradeRecordAssociationAction;
  targetSkuKey: string;
  priceMode: TradeRecordPriceMode;
  netPremiumInput: string;
  askPriceInput: string;
  residualValueInput: string;
  direction: TradeRecordDirection;
  tradeStatus: TradeStatus;
  manualNote: string;
}

export const MANUAL_FIELD_LABELS: Record<string, string> = {
  sku: "机型归属",
  price_mode: "价格模式",
  net_premium_cny: "净溢价",
  ask_price_cny: "一口总价",
  residual_value_cny: "残值",
  direction: "方向",
  trade_status: "状态",
};

const VALID_PRICE_MODES = new Set<TradeRecordPriceMode>([
  "premium",
  "residual_plus",
  "total",
  "unknown",
]);
const VALID_DIRECTIONS = new Set<TradeRecordDirection>(["sell", "buy", "unknown"]);

export function formatNumericInput(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "";
  const rounded = Math.round(val * 100) / 100;
  return String(rounded);
}

export function createInitialTradeRecordForm(record: TradeRecordItem): TradeRecordEditFormState {
  const priceMode: TradeRecordPriceMode = VALID_PRICE_MODES.has(
    record.price_mode as TradeRecordPriceMode
  )
    ? (record.price_mode as TradeRecordPriceMode)
    : "unknown";
  const direction: TradeRecordDirection = VALID_DIRECTIONS.has(
    record.direction as TradeRecordDirection
  )
    ? (record.direction as TradeRecordDirection)
    : "unknown";
  const tradeStatus: TradeStatus = record.trade_status === "closed" ? "closed" : "active";

  return {
    associationAction: "keep",
    targetSkuKey: "",
    priceMode,
    netPremiumInput: formatNumericInput(record.net_premium_cny),
    askPriceInput: formatNumericInput(record.ask_price_cny),
    residualValueInput: formatNumericInput(record.residual_value_cny),
    direction,
    tradeStatus,
    manualNote: record.manual_note ?? "",
  };
}

export function parseOptionalPriceInput(
  raw: string,
  fieldLabel: string,
  allowNegative: boolean
): { value: number | null; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { value: null };
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num)) {
    return { value: null, error: `${fieldLabel}必须是有效数字` };
  }
  if (!allowNegative && num < 0) {
    return { value: null, error: `${fieldLabel}不能为负数` };
  }
  if (Math.abs(num) > 1_000_000) {
    return { value: null, error: `${fieldLabel}超出合理数值范围` };
  }
  return { value: Math.round(num * 100) / 100 };
}

export function computeNetPremiumFromAskAndResidual(
  askInput: string,
  residualInput: string
): string | null {
  const ask = parseOptionalPriceInput(askInput, "一口总价", false);
  const residual = parseOptionalPriceInput(residualInput, "残值", false);
  if (ask.error || residual.error || ask.value === null || residual.value === null) {
    return null;
  }
  const diff = Math.round((ask.value - residual.value) * 100) / 100;
  return String(diff);
}

export function computeAskFromResidualAndPremium(
  residualInput: string,
  premiumInput: string
): string | null {
  const residual = parseOptionalPriceInput(residualInput, "残值", false);
  const premium = parseOptionalPriceInput(premiumInput, "净溢价", true);
  if (residual.error || premium.error || residual.value === null || premium.value === null) {
    return null;
  }
  const total = Math.round((residual.value + premium.value) * 100) / 100;
  if (total < 0) {
    return null;
  }
  return String(total);
}

function numbersEqual(a: number | null | undefined, b: number | null | undefined): boolean {
  const aEmpty = a === null || a === undefined || !Number.isFinite(a);
  const bEmpty = b === null || b === undefined || !Number.isFinite(b);
  if (aEmpty && bEmpty) return true;
  if (aEmpty || bEmpty) return false;
  return Math.abs(Number(a) - Number(b)) < 1e-9;
}

export function buildRebindSkuOptions(vendors: AdminVendorConfig[]): RebindSkuOption[] {
  const enabled = [...vendors]
    .filter((v) => v.enabled)
    .sort((a, b) => {
      if (a.priority !== b.priority) return a.priority - b.priority;
      return a.name.localeCompare(b.name);
    });

  const options: RebindSkuOption[] = [];
  for (const v of enabled) {
    const displayName = v.display_name || v.name;
    for (const s of v.skus) {
      const sk = (s.sku_key || "").trim();
      if (!sk || sk === "unknown" || sk.endsWith(":general")) continue;
      options.push({
        vendorId: v.vendor_id,
        vendorName: v.name,
        vendorDisplayName: displayName,
        skuKey: sk,
        label: s.label || sk,
        region: s.region || "",
        isGeneral: false,
      });
    }
    options.push({
      vendorId: v.vendor_id,
      vendorName: v.name,
      vendorDisplayName: displayName,
      skuKey: `${v.vendor_id}:general`,
      label: `${v.name} 通用机型`,
      region: "",
      isGeneral: true,
    });
  }
  return options;
}

export function buildTradeRecordUpdatePayload(
  record: TradeRecordItem,
  currentSkuKey: string,
  form: TradeRecordEditFormState
): { payload: AdminTradeRecordUpdatePayload | null; error?: string } {
  const netPrem = parseOptionalPriceInput(form.netPremiumInput, "净溢价", true);
  if (netPrem.error) return { payload: null, error: netPrem.error };

  const askPrice = parseOptionalPriceInput(form.askPriceInput, "一口总价", false);
  if (askPrice.error) return { payload: null, error: askPrice.error };

  const residualVal = parseOptionalPriceInput(form.residualValueInput, "残值", false);
  if (residualVal.error) return { payload: null, error: residualVal.error };

  const trimmedNote = form.manualNote.trim();
  if (trimmedNote.length > 300) {
    return { payload: null, error: "修正备注长度不能超过 300 个字符" };
  }

  const payload: AdminTradeRecordUpdatePayload = {};
  let hasChanges = false;

  if (form.associationAction === "rebind") {
    const nextSku = form.targetSkuKey.trim();
    if (!nextSku) {
      return { payload: null, error: "请选择要改绑的目标机型" };
    }
    if (nextSku !== currentSkuKey) {
      payload.association_action = "rebind";
      payload.sku_key = nextSku;
      hasChanges = true;
    }
  } else if (form.associationAction === "unlink") {
    if (currentSkuKey !== "unknown") {
      payload.association_action = "unlink";
      hasChanges = true;
    }
  } else if (form.associationAction === "mark_non_vps") {
    if (currentSkuKey !== "non_vps") {
      payload.association_action = "mark_non_vps";
      hasChanges = true;
    }
  }

  const origPriceMode = VALID_PRICE_MODES.has(record.price_mode as TradeRecordPriceMode)
    ? (record.price_mode as TradeRecordPriceMode)
    : "unknown";
  if (form.priceMode !== origPriceMode) {
    payload.price_mode = form.priceMode;
    hasChanges = true;
  }

  if (!numbersEqual(record.net_premium_cny, netPrem.value)) {
    payload.net_premium_cny = netPrem.value;
    hasChanges = true;
  }

  if (!numbersEqual(record.ask_price_cny, askPrice.value)) {
    payload.ask_price_cny = askPrice.value;
    hasChanges = true;
  }

  if (!numbersEqual(record.residual_value_cny, residualVal.value)) {
    payload.residual_value_cny = residualVal.value;
    hasChanges = true;
  }

  const origDirection = VALID_DIRECTIONS.has(record.direction as TradeRecordDirection)
    ? (record.direction as TradeRecordDirection)
    : "unknown";
  if (form.direction !== origDirection) {
    payload.direction = form.direction;
    hasChanges = true;
  }

  const origStatus: TradeStatus = record.trade_status === "closed" ? "closed" : "active";
  if (form.tradeStatus !== origStatus) {
    payload.trade_status = form.tradeStatus;
    hasChanges = true;
  }

  const origNote = (record.manual_note ?? "").trim();
  if (trimmedNote !== origNote) {
    payload.manual_note = trimmedNote || null;
    hasChanges = true;
  }

  if (!hasChanges) {
    return { payload: null, error: "未检测到任何修改内容" };
  }

  return { payload };
}

export function formatManualBadgeTitle(
  record: TradeRecordItem,
  formatDateFn: (iso: string | null | undefined) => string
): string {
  const parts: string[] = ["管理员人工校准（已防自动覆盖）"];
  if (record.manual_edited_by) {
    parts.push(`操作人：${record.manual_edited_by}`);
  }
  if (record.manual_edited_at) {
    parts.push(`时间：${formatDateFn(record.manual_edited_at)}`);
  }
  if (record.manual_fields && record.manual_fields.length > 0) {
    const labels = record.manual_fields.map((f) => MANUAL_FIELD_LABELS[f] || f);
    parts.push(`锁定项：${labels.join("、")}`);
  }
  if (record.manual_note) {
    parts.push(`备注：${record.manual_note}`);
  }
  return parts.join("\n");
}

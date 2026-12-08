import { describe, expect, it } from "vitest";
import type { AdminVendorConfig, TradeRecordItem } from "../types";
import {
  buildRebindSkuOptions,
  buildTradeRecordUpdatePayload,
  computeAskFromResidualAndPremium,
  computeNetPremiumFromAskAndResidual,
  createInitialTradeRecordForm,
  formatManualBadgeTitle,
} from "./tradeRecordEdit";

const sampleRecord: TradeRecordItem = {
  post_id: "10001",
  title: "出 DMIT LAX.Pro.WEE 溢价80出",
  link: "https://www.nodeseek.com/post-10001-1",
  creator: "alice",
  direction: "sell",
  trade_status: "active",
  price_mode: "premium",
  ask_price_cny: 300,
  net_premium_cny: 80,
  residual_value_cny: 220,
  renew_price: 36.9,
  renew_currency: "USD",
  billing_cycle: "yearly",
  expire_date: "2026-10-01",
  transfer_type: "原邮",
  parse_source: "rules",
  confidence: 0.9,
  pub_date: "2026-03-08T10:00:00+00:00",
  is_demo: false,
  manual_override: false,
  manual_fields: [],
  manual_note: null,
  manual_edited_by: null,
  manual_edited_at: null,
};

const sampleVendors: AdminVendorConfig[] = [
  {
    vendor_id: "dmit",
    name: "DMIT",
    display_name: "DMIT",
    priority: 1,
    enabled: true,
    aliases: ["dmit"],
    skus: [
      {
        sku_key: "dmit:lax-pro-wee",
        label: "LAX.Pro.WEE",
        region: "US-LAX",
        patterns: [],
        standalone_patterns: [],
      },
      {
        sku_key: "dmit:lax-pro-malibu",
        label: "LAX.Pro.MALIBU",
        region: "US-LAX",
        patterns: [],
        standalone_patterns: [],
      },
    ],
    updated_at: null,
  },
  {
    vendor_id: "disabled_v",
    name: "DisabledVendor",
    display_name: "DisabledVendor",
    priority: 2,
    enabled: false,
    aliases: [],
    skus: [
      {
        sku_key: "disabled_v:plan1",
        label: "Plan1",
        region: "HK",
        patterns: [],
        standalone_patterns: [],
      },
    ],
    updated_at: null,
  },
];

describe("tradeRecordEdit utils", () => {
  it("builds rebind options only from enabled vendors and appends :general items", () => {
    const options = buildRebindSkuOptions(sampleVendors);
    expect(options.map((o) => o.skuKey)).toEqual([
      "dmit:lax-pro-wee",
      "dmit:lax-pro-malibu",
      "dmit:general",
    ]);
    expect(options[2].isGeneral).toBe(true);
    expect(options[2].label).toBe("DMIT 通用机型");
  });

  it("computes bidirectional price helpers accurately", () => {
    expect(computeNetPremiumFromAskAndResidual("260", "220.5")).toBe("39.5");
    expect(computeNetPremiumFromAskAndResidual("180", "220")).toBe("-40");
    expect(computeNetPremiumFromAskAndResidual("", "220")).toBeNull();
    expect(computeNetPremiumFromAskAndResidual("-10", "220")).toBeNull();

    expect(computeAskFromResidualAndPremium("220", "80")).toBe("300");
    expect(computeAskFromResidualAndPremium("220", "-20")).toBe("200");
    expect(computeAskFromResidualAndPremium("50", "-80")).toBeNull();
    expect(computeAskFromResidualAndPremium("220", "")).toBeNull();
  });

  it("builds minimal diff payload so untouched fields (like trade_status) are not unnecessarily locked", () => {
    const form = createInitialTradeRecordForm(sampleRecord);
    form.netPremiumInput = "120";
    form.askPriceInput = ""; // 显式清空

    const { payload, error } = buildTradeRecordUpdatePayload(
      sampleRecord,
      "dmit:lax-pro-wee",
      form
    );
    expect(error).toBeUndefined();
    expect(payload).toEqual({
      net_premium_cny: 120,
      ask_price_cny: null,
    });
    expect(payload?.trade_status).toBeUndefined();
    expect(payload?.association_action).toBeUndefined();
  });

  it("validates rebind target, unlink, mark_non_vps and invalid inputs", () => {
    const noChange = createInitialTradeRecordForm(sampleRecord);
    expect(
      buildTradeRecordUpdatePayload(sampleRecord, "dmit:lax-pro-wee", noChange).error
    ).toContain("未检测到");

    const rebindMissing = {
      ...createInitialTradeRecordForm(sampleRecord),
      associationAction: "rebind" as const,
      targetSkuKey: "",
    };
    expect(
      buildTradeRecordUpdatePayload(sampleRecord, "dmit:lax-pro-wee", rebindMissing).error
    ).toContain("请选择");

    const rebindValid = {
      ...createInitialTradeRecordForm(sampleRecord),
      associationAction: "rebind" as const,
      targetSkuKey: "dmit:lax-pro-malibu",
    };
    expect(
      buildTradeRecordUpdatePayload(sampleRecord, "dmit:lax-pro-wee", rebindValid).payload
    ).toEqual({
      association_action: "rebind",
      sku_key: "dmit:lax-pro-malibu",
    });

    const negativeAsk = {
      ...createInitialTradeRecordForm(sampleRecord),
      askPriceInput: "-5",
    };
    expect(
      buildTradeRecordUpdatePayload(sampleRecord, "dmit:lax-pro-wee", negativeAsk).error
    ).toContain("不能为负数");

    const nonVps = {
      ...createInitialTradeRecordForm(sampleRecord),
      associationAction: "mark_non_vps" as const,
      manualNote: "  非VPS帖  ",
    };
    expect(
      buildTradeRecordUpdatePayload(sampleRecord, "dmit:lax-pro-wee", nonVps).payload
    ).toEqual({
      association_action: "mark_non_vps",
      manual_note: "非VPS帖",
    });
  });

  it("formats admin manual calibration tooltip title", () => {
    const title = formatManualBadgeTitle(
      {
        ...sampleRecord,
        manual_override: true,
        manual_fields: ["sku", "net_premium_cny"],
        manual_edited_by: "admin",
        manual_edited_at: "2026-03-09T12:00:00Z",
        manual_note: "核对正文修正",
      },
      () => "2026-03-09 20:00"
    );
    expect(title).toContain("操作人：admin");
    expect(title).toContain("时间：2026-03-09 20:00");
    expect(title).toContain("锁定项：机型归属、净溢价");
    expect(title).toContain("备注：核对正文修正");
  });
});

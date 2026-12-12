import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import type { AdminTradeRecordDetail, TradeRecordItem } from "../types";
import {
  classifyManualRecord,
  ManualTradeRecordsList,
} from "./ManualTradeRecordsModal";
import { TradeRecordEditModal } from "./TradeRecordEditModal";
import { PricePosition } from "./CalculatorTab";
import { newPosts } from "./WatchlistTab";
import { filterTrades, TrendRecordsTable, TrendTab } from "./TrendTab";

const baseRecord: TradeRecordItem = {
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

it("按帖子标识统计新增，删除旧帖不抵消新帖，首次访问不回填", () => {
  const rows: [string, string][] = [["keep", "buy"], ["new", "sell"], ["other", "buy"]];
  expect(newPosts(undefined, rows)).toEqual({asks: 0, bids: 0});
  expect(newPosts(["keep", "deleted"], rows)).toEqual({asks: 1, bids: 1});
});

it("在售过滤已完结，按价格排序始终将缺价置后", () => {
  const rows: TradeRecordItem[] = [
    baseRecord,
    {...baseRecord, post_id: "b", direction: "buy", net_premium_cny: null},
    {...baseRecord, post_id: "c", trade_status: "closed", net_premium_cny: -15},
  ];
  expect(filterTrades([{...baseRecord,open:false}], "sell", "latest", false, "net_premium")).toEqual([]);
  expect(filterTrades(rows, "sell", "latest", false, "net_premium")).toEqual([baseRecord]);
  expect(filterTrades(rows, "all", "asc", false, "net_premium").map(x => x.post_id)).toEqual(["c", "10001", "b"]);
  expect(filterTrades(rows, "all", "desc", true, "net_premium").map(x => x.post_id)).toEqual(["10001", "b"]);
});

const manualDetails: AdminTradeRecordDetail[] = [
  {
    ...baseRecord,
    post_id: "20001",
    title: "出 某个域名（已标非 VPS）",
    asset_type: "non_vps",
    vendor: "NonVPS",
    sku_key: "non_vps",
    sku_label: "非 VPS 交易",
    region: "",
    manual_override: true,
    manual_fields: ["sku"],
    manual_note: "实为域名帖",
    manual_edited_by: "ops_admin",
    manual_edited_at: "2026-03-10T10:00:00Z",
  },
  {
    ...baseRecord,
    post_id: "20002",
    title: "出 未知小鸡（已解除关联）",
    asset_type: "vps",
    vendor: "Unknown",
    sku_key: "unknown",
    sku_label: "未知机型",
    region: "",
    manual_override: true,
    manual_fields: ["sku"],
    manual_note: "先移出等核实",
    manual_edited_by: "ops_admin",
    manual_edited_at: "2026-03-10T09:00:00Z",
  },
];

describe("TradeRecordEditModal, ManualTradeRecordsModal & TrendTab admin visibility", () => {
  it("renders TradeRecordEditModal without reset button when record is not manually overridden", () => {
    const html = renderToStaticMarkup(
      <TradeRecordEditModal
        record={baseRecord}
        currentSkuKey="dmit:lax-pro-wee"
        currentSkuLabel="LAX.Pro.WEE"
        currentVendor="DMIT"
        onClose={vi.fn()}
        onSaved={vi.fn()}
        onReset={vi.fn()}
      />
    );
    expect(html).toContain("修正交易记录");
    expect(html).toContain("保持当前机型");
    expect(html).toContain("改绑到其他机型");
    expect(html).toContain("解除关联（未归类）");
    expect(html).toContain("标记非 VPS（剔除）");
    expect(html).toContain("保存修正");
    expect(html).toContain("总价 − 残值 → 净溢价");
    expect(html).toContain("残值 + 溢价 → 总价");
    expect(html).not.toContain("恢复自动解析");
    expect(html).not.toContain("已人工校准");
  });

  it("renders reset button and calibration badge when record has manual_override=true", () => {
    const html = renderToStaticMarkup(
      <TradeRecordEditModal
        record={{
          ...baseRecord,
          manual_override: true,
          manual_fields: ["net_premium_cny"],
          manual_edited_by: "ops_admin",
          manual_edited_at: "2026-03-09T12:00:00Z",
          manual_note: "正文实为150",
        }}
        currentSkuKey="dmit:lax-pro-wee"
        currentSkuLabel="LAX.Pro.WEE"
        currentVendor="DMIT"
        onClose={vi.fn()}
        onSaved={vi.fn()}
        onReset={vi.fn()}
      />
    );
    expect(html).toContain("已人工校准");
    expect(html).toContain("恢复自动解析");
    expect(html).toContain("ops_admin");
    expect(html).toContain("正文实为150");
  });

  it("hides manual badge and edit button in TrendRecordsTable for non-admin, shows both for admin", () => {
    const manualRecord: TradeRecordItem = {
      ...baseRecord,
      manual_override: true,
      manual_fields: ["sku", "net_premium_cny"],
      manual_edited_by: "ops_admin",
      manual_edited_at: "2026-03-09T12:00:00Z",
      manual_note: "手工校对",
    };

    const nonAdminHtml = renderToStaticMarkup(
      <TrendRecordsTable
        records={[manualRecord]}
        skuKey="dmit:lax-pro-wee"
        isAdmin={false}
        onNavigateUser={vi.fn()}
        onOpenCalculator={vi.fn()}
        onEditRecord={vi.fn()}
      />
    );
    expect(nonAdminHtml).toContain("算残值");
    expect(nonAdminHtml).not.toContain("人工校准");
    expect(nonAdminHtml).not.toContain("修正");

    const adminHtml = renderToStaticMarkup(
      <TrendRecordsTable
        records={[manualRecord]}
        skuKey="dmit:lax-pro-wee"
        isAdmin={true}
        onNavigateUser={vi.fn()}
        onOpenCalculator={vi.fn()}
        onEditRecord={vi.fn()}
      />
    );
    expect(adminHtml).toContain("算残值");
    expect(adminHtml).toContain("人工校准");
    expect(adminHtml).toContain("修正");
    expect(adminHtml).toContain("ops_admin");
    expect(adminHtml).toContain("手工校对");
  });

  it("shows 已校准记录 entry button only for admin in TrendTab", () => {
    const nonAdminHtml = renderToStaticMarkup(
      <TrendTab
        mode="real"
        publicMode={true}
        isAdmin={false}
        theme="dark"
        initialVendor="ALL"
        initialSkuKey={null}
        refreshKey={0}
        onNavigateUser={vi.fn()}
        onNotify={vi.fn()}
      />
    );
    expect(nonAdminHtml).not.toContain("已校准记录");
    expect(nonAdminHtml).not.toContain("人工校准");
    expect(nonAdminHtml).not.toContain("修正交易记录");

    const adminHtml = renderToStaticMarkup(
      <TrendTab
        mode="real"
        publicMode={true}
        isAdmin={true}
        theme="dark"
        initialVendor="ALL"
        initialSkuKey={null}
        refreshKey={0}
        onNavigateUser={vi.fn()}
        onNotify={vi.fn()}
      />
    );
    expect(adminHtml).toContain("已校准记录");
  });

  it("renders unlinked and non_vps records in ManualTradeRecordsList with edit and reset actions", () => {
    expect(classifyManualRecord(manualDetails[0])).toBe("non_vps");
    expect(classifyManualRecord(manualDetails[1])).toBe("unknown");

    const html = renderToStaticMarkup(
      <ManualTradeRecordsList
        items={manualDetails}
        total={205}
        hasMore={true}
        confirmResetPostId="20001"
        onEditItem={vi.fn()}
        onRequestReset={vi.fn()}
        onConfirmReset={vi.fn()}
        onLoadMore={vi.fn()}
      />
    );
    expect(html).toContain("非 VPS（已剔除）");
    expect(html).toContain("未归类（已解除关联）");
    expect(html).toContain("实为域名帖");
    expect(html).toContain("先移出等核实");
    expect(html).toContain("修正");
    expect(html).toContain("确认恢复");
    expect(html).toContain("恢复自动解析");
    expect(html).toContain("加载更多（当前显示 2 / 共 205 条）");
  });
});

describe("估价位置", () => {
  const band = {demo:false, count:4, prices:[80,100,100,120], low:95, median:100, high:105, refs:[]};
  it("同价取中秩，差价与挂牌使用同一中位数", () => {
    const same = renderToStaticMarkup(<PricePosition band={band} premium={100} />);
    expect(same).toContain("第 50 百分位");
    expect(same).toContain("与中位数持平");
    const below = renderToStaticMarkup(<PricePosition band={band} premium={90} />);
    expect(below).toContain("第 25 百分位");
    expect(below).toContain("比中位数省 ¥10");
  });
  it("样本不足时不展示报价定位", () => {
    expect(renderToStaticMarkup(<PricePosition band={{...band, median:null}} premium={100} />)).toBe("");
  });
});

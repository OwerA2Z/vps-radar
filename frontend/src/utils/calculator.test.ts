import { describe, expect, it } from "vitest";
import {
  buildListingCopyText,
  computeCalculatorResult,
  mulRoundHalfUp,
  parseStrictUtcDateMs,
  roundHalfUp,
} from "./calculator";

describe("calculator pure math & listing copy", () => {
  it("原帖溢价随残值折算为总价，手填一口价优先", () => {
    const input = {renewPriceText:"365", renewCurrency:"CNY", billingCycle:"yearly" as const,
      expireDate:"2027-01-01", askPriceText:"", quotedPremium:55, fxRates:{CNY:1}, nowMs:Date.UTC(2026,11,22)};
    expect(computeCalculatorResult(input).askNum).toBe(65);
    expect(computeCalculatorResult({...input, nowMs:Date.UTC(2026,11,23)}).askNum).toBe(64);
    expect(computeCalculatorResult({...input, askPriceText:"70"}).netPremiumCny).toBe(60);
  });

  it("validates strict UTC calendar dates (rejects 2027-02-30, accepts 2030-01-01)", () => {
    expect(parseStrictUtcDateMs("")).toEqual({ ms: null, invalid: false });
    expect(parseStrictUtcDateMs("2027-02-30")).toEqual({ ms: null, invalid: true });
    expect(parseStrictUtcDateMs("2027-02-29")).toEqual({ ms: null, invalid: true });
    expect(parseStrictUtcDateMs("2028-02-29")).toEqual({
      ms: Date.UTC(2028, 1, 29),
      invalid: false,
    });
    expect(parseStrictUtcDateMs("2030-01-01")).toEqual({
      ms: Date.UTC(2030, 0, 1),
      invalid: false,
    });
    expect(parseStrictUtcDateMs("not-a-date")).toEqual({ ms: null, invalid: true });
  });

  it("matches backend Python Decimal ROUND_HALF_UP for 10.50*7.25 and 1.06*7.25", () => {
    expect(mulRoundHalfUp(10.5, 7.25, 2)).toBe(76.13);
    expect(mulRoundHalfUp(1.06, 7.25, 2)).toBe(7.69);
    expect(roundHalfUp(7.685, 2)).toBe(7.69);
    expect(roundHalfUp(76.125, 2)).toBe(76.13);

    const nowMs = Date.UTC(2026, 3, 1, 0, 0, 0); // 2026-04-01T00:00:00Z
    const fxRates = { USD: 7.25, CNY: 1 };

    const r1050 = computeCalculatorResult({
      renewPriceText: "10.50",
      renewCurrency: "USD",
      billingCycle: "yearly",
      expireDate: "2027-04-01",
      askPriceText: "",
      fxRates,
      nowMs,
    });
    expect(r1050.renewCny).toBe(76.13);
    expect(r1050.residualCny).toBe(76.13);

    const r106 = computeCalculatorResult({
      renewPriceText: "1.06",
      renewCurrency: "USD",
      billingCycle: "yearly",
      expireDate: "2027-04-01",
      askPriceText: "",
      fxRates,
      nowMs,
    });
    expect(r106.renewCny).toBe(7.69);
    expect(r106.residualCny).toBe(7.69);
  });

  it("generates roundtrip-compatible listing copy for expired posts with explicit ask ¥0 / ¥130 / ¥2026", () => {
    const nowMs = Date.UTC(2026, 3, 1, 0, 0, 0);
    const fxRates = { USD: 7.25, CNY: 1 };

    for (const ask of ["0", "130", "2026"]) {
      const calc = computeCalculatorResult({
        renewPriceText: "39.9",
        renewCurrency: "USD",
        billingCycle: "yearly",
        expireDate: "2026-03-01",
        askPriceText: ask,
        fxRates,
        nowMs,
      });
      expect(calc.isExpired).toBe(true);
      expect(calc.residualCny).toBeNull();
      expect(calc.netPremiumCny).toBeNull();
      expect(calc.askNum).toBe(Number(ask));

      const copy = buildListingCopyText({
        skuText: "DMIT LAX.EB.WEE",
        renewCurrency: "USD",
        expireDate: "2026-03-01",
        nowMs,
        calc,
      });
      const expectedFormatted = Number(ask).toFixed(2);
      expect(copy).toContain(`明盘${expectedFormatted}元出`);
      expect(copy).toContain(`🧾 明盘：¥${expectedFormatted}`);
      expect(copy).toContain("⏳ 到期日期：2026-03-01（已过期）");
      expect(copy).not.toContain("💎 剩余价值：");
    }
  });

  it("matches single-step exact rational residual value & normalizes 1.005 ask price consistently", () => {
    // 0.18 CNY 月付，剩余 936_000_000 ms（10天20小时），周期 30 天 = 2_592_000_000 ms
    // 精确有理数 0.18 * 936_000_000 / 2_592_000_000 = 0.065 -> ROUND_HALF_UP => 0.07
    const nowMs = Date.UTC(2026, 3, 1, 4, 0, 0); // 2026-04-01T04:00:00Z
    const calc = computeCalculatorResult({
      renewPriceText: "0.18",
      renewCurrency: "CNY",
      billingCycle: "monthly",
      expireDate: "2026-04-12",
      askPriceText: "1.005",
      fxRates: { CNY: 1, USD: 7.25 },
      nowMs,
    });
    expect(calc.residualCny).toBe(0.07);
    expect(calc.askNum).toBe(1.01);
    expect(calc.netPremiumCny).toBe(0.94);

    const copy = buildListingCopyText({
      skuText: "DMIT LAX.EB.WEE",
      renewCurrency: "CNY",
      expireDate: "2026-04-12",
      nowMs,
      calc,
    });
    expect(copy).toContain("剩余价值+0.94元出");
    expect(copy).toContain("💎 剩余价值：0.07元");
    expect(copy).toContain("🧾 溢价/总价：+0.94元/1.01元");
    expect(copy).not.toContain("/1.00元");

    // 过期明盘下输入 1.005 也必须精确格式化为 1.01（绝不退化为 Number(1.005).toFixed(2) === "1.00"）
    const expiredCalc = computeCalculatorResult({
      renewPriceText: "0.18",
      renewCurrency: "CNY",
      billingCycle: "monthly",
      expireDate: "2026-03-01",
      askPriceText: "1.005",
      fxRates: { CNY: 1, USD: 7.25 },
      nowMs,
    });
    expect(expiredCalc.askNum).toBe(1.01);
    const expiredCopy = buildListingCopyText({
      skuText: "DMIT LAX.EB.WEE",
      renewCurrency: "CNY",
      expireDate: "2026-03-01",
      nowMs,
      calc: expiredCalc,
    });
    expect(expiredCopy).toContain("明盘1.01元出");
    expect(expiredCopy).toContain("🧾 明盘：¥1.01");
    expect(expiredCopy).not.toContain("1.00元");
    expect(expiredCopy).not.toContain("¥1.00");
  });
});

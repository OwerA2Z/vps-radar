import type { BillingCycleKey } from "../types";

export interface BillingCycleOption {
  key: BillingCycleKey;
  label: string;
  days: number;
}

export const DEFAULT_CYCLES: BillingCycleOption[] = [
  { key: "monthly", label: "月付", days: 30 },
  { key: "quarterly", label: "季付", days: 90 },
  { key: "semi_annual", label: "半年付", days: 180 },
  { key: "yearly", label: "年付", days: 365 },
  { key: "biennial", label: "两年付", days: 730 },
  { key: "triennial", label: "三年付", days: 1095 },
];

export const SUPPORTED_CURRENCIES = ["USD", "CNY", "CAD", "EUR", "HKD", "JPY"] as const;

export const MS_PER_DAY = 86_400_000;

interface ScaledDecimal {
  intVal: bigint;
  scale: number;
}

function parseToScaledDecimal(value: number | string): ScaledDecimal | null {
  const raw = typeof value === "number" ? (Number.isFinite(value) ? String(value) : "") : value.trim();
  if (!raw) return null;
  const m = /^([+-]?)(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(raw);
  if (!m) return null;
  const neg = m[1] === "-";
  const intPart = m[2];
  const fracPart = m[3] || "";
  const exp = m[4] ? Number(m[4]) : 0;
  if (!Number.isSafeInteger(exp)) return null;

  let digits = `${intPart}${fracPart}`.replace(/^0+(?=\d)/, "");
  if (!digits) digits = "0";
  let scale = fracPart.length - exp;
  if (scale < 0) {
    digits += "0".repeat(-scale);
    scale = 0;
  }
  const big = BigInt(digits);
  return { intVal: neg && big !== 0n ? -big : big, scale };
}

function roundBigIntRatioHalfUp(numerator: bigint, denominator: bigint, decimals = 2): number {
  if (denominator === 0n) return 0;
  const neg = (numerator < 0n) !== (denominator < 0n);
  const absNum = numerator < 0n ? -numerator : numerator;
  const absDen = denominator < 0n ? -denominator : denominator;
  const factor = 10n ** BigInt(decimals);
  const scaledNum = absNum * factor;
  let q = scaledNum / absDen;
  const r = scaledNum % absDen;
  if (r * 2n >= absDen) {
    q += 1n;
  }
  if (q === 0n) return 0;
  const out = Number(q) / Number(factor);
  return neg ? -out : out;
}

/**
 * 精确十进制四舍五入（ROUND_HALF_UP），通过 BigInt 消除 IEEE 754 二进制浮点误差，
 * 与后端 Python Decimal(..., ROUND_HALF_UP) 100% 分毫不差。
 */
export function roundHalfUp(val: number | string, decimals = 2): number {
  const parsed = parseToScaledDecimal(val);
  if (!parsed) return 0;
  const den = 10n ** BigInt(parsed.scale);
  return roundBigIntRatioHalfUp(parsed.intVal, den, decimals);
}

/** 将金额按精确十进制 ROUND_HALF_UP 格式化为固定小数位字符串（避免 1.005.toFixed(2) === "1.00"）。 */
export function formatFixedHalfUp(val: number | string, decimals = 2): string {
  const parsed = parseToScaledDecimal(val);
  if (!parsed) return (0).toFixed(decimals);
  const neg = parsed.intVal < 0n;
  const absNum = neg ? -parsed.intVal : parsed.intVal;
  const den = 10n ** BigInt(parsed.scale);
  const factor = 10n ** BigInt(decimals);
  const scaledNum = absNum * factor;
  let q = scaledNum / den;
  const r = scaledNum % den;
  if (r * 2n >= den) {
    q += 1n;
  }
  if (q === 0n) return (0).toFixed(decimals);
  const s = q.toString().padStart(decimals + 1, "0");
  const whole = decimals > 0 ? s.slice(0, -decimals) : s;
  const frac = decimals > 0 ? `.${s.slice(-decimals)}` : "";
  return `${neg ? "-" : ""}${whole}${frac}`;
}

/** 精确十进制乘法并按 ROUND_HALF_UP 舍入（例如 1.06 * 7.25 = 7.685 -> 7.69，10.50 * 7.25 = 76.125 -> 76.13）。 */
export function mulRoundHalfUp(a: number | string, b: number | string, decimals = 2): number {
  const pa = parseToScaledDecimal(a);
  const pb = parseToScaledDecimal(b);
  if (!pa || !pb) return 0;
  const num = pa.intVal * pb.intVal;
  const den = 10n ** BigInt(pa.scale + pb.scale);
  return roundBigIntRatioHalfUp(num, den, decimals);
}

/** 精确十进制减法并按 ROUND_HALF_UP 舍入。 */
export function subRoundHalfUp(a: number | string, b: number | string, decimals = 2): number {
  const pa = parseToScaledDecimal(a);
  const pb = parseToScaledDecimal(b);
  if (!pa || !pb) return 0;
  const commonScale = Math.max(pa.scale, pb.scale);
  const aScaled = pa.intVal * 10n ** BigInt(commonScale - pa.scale);
  const bScaled = pb.intVal * 10n ** BigInt(commonScale - pb.scale);
  return roundBigIntRatioHalfUp(aScaled - bScaled, 10n ** BigInt(commonScale), decimals);
}

/** 精确十进制除法并按 ROUND_HALF_UP 舍入。 */
export function divRoundHalfUp(a: number | string, b: number | string, decimals = 2): number {
  const pa = parseToScaledDecimal(a);
  const pb = parseToScaledDecimal(b);
  if (!pa || !pb || pb.intVal === 0n) return 0;
  const num = pa.intVal * 10n ** BigInt(pb.scale);
  const den = pb.intVal * 10n ** BigInt(pa.scale);
  return roundBigIntRatioHalfUp(num, den, decimals);
}

export function formatUtcDateOffset(offsetDays: number, nowMs: number = Date.now()): string {
  const d = new Date(nowMs + offsetDays * MS_PER_DAY);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
}

export function getTodayUtcYmd(nowMs: number): string {
  const d = new Date(nowMs);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
}

/**
 * 严格日历日期校验（YYYY-MM-DD -> UTC 00:00:00Z 毫秒数），
 * 拦截诸如 2027-02-30 等会被 Date.parse 自动进位的非法日历日期。
 */
export function parseStrictUtcDateMs(raw: string): { ms: number | null; invalid: boolean } {
  const cleaned = raw.trim();
  if (!cleaned) return { ms: null, invalid: false };
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(cleaned);
  if (!m) return { ms: null, invalid: true };
  const y = Number(m[1]);
  const mo = Number(m[2]);
  const d = Number(m[3]);
  if (mo < 1 || mo > 12 || d < 1 || d > 31) return { ms: null, invalid: true };
  const ms = Date.UTC(y, mo - 1, d);
  const dt = new Date(ms);
  if (
    !Number.isFinite(ms) ||
    dt.getUTCFullYear() !== y ||
    dt.getUTCMonth() !== mo - 1 ||
    dt.getUTCDate() !== d
  ) {
    return { ms: null, invalid: true };
  }
  return { ms, invalid: false };
}

export interface CalculatorInput {
  renewPriceText: string;
  renewCurrency: string;
  billingCycle: BillingCycleKey;
  expireDate: string;
  askPriceText: string;
  quotedPremium?: number | null;
  fxRates: Record<string, number>;
  cycles?: BillingCycleOption[];
  nowMs: number;
}

export interface CalculatorResult {
  validRenew: boolean;
  renewNum: number | null;
  rate: number;
  cycleLabel: string;
  cycleDays: number;
  remainingDays: number | null;
  isExpired: boolean;
  isInvalidDate: boolean;
  capped: boolean;
  renewCny: number | null;
  residualCny: number | null;
  askNum: number | null;
  netPremiumCny: number | null;
  premiumRatioPct: number | null;
}

export function computeCalculatorResult(input: CalculatorInput): CalculatorResult {
  const cycles = input.cycles && input.cycles.length > 0 ? input.cycles : DEFAULT_CYCLES;
  const renewClean = input.renewPriceText.trim();
  const renewNum = Number(renewClean);
  const validRenew = renewClean !== "" && Number.isFinite(renewNum) && renewNum > 0;
  const rate = input.fxRates[input.renewCurrency] ?? 1;
  const cycleObj = cycles.find((c) => c.key === input.billingCycle) ?? DEFAULT_CYCLES[3];
  const cycleDays = cycleObj.days;

  let remainingDays: number | null = null;
  let effectiveRemainingMs: number | null = null;
  let isExpired = false;
  let isInvalidDate = false;
  let capped = false;
  const parsedDate = parseStrictUtcDateMs(input.expireDate);
  if (parsedDate.invalid) {
    isInvalidDate = true;
  } else if (parsedDate.ms !== null) {
    const expMs = parsedDate.ms;
    const diffMs = expMs - input.nowMs;
    if (diffMs < 0) {
      isExpired = true;
      remainingDays = diffMs / MS_PER_DAY;
    } else {
      const maxMs = cycleDays * 2 * MS_PER_DAY;
      if (diffMs > maxMs) {
        capped = true;
        effectiveRemainingMs = maxMs;
        remainingDays = cycleDays * 2;
      } else {
        effectiveRemainingMs = diffMs;
        remainingDays = diffMs / MS_PER_DAY;
      }
    }
  }

  const renewCny = validRenew ? mulRoundHalfUp(renewClean, rate, 2) : null;

  // 单次最终 ROUND_HALF_UP 精确分数计算：renew_price * fx_rate * remaining_ms / (cycle_days * 86_400_000)
  // 与后端 Python Fraction 单步舍入逐比特一致（杜绝任何中间除法误差）
  let residualCny: number | null = null;
  if (validRenew && effectiveRemainingMs !== null && !isExpired && !isInvalidDate) {
    const pRenewOrig = parseToScaledDecimal(renewClean);
    const pRate = parseToScaledDecimal(rate);
    const pCycle = parseToScaledDecimal(cycleDays);
    if (pRenewOrig && pRate && pCycle && pCycle.intVal > 0n) {
      const remMsBig = BigInt(Math.round(effectiveRemainingMs));
      const num = pRenewOrig.intVal * pRate.intVal * remMsBig * 10n ** BigInt(pCycle.scale);
      const den =
        BigInt(MS_PER_DAY) * pCycle.intVal * 10n ** BigInt(pRenewOrig.scale + pRate.scale);
      residualCny = roundBigIntRatioHalfUp(num, den, 2);
    }
  }

  const askClean = input.askPriceText.trim();
  const askRawNum = Number(askClean);
  const validAsk = askClean !== "" && Number.isFinite(askRawNum) && askRawNum >= 0;
  // 对用户输入总价先按精确十进制 ROUND_HALF_UP 归一到分（如 1.005 -> 1.01），再算净溢价与文案，保证完全自洽
  // 卖家按残值加溢价报价时，总价随剩余天数变化，不能沿用采集时的折算金额。
  const derived = input.quotedPremium != null && residualCny !== null
    ? subRoundHalfUp(residualCny, -input.quotedPremium, 2) : null;
  const askNum = validAsk ? roundHalfUp(askClean, 2) : derived != null && derived > 0 ? derived : null;
  const netPremiumCny =
    askNum !== null && residualCny !== null ? subRoundHalfUp(askNum, residualCny, 2) : null;
  const premiumRatioPct =
    netPremiumCny !== null && residualCny !== null && residualCny > 0
      ? mulRoundHalfUp(divRoundHalfUp(netPremiumCny, residualCny, 6), 100, 1)
      : null;

  return {
    validRenew,
    renewNum: validRenew ? renewNum : null,
    rate,
    cycleLabel: cycleObj.label,
    cycleDays,
    remainingDays,
    isExpired,
    isInvalidDate,
    capped,
    renewCny,
    residualCny,
    askNum,
    netPremiumCny,
    premiumRatioPct,
  };
}

export interface ListingCopyInput {
  skuText: string;
  renewCurrency: string;
  expireDate: string;
  nowMs: number;
  calc: CalculatorResult;
}

/** 生成标准挂单残值文案（原生兼容后端 parser.py 往返解析，含过期带明盘 ¥0 / ¥130 / ¥2026）。 */
export function buildListingCopyText({
  skuText,
  renewCurrency,
  expireDate,
  nowMs,
  calc,
}: ListingCopyInput): string {
  const cleanSkuText = skuText.trim() || "VPS 机器";
  const renewPart =
    calc.renewNum !== null ? ` ${calc.cycleLabel}${calc.renewNum}${renewCurrency}` : "";
  const expirePart = expireDate && !calc.isInvalidDate ? ` ${expireDate}到期` : "";
  let titleSuffix = "";
  if (calc.netPremiumCny !== null && calc.residualCny !== null) {
    const sign = calc.netPremiumCny >= 0 ? "+" : "-";
    titleSuffix = ` 剩余价值${sign}${formatFixedHalfUp(Math.abs(calc.netPremiumCny), 2)}元出`;
  } else if (calc.askNum !== null) {
    titleSuffix = ` 明盘${formatFixedHalfUp(calc.askNum, 2)}元出`;
  }

  const lines = [
    `【出】${cleanSkuText}${renewPart}${expirePart}${titleSuffix}`,
    `📅 交易日期：${getTodayUtcYmd(nowMs)}`,
    `💹 参考汇率：1${renewCurrency}≈${calc.rate}CNY`,
  ];
  if (calc.renewNum !== null) {
    lines.push(
      `💰 续费价格：${calc.renewNum}${renewCurrency}/${calc.cycleLabel}${
        calc.renewCny !== null ? `（约${formatFixedHalfUp(calc.renewCny, 2)}元）` : ""
      }`
    );
  }
  if (expireDate && !calc.isInvalidDate) {
    lines.push(
      `⏳ 到期日期：${expireDate}${
        calc.remainingDays !== null && !calc.isExpired
          ? `（剩余${formatFixedHalfUp(calc.remainingDays, 1)}天）`
          : calc.isExpired
            ? "（已过期）"
            : ""
      }`
    );
  }
  if (calc.residualCny !== null) {
    lines.push(`💎 剩余价值：${formatFixedHalfUp(calc.residualCny, 2)}元`);
  }
  if (calc.askNum !== null && calc.netPremiumCny !== null && calc.residualCny !== null) {
    const premFormatted =
      calc.netPremiumCny >= 0
        ? `+${formatFixedHalfUp(calc.netPremiumCny, 2)}`
        : formatFixedHalfUp(calc.netPremiumCny, 2);
    lines.push(`🧾 溢价/总价：${premFormatted}元/${formatFixedHalfUp(calc.askNum, 2)}元`);
  } else if (calc.askNum !== null) {
    lines.push(`🧾 明盘：¥${formatFixedHalfUp(calc.askNum, 2)}`);
  }
  return lines.join("\n");
}

from __future__ import annotations

import html
import json
import logging
import math
import re
import threading
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, field_validator

from app.admin_store import (
    MAX_AI_REFINE_RESPONSE_BYTES,
    build_ai_chat_payload,
    get_effective_ai_config,
    get_effective_vendor_catalog,
    post_ai_chat_completion,
)
from app.config import get_fx_rates

logger = logging.getLogger(__name__)

# 规则解析器版本号：调整词典或规则后递增，配合 reparse_existing_posts 重跑历史记录
PARSER_VERSION = "2026-12-04.3"
# 正则匹配最大输入文本长度上限，确保单帖匹配耗时有明确上界
MAX_REGEX_MATCH_TEXT_LEN = 4000

# 需要结合 VPS/交易上下文才能判定为商家的短英文/多义别名
AMBIGUOUS_SHORT_ALIASES = {"rn", "claw", "alice"}

# 严格要求出现主机/网络/VPS 交易词（严禁仅凭纯地名触发 VPS 判定）
SHORT_ALIAS_VPS_CONTEXT_RE = re.compile(
    r"(?:vps|小鸡|服务器|云服务器|机子|杜甫|独服|落地机|建站机|专线|三网|解锁|"
    r"cn2|9929|gia|cmin2|iij|bgp|软银|kvm|nat|epyc|ipv6|dc0?2|4刀|4u|10\.98|"
    r"原油|原邮|带邮|改邮|push|剩余价值|残值|续费|溢价|年付|季付|月付|机房|线路|带宽|流量)",
    re.IGNORECASE,
)

# 明确实物/非 VPS 商品防误判词
PHYSICAL_GOODS_RE = re.compile(
    r"(?:键盘|鼠标|耳机|显示器|显卡|内存条|固态硬盘|路由器|软路由|迷你主机|mini[\s_-]*pc|nuc|"
    r"自提|包邮|顺丰|快递|啤酒|朗姆酒|红酒|白酒|绘本|收纳|烤鸡|兑换券|手办|原版书)",
    re.IGNORECASE,
)

REACT_NATIVE_RE = re.compile(r"react[\s_-]*native", re.IGNORECASE)

VALID_ASSET_TYPES = {"vps", "non_vps"}
VALID_DIRECTIONS = {"sell", "buy", "unknown"}
VALID_PRICE_MODES = {"premium", "residual_plus", "total", "unknown"}
VALID_RENEW_CURRENCIES = {"CNY", "USD", "CAD", "EUR", "HKD", "JPY"}
VALID_BILLING_CYCLES = {"monthly", "quarterly", "semi_annual", "yearly", "biennial", "triennial"}
TRANSFER_TYPE_CANONICAL = {
    "原油": "原油",
    "原邮": "原油",
    "带原油": "原油",
    "带原邮": "原油",
    "改邮": "改邮",
    "改邮箱": "改邮",
    "push": "Push",
    "包push": "Push",
    "带号": "带号",
    "带账号": "带号",
    "整号": "带号",
    "出号": "带号",
}

_LLM_CLIENT_LOCK = threading.Lock()
_LLM_CLIENT: httpx.Client | None = None


def _get_llm_client() -> httpx.Client:
    global _LLM_CLIENT
    with _LLM_CLIENT_LOCK:
        if _LLM_CLIENT is None or _LLM_CLIENT.is_closed:
            _LLM_CLIENT = httpx.Client(
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return _LLM_CLIENT


def close_llm_client() -> None:
    """关闭并重置模块级 LLM httpx.Client 连接池。"""
    global _LLM_CLIENT
    with _LLM_CLIENT_LOCK:
        client = _LLM_CLIENT
        _LLM_CLIENT = None
    if client is not None and not client.is_closed:
        client.close()


def _sanitize_number(val: Any, min_val: float, max_val: float, allow_zero: bool = True) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    if not math.isfinite(fval):
        return None
    if allow_zero:
        if fval < min_val or fval > max_val:
            return None
    else:
        if fval <= min_val or fval > max_val:
            return None
    return round(fval, 2)


def _contains_illegal_pg_chars(val: str) -> bool:
    """PostgreSQL UTF-8 文本列严禁 NUL (\\x00) 与孤立 UTF-16 surrogate 字符。"""
    if "\x00" in val:
        return True
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in val)


def _sanitize_str(val: Any, max_len: int) -> str | None:
    if not isinstance(val, str):
        return None
    if _contains_illegal_pg_chars(val):
        return None
    cleaned = val.strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


class LLMRefineOutput(BaseModel):
    """对 LLM 返回的 JSON 做字段级强校验与安全截断，非法字段自动回退为 None 忽略。"""

    model_config = ConfigDict(extra="ignore")

    asset_type: str | None = None
    direction: str | None = None
    vendor: str | None = None
    sku_key: str | None = None
    sku_label: str | None = None
    price_mode: str | None = None
    renew_currency: str | None = None
    billing_cycle: str | None = None
    expire_date: str | None = None
    transfer_type: str | None = None
    ask_price_cny: float | None = None
    net_premium_cny: float | None = None
    renew_price: float | None = None

    @field_validator("asset_type", mode="before")
    @classmethod
    def _val_asset_type(cls, v: Any) -> str | None:
        if isinstance(v, str) and not _contains_illegal_pg_chars(v):
            norm = v.strip().lower()
            if norm in VALID_ASSET_TYPES:
                return norm
        return None

    @field_validator("direction", mode="before")
    @classmethod
    def _val_direction(cls, v: Any) -> str | None:
        if isinstance(v, str) and not _contains_illegal_pg_chars(v):
            norm = v.strip().lower()
            if norm in VALID_DIRECTIONS:
                return norm
        return None

    @field_validator("price_mode", mode="before")
    @classmethod
    def _val_price_mode(cls, v: Any) -> str | None:
        if isinstance(v, str) and not _contains_illegal_pg_chars(v):
            norm = v.strip().lower()
            if norm in VALID_PRICE_MODES:
                return norm
        return None

    @field_validator("renew_currency", mode="before")
    @classmethod
    def _val_renew_currency(cls, v: Any) -> str | None:
        if isinstance(v, str) and not _contains_illegal_pg_chars(v):
            norm = v.strip().upper()
            if norm in VALID_RENEW_CURRENCIES:
                return norm
        return None

    @field_validator("billing_cycle", mode="before")
    @classmethod
    def _val_billing_cycle(cls, v: Any) -> str | None:
        if isinstance(v, str) and not _contains_illegal_pg_chars(v):
            norm = v.strip().lower()
            if norm in VALID_BILLING_CYCLES:
                return norm
        return None

    @field_validator("vendor", mode="before")
    @classmethod
    def _val_vendor(cls, v: Any) -> str | None:
        return _sanitize_str(v, 64)

    @field_validator("sku_key", mode="before")
    @classmethod
    def _val_sku_key(cls, v: Any) -> str | None:
        return _sanitize_str(v, 128)

    @field_validator("sku_label", mode="before")
    @classmethod
    def _val_sku_label(cls, v: Any) -> str | None:
        return _sanitize_str(v, 160)

    @field_validator("expire_date", mode="before")
    @classmethod
    def _val_expire_date(cls, v: Any) -> str | None:
        if not isinstance(v, str) or _contains_illegal_pg_chars(v):
            return None
        cleaned = v.strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
            return None
        try:
            datetime.strptime(cleaned, "%Y-%m-%d")
        except ValueError:
            return None
        return cleaned

    @field_validator("transfer_type", mode="before")
    @classmethod
    def _val_transfer_type(cls, v: Any) -> str | None:
        if not isinstance(v, str) or _contains_illegal_pg_chars(v):
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        tokens = [t.strip() for t in re.split(r"[/、,+\s]+", cleaned) if t.strip()]
        normalized: list[str] = []
        for tok in tokens:
            mapped = TRANSFER_TYPE_CANONICAL.get(tok.lower()) or TRANSFER_TYPE_CANONICAL.get(tok)
            if mapped and mapped not in normalized:
                normalized.append(mapped)
        if not normalized:
            return None
        return "/".join(normalized)[:64]

    @field_validator("ask_price_cny", mode="before")
    @classmethod
    def _val_ask_price(cls, v: Any) -> float | None:
        return _sanitize_number(v, 0.0, 100000.0, allow_zero=True)

    @field_validator("net_premium_cny", mode="before")
    @classmethod
    def _val_net_premium(cls, v: Any) -> float | None:
        return _sanitize_number(v, -50000.0, 100000.0, allow_zero=True)

    @field_validator("renew_price", mode="before")
    @classmethod
    def _val_renew_price(cls, v: Any) -> float | None:
        return _sanitize_number(v, 0.0, 50000.0, allow_zero=False)

CYCLE_DAYS = {
    "monthly": 30.0,
    "quarterly": 90.0,
    "semi_annual": 180.0,
    "yearly": 365.0,
    "biennial": 730.0,
    "triennial": 1095.0,
}

CURRENCY_ALIASES = {
    "cny": "CNY",
    "rmb": "CNY",
    "r": "CNY",
    "元": "CNY",
    "块": "CNY",
    "¥": "CNY",
    "￥": "CNY",
    "usd": "USD",
    "u": "USD",
    "刀": "USD",
    "美元": "USD",
    "美刀": "USD",
    "$": "USD",
    "cad": "CAD",
    "加元": "CAD",
    "加币": "CAD",
    "c$": "CAD",
    "eur": "EUR",
    "欧": "EUR",
    "欧元": "EUR",
    "€": "EUR",
    "hkd": "HKD",
    "港币": "HKD",
    "港元": "HKD",
    "hk$": "HKD",
    "jpy": "JPY",
    "日元": "JPY",
    "円": "JPY",
}

VPS_HINT_KEYWORDS = [
    "vps",
    "小鸡",
    "鸡",
    "cn2",
    "gia",
    "9929",
    "cmin2",
    "iij",
    "bgp",
    "软银",
    "nat",
    "kvm",
    "原油",
    "改邮",
    "push",
    "剩余价值",
    "残值",
    "续费",
    "溢价",
    "年付",
    "季付",
    "月付",
    "美西",
    "洛杉矶",
    "圣何塞",
    "新加坡",
    "东京",
    "大阪",
    "香港",
    "lax",
    "tyo",
    "hkg",
    "sjc",
]

STRONG_NON_VPS_TITLE_RE = re.compile(
    r"(?:苹果余额|apple\s*余额|礼品卡|gift\s*card|itunes|1password|1p家庭|家庭组|家庭车|拼车|合租|车位|"
    r"netflix|奈飞|spotify|youtube|油管会员|chatgpt|claude\s*pro|cursor|gemini|emby|域名|\.com域名|"
    r"esim|手机卡|实体卡|流量卡|保号卡|giffgaff|google\s*voice|gv号|steam|京东e卡|路由器|内存条|显卡|pt站|邀请码)",
    re.IGNORECASE,
)

TRADE_ACTION_RE = re.compile(
    r"(?:^[\s【\[\(（]*(?:出|收|卖|求|求购|蹲|转|转让|收个|出个|收台|出台|诚收|慢出|明盘|打包出))|"
    r"(?:(?:溢价|剩余价值|残值|明盘|一口价|包push|带原油|出掉|收一台|出一台|求一台))",
    re.IGNORECASE,
)

SELL_TITLE_RE = re.compile(
    r"(?:^[\s【\[\(（]*(?:出|卖|转|转让|慢出|急出|打包出|明盘出|出台|出个|出一台|出几台))|"
    r"(?:(?:明盘|一口价|剩余价值|残值|溢价)\s*[+\-]?\s*\d+[^\n]{0,8}出)|"
    r"(?:[+\-]?\d+(?:\.\d+)?\s*(?:元|r|rmb|刀|u)?\s*(?:出|出个|出台|出一台|包push))|"
    r"(?:(?:带原油|包push|改邮)[^\n]{0,12}出)|"
    r"(?:\b出\b|出售|转让|甩卖|出手|出掉|清退)",
    re.IGNORECASE,
)

BUY_TITLE_RE = re.compile(
    r"(?:^[\s【\[\(（]*(?:收|求|求购|蹲|诚收|高价收|收台|收个|收一台|求一台|求收))|"
    r"(?:(?:溢价|剩余价值|残值)\s*[+\-]?\s*\d+[^\n]{0,8}收)|"
    r"(?:求购|诚心收|蹲一台|蹲个|收一台|高价收)",
    re.IGNORECASE,
)


def load_vendor_catalog(
    db_path: Path | None = None,
    include_disabled: bool = False,
) -> dict[str, Any]:
    return get_effective_vendor_catalog(db_path=db_path, include_disabled=include_disabled)


def get_registered_sku_catalog(db_path: Path | None = None) -> dict[str, dict[str, str]]:
    """返回当前生效词典中已启用的所有具体 SKU 映射：sku_key -> {vendor, vendor_id, label, region}。"""
    catalog = load_vendor_catalog(db_path=db_path, include_disabled=False)
    mapping: dict[str, dict[str, str]] = {}
    for vendor in catalog.get("vendors", []):
        vid = str(vendor["id"])
        vname = str(vendor["name"])
        for sku in vendor.get("skus", []):
            sk = str(sku["sku_key"])
            if sk and sk != "unknown" and not sk.endswith(":general"):
                mapping[sk] = {
                    "vendor": vname,
                    "vendor_id": vid,
                    "label": str(sku.get("label") or sk),
                    "region": str(sku.get("region") or ""),
                }
    return mapping


def get_registered_vendor_map(db_path: Path | None = None) -> dict[str, tuple[str, str]]:
    """返回当前生效词典中已启用商家小写名/ID -> (vendor_id, vendor_name) 映射。"""
    catalog = load_vendor_catalog(db_path=db_path, include_disabled=False)
    mapping: dict[str, tuple[str, str]] = {}
    for vendor in catalog.get("vendors", []):
        vid = str(vendor["id"])
        vname = str(vendor["name"])
        mapping[vname.lower()] = (vid, vname)
        mapping[vid.lower()] = (vid, vname)
    return mapping


def is_registered_concrete_sku(
    sku_key: str | None,
    vendor: str | None = None,
    db_path: Path | None = None,
) -> bool:
    """
    判断 sku_key 是否为当前生效词典中已注册的具体非 :general SKU。
    若传入 vendor，则同时校验 vendor 与该 SKU 在目录中的归属商家一致。
    """
    if not sku_key or sku_key == "unknown" or sku_key.endswith(":general"):
        return False
    meta = get_registered_sku_catalog(db_path=db_path).get(sku_key)
    if meta is None:
        return False
    if vendor is not None and vendor != meta["vendor"]:
        return False
    return True


def _normalize_llm_vendor_sku(merged: dict[str, Any], db_path: Path | None = None) -> None:
    """
    用当前生效词典约束 LLM 返回的 (vendor, sku_key) 并统一收敛 region：
    - 非目录臆造的 sku_key 降级为 <vendor_id>:general（若商家在目录中）或 unknown；
    - 合法目录 sku_key 若与 vendor 冲突，按商家降级为 general 或补全标准商家名；
    - 统一收尾计算 region：仅当 asset_type == "vps" 且为已注册具体 SKU 时取目录标准 region，
      其余所有降级/非 VPS 分支（unknown / *:general / non_vps）一律清空为 None。
    """
    sku_catalog = get_registered_sku_catalog(db_path=db_path)
    vendor_map = get_registered_vendor_map(db_path=db_path)

    if merged.get("asset_type") == "non_vps":
        merged["vendor"] = "NonVPS"
        merged["sku_key"] = "non_vps"
        merged["sku_label"] = "非 VPS 交易"
    else:
        raw_vendor = str(merged.get("vendor") or "").strip()
        raw_sku = str(merged.get("sku_key") or "").strip()

        vendor_entry = vendor_map.get(raw_vendor.lower()) if raw_vendor else None
        if vendor_entry is not None:
            merged["vendor"] = vendor_entry[1]

        if not raw_sku or raw_sku == "unknown" or raw_sku.endswith(":general"):
            if vendor_entry is not None and raw_sku.endswith(":general"):
                merged["sku_key"] = f"{vendor_entry[0]}:general"
                merged["sku_label"] = f"{vendor_entry[1]} 通用机型"
            elif vendor_entry is not None and (not raw_sku):
                merged["sku_key"] = f"{vendor_entry[0]}:general"
                merged["sku_label"] = f"{vendor_entry[1]} 通用机型"
            else:
                merged["sku_key"] = "unknown"
                merged["sku_label"] = "未知机型"
        else:
            sku_meta = sku_catalog.get(raw_sku)
            if sku_meta is not None:
                if vendor_entry is None or vendor_entry[1] == sku_meta["vendor"]:
                    merged["vendor"] = sku_meta["vendor"]
                    merged["sku_key"] = raw_sku
                    merged["sku_label"] = sku_meta["label"]
                else:
                    # vendor 与目录内 sku_key 归属冲突，降级为目标商家的 general，避免跨商家错配
                    merged["sku_key"] = f"{vendor_entry[0]}:general"
                    merged["sku_label"] = f"{vendor_entry[1]} 通用机型"
            elif vendor_entry is not None:
                # sku_key 不在目录中：降级为 <vendor_id>:general
                merged["sku_key"] = f"{vendor_entry[0]}:general"
                merged["sku_label"] = f"{vendor_entry[1]} 通用机型"
            else:
                merged["vendor"] = "Unknown"
                merged["sku_key"] = "unknown"
                merged["sku_label"] = "未知机型"

    final_sku = merged.get("sku_key")
    final_vendor = merged.get("vendor")
    if merged.get("asset_type") == "vps" and is_registered_concrete_sku(
        final_sku, vendor=final_vendor, db_path=db_path
    ):
        sku_meta = sku_catalog[str(final_sku)]
        merged["region"] = sku_meta["region"] or None
    else:
        merged["region"] = None


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_iso_datetime(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return datetime.now(timezone.utc)


def _normalize_currency(token: str | None, default: str = "CNY") -> str:
    if not token:
        return default
    t = token.strip().lower()
    return CURRENCY_ALIASES.get(t, default)


def _to_cny(amount: float, currency: str) -> float:
    rates = get_fx_rates()
    rate = rates.get(currency.upper(), 1.0)
    return round(amount * rate, 2)


@lru_cache(maxsize=1024)
def _compile_ignorecase_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def _alias_matches(text: str, alias: str) -> bool:
    alias_l = alias.lower()
    if any("\u4e00" <= ch <= "\u9fff" for ch in alias_l):
        return alias_l in text
    pattern = r"(?<![a-z0-9])" + re.escape(alias_l) + r"(?![a-z0-9])"
    return bool(_compile_ignorecase_regex(pattern).search(text))


def _vendor_matches_text(target_text: str, title_l: str, full_l: str, vendor: dict[str, Any]) -> bool:
    aliases = vendor.get("aliases", [])
    # 1. 优先匹配无歧义别名
    for alias in aliases:
        alias_l = alias.lower()
        if alias_l in AMBIGUOUS_SHORT_ALIASES:
            continue
        if _alias_matches(target_text, alias):
            return True

    # 2. 对短/多义英文别名（如 rn / claw / alice）要求具备明确的 VPS/主机交易语境，排除实物与非 VPS 词
    for alias in aliases:
        alias_l = alias.lower()
        if alias_l not in AMBIGUOUS_SHORT_ALIASES:
            continue
        if not _alias_matches(target_text, alias):
            continue
        if STRONG_NON_VPS_TITLE_RE.search(title_l) or PHYSICAL_GOODS_RE.search(full_l):
            continue
        if alias_l == "rn" and REACT_NATIVE_RE.search(full_l):
            continue
        if SHORT_ALIAS_VPS_CONTEXT_RE.search(full_l):
            return True

    return False


def _safe_regex_search(pattern: str, text: str) -> bool:
    try:
        return bool(_compile_ignorecase_regex(pattern).search(text[:MAX_REGEX_MATCH_TEXT_LEN]))
    except re.error:
        return False


def _match_vendor_and_sku(
    title: str,
    description: str,
    db_path: Path | None = None,
) -> tuple[str, str, str, str, dict[str, Any] | None, float]:
    catalog = load_vendor_catalog(db_path=db_path, include_disabled=False)
    title_l = title[:MAX_REGEX_MATCH_TEXT_LEN].lower()
    full_l = f"{title}\n{description}"[:MAX_REGEX_MATCH_TEXT_LEN].lower()

    matched_vendor: dict[str, Any] | None = None
    # 优先标题命中商家别名，其次全文
    for target_text in (title_l, full_l):
        for vendor in catalog["vendors"]:
            if _vendor_matches_text(target_text, title_l, full_l, vendor):
                matched_vendor = vendor
                break
        if matched_vendor:
            break

    def match_sku_in_vendor(vendor: dict[str, Any], target_text: str) -> dict[str, Any] | None:
        for sku in vendor.get("skus", []):
            neg_hit = any(_safe_regex_search(neg, target_text) for neg in sku.get("negative_patterns", []))
            if neg_hit:
                continue
            if any(_safe_regex_search(pat, target_text) for pat in sku.get("patterns", [])):
                return sku
        return None

    # 1. 若已命中商家，先在标题中找 SKU，再在全文中找 SKU
    if matched_vendor is not None:
        for target_text, conf in ((title_l, 0.92), (full_l, 0.86)):
            sku = match_sku_in_vendor(matched_vendor, target_text)
            if sku:
                return (
                    matched_vendor["name"],
                    sku["sku_key"],
                    sku["label"],
                    sku.get("region", ""),
                    sku,
                    conf,
                )
        # 命中商家但未识别到具体 SKU
        vid = matched_vendor["id"]
        vname = matched_vendor["name"]
        return vname, f"{vid}:general", f"{vname} 通用机型", "", None, 0.68

    # 2. 未写商家名但直接写了高辨识度独占 SKU（standalone_patterns 已移除裸泛词，排除非 VPS/实物词即可放行）
    if not STRONG_NON_VPS_TITLE_RE.search(title_l) and not PHYSICAL_GOODS_RE.search(full_l):
        for vendor in catalog["vendors"]:
            for sku in vendor.get("skus", []):
                standalone_patterns = sku.get("standalone_patterns") or []
                if not standalone_patterns:
                    continue
                neg_hit = any(_safe_regex_search(neg, title_l) for neg in sku.get("negative_patterns", []))
                if neg_hit:
                    continue
                if any(_safe_regex_search(pat, title_l) for pat in standalone_patterns):
                    return (
                        vendor["name"],
                        sku["sku_key"],
                        sku["label"],
                        sku.get("region", ""),
                        sku,
                        0.85,
                    )

    return "Unknown", "unknown", "未知机型", "", None, 0.35


def _detect_direction(title: str, description: str) -> str:
    t = title.strip()
    # 先看标题最前端标签，如 【出】 / [收] / 出 / 收
    head_buy = re.match(r"^[\s【\[\(（]*(?:收|求|求购|蹲|诚收|高价收)", t)
    head_sell = re.match(r"^[\s【\[\(（]*(?:出|卖|转|转让|慢出|急出|明盘出|打包出)", t)
    if head_buy and not head_sell:
        return "buy"
    if head_sell and not head_buy:
        return "sell"

    has_buy = bool(BUY_TITLE_RE.search(t))
    has_sell = bool(SELL_TITLE_RE.search(t))
    if has_sell and not has_buy:
        return "sell"
    if has_buy and not has_sell:
        return "buy"

    # 标题同时出现收/出或均未命中时，检查简介前 120 字符
    snippet = description[:120]
    b2 = bool(BUY_TITLE_RE.search(snippet))
    s2 = bool(SELL_TITLE_RE.search(snippet))
    if s2 and not b2:
        return "sell"
    if b2 and not s2:
        return "buy"
    if has_sell:
        return "sell"
    if has_buy:
        return "buy"
    return "unknown"


def _detect_transfer_type(text: str) -> str:
    t = text.lower()
    tags: list[str] = []
    if any(k in t for k in ("原油", "原邮", "带原邮", "带原油")):
        tags.append("原油")
    if any(k in t for k in ("改邮", "改邮箱")):
        tags.append("改邮")
    if "push" in t:
        tags.append("Push")
    if any(k in t for k in ("带账号", "整号", "出号", "带号")):
        tags.append("带号")
    return "/".join(tags)


def _detect_asset_type(
    title: str,
    description: str,
    vendor: str,
    db_path: Path | None = None,
) -> str:
    catalog = load_vendor_catalog(db_path=db_path, include_disabled=False)
    title_l = title.lower()
    full_l = f"{title}\n{description}".lower()

    # 标题明确是非 VPS 资产且无已知 VPS 商家
    if vendor == "Unknown" and STRONG_NON_VPS_TITLE_RE.search(title_l):
        return "non_vps"

    # 明确实物/普通商品且缺乏主机/网络 VPS 语境时，绝不因纯地名等泛词判为 VPS
    if vendor == "Unknown" and PHYSICAL_GOODS_RE.search(full_l) and not SHORT_ALIAS_VPS_CONTEXT_RE.search(full_l):
        return "unknown"

    # 命中已知 VPS 商家，但还要防止如 "搬瓦工优惠码" / "域名" 被误抓；通常商家明确即为 VPS
    if vendor != "Unknown":
        if re.search(r"(?:拼车|合租|车位|礼品卡|苹果余额|1password|域名)", title_l):
            return "non_vps"
        return "vps"

    non_vps_hits = sum(1 for kw in catalog.get("non_vps_keywords", []) if kw in full_l)
    vps_hits = sum(1 for kw in VPS_HINT_KEYWORDS if kw in full_l)

    if non_vps_hits > 0 and vps_hits == 0:
        return "non_vps"
    if non_vps_hits >= 2 and vps_hits <= 1:
        return "non_vps"
    if vps_hits >= 2:
        return "vps"
    if non_vps_hits > 0:
        return "non_vps"
    return "unknown"


def _extract_renew_info(text: str) -> tuple[float | None, str | None, str | None]:
    cycle_map = {
        "年": "yearly",
        "yr": "yearly",
        "year": "yearly",
        "yearly": "yearly",
        "季": "quarterly",
        "quarter": "quarterly",
        "quarterly": "quarterly",
        "半年": "semi_annual",
        "月": "monthly",
        "mo": "monthly",
        "month": "monthly",
        "monthly": "monthly",
        "三年": "triennial",
        "两年": "biennial",
    }

    # 模式1: 年付 39.9 刀 / 季付28.88u / 续费 49.9 USD/年
    patterns = [
        re.compile(
            r"(?:续费|年付|季付|月付|半年付|三年付)\s*[:：]?\s*(?:(\$|¥|￥|€|c\$|hk\$))?\s*(\d+(?:\.\d{1,2})?)\s*"
            r"(usd|cad|eur|hkd|jpy|cny|rmb|加元|加币|美元|美刀|刀|欧元|欧|港币|港元|日元|元|u)?\s*(?:/\s*(年|月|季|yr|year|mo|month))?",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:(\$|¥|￥|€|c\$|hk\$))?\s*(\d+(?:\.\d{1,2})?)\s*"
            r"(usd|cad|eur|hkd|jpy|cny|rmb|加元|加币|美元|美刀|刀|欧元|欧|港币|港元|日元|u)\s*/\s*(年|月|季|半年|yr|year|mo|month|quarter)",
            re.IGNORECASE,
        ),
    ]

    for idx, pat in enumerate(patterns):
        m = pat.search(text)
        if not m:
            continue
        full_match = m.group(0).lower()
        prefix_cur = m.group(1)
        amount = float(m.group(2))
        suffix_cur = m.group(3)
        cycle_tok = m.group(4)

        if amount <= 0 or amount > 50000:
            continue

        currency = _normalize_currency(prefix_cur or suffix_cur, default="USD" if "刀" in full_match else "CNY")
        # 若前缀是 "年付/季付/月付"
        billing_cycle = None
        if cycle_tok:
            billing_cycle = cycle_map.get(cycle_tok.lower())
        if not billing_cycle:
            if "三年付" in full_match:
                billing_cycle = "triennial"
            elif "半年付" in full_match:
                billing_cycle = "semi_annual"
            elif "年付" in full_match:
                billing_cycle = "yearly"
            elif "季付" in full_match:
                billing_cycle = "quarterly"
            elif "月付" in full_match:
                billing_cycle = "monthly"
            elif idx == 0 and "续费" in full_match:
                billing_cycle = "yearly"
        return amount, currency, billing_cycle

    return None, None, None


def _extract_expire_date(text: str, pub_dt: datetime) -> str | None:
    # 1. 优先匹配带明确「到期 / 有效期 / exp」语义的完整日期，避免误捕「交易日期」
    explicit_patterns = [
        re.compile(
            r"(202\d)\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?\s*(?:到期|截止)",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:到期(?:时间|日期)?|有效期至?|exp(?:ire)?s?)\s*[:：]?\s*"
            r"(202\d)\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?",
            re.IGNORECASE,
        ),
    ]
    for pat in explicit_patterns:
        m = pat.search(text)
        if m:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                return datetime(year, month, day, tzinfo=timezone.utc).strftime("%Y-%m-%d")
            except ValueError:
                pass

    # 2. 剩余天数（如 剩余天数：172天 或 剩余 180 天）
    m_days = re.search(r"剩余(?:天数)?\s*[:：]?\s*(\d{1,4})\s*天", text)
    if m_days:
        days = int(m_days.group(1))
        if 1 <= days <= 1100:
            return (pub_dt + timedelta(days=days)).strftime("%Y-%m-%d")

    # 3. 明年/今年 + 月日形式：明年11月7号到期 / 12.30号到期 / 到期 8月15日
    m2 = re.search(
        r"(?:到期(?:时间|日期)?\s*[:：]?\s*(明年)?\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?|"
        r"(明年)?\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?\s*到期)",
        text,
        re.IGNORECASE,
    )
    if m2:
        is_next_year = bool(m2.group(1) or m2.group(4))
        month = int(m2.group(2) or m2.group(5))
        day = int(m2.group(3) or m2.group(6))
        year = pub_dt.year + (1 if is_next_year else 0)
        try:
            candidate = datetime(year, month, day, tzinfo=timezone.utc)
            if not is_next_year and candidate < pub_dt - timedelta(days=5):
                candidate = datetime(year + 1, month, day, tzinfo=timezone.utc)
            return candidate.strftime("%Y-%m-%d")
        except ValueError:
            pass

    # 4. 兜底匹配普通完整日期（跳过紧跟在「交易日期」后的日期，并过滤早于 pub_dt - 3 天的过去日期）
    cleaned = re.sub(r"交易日期\s*[:：]?\s*202\d\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*[日号]?", " ", text)
    min_allowed_dt = pub_dt - timedelta(days=3)
    for m_fallback in re.finditer(
        r"(202\d)\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?",
        cleaned,
    ):
        year, month, day = int(m_fallback.group(1)), int(m_fallback.group(2)), int(m_fallback.group(3))
        try:
            cand_dt = datetime(year, month, day, tzinfo=timezone.utc)
        except ValueError:
            continue
        if cand_dt < min_allowed_dt:
            continue
        return cand_dt.strftime("%Y-%m-%d")

    return None


def _extract_pricing(
    title: str,
    description: str,
    pub_dt: datetime,
    sku_info: dict[str, Any] | None,
) -> dict[str, Any]:
    full_text = f"{title}\n{description}"
    renew_price, renew_currency, billing_cycle = _extract_renew_info(full_text)
    expire_date = _extract_expire_date(full_text, pub_dt)

    # 若未显式提取续费价，但命中带默认续费信息的知名 SKU 且有到期日，则用 SKU 默认续费信息辅助折算
    used_default_renew = False
    if renew_price is None and sku_info and sku_info.get("default_renew_price"):
        renew_price = float(sku_info["default_renew_price"])
        renew_currency = sku_info.get("default_renew_currency", "USD")
        billing_cycle = sku_info.get("default_billing_cycle", "yearly")
        used_default_renew = True
    elif renew_price is not None and not billing_cycle:
        billing_cycle = (sku_info or {}).get("default_billing_cycle") or "yearly"

    residual_value_cny: float | None = None
    if renew_price and renew_currency and billing_cycle and expire_date:
        cycle_days = CYCLE_DAYS.get(billing_cycle, 365.0)
        try:
            exp_dt = datetime.strptime(expire_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if exp_dt < pub_dt:
                residual_value_cny = None
            else:
                remaining_days = (exp_dt - pub_dt).total_seconds() / 86400.0
                # 防止异常远期日期导致离谱折算
                remaining_days = min(remaining_days, cycle_days * 2.0)
                renew_cny = _to_cny(renew_price, renew_currency)
                residual_value_cny = round(renew_cny * (remaining_days / cycle_days), 2)
        except ValueError:
            residual_value_cny = None

    price_mode = "unknown"
    ask_price_cny: float | None = None
    net_premium_cny: float | None = None

    # 0. NodeSeek 常见「剩余价值计算器」标准输出模板
    # 例如：剩余价值：125.47元 ... 溢价/总价：1100.00元/1225.47元
    m_calc_res = re.search(r"剩余价值\s*[:：]\s*(\d+(?:\.\d{1,2})?)\s*元", full_text)
    if m_calc_res:
        residual_value_cny = round(float(m_calc_res.group(1)), 2)

    m_calc_pair = re.search(
        r"溢价\s*/\s*总价\s*[:：]\s*([+\-]?\d+(?:\.\d{1,2})?)\s*元?\s*/\s*(\d+(?:\.\d{1,2})?)\s*元?",
        full_text,
    )
    if m_calc_pair:
        net_premium_cny = round(float(m_calc_pair.group(1)), 2)
        ask_price_cny = round(float(m_calc_pair.group(2)), 2)
        return {
            "price_mode": "residual_plus",
            "ask_price_cny": ask_price_cny,
            "renew_price": None if (used_default_renew and residual_value_cny is None) else renew_price,
            "renew_currency": None if (used_default_renew and residual_value_cny is None) else renew_currency,
            "billing_cycle": None if (used_default_renew and residual_value_cny is None) else billing_cycle,
            "expire_date": expire_date,
            "residual_value_cny": residual_value_cny,
            "net_premium_cny": net_premium_cny,
        }

    # 1. 剩余价值 +/- 溢价模式（支持 剩余价值+120 / 残值加80 / 剩余价值-20 / 剩余价值平出）
    res_plus_re = re.compile(
        r"(?:剩余价值|残值|剩值)\s*(?:(\+|加|溢价|\-|减|折价)\s*(?:(\$|¥|￥|€))?\s*(\d+(?:\.\d{1,2})?)\s*"
        r"(usd|cad|eur|hkd|jpy|cny|rmb|元|块|刀|u|r)?|(平出|原价|出|收|包push))",
        re.IGNORECASE,
    )
    m_res = res_plus_re.search(full_text)
    if m_res:
        price_mode = "residual_plus"
        if m_res.group(1) and m_res.group(3):
            sign_tok = m_res.group(1)
            amt = float(m_res.group(3))
            cur = _normalize_currency(m_res.group(2) or m_res.group(4), default="CNY")
            delta_cny = _to_cny(amt, cur)
            if sign_tok in {"-", "减", "折价"}:
                delta_cny = -delta_cny
            net_premium_cny = round(delta_cny, 2)
        else:
            net_premium_cny = 0.0
        if residual_value_cny is not None:
            ask_price_cny = round(residual_value_cny + net_premium_cny, 2)
        return {
            "price_mode": price_mode,
            "ask_price_cny": ask_price_cny,
            "renew_price": None if (used_default_renew and residual_value_cny is None) else renew_price,
            "renew_currency": None if (used_default_renew and residual_value_cny is None) else renew_currency,
            "billing_cycle": None if (used_default_renew and residual_value_cny is None) else billing_cycle,
            "expire_date": expire_date,
            "residual_value_cny": residual_value_cny,
            "net_premium_cny": net_premium_cny,
        }

    # 2. 纯溢价 / 折价 / 原价模式
    prem_re = re.compile(
        r"(溢价|加价|折价|立减)\s*[:：]?\s*(?:(\$|¥|￥|€))?\s*(\d+(?:\.\d{1,2})?)\s*"
        r"(usd|cad|eur|hkd|jpy|cny|rmb|元|块|刀|u|r)?",
        re.IGNORECASE,
    )
    m_prem = prem_re.search(full_text)
    if m_prem:
        price_mode = "premium"
        kw = m_prem.group(1)
        amt = float(m_prem.group(3))
        cur = _normalize_currency(m_prem.group(2) or m_prem.group(4), default="CNY")
        prem_cny = _to_cny(amt, cur)
        if kw in {"折价", "立减"}:
            prem_cny = -prem_cny
        net_premium_cny = round(prem_cny, 2)
        if residual_value_cny is not None:
            ask_price_cny = round(residual_value_cny + net_premium_cny, 2)
        return {
            "price_mode": price_mode,
            "ask_price_cny": ask_price_cny,
            "renew_price": None if (used_default_renew and residual_value_cny is None) else renew_price,
            "renew_currency": None if (used_default_renew and residual_value_cny is None) else renew_currency,
            "billing_cycle": None if (used_default_renew and residual_value_cny is None) else billing_cycle,
            "expire_date": expire_date,
            "residual_value_cny": residual_value_cny,
            "net_premium_cny": net_premium_cny,
        }

    if re.search(r"(?:原价出|平价出|原价转|原价收|不溢价|零溢价)", full_text):
        price_mode = "premium"
        net_premium_cny = 0.0
        if residual_value_cny is not None:
            ask_price_cny = residual_value_cny
        return {
            "price_mode": price_mode,
            "ask_price_cny": ask_price_cny,
            "renew_price": None if (used_default_renew and residual_value_cny is None) else renew_price,
            "renew_currency": None if (used_default_renew and residual_value_cny is None) else renew_currency,
            "billing_cycle": None if (used_default_renew and residual_value_cny is None) else billing_cycle,
            "expire_date": expire_date,
            "residual_value_cny": residual_value_cny,
            "net_premium_cny": net_premium_cny,
        }

    # 3. 一口总价模式（先看明盘/一口价/总价，再看明确的货币金额）
    # 剔除续费价片段（如 年付39.9刀 / 39.9u/年）以免把续费价当成一口价
    renew_strip_re = re.compile(
        r"(?:(?:续费|年付|季付|月付|半年付)\s*[:：]?\s*(?:\$|¥|￥|€|c\$|hk\$)?\s*\d+(?:\.\d{1,2})?\s*"
        r"(?:usd|cad|eur|hkd|jpy|cny|rmb|刀|u|元|欧|加元|加币)?(?:/[年月季])?|"
        r"(?:\$|¥|￥|€|c\$|hk\$)?\s*\d+(?:\.\d{1,2})?\s*(?:usd|cad|eur|hkd|jpy|cny|rmb|刀|u|元|欧|加元|加币)\s*/\s*(?:年|月|季|半年|yr|year|mo|month))",
        re.IGNORECASE,
    )
    sanitized_title = renew_strip_re.sub(" ", title)
    sanitized_full = renew_strip_re.sub(" ", full_text)

    total_patterns = [
        re.compile(
            r"(?:明盘|一口价|总价|打包价|价格|预算|心理价)\s*[:：]?\s*(?:(\$|¥|￥|€|c\$|hk\$))?\s*(\d+(?:\.\d{1,2})?)\s*"
            r"(usd|cad|eur|hkd|jpy|cny|rmb|加元|加币|美元|刀|欧元|欧|港币|元|块|u|r)?",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:(¥|￥|\$|€|c\$|hk\$))\s*(\d+(?:\.\d{1,2})?)\s*(?:元|块|r|rmb|出|收|卖|转)?",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?<![a-z0-9.])(\d{2,5}(?:\.\d{1,2})?)\s*(rmb|cny|元|块|r|usd|cad|eur|hkd|加元|加币|刀|u)(?![a-z0-9/])",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?<![a-z0-9.])(\d{2,5}(?:\.\d{1,2})?)\s*(?:出|收|包push|带原油|改邮)",
            re.IGNORECASE,
        ),
    ]

    for candidate_text in (sanitized_title, sanitized_full):
        for idx, pat in enumerate(total_patterns):
            for m in pat.finditer(candidate_text):
                if idx == 0:
                    cur_raw = m.group(1) or m.group(3)
                    amt = float(m.group(2))
                elif idx == 1:
                    cur_raw = m.group(1)
                    amt = float(m.group(2))
                elif idx == 2:
                    amt = float(m.group(1))
                    cur_raw = m.group(2)
                else:
                    amt = float(m.group(1))
                    cur_raw = "CNY"

                # 过滤年份（如 2025/2026/2027）与明显不合理数字（如 9929 / 2222 等路线/端口号）
                if amt in {9929, 2222, 4837, 163, 4134, 2024, 2025, 2026, 2027, 2028}:
                    continue
                if amt < 5 or amt > 30000:
                    continue

                cur = _normalize_currency(cur_raw, default="CNY")
                ask_price_cny = _to_cny(amt, cur)
                price_mode = "total"
                if residual_value_cny is not None:
                    net_premium_cny = round(ask_price_cny - residual_value_cny, 2)
                return {
                    "price_mode": price_mode,
                    "ask_price_cny": ask_price_cny,
                    "renew_price": None if (used_default_renew and residual_value_cny is None) else renew_price,
                    "renew_currency": None if (used_default_renew and residual_value_cny is None) else renew_currency,
                    "billing_cycle": None if (used_default_renew and residual_value_cny is None) else billing_cycle,
                    "expire_date": expire_date,
                    "residual_value_cny": residual_value_cny,
                    "net_premium_cny": net_premium_cny,
                }

    return {
        "price_mode": price_mode,
        "ask_price_cny": ask_price_cny,
        "renew_price": None if (used_default_renew and residual_value_cny is None) else renew_price,
        "renew_currency": None if (used_default_renew and residual_value_cny is None) else renew_currency,
        "billing_cycle": None if (used_default_renew and residual_value_cny is None) else billing_cycle,
        "expire_date": expire_date,
        "residual_value_cny": residual_value_cny,
        "net_premium_cny": net_premium_cny,
    }


def is_trade_post(
    title: str,
    description: str,
    category: str,
    db_path: Path | None = None,
) -> bool:
    if (category or "").strip().lower() == "trade":
        return True
    if TRADE_ACTION_RE.search(title):
        # 要求包含价格/溢价/残值或已知商家，避免普通讨论帖如 "出问题了" 被误判
        if re.search(
            r"(?:溢价|剩余价值|残值|明盘|一口价|\d+\s*(?:元|r|rmb|刀|u|¥|\$)|大妈|dmit|瓦工|bwh|vmiss|绿云|爪云|奶爸)",
            title,
            re.IGNORECASE,
        ):
            return True
        title_l = title.lower()
        full_l = f"{title}\n{description}".lower()
        catalog = load_vendor_catalog(db_path=db_path, include_disabled=False)
        for vendor in catalog.get("vendors", []):
            if _vendor_matches_text(title_l, title_l, full_l, vendor):
                return True
    return False


def _refine_with_llm(
    post: dict[str, Any],
    rule_result: dict[str, Any],
    db_path: Path | None = None,
) -> dict[str, Any]:
    cfg = get_effective_ai_config(db_path=db_path)
    if not cfg["enabled"]:
        return rule_result

    prompt = (
        "你是 NodeSeek VPS 二手交易解析器。请根据帖子标题和正文，仅输出严格 JSON 对象，不要附加 markdown 代码块或解释。\n"
        "字段要求：\n"
        "- asset_type: 'vps' 或 'non_vps'\n"
        "- direction: 'sell' | 'buy' | 'unknown'\n"
        "- vendor: 字符串，如 DMIT / BandwagonHost / VMISS / ClawCloud / GreenCloud / RackNerd / V.PS / Unknown\n"
        "- sku_key: 尽量使用标准键，例如 dmit:lax-eb-wee, dmit:lax-eb-corona, dmit:lax-pro-malibu, bwh:biggerbox-pro, bwh:megabox-pro, bwh:the-plan, vmiss:la-cn2-gia, vmiss:la-9929 等，不确定则保持原值\n"
        "- sku_label: 可读机型名\n"
        "- price_mode: 'premium' | 'residual_plus' | 'total' | 'unknown'\n"
        "- ask_price_cny: 数字或 null（人民币一口总价）\n"
        "- net_premium_cny: 数字或 null（人民币净溢价，可为负数或0）\n"
        "- renew_price: 数字或 null\n"
        "- renew_currency: CNY/USD/CAD/EUR/HKD/JPY 或 null\n"
        "- billing_cycle: yearly/quarterly/monthly/semi_annual 或 null\n"
        "- expire_date: YYYY-MM-DD 或 null\n"
        "- transfer_type: 如 原油/改邮/Push 或空字符串\n\n"
        f"标题: {post.get('title', '')}\n"
        f"正文: {strip_html(post.get('description', ''))[:600]}\n"
        f"规则初解析: {json.dumps(rule_result, ensure_ascii=False)}"
    )

    try:
        base_url = str(cfg["base_url"])
        model_name = str(cfg["model"])
        payload = build_ai_chat_payload(
            base_url=base_url,
            model=model_name,
            messages=[
                {"role": "system", "content": "只输出合法 JSON 对象。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
        )
        data, _latency_ms = post_ai_chat_completion(
            base_url=base_url,
            api_key=str(cfg["api_key"]),
            payload=payload,
            timeout_seconds=float(cfg["timeout"]),
            max_bytes=MAX_AI_REFINE_RESPONSE_BYTES,
        )

        raw_content = data["choices"][0]["message"].get("content")
        content = raw_content.strip() if isinstance(raw_content, str) else ""
        if not content:
            return rule_result
        # 兼容部分模型带 ```json 包裹
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.DOTALL).strip()
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            return rule_result

        validated = LLMRefineOutput.model_validate(parsed)
        clean_fields = validated.model_dump(exclude_none=True)
        if not clean_fields:
            return rule_result

        merged = dict(rule_result)
        merged.update(clean_fields)
        _normalize_llm_vendor_sku(merged, db_path=db_path)
        merged["parse_source"] = "llm"
        merged["confidence"] = max(float(merged.get("confidence", 0.5)), 0.85)
        return merged
    except Exception as exc:
        logger.warning("LLM 提纯失败，回退规则结果: %s", exc)
        return rule_result


def parse_trade_post(
    post: dict[str, Any],
    allow_llm: bool = True,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """
    将一条 raw_post 解析为 trade_record dict；若不属于交易帖返回 None。
    """
    title = (post.get("title") or "").strip()
    description = strip_html(post.get("description") or "")
    category = (post.get("category") or "").strip()

    if not is_trade_post(title, description, category, db_path=db_path):
        return None

    pub_dt = parse_iso_datetime(post.get("pub_date"))
    vendor, sku_key, sku_label, region, sku_info, sku_conf = _match_vendor_and_sku(
        title, description, db_path=db_path
    )
    asset_type = _detect_asset_type(title, description, vendor, db_path=db_path)
    direction = _detect_direction(title, description)
    transfer_type = _detect_transfer_type(f"{title}\n{description}")

    if asset_type == "non_vps":
        return {
            "post_id": str(post["post_id"]),
            "creator": post.get("creator") or "unknown",
            "direction": direction,
            "asset_type": "non_vps",
            "vendor": "NonVPS",
            "sku_key": "non_vps",
            "sku_label": "非 VPS 交易",
            "region": "",
            "price_mode": "unknown",
            "ask_price_cny": None,
            "renew_price": None,
            "renew_currency": None,
            "billing_cycle": None,
            "expire_date": None,
            "residual_value_cny": None,
            "net_premium_cny": None,
            "transfer_type": transfer_type,
            "parse_source": "rules",
            "confidence": 0.9,
            "pub_date": post.get("pub_date") or pub_dt.isoformat(),
            "is_demo": int(post.get("is_demo", 0)),
        }

    pricing = _extract_pricing(title, description, pub_dt, sku_info)

    # 综合置信度评估
    confidence = sku_conf
    if direction != "unknown":
        confidence += 0.04
    if pricing["net_premium_cny"] is not None:
        confidence += 0.04
    elif pricing["ask_price_cny"] is not None:
        confidence += 0.02
    else:
        confidence -= 0.15
    confidence = round(max(0.1, min(0.99, confidence)), 2)

    result: dict[str, Any] = {
        "post_id": str(post["post_id"]),
        "creator": post.get("creator") or "unknown",
        "direction": direction,
        "asset_type": asset_type,
        "vendor": vendor,
        "sku_key": sku_key,
        "sku_label": sku_label,
        "region": region,
        "price_mode": pricing["price_mode"],
        "ask_price_cny": pricing["ask_price_cny"],
        "renew_price": pricing["renew_price"],
        "renew_currency": pricing["renew_currency"],
        "billing_cycle": pricing["billing_cycle"],
        "expire_date": pricing["expire_date"],
        "residual_value_cny": pricing["residual_value_cny"],
        "net_premium_cny": pricing["net_premium_cny"],
        "transfer_type": transfer_type,
        "parse_source": "rules",
        "confidence": confidence,
        "pub_date": post.get("pub_date") or pub_dt.isoformat(),
        "is_demo": int(post.get("is_demo", 0)),
    }

    needs_llm = (
        allow_llm
        and result["asset_type"] == "vps"
        and (
            result["confidence"] < 0.78
            or result["sku_key"] in {"unknown"}
            or result["sku_key"].endswith(":general")
            or (result["net_premium_cny"] is None and result["ask_price_cny"] is None)
        )
    )
    if needs_llm:
        result = _refine_with_llm(post, result, db_path=db_path)

    return result

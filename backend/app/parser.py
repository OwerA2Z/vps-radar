from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
import html
import json
import logging
import math
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Literal

import httpx
from pydantic import BaseModel, ConfigDict, field_validator

from app.admin_store import (
    AIOutboundError,
    MAX_AI_REFINE_RESPONSE_BYTES,
    build_ai_chat_payload,
    get_effective_ai_config,
    get_effective_fx_rates,
    get_effective_vendor_catalog,
    get_llm_json_mode_cache_epoch,
    is_llm_json_mode_unsupported,
    is_reasoning_model,
    mark_llm_json_mode_unsupported,
    post_ai_chat_completion,
    record_llm_quota_skipped,
    record_llm_usage_result,
    try_reserve_llm_daily_quota,
)
from app.config import get_fx_rates

logger = logging.getLogger(__name__)

# 规则解析器版本号：调整词典或规则后递增，配合 reparse_existing_posts 重跑历史记录
PARSER_VERSION = "2026-12-05.1"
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
VALID_TRADE_STATUSES = {"active", "closed"}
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
_LLM_CLIENTS: OrderedDict[tuple[str, str, int], httpx.Client] = OrderedDict()
MAX_LLM_CLIENT_POOLS = 16


class _LLMRoundBudget:
    """单轮采集/重解析期间的 LLM 调用配额计数器（limit <= 0 表示不限）。"""

    def __init__(self, limit: int) -> None:
        self.limit = max(0, int(limit))
        self.used = 0
        self.skipped = 0


_LLM_ROUND_BUDGET: ContextVar[_LLMRoundBudget | None] = ContextVar(
    "vps_radar_llm_round_budget", default=None
)


@contextmanager
def llm_round_budget(max_calls: int) -> Iterator[_LLMRoundBudget]:
    """在当前同步/重解析轮次内注入单轮 LLM 调用上限上下文（0 表示不限）。"""
    budget = _LLMRoundBudget(max_calls)
    token = _LLM_ROUND_BUDGET.set(budget)
    try:
        yield budget
    finally:
        _LLM_ROUND_BUDGET.reset(token)


def _build_llm_http_client() -> httpx.Client:
    """构造单源站隔离的 LLM httpx.Client（禁环境代理、禁重定向、严格校验 TLS 证书）。"""
    return httpx.Client(
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        trust_env=False,
        follow_redirects=False,
        verify=True,
    )


def _get_llm_client(origin: tuple[str, str, int] | None = None) -> httpx.Client:
    """
    按 (scheme, original_host, port) 严格隔离连接池的 LLM httpx.Client：
    IP 绑定建连时不同 HTTPS 域名即使解析到同一 IP:port，也绝不共享同一 HTTPcore 连接池与 TLS 连接。
    """
    if origin is None:
        pool_key = ("__default__", "", 0)
    else:
        pool_key = (str(origin[0]).lower(), str(origin[1]).lower(), int(origin[2]))

    evicted: list[httpx.Client] = []
    with _LLM_CLIENT_LOCK:
        existing = _LLM_CLIENTS.get(pool_key)
        if existing is not None and not existing.is_closed:
            _LLM_CLIENTS.move_to_end(pool_key)
            return existing
        if existing is not None:
            _LLM_CLIENTS.pop(pool_key, None)

        while len(_LLM_CLIENTS) >= MAX_LLM_CLIENT_POOLS:
            _, old_client = _LLM_CLIENTS.popitem(last=False)
            evicted.append(old_client)

        client = _build_llm_http_client()
        _LLM_CLIENTS[pool_key] = client

    for old_client in evicted:
        if not old_client.is_closed:
            try:
                old_client.close()
            except Exception:
                pass
    return client


def close_llm_client() -> None:
    """关闭并重置全部模块级 LLM httpx.Client 连接池。"""
    with _LLM_CLIENT_LOCK:
        clients = list(_LLM_CLIENTS.values())
        _LLM_CLIENTS.clear()
    for client in clients:
        if not client.is_closed:
            try:
                client.close()
            except Exception:
                pass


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
    trade_status: Literal["active", "closed"] | None = None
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

    @field_validator("trade_status", mode="before")
    @classmethod
    def _val_trade_status(cls, v: Any) -> str | None:
        if isinstance(v, str) and not _contains_illegal_pg_chars(v):
            norm = v.strip().lower()
            if norm in VALID_TRADE_STATUSES:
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
    r"(?:^[\s【\[\(（]*(?:出|收|卖|求|求购|蹲|转|转让|收个|出个|收台|出台|诚收|慢出|明盘|打包出|已出|已收|已售|已秒|不出了|不收了))|"
    r"(?:(?:溢价|剩余价值|残值|明盘|一口价|包push|带原油|出掉|收一台|出一台|求一台))",
    re.IGNORECASE,
)

SELL_TITLE_RE = re.compile(
    r"(?:^[\s【\[\(（]*(?:出|卖|转|转让|慢出|急出|打包出|明盘出|出台|出个|出一台|出几台|已出|已售|已秒|已出掉|不出了))|"
    r"(?:(?:明盘|一口价|剩余价值|残值|溢价)\s*[+\-]?\s*\d+[^\n]{0,8}出)|"
    r"(?:[+\-]?\d+(?:\.\d+)?\s*(?:元|r|rmb|刀|u)?\s*(?:出|出个|出台|出一台|包push))|"
    r"(?:(?:带原油|包push|改邮)[^\n]{0,12}出)|"
    r"(?:\b出\b|出售|转让|甩卖|出手|出掉|清退|已出|已售|已出掉|不出了)",
    re.IGNORECASE,
)

BUY_TITLE_RE = re.compile(
    r"(?:^[\s【\[\(（]*(?:收|求|求购|蹲|诚收|高价收|收台|收个|收一台|求一台|求收|已收|已收到|收到了|已买到|不收了))|"
    r"(?:(?:溢价|剩余价值|残值)\s*[+\-]?\s*\d+[^\n]{0,8}收)|"
    r"(?:求购|诚心收|蹲一台|蹲个|收一台|高价收|已收|已收到|收到了|已买到|不收了)",
    re.IGNORECASE,
)

# 帖子生命周期完结态识别与负向防误判守卫
# 注意：单纯「不删帖/不删除（留作参考）」属于帖子留存说明，不构成「未成交/重新在售」信号
_NEGATED_CLOSED_RE = re.compile(
    r"(?:(?:尚未|暂未|还未|还没|并未|没有|没|未|不会|无需|不用|别|不要)\s*(?:全部|全|均|都)?\s*"
    r"(?:封帖|封贴|已封帖|已封贴|出完|售完|卖完|出掉|售出|已出|已售|已秒|已收|收到|已收到|买到|已买到|结束|已结束|关闭|已关闭|撤回|已撤回|成交|已成交|出|收)|"
    r"(?:暂不|先不|不)\s*(?:封帖|封贴|关闭|结束|撤回))",
    re.IGNORECASE,
)

# 明确表达「尚未成交/未出/未收」的否定语义（区别于单纯「暂不封帖/先不封帖/不删帖」帖子管理动作）
_NEGATED_TRADE_CLOSED_RE = re.compile(
    r"(?:尚未|暂未|还未|还没|并未|没有|没|未)\s*(?:全部|全|均|都)?\s*"
    r"(?:出完|售完|卖完|出掉|售出|已出|已售|已秒|已收|收到|已收到|买到|已买到|成交|已成交|出|收)",
    re.IGNORECASE,
)

# 帖子留存备注（如「不删帖，留作参考」），不代表交易状态变更
_RETENTION_NOTE_RE = re.compile(
    r"(?:不|不会|无需|不用|暂不|先不|别|不要)\s*(?:删帖|删贴|删除|删)",
    re.IGNORECASE,
)

_FUTURE_COND_CLOSED_RE = re.compile(
    r"(?:(?:预计|计划|打算|准备|即将|稍后|待会|明天|后天|今晚|明晚|过几天|很快)\s*[^\n。！？!?]{0,12}?"
    r"(?:全部|全|均|都)?(?:出完|售完|卖完|出掉|售出|已出|收完|收到|封帖|封贴|删帖|删贴|关闭|结束|锁帖)"
    r"(?:\s*(?:再|就|即|后|立|便|自动|直接|马上|立刻)?\s*(?:封帖|封贴|删帖|删贴|删|停|闭帖|关帖|结束|关闭|改标题|撤回|锁帖))?)|"
    r"(?:(?:全部|全|均|都)?(?:出完|售完|卖完|收到|收完|买到|出掉|出了|秒出|成交|转出|收齐|出齐)\s*(?:就|即|后|立|便|再|自动|直接|马上|立刻)?\s*"
    r"(?:封帖|封贴|删帖|删贴|删|停|闭帖|关帖|结束|关闭|改标题|撤回|锁帖))|"
    r"(?:(?:全部|全)?(?:出了|收了|出完|收完|卖完)\s*(?:就|会|再|马上|立刻)\s*(?:封|删|关|停|改|锁))",
    re.IGNORECASE,
)

# 明确表达「将来才会完成成交」的将来/条件语义（区别于单纯「预计明天封帖/稍后删帖」帖子管理动作）
_FUTURE_TRADE_CLOSED_RE = re.compile(
    r"(?:(?:预计|计划|打算|准备|即将|稍后|待会|明天|后天|今晚|明晚|过几天|很快)\s*[^\n。！？!?]{0,12}?"
    r"(?:全部|全|均|都)?(?:出完|售完|卖完|出掉|售出|已出|收完|收到|成交))|"
    r"(?:(?:全部|全|均|都)?(?:出完|售完|卖完|收到|收完|买到|出掉|出了|秒出|成交|转出|收齐|出齐)\s*(?:就|即|后|立|便|再|自动|直接|马上|立刻)?\s*"
    r"(?:封帖|封贴|删帖|删贴|删|停|闭帖|关帖|结束|关闭|改标题|撤回|锁帖))|"
    r"(?:(?:全部|全)?(?:出了|收了|出完|收完|卖完)\s*(?:就|会|再|马上|立刻)\s*(?:封|删|关|停|改|锁))",
    re.IGNORECASE,
)

# 明确整帖全量完结信号（仅匹配明确代表全部/均/都/最后一台的表达；不把「第二台也已出」这类单台序数成交误当全量完结）
_ALL_ITEMS_CLOSED_RE = re.compile(
    r"(?:(?:全部|全|均|都)\s*(?:已出掉|已出完|已出|已售|已秒|出完|售罄|出掉|出了|已成交|成交|已收到|已收|收齐)|"
    r"已\s*(?:全部|全)\s*(?:出完|出掉|售出|售罄|出|收完|收到|收|成交)|"
    r"(?:两|二|2|三|3|多|所有|全部|几)\s*[台个只]\s*(?:均|都|全|全部)\s*(?:已出掉|已出完|已出|已售|出完|出掉|已秒|已收到|已收|成交)|"
    r"(?:最后一台|最后1台|剩下的?|余下的?)\s*(?:也|均|都|全)?\s*(?:已出掉|已出完|已出|已售|出掉|已秒|出完|已收到|已收|成交))",
    re.IGNORECASE,
)

# 正文独立更新标记切分（兼容 strip_html 折叠为单行的多段「更新：... 更新：...」）
_UPDATE_MARKER_RE = re.compile(
    r"(?:^|[\s。！？!?；;，,])((?:更新|编辑|edit|update|补充?|最新|结[帖贴])\s*[:：\-—])",
    re.IGNORECASE,
)

# 明确重开/重新在售信号（如「买家鸽了，重新出 / 还剩一台在售」）
_REOPEN_ACTIVE_RE = re.compile(
    r"(?:(?:买家|对方|老板|哥们|人|他)?\s*(?:鸽了|放鸽子|爽约|不要了|反悔|跑单|退单)|"
    r"(?:重新|继续|恢复|再次)\s*(?:出|售|挂出|在售|收)|"
    r"仍在售|继续出)",
    re.IGNORECASE,
)

_TAIL_UPDATE_CLOSED_RE = re.compile(
    r"(?:全部出完|已全部出完|全部已出|全已出|均已出|都已出|两台均已出|已出勿扰|已出掉|已出|已售|已秒|已收到|已收|已封帖|已封贴|封帖|封贴|已结束|已关闭|已成交)",
    re.IGNORECASE,
)

# 多台且明确仍有剩余在售库存信号（仅当同时包含剩余/再出/另出信号时才触发，不再误伤「第一台已出，第二台也已出」）
_MULTI_ITEM_ACTIVE_RE = re.compile(
    r"(?:(?:之前|上次|上台|上一台|前一台|第一台|首台|第1台|那台|老的|旧的|另一台|有一台)\s*[^\n。！？!?]{0,12}?"
    r"(?:已出|已售|出了|已秒|出掉|已收)[^\n]{0,24}?"
    r"(?:再出|又出|现出|现再出|继续出|还剩|还有|剩[一1-9两二]|余[一1-9两二]|另出|再收|又收|继续收|(?:再出|又出|另出|继续出|还剩|还有)\s*(?:第二台|第2台)))|"
    r"(?:(?:已出|已售|出掉|已秒)(?:\s*[一1-9两二]\s*[台个只])?[^\n。！？!?]{0,8}?"
    r"(?:还剩|还有|剩[一1-9两二]|余[一1-9两二]|继续出|再出|又出|另出))|"
    r"(?:(?:还剩|还有|仅剩)\s*[一1-9两二]\s*[台个只](?:在售|未出|可出|继续出|要出|出)?)",
    re.IGNORECASE,
)

_CLOSED_BRACKET_RE = re.compile(
    r"(?:【|\[|\(|（)\s*(已出勿扰|已出掉|已出|已售|已秒|秒了|已收到|收到了|已买到|已收|已封帖|已封贴|封帖|封贴|已结束|已关闭|已撤回|不出了|不收了|已成交)\s*(?:】|\]|\)|）)",
    re.IGNORECASE,
)

_CLOSED_BOUNDARY_RE = re.compile(
    r"(?:^|[\s,，。；;！!|/\\\-—~：:])"
    r"(已出勿扰|已出掉|已出|已售|已秒|秒了|已收到|收到了|已买到|已收|已封帖|已封贴|封帖|封贴|已结束|已关闭|已撤回|不出了|不收了|已成交)"
    r"(?:$|[\s,，。；;！!|/\\\-—~])",
    re.IGNORECASE,
)

_CLOSED_EDGE_RE = re.compile(
    r"(?:^(已出勿扰|已出掉|已出|已售|已秒|秒了|已收到|收到了|已买到|已收|已封帖|已封贴|封帖|封贴|已结束|已关闭|已撤回|不出了|不收了|已成交)|"
    r"(已出勿扰|已出掉|已出|已售|已秒|秒了|已收到|收到了|已买到|已收|已封帖|已封贴|封帖|封贴|已结束|已关闭|已撤回|不出了|不收了|已成交)\s*[！!。~]*$)",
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


def _try_parse_iso_datetime(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def parse_iso_datetime(value: str | None) -> datetime:
    dt = _try_parse_iso_datetime(value)
    return dt if dt is not None else datetime.now(timezone.utc)


def _normalize_currency(token: str | None, default: str = "CNY") -> str:
    if not token:
        return default
    t = token.strip().lower()
    return CURRENCY_ALIASES.get(t, default)


def _round_half_up(value: float | Decimal, decimals: int = 2) -> float:
    """精确十进制四舍五入（ROUND_HALF_UP），消除二进制浮点误差，与前端残值计算器保持分毫不差。"""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    quant = Decimal("1").scaleb(-decimals)
    res = float(d.quantize(quant, rounding=ROUND_HALF_UP))
    return 0.0 if res == 0.0 else res


def _to_cny(
    amount: float,
    currency: str,
    fx_rates: dict[str, float] | None = None,
    db_path: Path | None = None,
) -> float:
    rates = fx_rates if fx_rates is not None else get_effective_fx_rates(db_path=db_path)
    rate = rates.get(currency.upper(), 1.0)
    return _round_half_up(Decimal(str(amount)) * Decimal(str(rate)), 2)


def _round_fraction_half_up(frac: Fraction, decimals: int = 2) -> float:
    """对精确有理数 Fraction 做单次最终 ROUND_HALF_UP 舍入（零中间除法截断误差，与前端 BigInt 逐比特一致）。"""
    neg = frac < 0
    abs_frac = -frac if neg else frac
    factor = 10**decimals
    scaled_num = abs_frac.numerator * factor
    den = abs_frac.denominator
    q, r = divmod(scaled_num, den)
    if r * 2 >= den:
        q += 1
    if q == 0:
        return 0.0
    res = q / factor
    return -res if neg else res


def calculate_residual_value(
    renew_price: float | None,
    renew_currency: str | None,
    billing_cycle: str | None,
    expire_date: str | None,
    ref_dt: datetime,
    fx_rates: dict[str, float] | None = None,
) -> float | None:
    """
    纯残值折算函数（精确整数分数单步 ROUND_HALF_UP，与前端残值计算器 BigInt 算法逐比特一致）：
    - 以 Fraction(renew_price) * Fraction(fx_rate) * Fraction(remaining_ms, cycle_ms) 单步最终舍入到分，
      杜绝任何中间除法截断误差（例如 0.18 CNY × 936_000_000ms / 30d = 0.065 -> 0.07）；
    - 严格保留 exp_dt < ref_dt 返回 None（已过期无残值）；
    - 保留 min(remaining_ms, cycle_ms * 2) 防异常远期日期离谱折算。
    """
    if not renew_price or not renew_currency or not billing_cycle or not expire_date:
        return None
    if renew_price <= 0:
        return None
    cycle_days = CYCLE_DAYS.get(billing_cycle, 365.0)
    if cycle_days <= 0:
        return None
    try:
        exp_dt = datetime.strptime(expire_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    ref_utc = ref_dt.astimezone(timezone.utc) if ref_dt.tzinfo is not None else ref_dt.replace(tzinfo=timezone.utc)
    if exp_dt < ref_utc:
        return None
    diff_ms = int(round((exp_dt - ref_utc).total_seconds() * 1000))
    cycle_ms = int(round(cycle_days * 86_400_000))
    if cycle_ms <= 0:
        return None
    eff_ms = min(diff_ms, cycle_ms * 2)
    rates = fx_rates if fx_rates is not None else get_effective_fx_rates()
    rate = rates.get(renew_currency.upper(), 1.0)
    exact_val = Fraction(Decimal(str(renew_price))) * Fraction(Decimal(str(rate))) * Fraction(eff_ms, cycle_ms)
    return _round_fraction_half_up(exact_val, 2)


@lru_cache(maxsize=1024)
def _compile_ignorecase_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def _alias_matches(text: str, alias: str) -> bool:
    alias_l = alias.lower()
    if any("\u4e00" <= ch <= "\u9fff" for ch in alias_l):
        return alias_l in text
    pattern = r"(?<![a-z0-9])" + re.escape(alias_l) + r"(?![a-z0-9])"
    return bool(_compile_ignorecase_regex(pattern).search(text))


def _vendor_matches_text_detail(
    target_text: str,
    title_l: str,
    full_l: str,
    vendor: dict[str, Any],
) -> str | None:
    """若命中商家别名则返回命中的具体别名，否则返回 None。"""
    aliases = vendor.get("aliases", [])
    # 1. 优先匹配无歧义别名
    for alias in aliases:
        alias_l = alias.lower()
        if alias_l in AMBIGUOUS_SHORT_ALIASES:
            continue
        if _alias_matches(target_text, alias):
            return str(alias)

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
            return str(alias)

    return None


def _vendor_matches_text(target_text: str, title_l: str, full_l: str, vendor: dict[str, Any]) -> bool:
    return _vendor_matches_text_detail(target_text, title_l, full_l, vendor) is not None


def _safe_regex_search(pattern: str, text: str) -> bool:
    try:
        return bool(_compile_ignorecase_regex(pattern).search(text[:MAX_REGEX_MATCH_TEXT_LEN]))
    except re.error:
        return False


def _match_vendor_and_sku_with_trace(
    title: str,
    description: str,
    db_path: Path | None = None,
) -> tuple[str, str, str, str, dict[str, Any] | None, float, dict[str, Any]]:
    catalog = load_vendor_catalog(db_path=db_path, include_disabled=False)
    title_l = title[:MAX_REGEX_MATCH_TEXT_LEN].lower()
    full_l = f"{title}\n{description}"[:MAX_REGEX_MATCH_TEXT_LEN].lower()

    matched_vendor: dict[str, Any] | None = None
    matched_alias: str | None = None
    vendor_location: str | None = None
    # 优先标题命中商家别名，其次全文
    for loc, target_text in (("title", title_l), ("description", full_l)):
        for vendor in catalog["vendors"]:
            alias_hit = _vendor_matches_text_detail(target_text, title_l, full_l, vendor)
            if alias_hit is not None:
                matched_vendor = vendor
                matched_alias = alias_hit
                vendor_location = loc
                break
        if matched_vendor:
            break

    excluded_skus: list[dict[str, str]] = []
    seen_excluded: set[tuple[str, str]] = set()

    def record_excluded(sk: str, neg: str) -> None:
        key = (sk, neg)
        if key not in seen_excluded:
            seen_excluded.add(key)
            excluded_skus.append({"sku_key": sk, "negative_pattern": neg})

    def match_sku_in_vendor(
        vendor: dict[str, Any], target_text: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        for sku in vendor.get("skus", []):
            neg_pat = next(
                (neg for neg in sku.get("negative_patterns", []) if _safe_regex_search(neg, target_text)),
                None,
            )
            if neg_pat is not None:
                record_excluded(str(sku.get("sku_key") or ""), str(neg_pat))
                continue
            hit_pat = next(
                (pat for pat in sku.get("patterns", []) if _safe_regex_search(pat, target_text)),
                None,
            )
            if hit_pat is not None:
                return sku, str(hit_pat)
        return None, None

    # 1. 若已命中商家，先在标题中找 SKU，再在全文中找 SKU
    if matched_vendor is not None:
        for loc, target_text, conf in (("title", title_l, 0.92), ("full", full_l, 0.86)):
            sku, hit_pat = match_sku_in_vendor(matched_vendor, target_text)
            if sku:
                trace = {
                    "vendor": {
                        "matched": matched_vendor["name"],
                        "vendor_id": matched_vendor["id"],
                        "alias": matched_alias,
                        "location": vendor_location,
                    },
                    "sku": {
                        "sku_key": sku["sku_key"],
                        "sku_label": sku["label"],
                        "match_type": "pattern",
                        "matched_pattern": hit_pat,
                        "location": loc,
                        "excluded_skus": excluded_skus,
                    },
                }
                return (
                    matched_vendor["name"],
                    sku["sku_key"],
                    sku["label"],
                    sku.get("region", ""),
                    sku,
                    conf,
                    trace,
                )
        # 命中商家但未识别到具体 SKU
        vid = matched_vendor["id"]
        vname = matched_vendor["name"]
        gen_key = f"{vid}:general"
        gen_label = f"{vname} 通用机型"
        trace = {
            "vendor": {
                "matched": vname,
                "vendor_id": vid,
                "alias": matched_alias,
                "location": vendor_location,
            },
            "sku": {
                "sku_key": gen_key,
                "sku_label": gen_label,
                "match_type": "general",
                "matched_pattern": None,
                "location": None,
                "excluded_skus": excluded_skus,
            },
        }
        return vname, gen_key, gen_label, "", None, 0.68, trace

    # 2. 未写商家名但直接写了高辨识度独占 SKU（standalone_patterns 已移除裸泛词，排除非 VPS/实物词即可放行）
    if not STRONG_NON_VPS_TITLE_RE.search(title_l) and not PHYSICAL_GOODS_RE.search(full_l):
        for vendor in catalog["vendors"]:
            for sku in vendor.get("skus", []):
                standalone_patterns = sku.get("standalone_patterns") or []
                if not standalone_patterns:
                    continue
                neg_pat = next(
                    (neg for neg in sku.get("negative_patterns", []) if _safe_regex_search(neg, title_l)),
                    None,
                )
                if neg_pat is not None:
                    record_excluded(str(sku.get("sku_key") or ""), str(neg_pat))
                    continue
                hit_pat = next(
                    (pat for pat in standalone_patterns if _safe_regex_search(pat, title_l)),
                    None,
                )
                if hit_pat is not None:
                    trace = {
                        "vendor": {
                            "matched": vendor["name"],
                            "vendor_id": vendor["id"],
                            "alias": None,
                            "location": "standalone_sku",
                        },
                        "sku": {
                            "sku_key": sku["sku_key"],
                            "sku_label": sku["label"],
                            "match_type": "standalone_pattern",
                            "matched_pattern": str(hit_pat),
                            "location": "title",
                            "excluded_skus": excluded_skus,
                        },
                    }
                    return (
                        vendor["name"],
                        sku["sku_key"],
                        sku["label"],
                        sku.get("region", ""),
                        sku,
                        0.85,
                        trace,
                    )

    trace = {
        "vendor": {
            "matched": "Unknown",
            "vendor_id": None,
            "alias": None,
            "location": None,
        },
        "sku": {
            "sku_key": "unknown",
            "sku_label": "未知机型",
            "match_type": "none",
            "matched_pattern": None,
            "location": None,
            "excluded_skus": excluded_skus,
        },
    }
    return "Unknown", "unknown", "未知机型", "", None, 0.35, trace


def _match_vendor_and_sku(
    title: str,
    description: str,
    db_path: Path | None = None,
) -> tuple[str, str, str, str, dict[str, Any] | None, float]:
    vname, sk, sl, reg, info, conf, _trace = _match_vendor_and_sku_with_trace(
        title, description, db_path=db_path
    )
    return vname, sk, sl, reg, info, conf


def _detect_direction_with_trace(title: str, description: str) -> tuple[str, str]:
    t = title.strip()
    # 先看标题最前端标签，如 【出】 / [收] / 【已出】 / 【已收】 / 出 / 收
    head_buy = re.match(r"^[\s【\[\(（]*(?:收|求|求购|蹲|诚收|高价收|已收|已收到|收到了|已买到|不收了)", t)
    head_sell = re.match(r"^[\s【\[\(（]*(?:出|卖|转|转让|慢出|急出|明盘出|打包出|已出|已售|已秒|已出掉|不出了)", t)
    if head_buy and not head_sell:
        return "buy", f"title_head:{head_buy.group(0).strip()}"
    if head_sell and not head_buy:
        return "sell", f"title_head:{head_sell.group(0).strip()}"

    m_buy = BUY_TITLE_RE.search(t)
    m_sell = SELL_TITLE_RE.search(t)
    has_buy = bool(m_buy)
    has_sell = bool(m_sell)
    if has_sell and not has_buy:
        return "sell", f"title_regex:{m_sell.group(0).strip()}"  # type: ignore[union-attr]
    if has_buy and not has_sell:
        return "buy", f"title_regex:{m_buy.group(0).strip()}"  # type: ignore[union-attr]

    # 标题同时出现收/出或均未命中时，检查简介前 120 字符
    snippet = description[:120]
    m_b2 = BUY_TITLE_RE.search(snippet)
    m_s2 = SELL_TITLE_RE.search(snippet)
    b2 = bool(m_b2)
    s2 = bool(m_s2)
    if s2 and not b2:
        return "sell", f"desc_head:{m_s2.group(0).strip()}"  # type: ignore[union-attr]
    if b2 and not s2:
        return "buy", f"desc_head:{m_b2.group(0).strip()}"  # type: ignore[union-attr]
    if has_sell:
        return "sell", f"title_fallback:{m_sell.group(0).strip()}"  # type: ignore[union-attr]
    if has_buy:
        return "buy", f"title_fallback:{m_buy.group(0).strip()}"  # type: ignore[union-attr]
    return "unknown", "no_match"


def _detect_direction(title: str, description: str) -> str:
    return _detect_direction_with_trace(title, description)[0]


def _split_desc_and_updates(desc_clean: str) -> tuple[str, list[str]]:
    """
    将清洗后的正文按「更新：/编辑：/补充：/update:」等标记切分为：
    (初始正文, [更新片段1, 更新片段2, ...])，兼容 strip_html 折叠为单行的场景。
    """
    if not desc_clean:
        return "", []
    matches = list(_UPDATE_MARKER_RE.finditer(desc_clean))
    if not matches:
        return desc_clean, []
    initial_desc = desc_clean[: matches[0].start(1)].strip()
    updates: list[str] = []
    for idx, m in enumerate(matches):
        start = m.start(1)
        end = matches[idx + 1].start(1) if idx + 1 < len(matches) else len(desc_clean)
        seg = desc_clean[start:end].strip()
        if seg:
            updates.append(seg)
    return initial_desc, updates


def _detect_trade_status(title: str, description: str) -> tuple[str, str]:
    """
    精准识别帖子生命周期状态（active / closed），严格与方向解耦并内置优先级与防误判守卫：
    1. 多段「更新：…」独立切分取最新状态：倒序扫描正文中的更新片段，找到最后一条明确给出状态
       （完结 vs 仍有剩余库存/买家鸽了重新在售）的声明，直接覆盖旧正文与旧标题；
    2. 若所有更新片段均未给出明确状态，则回看标题与初始正文首尾（前 80 字 / 末尾 80 字）：
       先识别整帖全量完结（且该片段本身不含剩余库存信号）→ 再检查跨标题/正文多台剩余库存守卫
       → 再剥离将来/条件句与否定词后匹配独立完结标记。
    """
    title_clean = (title or "").strip()
    desc_clean = (description or "").strip()
    initial_desc, update_segments = _split_desc_and_updates(desc_clean)

    saw_negated_guard = False
    saw_future_guard = False

    def _strip_guards(text: str) -> tuple[str, bool, bool]:
        nonlocal saw_future_guard, saw_negated_guard
        if not text:
            return "", False, False
        s1 = _FUTURE_COND_CLOSED_RE.sub(" ", text)
        hit_future = s1 != text
        if hit_future:
            saw_future_guard = True
        s2 = _NEGATED_CLOSED_RE.sub(" ", s1)
        hit_neg = s2 != s1
        if hit_neg:
            saw_negated_guard = True
        return s2, hit_future, hit_neg

    # 优先级 0：倒序扫描独立「更新：…」片段，以最新一条明确给出状态的更新为准（覆盖旧标题与旧正文）
    for upd_raw in reversed(update_segments):
        if _MULTI_ITEM_ACTIVE_RE.search(upd_raw):
            return "active", "guard:multi_item_remaining"
        if _REOPEN_ACTIVE_RE.search(upd_raw):
            return "active", "guard:latest_update_reopened"
        # 先剥离「不删帖/留作参考」等单纯帖子留存备注，避免干扰或被误判为状态变更
        upd_clean = _RETENTION_NOTE_RE.sub(" ", upd_raw)
        upd_stripped, _upd_future, _upd_neg = _strip_guards(upd_clean)
        m_upd_all = _ALL_ITEMS_CLOSED_RE.search(upd_stripped)
        if m_upd_all:
            return "closed", f"desc_update_all_closed:{m_upd_all.group(0)}"
        m_upd_closed = _TAIL_UPDATE_CLOSED_RE.search(upd_stripped)
        if m_upd_closed:
            return "closed", f"desc_update_closed:{m_upd_closed.group(0)}"
        # 仅当更新片段明确包含「尚未成交/将来才会出完」等成交未完成语义时，才覆盖前文/标题的 closed；
        # 若仅涉及「预计明天封帖 / 暂不封帖 / 先不封帖 / 不删帖」等纯帖子管理动作，视作无成交状态变更，继续回看更早更新与标题。
        if _FUTURE_TRADE_CLOSED_RE.search(upd_clean):
            return "active", "guard:future_conditional"
        if _NEGATED_TRADE_CLOSED_RE.search(upd_clean):
            return "active", "guard:negated_close"

    # 若没有任何更新片段给出明确状态，则回看标题与初始正文首尾（防止中段历史回忆误伤）
    desc_head = initial_desc[:80]
    desc_tail = initial_desc[-80:] if len(initial_desc) > 80 else ""
    desc_tail_for_all = initial_desc[-120:] if initial_desc else ""

    segments = [
        ("title", title_clean),
        ("desc_head", desc_head),
        ("desc_tail", desc_tail),
    ]

    stripped_segments: list[tuple[str, str]] = []
    for seg_name, seg_text in segments:
        s_clean, _, _ = _strip_guards(seg_text)
        stripped_segments.append((seg_name, s_clean))
    stripped_tail_all, _, _ = _strip_guards(desc_tail_for_all)

    # 优先级 1：标题或初始正文首尾存在明确「整帖全量完结」声明（且该片段自身不含剩余库存信号）
    all_closed_checks = [
        ("title", title_clean, stripped_segments[0][1]),
        ("desc_tail", desc_tail_for_all, stripped_tail_all),
        ("desc_head", desc_head, stripped_segments[1][1]),
    ]
    for seg_name, seg_raw, seg_stripped in all_closed_checks:
        if not seg_stripped:
            continue
        if seg_raw and _MULTI_ITEM_ACTIVE_RE.search(seg_raw):
            continue
        m_all = _ALL_ITEMS_CLOSED_RE.search(seg_stripped)
        if m_all:
            return "closed", f"{seg_name}_all_closed:{m_all.group(0)}"

    # 优先级 2：无全量完结声明时，跨标题与初始正文首尾联动检查「多台且明确还剩在售库存」守卫
    for _seg_name, seg_text in segments:
        if seg_text and _MULTI_ITEM_ACTIVE_RE.search(seg_text):
            return "active", "guard:multi_item_remaining"

    # 优先级 3：剥离将来/条件句与否定词后，识别独立完结标记
    for seg_name, stripped in stripped_segments:
        if not stripped:
            continue

        m_bracket = _CLOSED_BRACKET_RE.search(stripped)
        if m_bracket:
            return "closed", f"{seg_name}_bracket:{m_bracket.group(0)}"

        m_boundary = _CLOSED_BOUNDARY_RE.search(stripped)
        if m_boundary:
            return "closed", f"{seg_name}_keyword:{m_boundary.group(1)}"

        m_edge = _CLOSED_EDGE_RE.search(stripped.strip())
        if m_edge:
            hit_tok = m_edge.group(1) or m_edge.group(2)
            return "closed", f"{seg_name}_edge:{hit_tok}"

    if saw_negated_guard:
        return "active", "guard:negated_close"
    if saw_future_guard:
        return "active", "guard:future_conditional"
    return "active", "default_active"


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


def _detect_asset_type_with_trace(
    title: str,
    description: str,
    vendor: str,
    db_path: Path | None = None,
) -> tuple[str, str]:
    catalog = load_vendor_catalog(db_path=db_path, include_disabled=False)
    title_l = title.lower()
    full_l = f"{title}\n{description}".lower()

    # 标题明确是非 VPS 资产且无已知 VPS 商家
    m_non = STRONG_NON_VPS_TITLE_RE.search(title_l)
    if vendor == "Unknown" and m_non:
        return "non_vps", f"strong_non_vps_title:{m_non.group(0)}"

    # 明确实物/普通商品且缺乏主机/网络 VPS 语境时，绝不因纯地名等泛词判为 VPS
    m_phys = PHYSICAL_GOODS_RE.search(full_l)
    if vendor == "Unknown" and m_phys and not SHORT_ALIAS_VPS_CONTEXT_RE.search(full_l):
        return "unknown", f"physical_goods_without_vps_context:{m_phys.group(0)}"

    # 命中已知 VPS 商家，但还要防止如 "搬瓦工优惠码" / "域名" 被误抓；通常商家明确即为 VPS
    if vendor != "Unknown":
        m_v_non = re.search(r"(?:拼车|合租|车位|礼品卡|苹果余额|1password|域名)", title_l)
        if m_v_non:
            return "non_vps", f"vendor_but_non_vps_title:{m_v_non.group(0)}"
        return "vps", f"known_vendor:{vendor}"

    non_vps_hits = sum(1 for kw in catalog.get("non_vps_keywords", []) if kw in full_l)
    vps_hits = sum(1 for kw in VPS_HINT_KEYWORDS if kw in full_l)

    if non_vps_hits > 0 and vps_hits == 0:
        return "non_vps", f"non_vps_keywords={non_vps_hits},vps_hints=0"
    if non_vps_hits >= 2 and vps_hits <= 1:
        return "non_vps", f"non_vps_keywords={non_vps_hits},vps_hints={vps_hits}"
    if vps_hits >= 2:
        return "vps", f"vps_hints={vps_hits}"
    if non_vps_hits > 0:
        return "non_vps", f"non_vps_keywords={non_vps_hits},vps_hints={vps_hits}"
    return "unknown", f"non_vps_keywords={non_vps_hits},vps_hints={vps_hits}"


def _detect_asset_type(
    title: str,
    description: str,
    vendor: str,
    db_path: Path | None = None,
) -> str:
    return _detect_asset_type_with_trace(title, description, vendor, db_path=db_path)[0]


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

    # 模式1: 年付 39.9 刀 / 季付28.88u / 续费 49.9 USD/年 / 续费价格：39.9USD/年付 / 两年付 79.8 USD
    patterns = [
        re.compile(
            r"(?:续费(?:价格|价)?|年付|季付|月付|半年付|两年付|三年付)\s*[:：]?\s*(?:(\$|¥|￥|€|c\$|hk\$))?\s*(\d+(?:\.\d{1,2})?)\s*"
            r"(usd|cad|eur|hkd|jpy|cny|rmb|加元|加币|美元|美刀|刀|欧元|欧|港币|港元|日元|元|u)?\s*(?:/\s*(三年|两年|半年|年|月|季|yr|year|mo|month)(?:付)?)?",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:(\$|¥|￥|€|c\$|hk\$))?\s*(\d+(?:\.\d{1,2})?)\s*"
            r"(usd|cad|eur|hkd|jpy|cny|rmb|加元|加币|美元|美刀|刀|欧元|欧|港币|港元|日元|u)\s*/\s*(三年|两年|半年|年|月|季|yr|year|mo|month|quarter)(?:付)?",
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
            elif "两年付" in full_match:
                billing_cycle = "biennial"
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
            r"(20[2-9]\d)\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?\s*(?:到期|截止)",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:到期(?:时间|日期)?|有效期至?|exp(?:ire)?s?)\s*[:：]?\s*"
            r"(20[2-9]\d)\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?",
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
            try:
                return (pub_dt + timedelta(days=days)).strftime("%Y-%m-%d")
            except OverflowError:
                pass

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
            if not is_next_year and (pub_dt - candidate) > timedelta(days=5):
                candidate = datetime(year + 1, month, day, tzinfo=timezone.utc)
            return candidate.strftime("%Y-%m-%d")
        except (ValueError, OverflowError):
            pass

    # 4. 兜底匹配普通完整日期（跳过紧跟在「交易日期」后的日期，并过滤早于 pub_dt - 3 天的过去日期）
    cleaned = re.sub(r"交易日期\s*[:：]?\s*20[2-9]\d\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*[日号]?", " ", text)
    for m_fallback in re.finditer(
        r"(20[2-9]\d)\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?",
        cleaned,
    ):
        year, month, day = int(m_fallback.group(1)), int(m_fallback.group(2)), int(m_fallback.group(3))
        try:
            cand_dt = datetime(year, month, day, tzinfo=timezone.utc)
        except ValueError:
            continue
        if (pub_dt - cand_dt) > timedelta(days=3):
            continue
        return cand_dt.strftime("%Y-%m-%d")

    return None


def _extract_pricing_with_trace(
    title: str,
    description: str,
    pub_dt: datetime,
    sku_info: dict[str, Any] | None,
    db_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    fx_rates = get_effective_fx_rates(db_path=db_path)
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

    residual_value_cny: float | None = calculate_residual_value(
        renew_price,
        renew_currency,
        billing_cycle,
        expire_date,
        pub_dt,
        fx_rates=fx_rates,
    )

    price_mode = "unknown"
    ask_price_cny: float | None = None
    net_premium_cny: float | None = None
    matched_rule = "none"

    def _finish(rule_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
        eff_renew_price = None if (used_default_renew and residual_value_cny is None) else renew_price
        eff_renew_cur = None if (used_default_renew and residual_value_cny is None) else renew_currency
        eff_cycle = None if (used_default_renew and residual_value_cny is None) else billing_cycle
        pricing_dict = {
            "price_mode": price_mode,
            "ask_price_cny": ask_price_cny,
            "renew_price": eff_renew_price,
            "renew_currency": eff_renew_cur,
            "billing_cycle": eff_cycle,
            "expire_date": expire_date,
            "residual_value_cny": residual_value_cny,
            "net_premium_cny": net_premium_cny,
        }
        trace_dict = {
            "price_mode": price_mode,
            "matched_rule": rule_name,
            "renew_price": eff_renew_price,
            "renew_currency": eff_renew_cur,
            "billing_cycle": eff_cycle,
            "used_default_renew": used_default_renew,
            "expire_date": expire_date,
            "residual_value_cny": residual_value_cny,
            "ask_price_cny": ask_price_cny,
            "net_premium_cny": net_premium_cny,
        }
        return pricing_dict, trace_dict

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
        price_mode = "residual_plus"
        net_premium_cny = _round_half_up(float(m_calc_pair.group(1)), 2)
        ask_price_cny = _round_half_up(float(m_calc_pair.group(2)), 2)
        return _finish("nodeseek_calculator")

    # 0b. 计算器标准模板显式「明盘」字段（允许 0 <= price <= 100000，支持 ¥0 或 ¥2026 等特殊金额精确往返，
    #     绝不放宽下文普通论坛自由文本猜价的最低价与年份黑名单）
    m_calc_explicit_ask = re.search(
        r"(?:🧾\s*明盘\s*[:：]\s*(?:¥|￥)?\s*(\d+(?:\.\d{1,2})?)|"
        r"明盘\s*(\d+(?:\.\d{1,2})?)\s*元出)",
        full_text,
    )
    if m_calc_explicit_ask:
        raw_ask = Decimal(m_calc_explicit_ask.group(1) or m_calc_explicit_ask.group(2))
        if Decimal("0") <= raw_ask <= Decimal("100000"):
            ask_price_cny = _round_half_up(raw_ask, 2)
            price_mode = "total"
            if residual_value_cny is not None:
                net_premium_cny = _round_half_up(Decimal(str(ask_price_cny)) - Decimal(str(residual_value_cny)), 2)
            return _finish("calculator_explicit_ask")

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
            delta_cny = _to_cny(amt, cur, fx_rates=fx_rates)
            if sign_tok in {"-", "减", "折价"}:
                delta_cny = -delta_cny
            net_premium_cny = round(delta_cny, 2)
        else:
            net_premium_cny = 0.0
        if residual_value_cny is not None:
            ask_price_cny = round(residual_value_cny + net_premium_cny, 2)
        return _finish("residual_plus")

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
        prem_cny = _to_cny(amt, cur, fx_rates=fx_rates)
        if kw in {"折价", "立减"}:
            prem_cny = -prem_cny
        net_premium_cny = round(prem_cny, 2)
        if residual_value_cny is not None:
            ask_price_cny = round(residual_value_cny + net_premium_cny, 2)
        return _finish("premium_keyword")

    if re.search(r"(?:原价出|平价出|原价转|原价收|不溢价|零溢价)", full_text):
        price_mode = "premium"
        net_premium_cny = 0.0
        if residual_value_cny is not None:
            ask_price_cny = residual_value_cny
        return _finish("premium_at_par")

    # 3. 一口总价模式（先看明盘/一口价/总价，再看明确的货币金额）
    # 剔除续费价片段与单独的「剩余价值：XX元」说明，以免把续费价或残值当成一口总价
    renew_strip_re = re.compile(
        r"(?:(?:续费(?:价格|价)?|年付|季付|月付|半年付|两年付|三年付)\s*[:：]?\s*(?:\$|¥|￥|€|c\$|hk\$)?\s*\d+(?:\.\d{1,2})?\s*"
        r"(?:usd|cad|eur|hkd|jpy|cny|rmb|刀|u|元|欧|加元|加币)?(?:/(?:三年|两年|半年|年|月|季)付?)?(?:（约\s*\d+(?:\.\d{1,2})?\s*元）)?|"
        r"(?:\$|¥|￥|€|c\$|hk\$)?\s*\d+(?:\.\d{1,2})?\s*(?:usd|cad|eur|hkd|jpy|cny|rmb|刀|u|元|欧|加元|加币)\s*/\s*(?:三年|两年|半年|年|月|季|yr|year|mo|month)付?|"
        r"(?:剩余价值|残值)\s*[:：]\s*(?:¥|￥)?\s*\d+(?:\.\d{1,2})?\s*(?:元|cny|rmb)?)",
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

    for cand_name, candidate_text in (("title", sanitized_title), ("full", sanitized_full)):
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
                ask_price_cny = _to_cny(amt, cur, fx_rates=fx_rates)
                price_mode = "total"
                if residual_value_cny is not None:
                    net_premium_cny = round(ask_price_cny - residual_value_cny, 2)
                return _finish(f"total_price:{cand_name}:p{idx}")

    return _finish(matched_rule)


def _extract_pricing(
    title: str,
    description: str,
    pub_dt: datetime,
    sku_info: dict[str, Any] | None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    return _extract_pricing_with_trace(title, description, pub_dt, sku_info, db_path=db_path)[0]


def _is_trade_post_with_trace(
    title: str,
    description: str,
    category: str,
    db_path: Path | None = None,
) -> tuple[bool, str]:
    if (category or "").strip().lower() == "trade":
        return True, "category=trade"
    m_act = TRADE_ACTION_RE.search(title)
    if m_act:
        # 要求包含价格/溢价/残值或已知商家，避免普通讨论帖如 "出问题了" 被误判
        if re.search(
            r"(?:溢价|剩余价值|残值|明盘|一口价|\d+\s*(?:元|r|rmb|刀|u|¥|\$)|大妈|dmit|瓦工|bwh|vmiss|绿云|爪云|奶爸)",
            title,
            re.IGNORECASE,
        ):
            return True, f"title_action+price_or_vendor:{m_act.group(0).strip()}"
        title_l = title.lower()
        full_l = f"{title}\n{description}".lower()
        catalog = load_vendor_catalog(db_path=db_path, include_disabled=False)
        for vendor in catalog.get("vendors", []):
            alias_hit = _vendor_matches_text_detail(title_l, title_l, full_l, vendor)
            if alias_hit is not None:
                return True, f"title_action+catalog_vendor:{vendor['name']}({alias_hit})"
        return False, "title_action_without_price_or_vendor"
    return False, "not_trade_category_and_no_action"


def is_trade_post(
    title: str,
    description: str,
    category: str,
    db_path: Path | None = None,
) -> bool:
    return _is_trade_post_with_trace(title, description, category, db_path=db_path)[0]


def _build_compact_sku_catalog_prompt(
    rule_vendor: str | None = None,
    db_path: Path | None = None,
    max_chars: int = 2500,
) -> str:
    """
    动态构建紧凑的已启用厂家/SKU 词典清单注入 LLM Prompt：
    - 若规则初解析已命中具体商家（非 Unknown / NonVPS），优先将该商家置顶；
    - 其余商家按 priority 升序、vendor_id 升序排列；
    - 统一按完整 SKU 条目严格控制在 <= max_chars（含省略标记），绝不截断单个 sku_key。
    """
    budget = max(120, int(max_chars))
    catalog = load_vendor_catalog(db_path=db_path, include_disabled=False)
    vendors = list(catalog.get("vendors", []))
    if not vendors:
        return "（当前词典为空）"

    norm_rule_vendor = (rule_vendor or "").strip().lower()
    has_focus = bool(norm_rule_vendor and norm_rule_vendor not in {"unknown", "nonvps"})

    def _sort_key(v: dict[str, Any]) -> tuple[int, int, str]:
        vname = str(v.get("name") or "").strip().lower()
        vid = str(v.get("id") or "").strip().lower()
        is_focus = 0 if (has_focus and (vname == norm_rule_vendor or vid == norm_rule_vendor)) else 1
        return (is_focus, int(v.get("priority", 2)), vid)

    ordered = sorted(vendors, key=_sort_key)
    ellipsis_line = "...（其余低优先级条目省略）"
    ellipsis_reserve = len(ellipsis_line) + 1  # 含换行符

    lines: list[str] = []
    used_chars = 0
    truncated = False

    for v in ordered:
        vid = str(v.get("id") or "").strip()
        vname = str(v.get("name") or "").strip()
        skus = v.get("skus", []) or []
        sku_tokens: list[str] = []
        for s in skus:
            sk = str(s.get("sku_key") or "").strip()
            if not sk or sk == "unknown" or sk.endswith(":general"):
                continue
            label = str(s.get("label") or "").strip()
            if label and label.lower() != sk.lower():
                sku_tokens.append(f"{sk}({label})")
            else:
                sku_tokens.append(sk)

        prefix = f"- {vname} [general={vid}:general]"
        sep_cost = 1 if lines else 0
        # 逐个完整 SKU 拼接，确保整段含省略标记严格 <= budget 且不切碎单个 sku_key
        max_line_len = budget - used_chars - sep_cost - ellipsis_reserve
        if max_line_len < len(prefix):
            truncated = True
            break

        if not sku_tokens:
            line = prefix
        else:
            line_parts: list[str] = []
            cur_len = len(prefix) + 2  # ": "
            for tok in sku_tokens:
                add_len = len(tok) + (2 if line_parts else 0)  # ", "
                if cur_len + add_len > max_line_len:
                    truncated = True
                    break
                line_parts.append(tok)
                cur_len += add_len
            line = f"{prefix}: {', '.join(line_parts)}" if line_parts else prefix

        lines.append(line)
        used_chars += sep_cost + len(line)
        if truncated:
            break

    if truncated:
        if lines and used_chars + 1 + len(ellipsis_line) <= budget:
            lines.append(ellipsis_line)
        elif not lines:
            return ellipsis_line[:budget]

    return "\n".join(lines)


def _extract_usage_tokens(data: dict[str, Any]) -> tuple[int, int, int]:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return 0, 0, 0

    def _to_int(val: Any) -> int:
        if isinstance(val, bool):
            return 0
        try:
            iv = int(val)
            return iv if iv > 0 else 0
        except (TypeError, ValueError):
            return 0

    prompt_tokens = _to_int(usage.get("prompt_tokens"))
    completion_tokens = _to_int(usage.get("completion_tokens"))
    total_tokens = _to_int(usage.get("total_tokens"))
    if total_tokens == 0 and (prompt_tokens > 0 or completion_tokens > 0):
        total_tokens = prompt_tokens + completion_tokens
    return prompt_tokens, completion_tokens, total_tokens


def _refine_with_llm(
    post: dict[str, Any],
    rule_result: dict[str, Any],
    db_path: Path | None = None,
    *,
    rule_status_reason: str = "",
    rule_direction_reason: str = "",
    llm_trace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = get_effective_ai_config(db_path=db_path)
    if not cfg["enabled"]:
        if llm_trace is not None:
            llm_trace["llm_called"] = False
            llm_trace["llm_status"] = "disabled"
        return rule_result

    # 1. 单轮调用上限检查
    round_budget = _LLM_ROUND_BUDGET.get()
    if round_budget is not None and round_budget.limit > 0 and round_budget.used >= round_budget.limit:
        round_budget.skipped += 1
        record_llm_quota_skipped(db_path=db_path)
        if llm_trace is not None:
            llm_trace["llm_called"] = False
            llm_trace["llm_status"] = "quota_skipped_round"
        return rule_result

    # 2. 每日调用上限原子预占（有限配额下存储异常严格 fail-closed 熔断）
    max_per_day = int(cfg.get("max_calls_per_day", 200))
    allowed_today, usage_day, quota_status = try_reserve_llm_daily_quota(max_per_day, db_path=db_path)
    if not allowed_today:
        if llm_trace is not None:
            llm_trace["llm_called"] = False
            llm_trace["llm_status"] = (
                "quota_storage_error" if quota_status == "storage_error" else "quota_skipped_daily"
            )
        return rule_result

    if round_budget is not None:
        round_budget.used += 1

    if llm_trace is not None:
        llm_trace["llm_called"] = True

    catalog_prompt = _build_compact_sku_catalog_prompt(
        rule_vendor=str(rule_result.get("vendor") or ""),
        db_path=db_path,
        max_chars=2500,
    )

    prompt = (
        "你是 NodeSeek VPS 二手交易解析器。请根据帖子标题和正文，仅输出严格 JSON 对象，不要附加 markdown 代码块或解释。\n"
        "字段要求（严格 JSON）：\n"
        "- asset_type: 'vps' 或 'non_vps'\n"
        "- direction: 'sell' | 'buy' | 'unknown'\n"
        "- trade_status: 'active' | 'closed'（仅当帖子明确已出/已收/已封帖结束时为 'closed'；「出完封帖」「尚未封帖」或「第一台已出还剩一台」等仍为 'active'）\n"
        "- vendor: 优先使用下方清单中的标准商家名，未命中填 'Unknown'\n"
        "- sku_key: 必须严格从下方清单中选择标准 sku_key；若确认商家但无匹配型号则填对应 <vendor_id>:general；完全不确定填 'unknown'，严禁臆造\n"
        "- sku_label: 可读机型名\n"
        "- price_mode: 'premium' | 'residual_plus' | 'total' | 'unknown'\n"
        "- ask_price_cny: 数字或 null（人民币一口总价）\n"
        "- net_premium_cny: 数字或 null（人民币净溢价，可为负数或0）\n"
        "- renew_price: 数字或 null\n"
        "- renew_currency: CNY/USD/CAD/EUR/HKD/JPY 或 null\n"
        "- billing_cycle: yearly/quarterly/monthly/semi_annual/biennial/triennial 或 null\n"
        "- expire_date: YYYY-MM-DD 或 null\n"
        "- transfer_type: 如 原油/改邮/Push 或空字符串\n\n"
        f"当前已启用厂家与标准 SKU 清单：\n{catalog_prompt}\n\n"
        f"标题: {post.get('title', '')}\n"
        f"正文: {strip_html(post.get('description', ''))[:600]}\n"
        f"规则初解析: {json.dumps(rule_result, ensure_ascii=False)}"
    )

    base_url = str(cfg["base_url"])
    model_name = str(cfg["model"])
    json_mode = str(cfg.get("json_mode") or "auto").strip().lower()
    cache_epoch = get_llm_json_mode_cache_epoch()
    # json_mode == "on" 强制尝试 json_object（仅受已验证降级缓存约束）；"auto" 自动跳过推理模型
    if json_mode == "on":
        use_json_mode = not is_llm_json_mode_unsupported(base_url, model_name)
    elif json_mode == "auto":
        use_json_mode = (not is_reasoning_model(model_name)) and (
            not is_llm_json_mode_unsupported(base_url, model_name)
        )
    else:
        use_json_mode = False

    messages = [
        {"role": "system", "content": "你是结构化交易解析器，只输出合法 JSON 对象。"},
        {"role": "user", "content": prompt},
    ]

    json_fallback = False
    total_latency_ms = 0
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    call_success = False

    try:
        payload = build_ai_chat_payload(
            base_url=base_url,
            model=model_name,
            messages=messages,
            temperature=0.1,
            response_format={"type": "json_object"} if use_json_mode else None,
        )
        try:
            data, latency_ms = post_ai_chat_completion(
                base_url=base_url,
                api_key=str(cfg["api_key"]),
                payload=payload,
                timeout_seconds=float(cfg["timeout"]),
                max_bytes=MAX_AI_REFINE_RESPONSE_BYTES,
            )
            total_latency_ms += latency_ms
        except AIOutboundError as exc:
            total_latency_ms += int(exc.latency_ms or 0)
            if use_json_mode and exc.code == "http_error" and exc.status_code in {400, 422}:
                fallback_payload = build_ai_chat_payload(
                    base_url=base_url,
                    model=model_name,
                    messages=messages,
                    temperature=0.1,
                    response_format=None,
                )
                try:
                    data, retry_latency_ms = post_ai_chat_completion(
                        base_url=base_url,
                        api_key=str(cfg["api_key"]),
                        payload=fallback_payload,
                        timeout_seconds=float(cfg["timeout"]),
                        max_bytes=MAX_AI_REFINE_RESPONSE_BYTES,
                    )
                    total_latency_ms += retry_latency_ms
                except AIOutboundError as retry_exc:
                    total_latency_ms += int(retry_exc.latency_ms or 0)
                    raise
                # 仅当去掉 response_format 重试成功且配置代次未变时才写入降级缓存
                json_fallback = True
                mark_llm_json_mode_unsupported(base_url, model_name, expected_epoch=cache_epoch)
            else:
                raise

        prompt_tokens, completion_tokens, total_tokens = _extract_usage_tokens(data)

        raw_content = data["choices"][0]["message"].get("content")
        content = raw_content.strip() if isinstance(raw_content, str) else ""
        if not content:
            if llm_trace is not None:
                llm_trace["llm_status"] = "fallback_empty"
            return rule_result
        # 兼容部分模型带 ```json 包裹
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.DOTALL).strip()
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            if llm_trace is not None:
                llm_trace["llm_status"] = "fallback_invalid_json"
            return rule_result

        validated = LLMRefineOutput.model_validate(parsed)
        clean_fields = validated.model_dump(exclude_none=True)
        if not clean_fields:
            if llm_trace is not None:
                llm_trace["llm_status"] = "fallback_empty_fields"
            return rule_result

        merged = dict(rule_result)
        # 1) 规则已触发显式守卫（guard:*，含正文最新更新重开/剩余库存/将来/否定守卫）时，锁定 trade_status="active" 防止 LLM 覆写
        rule_guarded_active = rule_status_reason.startswith("guard:")
        # 2) 规则强命中标题完结标记或正文更新明确完结（desc_update_*）时，锁定 closed；标题强完结同时锁定明确买卖方向
        strong_title_closed = (
            rule_result.get("trade_status") == "closed"
            and rule_status_reason.startswith("title_")
        )
        strong_update_closed = (
            rule_result.get("trade_status") == "closed"
            and rule_status_reason.startswith("desc_update_")
        )
        strong_title_direction = (
            strong_title_closed
            and rule_result.get("direction") in {"sell", "buy"}
            and rule_direction_reason.startswith("title_")
        )

        merged.update(clean_fields)
        if rule_guarded_active:
            merged["trade_status"] = "active"
        elif strong_title_closed or strong_update_closed:
            merged["trade_status"] = "closed"
            if strong_title_direction:
                merged["direction"] = rule_result["direction"]
        elif merged.get("trade_status") not in VALID_TRADE_STATUSES:
            merged["trade_status"] = rule_result.get("trade_status", "active")

        _normalize_llm_vendor_sku(merged, db_path=db_path)
        merged["parse_source"] = "llm"
        merged["confidence"] = max(float(merged.get("confidence", 0.5)), 0.85)
        call_success = True
        if llm_trace is not None:
            llm_trace["llm_status"] = "applied_json_fallback" if json_fallback else "applied"
            llm_trace["llm_json_fallback"] = json_fallback
        return merged
    except Exception as exc:
        logger.warning("LLM 提纯失败，回退规则结果: %s", exc)
        if llm_trace is not None:
            llm_trace["llm_status"] = "fallback_error"
            llm_trace["llm_json_fallback"] = json_fallback
        return rule_result
    finally:
        # 仅在成功预占 calls += 1（status == "reserved"）时结算结果，杜绝 success_calls > calls
        if quota_status == "reserved":
            record_llm_usage_result(
                usage_day,
                success=call_success,
                json_fallback=json_fallback,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                latency_ms=total_latency_ms,
                db_path=db_path,
            )


def _parse_trade_post_core(
    post: dict[str, Any],
    *,
    allow_llm: bool = True,
    db_path: Path | None = None,
    fetched_at: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    t0 = time.monotonic()
    title = (post.get("title") or "").strip()
    description = strip_html(post.get("description") or "")
    category = (post.get("category") or "").strip()

    is_trade, is_trade_reason = _is_trade_post_with_trace(title, description, category, db_path=db_path)
    trace: dict[str, Any] = {
        "is_trade_post": {"matched": is_trade, "reason": is_trade_reason},
        "vendor": {"matched": "Unknown", "vendor_id": None, "alias": None, "location": None},
        "sku": {
            "sku_key": "unknown",
            "sku_label": "未知机型",
            "match_type": "none",
            "matched_pattern": None,
            "location": None,
            "excluded_skus": [],
        },
        "asset_type": {"value": "unknown", "reason": "not_evaluated"},
        "direction": {"value": "unknown", "reason": "not_evaluated"},
        "trade_status": {"value": "active", "reason": "not_evaluated"},
        "pricing": None,
        "needs_llm": False,
        "needs_llm_reasons": [],
        "llm_called": False,
        "llm_status": None,
        "llm_json_fallback": False,
        "latency_ms": 0,
    }

    if not is_trade:
        trace["latency_ms"] = int(round((time.monotonic() - t0) * 1000))
        return None, trace

    raw_pub_date = str(post.get("pub_date") or "").strip()
    effective_fetched_at = fetched_at if fetched_at is not None else post.get("fetched_at")
    pub_dt = (
        _try_parse_iso_datetime(raw_pub_date)
        or _try_parse_iso_datetime(str(effective_fetched_at or "").strip())
        or datetime.now(timezone.utc)
    )
    vendor, sku_key, sku_label, region, sku_info, sku_conf, match_trace = _match_vendor_and_sku_with_trace(
        title, description, db_path=db_path
    )
    trace["vendor"] = match_trace["vendor"]
    trace["sku"] = match_trace["sku"]

    asset_type, asset_reason = _detect_asset_type_with_trace(title, description, vendor, db_path=db_path)
    direction, direction_reason = _detect_direction_with_trace(title, description)
    trade_status, status_reason = _detect_trade_status(title, description)
    transfer_type = _detect_transfer_type(f"{title}\n{description}")

    trace["asset_type"] = {"value": asset_type, "reason": asset_reason}
    trace["direction"] = {"value": direction, "reason": direction_reason}
    trace["trade_status"] = {"value": trade_status, "reason": status_reason}

    if asset_type == "non_vps":
        non_vps_res = {
            "post_id": str(post.get("post_id", "sandbox")),
            "creator": post.get("creator") or "unknown",
            "direction": direction,
            "trade_status": trade_status,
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
            "pub_date": raw_pub_date,
            "is_demo": int(post.get("is_demo", 0)),
        }
        trace["latency_ms"] = int(round((time.monotonic() - t0) * 1000))
        return non_vps_res, trace

    pricing, pricing_trace = _extract_pricing_with_trace(title, description, pub_dt, sku_info, db_path=db_path)
    trace["pricing"] = pricing_trace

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
        "post_id": str(post.get("post_id", "sandbox")),
        "creator": post.get("creator") or "unknown",
        "direction": direction,
        "trade_status": trade_status,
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
        "pub_date": raw_pub_date,
        "is_demo": int(post.get("is_demo", 0)),
    }

    needs_llm_reasons: list[str] = []
    if result["asset_type"] == "vps":
        if result["confidence"] < 0.78:
            needs_llm_reasons.append(f"low_confidence({result['confidence']}<0.78)")
        if result["sku_key"] == "unknown":
            needs_llm_reasons.append("sku_unknown")
        elif result["sku_key"].endswith(":general"):
            needs_llm_reasons.append(f"sku_general({result['sku_key']})")
        if result["net_premium_cny"] is None and result["ask_price_cny"] is None:
            needs_llm_reasons.append("missing_price")

    should_trigger_llm = bool(needs_llm_reasons)
    trace["needs_llm"] = should_trigger_llm
    trace["needs_llm_reasons"] = needs_llm_reasons

    if allow_llm and should_trigger_llm:
        result = _refine_with_llm(
            post,
            result,
            db_path=db_path,
            rule_status_reason=status_reason,
            rule_direction_reason=direction_reason,
            llm_trace=trace,
        )
    elif should_trigger_llm and not allow_llm:
        trace["llm_status"] = "skipped_by_caller"
    else:
        trace["llm_status"] = "not_needed"

    trace["latency_ms"] = int(round((time.monotonic() - t0) * 1000))
    return result, trace


def parse_trade_post(
    post: dict[str, Any],
    allow_llm: bool = True,
    db_path: Path | None = None,
    fetched_at: str | None = None,
) -> dict[str, Any] | None:
    """
    将一条 raw_post 解析为 trade_record dict；若不属于交易帖返回 None。
    价格解析参考时间优先使用合法的 pub_date；若 pub_date 缺失或非法，则回退使用
    原始 fetched_at（显式参数优先，其次 post["fetched_at"]），但落库 pub_date 始终保持原值
    （绝不把 fetched_at 写成 pub_date）。
    """
    result, _trace = _parse_trade_post_core(
        post,
        allow_llm=allow_llm,
        db_path=db_path,
        fetched_at=fetched_at,
    )
    return result


def debug_parse_trade_post(
    post: dict[str, Any],
    *,
    allow_llm: bool = False,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """
    纯只读解析调试沙箱：复用与生产完全一致的规则/LLM 解析逻辑，返回结构化解析结果与完整命中 trace；
    严禁写入 raw_posts/trade_records、严禁清理缓存或触发推送。
    """
    sandbox_post = {
        "post_id": str(post.get("post_id") or "sandbox"),
        "creator": str(post.get("creator") or "sandbox_user"),
        "title": str(post.get("title") or ""),
        "description": str(post.get("description") or ""),
        "category": str(post.get("category") or "trade"),
        "pub_date": str(post.get("pub_date") or datetime.now(timezone.utc).isoformat()),
        "is_demo": 0,
    }
    result, trace = _parse_trade_post_core(
        sandbox_post,
        allow_llm=allow_llm,
        db_path=db_path,
    )
    return {
        "is_trade_post": bool(trace["is_trade_post"]["matched"]),
        "result": result,
        "trace": trace,
    }

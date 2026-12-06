from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from statistics import median
import threading
from typing import Any, Callable, Literal

from sqlalchemy import and_, delete, desc, func, or_, select, update
from sqlalchemy.engine import Connection

from app.admin_store import (
    AIOutboundError,
    AdminValidationError,
    _extract_valid_completion_content,
    build_ai_chat_payload,
    bump_digest_revision_in_conn,
    get_digest_settings,
    get_effective_ai_config,
    get_effective_display_timezone,
    get_effective_notify_config,
    get_sku_catalog_from_conn,
    post_ai_chat_completion,
    record_llm_usage_result,
    try_reserve_llm_daily_quota,
)
from app.analyzer import (
    _compute_sku_sell_medians,
    _is_concrete_sku,
    _is_within_window,
    _resolve_domain_baseline_ref_dt,
    _try_parse_utc_datetime,
)
from app.cache import api_cache
from app.db import (
    ADVISORY_LOCK_DIGEST,
    alerts,
    dialect_insert,
    flip_pairs,
    get_engine,
    get_write_conn,
    market_digests,
    mode_condition,
    trade_records,
)

logger = logging.getLogger(__name__)

_SEVERITY_WEIGHT = {"high": 3, "medium": 2, "low": 1, "info": 0}
_PERIOD_LABELS = {"daily": "日报", "weekly": "周报"}
DIGEST_GENERATING_STALE_SECONDS = 600  # 10 分钟视为生成占位卡死
DIGEST_PUSHING_STALE_SECONDS = 300  # 5 分钟视为推送占位卡死
DIGEST_PUSH_RETRY_BACKOFF_SECONDS = (120, 600, 1800)  # 失败退避：2m / 10m / 30m
DIGEST_MAX_PUSH_ATTEMPTS = len(DIGEST_PUSH_RETRY_BACKOFF_SECONDS) + 1  # 共 4 次（首推 + 3 次退避重试）
_ALERT_TYPE_CN = {
    "bargain_drop": "低价漏油",
    "price_spike": "高溢价偏离",
    "flip_loop": "低收高出闭环",
    "high_freq_trader": "高频出货",
}


_MONOTONIC_UTC_LOCK = threading.Lock()
_LAST_MONOTONIC_UTC: datetime | None = None


def _next_monotonic_utc() -> datetime:
    """进程内严格单调递增 UTC 时间戳，确保同微秒并发手动生成简报也具备可比较的先后顺序。"""
    global _LAST_MONOTONIC_UTC
    with _MONOTONIC_UTC_LOCK:
        cur = datetime.now(timezone.utc)
        if _LAST_MONOTONIC_UTC is not None and cur <= _LAST_MONOTONIC_UTC:
            cur = _LAST_MONOTONIC_UTC + timedelta(microseconds=1)
        _LAST_MONOTONIC_UTC = cur
        return cur


def _now_utc(now_dt: datetime | None = None) -> datetime:
    ref = now_dt if now_dt is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        return ref.replace(tzinfo=timezone.utc)
    return ref.astimezone(timezone.utc)


def _to_display_dt(dt_utc: datetime, db_path: Path | None = None) -> datetime:
    tz = get_effective_display_timezone(db_path=db_path)
    try:
        return dt_utc.astimezone(tz)
    except (OverflowError, OSError, ValueError):
        return dt_utc


def compute_digest_key(
    period_type: Literal["daily", "weekly"],
    is_demo: int,
    ref_dt: datetime,
    db_path: Path | None = None,
) -> tuple[str, str]:
    """按展示时区生成幂等 digest_key 及可读期次标签。"""
    local_dt = _to_display_dt(ref_dt, db_path=db_path)
    demo_flag = 1 if int(is_demo) == 1 else 0
    if period_type == "weekly":
        iso_year, iso_week, _ = local_dt.isocalendar()
        label = f"{iso_year}-W{iso_week:02d}"
        return f"weekly:{demo_flag}:{label}", label
    label = local_dt.strftime("%Y-%m-%d")
    return f"daily:{demo_flag}:{label}", label


def _row_to_digest_dict(row: Any) -> dict[str, Any]:
    try:
        stats = json.loads(row["stats_json"] or "{}")
        if not isinstance(stats, dict):
            stats = {}
    except json.JSONDecodeError:
        stats = {}
    return {
        "id": int(row["id"]),
        "digest_key": str(row["digest_key"]),
        "period_type": str(row["period_type"]),
        "is_demo": int(row["is_demo"]),
        "period_start": str(row["period_start"]),
        "period_end": str(row["period_end"]),
        "title": str(row["title"]),
        "summary_md": str(row["summary_md"]),
        "stats": stats,
        "source": str(row["source"]),
        "ai_model": row["ai_model"],
        "status": str(row.get("status") or "ready"),
        "push_status": str(row.get("push_status") or "idle"),
        "content_version": int(row.get("content_version") or 1),
        "push_attempt_count": int(row.get("push_attempt_count") or 0),
        "push_generation": int(row.get("push_generation") or 0),
        "next_push_retry_at": row.get("next_push_retry_at"),
        "pushed_at": row["pushed_at"],
        "created_at": str(row["created_at"]),
        "updated_at": row.get("updated_at"),
    }


def _compute_digest_next_retry_at(attempt_count: int, ref_dt: datetime) -> str | None:
    attempts = max(1, int(attempt_count))
    if attempts < DIGEST_MAX_PUSH_ATTEMPTS:
        delay = DIGEST_PUSH_RETRY_BACKOFF_SECONDS[attempts - 1]
        return (ref_dt + timedelta(seconds=delay)).isoformat()
    return None


def _render_rules_markdown(
    period_type: Literal["daily", "weekly"],
    period_label: str,
    stats: dict[str, Any],
) -> str:
    period_cn = _PERIOD_LABELS[period_type]
    vol = stats.get("volume") or {}
    hot_skus = stats.get("hot_skus") or []
    movers = stats.get("price_movers") or {}
    risers = movers.get("risers") or []
    fallers = movers.get("fallers") or []
    feat_alerts = stats.get("featured_alerts") or []
    top_flips = stats.get("top_flips") or []

    lines: list[str] = [
        f"## 市场体量概览（{period_cn} · {period_label}）",
        (
            f"- 窗口内共捕捉 **{vol.get('total_trades', 0)}** 条 VPS 交易（卖单 Ask **{vol.get('ask_count', 0)}** / "
            f"求购 Bid **{vol.get('bid_count', 0)}** / 已完结 **{vol.get('closed_count', 0)}**），"
            f"覆盖 **{vol.get('active_vendors', 0)}** 家活跃商家。"
        ),
        (
            f"- 同期新增风险预警 **{vol.get('new_alerts', 0)}** 条，识别低收高出闭环 **{vol.get('new_flips', 0)}** 组。"
        ),
    ]

    lines.append("")
    lines.append("## 热门机型 Top 5")
    if hot_skus:
        for idx, item in enumerate(hot_skus, start=1):
            med_txt = (
                f"，窗口卖单净溢价中位数 ¥{item['median_premium_cny']:.0f}"
                if item.get("median_premium_cny") is not None
                else ""
            )
            lines.append(
                f"{idx}. **{item['sku_label']}**（{item['vendor']}）：{item['count']} 条"
                f"（Ask {item['ask_count']} / Bid {item['bid_count']}{med_txt}）"
            )
    else:
        lines.append("- 本窗口暂无活跃具体机型样本。")

    lines.append("")
    lines.append("## 净溢价涨跌幅榜（对比滑动基准）")
    if risers:
        lines.append("**溢价上行 Top 3：**")
        for r in risers:
            lines.append(
                f"- {r['sku_label']}：窗口中位 ¥{r['window_median_cny']:.0f} vs 基准 ¥{r['baseline_median_cny']:.0f}"
                f"（+¥{r['delta_cny']:.0f}，样本 {r['sample_count']}）"
            )
    if fallers:
        lines.append("**溢价回落 Top 3：**")
        for f_item in fallers:
            lines.append(
                f"- {f_item['sku_label']}：窗口中位 ¥{f_item['window_median_cny']:.0f} vs 基准 ¥{f_item['baseline_median_cny']:.0f}"
                f"（-¥{abs(f_item['delta_cny']):.0f}，样本 {f_item['sample_count']}）"
            )
    if not risers and not fallers:
        lines.append("- 本窗口暂无满足样本门槛（>=2 条卖单净溢价）的明显涨跌偏离机型。")

    lines.append("")
    lines.append("## 低价漏油与高溢价异动精选")
    if feat_alerts:
        for a in feat_alerts:
            t_label = _ALERT_TYPE_CN.get(str(a.get("alert_type") or ""), str(a.get("alert_type") or "预警"))
            lines.append(f"- [{t_label}] {a['title']}：{a['summary']}")
    else:
        lines.append("- 本窗口暂无显著低价漏油或高溢价异动。")

    lines.append("")
    lines.append("## 高频倒手动态")
    if top_flips:
        for fp in top_flips:
            lines.append(
                f"- **{fp['creator']}** · {fp['sku_label']}：估算价差 ¥{fp['profit_cny']:.0f}，"
                f"持仓约 {fp['hold_days']:.1f} 天"
            )
    else:
        lines.append("- 本窗口暂未发现新增低收高出闭环。")

    return "\n".join(lines).strip()


def _try_polish_digest_with_ai(
    period_type: Literal["daily", "weekly"],
    period_label: str,
    stats: dict[str, Any],
    *,
    db_path: Path | None = None,
) -> tuple[str | None, str | None, str | None]:
    """
    可选 AI 简报润色：严格复用每日配额预占与安全出站发送器；
    任何未启用、超配额、存储故障或调用失败均平滑返回 (None, None, fallback_reason)。
    """
    ai_cfg = get_effective_ai_config(db_path=db_path)
    if ai_cfg.get("source") == "error":
        return None, None, "ai_config_error"
    if not ai_cfg.get("enabled"):
        return None, None, "ai_disabled"

    base_url = str(ai_cfg.get("base_url") or "").strip()
    api_key = str(ai_cfg.get("api_key") or "").strip()
    model = str(ai_cfg.get("model") or "").strip()
    timeout_seconds = float(ai_cfg.get("timeout_seconds") or 15.0)
    max_calls_per_day = int(ai_cfg.get("max_calls_per_day") or 0)
    if not base_url or not api_key or not model:
        return None, None, "ai_disabled"

    allowed, quota_day, quota_status = try_reserve_llm_daily_quota(max_calls_per_day, db_path=db_path)
    if not allowed:
        return None, None, quota_status

    period_cn = _PERIOD_LABELS[period_type]
    compact_stats = json.dumps(stats, ensure_ascii=False, separators=(",", ":"))
    messages = [
        {
            "role": "system",
            "content": (
                "你是 VPS 二手交易行情分析师，请严格依据提供的 JSON 统计数据撰写简洁专业的中文行情简报（Markdown 格式）。"
                "要求：1) 严禁编造任何未出现在 JSON 中的数字、机型或用户名；2) 分为市场体量、热门机型、溢价异动与倒手动态 3~4 个短节；"
                "3) 总字数控制在 450 字以内，客观精炼，不要输出额外解释或代码块围栏。"
            ),
        },
        {
            "role": "user",
            "content": f"请生成 VPS 行情{period_cn}（期次 {period_label}），统计数据如下：\n{compact_stats}",
        },
    ]
    payload = build_ai_chat_payload(
        base_url=base_url,
        model=model,
        messages=messages,
        temperature=0.3,
        max_tokens=600,
    )

    try:
        data, latency_ms = post_ai_chat_completion(
            base_url=base_url,
            api_key=api_key,
            payload=payload,
            timeout_seconds=timeout_seconds,
        )
        content = _extract_valid_completion_content(data).strip()
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        p_tok = int(usage.get("prompt_tokens") or 0) if isinstance(usage.get("prompt_tokens"), int) else 0
        c_tok = int(usage.get("completion_tokens") or 0) if isinstance(usage.get("completion_tokens"), int) else 0
        t_tok = int(usage.get("total_tokens") or 0) if isinstance(usage.get("total_tokens"), int) else (p_tok + c_tok)
        if not content:
            if quota_status == "reserved":
                record_llm_usage_result(
                    quota_day,
                    success=False,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=t_tok,
                    latency_ms=latency_ms,
                    db_path=db_path,
                )
            return None, None, "ai_empty_response"

        if quota_status == "reserved":
            record_llm_usage_result(
                quota_day,
                success=True,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=t_tok,
                latency_ms=latency_ms,
                db_path=db_path,
            )
        return content, model, None
    except (AIOutboundError, AdminValidationError, Exception) as exc:
        lat_ms = exc.latency_ms if isinstance(exc, AIOutboundError) else 0
        err_reason = f"ai_{exc.code}" if isinstance(exc, AIOutboundError) else "ai_error"
        logger.warning("AI 简报润色失败，已平滑回退纯规则简报: reason=%s", err_reason)
        if quota_status == "reserved":
            record_llm_usage_result(
                quota_day,
                success=False,
                latency_ms=lat_ms,
                db_path=db_path,
            )
        return None, None, err_reason


def generate_market_digest(
    period_type: Literal["daily", "weekly"],
    *,
    is_demo: int = 0,
    use_ai: bool = True,
    now_dt: datetime | None = None,
    anchor: Literal["auto", "latest_data"] = "auto",
    initial_push_status: Literal["idle", "pending"] = "idle",
    expected_generating_claim_ts: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """
    聚合近 24h（日报）或近 7 天（周报）的 5 维市场统计，执行可选 AI 润色并按 digest_key 幂等 UPSERT 落库。
    """
    if period_type not in ("daily", "weekly"):
        raise ValueError(f"不支持的简报周期: {period_type}")
    if anchor not in ("auto", "latest_data"):
        raise ValueError(f"不支持的锚点模式: {anchor}")

    demo_flag = 1 if int(is_demo) == 1 else 0
    window_days = 1 if period_type == "daily" else 7
    now_utc = _now_utc(now_dt) if now_dt is not None else _next_monotonic_utc()
    engine = get_engine(db_path=db_path)

    with engine.connect() as conn:
        domain_trade_cond = trade_records.c.is_demo == demo_flag
        domain_alert_cond = alerts.c.is_demo == demo_flag
        domain_flip_cond = flip_pairs.c.is_demo == demo_flag

        if demo_flag == 1 or anchor == "latest_data":
            ref_dt = _resolve_domain_baseline_ref_dt(conn, domain_trade_cond) or now_utc
        else:
            ref_dt = now_utc

        try:
            period_start_dt = ref_dt - timedelta(days=window_days)
        except OverflowError:
            period_start_dt = ref_dt

        sku_catalog = get_sku_catalog_from_conn(conn)
        baseline_medians = _compute_sku_sell_medians(conn, domain_trade_cond)

        trade_rows = conn.execute(
            select(
                trade_records.c.post_id,
                trade_records.c.vendor,
                trade_records.c.sku_key,
                trade_records.c.sku_label,
                trade_records.c.direction,
                trade_records.c.trade_status,
                trade_records.c.net_premium_cny,
                trade_records.c.ask_price_cny,
                trade_records.c.pub_date,
            ).where(and_(domain_trade_cond, trade_records.c.asset_type == "vps"))
        ).mappings().all()

        alert_rows = conn.execute(
            select(
                alerts.c.id,
                alerts.c.alert_key,
                alerts.c.alert_type,
                alerts.c.severity,
                alerts.c.sku_key,
                alerts.c.title,
                alerts.c.summary,
                alerts.c.created_at,
            )
            .where(domain_alert_cond)
            .order_by(desc(alerts.c.created_at), desc(alerts.c.id))
        ).mappings().all()

        flip_rows = conn.execute(
            select(
                flip_pairs.c.id,
                flip_pairs.c.creator,
                flip_pairs.c.sku_key,
                flip_pairs.c.sku_label,
                flip_pairs.c.profit_cny,
                flip_pairs.c.hold_days,
                flip_pairs.c.sell_date,
            )
            .where(domain_flip_cond)
            .order_by(desc(flip_pairs.c.profit_cny), desc(flip_pairs.c.id))
        ).mappings().all()

    # 1. 窗口过滤与 5 维聚合
    total_trades = 0
    ask_count = 0
    bid_count = 0
    closed_count = 0
    active_vendors: set[str] = set()

    sku_stats: dict[str, dict[str, Any]] = {}
    concrete_ask_prems: dict[str, list[float]] = defaultdict(list)
    concrete_meta: dict[str, tuple[str, str]] = {}

    for r in trade_rows:
        dt = _try_parse_utc_datetime(r["pub_date"])
        if not _is_within_window(dt, ref_dt, window_days, require_not_after_ref=True):
            continue
        total_trades += 1
        direction = str(r["direction"] or "")
        if direction == "sell":
            ask_count += 1
        elif direction == "buy":
            bid_count += 1
        if str(r["trade_status"] or "") == "closed":
            closed_count += 1

        vendor = str(r["vendor"] or "").strip()
        if vendor and vendor != "Unknown":
            active_vendors.add(vendor)

        sk = str(r["sku_key"] or "")
        if sk and sk != "unknown":
            entry = sku_stats.get(sk)
            if entry is None:
                entry = {
                    "sku_key": sk,
                    "sku_label": str(r["sku_label"] or sk),
                    "vendor": vendor or "Unknown",
                    "count": 0,
                    "ask_count": 0,
                    "bid_count": 0,
                    "ask_prems": [],
                }
                sku_stats[sk] = entry
            entry["count"] += 1
            if direction == "sell":
                entry["ask_count"] += 1
                if r["net_premium_cny"] is not None:
                    entry["ask_prems"].append(float(r["net_premium_cny"]))
            elif direction == "buy":
                entry["bid_count"] += 1

            if (
                direction == "sell"
                and r["net_premium_cny"] is not None
                and _is_concrete_sku(sk, vendor, sku_catalog=sku_catalog)
            ):
                concrete_ask_prems[sk].append(float(r["net_premium_cny"]))
                concrete_meta[sk] = (str(r["sku_label"] or sk), vendor)

    window_alerts: list[dict[str, Any]] = []
    for a in alert_rows:
        dt = _try_parse_utc_datetime(a["created_at"])
        if not _is_within_window(dt, ref_dt, window_days, require_not_after_ref=True):
            continue
        window_alerts.append(dict(a))

    window_flips: list[dict[str, Any]] = []
    for fp in flip_rows:
        dt = _try_parse_utc_datetime(fp["sell_date"])
        if not _is_within_window(dt, ref_dt, window_days, require_not_after_ref=True):
            continue
        window_flips.append(dict(fp))

    # 维度 2：最热机型 Top 5
    hot_sorted = sorted(
        sku_stats.values(),
        key=lambda x: (-int(x["count"]), -int(x["ask_count"]), str(x["sku_key"])),
    )[:5]
    hot_skus = [
        {
            "sku_key": item["sku_key"],
            "sku_label": item["sku_label"],
            "vendor": item["vendor"],
            "count": int(item["count"]),
            "ask_count": int(item["ask_count"]),
            "bid_count": int(item["bid_count"]),
            "median_premium_cny": round(float(median(item["ask_prems"])), 2) if item["ask_prems"] else None,
        }
        for item in hot_sorted
    ]

    # 维度 3：具体注册 SKU 净溢价涨跌幅榜（窗口 Ask 净溢价样本 >= 2 且有基准中位数）
    movers_all: list[dict[str, Any]] = []
    for sk, prems in concrete_ask_prems.items():
        if len(prems) < 2:
            continue
        base_info = baseline_medians.get(sk)
        if not base_info:
            continue
        base_med = float(base_info[0])
        win_med = round(float(median(prems)), 2)
        delta = round(win_med - base_med, 2)
        if delta == 0.0:
            continue
        label, vname = concrete_meta[sk]
        movers_all.append(
            {
                "sku_key": sk,
                "sku_label": label,
                "vendor": vname,
                "window_median_cny": win_med,
                "baseline_median_cny": round(base_med, 2),
                "delta_cny": delta,
                "sample_count": len(prems),
            }
        )

    risers = sorted(
        [m for m in movers_all if m["delta_cny"] > 0],
        key=lambda x: (-x["delta_cny"], -x["sample_count"], x["sku_key"]),
    )[:3]
    fallers = sorted(
        [m for m in movers_all if m["delta_cny"] < 0],
        key=lambda x: (x["delta_cny"], -x["sample_count"], x["sku_key"]),
    )[:3]

    # 维度 4：低价漏油与高溢价异动精选 Top 5
    price_alerts = [a for a in window_alerts if str(a.get("alert_type") or "") in {"bargain_drop", "price_spike"}]
    price_alerts.sort(
        key=lambda a: (
            -_SEVERITY_WEIGHT.get(str(a.get("severity") or "info").lower(), 0),
            str(a.get("created_at") or ""),
            int(a.get("id") or 0),
        ),
        reverse=False,
    )
    # 按严重度降序 + 创建时间降序
    price_alerts.sort(
        key=lambda a: (
            _SEVERITY_WEIGHT.get(str(a.get("severity") or "info").lower(), 0),
            str(a.get("created_at") or ""),
            int(a.get("id") or 0),
        ),
        reverse=True,
    )
    featured_alerts = [
        {
            "alert_key": str(a["alert_key"]),
            "alert_type": str(a["alert_type"]),
            "severity": str(a["severity"]),
            "sku_key": a.get("sku_key"),
            "title": str(a["title"]),
            "summary": str(a["summary"]),
            "created_at": str(a["created_at"]),
        }
        for a in price_alerts[:5]
    ]

    # 维度 5：高频倒手动态 Top 3
    window_flips.sort(key=lambda fp: (-float(fp["profit_cny"]), -int(fp["id"])))
    top_flips = [
        {
            "creator": str(fp["creator"]),
            "sku_key": str(fp["sku_key"]),
            "sku_label": str(fp["sku_label"]),
            "profit_cny": round(float(fp["profit_cny"]), 2),
            "hold_days": round(float(fp["hold_days"]), 1),
            "sell_date": str(fp["sell_date"]),
        }
        for fp in window_flips[:3]
    ]

    digest_key, period_label = compute_digest_key(period_type, demo_flag, ref_dt, db_path=db_path)
    period_cn = _PERIOD_LABELS[period_type]
    demo_prefix = "[演示] " if demo_flag == 1 else ""
    title = f"{demo_prefix}VPS 行情{period_cn} · {period_label}"

    stats: dict[str, Any] = {
        "period_label": period_label,
        "window_days": window_days,
        "volume": {
            "total_trades": total_trades,
            "ask_count": ask_count,
            "bid_count": bid_count,
            "closed_count": closed_count,
            "active_vendors": len(active_vendors),
            "new_alerts": len(window_alerts),
            "new_flips": len(window_flips),
        },
        "hot_skus": hot_skus,
        "price_movers": {
            "risers": risers,
            "fallers": fallers,
        },
        "featured_alerts": featured_alerts,
        "top_flips": top_flips,
    }

    summary_md = _render_rules_markdown(period_type, period_label, stats)
    source = "rules"
    ai_model: str | None = None
    ai_fallback_reason: str | None = None

    if use_ai:
        ai_md, used_model, fallback_reason = _try_polish_digest_with_ai(
            period_type,
            period_label,
            stats,
            db_path=db_path,
        )
        if ai_md:
            summary_md = ai_md
            source = "llm"
            ai_model = used_model
        else:
            ai_fallback_reason = fallback_reason

    created_at_iso = now_utc.isoformat()
    stats_json = json.dumps(stats, ensure_ascii=False)

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_DIGEST) as conn:
        if expected_generating_claim_ts is not None:
            # 定时生成严格按 claim_ts 做 CAS 回写，已被接管或被管理员手动重生成则静默放弃，绝不覆盖新正文
            res = conn.execute(
                update(market_digests)
                .where(
                    and_(
                        market_digests.c.digest_key == digest_key,
                        market_digests.c.status == "generating",
                        market_digests.c.updated_at == expected_generating_claim_ts,
                    )
                )
                .values(
                    period_start=period_start_dt.isoformat(),
                    period_end=ref_dt.isoformat(),
                    title=title,
                    summary_md=summary_md,
                    stats_json=stats_json,
                    source=source,
                    ai_model=ai_model,
                    status="ready",
                    push_status=initial_push_status,
                    pushed_at=None,
                    content_version=market_digests.c.content_version + 1,
                    push_attempt_count=0,
                    push_generation=0,
                    next_push_retry_at=None,
                    created_at=created_at_iso,
                    updated_at=created_at_iso,
                )
            )
            if int(res.rowcount or 0) == 0:
                logger.info(
                    "定时简报生成占位已被接管或已由手动重生成覆盖，放弃过期回写: digest_key=%s",
                    digest_key,
                )
                return {
                    "digest_key": digest_key,
                    "committed": False,
                    "stale_claim_aborted": True,
                    "ai_fallback_reason": ai_fallback_reason,
                }
            bump_digest_revision_in_conn(conn, created_at_iso)
            saved_row = conn.execute(
                select(market_digests).where(market_digests.c.digest_key == digest_key)
            ).mappings().first()
        else:
            # 手动生成并发防逆序覆盖：若已有同 key 的 ready 简报且其发起时刻晚于本次开始时刻，放弃过期写回
            existing_row = conn.execute(
                select(market_digests).where(market_digests.c.digest_key == digest_key)
            ).mappings().first()
            if existing_row is not None and str(existing_row.get("status") or "ready") == "ready":
                existing_created_dt = _try_parse_utc_datetime(existing_row.get("created_at"))
                if existing_created_dt is not None and existing_created_dt > now_utc:
                    logger.info(
                        "手动简报生成已完成，但库内已存在更新发起时刻的简报版本，放弃逆序覆盖: digest_key=%s",
                        digest_key,
                    )
                    stale_out = _row_to_digest_dict(existing_row)
                    stale_out["committed"] = False
                    stale_out["stale_generation_aborted"] = True
                    stale_out["ai_fallback_reason"] = ai_fallback_reason
                    return stale_out

            stmt = dialect_insert(conn, market_digests).values(
                digest_key=digest_key,
                period_type=period_type,
                is_demo=demo_flag,
                period_start=period_start_dt.isoformat(),
                period_end=ref_dt.isoformat(),
                title=title,
                summary_md=summary_md,
                stats_json=stats_json,
                source=source,
                ai_model=ai_model,
                status="ready",
                push_status=initial_push_status,
                content_version=1,
                push_attempt_count=0,
                push_generation=0,
                next_push_retry_at=None,
                pushed_at=None,
                created_at=created_at_iso,
                updated_at=created_at_iso,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["digest_key"],
                set_={
                    "period_start": stmt.excluded.period_start,
                    "period_end": stmt.excluded.period_end,
                    "title": stmt.excluded.title,
                    "summary_md": stmt.excluded.summary_md,
                    "stats_json": stmt.excluded.stats_json,
                    "source": stmt.excluded.source,
                    "ai_model": stmt.excluded.ai_model,
                    "status": "ready",
                    "push_status": stmt.excluded.push_status,
                    "content_version": market_digests.c.content_version + 1,
                    "push_attempt_count": 0,
                    "push_generation": 0,
                    "next_push_retry_at": None,
                    "pushed_at": None,
                    "created_at": stmt.excluded.created_at,
                    "updated_at": stmt.excluded.updated_at,
                },
            )
            conn.execute(stmt)
            bump_digest_revision_in_conn(conn, created_at_iso)
            saved_row = conn.execute(
                select(market_digests).where(market_digests.c.digest_key == digest_key)
            ).mappings().first()

    api_cache.clear()
    result = _row_to_digest_dict(saved_row)
    result["ai_fallback_reason"] = ai_fallback_reason
    return result


def list_market_digests(
    conn: Connection,
    *,
    period: str = "all",
    mode: str = "all",
    limit: int = 10,
) -> list[dict[str, Any]]:
    eff_limit = max(1, min(50, int(limit)))
    conditions: list[Any] = [
        mode_condition(mode, market_digests.c.is_demo),
        market_digests.c.status == "ready",
    ]
    if period in ("daily", "weekly"):
        conditions.append(market_digests.c.period_type == period)
    rows = conn.execute(
        select(market_digests)
        .where(and_(*conditions))
        .order_by(desc(market_digests.c.period_end), desc(market_digests.c.created_at), desc(market_digests.c.id))
        .limit(eff_limit)
    ).mappings().all()
    return [_row_to_digest_dict(r) for r in rows]


def get_latest_market_digest(
    conn: Connection,
    *,
    period: str = "daily",
    mode: str = "all",
) -> dict[str, Any] | None:
    conditions: list[Any] = [
        mode_condition(mode, market_digests.c.is_demo),
        market_digests.c.status == "ready",
        market_digests.c.period_type == period,
    ]
    row = conn.execute(
        select(market_digests)
        .where(and_(*conditions))
        .order_by(desc(market_digests.c.period_end), desc(market_digests.c.created_at), desc(market_digests.c.id))
        .limit(1)
    ).mappings().first()
    return _row_to_digest_dict(row) if row else None


def get_market_digest_by_id(conn: Connection, digest_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        select(market_digests).where(
            and_(
                market_digests.c.id == int(digest_id),
                market_digests.c.status == "ready",
            )
        )
    ).mappings().first()
    return _row_to_digest_dict(row) if row else None


def reserve_manual_digest_push_attempt(
    digest_id: int,
    *,
    expected_content_version: int | None = None,
    now_dt: datetime | None = None,
    db_path: Path | None = None,
) -> tuple[int | None, str | None]:
    """
    手动推送简报前在 ADVISORY_LOCK_DIGEST 短事务内原子递增 push_generation（CAS 专用代次）并返回 (next_gen, reject_reason)：
    - 严禁递增 push_attempt_count，避免手动推送失败消耗定时自动补推的 4 次重试额度；
    - 若当前行正处于未超期的自动推送租约中（push_status='pushing' 且 updated_at 距今 < DIGEST_PUSHING_STALE_SECONDS），
      拒绝抢占并返回 (None, "push_in_progress")，绝不推进 push_generation 破坏在途自动结算；
    - 若简报不存在或 content_version 已变化返回 (None, "stale_digest_version")，调用方应立即中止发包。
    """
    conds: list[Any] = [
        market_digests.c.id == int(digest_id),
        market_digests.c.status == "ready",
    ]
    if expected_content_version is not None:
        conds.append(market_digests.c.content_version == int(expected_content_version))

    ref_dt = (
        now_dt.astimezone(timezone.utc)
        if now_dt is not None and now_dt.tzinfo is not None
        else (now_dt.replace(tzinfo=timezone.utc) if now_dt is not None else datetime.now(timezone.utc))
    )

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_DIGEST) as conn:
        row = conn.execute(
            select(
                market_digests.c.push_generation,
                market_digests.c.push_status,
                market_digests.c.updated_at,
                market_digests.c.created_at,
            ).where(and_(*conds))
        ).mappings().first()
        if row is None:
            return None, "stale_digest_version"

        if str(row.get("push_status") or "") == "pushing":
            prev_dt = _try_parse_utc_datetime(row.get("updated_at")) or _try_parse_utc_datetime(row.get("created_at"))
            if prev_dt is None or (ref_dt - prev_dt).total_seconds() < DIGEST_PUSHING_STALE_SECONDS:
                return None, "push_in_progress"

        cur_gen = int(row.get("push_generation") or 0)
        next_gen = cur_gen + 1
        res = conn.execute(
            update(market_digests)
            .where(and_(*conds, market_digests.c.push_generation == cur_gen))
            .values(push_generation=next_gen)
        )
        if int(res.rowcount or 0) > 0:
            return next_gen, None
    return None, "stale_digest_version"


def mark_digest_pushed(
    digest_id: int,
    pushed_at_iso: str,
    *,
    expected_content_version: int | None = None,
    expected_push_status: str | None = None,
    expected_push_attempt: int | None = None,
    expected_push_generation: int | None = None,
    db_path: Path | None = None,
) -> bool:
    """按正文版本与投递代次（push_generation / push_attempt_count）执行 CAS 标记已推送，且严格保证 pushed_at 单调不倒退。"""
    conds: list[Any] = [market_digests.c.id == int(digest_id)]
    if expected_content_version is not None:
        conds.append(market_digests.c.content_version == int(expected_content_version))
    if expected_push_status is not None:
        conds.append(market_digests.c.push_status == expected_push_status)
    if expected_push_attempt is not None:
        conds.append(market_digests.c.push_attempt_count == int(expected_push_attempt))
    if expected_push_generation is not None:
        conds.append(market_digests.c.push_generation == int(expected_push_generation))

    incoming_dt = _try_parse_utc_datetime(pushed_at_iso)

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_DIGEST) as conn:
        current = conn.execute(
            select(market_digests.c.pushed_at, market_digests.c.updated_at).where(and_(*conds))
        ).mappings().first()
        if current is None:
            return False

        eff_pushed_at = pushed_at_iso
        prev_pushed_raw = current.get("pushed_at")
        prev_pushed_dt = _try_parse_utc_datetime(prev_pushed_raw)
        if prev_pushed_dt is not None and incoming_dt is not None and incoming_dt < prev_pushed_dt:
            eff_pushed_at = str(prev_pushed_raw)

        eff_updated_at = eff_pushed_at
        prev_updated_raw = current.get("updated_at")
        prev_updated_dt = _try_parse_utc_datetime(prev_updated_raw)
        eff_dt = _try_parse_utc_datetime(eff_pushed_at)
        if prev_updated_dt is not None and eff_dt is not None and eff_dt < prev_updated_dt:
            eff_updated_at = str(prev_updated_raw)

        res = conn.execute(
            update(market_digests)
            .where(and_(*conds))
            .values(
                pushed_at=eff_pushed_at,
                push_status="sent",
                next_push_retry_at=None,
                updated_at=eff_updated_at,
            )
        )
        updated = int(res.rowcount or 0) > 0
        if updated:
            bump_digest_revision_in_conn(conn, eff_updated_at)
    if updated:
        api_cache.clear()
    return updated


def _try_claim_scheduled_digest_generation(
    digest_key: str,
    period_type: Literal["daily", "weekly"],
    is_demo: int,
    *,
    now_dt: datetime,
    db_path: Path | None = None,
) -> tuple[bool, str]:
    """
    在 ADVISORY_LOCK_DIGEST 短事务内原子认领当期简报生成权（status='generating'）：
    - 未存在：插入占位行并返回 (True, claim_ts)；
    - 已 ready：跳过并返回 (False, "")；
    - 已 generating：未超 DIGEST_GENERATING_STALE_SECONDS 跳过；超期卡死则 CAS 接管。
    """
    now_iso = now_dt.isoformat()
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_DIGEST) as conn:
        existing = conn.execute(
            select(
                market_digests.c.id,
                market_digests.c.status,
                market_digests.c.updated_at,
                market_digests.c.created_at,
            ).where(market_digests.c.digest_key == digest_key)
        ).mappings().first()

        if existing is None:
            conn.execute(
                market_digests.insert().values(
                    digest_key=digest_key,
                    period_type=period_type,
                    is_demo=1 if int(is_demo) == 1 else 0,
                    period_start=now_iso,
                    period_end=now_iso,
                    title="",
                    summary_md="",
                    stats_json="{}",
                    source="rules",
                    ai_model=None,
                    status="generating",
                    push_status="idle",
                    content_version=1,
                    push_attempt_count=0,
                    push_generation=0,
                    next_push_retry_at=None,
                    pushed_at=None,
                    created_at=now_iso,
                    updated_at=now_iso,
                )
            )
            return True, now_iso

        if str(existing.get("status") or "ready") != "generating":
            return False, ""

        prev_updated = existing.get("updated_at")
        prev_dt = _try_parse_utc_datetime(prev_updated) or _try_parse_utc_datetime(existing.get("created_at"))
        if prev_dt is not None and (now_dt - prev_dt).total_seconds() < DIGEST_GENERATING_STALE_SECONDS:
            return False, ""

        conds = [
            market_digests.c.id == existing["id"],
            market_digests.c.status == "generating",
        ]
        if prev_updated is None:
            conds.append(market_digests.c.updated_at.is_(None))
        else:
            conds.append(market_digests.c.updated_at == prev_updated)

        res = conn.execute(
            update(market_digests).where(and_(*conds)).values(updated_at=now_iso)
        )
        return int(res.rowcount or 0) > 0, now_iso


def _release_generating_placeholder(
    digest_key: str,
    claim_ts: str,
    *,
    db_path: Path | None = None,
) -> None:
    try:
        with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_DIGEST) as conn:
            conn.execute(
                delete(market_digests).where(
                    and_(
                        market_digests.c.digest_key == digest_key,
                        market_digests.c.status == "generating",
                        market_digests.c.updated_at == claim_ts,
                    )
                )
            )
    except Exception:
        logger.warning("清理失败的简报生成占位行异常: digest_key=%s", digest_key)


def _advance_scheduled_digest_pushes(
    cfg: dict[str, Any],
    *,
    ref_dt: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    db_path: Path | None = None,
) -> list[str]:
    """
    独立推进定时简报投递态（全链路 CAS 代次绑定 + SQL 下推到期过滤 + 实时每条时钟 + 退避与终态收敛）：
    - 仅在 auto_push=True 且推送全局开启、非静默时段时推进；
    - 开头先将超期（>5 分钟）且已耗尽最大重试次数的 pushing 记录收敛为终态 failed（next_push_retry_at=None）；
    - SQL WHERE 直接下推到期条件，杜绝退避中或终态 failed 占满限额饿死更早的 pending 简报；
    - 每次认领、超时判定、发包与失败退避均取实时时钟，绝不因慢前序推送导致后续条目复用过期巡检开始时刻；
    - 认领与回写严格绑定 (content_version, push_attempt_count)，绝不把旧推送结果覆盖到已重生成的新正文或新认领轮次。
    """
    if not cfg.get("auto_push"):
        return []

    from app.notifier import is_in_quiet_hours, push_market_digest

    def _tick_now() -> datetime:
        if clock is not None:
            return _now_utc(clock())
        if ref_dt is not None:
            return _now_utc(ref_dt)
        return _now_utc()

    notify_cfg = get_effective_notify_config(db_path=db_path)
    if notify_cfg.get("source") == "error" or not notify_cfg.get("enabled"):
        return []
    start_now = _tick_now()
    if is_in_quiet_hours(notify_cfg.get("rules") or {}, now_dt=start_now, db_path=db_path):
        return []

    start_now_iso = start_now.isoformat()
    stale_cutoff_iso = (start_now - timedelta(seconds=DIGEST_PUSHING_STALE_SECONDS)).isoformat()

    # 1. 收敛超期且已耗尽尝试次数的 pushing 记录为明确终态 failed
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_DIGEST) as conn:
        conn.execute(
            update(market_digests)
            .where(
                and_(
                    market_digests.c.is_demo == 0,
                    market_digests.c.status == "ready",
                    market_digests.c.push_status == "pushing",
                    market_digests.c.push_attempt_count >= DIGEST_MAX_PUSH_ATTEMPTS,
                    or_(
                        market_digests.c.updated_at.is_(None),
                        market_digests.c.updated_at <= stale_cutoff_iso,
                    ),
                )
            )
            .values(
                push_status="failed",
                next_push_retry_at=None,
                updated_at=start_now_iso,
            )
        )

    # 2. SQL WHERE 下推到期过滤并按到期/创建时间升序取队列
    engine = get_engine(db_path=db_path)
    due_cond = or_(
        market_digests.c.push_status == "pending",
        and_(
            market_digests.c.push_status == "failed",
            market_digests.c.next_push_retry_at.is_not(None),
            market_digests.c.next_push_retry_at <= start_now_iso,
        ),
        and_(
            market_digests.c.push_status == "pushing",
            or_(
                market_digests.c.updated_at.is_(None),
                market_digests.c.updated_at <= stale_cutoff_iso,
            ),
        ),
    )
    with engine.connect() as conn:
        candidates = conn.execute(
            select(market_digests)
            .where(
                and_(
                    market_digests.c.is_demo == 0,
                    market_digests.c.status == "ready",
                    market_digests.c.push_attempt_count < DIGEST_MAX_PUSH_ATTEMPTS,
                    due_cond,
                )
            )
            .order_by(
                func.coalesce(market_digests.c.next_push_retry_at, market_digests.c.created_at).asc(),
                market_digests.c.created_at.asc(),
                market_digests.c.id.asc(),
            )
            .limit(10)
        ).mappings().all()

    pushed_keys: list[str] = []
    for row in candidates:
        cur_ps = str(row.get("push_status") or "")
        expected_content_version = int(row.get("content_version") or 1)
        prev_attempts = int(row.get("push_attempt_count") or 0)
        prev_generation = int(row.get("push_generation") or 0)
        if prev_attempts >= DIGEST_MAX_PUSH_ATTEMPTS:
            continue
        claimed_push_attempt = prev_attempts + 1
        claimed_push_generation = prev_generation + 1
        prev_updated = row.get("updated_at")
        prev_next_retry = row.get("next_push_retry_at")

        # 3. 每条认领均取实时时钟，同时递增 push_attempt_count（定时重试额度）与 push_generation（全局 CAS 代次）
        claim_now = _tick_now()
        claim_now_iso = claim_now.isoformat()

        with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_DIGEST) as conn:
            cas_conds: list[Any] = [
                market_digests.c.id == row["id"],
                market_digests.c.status == "ready",
                market_digests.c.content_version == expected_content_version,
                market_digests.c.push_status == cur_ps,
                market_digests.c.push_attempt_count == prev_attempts,
                market_digests.c.push_generation == prev_generation,
                market_digests.c.push_attempt_count < DIGEST_MAX_PUSH_ATTEMPTS,
            ]
            if cur_ps == "failed":
                if prev_next_retry is None or str(prev_next_retry) > claim_now_iso:
                    continue
                cas_conds.append(market_digests.c.next_push_retry_at == prev_next_retry)
            elif cur_ps == "pushing":
                prev_upd_dt = _try_parse_utc_datetime(prev_updated)
                if prev_upd_dt is not None and (claim_now - prev_upd_dt).total_seconds() < DIGEST_PUSHING_STALE_SECONDS:
                    continue
                if prev_updated is None:
                    cas_conds.append(market_digests.c.updated_at.is_(None))
                else:
                    cas_conds.append(market_digests.c.updated_at == prev_updated)

            res = conn.execute(
                update(market_digests)
                .where(and_(*cas_conds))
                .values(
                    push_status="pushing",
                    push_attempt_count=claimed_push_attempt,
                    push_generation=claimed_push_generation,
                    next_push_retry_at=None,
                    updated_at=claim_now_iso,
                )
            )
            if int(res.rowcount or 0) == 0:
                continue

        digest_dict = _row_to_digest_dict(row)
        digest_dict["content_version"] = expected_content_version
        digest_dict["push_attempt_count"] = claimed_push_attempt
        digest_dict["push_generation"] = claimed_push_generation

        def _writeback_failure() -> None:
            fail_now = _tick_now()
            fail_now_iso = fail_now.isoformat()
            next_retry_at = _compute_digest_next_retry_at(claimed_push_attempt, fail_now)
            with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_DIGEST) as wconn:
                wconn.execute(
                    update(market_digests)
                    .where(
                        and_(
                            market_digests.c.id == row["id"],
                            market_digests.c.content_version == expected_content_version,
                            market_digests.c.push_status == "pushing",
                            market_digests.c.push_generation == claimed_push_generation,
                        )
                    )
                    .values(
                        push_status="failed",
                        next_push_retry_at=next_retry_at,
                        updated_at=fail_now_iso,
                    )
                )

        try:
            push_res = push_market_digest(
                digest_dict,
                db_path=db_path,
                respect_quiet_hours=True,
                now_dt=_tick_now(),
                expected_push_status="pushing",
                expected_push_generation=claimed_push_generation,
            )
            if push_res.get("ok"):
                if push_res.get("pushed_at") is not None:
                    pushed_keys.append(digest_dict["digest_key"])
            elif push_res.get("skipped") and push_res.get("reason") == "quiet_hours":
                quiet_now_iso = _tick_now().isoformat()
                with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_DIGEST) as conn:
                    conn.execute(
                        update(market_digests)
                        .where(
                            and_(
                                market_digests.c.id == row["id"],
                                market_digests.c.content_version == expected_content_version,
                                market_digests.c.push_status == "pushing",
                                market_digests.c.push_generation == claimed_push_generation,
                            )
                        )
                        .values(
                            push_status="pending",
                            push_attempt_count=prev_attempts,
                            next_push_retry_at=None,
                            updated_at=quiet_now_iso,
                        )
                    )
            else:
                _writeback_failure()
        except Exception:
            logger.warning("定时简报自动推送异常（已隔离）: digest_key=%s", digest_dict["digest_key"])
            try:
                _writeback_failure()
            except Exception:
                pass

    return pushed_keys


def maybe_run_scheduled_digests(
    *,
    now_dt: datetime | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """
    由独立 Worker 在每轮同步后轻量检查定时简报任务：
    - 默认全部关闭，配置读错时安全降级跳过；
    - 先短事务原子认领期次（status='generating'），杜绝多 Worker 并发双生成与双占 AI 配额；
    - 生成态（status）与投递态（push_status）分离：静默期间生成的简报保留 push_status='pending'，
      静默结束后由后续巡检自动 CAS 推进完成推送。
    """
    try:
        cfg = get_digest_settings(db_path=db_path)
        if cfg.get("source") == "error":
            return {"skipped": True, "reason": "settings_error", "generated": [], "pushed": []}
        if not cfg.get("auto_daily_enabled") and not cfg.get("auto_weekly_enabled"):
            return {"skipped": True, "reason": "disabled", "generated": [], "pushed": []}

        ref_dt = _now_utc(now_dt)
        local_dt = _to_display_dt(ref_dt, db_path=db_path)
        generated: list[str] = []

        due_periods: list[Literal["daily", "weekly"]] = []
        if cfg.get("auto_daily_enabled") and local_dt.hour >= int(cfg.get("daily_hour", 21)):
            due_periods.append("daily")
        if (
            cfg.get("auto_weekly_enabled")
            and local_dt.weekday() == int(cfg.get("weekly_weekday", 6))
            and local_dt.hour >= int(cfg.get("weekly_hour", 21))
        ):
            due_periods.append("weekly")

        # 阶段 1：原子认领期次后在事务外执行聚合与 AI 润色
        for period in due_periods:
            dkey, _ = compute_digest_key(period, 0, ref_dt, db_path=db_path)
            claimed, claim_ts = _try_claim_scheduled_digest_generation(
                dkey,
                period,
                0,
                now_dt=ref_dt,
                db_path=db_path,
            )
            if not claimed:
                continue
            try:
                digest = generate_market_digest(
                    period,
                    is_demo=0,
                    use_ai=bool(cfg.get("auto_use_ai", True)),
                    now_dt=ref_dt,
                    anchor="auto",
                    initial_push_status="pending" if cfg.get("auto_push") else "idle",
                    expected_generating_claim_ts=claim_ts,
                    db_path=db_path,
                )
                if digest.get("committed", True):
                    generated.append(digest["digest_key"])
            except Exception:
                _release_generating_placeholder(dkey, claim_ts, db_path=db_path)
                logger.warning("定时简报生成异常（已释放占位行）: digest_key=%s", dkey, exc_info=True)

        # 阶段 2：独立推进待投递/失败重推的 ready 简报（未传固定 now_dt 时使用每条实时时钟）
        pushed = _advance_scheduled_digest_pushes(
            cfg,
            ref_dt=ref_dt if now_dt is not None else None,
            clock=(lambda: datetime.now(timezone.utc)) if now_dt is None else None,
            db_path=db_path,
        )

        return {
            "skipped": False,
            "generated": generated,
            "pushed": pushed,
        }
    except Exception:
        logger.warning("定时行情简报巡检发生异常（已隔离，不影响 Worker 心跳）", exc_info=True)
        return {"skipped": False, "generated": [], "pushed": [], "error": True}

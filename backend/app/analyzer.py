from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from statistics import median, quantiles
from typing import Any

from sqlalchemy import and_, case, delete, desc, func, or_, select, update
from sqlalchemy.engine import Connection

from app.admin_store import (
    build_sku_catalog_map,
    get_catalog_from_conn,
    get_effective_median_window_days,
    get_effective_runtime_settings_from_conn,
    get_sku_catalog_from_conn,
)
from app.db import (
    alerts,
    analytics_lock_id,
    db_write_lock,
    dialect_insert,
    flip_pairs,
    get_engine,
    mode_condition,
    raw_posts,
    sync_meta,
    sync_outcomes,
    trade_records,
    trader_scores,
    watchlist,
)
from app.parser import calculate_residual_value, is_open_trade, is_registered_concrete_sku, load_vendor_catalog, parse_iso_datetime, strip_html

OVERVIEW_ALERT_KEYS_LIMIT = 500
VALID_TRADER_SORTS = ("score_desc", "flip_desc", "sells_desc", "premium_desc", "active_desc")


def _is_concrete_sku(
    sku_key: str | None,
    vendor: str | None = None,
    db_path: Path | None = None,
    sku_catalog: dict[str, dict[str, str]] | None = None,
) -> bool:
    """
    仅允许当前生效词典中已注册的具体非 :general SKU（且 vendor 与目录归属一致）
    参与闭环配对、中位数基准与价格偏离计算。
    当传入预加载的 sku_catalog 时纯内存 O(1) 查找，严禁另开新 DB 连接。
    """
    if not sku_key or sku_key == "unknown" or sku_key.endswith(":general"):
        return False
    if sku_catalog is not None:
        meta = sku_catalog.get(sku_key)
        if meta is None:
            return False
        if vendor is not None and vendor != meta["vendor"]:
            return False
        return True
    return is_registered_concrete_sku(sku_key, vendor=vendor, db_path=db_path)


def classify_trade_sku(
    sku_key: str | None,
    vendor: str | None = None,
    *,
    sku_catalog: dict[str, dict[str, str]],
) -> str:
    """
    基于当前启用词典统一判定交易记录 SKU 分类（质量看板与定向重解析共享同一口径）：
    - "concrete": 当前启用词典中的有效具体 SKU 且 vendor 归属一致；
    - "general": 以 ":general" 结尾的商家通用兜底；
    - "unknown": 字面 "unknown"、已停用/已删除/未注册具体 SKU、或 vendor 归属不符的遗留脏 SKU。
    """
    sk = str(sku_key or "unknown")
    if sk.endswith(":general"):
        return "general"
    if _is_concrete_sku(sk, vendor, sku_catalog=sku_catalog):
        return "concrete"
    return "unknown"


def _concrete_sku_sql_cond():
    return and_(
        trade_records.c.sku_key != "unknown",
        ~trade_records.c.sku_key.like("%:general"),
    )

CATEGORY_LABELS = {
    "trade": "交易板块",
    "daily": "日常水区",
    "tech": "技术讨论",
    "info": "情报信息",
    "review": "主机测评",
    "dev": "开发编程",
    "carpool": "拼车合租",
    "expose": "曝光维权",
    "meaningless": "灌水摸鱼",
    "promotion": "商家推广",
}


def _vendor_priority_map(
    db_path: Path | None = None,
    conn: Connection | None = None,
) -> dict[str, int]:
    catalog = get_catalog_from_conn(conn, include_disabled=False) if conn is not None else load_vendor_catalog(db_path=db_path)
    return {v["name"]: int(v.get("priority", 2)) for v in catalog.get("vendors", [])}


def _vendor_display_map(
    db_path: Path | None = None,
    conn: Connection | None = None,
) -> dict[str, str]:
    catalog = get_catalog_from_conn(conn, include_disabled=False) if conn is not None else load_vendor_catalog(db_path=db_path)
    return {v["name"]: v.get("display_name", v["name"]) for v in catalog.get("vendors", [])}


def _try_parse_utc_datetime(raw: Any) -> datetime | None:
    """
    严格解析 ISO 时间戳并归一化为 UTC datetime；
    空值、非法坏日期或 UTC 换算溢出（如 0001-01-01+08:00）返回 None，
    严禁回填 datetime.now() 污染历史窗口基准。
    """
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _post_id_sort_key(post_id: Any) -> tuple[int, int, str]:
    """帖子 ID 排序键：纯数字 ID 按整数大小比较（避免 "9" > "10" 字典序错排），其余按字符串兜底。"""
    s = str(post_id or "")
    if s.isdigit():
        return (1, int(s), s)
    return (0, 0, s)


def _is_within_window(
    dt: datetime | None,
    ref_dt: datetime | None,
    window_days: int,
    *,
    require_not_after_ref: bool = False,
) -> bool:
    """
    安全滑动时间窗判定：直接比较 (ref_dt - dt) 差值与 timedelta(days=window_days)，
    彻底避免对 0001-01-01 等极小日期执行 ref_dt - timedelta(days=...) 触发 OverflowError。
    """
    if window_days <= 0:
        return True
    if dt is None or ref_dt is None:
        return False
    delta = ref_dt - dt
    if require_not_after_ref and delta < timedelta(0):
        return False
    return delta <= timedelta(days=window_days)


def _format_local_day(dt_utc: datetime, display_tz: tzinfo) -> str:
    """安全将 UTC datetime 转为展示时区日期 YYYY-MM-DD（极小/极大日期换算溢出时回退 UTC 日期）。"""
    try:
        return dt_utc.astimezone(display_tz).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return dt_utc.strftime("%Y-%m-%d")


def _resolve_domain_baseline_ref_dt(conn: Connection, cond: Any) -> datetime | None:
    """
    全链路统一基准时间锚点：
    在给定数据域条件（cond）下，取 trade_records JOIN raw_posts 中所有有效 VPS 交易记录的
    最大有效 UTC datetime；无法解析的坏日期直接忽略，绝不使用 SQL 字符串 MAX 或 datetime.now()。
    """
    rows = conn.execute(
        select(trade_records.c.pub_date)
        .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
        .where(and_(cond, trade_records.c.asset_type == "vps"))
    ).all()
    latest: datetime | None = None
    for (raw_pub,) in rows:
        dt = _try_parse_utc_datetime(raw_pub)
        if dt is not None and (latest is None or dt > latest):
            latest = dt
    return latest


def _get_domain_reference_time(conn: Connection, is_demo: int) -> datetime:
    resolved = _resolve_domain_baseline_ref_dt(conn, trade_records.c.is_demo == is_demo)
    if resolved is not None:
        return resolved
    rows = conn.execute(
        select(raw_posts.c.pub_date).where(raw_posts.c.is_demo == is_demo)
    ).all()
    latest: datetime | None = None
    for (raw_pub,) in rows:
        dt = _try_parse_utc_datetime(raw_pub)
        if dt is not None and (latest is None or dt > latest):
            latest = dt
    return latest if latest is not None else datetime.now(timezone.utc)


def _filter_iqr_outliers(values: list[float]) -> tuple[list[float], int]:
    """
    IQR 离群值裁剪（含零 IQR 保护与最小样本保底）：
    - 样本 < 4 不裁剪；
    - 样本 >= 4 使用 inclusive 分位数计算 Q1/Q2/Q3 与 IQR；
    - IQR == 0 时仅剔除偏离中位数超过 max(80.0, abs(med) * 1.5) 的极端脏数据，避免误杀正常同价；
    - 裁剪后若剩余 < 2 条，安全回退未裁剪集合并记 outliers_removed = 0。
    """
    if len(values) < 4:
        return list(values), 0

    q1, med, q3 = quantiles(values, n=4, method="inclusive")
    iqr = q3 - q1
    if iqr == 0:
        threshold = max(80.0, abs(med) * 1.5)
        filtered = [v for v in values if abs(v - med) <= threshold]
    else:
        lower = q1 - 1.5 * iqr
        upper = q3 + 1.5 * iqr
        filtered = [v for v in values if lower <= v <= upper]

    if len(filtered) < 2:
        return list(values), 0
    return filtered, len(values) - len(filtered)


def _compute_windowed_baseline(
    dated_values: list[tuple[datetime | None, float]],
    ref_dt: datetime | None,
    window_days: int,
) -> dict[str, Any]:
    """
    计算滑动窗口 + IQR 去极值后的基准中位数：
    - 严格以域内最新 pub_date（ref_dt）为基准，严禁使用 datetime.now()；
    - 分级回退：先取 [ref_dt - window_days, ref_dt]（有效样本 >= 3 采用），
      否则若 window_days < 90 尝试 90 天窗口（>= 3 采用，fallback="90d"），
      仍不足则回退全历史（window_days=0, fallback="all"）。
    """
    if not dated_values:
        return {
            "median": None,
            "sample_count": 0,
            "window_days": window_days,
            "fallback": None,
            "outliers_removed": 0,
        }

    eff_ref = ref_dt
    if eff_ref is None:
        valid_dts = [dt for dt, _ in dated_values if dt is not None]
        eff_ref = max(valid_dts) if valid_dts else None

    if eff_ref is not None and window_days > 0:
        w_vals = [
            v
            for dt, v in dated_values
            if _is_within_window(dt, eff_ref, window_days, require_not_after_ref=True)
        ]
        if len(w_vals) >= 3:
            selected = w_vals
            eff_window = window_days
            fallback: str | None = None
        elif window_days < 90:
            w90_vals = [
                v
                for dt, v in dated_values
                if _is_within_window(dt, eff_ref, 90, require_not_after_ref=True)
            ]
            if len(w90_vals) >= 3:
                selected = w90_vals
                eff_window = 90
                fallback = "90d"
            else:
                selected = [v for _, v in dated_values]
                eff_window = 0
                fallback = "all"
        else:
            selected = [v for _, v in dated_values]
            eff_window = 0
            fallback = "all"
    else:
        selected = [v for _, v in dated_values]
        eff_window = 0
        fallback = "all" if window_days > 0 else None

    filtered, removed = _filter_iqr_outliers(selected)
    med_val = round(float(median(filtered)), 2) if filtered else None
    return {
        "median": med_val,
        "sample_count": len(filtered),
        "window_days": eff_window,
        "fallback": fallback,
        "outliers_removed": removed,
    }


def _compute_sku_sell_baseline_stats_from_rows(
    rows: list[Any],
    sku_catalog: dict[str, dict[str, str]] | None = None,
    ref_dt: datetime | None = None,
    window_days: int | None = None,
) -> dict[str, dict[str, Any]]:
    eff_window = get_effective_median_window_days() if window_days is None else int(window_days)
    buckets: dict[str, list[tuple[datetime | None, float]]] = defaultdict(list)
    latest_row_dt: datetime | None = None

    for r in rows:
        pub_raw = r.get("pub_date") if hasattr(r, "get") else None
        dt = _try_parse_utc_datetime(pub_raw)
        if dt is not None and (latest_row_dt is None or dt > latest_row_dt):
            latest_row_dt = dt
        if r["direction"] != "sell":
            continue
        sku_key = r["sku_key"]
        if not _is_concrete_sku(sku_key, r.get("vendor"), sku_catalog=sku_catalog):
            continue
        prem = r["net_premium_cny"]
        if prem is None:
            continue
        buckets[sku_key].append((dt, float(prem)))

    effective_ref = ref_dt if ref_dt is not None else latest_row_dt
    return {
        k: _compute_windowed_baseline(dated_vals, effective_ref, eff_window)
        for k, dated_vals in buckets.items()
        if dated_vals
    }


def _compute_sku_sell_baseline_stats(
    conn: Connection,
    cond: Any,
    ref_dt: datetime | None = None,
    window_days: int | None = None,
) -> dict[str, dict[str, Any]]:
    sku_catalog = get_sku_catalog_from_conn(conn)
    effective_ref = ref_dt if ref_dt is not None else _resolve_domain_baseline_ref_dt(conn, cond)
    rows = conn.execute(
        select(
            trade_records.c.vendor,
            trade_records.c.sku_key,
            trade_records.c.direction,
            trade_records.c.net_premium_cny,
            trade_records.c.pub_date,
        )
        .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
        .where(
            and_(
                cond,
                trade_records.c.asset_type == "vps",
                trade_records.c.direction == "sell",
                _concrete_sku_sql_cond(),
                trade_records.c.net_premium_cny.is_not(None),
            )
        )
    ).mappings().all()
    eff_window = (
        int(window_days)
        if window_days is not None
        else int(get_effective_runtime_settings_from_conn(conn)["median_window_days"])
    )
    return _compute_sku_sell_baseline_stats_from_rows(
        rows, sku_catalog=sku_catalog, ref_dt=effective_ref, window_days=eff_window
    )


def _compute_sku_sell_medians_from_rows(
    rows: list[Any],
    sku_catalog: dict[str, dict[str, str]] | None = None,
    ref_dt: datetime | None = None,
    window_days: int | None = None,
) -> dict[str, tuple[float, int]]:
    stats = _compute_sku_sell_baseline_stats_from_rows(
        rows, sku_catalog=sku_catalog, ref_dt=ref_dt, window_days=window_days
    )
    return {
        k: (float(s["median"]), int(s["sample_count"]))
        for k, s in stats.items()
        if s["median"] is not None
    }


def _compute_sku_sell_medians(conn: Connection, cond: Any) -> dict[str, tuple[float, int]]:
    stats = _compute_sku_sell_baseline_stats(conn, cond)
    return {
        k: (float(s["median"]), int(s["sample_count"]))
        for k, s in stats.items()
        if s["median"] is not None
    }


def _dedupe_short_window_trades(rows: list[Any], window_days: int = 7) -> list[Any]:
    """
    同用户短窗同机重复发帖去重（消除顶帖/改价重发导致的高频误判与溢价重复计权）：
    - 仅对已识别具体 SKU（sku_key != "unknown" 且非 *:general）且方向为 buy/sell、含有效 UTC pub_date 的记录按 (creator, sku_key) 分组；
    - 组内按有效 UTC pub_date 升序扫描：相邻同方向记录间隔 <= window_days 天且中间未穿插反向交易时合并为 1 次交易事件并保留最新一条报价；
    - 遇到反向交易立即重置窗口，绝不跨反向交易合并；
    - 未识别 SKU、*:general、不同 SKU 或坏日期记录保持独立计数。
    """
    if window_days <= 0 or not rows:
        return list(rows)

    passthrough: list[Any] = []
    groups: dict[tuple[str, str], list[tuple[datetime, str, Any]]] = defaultdict(list)

    for r in rows:
        sku_key = str(r.get("sku_key") or "") if hasattr(r, "get") else str(r["sku_key"] or "")
        direction = str(r.get("direction") or "") if hasattr(r, "get") else str(r["direction"] or "")
        pub_raw = r.get("pub_date") if hasattr(r, "get") else r["pub_date"]
        dt = _try_parse_utc_datetime(pub_raw)
        if (
            not sku_key
            or sku_key == "unknown"
            or sku_key.endswith(":general")
            or direction not in {"buy", "sell"}
            or dt is None
        ):
            passthrough.append(r)
            continue
        creator = str(r.get("creator") or "") if hasattr(r, "get") else str(r["creator"] or "")
        post_id = str(r.get("post_id") or "") if hasattr(r, "get") else str(r["post_id"] or "")
        groups[(creator, sku_key)].append((dt, post_id, r))

    deduped: list[Any] = []
    for items in groups.values():
        items.sort(key=lambda pair: (pair[0], _post_id_sort_key(pair[1])))
        last_dir: str | None = None
        last_dt: datetime | None = None
        current_item: Any = None

        for dt, _pid, row in items:
            cur_dir = str(row["direction"])
            if current_item is None:
                current_item = row
                last_dir = cur_dir
                last_dt = dt
                continue
            if cur_dir != last_dir:
                deduped.append(current_item)
                current_item = row
                last_dir = cur_dir
                last_dt = dt
                continue
            gap_days = (dt - last_dt).total_seconds() / 86400.0  # type: ignore[operator]
            if gap_days <= float(window_days):
                # 同一方向短窗内连续发帖/改价：合并为 1 次交易事件并保留最新一条报价
                current_item = row
                last_dt = dt
            else:
                deduped.append(current_item)
                current_item = row
                last_dt = dt

        if current_item is not None:
            deduped.append(current_item)

    return deduped + passthrough


def _compute_domain_scores(
    conn: Connection,
    is_demo: int,
    trade_rows: list[Any] | None = None,
    flip_rows: list[Any] | None = None,
    sku_medians: dict[str, tuple[float, int]] | None = None,
    sku_catalog: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """计算单个域（real=0 或 demo=1）的全量用户倒手特征分并准备物化写入。"""
    if sku_catalog is None:
        sku_catalog = get_sku_catalog_from_conn(conn)
    post_count_rows = conn.execute(
        select(raw_posts.c.creator, func.count().label("cnt"))
        .where(raw_posts.c.is_demo == is_demo)
        .group_by(raw_posts.c.creator)
    ).mappings().all()
    post_counts = {r["creator"]: int(r["cnt"]) for r in post_count_rows}

    if trade_rows is None:
        trade_rows = conn.execute(
            select(
                trade_records.c.post_id,
                trade_records.c.creator,
                trade_records.c.direction,
                trade_records.c.trade_status,
                trade_records.c.vendor,
                trade_records.c.sku_key,
                trade_records.c.sku_label,
                trade_records.c.net_premium_cny,
                trade_records.c.ask_price_cny,
                trade_records.c.pub_date,
            )
            .where(and_(trade_records.c.is_demo == is_demo, trade_records.c.asset_type == "vps"))
            .order_by(desc(trade_records.c.pub_date))
        ).mappings().all()

    if not trade_rows:
        return []

    valid_dts = [dt for dt in (_try_parse_utc_datetime(r["pub_date"]) for r in trade_rows) if dt is not None]
    latest_dt = max(valid_dts) if valid_dts else None

    if flip_rows is None:
        flip_rows = conn.execute(
            select(flip_pairs).where(flip_pairs.c.is_demo == is_demo)
        ).mappings().all()
    flips_by_user: dict[str, list[Any]] = defaultdict(list)
    for f in flip_rows:
        flips_by_user[f["creator"]].append(f)

    if sku_medians is None:
        sku_medians = _compute_sku_sell_medians_from_rows(trade_rows, sku_catalog=sku_catalog)

    trades_by_user: dict[str, list[Any]] = defaultdict(list)
    for r in trade_rows:
        trades_by_user[r["creator"]].append(r)

    now_iso = datetime.now(timezone.utc).isoformat()
    results: list[dict[str, Any]] = []

    for creator, user_trades in trades_by_user.items():
        # 确保按 pub_date 降序，便于获取 latest_pub_date
        user_trades_sorted = sorted(user_trades, key=lambda x: str(x["pub_date"]), reverse=True)
        total_posts = max(post_counts.get(creator, 0), len(user_trades_sorted))
        vps_trade_posts = len(user_trades_sorted)
        trade_ratio = round(vps_trade_posts / total_posts, 3) if total_posts > 0 else 0.0

        vendor_counter: dict[str, int] = defaultdict(int)
        for tr in user_trades_sorted:
            if tr["vendor"] and tr["vendor"] != "Unknown":
                vendor_counter[tr["vendor"]] += 1

        # 同用户 7 天内同具体 SKU 连续同向发帖去重，防止顶帖/改价虚高出货频次与重复计入溢价偏离
        deduped_user_trades = _dedupe_short_window_trades(user_trades_sorted, window_days=7)
        recent_30d_buys = 0
        recent_30d_sells = 0
        premium_diffs: list[float] = []

        for tr in deduped_user_trades:
            dt = _try_parse_utc_datetime(tr["pub_date"])
            if _is_within_window(dt, latest_dt, 30):
                if tr["direction"] == "buy":
                    recent_30d_buys += 1
                elif tr["direction"] == "sell":
                    recent_30d_sells += 1
            if (
                tr["direction"] == "sell"
                and tr["net_premium_cny"] is not None
                and _is_concrete_sku(tr["sku_key"], tr["vendor"], sku_catalog=sku_catalog)
            ):
                med_info = sku_medians.get(tr["sku_key"])
                if med_info and med_info[1] >= 2:
                    premium_diffs.append(float(tr["net_premium_cny"]) - med_info[0])

        user_flips = flips_by_user.get(creator, [])
        flip_count = len(user_flips)
        est_profit_cny = round(sum(float(f["profit_cny"]) for f in user_flips), 2)
        min_hold_days = min((float(f["hold_days"]) for f in user_flips), default=None)
        avg_hold_days = (
            round(sum(float(f["hold_days"]) for f in user_flips) / flip_count, 1)
            if flip_count > 0
            else None
        )

        # 维度 1：同机低收高出闭环分（0–40）
        flip_score = 0.0
        if flip_count > 0:
            flip_score = 20.0 + (flip_count - 1) * 10.0
            if avg_hold_days is not None and avg_hold_days <= 10.0:
                flip_score += 5.0
            if est_profit_cny >= 150.0:
                flip_score += 5.0
            flip_score = min(40.0, flip_score)

        # 维度 2：交易帖占全站发帖比（0–20）
        if total_posts == 1:
            ratio_score = 6.0
        elif trade_ratio >= 0.85:
            ratio_score = 20.0
        elif trade_ratio >= 0.70:
            ratio_score = 16.0
        elif trade_ratio >= 0.50:
            ratio_score = 11.0
        elif trade_ratio >= 0.30:
            ratio_score = 6.0
        else:
            ratio_score = 2.0

        # 维度 3：近 30 天出货频次（0–20）
        if recent_30d_sells >= 5:
            freq_score = 20.0
        elif recent_30d_sells == 4:
            freq_score = 17.0
        elif recent_30d_sells == 3:
            freq_score = 13.0
        elif recent_30d_sells == 2:
            freq_score = 8.0
        elif recent_30d_sells == 1:
            freq_score = 3.0
        else:
            freq_score = 0.0

        # 维度 4：相对同 SKU 中位数的溢价偏离度（0–20）
        avg_premium_dev = round(sum(premium_diffs) / len(premium_diffs), 2) if premium_diffs else 0.0
        premium_score = round(min(20.0, (avg_premium_dev / 80.0) * 20.0), 1) if avg_premium_dev > 0 else 0.0

        total_score = int(round(min(100.0, flip_score + ratio_score + freq_score + premium_score)))

        if total_score >= 65 or flip_count >= 2:
            risk_level = "high"
        elif total_score >= 35 or flip_count >= 1:
            risk_level = "medium"
        else:
            risk_level = "low"

        tags: list[str] = []
        if flip_count >= 1:
            tags.append("同机低收高出")
        if min_hold_days is not None and min_hold_days <= 7.0:
            tags.append("短期快转")
        if total_posts >= 3 and trade_ratio >= 0.8:
            tags.append("高交易占比")
        if recent_30d_sells >= 3:
            tags.append("高频出货")
        if avg_premium_dev >= 40.0:
            tags.append("高溢价挂单")
        if not tags and risk_level == "low":
            tags.append("常规活跃")

        top_vendors = [k for k, _ in sorted(vendor_counter.items(), key=lambda x: -x[1])[:3]]

        results.append(
            {
                "creator": creator,
                "is_demo": is_demo,
                "score": total_score,
                "risk_level": risk_level,
                "flip_score": round(flip_score, 1),
                "ratio_score": round(ratio_score, 1),
                "freq_score": round(freq_score, 1),
                "premium_score": round(premium_score, 1),
                "flip_count": flip_count,
                "est_profit_cny": est_profit_cny,
                "total_posts": total_posts,
                "vps_trade_posts": vps_trade_posts,
                "trade_ratio": trade_ratio,
                "recent_30d_buys": recent_30d_buys,
                "recent_30d_sells": recent_30d_sells,
                "avg_premium_deviation": avg_premium_dev,
                "tags_json": json.dumps(tags, ensure_ascii=False),
                "top_vendors_json": json.dumps(top_vendors, ensure_ascii=False),
                "latest_pub_date": user_trades_sorted[0]["pub_date"],
                "updated_at": now_iso,
            }
        )

    return results


def recompute_analytics(
    conn: Connection,
    is_demo: int,
    collect_new_alerts: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """
    针对单个隔离域（is_demo=0 真实 或 is_demo=1 演示）在互斥锁保护下重算：
    1. flip_pairs（同用户同具体 SKU 先收后出闭环，排除 unknown 与 *:general）
    2. trader_scores（物化评分表，供公开接口直接读取）
    3. alerts（单批 UPSERT 幂等生成四类预警，保留已有 is_read）
    """
    with db_write_lock(conn, analytics_lock_id(is_demo)):
        # 复用当前持锁连接一次性加载目录具体 SKU 映射表到内存，循环内仅做 O(1) 查找
        sku_catalog = get_sku_catalog_from_conn(conn)

        # 一次性读取当前域内全部 VPS 交易记录及标题/链接/采集时间，后续复用避免多次扫表
        all_vps_rows = conn.execute(
            select(
                trade_records.c.post_id,
                trade_records.c.creator,
                trade_records.c.direction,
                trade_records.c.trade_status,
                trade_records.c.expire_date,
                trade_records.c.vendor,
                trade_records.c.sku_key,
                trade_records.c.sku_label,
                trade_records.c.ask_price_cny,
                trade_records.c.net_premium_cny,
                trade_records.c.pub_date,
                raw_posts.c.title,
                raw_posts.c.link,
                raw_posts.c.fetched_at,
            )
            .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
            .where(
                and_(
                    trade_records.c.is_demo == is_demo,
                    trade_records.c.asset_type == "vps",
                )
            )
            .order_by(trade_records.c.pub_date.asc())
        ).mappings().all()

        # 统一以当前域内有效 VPS 交易记录的最大有效 UTC 时间作为滑动基准锚点（绝不被非 VPS 新帖或坏日期污染）
        baseline_ref_dt = max(
            (dt for dt in (_try_parse_utc_datetime(r["pub_date"]) for r in all_vps_rows) if dt is not None),
            default=None,
        )
        ref_dt = baseline_ref_dt if baseline_ref_dt is not None else _get_domain_reference_time(conn, is_demo)
        post_links = {str(r["post_id"]): str(r["link"] or "") for r in all_vps_rows}

        # 一次性计算具体 SKU 挂单净溢价滑动窗口 + IQR 去极值基准（排除 unknown 与 *:general）
        rt_window_days = int(get_effective_runtime_settings_from_conn(conn)["median_window_days"])
        sku_baseline_stats = _compute_sku_sell_baseline_stats_from_rows(
            all_vps_rows,
            sku_catalog=sku_catalog,
            ref_dt=baseline_ref_dt,
            window_days=rt_window_days,
        )
        sku_medians = {
            k: (float(s["median"]), int(s["sample_count"]))
            for k, s in sku_baseline_stats.items()
            if s["median"] is not None
        }

        # 1. flip_pairs 闭环配对（仅允许目录内注册的具体 SKU）
        grouped: dict[tuple[str, str], list[Any]] = defaultdict(list)
        for r in all_vps_rows:
            if r["direction"] not in {"buy", "sell"}:
                continue
            if not _is_concrete_sku(r["sku_key"], r["vendor"], sku_catalog=sku_catalog):
                continue
            grouped[(r["creator"], r["sku_key"])].append(r)

        new_pairs: list[dict[str, Any]] = []
        for (creator, sku_key), items in grouped.items():
            buys = [r for r in items if r["direction"] == "buy"]
            sells = [r for r in items if r["direction"] == "sell"]
            used_sells: set[str] = set()

            for b in buys:
                b_dt = _try_parse_utc_datetime(b["pub_date"])
                if b_dt is None:
                    continue
                for s in sells:
                    if s["post_id"] in used_sells:
                        continue
                    s_dt = _try_parse_utc_datetime(s["pub_date"])
                    if s_dt is None:
                        continue
                    hold_days = (s_dt - b_dt).total_seconds() / 86400.0
                    if hold_days < 0 or hold_days > 30.0:
                        continue

                    b_prem = b["net_premium_cny"]
                    s_prem = s["net_premium_cny"]
                    b_price = b["ask_price_cny"]
                    s_price = s["ask_price_cny"]

                    profit: float | None = None
                    if b_prem is not None and s_prem is not None:
                        if float(s_prem) > float(b_prem):
                            profit = round(float(s_prem) - float(b_prem), 2)
                    elif b_price is not None and s_price is not None:
                        if float(s_price) > float(b_price):
                            profit = round(float(s_price) - float(b_price), 2)

                    if profit is not None and profit > 0:
                        used_sells.add(s["post_id"])
                        new_pairs.append(
                            {
                                "creator": creator,
                                "sku_key": sku_key,
                                "sku_label": s["sku_label"] or b["sku_label"],
                                "buy_post_id": b["post_id"],
                                "sell_post_id": s["post_id"],
                                "buy_price_cny": b_price,
                                "sell_price_cny": s_price,
                                "buy_premium_cny": b_prem,
                                "sell_premium_cny": s_prem,
                                "profit_cny": profit,
                                "hold_days": round(hold_days, 1),
                                "buy_date": b["pub_date"],
                                "sell_date": s["pub_date"],
                                "is_demo": is_demo,
                            }
                        )
                        break

        conn.execute(delete(flip_pairs).where(flip_pairs.c.is_demo == is_demo))
        if new_pairs:
            conn.execute(flip_pairs.insert(), new_pairs)

        # 2. 物化写入 trader_scores（复用已读取的交易记录、闭环配对、中位数与内存 SKU 目录）
        score_rows = _compute_domain_scores(
            conn,
            is_demo=is_demo,
            trade_rows=all_vps_rows,
            flip_rows=new_pairs,
            sku_medians=sku_medians,
            sku_catalog=sku_catalog,
        )
        conn.execute(delete(trader_scores).where(trader_scores.c.is_demo == is_demo))
        if score_rows:
            conn.execute(trader_scores.insert(), score_rows)

        # 3. 预警幂等生成
        alert_candidates: list[dict[str, Any]] = []

        # 3.1 flip_loop 预警
        for p in new_pairs:
            severity = "high" if (p["profit_cny"] >= 100 or p["hold_days"] <= 7.0) else "medium"
            alert_candidates.append(
                {
                    "alert_key": f"flip_loop:{is_demo}:{p['buy_post_id']}:{p['sell_post_id']}",
                    "alert_type": "flip_loop",
                    "severity": severity,
                    "creator": p["creator"],
                    "sku_key": p["sku_key"],
                    "post_id": p["sell_post_id"],
                    "title": f"同机低收高出记录：{p['creator']} · {p['sku_label']}",
                    "summary": f"间隔 {p['hold_days']} 天后加价挂出，估算净价差 +¥{p['profit_cny']:.0f}",
                    "detail_json": json.dumps(
                        {
                            "buy_post_id": p["buy_post_id"],
                            "sell_post_id": p["sell_post_id"],
                            "buy_link": post_links.get(str(p["buy_post_id"]), ""),
                            "sell_link": post_links.get(str(p["sell_post_id"]), ""),
                            "hold_days": p["hold_days"],
                            "profit_cny": p["profit_cny"],
                            "sku_label": p["sku_label"],
                        },
                        ensure_ascii=False,
                    ),
                    "created_at": p["sell_date"],
                    "is_demo": is_demo,
                }
            )

        # 3.2 high_freq_trader 预警（复用内存 all_vps_rows 并与人物榜共享 7 天同机短窗去重口径）
        deduped_vps_rows = _dedupe_short_window_trades(all_vps_rows, window_days=7)
        sell_30d_counts: dict[str, int] = defaultdict(int)
        sell_30d_latest: dict[str, str] = {}
        sell_30d_latest_dt: dict[str, datetime] = {}
        for r in deduped_vps_rows:
            if r["direction"] != "sell":
                continue
            r_dt = _try_parse_utc_datetime(r["pub_date"])
            if not _is_within_window(r_dt, ref_dt, 30):
                continue
            creator = r["creator"]
            sell_30d_counts[creator] += 1
            prev_dt = sell_30d_latest_dt.get(creator)
            if prev_dt is None or r_dt > prev_dt:
                sell_30d_latest_dt[creator] = r_dt
                sell_30d_latest[creator] = str(r["pub_date"])

        for creator, cnt in sell_30d_counts.items():
            if cnt < 3:
                continue
            severity = "high" if cnt >= 4 else "medium"
            alert_candidates.append(
                {
                    "alert_key": f"high_freq_trader:{is_demo}:{creator}",
                    "alert_type": "high_freq_trader",
                    "severity": severity,
                    "creator": creator,
                    "sku_key": None,
                    "post_id": None,
                    "title": f"高频出货监测：{creator} 近 30 天出货 {cnt} 台",
                    "summary": f"该账号近 30 天发布 {cnt} 条有效 VPS 卖出事件，具备高频出货特征",
                    "detail_json": json.dumps({"sell_count_30d": cnt}, ensure_ascii=False),
                    "created_at": sell_30d_latest[creator],
                    "is_demo": is_demo,
                }
            )

        # 3.3 price_spike 与 bargain_drop 活跃挂单预警（复用内存 all_vps_rows 与 sku_medians，严格跳过已完结 closed 帖）
        for r in all_vps_rows:
            if r["direction"] != "sell":
                continue
            if not is_open_trade(r):
                continue
            sku_key = r["sku_key"]
            if not _is_concrete_sku(sku_key, r["vendor"], sku_catalog=sku_catalog):
                continue
            if r["net_premium_cny"] is None:
                continue
            med_info = sku_medians.get(sku_key)
            if not med_info or med_info[1] < 2:
                continue
            med_val = med_info[0]
            bstat = sku_baseline_stats.get(sku_key) or {}
            prem = float(r["net_premium_cny"])
            diff = round(prem - med_val, 2)

            if diff >= 60 or (med_val > 0 and diff >= 40 and diff / med_val >= 0.5):
                severity = "high" if diff >= 120 else "medium"
                alert_candidates.append(
                    {
                        "alert_key": f"price_spike:{is_demo}:{r['post_id']}",
                        "alert_type": "price_spike",
                        "severity": severity,
                        "creator": r["creator"],
                        "sku_key": sku_key,
                        "post_id": r["post_id"],
                        "title": f"高溢价偏离挂单：{r['sku_label']} 净溢价 ¥{prem:.0f}",
                        "summary": f"{r['creator']} 挂单高于同机型中位数（¥{med_val:.0f}）达 +¥{diff:.0f}",
                        "detail_json": json.dumps(
                            {
                                "post_title": r["title"],
                                "post_link": r["link"] or "",
                                "net_premium_cny": prem,
                                "median_premium_cny": med_val,
                                "diff_cny": diff,
                                "sku_label": r["sku_label"],
                                "baseline_window_days": bstat.get("window_days"),
                                "baseline_fallback": bstat.get("fallback"),
                                "outliers_removed": int(bstat.get("outliers_removed") or 0),
                            },
                            ensure_ascii=False,
                        ),
                        "created_at": r["pub_date"] or r["fetched_at"],
                        "is_demo": is_demo,
                    }
                )
            elif -diff >= 40 or (med_val > 0 and -diff >= 30 and (-diff) / med_val >= 0.35):
                discount = round(med_val - prem, 2)
                severity = "medium" if discount >= 70 else "low"
                alert_candidates.append(
                    {
                        "alert_key": f"bargain_drop:{is_demo}:{r['post_id']}",
                        "alert_type": "bargain_drop",
                        "severity": severity,
                        "creator": r["creator"],
                        "sku_key": sku_key,
                        "post_id": r["post_id"],
                        "title": f"低价漏油提醒：{r['sku_label']} 净溢价 ¥{prem:.0f}",
                        "summary": f"{r['creator']} 挂单低于同机型中位数（¥{med_val:.0f}）¥{discount:.0f}",
                        "detail_json": json.dumps(
                            {
                                "post_title": r["title"],
                                "post_link": r["link"] or "",
                                "net_premium_cny": prem,
                                "median_premium_cny": med_val,
                                "discount_cny": discount,
                                "sku_label": r["sku_label"],
                                "baseline_window_days": bstat.get("window_days"),
                                "baseline_fallback": bstat.get("fallback"),
                                "outliers_removed": int(bstat.get("outliers_removed") or 0),
                            },
                            ensure_ascii=False,
                        ),
                        "created_at": r["pub_date"] or r["fetched_at"],
                        "is_demo": is_demo,
                    }
                )

        active_keys = {a["alert_key"] for a in alert_candidates}
        existing_keys = [
            r["alert_key"]
            for r in conn.execute(select(alerts.c.alert_key).where(alerts.c.is_demo == is_demo)).mappings().all()
        ]
        existing_key_set = set(existing_keys)
        stale_keys = [k for k in existing_keys if k not in active_keys]
        for i in range(0, len(stale_keys), 500):
            conn.execute(delete(alerts).where(alerts.c.alert_key.in_(stale_keys[i : i + 500])))

        # 单条批量 UPSERT（兼容老版本 SQLite 999 参数上限：每片 60 条 × 13 列 = 780 参数）
        if alert_candidates:
            deduped_alerts = list({a["alert_key"]: a for a in alert_candidates}.values())
            payloads = [{"is_read": 0, **a} for a in deduped_alerts]
            for i in range(0, len(payloads), 60):
                chunk = payloads[i : i + 60]
                stmt = dialect_insert(conn, alerts).values(chunk)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["alert_key"],
                    set_={
                        "alert_type": stmt.excluded.alert_type,
                        "severity": stmt.excluded.severity,
                        "creator": stmt.excluded.creator,
                        "sku_key": stmt.excluded.sku_key,
                        "post_id": stmt.excluded.post_id,
                        "title": stmt.excluded.title,
                        "summary": stmt.excluded.summary,
                        "detail_json": stmt.excluded.detail_json,
                        "created_at": stmt.excluded.created_at,
                    },
                )
                conn.execute(stmt)

            if collect_new_alerts is not None:
                for a in deduped_alerts:
                    if a["alert_key"] not in existing_key_set:
                        try:
                            detail_obj = json.loads(a["detail_json"] or "{}")
                        except json.JSONDecodeError:
                            detail_obj = {}
                        collect_new_alerts.append(
                            {
                                "alert_key": a["alert_key"],
                                "alert_type": a["alert_type"],
                                "severity": a["severity"],
                                "creator": a["creator"],
                                "sku_key": a["sku_key"],
                                "post_id": a["post_id"],
                                "title": a["title"],
                                "summary": a["summary"],
                                "detail": detail_obj,
                                "created_at": a["created_at"],
                            }
                        )

        return {"flip_pairs": len(new_pairs), "alerts": len(alert_candidates), "traders": len(score_rows)}


def _get_watchlist_sets(conn: Connection) -> tuple[set[str], set[str]]:
    rows = conn.execute(select(watchlist.c.target_type, watchlist.c.target_value)).mappings().all()
    users = {r["target_value"] for r in rows if r["target_type"] == "user"}
    skus = {r["target_value"] for r in rows if r["target_type"] == "sku"}
    return users, skus


def _row_to_trader_dict(r: Any, watched_users: set[str]) -> dict[str, Any]:
    try:
        tags = json.loads(r["tags_json"] or "[]")
    except json.JSONDecodeError:
        tags = []
    try:
        top_vendors = json.loads(r["top_vendors_json"] or "[]")
    except json.JSONDecodeError:
        top_vendors = []
    return {
        "creator": r["creator"],
        "score": int(r["score"]),
        "risk_level": r["risk_level"],
        "breakdown": {
            "flip_score": float(r["flip_score"]),
            "ratio_score": float(r["ratio_score"]),
            "freq_score": float(r["freq_score"]),
            "premium_score": float(r["premium_score"]),
        },
        "flip_count": int(r["flip_count"]),
        "est_profit_cny": float(r["est_profit_cny"]),
        "total_posts": int(r["total_posts"]),
        "vps_trade_posts": int(r["vps_trade_posts"]),
        "trade_ratio": float(r["trade_ratio"]),
        "recent_30d_buys": int(r["recent_30d_buys"]),
        "recent_30d_sells": int(r["recent_30d_sells"]),
        "avg_premium_deviation": float(r["avg_premium_deviation"]),
        "tags": tags,
        "top_vendors": top_vendors,
        "latest_pub_date": r["latest_pub_date"],
        "is_watched": r["creator"] in watched_users,
    }


def compute_trader_scores(
    conn: Connection,
    mode: str = "all",
    only_watched: bool = False,
    public_mode: bool = False,
) -> list[dict[str, Any]]:
    """
    从物化表 trader_scores 高速读取评分榜（mode='all' 时按用户取最高分域或合并）。
    public_mode=True 时不查询服务端全局 watchlist，所有 is_watched 固定 False。
    """
    watched_users: set[str] = set() if public_mode else _get_watchlist_sets(conn)[0]
    effective_only_watched = False if public_mode else only_watched
    cond = mode_condition(mode, trader_scores.c.is_demo)
    rows = conn.execute(
        select(trader_scores)
        .where(cond)
        .order_by(
            desc(trader_scores.c.score),
            desc(trader_scores.c.flip_count),
            desc(trader_scores.c.recent_30d_sells),
            trader_scores.c.creator.asc(),
        )
    ).mappings().all()

    # 若 mode=all 且同一用户名同时出现在真实和演示中，合并去重保留得分更高的一条
    seen: set[str] = set()
    results: list[dict[str, Any]] = []
    for r in rows:
        creator = r["creator"]
        if creator in seen:
            continue
        seen.add(creator)
        if effective_only_watched and creator not in watched_users:
            continue
        results.append(_row_to_trader_dict(r, watched_users))
    return results


def _trader_sort_key(item: dict[str, Any], sort: str) -> tuple[Any, ...]:
    creator = str(item.get("creator") or "")
    creator_low = creator.lower()
    score = int(item.get("score") or 0)
    flips = int(item.get("flip_count") or 0)
    sells = int(item.get("recent_30d_sells") or 0)
    profit = float(item.get("est_profit_cny") or 0.0)
    prem = float(item.get("avg_premium_deviation") or 0.0)

    if sort == "flip_desc":
        return (-flips, -score, -profit, creator_low, creator)
    if sort == "sells_desc":
        return (-sells, -score, -flips, creator_low, creator)
    if sort == "premium_desc":
        return (-prem, -score, -flips, creator_low, creator)
    if sort == "active_desc":
        dt = _try_parse_utc_datetime(item.get("latest_pub_date"))
        ts = -dt.timestamp() if dt is not None else float("inf")
        return (dt is None, ts, -score, -flips, creator_low, creator)
    return (-score, -flips, -sells, creator_low, creator)


def list_traders(
    conn: Connection,
    *,
    mode: str = "all",
    only_watched: bool = False,
    public_mode: bool = False,
    q: str = "",
    risk_level: str = "all",
    sort: str = "score_desc",
    creators: list[str] | None = None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict[str, Any]:
    """
    从物化表 trader_scores 查询倒爷评分榜，支持风险等级筛选、多维稳定排序、creators 精准查询与可选服务端分页：
    - 未传 page 与 page_size 时返回全部匹配项（兼容既有全量调用）；
    - 传入任一分页参数时返回精确分页切片与 total / page / page_size / total_pages。
    """
    watched_users: set[str] = set() if public_mode else _get_watchlist_sets(conn)[0]
    effective_only_watched = False if public_mode else only_watched

    conditions: list[Any] = [mode_condition(mode, trader_scores.c.is_demo)]
    if creators is not None:
        if not creators:
            eff_page = max(1, int(page or 1)) if (page is not None or page_size is not None) else 1
            eff_size = max(1, min(200, int(page_size or 20))) if (page is not None or page_size is not None) else 0
            return {
                "items": [],
                "total": 0,
                "page": eff_page,
                "page_size": eff_size,
                "total_pages": 0,
            }
        conditions.append(trader_scores.c.creator.in_(creators))

    q_clean = q.strip()
    if q_clean:
        escaped_q = _escape_like(q_clean)
        conditions.append(trader_scores.c.creator.ilike(f"%{escaped_q}%", escape="\\"))

    if effective_only_watched:
        if not watched_users:
            eff_page = max(1, int(page or 1)) if (page is not None or page_size is not None) else 1
            eff_size = max(1, min(200, int(page_size or 20))) if (page is not None or page_size is not None) else 0
            return {
                "items": [],
                "total": 0,
                "page": eff_page,
                "page_size": eff_size,
                "total_pages": 0,
            }
        conditions.append(trader_scores.c.creator.in_(list(watched_users)))

    normalized_mode = (mode or "all").strip().lower()
    if risk_level in {"high", "medium", "low"} and normalized_mode != "all":
        conditions.append(trader_scores.c.risk_level == risk_level)

    rows = conn.execute(
        select(trader_scores)
        .where(and_(*conditions))
        .order_by(
            desc(trader_scores.c.score),
            desc(trader_scores.c.flip_count),
            desc(trader_scores.c.recent_30d_sells),
            trader_scores.c.creator.asc(),
        )
    ).mappings().all()

    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for r in rows:
        creator = r["creator"]
        if creator in seen:
            continue
        seen.add(creator)
        if risk_level in {"high", "medium", "low"} and r["risk_level"] != risk_level:
            continue
        items.append(_row_to_trader_dict(r, watched_users))

    # 关注页按用户名批查：一次查询取各人的最近交易，避免逐个加载整条时间线。
    if creators and items:
        t = trade_records.c
        ranked = select(
            t.creator, t.sku_label, t.direction, t.pub_date, t.net_premium_cny, t.trade_status,
            func.row_number().over(
                partition_by=t.creator, order_by=(desc(t.pub_date), desc(t.post_id))
            ).label("rn"),
        ).where(
            mode_condition(mode, t.is_demo), t.asset_type == "vps",
            t.creator.in_([item["creator"] for item in items]), t.pub_date != "",
        ).subquery()
        latest = {
            row["creator"]: dict(row)
            for row in conn.execute(select(ranked).where(ranked.c.rn == 1)).mappings()
        }
        for item in items:
            trade = latest.get(item["creator"])
            if trade:
                trade.pop("rn")
                trade.pop("creator")
                item["latest_trade"] = trade

    eff_sort = sort if sort in VALID_TRADER_SORTS else "score_desc"
    items.sort(key=lambda it: _trader_sort_key(it, eff_sort))

    total = len(items)
    if page is None and page_size is None:
        return {
            "items": items,
            "total": total,
            "page": 1,
            "page_size": total,
            "total_pages": 1 if total > 0 else 0,
        }

    eff_page = max(1, int(page or 1))
    eff_page_size = max(1, min(200, int(page_size or 20)))
    total_pages = (total + eff_page_size - 1) // eff_page_size if total > 0 else 0
    start_idx = (eff_page - 1) * eff_page_size
    return {
        "items": items[start_idx : start_idx + eff_page_size],
        "total": total,
        "page": eff_page,
        "page_size": eff_page_size,
        "total_pages": total_pages,
    }


def _escape_like(raw: str) -> str:
    """转义 SQL LIKE 通配符，配合 escape='\\\\' 防止用户输入 % / _ / \\ 破坏匹配语义。"""
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_skus(
    conn: Connection,
    mode: str = "all",
    vendor: str | None = None,
    public_mode: bool = False,
    *,
    runtime_settings: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    conditions = [
        mode_condition(mode, trade_records.c.is_demo),
        trade_records.c.asset_type == "vps",
        trade_records.c.sku_key != "unknown",
    ]
    if vendor and vendor != "ALL":
        conditions.append(trade_records.c.vendor == vendor)

    # 1. SQL 层按 sku_key 聚合计数与最新时间（JOIN raw_posts 与重算/趋势域严格一致）
    summary_rows = conn.execute(
        select(
            trade_records.c.sku_key,
            func.count().label("total_count"),
            func.sum(case((trade_records.c.direction == "sell", 1), else_=0)).label("ask_count"),
            func.sum(case((trade_records.c.direction == "buy", 1), else_=0)).label("bid_count"),
            func.max(trade_records.c.pub_date).label("latest_pub_date"),
        )
        .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
        .where(and_(*conditions))
        .group_by(trade_records.c.sku_key)
    ).mappings().all()

    if not summary_rows:
        return []

    # 2. 读取必要字段，按有效 UTC 时间取展示元数据与价格分布，并与全局域基准锚点对齐
    detail_rows = conn.execute(
        select(
            trade_records.c.post_id,
            trade_records.c.sku_key,
            trade_records.c.vendor,
            trade_records.c.sku_label,
            trade_records.c.region,
            trade_records.c.expire_date,
            trade_records.c.trade_status,
            trade_records.c.direction,
            trade_records.c.net_premium_cny,
            trade_records.c.ask_price_cny,
            trade_records.c.pub_date,
        )
        .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
        .where(and_(*conditions))
        .order_by(desc(trade_records.c.pub_date), desc(trade_records.c.post_id))
    ).mappings().all()

    domain_cond = mode_condition(mode, trade_records.c.is_demo)
    ref_dt = _resolve_domain_baseline_ref_dt(conn, domain_cond)
    rt_cfg = (
        runtime_settings
        if runtime_settings is not None
        else get_effective_runtime_settings_from_conn(conn)
    )
    window_days = int(rt_cfg["median_window_days"])
    sku_catalog = get_sku_catalog_from_conn(conn)

    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    detail_rows_sorted = sorted(
        detail_rows,
        key=lambda r: (_try_parse_utc_datetime(r["pub_date"]) or epoch_min, str(r["post_id"])),
        reverse=True,
    )

    latest_meta: dict[str, tuple[str, str, str, str]] = {}
    eligible_sell_prems_map: dict[str, list[tuple[datetime | None, float]]] = defaultdict(list)
    all_sell_prems_map: dict[str, list[tuple[datetime | None, float]]] = defaultdict(list)
    buy_prems_map: dict[str, list[tuple[datetime | None, float]]] = defaultdict(list)
    sell_prices_map: dict[str, list[tuple[datetime | None, float]]] = defaultdict(list)
    # 与详情页统一按站点自然日统计，过期历史报价不参与到价提醒。
    now = datetime.now(timezone.utc)
    today = now.astimezone(rt_cfg["display_tz"]).date()
    month_start = (today - timedelta(days=29)).isoformat()
    week_start = (today - timedelta(days=6)).isoformat()
    active_low: dict[str, float] = {}
    weekly: Counter[str] = Counter()
    for r in detail_rows_sorted:
        sk = r["sku_key"]
        dt = _try_parse_utc_datetime(r["pub_date"])
        if dt and dt <= now:
            day = _format_local_day(dt, rt_cfg["display_tz"])
            if day >= week_start:
                weekly[sk] += 1
            if (day >= month_start and r["direction"] == "sell"
                    and is_open_trade(r, now) and r["net_premium_cny"] is not None):
                price = round(float(r["net_premium_cny"]), 2)
                active_low[sk] = min(price, active_low.get(sk, price))
        if sk not in latest_meta:
            latest_meta[sk] = (r["vendor"], r["sku_label"], r["region"] or "", str(r["pub_date"] or ""))
        if r["direction"] == "sell":
            if r["net_premium_cny"] is not None:
                all_sell_prems_map[sk].append((dt, float(r["net_premium_cny"])))
                if _is_concrete_sku(sk, r["vendor"], sku_catalog=sku_catalog):
                    eligible_sell_prems_map[sk].append((dt, float(r["net_premium_cny"])))
            if r["ask_price_cny"] is not None:
                sell_prices_map[sk].append((dt, float(r["ask_price_cny"])))
        elif r["direction"] == "buy":
            if r["net_premium_cny"] is not None:
                buy_prems_map[sk].append((dt, float(r["net_premium_cny"])))

    watched_skus: set[str] = set() if public_mode else _get_watchlist_sets(conn)[1]
    priority_map = _vendor_priority_map(conn=conn)

    items: list[dict[str, Any]] = []
    for sr in summary_rows:
        sku_key = sr["sku_key"]
        vname, slabel, sregion, latest_pub = latest_meta.get(
            sku_key, ("Unknown", sku_key, "", str(sr["latest_pub_date"] or ""))
        )
        all_sell_prems = all_sell_prems_map.get(sku_key, [])
        eligible_sell_prems = eligible_sell_prems_map.get(sku_key, [])
        buy_prems = buy_prems_map.get(sku_key, [])
        sell_prices = sell_prices_map.get(sku_key, [])

        # 与预警/订阅口径严格统一：仅目录内已注册且厂家匹配的具体 SKU 产出预警基准（*:general / 未注册标为 ineligible）
        is_baseline_eligible = _is_concrete_sku(sku_key, vname, sku_catalog=sku_catalog) or bool(eligible_sell_prems)
        if is_baseline_eligible:
            sell_baseline = _compute_windowed_baseline(eligible_sell_prems, ref_dt, window_days)
            median_ask_prem = sell_baseline["median"]
            b_window_days = sell_baseline["window_days"] if sell_baseline["sample_count"] > 0 else None
            b_sample_count = int(sell_baseline["sample_count"])
            b_fallback = sell_baseline["fallback"]
            b_outliers = int(sell_baseline["outliers_removed"])
        else:
            median_ask_prem = None
            b_window_days = None
            b_sample_count = 0
            b_fallback = "ineligible"
            b_outliers = 0

        buy_baseline = _compute_windowed_baseline(buy_prems, ref_dt, window_days)
        price_baseline = _compute_windowed_baseline(sell_prices, ref_dt, window_days)

        items.append(
            {
                "vendor": vname,
                "vendor_priority": priority_map.get(vname, 2),
                "sku_key": sku_key,
                "sku_label": slabel,
                "region": sregion,
                "total_count": int(sr["total_count"]),
                "ask_count": int(sr["ask_count"] or 0),
                "bid_count": int(sr["bid_count"] or 0),
                "latest_premium_cny": (
                    all_sell_prems[0][1] if all_sell_prems else (buy_prems[0][1] if buy_prems else None)
                ),
                # 最近两次有日期的挂单净溢价，不能使用回退到求购的 latest_premium_cny。
                "ask_change_cny": (
                    round(all_sell_prems[0][1] - all_sell_prems[1][1], 2)
                    if len(all_sell_prems) >= 2 and all_sell_prems[1][0] is not None else None
                ),
                "median_ask_premium_cny": median_ask_prem,
                "median_bid_premium_cny": buy_baseline["median"],
                "median_ask_price_cny": price_baseline["median"],
                "baseline_window_days": b_window_days,
                "baseline_sample_count": b_sample_count,
                "baseline_fallback": b_fallback,
                "outliers_removed": b_outliers,
                "active_low": active_low.get(sku_key),
                "week_posts": weekly[sku_key],
                "latest_pub_date": latest_pub,
                "is_watched": sku_key in watched_skus,
            }
        )

    items.sort(key=lambda x: (x["vendor_priority"], -x["total_count"], x["sku_label"]))
    return items


def _midday_iso_for_day(day_str: str, tz: tzinfo) -> str:
    year, month, day = (int(part) for part in day_str.split("-"))
    return datetime(year, month, day, 12, 0, 0, tzinfo=tz).isoformat()


def _parse_manual_fields_json(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if isinstance(x, str) and x.strip()]
    try:
        parsed = json.loads(str(raw))
    except (ValueError, TypeError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
    return out


def _calendar_week(pairs, now: datetime, display_tz: tzinfo):
    """周榜与单机、对比共用含今天的七个自然日，忽略异常未来时间。"""
    start = (now.astimezone(display_tz).date() - timedelta(days=6)).isoformat()
    return [(r, dt) for r, dt in pairs if dt and dt <= now and _format_local_day(dt, display_tz) >= start]


def get_sku_trend(
    conn: Connection,
    sku_key: str,
    mode: str = "all",
    metric: str = "net_premium",
    days: int = 90,
    limit: int = 500,
    public_mode: bool = False,
    *,
    runtime_settings: dict[str, Any] | None = None,
    include_manual_meta: bool = False,
    calendar_week: bool = False,
    record_day: str | None = None,
) -> dict[str, Any]:
    rt_cfg = (
        runtime_settings
        if runtime_settings is not None
        else get_effective_runtime_settings_from_conn(conn)
    )
    display_tz = rt_cfg["display_tz"]
    tz_name = str(rt_cfg["display_timezone"])
    rt_window_days = int(rt_cfg["median_window_days"])
    domain_cond = mode_condition(mode, trade_records.c.is_demo)
    base_conds = [
        domain_cond,
        trade_records.c.asset_type == "vps",
        trade_records.c.sku_key == sku_key,
    ]
    watched_skus: set[str] = set() if public_mode else _get_watchlist_sets(conn)[1]

    def _empty_response() -> dict[str, Any]:
        return {
            "sku": {
                "sku_key": sku_key,
                "sku_label": sku_key,
                "vendor": "Unknown",
                "region": "",
                "total_count": 0,
                "ask_median": None,
                "bid_median": None,
                "latest_ask": None,
                "latest_bid": None,
                "ask_low": None,
                "ask_high": None,
                "delta_cny": None,
                "baseline_median_cny": None,
                "baseline_window_days": None,
                "baseline_sample_count": 0,
                "baseline_fallback": None,
                "outliers_removed": 0,
                "is_watched": sku_key in watched_skus,
            },
            "metric": metric,
            "timezone": tz_name,
            "total_records_in_window": 0,
            "returned_records": 0,
            "truncated": False,
            "ask_points": [],
            "bid_points": [],
            "ask_daily_median": [],
            "bid_daily_median": [],
            "records": [],
        }

    # 读取该 SKU 在当前域内的全部有效关联记录，按解析后的 UTC 时间排序与窗口筛选：
    # - 折线日均值与区间统计覆盖所选 days 窗口内全部样本（严禁因 limit 截断失真）；
    # - 散点与原始记录按 limit 仅截取最新 N 条并返回 truncated 元信息；
    # - sku.baseline_* 统一使用域级有效 UTC 时间锚点，与列表/概览/预警/订阅 100% 对齐。
    all_sku_rows = conn.execute(
        select(
            trade_records,
            raw_posts.c.title,
            raw_posts.c.link,
        )
        .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
        .where(and_(*base_conds))
    ).mappings().all()

    if not all_sku_rows:
        return _empty_response()

    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    parsed_rows = [(r, _try_parse_utc_datetime(r["pub_date"])) for r in all_sku_rows]
    sku_latest_dt = max((dt for _, dt in parsed_rows if dt is not None), default=None)

    # 仅周榜入口按站点自然日统计；旧接口保留以最后一帖为锚点的历史查询。
    now = datetime.now(timezone.utc)
    today = now.astimezone(display_tz).date()
    if calendar_week and days == 7:
        window_pairs = _calendar_week(parsed_rows, now, display_tz)
    elif days > 0 and sku_latest_dt is not None:
        window_pairs = [(r, dt) for r, dt in parsed_rows if _is_within_window(dt, sku_latest_dt, days)]
    else:
        window_pairs = list(parsed_rows)

    # 大窗口的明细被截断时，允许单独回查日线对应的报价。
    if record_day:
        window_pairs = [(r, dt) for r, dt in window_pairs if dt and _format_local_day(dt, display_tz) == record_day]
    if not window_pairs:
        return _empty_response()

    window_pairs.sort(key=lambda pair: (pair[1] or epoch_min, str(pair[0]["post_id"])))
    effective_limit = max(1, min(int(limit), 2000))
    total_records_in_window = len(window_pairs)
    limited_pairs = window_pairs[-effective_limit:]
    returned_records = len(limited_pairs)
    truncated = total_records_in_window > effective_limit

    value_col = "ask_price_cny" if metric == "ask_price" else "net_premium_cny"

    # 1. 基于窗口内完整有效记录计算日聚合中位数与统计指标（绝不受 limit 截断影响）
    ask_by_day: dict[str, list[float]] = defaultdict(list)
    bid_by_day: dict[str, list[float]] = defaultdict(list)
    all_ask_vals: list[float] = []
    all_bid_vals: list[float] = []

    for r, dt_utc in window_pairs:
        val = r[value_col]
        if val is None:
            continue
        fval = round(float(val), 2)
        if r["direction"] == "sell":
            all_ask_vals.append(fval)
            if dt_utc is not None:
                day = _format_local_day(dt_utc, display_tz)
                ask_by_day[day].append(float(val))
        elif r["direction"] == "buy":
            all_bid_vals.append(fval)
            if dt_utc is not None:
                day = _format_local_day(dt_utc, display_tz)
                bid_by_day[day].append(float(val))

    ask_daily = [
        {
            "date": d,
            "midday_iso": _midday_iso_for_day(d, display_tz),
            "median": round(float(median(vals)), 2),
            "count": len(vals),
        }
        for d, vals in sorted(ask_by_day.items())
    ]
    bid_daily = [
        {
            "date": d,
            "midday_iso": _midday_iso_for_day(d, display_tz),
            "median": round(float(median(vals)), 2),
            "count": len(vals),
        }
        for d, vals in sorted(bid_by_day.items())
    ]

    # 日中位数保持原有四字段契约，区间按方向和日期单独索引。
    daily_ranges = {
        side: {day: {"low": min(values), "high": max(values)} for day, values in grouped.items()}
        for side, grouped in (("ask", ask_by_day), ("bid", bid_by_day))
    }

    # 评价与买卖盘采用相同的近30自然日；已结束的历史报价仅参与分布。
    start = (today - timedelta(days=29)).isoformat()
    history_prices = [float(row[value_col]) for row, dt in parsed_rows
                      if dt and dt <= now and row[value_col] is not None and row["direction"] == "sell"]
    samples, asks, bids = [], [], []
    for row, dt in parsed_rows:
        if not dt or dt > now or row[value_col] is None or _format_local_day(dt, display_tz) < start:
            continue
        price = round(float(row[value_col]), 2)
        if row["direction"] == "sell":
            samples.append(price)
            if is_open_trade(row, now):
                asks.append(price)
        elif row["direction"] == "buy" and is_open_trade(row, now):
            bids.append(price)
    ask, bid = min(asks, default=None), max(bids, default=None)
    market = {
        "history_low": min(history_prices, default=None), "history_high": max(history_prices, default=None),
        "history_count": len(history_prices),
        "history_rank": round(100 * sum((x < ask) + (x == ask) / 2 for x in history_prices) / len(history_prices))
        if ask is not None and len(history_prices) >= 5 else None,
        "ask": ask, "bid": bid, "asks": len(asks), "bids": len(bids),
        "count": len(samples), "median": round(median(samples), 2) if samples else None,
        "low": min(samples, default=None), "high": max(samples, default=None),
        # 同价样本采用中秩，避免全部同价时错误显示为极端高低位。
        "rank": round(100 * sum((x < ask) + (x == ask) / 2 for x in samples) / len(samples))
        if ask is not None else None,
    }

    # 2. 基于截取后的最新 limited_pairs 生成散点与原始交易明细
    ask_points: list[dict[str, Any]] = []
    bid_points: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    for r, dt_utc in limited_pairs:
        tr_status = str(r.get("trade_status") or "active")
        rec_item: dict[str, Any] = {
            "open": is_open_trade(r, now),
            "quote_history": json.loads(r["quote_history_json"] or "[]"),
            "previous_quote_cny": r["previous_quote_cny"],
            "local_day": _format_local_day(dt_utc, display_tz) if dt_utc else None,
            "post_id": r["post_id"],
            "title": r["title"],
            "link": r["link"],
            "creator": r["creator"],
            "direction": r["direction"],
            "trade_status": tr_status,
            "price_mode": r["price_mode"],
            "ask_price_cny": r["ask_price_cny"],
            "net_premium_cny": r["net_premium_cny"],
            "residual_value_cny": r["residual_value_cny"],
            "renew_price": r["renew_price"],
            "renew_currency": r["renew_currency"],
            "billing_cycle": r["billing_cycle"],
            "expire_date": r["expire_date"],
            "transfer_type": r["transfer_type"],
            "parse_source": r["parse_source"],
            "confidence": r["confidence"],
            "pub_date": r["pub_date"],
            "is_demo": bool(r["is_demo"]),
        }
        if include_manual_meta:
            rec_item["manual_override"] = bool(r.get("manual_override"))
            rec_item["manual_fields"] = _parse_manual_fields_json(r.get("manual_fields_json"))
            rec_item["manual_note"] = r.get("manual_note")
            rec_item["manual_edited_by"] = r.get("manual_edited_by")
            rec_item["manual_edited_at"] = r.get("manual_edited_at")
        records.append(rec_item)
        val = r[value_col]
        if val is None or dt_utc is None:
            continue
        day = _format_local_day(dt_utc, display_tz)
        point = {
            "date": day,
            "timestamp": r["pub_date"],
            "value": round(float(val), 2),
            "post_id": r["post_id"],
            "title": r["title"],
            "creator": r["creator"],
            "link": r["link"],
            "trade_status": tr_status,
            "price_mode": r["price_mode"],
            "ask_price_cny": r["ask_price_cny"],
            "net_premium_cny": r["net_premium_cny"],
            "expire_date": r["expire_date"],
            "transfer_type": r["transfer_type"],
            "is_demo": bool(r["is_demo"]),
        }
        if r["direction"] == "sell":
            ask_points.append(point)
        elif r["direction"] == "buy":
            bid_points.append(point)

    delta_cny = round(ask_daily[-1]["median"] - ask_daily[0]["median"], 2) if len(ask_daily) >= 2 else None

    # 3. 使用统一域级基准时间锚点与统一注册 SKU 资格口径计算 sku.baseline_*（与列表、预警、订阅 100% 一致）
    sku_catalog = get_sku_catalog_from_conn(conn)
    last = window_pairs[-1][0]
    domain_ref_dt = _resolve_domain_baseline_ref_dt(conn, domain_cond)
    eligible_baseline_dated = [
        (dt_utc, float(r[value_col]))
        for r, dt_utc in parsed_rows
        if r["direction"] == "sell"
        and r[value_col] is not None
        and _is_concrete_sku(r["sku_key"], r["vendor"], sku_catalog=sku_catalog)
    ]
    is_sku_eligible = _is_concrete_sku(sku_key, last["vendor"], sku_catalog=sku_catalog) or bool(eligible_baseline_dated)
    if is_sku_eligible:
        baseline_info = _compute_windowed_baseline(eligible_baseline_dated, domain_ref_dt, rt_window_days)
        baseline_median = baseline_info["median"]
        baseline_window_days = baseline_info["window_days"] if baseline_info["sample_count"] > 0 else None
        baseline_sample_count = int(baseline_info["sample_count"])
        baseline_fallback = baseline_info["fallback"]
        outliers_removed = int(baseline_info["outliers_removed"])
    else:
        baseline_median = None
        baseline_window_days = None
        baseline_sample_count = 0
        baseline_fallback = "ineligible"
        outliers_removed = 0

    records.reverse()

    return {
        "sku": {
            "sku_key": sku_key,
            "sku_label": last["sku_label"],
            "vendor": last["vendor"],
            "region": last["region"] or "",
            "total_count": total_records_in_window,
            "ask_median": round(float(median(all_ask_vals)), 2) if all_ask_vals else None,
            "bid_median": round(float(median(all_bid_vals)), 2) if all_bid_vals else None,
            "latest_ask": all_ask_vals[-1] if all_ask_vals else None,
            # 使用完整时间窗口，避免旧报价被明细条数上限截断。
            "latest_bid": all_bid_vals[-1] if all_bid_vals else None,
            "ask_low": min(all_ask_vals, default=None),
            "ask_high": max(all_ask_vals, default=None),
            "delta_cny": delta_cny,
            "baseline_median_cny": baseline_median,
            "baseline_window_days": baseline_window_days,
            "baseline_sample_count": baseline_sample_count,
            "baseline_fallback": baseline_fallback,
            "outliers_removed": outliers_removed,
            "is_watched": sku_key in watched_skus,
        },
        "metric": metric,
        "timezone": tz_name,
        "market": market,
        "daily_ranges": daily_ranges,
        "total_records_in_window": total_records_in_window,
        "returned_records": returned_records,
        "truncated": truncated,
        "ask_points": ask_points,
        "bid_points": bid_points,
        "ask_daily_median": ask_daily,
        "bid_daily_median": bid_daily,
        "records": records,
    }


def get_skus_compare(
    conn: Connection,
    sku_keys: list[str],
    mode: str = "all",
    metric: str = "net_premium",
    days: int = 90,
    public_mode: bool = False,
    *,
    runtime_settings: dict[str, Any] | None = None,
    calendar_week: bool = False,
) -> dict[str, Any]:
    """
    多 SKU 同屏走势对比（2~4 个 SKU）：
    - 单次 SQL IN 查出目标 SKU 的全部 VPS 交易记录（JOIN raw_posts）；
    - 统一以对比组内共同最新有效 UTC 时间（无则回退域基准锚点）执行 _is_within_window 裁剪；
    - 复用 _compute_windowed_baseline 与 _midday_iso_for_day 计算各 SKU 汇总指标与日线中位数。
    """
    rt_cfg = (
        runtime_settings
        if runtime_settings is not None
        else get_effective_runtime_settings_from_conn(conn)
    )
    display_tz = rt_cfg["display_tz"]
    tz_name = str(rt_cfg["display_timezone"])
    domain_cond = mode_condition(mode, trade_records.c.is_demo)
    watched_skus: set[str] = set() if public_mode else _get_watchlist_sets(conn)[1]
    sku_catalog = get_sku_catalog_from_conn(conn)
    domain_ref_dt = _resolve_domain_baseline_ref_dt(conn, domain_cond)
    baseline_window_cfg = int(rt_cfg["median_window_days"])
    value_col = "ask_price_cny" if metric == "ask_price" else "net_premium_cny"

    if not sku_keys:
        return {
            "metric": metric,
            "days": days,
            "timezone": tz_name,
            "series": [],
        }

    all_rows = conn.execute(
        select(
            trade_records.c.post_id,
            raw_posts.c.title, raw_posts.c.link,
            trade_records.c.vendor,
            trade_records.c.sku_key,
            trade_records.c.sku_label,
            trade_records.c.region,
            trade_records.c.direction,
            trade_records.c.net_premium_cny,
            trade_records.c.ask_price_cny,
            trade_records.c.pub_date,
        )
        .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
        .where(
            and_(
                domain_cond,
                trade_records.c.asset_type == "vps",
                trade_records.c.sku_key.in_(sku_keys),
            )
        )
    ).mappings().all()

    parsed_by_sku: dict[str, list[tuple[Any, datetime | None]]] = defaultdict(list)
    group_latest_dt: datetime | None = None
    for r in all_rows:
        dt = _try_parse_utc_datetime(r["pub_date"])
        if dt is not None and (group_latest_dt is None or dt > group_latest_dt):
            group_latest_dt = dt
        parsed_by_sku[str(r["sku_key"])].append((r, dt))

    now = datetime.now(timezone.utc)
    compare_ref_dt = group_latest_dt if group_latest_dt is not None else domain_ref_dt
    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    series: list[dict[str, Any]] = []

    for sk in sku_keys:
        sku_parsed = parsed_by_sku.get(sk, [])
        cat_meta = sku_catalog.get(sk)

        if calendar_week and days == 7:
            window_pairs = _calendar_week(sku_parsed, now, display_tz)
        elif days > 0:
            if compare_ref_dt is not None:
                window_pairs = [
                    (r, dt) for r, dt in sku_parsed if _is_within_window(dt, compare_ref_dt, days)
                ]
            else:
                window_pairs = []
        else:
            window_pairs = list(sku_parsed)

        window_pairs.sort(key=lambda pair: (pair[1] or epoch_min, _post_id_sort_key(pair[0]["post_id"])))

        ask_by_day: dict[str, list[float]] = defaultdict(list)
        bid_by_day: dict[str, list[float]] = defaultdict(list)
        all_ask_vals: list[float] = []
        all_bid_vals: list[float] = []
        ask_count = 0
        bid_count = 0

        for r, dt_utc in window_pairs:
            if r["direction"] == "sell":
                ask_count += 1
            elif r["direction"] == "buy":
                bid_count += 1

            val = r[value_col]
            if val is None:
                continue
            fval = round(float(val), 2)
            if r["direction"] == "sell":
                all_ask_vals.append(fval)
                if dt_utc is not None:
                    day = _format_local_day(dt_utc, display_tz)
                    ask_by_day[day].append(float(val))
            elif r["direction"] == "buy":
                all_bid_vals.append(fval)
                if dt_utc is not None:
                    day = _format_local_day(dt_utc, display_tz)
                    bid_by_day[day].append(float(val))

        ask_daily = [
            {
                "date": d,
                "midday_iso": _midday_iso_for_day(d, display_tz),
                "median": round(float(median(vals)), 2),
                "count": len(vals),
            }
            for d, vals in sorted(ask_by_day.items())
        ]
        bid_daily = [
            {
                "date": d,
                "midday_iso": _midday_iso_for_day(d, display_tz),
                "median": round(float(median(vals)), 2),
                "count": len(vals),
            }
            for d, vals in sorted(bid_by_day.items())
        ]

        delta_cny = round(ask_daily[-1]["median"] - ask_daily[0]["median"], 2) if len(ask_daily) >= 2 else None

        if window_pairs:
            last_row = window_pairs[-1][0]
            vname = str(last_row["vendor"] or (cat_meta["vendor"] if cat_meta else "Unknown"))
            slabel = str(last_row["sku_label"] or (cat_meta["label"] if cat_meta else sk))
            sregion = str(last_row["region"] or (cat_meta["region"] if cat_meta else ""))
        elif sku_parsed:
            last_any = max(sku_parsed, key=lambda pair: (pair[1] or epoch_min, _post_id_sort_key(pair[0]["post_id"])))[0]
            vname = str(last_any["vendor"] or (cat_meta["vendor"] if cat_meta else "Unknown"))
            slabel = str(last_any["sku_label"] or (cat_meta["label"] if cat_meta else sk))
            sregion = str(last_any["region"] or (cat_meta["region"] if cat_meta else ""))
        elif cat_meta:
            vname = cat_meta["vendor"]
            slabel = cat_meta["label"]
            sregion = cat_meta["region"]
        else:
            vname = "Unknown"
            slabel = sk
            sregion = ""

        eligible_baseline_dated = [
            (dt_utc, float(r[value_col]))
            for r, dt_utc in sku_parsed
            if r["direction"] == "sell"
            and r[value_col] is not None
            and _is_concrete_sku(r["sku_key"], r["vendor"], sku_catalog=sku_catalog)
        ]
        is_sku_eligible = _is_concrete_sku(sk, vname, sku_catalog=sku_catalog) or bool(eligible_baseline_dated)
        if is_sku_eligible:
            binfo = _compute_windowed_baseline(eligible_baseline_dated, domain_ref_dt, baseline_window_cfg)
            baseline_median = binfo["median"]
            baseline_window_days = binfo["window_days"] if binfo["sample_count"] > 0 else None
            baseline_sample_count = int(binfo["sample_count"])
            baseline_fallback = binfo["fallback"]
            outliers_removed = int(binfo["outliers_removed"])
        else:
            baseline_median = None
            baseline_window_days = None
            baseline_sample_count = 0
            baseline_fallback = "ineligible"
            outliers_removed = 0

        # 仅引用卖家明确标注的硬件片段，不把流量、价格或系列名推断为配置。
        spec = None
        for row, _ in reversed(window_pairs):
            if row["direction"] != "sell":
                continue
            parts = re.findall(
                r"(?<![A-Za-z0-9.])\d+(?:\.\d+)?\s*(?:vCPU|核|GB?\s*(?:RAM|内存|SSD|NVMe|硬盘)|C\d+G(?:\d+G)?)",
                row["title"] or "", re.I,
            )
            if parts:
                spec = {"text": " · ".join(parts[:3]), "link": row["link"]}
                break
        series.append(
            {
                "spec": spec,
                "sku_key": sk,
                "sku_label": slabel,
                "vendor": vname,
                "region": sregion,
                "total_count": len(window_pairs),
                "ask_count": ask_count,
                "bid_count": bid_count,
                "ask_median": round(float(median(all_ask_vals)), 2) if all_ask_vals else None,
                "bid_median": round(float(median(all_bid_vals)), 2) if all_bid_vals else None,
                "latest_ask": all_ask_vals[-1] if all_ask_vals else None,
                "delta_cny": delta_cny,
                "baseline_median_cny": baseline_median,
                "baseline_window_days": baseline_window_days,
                "baseline_sample_count": baseline_sample_count,
                "baseline_fallback": baseline_fallback,
                "outliers_removed": outliers_removed,
                "is_watched": sk in watched_skus,
                "ask_daily_median": ask_daily,
                "bid_daily_median": bid_daily,
            }
        )

    return {
        "metric": metric,
        "days": days,
        "timezone": tz_name,
        "series": series,
    }


def get_user_profile(
    conn: Connection,
    creator: str,
    mode: str = "all",
    public_mode: bool = False,
) -> dict[str, Any]:
    watched_users: set[str] = set() if public_mode else _get_watchlist_sets(conn)[0]

    score_row = conn.execute(
        select(trader_scores)
        .where(and_(mode_condition(mode, trader_scores.c.is_demo), trader_scores.c.creator == creator))
        .order_by(desc(trader_scores.c.score))
        .limit(1)
    ).mappings().first()
    score_entry = _row_to_trader_dict(score_row, watched_users) if score_row else None

    posts = conn.execute(
        select(
            raw_posts.c.post_id,
            raw_posts.c.title,
            raw_posts.c.category,
            raw_posts.c.link,
            raw_posts.c.pub_date,
            raw_posts.c.is_demo,
            trade_records.c.direction,
            trade_records.c.trade_status,
            trade_records.c.asset_type,
            trade_records.c.vendor,
            trade_records.c.sku_key,
            trade_records.c.sku_label,
            trade_records.c.price_mode,
            trade_records.c.ask_price_cny,
            trade_records.c.net_premium_cny,
            trade_records.c.expire_date,
            trade_records.c.quote_history_json,
            trade_records.c.transfer_type,
        )
        .select_from(raw_posts.outerjoin(trade_records, trade_records.c.post_id == raw_posts.c.post_id))
        .where(and_(mode_condition(mode, raw_posts.c.is_demo), raw_posts.c.creator == creator))
        .order_by(desc(raw_posts.c.pub_date))
    ).mappings().all()

    cat_counts: dict[str, int] = defaultdict(int)
    timeline: list[dict[str, Any]] = []
    for r in posts:
        cat = (r["category"] or "other").strip().lower() or "other"
        cat_counts[cat] += 1
        timeline.append(
            {
                "post_id": r["post_id"],
                "title": r["title"],
                "category": cat,
                "category_label": CATEGORY_LABELS.get(cat, cat),
                "quote_history": json.loads(r["quote_history_json"] or "[]"),
                "open": is_open_trade(r),
                "link": r["link"],
                "pub_date": r["pub_date"],
                "is_demo": bool(r["is_demo"]),
                "direction": r["direction"],
                "trade_status": r["trade_status"],
                "asset_type": r["asset_type"],
                "vendor": r["vendor"],
                "sku_key": r["sku_key"],
                "sku_label": r["sku_label"],
                "price_mode": r["price_mode"],
                "ask_price_cny": r["ask_price_cny"],
                "net_premium_cny": r["net_premium_cny"],
                "expire_date": r["expire_date"],
                "transfer_type": r["transfer_type"],
            }
        )

    bp = raw_posts.alias("bp")
    sp = raw_posts.alias("sp")
    flips = conn.execute(
        select(
            flip_pairs,
            bp.c.title.label("buy_title"),
            bp.c.link.label("buy_link"),
            sp.c.title.label("sell_title"),
            sp.c.link.label("sell_link"),
        )
        .select_from(
            flip_pairs.outerjoin(bp, bp.c.post_id == flip_pairs.c.buy_post_id).outerjoin(
                sp, sp.c.post_id == flip_pairs.c.sell_post_id
            )
        )
        .where(and_(mode_condition(mode, flip_pairs.c.is_demo), flip_pairs.c.creator == creator))
        .order_by(desc(flip_pairs.c.sell_date))
    ).mappings().all()

    flip_list = [
        {
            "id": f["id"],
            "sku_key": f["sku_key"],
            "sku_label": f["sku_label"],
            "buy_post_id": f["buy_post_id"],
            "sell_post_id": f["sell_post_id"],
            "buy_title": f["buy_title"] or "",
            "sell_title": f["sell_title"] or "",
            "buy_link": f["buy_link"] or "",
            "sell_link": f["sell_link"] or "",
            "buy_price_cny": f["buy_price_cny"],
            "sell_price_cny": f["sell_price_cny"],
            "buy_premium_cny": f["buy_premium_cny"],
            "sell_premium_cny": f["sell_premium_cny"],
            "profit_cny": f["profit_cny"],
            "hold_days": f["hold_days"],
            "buy_date": f["buy_date"],
            "sell_date": f["sell_date"],
            "is_demo": bool(f["is_demo"]),
        }
        for f in flips
    ]

    category_breakdown = [
        {"category": k, "label": CATEGORY_LABELS.get(k, k), "count": v}
        for k, v in sorted(cat_counts.items(), key=lambda x: -x[1])
    ]

    if score_entry is None:
        score_entry = {
            "creator": creator,
            "score": 0,
            "risk_level": "low",
            "breakdown": {
                "flip_score": 0.0,
                "ratio_score": 0.0,
                "freq_score": 0.0,
                "premium_score": 0.0,
            },
            "flip_count": 0,
            "est_profit_cny": 0.0,
            "total_posts": len(timeline),
            "vps_trade_posts": 0,
            "trade_ratio": 0.0,
            "recent_30d_buys": 0,
            "recent_30d_sells": 0,
            "avg_premium_deviation": 0.0,
            "tags": ["无 VPS 交易记录"] if timeline else ["未收录用户"],
            "top_vendors": [],
            "latest_pub_date": timeline[0]["pub_date"] if timeline else None,
            "is_watched": creator in watched_users,
        }

    return {
        "profile": score_entry,
        "category_breakdown": category_breakdown,
        "flip_pairs": flip_list,
        "timeline": timeline,
    }


def _offer_band(offers: list[dict[str, Any]]) -> dict[str, Any]:
    """同一卖家仅计最近一帖；保留有效样本中的近三帖，便于核对报价。"""
    by_seller = {}
    for row in offers:
        by_seller.setdefault(row["creator"].casefold(), row)
    values, _ = _filter_iqr_outliers([row["net_premium_cny"] for row in by_seller.values()])
    valid = set(values)
    refs = [row for row in by_seller.values() if row["net_premium_cny"] in valid][:3]
    result = {"count": len(values), "refs": refs, "prices": sorted(values), "low": None, "median": None, "high": None}
    if len(values) >= 3:
        low, mid, high = quantiles(values, n=4, method="inclusive")
        result.update(low=round(low, 2), median=round(mid, 2), high=round(high, 2))
    return result


def market_offers(conn: Connection, mode: str, sku: str | None = None,
                  exclude: str | None = None, *, fx_rates: dict[str, float] | None = None) -> dict[str, Any]:
    """近 90 天按机型和数据域独立估价。捡漏只看 30 天内在售帖，排除卖家自己的所有报价。"""
    now = datetime.now(timezone.utc)
    catalog = get_sku_catalog_from_conn(conn)
    t = trade_records.c
    query = (select(t.post_id, t.creator, t.sku_key, t.sku_label, t.vendor, t.region, t.pub_date,
                    t.trade_status, t.is_demo, t.net_premium_cny, t.ask_price_cny, t.expire_date,
                    t.previous_quote_cny, t.quote_history_json, t.price_mode, t.renew_price, t.renew_currency, t.billing_cycle, raw_posts.c.link, raw_posts.c.title)
             .select_from(trade_records.join(raw_posts, t.post_id == raw_posts.c.post_id))
             .where(mode_condition(mode, t.is_demo), t.asset_type == "vps", t.direction == "sell",
                    t.net_premium_cny.is_not(None), t.pub_date >= (now - timedelta(days=92)).date().isoformat()))
    excluded_owner = None
    if sku:
        query = query.where(t.sku_key == sku)
        # 由长期趋势中的旧帖进入估价时，原卖家可能不在近 90 天查询结果内。
        if exclude:
            excluded_owner = conn.execute(select(t.creator, t.is_demo).where(
                t.post_id == exclude, t.sku_key == sku, mode_condition(mode, t.is_demo))).first()
    groups = defaultdict(list)
    for row in conn.execute(query).mappings():
        dt = _try_parse_utc_datetime(row["pub_date"])
        if not dt or not now - timedelta(days=90) <= dt <= now or not math.isfinite(row["net_premium_cny"]):
            continue
        if not _is_concrete_sku(row["sku_key"], row["vendor"], sku_catalog=catalog):
            continue
        if row["creator"].strip().casefold() in ("", "unknown"):
            continue
        offer = dict(row)
        history = json.loads(offer.pop("quote_history_json") or "[]")
        offer["updated"] = history[-1]["at"] if history else row["pub_date"]
        offer["open"] = is_open_trade(row, now)
        groups[(row["sku_key"], row["is_demo"])].append((dt, offer))
    deals, estimates = [], []
    for (_, demo), pairs in groups.items():
        pairs.sort(key=lambda p: (p[0], p[1]["post_id"]), reverse=True)
        offers = [row for _, row in pairs]
        if sku:
            owner = excluded_owner.creator.casefold() if excluded_owner and excluded_owner.is_demo == demo else None
            estimates.append({"demo": bool(demo), **_offer_band(
                [r for r in offers if r["creator"].casefold() != owner])})
            continue
        # 先按卖家压缩参考集，重复发帖不会增加权重。
        sellers = {}
        for row in offers:
            sellers.setdefault(row["creator"].casefold(), row)
        if len(sellers) < 4:
            continue
        bands = {}
        for dt, row in pairs:
            if dt < now - timedelta(days=30):
                break
            if not row["open"]:
                continue
            # 历史基准保留发帖报价，当前卖单按今天的残值折算，和计算器、预算筛选同口径。
            row = dict(row)
            residual = calculate_residual_value(row["renew_price"], row["renew_currency"],
                                                row["billing_cycle"], row["expire_date"], now, fx_rates)
            if row["price_mode"] in ("premium", "residual_plus"):
                total = round(residual + row["net_premium_cny"], 2) if residual is not None else None
                row["ask_price_cny"] = total if total is not None and total > 0 else None
            elif row["price_mode"] == "total" and residual is not None and row["ask_price_cny"] is not None:
                row["net_premium_cny"] = round(row["ask_price_cny"] - residual, 2)
            seller = row["creator"].casefold()
            if seller not in bands:
                bands[seller] = _offer_band([r for name, r in sellers.items() if name != seller])
            band = bands[seller]
            mid = band["median"]
            if mid is None or row["net_premium_cny"] >= mid:
                continue
            gap = round(mid - row["net_premium_cny"], 2)
            # 正中位数同时满足金额和比例门槛；零或负溢价不计算折价率。
            if gap >= 10 and (mid <= 0 or gap >= mid * 0.10):
                deals.append({**row, "median": mid, "count": band["count"], "gap": gap,
                              "discount": round(gap / mid * 100, 1) if mid > 0 else None,
                              "timestamp": dt.timestamp()})
    return {"items": deals, "estimates": sorted(estimates, key=lambda e: e["demo"])}


def market_calendar(conn: Connection, mode: str, month: str, zone: tzinfo) -> dict[str, Any]:
    """按展示时区切日；比较基准只使用该日之前的报价，真实和演示分别统计。"""
    first = datetime.strptime(month, "%Y-%m").replace(tzinfo=zone)
    end = (first + timedelta(days=32)).replace(day=1)
    now = datetime.now(timezone.utc)
    catalog = get_sku_catalog_from_conn(conn)
    t = trade_records.c
    rows = conn.execute(select(t.sku_key, t.sku_label, t.vendor, t.pub_date, t.creator, t.direction,
                               t.net_premium_cny, t.is_demo)
                        .where(mode_condition(mode, t.is_demo), t.asset_type == "vps",
                               t.pub_date >= (first-timedelta(days=92)).date().isoformat(),
                               t.pub_date < (end+timedelta(days=2)).date().isoformat())).mappings()
    days = {}
    quotes = defaultdict(lambda: defaultdict(list))
    for r in rows:
        dt = _try_parse_utc_datetime(r["pub_date"])
        if not dt or dt > now or dt >= end:
            continue
        day = dt.astimezone(zone).date()
        if dt >= first:
            data = days.setdefault(day.isoformat(), {"count": 0, "offers": []})
            data["count"] += 1
        if (r["direction"] != "sell" or r["net_premium_cny"] is None
                or not _is_concrete_sku(r["sku_key"], r["vendor"], sku_catalog=catalog)):
            continue
        quotes[(r["sku_key"], r["is_demo"])][day].append((dt, r))

    for (key, demo), daily in quotes.items():
        previous = None
        history = {}
        for day, entries in sorted(daily.items()):
            entries.sort(key=lambda x:x[0])
            prices = [r["net_premium_cny"] for _, r in entries]
            mid = round(median(prices), 2)
            row = entries[-1][1]
            if day >= first.date():
                cheapest = min(entries, key=lambda x:x[1]["net_premium_cny"])[1]
                refs = [p for seller, (d,p) in history.items() if (day-d).days <= 90
                        and seller != cheapest["creator"].casefold()]
                valid, _ = _filter_iqr_outliers(refs)
                base = median(valid) if len(valid) >= 3 else None
                gap = round(base - min(prices), 2) if base is not None else None
                days[day.isoformat()]["offers"].append({
                    "sku": key, "label": row["sku_label"], "vendor": row["vendor"], "demo": bool(demo),
                    "median": mid, "low": min(prices), "count": len(prices),
                    "delta": round(mid - previous, 2) if previous is not None else None,
                    "gap": gap if gap is not None and gap >= 10 and (base <= 0 or gap >= base*0.1) else None,
                })
            previous = mid
            for _, r in entries:
                if r["creator"].casefold() not in ("", "unknown"):
                    history[r["creator"].casefold()] = (day, r["net_premium_cny"])
    for data in days.values():
        data["offers"].sort(key=lambda r: (-(r["gap"] or 0), -r["count"], r["sku"]))
    return days


def _market_pulse(
    conn: Connection, mode: str, display_tz: tzinfo, now: datetime,
    catalog: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """近七个自然日按发帖时间统计，不把求购或挂单当成成交。"""
    today = now.astimezone(display_tz).date()
    dates = [(today - timedelta(days=n)).isoformat() for n in range(6, -1, -1)]
    counts = dict.fromkeys(dates, 0)
    activity: Counter[str] = Counter()
    names: dict[str, dict[str, str]] = {}
    prices: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    bargains = []
    listings = []
    # 两个相邻等长窗口分别统计发帖量和卖单中位数，避免自然日跨零点造成跳变。
    windows = {hours: defaultdict(lambda: [[0, []], [0, []]]) for hours in (24, 168)}
    t = trade_records.c
    # RSS 记录为 UTC ISO；先宽取候选，再按展示时区精确切日，兼容历史带偏移的时间。
    # 预警表按帖子去重，避免同一挂单有多条预警时重复计数。
    low_posts = select(alerts.c.post_id).where(
        alerts.c.alert_type == "bargain_drop", mode_condition(mode, alerts.c.is_demo)
    )
    rows = conn.execute(
        select(t.sku_key, t.sku_label, t.vendor, t.pub_date, t.direction, t.net_premium_cny,
               t.trade_status, t.ask_price_cny, t.price_mode, t.previous_quote_cny, t.region, t.expire_date, t.quote_history_json,
               raw_posts.c.link, raw_posts.c.title, t.post_id.in_(low_posts).label("bargain"))
        .select_from(trade_records.outerjoin(raw_posts, raw_posts.c.post_id == t.post_id))
        .where(mode_condition(mode, t.is_demo), t.asset_type == "vps",
               t.pub_date >= (today - timedelta(days=16)).isoformat())
        .order_by(desc(t.pub_date), desc(t.post_id))
    ).mappings()
    for row in rows:
        dt = _try_parse_utc_datetime(row["pub_date"])
        if dt is None or dt > now:
            continue
        day = _format_local_day(dt, display_tz)
        if day in counts:
            counts[day] += 1
        key = row["sku_key"]
        if not _is_concrete_sku(key, row["vendor"], sku_catalog=catalog):
            continue
        names.setdefault(key, {field: row[field] for field in ("sku_key", "sku_label", "vendor")})
        price = row["net_premium_cny"]
        age = (now - dt).total_seconds()
        for hours, buckets in windows.items():
            period = int(age // (hours * 3600))
            if period < 2:
                bucket = buckets[key][period]
                bucket[0] += 1
                if row["direction"] == "sell" and price is not None:
                    bucket[1].append(price)
        if day not in counts:
            continue
        activity[key] += 1
        if row["direction"] == "sell" and is_open_trade(row, now):
            total = row["price_mode"] == "total"
            changes_for_post = json.loads(row["quote_history_json"] or "[]")
            cuts = [item for item in changes_for_post if item["before"] > item["after"]]
            listings.append((dt, {**names[key], "region": row["region"],
                                  "cuts": len(cuts), "last_cut": cuts[-1]["at"] if cuts else None,
                                  "saved": round(sum(c["before"] - c["after"] for c in cuts), 2), "posted": row["pub_date"], "link": row["link"],
                                  "title": row["title"], "previous": row["previous_quote_cny"],
                                  "total": total, "value": row["ask_price_cny"] if total else price}))
        if row["direction"] != "sell" or price is None:
            continue
        prices[key][day].append(price)
        # 低价只展示现有规则命中的在售记录，不自行推断折扣。
        if row["bargain"] and is_open_trade(row, now):
            bargains.append((dt, {**names[key], "value": price, "posted": row["pub_date"], "link": row["link"]}))

    movers = []
    for key, daily in prices.items():
        if len(daily) < 2:
            continue
        delta = round(round(median(daily[max(daily)]), 2) - round(median(daily[min(daily)]), 2), 2)
        if delta:
            movers.append({**names[key], "value": delta})
    movers.sort(key=lambda item: (-abs(item["value"]), item["sku_key"]))
    bargains.sort(key=lambda pair: pair[0], reverse=True)
    listings.sort(key=lambda pair: pair[0], reverse=True)
    changes = {}
    for hours, buckets in windows.items():
        ranking = []
        for key, ((count, asks), (prev_count, prev_asks)) in buckets.items():
            delta = round(median(asks) - median(prev_asks), 2) if asks and prev_asks else None
            if delta or count != prev_count:
                ranking.append({**names[key], "value": delta, "heat": count - prev_count, "count": count,
                                "samples": len(asks), "prior_samples": len(prev_asks)})
        ranking.sort(key=lambda r: (-abs(r["value"] or 0), -abs(r["heat"]), r["sku_key"]))
        # 按不同维度分别取候选，避免大幅涨价挤掉跌幅榜和纯热度变化。
        leaders = ranking[:10]
        for sign in (1, -1):
            leaders.extend([r for r in ranking if (r["value"] or 0) * sign > 0][:10])
        leaders.extend(sorted(ranking, key=lambda r: -abs(r["heat"]))[:10])
        changes[str(hours)] = list({r["sku_key"]: r for r in leaders}.values())

    return {
        "days": [{"date": day, "count": count} for day, count in counts.items()],
        "hot": [{**names[key], "value": count} for key, count in activity.most_common(5)],
        "changes": changes,
        "latest": [item for _, item in listings[:200]],
        "drops": [item for _, item in listings if item["previous"] is not None or item["cuts"]][:200],
        "movers": movers[:5],
        "bargains": [item for _, item in bargains[:5]],
    }


def get_overview(
    conn: Connection,
    mode: str = "all",
    public_mode: bool = False,
    *,
    runtime_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # 合并 raw_posts 的 real / demo / total 统计为单次 GROUP BY 查询
    post_counts_rows = conn.execute(
        select(raw_posts.c.is_demo, func.count().label("cnt")).group_by(raw_posts.c.is_demo)
    ).mappings().all()
    post_counts_by_demo = {int(r["is_demo"]): int(r["cnt"]) for r in post_counts_rows}
    real_posts = post_counts_by_demo.get(0, 0)
    demo_posts = post_counts_by_demo.get(1, 0)
    normalized_mode = (mode or "all").strip().lower()
    if normalized_mode == "real":
        total_posts = real_posts
    elif normalized_mode == "demo":
        total_posts = demo_posts
    else:
        total_posts = real_posts + demo_posts

    vps_trades = int(
        conn.execute(
            select(func.count())
            .select_from(trade_records)
            .where(and_(mode_condition(mode, trade_records.c.is_demo), trade_records.c.asset_type == "vps"))
        ).scalar_one()
    )
    alert_count_cond = (
        mode_condition(mode, alerts.c.is_demo)
        if public_mode
        else and_(mode_condition(mode, alerts.c.is_demo), alerts.c.is_read == 0)
    )
    unread_alerts = int(
        conn.execute(select(func.count()).select_from(alerts).where(alert_count_cond)).scalar_one()
    )
    alert_domain_cond = mode_condition(mode, alerts.c.is_demo)
    alert_keys_total = int(
        conn.execute(select(func.count()).select_from(alerts).where(alert_domain_cond)).scalar_one()
    )
    alert_keys = [
        str(r[0])
        for r in conn.execute(
            select(alerts.c.alert_key)
            .where(alert_domain_cond)
            .order_by(desc(alerts.c.created_at), desc(alerts.c.id))
            .limit(OVERVIEW_ALERT_KEYS_LIMIT)
        ).all()
        if r[0]
    ]
    alert_keys_truncated = alert_keys_total > len(alert_keys)
    flip_count = int(
        conn.execute(select(func.count()).select_from(flip_pairs).where(mode_condition(mode, flip_pairs.c.is_demo))).scalar_one()
    )
    suspect_count = int(
        conn.execute(
            select(func.count(func.distinct(trader_scores.c.creator)))
            .select_from(trader_scores)
            .where(
                and_(
                    mode_condition(mode, trader_scores.c.is_demo),
                    trader_scores.c.risk_level.in_(["high", "medium"]),
                )
            )
        ).scalar_one()
    )

    catalog = get_catalog_from_conn(conn, include_disabled=False)
    enabled_vendors = list(catalog.get("vendors", []))
    primary_vendors = [v for v in enabled_vendors if int(v.get("priority", 2)) == 1]
    selected_vendors = primary_vendors[:6] if primary_vendors else enabled_vendors[:3]
    featured_vendors = [str(v["name"]) for v in selected_vendors if str(v.get("name") or "").strip()]
    display_map = {
        str(v["name"]): str(v.get("display_name") or v["name"])
        for v in enabled_vendors
        if str(v.get("name") or "").strip()
    }

    # 合并重点商家为单次 IN 查询（若全空则跳过 vendor.in_([]) 查询）
    domain_cond = mode_condition(mode, trade_records.c.is_demo)
    if featured_vendors:
        featured_rows = conn.execute(
            select(
                trade_records.c.vendor,
                trade_records.c.sku_key,
                trade_records.c.sku_label,
                trade_records.c.direction,
                trade_records.c.net_premium_cny,
                trade_records.c.pub_date,
            )
            .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
            .where(
                and_(
                    domain_cond,
                    trade_records.c.asset_type == "vps",
                    trade_records.c.vendor.in_(featured_vendors),
                )
            )
        ).mappings().all()
        ref_dt = _resolve_domain_baseline_ref_dt(conn, domain_cond)
    else:
        featured_rows = []
        ref_dt = None
    rt_cfg = (
        runtime_settings
        if runtime_settings is not None
        else get_effective_runtime_settings_from_conn(conn)
    )
    window_days = int(rt_cfg["median_window_days"])

    rows_by_vendor: dict[str, list[Any]] = defaultdict(list)
    for r in featured_rows:
        rows_by_vendor[r["vendor"]].append(r)

    vendor_cards: list[dict[str, Any]] = []
    for vname in featured_vendors:
        v_rows = rows_by_vendor.get(vname, [])
        sell_prems: list[tuple[datetime | None, float]] = []
        ask_count = 0
        bid_count = 0
        sku_counts: dict[str, tuple[str, int]] = {}

        for r in v_rows:
            if r["direction"] == "sell":
                ask_count += 1
                if r["net_premium_cny"] is not None:
                    dt = _try_parse_utc_datetime(r["pub_date"])
                    sell_prems.append((dt, float(r["net_premium_cny"])))
            elif r["direction"] == "buy":
                bid_count += 1

            sk = r["sku_key"]
            if sk != "unknown":
                prev_label, prev_cnt = sku_counts.get(sk, (r["sku_label"], 0))
                sku_counts[sk] = (prev_label, prev_cnt + 1)

        hot_sku = None
        if sku_counts:
            top_key, (top_label, top_cnt) = max(sku_counts.items(), key=lambda kv: kv[1][1])
            hot_sku = {"sku_key": top_key, "sku_label": top_label, "count": top_cnt}

        vendor_baseline = _compute_windowed_baseline(sell_prems, ref_dt, window_days)

        vendor_cards.append(
            {
                "vendor": vname,
                "display_name": display_map.get(vname, vname),
                "trade_count": len(v_rows),
                "ask_count": ask_count,
                "bid_count": bid_count,
                "median_premium_cny": vendor_baseline["median"],
                "hot_sku": hot_sku,
            }
        )

    sync_row = conn.execute(select(sync_meta).where(sync_meta.c.id == 1)).mappings().first()
    sync_info = dict(sync_row) if sync_row else {
        "last_sync_at": None,
        "status": "idle",
        "last_added": 0,
        "last_total": 0,
        "error_message": "",
    }

    return {
        "pulse": _market_pulse(
            conn, mode, rt_cfg["display_tz"], datetime.now(timezone.utc), build_sku_catalog_map(catalog)
        ),
        "stats": {
            "total_posts": total_posts,
            "vps_trades": vps_trades,
            "suspect_traders": suspect_count,
            "unread_alerts": unread_alerts,
            "flip_pairs": flip_count,
            "real_posts": real_posts,
            "demo_posts": demo_posts,
        },
        "alert_keys": alert_keys,
        "alert_keys_total": alert_keys_total,
        "alert_keys_truncated": alert_keys_truncated,
        "featured_vendors": vendor_cards,
        "sync_meta": sync_info,
    }


def query_alerts(
    conn: Connection,
    mode: str = "all",
    alert_type: str | None = None,
    severity: str | None = None,
    is_read: str | None = None,
    limit: int = 100,
    public_mode: bool = False,
    offset: int = 0,
    targets: tuple[list[str], list[str]] | None = None,
) -> dict[str, Any]:
    conditions = [mode_condition(mode, alerts.c.is_demo)]
    # 显式空集合匹配零条，防止误返回全站预警。
    if targets is not None:
        skus, users = targets
        conditions.append(or_(alerts.c.sku_key.in_(skus), alerts.c.creator.in_(users)))
    if alert_type and alert_type != "all":
        conditions.append(alerts.c.alert_type == alert_type)
    if severity and severity != "all":
        conditions.append(alerts.c.severity == severity)
    if not public_mode:
        if is_read in {"0", "false", "unread"}:
            conditions.append(alerts.c.is_read == 0)
        elif is_read in {"1", "true", "read"}:
            conditions.append(alerts.c.is_read == 1)

    sev_rank = case(
        (alerts.c.severity == "high", 0),
        (alerts.c.severity == "medium", 1),
        else_=2,
    )

    if public_mode:
        order_clauses = (desc(alerts.c.created_at), desc(alerts.c.id))
    else:
        order_clauses = (alerts.c.is_read.asc(), sev_rank.asc(), desc(alerts.c.created_at), desc(alerts.c.id))

    # 同一秒可能写入多条预警，按 ID 打破并列；筛选总数与全局未读数分别计算。
    total = conn.execute(select(func.count()).select_from(alerts).where(and_(*conditions))).scalar_one()
    rows = conn.execute(
        select(alerts)
        .where(and_(*conditions))
        .order_by(*order_clauses)
        .offset(offset)
        .limit(limit)
    ).mappings().all()

    unread_cond = (
        mode_condition(mode, alerts.c.is_demo)
        if public_mode
        else and_(mode_condition(mode, alerts.c.is_demo), alerts.c.is_read == 0)
    )
    unread_total = int(
        conn.execute(select(func.count()).select_from(alerts).where(unread_cond)).scalar_one()
    )

    items = []
    for r in rows:
        try:
            detail = json.loads(r["detail_json"] or "{}")
        except json.JSONDecodeError:
            detail = {}
        items.append(
            {
                "id": r["id"],
                "alert_key": r["alert_key"],
                "alert_type": r["alert_type"],
                "severity": r["severity"],
                "creator": r["creator"],
                "sku_key": r["sku_key"],
                "post_id": r["post_id"],
                "title": r["title"],
                "summary": r["summary"],
                "detail": detail,
                "is_read": False if public_mode else bool(r["is_read"]),
                "created_at": r["created_at"],
                "is_demo": bool(r["is_demo"]),
            }
        )
    return {"items": items, "unread_count": unread_total, "total": total}


def mark_alert_read(conn: Connection, alert_id: int, is_read: bool) -> int:
    res = conn.execute(update(alerts).where(alerts.c.id == alert_id).values(is_read=1 if is_read else 0))
    return int(res.rowcount or 0)


def mark_all_alerts_read(conn: Connection, mode: str = "all") -> int:
    res = conn.execute(
        update(alerts)
        .where(and_(mode_condition(mode, alerts.c.is_demo), alerts.c.is_read == 0))
        .values(is_read=1)
    )
    return int(res.rowcount or 0)


# ==================== B-3：解析质量看板聚合 ====================

_UNMATCHED_ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{1,23}")
_UNMATCHED_CN_SEG_RE = re.compile(r"[\u4e00-\u9fff]{2,12}")
_UNMATCHED_CN_SPLIT_RE = re.compile(
    r"(?:剩余价值|明盘|一口价|打包价|总价|溢价|折价|立减|年付|季付|月付|半年付|续费|到期|原油|原邮|带邮|改邮|包push|包邮|自用|吃灰|"
    r"诚收|高价收|慢出|急出|出掉|已出|已售|已收|已收到|已买到|封帖|已封帖|不出了|不收了|求购|转让|出售|收一台|出一台|出个|收个|"
    r"小鸡|服务器|云服务器|机器|机子|老款|绝版|传家宝|私聊|询价|详谈|直连|三网|优化|线路|流量|带宽|翻倍|免费|优惠|账号|整号|带号|"
    r"一台|两台|一台出|出的|收的|可以|需要|谢谢|大佬|各位|朋友|问题|帮忙|看看|如何|怎么)"
)

_ASCII_STOPWORDS = {
    "vps",
    "usd",
    "cny",
    "rmb",
    "eur",
    "cad",
    "hkd",
    "jpy",
    "push",
    "pm",
    "tg",
    "qq",
    "mb",
    "gb",
    "tb",
    "mbps",
    "gbps",
    "cpu",
    "ram",
    "ssd",
    "hdd",
    "nvme",
    "ipv4",
    "ipv6",
    "ip",
    "http",
    "https",
    "www",
    "com",
    "net",
    "org",
    "cn",
    "io",
    "sell",
    "buy",
    "out",
    "in",
    "year",
    "month",
    "day",
    "yr",
    "mo",
    "free",
    "new",
    "old",
    "pro",
    "plus",
    "max",
    "mini",
    "lite",
    "kvm",
    "nat",
    "bgp",
    "cn2",
    "gia",
    "cmin2",
    "iij",
    "nodeseek",
}

_CN_STOPWORDS = {
    "剩余价值",
    "剩余",
    "残值",
    "明盘",
    "一口价",
    "溢价",
    "折价",
    "立减",
    "原价",
    "平价",
    "平出",
    "年付",
    "季付",
    "月付",
    "半年付",
    "续费",
    "到期",
    "原油",
    "原邮",
    "带原邮",
    "带原油",
    "改邮",
    "改邮箱",
    "带邮",
    "带号",
    "整号",
    "带账号",
    "自用",
    "吃灰",
    "诚收",
    "诚心收",
    "高价收",
    "慢出",
    "急出",
    "打包出",
    "出掉",
    "已出",
    "已售",
    "已收",
    "已收到",
    "已买到",
    "封帖",
    "已封帖",
    "不出了",
    "不收了",
    "求购",
    "转让",
    "出售",
    "出一台",
    "收一台",
    "出个",
    "收个",
    "小鸡",
    "服务器",
    "云服务器",
    "主机",
    "机器",
    "机子",
    "老款",
    "绝版",
    "传家宝",
    "私聊",
    "询价",
    "详谈",
    "直连",
    "三网",
    "优化",
    "线路",
    "流量",
    "带宽",
    "翻倍",
    "免费",
    "优惠",
    "一台",
    "两台",
    "一个",
    "两个",
    "美西",
    "洛杉矶",
    "香港",
    "日本",
    "东京",
    "大阪",
    "新加坡",
    "美国",
    "德国",
    "英国",
    "荷兰",
    "法国",
    "韩国",
    "台湾",
    "国内",
}


def _extract_unmatched_terms_from_title(title: str) -> set[str]:
    """从未收录/general 标题提取候选英数型号词与常见 2-4 字中文短语，过滤交易停用词。"""
    terms: set[str] = set()
    if not title:
        return terms

    # 1. 英数型号词
    for m in _UNMATCHED_ASCII_TOKEN_RE.finditer(title):
        raw = m.group(0).strip("._-")
        if len(raw) < 2:
            continue
        low = raw.lower()
        if low in _ASCII_STOPWORDS:
            continue
        # 跳过纯数字+单位（如 100g / 1t / 2c / 4g / 100m）
        if re.fullmatch(r"\d+(?:\.\d+)?(?:c|g|gb|m|mb|t|tb|u|r|y|yr|mo)", low):
            continue
        terms.add(raw)

    # 2. 2-4 字中文候选短语
    for m in _UNMATCHED_CN_SEG_RE.finditer(title):
        seg = m.group(0)
        parts = [p for p in _UNMATCHED_CN_SPLIT_RE.split(seg) if p]
        for p in parts:
            if 2 <= len(p) <= 4 and p not in _CN_STOPWORDS:
                terms.add(p)

    return terms


def get_parser_quality_report(
    days: int = 30,
    is_demo: int = 0,
    issue: str = "all",
    limit: int = 30,
    db_path: Path | None = None,
    conn: Connection | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """
    纯只读聚合解析质量看板：
    - 漏斗统计（total_posts / trade_posts / vps_posts / non_vps_posts / unknown_asset_posts / closed_posts）
    - 质量指标（concrete_sku / general / unknown_sku / missing_price / low_confidence 计数与占比）
    - 解析来源对比（rules vs llm 计数、占比与平均置信度）
    - 高频未收录候选词 Top 20（top_unmatched_terms）
    - 待审样本按问题分页，疑似重复只用于人工核对，不执行自动删除。
    """
    eff_days = max(0, min(int(days), 3650))
    eff_limit = max(1, min(int(limit), 100))
    eff_issue = (issue or "all").strip().lower()
    if eff_issue not in {"all", "unknown", "general", "low_confidence", "missing_price", "duplicate", "price_alert"}:
        eff_issue = "all"

    stmt = (
        select(
            raw_posts.c.post_id,
            raw_posts.c.title,
            raw_posts.c.link,
            raw_posts.c.creator,
            raw_posts.c.pub_date,
            trade_records.c.post_id.label("tr_post_id"),
            trade_records.c.vendor,
            trade_records.c.sku_key,
            trade_records.c.direction,
            trade_records.c.trade_status,
            trade_records.c.asset_type,
            trade_records.c.price_mode,
            trade_records.c.net_premium_cny,
            trade_records.c.ask_price_cny,
            trade_records.c.confidence,
            trade_records.c.parse_source,
        )
        .select_from(raw_posts.outerjoin(trade_records, trade_records.c.post_id == raw_posts.c.post_id))
        .where(raw_posts.c.is_demo == int(is_demo))
    )

    if conn is None:
        with get_engine(db_path=db_path).connect() as rconn:
            return get_parser_quality_report(days, is_demo, issue, limit, conn=rconn, offset=offset)
    all_rows = conn.execute(stmt).mappings().all()
    sku_catalog = get_sku_catalog_from_conn(conn)
    outcomes = sync_outcomes(conn) if not is_demo else []
    last_sync = None if is_demo else conn.execute(select(sync_meta.c.last_sync_at).where(sync_meta.c.id == 1)).scalar()
    price_ids = set(conn.execute(select(alerts.c.post_id).where(
        alerts.c.is_demo == int(is_demo), alerts.c.alert_type.in_(["price_spike", "bargain_drop"])
    )).scalars())

    parsed_pairs = [(r, _try_parse_utc_datetime(r["pub_date"])) for r in all_rows]
    ref_dt = max((dt for _, dt in parsed_pairs if dt is not None), default=None)
    if eff_days > 0:
        if ref_dt is not None:
            window_pairs = [(r, dt) for r, dt in parsed_pairs if _is_within_window(dt, ref_dt, eff_days)]
        else:
            # 有限时间窗下域内无任何有效 UTC 日期锚点，严格返回空集（与定向重解析口径一致）
            window_pairs = []
    else:
        window_pairs = parsed_pairs

    total_posts = len(window_pairs)
    trade_posts = 0
    vps_posts = 0
    non_vps_posts = 0
    unknown_asset_posts = 0
    closed_posts = 0

    concrete_sku_count = 0
    general_count = 0
    unknown_sku_count = 0
    missing_price_count = 0
    low_confidence_count = 0

    source_stats: dict[str, dict[str, Any]] = {
        "rules": {"count": 0, "conf_sum": 0.0},
        "llm": {"count": 0, "conf_sum": 0.0},
    }

    term_counts: Counter[str] = Counter()
    term_canonical: dict[str, str] = {}
    term_samples: dict[str, list[str]] = defaultdict(list)

    # 同作者同标题的多帖只是线索，避免跨作者、空标题或跨数据域误报。
    def signature(row):
        return (str(row["creator"] or "").strip(), " ".join((row["title"] or "").casefold().split()))

    signatures = Counter(signature(row) for row, _ in window_pairs
                         if row["tr_post_id"] and row["asset_type"] != "non_vps" and all(signature(row)))
    duplicate_count = price_count = complete_count = 0
    candidate_samples: list[tuple[datetime | None, dict[str, Any]]] = []

    for r, dt in window_pairs:
        if r["tr_post_id"] is None:
            continue
        trade_posts += 1
        asset_type = str(r["asset_type"] or "unknown")
        tr_status = str(r["trade_status"] or "active")
        if tr_status == "closed":
            closed_posts += 1

        if asset_type == "non_vps":
            non_vps_posts += 1
            continue
        if asset_type == "vps":
            vps_posts += 1
        else:
            unknown_asset_posts += 1

        sku_key = str(r["sku_key"] or "unknown")
        conf = float(r["confidence"] or 0.0)
        missing_price = r["net_premium_cny"] is None and r["ask_price_cny"] is None
        is_low_conf = conf < 0.78
        sku_bucket = classify_trade_sku(sku_key, r["vendor"], sku_catalog=sku_catalog)
        is_concrete = sku_bucket == "concrete"
        is_general = sku_bucket == "general"
        is_unknown_sku = sku_bucket == "unknown"

        if is_concrete:
            concrete_sku_count += 1
        elif is_general:
            general_count += 1
        else:
            unknown_sku_count += 1

        if missing_price:
            missing_price_count += 1
        if is_low_conf:
            low_confidence_count += 1

        src = "llm" if str(r["parse_source"] or "rules").lower() == "llm" else "rules"
        source_stats[src]["count"] += 1
        source_stats[src]["conf_sum"] += conf

        title_str = str(r["title"] or "")
        if is_unknown_sku or is_general:
            extracted = _extract_unmatched_terms_from_title(title_str)
            seen_norm: set[str] = set()
            for tok in extracted:
                norm_key = tok.lower()
                if norm_key in seen_norm:
                    continue
                seen_norm.add(norm_key)
                term_counts[norm_key] += 1
                if norm_key not in term_canonical:
                    term_canonical[norm_key] = tok
                if len(term_samples[norm_key]) < 2 and title_str:
                    term_samples[norm_key].append(title_str[:80])

        # 可用报价要求方向、具体机型和价格齐全，不把非交易帖视为解析失败。
        if is_concrete and not missing_price and r["direction"] in {"sell", "buy"}:
            complete_count += 1
        duplicate = signatures[signature(r)] > 1
        flagged = r["post_id"] in price_ids
        duplicate_count += int(duplicate)
        price_count += int(flagged)
        issues = [name for name, hit in (
            ("unknown", is_unknown_sku), ("general", is_general),
            ("low_confidence", is_low_conf), ("missing_price", missing_price),
            ("duplicate", duplicate), ("price_alert", flagged),
        ) if hit]
        if issues and (eff_issue == "all" or eff_issue in issues):
            candidate_samples.append(
                (
                    dt,
                    {
                        "post_id": str(r["post_id"]),
                        "title": title_str,
                        "issues": issues,
                        "is_demo": bool(is_demo),
                        "link": str(r["link"] or ""),
                        "creator": str(r["creator"] or "unknown"),
                        "pub_date": str(r["pub_date"] or ""),
                        "vendor": str(r["vendor"] or "Unknown"),
                        "sku_key": sku_key,
                        "direction": str(r["direction"] or "unknown"),
                        "trade_status": tr_status,
                        "price_mode": str(r["price_mode"] or "unknown"),
                        "net_premium_cny": r["net_premium_cny"],
                        "ask_price_cny": r["ask_price_cny"],
                        "confidence": round(conf, 2),
                        "parse_source": src,
                    },
                )
            )

    target_total = vps_posts + unknown_asset_posts

    def _rate(cnt: int) -> float:
        return round(cnt / target_total, 4) if target_total > 0 else 0.0

    by_source = {}
    for src_name in ("rules", "llm"):
        scnt = int(source_stats[src_name]["count"])
        csum = float(source_stats[src_name]["conf_sum"])
        by_source[src_name] = {
            "count": scnt,
            "rate": _rate(scnt),
            "avg_confidence": round(csum / scnt, 3) if scnt > 0 else 0.0,
        }

    top_unmatched_terms = [
        {
            "term": term_canonical[norm_k],
            "count": int(cnt),
            "sample_titles": term_samples[norm_k],
        }
        for norm_k, cnt in sorted(term_counts.items(), key=lambda kv: (-kv[1], term_canonical[kv[0]]))[:20]
    ]

    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    candidate_samples.sort(
        key=lambda pair: (pair[0] or epoch_min, _post_id_sort_key(pair[1]["post_id"])),
        reverse=True,
    )
    start = max(0, offset)
    samples = [pair[1] for pair in candidate_samples[start:start + eff_limit]]
    # 长正文和人工校准字段仅按当前页批量读取，避免全量扫描时加载所有原帖正文。
    if samples:
        details = conn.execute(select(
            raw_posts.c.post_id, raw_posts.c.description,
            trade_records.c.sku_label,
            trade_records.c.manual_override,
            trade_records.c.manual_fields_json,
            trade_records.c.manual_note,
            trade_records.c.manual_edited_by,
            trade_records.c.manual_edited_at,
            trade_records.c.residual_value_cny,
            trade_records.c.renew_price,
            trade_records.c.renew_currency,
            trade_records.c.billing_cycle,
            trade_records.c.expire_date,
            trade_records.c.transfer_type,
        ).select_from(raw_posts.join(trade_records, trade_records.c.post_id == raw_posts.c.post_id))
            .where(raw_posts.c.post_id.in_([item["post_id"] for item in samples]),
                   raw_posts.c.is_demo == int(is_demo))).mappings()
        by_id = {row["post_id"]: dict(row) for row in details}
        for sample in samples:
            detail = by_id[sample["post_id"]]
            sample.update(
                description_snippet=strip_html(detail.pop("description") or "")[:180],
                manual_fields=_parse_manual_fields_json(detail.pop("manual_fields_json")),
                manual_override=bool(detail.pop("manual_override")),
                **detail,
            )

    return {
        "days": eff_days,
        "is_demo": int(is_demo),
        "issue": eff_issue,
        "sample_total": len(candidate_samples),
        "health": {
            "attempts": len(outcomes), "successes": sum(outcomes), "last_sync": last_sync,
            "latest_post": ref_dt.isoformat() if ref_dt else None,
            "duplicates": duplicate_count, "price_alerts": price_count, "complete": complete_count,
        },
        "target_posts": target_total,
        "funnel": {
            "total_posts": total_posts,
            "trade_posts": trade_posts,
            "vps_posts": vps_posts,
            "non_vps_posts": non_vps_posts,
            "unknown_asset_posts": unknown_asset_posts,
            "closed_posts": closed_posts,
        },
        "quality": {
            "concrete_sku_count": concrete_sku_count,
            "concrete_sku_rate": _rate(concrete_sku_count),
            "general_count": general_count,
            "general_rate": _rate(general_count),
            "unknown_sku_count": unknown_sku_count,
            "unknown_sku_rate": _rate(unknown_sku_count),
            "missing_price_count": missing_price_count,
            "missing_price_rate": _rate(missing_price_count),
            "low_confidence_count": low_confidence_count,
            "low_confidence_rate": _rate(low_confidence_count),
        },
        "by_source": by_source,
        "top_unmatched_terms": top_unmatched_terms,
        "samples": samples,
    }

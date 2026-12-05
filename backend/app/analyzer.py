from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from statistics import median
from typing import Any

from sqlalchemy import and_, case, delete, desc, func, select, update
from sqlalchemy.engine import Connection

from app.admin_store import get_catalog_from_conn, get_sku_catalog_from_conn
from app.config import get_display_timezone, get_display_timezone_name
from app.db import (
    alerts,
    analytics_lock_id,
    db_write_lock,
    dialect_insert,
    flip_pairs,
    mode_condition,
    raw_posts,
    sync_meta,
    trade_records,
    trader_scores,
    watchlist,
)
from app.parser import is_registered_concrete_sku, load_vendor_catalog, parse_iso_datetime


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


def _get_domain_reference_time(conn: Connection, is_demo: int) -> datetime:
    max_pub = conn.execute(
        select(func.max(raw_posts.c.pub_date)).where(raw_posts.c.is_demo == is_demo)
    ).scalar_one_or_none()
    if max_pub:
        return parse_iso_datetime(str(max_pub))
    return datetime.now(timezone.utc)


def _compute_sku_sell_medians_from_rows(
    rows: list[Any],
    sku_catalog: dict[str, dict[str, str]] | None = None,
) -> dict[str, tuple[float, int]]:
    buckets: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        if r["direction"] != "sell":
            continue
        sku_key = r["sku_key"]
        if not _is_concrete_sku(sku_key, r.get("vendor"), sku_catalog=sku_catalog):
            continue
        prem = r["net_premium_cny"]
        if prem is None:
            continue
        buckets[sku_key].append(float(prem))
    return {k: (round(float(median(vals)), 2), len(vals)) for k, vals in buckets.items() if vals}


def _compute_sku_sell_medians(conn: Connection, cond: Any) -> dict[str, tuple[float, int]]:
    sku_catalog = get_sku_catalog_from_conn(conn)
    rows = conn.execute(
        select(
            trade_records.c.vendor,
            trade_records.c.sku_key,
            trade_records.c.direction,
            trade_records.c.net_premium_cny,
        ).where(
            and_(
                cond,
                trade_records.c.asset_type == "vps",
                trade_records.c.direction == "sell",
                _concrete_sku_sql_cond(),
                trade_records.c.net_premium_cny.is_not(None),
            )
        )
    ).mappings().all()
    return _compute_sku_sell_medians_from_rows(rows, sku_catalog=sku_catalog)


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

    latest_dt = max(parse_iso_datetime(r["pub_date"]) for r in trade_rows)
    cutoff_30d = latest_dt - timedelta(days=30)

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

        recent_30d_buys = 0
        recent_30d_sells = 0
        vendor_counter: dict[str, int] = defaultdict(int)
        premium_diffs: list[float] = []

        for tr in user_trades_sorted:
            dt = parse_iso_datetime(tr["pub_date"])
            if dt >= cutoff_30d:
                if tr["direction"] == "buy":
                    recent_30d_buys += 1
                elif tr["direction"] == "sell":
                    recent_30d_sells += 1
            if tr["vendor"] and tr["vendor"] != "Unknown":
                vendor_counter[tr["vendor"]] += 1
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


def recompute_analytics(conn: Connection, is_demo: int) -> dict[str, int]:
    """
    针对单个隔离域（is_demo=0 真实 或 is_demo=1 演示）在互斥锁保护下重算：
    1. flip_pairs（同用户同具体 SKU 先收后出闭环，排除 unknown 与 *:general）
    2. trader_scores（物化评分表，供公开接口直接读取）
    3. alerts（单批 UPSERT 幂等生成四类预警，保留已有 is_read）
    """
    with db_write_lock(conn, analytics_lock_id(is_demo)):
        # 复用当前持锁连接一次性加载目录具体 SKU 映射表到内存，循环内仅做 O(1) 查找
        sku_catalog = get_sku_catalog_from_conn(conn)

        # 一次性读取当前域内全部 VPS 交易记录及标题，后续复用避免多次扫表
        all_vps_rows = conn.execute(
            select(
                trade_records.c.post_id,
                trade_records.c.creator,
                trade_records.c.direction,
                trade_records.c.vendor,
                trade_records.c.sku_key,
                trade_records.c.sku_label,
                trade_records.c.ask_price_cny,
                trade_records.c.net_premium_cny,
                trade_records.c.pub_date,
                raw_posts.c.title,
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

        # 一次性计算具体 SKU 挂单净溢价中位数（排除 unknown 与 *:general）
        sku_medians = _compute_sku_sell_medians_from_rows(all_vps_rows, sku_catalog=sku_catalog)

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
                b_dt = parse_iso_datetime(b["pub_date"])
                for s in sells:
                    if s["post_id"] in used_sells:
                        continue
                    s_dt = parse_iso_datetime(s["pub_date"])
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
        ref_dt = _get_domain_reference_time(conn, is_demo)
        cutoff_30d_dt = ref_dt - timedelta(days=30)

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

        # 3.2 high_freq_trader 预警（复用内存 all_vps_rows）
        sell_30d_counts: dict[str, int] = defaultdict(int)
        sell_30d_latest: dict[str, str] = {}
        for r in all_vps_rows:
            if r["direction"] != "sell":
                continue
            if parse_iso_datetime(r["pub_date"]) < cutoff_30d_dt:
                continue
            creator = r["creator"]
            sell_30d_counts[creator] += 1
            prev_pub = sell_30d_latest.get(creator)
            if prev_pub is None or str(r["pub_date"]) > prev_pub:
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
                    "summary": f"该账号近 30 天发布 {cnt} 条 VPS 卖出帖，具备高频出货特征",
                    "detail_json": json.dumps({"sell_count_30d": cnt}, ensure_ascii=False),
                    "created_at": sell_30d_latest[creator],
                    "is_demo": is_demo,
                }
            )

        # 3.3 price_spike 与 bargain_drop 预警（复用内存 all_vps_rows 与 sku_medians，仅限目录具体 SKU）
        for r in all_vps_rows:
            if r["direction"] != "sell":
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
                                "net_premium_cny": prem,
                                "median_premium_cny": med_val,
                                "diff_cny": diff,
                                "sku_label": r["sku_label"],
                            },
                            ensure_ascii=False,
                        ),
                        "created_at": r["pub_date"],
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
                                "net_premium_cny": prem,
                                "median_premium_cny": med_val,
                                "discount_cny": discount,
                                "sku_label": r["sku_label"],
                            },
                            ensure_ascii=False,
                        ),
                        "created_at": r["pub_date"],
                        "is_demo": is_demo,
                    }
                )

        active_keys = {a["alert_key"] for a in alert_candidates}
        existing_keys = [
            r["alert_key"]
            for r in conn.execute(select(alerts.c.alert_key).where(alerts.c.is_demo == is_demo)).mappings().all()
        ]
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


def list_skus(
    conn: Connection,
    mode: str = "all",
    vendor: str | None = None,
    public_mode: bool = False,
) -> list[dict[str, Any]]:
    conditions = [
        mode_condition(mode, trade_records.c.is_demo),
        trade_records.c.asset_type == "vps",
        trade_records.c.sku_key != "unknown",
    ]
    if vendor and vendor != "ALL":
        conditions.append(trade_records.c.vendor == vendor)

    # 1. SQL 层按 sku_key 聚合计数与最新时间
    summary_rows = conn.execute(
        select(
            trade_records.c.sku_key,
            func.count().label("total_count"),
            func.sum(case((trade_records.c.direction == "sell", 1), else_=0)).label("ask_count"),
            func.sum(case((trade_records.c.direction == "buy", 1), else_=0)).label("bid_count"),
            func.max(trade_records.c.pub_date).label("latest_pub_date"),
        )
        .where(and_(*conditions))
        .group_by(trade_records.c.sku_key)
    ).mappings().all()

    if not summary_rows:
        return []

    # 2. 按 (pub_date DESC, post_id DESC) 读取必要字段，取每个 sku_key 最新行的展示元数据与价格分布
    detail_rows = conn.execute(
        select(
            trade_records.c.sku_key,
            trade_records.c.vendor,
            trade_records.c.sku_label,
            trade_records.c.region,
            trade_records.c.direction,
            trade_records.c.net_premium_cny,
            trade_records.c.ask_price_cny,
        )
        .where(and_(*conditions))
        .order_by(desc(trade_records.c.pub_date), desc(trade_records.c.post_id))
    ).mappings().all()

    latest_meta: dict[str, tuple[str, str, str]] = {}
    sell_prems_map: dict[str, list[float]] = defaultdict(list)
    buy_prems_map: dict[str, list[float]] = defaultdict(list)
    sell_prices_map: dict[str, list[float]] = defaultdict(list)
    for r in detail_rows:
        sk = r["sku_key"]
        if sk not in latest_meta:
            latest_meta[sk] = (r["vendor"], r["sku_label"], r["region"] or "")
        if r["direction"] == "sell":
            if r["net_premium_cny"] is not None:
                sell_prems_map[sk].append(float(r["net_premium_cny"]))
            if r["ask_price_cny"] is not None:
                sell_prices_map[sk].append(float(r["ask_price_cny"]))
        elif r["direction"] == "buy":
            if r["net_premium_cny"] is not None:
                buy_prems_map[sk].append(float(r["net_premium_cny"]))

    watched_skus: set[str] = set() if public_mode else _get_watchlist_sets(conn)[1]
    priority_map = _vendor_priority_map(conn=conn)

    items: list[dict[str, Any]] = []
    for sr in summary_rows:
        sku_key = sr["sku_key"]
        vname, slabel, sregion = latest_meta.get(sku_key, ("Unknown", sku_key, ""))
        sell_prems = sell_prems_map.get(sku_key, [])
        buy_prems = buy_prems_map.get(sku_key, [])
        sell_prices = sell_prices_map.get(sku_key, [])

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
                "latest_premium_cny": sell_prems[0] if sell_prems else (buy_prems[0] if buy_prems else None),
                "median_ask_premium_cny": round(float(median(sell_prems)), 2) if sell_prems else None,
                "median_bid_premium_cny": round(float(median(buy_prems)), 2) if buy_prems else None,
                "median_ask_price_cny": round(float(median(sell_prices)), 2) if sell_prices else None,
                "latest_pub_date": sr["latest_pub_date"],
                "is_watched": sku_key in watched_skus,
            }
        )

    items.sort(key=lambda x: (x["vendor_priority"], -x["total_count"], x["sku_label"]))
    return items


def _midday_iso_for_day(day_str: str, tz: tzinfo) -> str:
    year, month, day = (int(part) for part in day_str.split("-"))
    return datetime(year, month, day, 12, 0, 0, tzinfo=tz).isoformat()


def get_sku_trend(
    conn: Connection,
    sku_key: str,
    mode: str = "all",
    metric: str = "net_premium",
    days: int = 90,
    limit: int = 500,
    public_mode: bool = False,
) -> dict[str, Any]:
    display_tz = get_display_timezone()
    tz_name = get_display_timezone_name(display_tz)
    base_conds = [
        mode_condition(mode, trade_records.c.is_demo),
        trade_records.c.asset_type == "vps",
        trade_records.c.sku_key == sku_key,
    ]
    watched_skus: set[str] = set() if public_mode else _get_watchlist_sets(conn)[1]

    # 先快速检查该 SKU 最新一条记录时间，无记录直接短路返回，避免无效 JOIN
    max_pub = conn.execute(
        select(func.max(trade_records.c.pub_date)).where(and_(*base_conds))
    ).scalar_one_or_none()

    if not max_pub:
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
                "delta_cny": None,
                "is_watched": sku_key in watched_skus,
            },
            "metric": metric,
            "timezone": tz_name,
            "ask_points": [],
            "bid_points": [],
            "ask_daily_median": [],
            "bid_daily_median": [],
            "records": [],
        }

    query_conds = list(base_conds)
    if days > 0:
        cutoff_iso = (parse_iso_datetime(str(max_pub)) - timedelta(days=days)).isoformat()
        query_conds.append(trade_records.c.pub_date >= cutoff_iso)

    effective_limit = max(1, min(int(limit), 2000))
    rows_desc = conn.execute(
        select(
            trade_records,
            raw_posts.c.title,
            raw_posts.c.link,
        )
        .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
        .where(and_(*query_conds))
        .order_by(desc(trade_records.c.pub_date))
        .limit(effective_limit)
    ).mappings().all()

    rows = list(reversed(rows_desc))
    if not rows:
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
                "delta_cny": None,
                "is_watched": sku_key in watched_skus,
            },
            "metric": metric,
            "timezone": tz_name,
            "ask_points": [],
            "bid_points": [],
            "ask_daily_median": [],
            "bid_daily_median": [],
            "records": [],
        }

    value_col = "ask_price_cny" if metric == "ask_price" else "net_premium_cny"
    ask_points: list[dict[str, Any]] = []
    bid_points: list[dict[str, Any]] = []
    ask_by_day: dict[str, list[float]] = defaultdict(list)
    bid_by_day: dict[str, list[float]] = defaultdict(list)
    records: list[dict[str, Any]] = []

    for r in rows:
        val = r[value_col]
        dt_local = parse_iso_datetime(str(r["pub_date"])).astimezone(display_tz)
        day = dt_local.strftime("%Y-%m-%d")
        records.append(
            {
                "post_id": r["post_id"],
                "title": r["title"],
                "link": r["link"],
                "creator": r["creator"],
                "direction": r["direction"],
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
        )

        if val is None:
            continue
        point = {
            "date": day,
            "timestamp": r["pub_date"],
            "value": round(float(val), 2),
            "post_id": r["post_id"],
            "title": r["title"],
            "creator": r["creator"],
            "link": r["link"],
            "price_mode": r["price_mode"],
            "ask_price_cny": r["ask_price_cny"],
            "net_premium_cny": r["net_premium_cny"],
            "expire_date": r["expire_date"],
            "transfer_type": r["transfer_type"],
            "is_demo": bool(r["is_demo"]),
        }
        if r["direction"] == "sell":
            ask_points.append(point)
            ask_by_day[day].append(float(val))
        elif r["direction"] == "buy":
            bid_points.append(point)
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

    ask_vals = [p["value"] for p in ask_points]
    bid_vals = [p["value"] for p in bid_points]
    delta_cny = round(ask_daily[-1]["median"] - ask_daily[0]["median"], 2) if len(ask_daily) >= 2 else None

    last = rows[-1]
    records.reverse()

    return {
        "sku": {
            "sku_key": sku_key,
            "sku_label": last["sku_label"],
            "vendor": last["vendor"],
            "region": last["region"] or "",
            "total_count": len(rows),
            "ask_median": round(float(median(ask_vals)), 2) if ask_vals else None,
            "bid_median": round(float(median(bid_vals)), 2) if bid_vals else None,
            "latest_ask": ask_vals[-1] if ask_vals else None,
            "delta_cny": delta_cny,
            "is_watched": sku_key in watched_skus,
        },
        "metric": metric,
        "timezone": tz_name,
        "ask_points": ask_points,
        "bid_points": bid_points,
        "ask_daily_median": ask_daily,
        "bid_daily_median": bid_daily,
        "records": records,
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
            trade_records.c.asset_type,
            trade_records.c.vendor,
            trade_records.c.sku_key,
            trade_records.c.sku_label,
            trade_records.c.price_mode,
            trade_records.c.ask_price_cny,
            trade_records.c.net_premium_cny,
            trade_records.c.expire_date,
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
                "link": r["link"],
                "pub_date": r["pub_date"],
                "is_demo": bool(r["is_demo"]),
                "direction": r["direction"],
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


def get_overview(conn: Connection, mode: str = "all", public_mode: bool = False) -> dict[str, Any]:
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
    alert_keys = [
        str(r[0])
        for r in conn.execute(
            select(alerts.c.alert_key)
            .where(mode_condition(mode, alerts.c.is_demo))
            .order_by(desc(alerts.c.created_at), desc(alerts.c.id))
        ).all()
        if r[0]
    ]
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

    featured_vendors = ["DMIT", "BandwagonHost", "VMISS"]
    display_map = _vendor_display_map(conn=conn)

    # 合并三大重点商家为单次 IN 查询，避免 3 次重复扫表
    featured_rows = conn.execute(
        select(
            trade_records.c.vendor,
            trade_records.c.sku_key,
            trade_records.c.sku_label,
            trade_records.c.direction,
            trade_records.c.net_premium_cny,
        )
        .where(
            and_(
                mode_condition(mode, trade_records.c.is_demo),
                trade_records.c.asset_type == "vps",
                trade_records.c.vendor.in_(featured_vendors),
            )
        )
    ).mappings().all()

    rows_by_vendor: dict[str, list[Any]] = defaultdict(list)
    for r in featured_rows:
        rows_by_vendor[r["vendor"]].append(r)

    vendor_cards: list[dict[str, Any]] = []
    for vname in featured_vendors:
        v_rows = rows_by_vendor.get(vname, [])
        sell_prems: list[float] = []
        ask_count = 0
        bid_count = 0
        sku_counts: dict[str, tuple[str, int]] = {}

        for r in v_rows:
            if r["direction"] == "sell":
                ask_count += 1
                if r["net_premium_cny"] is not None:
                    sell_prems.append(float(r["net_premium_cny"]))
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

        vendor_cards.append(
            {
                "vendor": vname,
                "display_name": display_map.get(vname, vname),
                "trade_count": len(v_rows),
                "ask_count": ask_count,
                "bid_count": bid_count,
                "median_premium_cny": round(float(median(sell_prems)), 2) if sell_prems else None,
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
) -> dict[str, Any]:
    conditions = [mode_condition(mode, alerts.c.is_demo)]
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
        order_clauses = (alerts.c.is_read.asc(), sev_rank.asc(), desc(alerts.c.created_at))

    rows = conn.execute(
        select(alerts)
        .where(and_(*conditions))
        .order_by(*order_clauses)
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
    return {"items": items, "unread_count": unread_total}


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

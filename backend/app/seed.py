from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete

from app.admin_store import bump_trade_records_revision_in_conn
from app.cache import api_cache
from app.collector import upsert_posts_and_analyze
from app.db import (
    alerts,
    analytics_lock_id,
    flip_pairs,
    get_write_conn,
    raw_posts,
    trade_records,
    trader_scores,
)


def build_demo_posts(anchor: datetime | None = None) -> list[dict[str, Any]]:
    """
    生成贴合 NodeSeek 真实行情的演示数据集（全部标为 is_demo=1）。
    重点覆盖 DMIT、BandwagonHost、VMISS 多日行情波动，以及 3 个典型炒鸡闭环账号与正常自用玩家对比。
    """
    now = (anchor or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)

    def ts(days_ago: float, hour_offset: int = 0) -> str:
        dt = now - timedelta(days=days_ago) + timedelta(hours=hour_offset)
        return dt.isoformat()

    def exp(days_ahead: int) -> str:
        return (now + timedelta(days=days_ahead)).strftime("%Y-%m-%d")

    raw_specs: list[tuple[str, str, str, str, str, str]] = [
        # (post_id, creator, category, pub_date, title, description)
        # ==================== 炒鸡闭环账号 1: FlipMaster_LA ====================
        (
            "demo-90001",
            "FlipMaster_LA",
            "trade",
            ts(13, 2),
            "【收】DMIT LAX.EB.WEE 39.9刀年付 溢价75收 带原油",
            "诚心收一台大妈 LAX.EB.WEE，预算溢价75元收，要求带原油。",
        ),
        (
            "demo-90002",
            "FlipMaster_LA",
            "trade",
            ts(9, 4),
            "【出】DMIT LAX.EB.WEE 年付39.9刀 剩余价值+175出 带原油",
            f"大妈美西 EB WEE，到期 {exp(260)}，续费39.9USD/年，剩余价值+175元出，带原油。",
        ),
        (
            "demo-90003",
            "FlipMaster_LA",
            "trade",
            ts(7, 1),
            "【收】搬瓦工 BiggerBox Pro 溢价95收 带原油",
            "收一台瓦工 BiggerBox Pro 39刀年付，溢价95元收，有意的私信。",
        ),
        (
            "demo-90004",
            "FlipMaster_LA",
            "trade",
            ts(3, 5),
            "【出】搬瓦工 BiggerBox Pro 年付39刀 剩余价值+235出 原油",
            f"瓦工 BiggerBox Pro，到期 {exp(300)}，剩余价值+235元出，传家宝自刀勿扰。",
        ),
        (
            "demo-90005",
            "FlipMaster_LA",
            "trade",
            ts(5, 3),
            "【出】DMIT LAX.Pro.MALIBU 49.9刀年付 溢价280出 原油",
            f"大妈马里布 LAX.Pro.MALIBU，到期 {exp(240)}，溢价280元出，带原油不刀。",
        ),
        (
            "demo-90006",
            "FlipMaster_LA",
            "trade",
            ts(2, 1),
            "【出】DMIT LAX.EB.CORONA 49.9刀 溢价240出 改邮",
            f"大妈科罗娜 LAX.EB.CORONA，到期 {exp(210)}，溢价240元出。",
        ),
        (
            "demo-90007",
            "FlipMaster_LA",
            "trade",
            ts(1, 2),
            "【出】VMISS LA.CN2.GIA 溢价145出 改邮",
            "VMISS 美西 CN2 GIA 绝版年付，溢价145元出，线路稳。",
        ),
        # ==================== 炒鸡闭环账号 2: BoxFlipper99 ====================
        (
            "demo-90011",
            "BoxFlipper99",
            "trade",
            ts(12, 1),
            "【收】BandwagonHost BiggerBox Pro 溢价100收",
            "收台搬瓦工 BiggerBox Pro，溢价100元秒收，原油优先。",
        ),
        (
            "demo-90012",
            "BoxFlipper99",
            "trade",
            ts(6, 6),
            "【出】BandwagonHost BiggerBox Pro 溢价195出 带原油",
            f"搬瓦工 BiggerBox Pro 年付39刀，到期 {exp(310)}，溢价195元出。",
        ),
        (
            "demo-90013",
            "BoxFlipper99",
            "trade",
            ts(8, 2),
            "【收】搬瓦工 MegaBox Pro 溢价110收",
            "蹲一台瓦工 MegaBox Pro，溢价110元收，带原油。",
        ),
        (
            "demo-90014",
            "BoxFlipper99",
            "trade",
            ts(2, 4),
            "【出】搬瓦工 MegaBox Pro 年付49刀 剩余价值+230出 原油",
            f"瓦工超大盒子 MegaBox Pro，到期 {exp(290)}，剩余价值+230元出。",
        ),
        (
            "demo-90015",
            "BoxFlipper99",
            "trade",
            ts(1, 5),
            "【出】搬瓦工 The Plan v2 年付92.8刀 溢价260出 原油",
            f"搬瓦工限量 The Plan，到期 {exp(220)}，溢价260元出。",
        ),
        (
            "demo-90016",
            "BoxFlipper99",
            "daily",
            ts(10, 0),
            "今年黑五搬瓦工还会补货 BiggerBox 吗",
            "感觉今年限量款很难抢了，大家怎么看？",
        ),
        # ==================== 炒鸡闭环账号 3: VmissArbitrage ====================
        (
            "demo-90021",
            "VmissArbitrage",
            "trade",
            ts(10, 2),
            "【收】VMISS LA.9929 溢价25收",
            "诚收一台 VMISS 美西 9929 年付款，溢价25元收。",
        ),
        (
            "demo-90022",
            "VmissArbitrage",
            "trade",
            ts(6, 2),
            "【出】VMISS LA.9929 剩余价值+95出 改邮",
            f"VMISS LA.9929 年付30CAD，到期 {exp(250)}，剩余价值+95元出。",
        ),
        (
            "demo-90023",
            "VmissArbitrage",
            "trade",
            ts(5, 1),
            "【收】大妈 LAX.Pro.MALIBU 溢价130收 原油",
            "求购一台 DMIT LAX.Pro.MALIBU，溢价130元收。",
        ),
        (
            "demo-90024",
            "VmissArbitrage",
            "trade",
            ts(1, 4),
            "【出】大妈 LAX.Pro.MALIBU 溢价215出 带原油",
            f"DMIT 马里布，到期 {exp(270)}，溢价215元出，带原油。",
        ),
        (
            "demo-90025",
            "VmissArbitrage",
            "tech",
            ts(8, 3),
            "实测 VMISS LA.9929 晚高峰三网回程路由",
            "简单跑了个 NextTrace 供参考。",
        ),
        # ==================== DMIT 行情多天样本 ====================
        (
            "demo-90031",
            "HostBuyer01",
            "trade",
            ts(14, 1),
            "【出】DMIT LAX.EB.WEE 年付39.9刀 剩余价值+95出 原油",
            f"到期 {exp(250)}，剩余价值+95元出，带原油。",
        ),
        (
            "demo-90032",
            "MjjOldDriver",
            "trade",
            ts(12, 3),
            "【收】DMIT LAX.EB.WEE 溢价85收",
            "自用求购一台大妈 EB WEE，溢价85收。",
        ),
        (
            "demo-90033",
            "CloudWalker",
            "trade",
            ts(11, 2),
            "【出】DMIT LAX.EB.WEE 年付39.9刀 到期" + exp(182) + " 明盘265元 原油",
            f"大妈 LAX.EB.WEE 39.9刀年付，到期 {exp(182)}，一口价265元出带原油。",
        ),
        (
            "demo-90034",
            "NetRunner88",
            "trade",
            ts(8, 4),
            "【出】大妈 LAX.EB.WEE 溢价130出 改邮",
            f"DMIT EB WEE，到期 {exp(280)}，溢价130元出。",
        ),
        (
            "demo-90035",
            "HostBuyer01",
            "trade",
            ts(6, 1),
            "【收】DMIT LAX.EB.WEE 溢价110收",
            "求一台 LAX.EB.WEE，溢价110元收。",
        ),
        (
            "demo-90036",
            "ServerLover",
            "trade",
            ts(4, 3),
            "【出】DMIT LAX.EB.WEE 剩余价值+145出 原油",
            f"到期 {exp(295)}，剩余价值+145元出。",
        ),
        (
            "demo-90037",
            "TechNomad",
            "trade",
            ts(2, 2),
            "【出】DMIT LAX.EB.WEE 吃灰出 溢价55出 带原油",
            f"自用吃灰回血，大妈 LAX.EB.WEE 到期 {exp(240)}，溢价55元秒出。",
        ),
        (
            "demo-90038",
            "CleanUser88",
            "trade",
            ts(1, 1),
            "【收】DMIT LAX.EB.WEE 溢价105收",
            "长期自用求一台大妈 EB WEE，溢价105元收。",
        ),
        (
            "demo-90039",
            "NetRunner88",
            "trade",
            ts(0.4, 0),
            "【出】DMIT LAX.EB.WEE 剩余价值+155出 原油",
            f"大妈 EB WEE 到期 {exp(320)}，剩余价值+155元出。",
        ),
        # DMIT LAX.Pro.MALIBU 补充行情
        (
            "demo-90041",
            "MjjOldDriver",
            "trade",
            ts(11, 5),
            "【出】DMIT LAX.Pro.MALIBU 溢价150出 原油",
            f"大妈马里布 49.9刀年付，到期 {exp(260)}，溢价150元出。",
        ),
        (
            "demo-90042",
            "CleanUser88",
            "trade",
            ts(7, 3),
            "【收】DMIT LAX.Pro.MALIBU 溢价140收",
            "求一台大妈 LAX.Pro.MALIBU，溢价140元。",
        ),
        (
            "demo-90043",
            "CloudWalker",
            "trade",
            ts(4, 1),
            "【出】DMIT LAX.Pro.MALIBU 剩余价值+165出 原油",
            f"到期 {exp(230)}，剩余价值+165元出。",
        ),
        (
            "demo-90044",
            "ServerLover",
            "trade",
            ts(0.6, 0),
            "【出】DMIT LAX.Pro.MALIBU 溢价175出 带原油",
            f"大妈马里布，到期 {exp(280)}，溢价175元出。",
        ),
        # DMIT LAX.EB.CORONA 补充行情
        (
            "demo-90045",
            "MjjOldDriver",
            "trade",
            ts(9, 1),
            "【出】DMIT LAX.EB.CORONA 溢价125出 原油",
            f"科罗娜 49.9刀年付，到期 {exp(210)}，溢价125元出。",
        ),
        (
            "demo-90046",
            "HostBuyer01",
            "trade",
            ts(4, 5),
            "【出】DMIT LAX.EB.CORONA 溢价140出 原油",
            f"大妈 CORONA，到期 {exp(240)}，溢价140元出。",
        ),
        # ==================== BandwagonHost 行情多天样本 ====================
        (
            "demo-90051",
            "CloudWalker",
            "trade",
            ts(13, 3),
            "【出】搬瓦工 BiggerBox Pro 溢价115出 带原油",
            f"瓦工 BiggerBox Pro 年付39刀，到期 {exp(280)}，溢价115元出。",
        ),
        (
            "demo-90052",
            "HostBuyer01",
            "trade",
            ts(10, 4),
            "【出】搬瓦工 BiggerBox Pro 剩余价值+130出 原油",
            f"到期 {exp(300)}，剩余价值+130元出。",
        ),
        (
            "demo-90053",
            "LinuxGeek_CN",
            "trade",
            ts(5, 2),
            "【出】搬瓦工 BiggerBox Pro 吃灰平价出 溢价60出 原油",
            f"自用回血，瓦工 BiggerBox Pro 到期 {exp(275)}，溢价60元出。",
        ),
        (
            "demo-90054",
            "ServerLover",
            "trade",
            ts(2, 6),
            "【收】搬瓦工 BiggerBox Pro 溢价125收",
            "收一台 BiggerBox Pro 自用，溢价125元收。",
        ),
        (
            "demo-90055",
            "NetRunner88",
            "trade",
            ts(0.5, 0),
            "【出】搬瓦工 BiggerBox Pro 溢价150出 带原油",
            f"搬瓦工 BiggerBox Pro 年付39刀，到期 {exp(290)}，溢价150元出。",
        ),
        # BWH MegaBox Pro & The Plan
        (
            "demo-90056",
            "MjjOldDriver",
            "trade",
            ts(11, 2),
            "【出】搬瓦工 MegaBox Pro 溢价135出 原油",
            f"瓦工 MegaBox Pro 年付49刀，到期 {exp(260)}，溢价135元出。",
        ),
        (
            "demo-90057",
            "CleanUser88",
            "trade",
            ts(6, 5),
            "【出】搬瓦工 MegaBox Pro 溢价145出 原油",
            f"到期 {exp(280)}，溢价145元出。",
        ),
        (
            "demo-90058",
            "CloudWalker",
            "trade",
            ts(7, 4),
            "【出】搬瓦工 The Plan 年付92.8刀 溢价180出 原油",
            f"经典 The Plan，到期 {exp(200)}，溢价180元出。",
        ),
        # ==================== VMISS 行情多天样本 ====================
        (
            "demo-90061",
            "ServerLover",
            "trade",
            ts(13, 1),
            "【出】VMISS LA.CN2.GIA 剩余价值+45出 改邮",
            f"VMISS 美西 CN2 GIA 年付42CAD，到期 {exp(240)}，剩余价值+45元出。",
        ),
        (
            "demo-90062",
            "LinuxGeek_CN",
            "trade",
            ts(9, 2),
            "【收】VMISS LA.CN2.GIA 溢价35收",
            "求购一台 VMISS LA.CN2.GIA 自用建站，溢价35收。",
        ),
        (
            "demo-90063",
            "HostBuyer01",
            "trade",
            ts(5, 4),
            "【出】VMISS LA.CN2.GIA 溢价60出 改邮",
            "VMISS 美西 CN2 GIA，溢价60元出。",
        ),
        (
            "demo-90064",
            "NetRunner88",
            "trade",
            ts(2, 3),
            "【出】VMISS LA.CN2.GIA 剩余价值+70出 改邮",
            f"到期 {exp(220)}，剩余价值+70元出。",
        ),
        (
            "demo-90065",
            "CleanUser88",
            "trade",
            ts(12, 4),
            "【出】VMISS LA.9929 溢价30出 改邮",
            "VMISS 美西 9929，溢价30元出。",
        ),
        (
            "demo-90066",
            "MjjOldDriver",
            "trade",
            ts(3, 2),
            "【出】VMISS LA.9929 溢价40出 改邮",
            "VMISS LA.9929 年付30CAD，溢价40元出。",
        ),
        (
            "demo-90067",
            "CloudWalker",
            "trade",
            ts(4, 6),
            "【出】VMISS JP.IIJ 剩余价值+20出 改邮",
            f"VMISS 日本 IIJ，到期 {exp(210)}，剩余价值+20元出。",
        ),
        # ==================== 其他常见商家 + 非 VPS 过滤样例 ====================
        (
            "demo-90071",
            "HostBuyer01",
            "trade",
            ts(3, 1),
            "【出】ClawCloud HK 4刀月付 溢价35出 带原油",
            "爪云香港 4刀优化线路，溢价35元出。",
        ),
        (
            "demo-90072",
            "CleanUser88",
            "trade",
            ts(2, 2),
            "【出】绿云 GreenCloud JP 2222 溢价50出 Push",
            "绿云日本 2222 年付22.22刀，溢价50元包push。",
        ),
        (
            "demo-90073",
            "MiscSeller",
            "trade",
            ts(2, 5),
            "【出】美区苹果余额礼品卡 100美元 680元出",
            "正规渠道 Apple 礼品卡余额，非 VPS 交易测试样例。",
        ),
        (
            "demo-90074",
            "MiscSeller",
            "trade",
            ts(1, 3),
            "【出】1Password 家庭组车位 35元/年 长期稳车",
            "1Password 家庭车位拼车合租，非 VPS。",
        ),
        # ==================== 正常自用用户的非交易板块发帖（形成画像对比） ====================
        (
            "demo-90081",
            "TechNomad",
            "review",
            ts(12, 1),
            "DMIT LAX.EB.WEE 三个月深度测评：晚高峰延迟与丢包",
            "分享一下真实使用体验，三网表现很稳。",
        ),
        (
            "demo-90082",
            "TechNomad",
            "tech",
            ts(9, 2),
            "Debian 12 开启 BBRv3 与 TCP 调优参数记录",
            "整理了一份生产环境网络调优笔记。",
        ),
        (
            "demo-90083",
            "TechNomad",
            "dev",
            ts(6, 3),
            "开源一个轻量级探针告警脚本（Go 单文件）",
            "适合小内存 VPS 自建监控。",
        ),
        (
            "demo-90084",
            "TechNomad",
            "daily",
            ts(4, 1),
            "大家现在主力建站机都放在哪家？",
            "求推荐稳定少折腾的机房。",
        ),
        (
            "demo-90085",
            "TechNomad",
            "info",
            ts(1, 2),
            "NodeSeek 公开 RSS 订阅接口使用小技巧",
            "配合阅读器刷帖很省心。",
        ),
        (
            "demo-90086",
            "LinuxGeek_CN",
            "tech",
            ts(11, 1),
            "Nginx QUIC HTTP/3 配置排坑指南",
            "记录一下证书与 UDP 443 防火墙坑。",
        ),
        (
            "demo-90087",
            "LinuxGeek_CN",
            "dev",
            ts(7, 2),
            "使用 Docker Compose 优雅部署多站点反代",
            "附上完整 compose 文件。",
        ),
        (
            "demo-90088",
            "LinuxGeek_CN",
            "review",
            ts(3, 3),
            "VMISS 美西 9929 与 CN2 GIA 路由对比实测",
            "给准备入坑的朋友做个参考。",
        ),
        (
            "demo-90089",
            "LinuxGeek_CN",
            "daily",
            ts(1, 1),
            "年底整理手头小鸡，准备精简到两台主力机",
            "少买多用才是真省钱。",
        ),
    ]

    posts: list[dict[str, Any]] = []
    for post_id, creator, category, pub_date, title, description in raw_specs:
        posts.append(
            {
                "post_id": post_id,
                "title": title,
                "description": description,
                "category": category,
                "creator": creator,
                "link": f"https://www.nodeseek.com/post-{post_id}-1",
                "pub_date": pub_date,
                "fetched_at": now.isoformat(),
            }
        )
    return posts


def load_demo_data(db_path: Path | None = None) -> dict[str, int]:
    posts = build_demo_posts()
    with get_write_conn(db_path, lock_id=analytics_lock_id(1)) as conn:
        stats = upsert_posts_and_analyze(
            conn,
            posts,
            is_demo=1,
            allow_llm=False,
            force_recompute=True,
            clear_cache=False,
        )
    api_cache.clear()
    return stats


def clear_demo_data(db_path: Path | None = None) -> dict[str, int]:
    with get_write_conn(db_path, lock_id=analytics_lock_id(1)) as conn:
        c_posts = int(conn.execute(delete(raw_posts).where(raw_posts.c.is_demo == 1)).rowcount or 0)
        c_trades = int(conn.execute(delete(trade_records).where(trade_records.c.is_demo == 1)).rowcount or 0)
        c_flips = int(conn.execute(delete(flip_pairs).where(flip_pairs.c.is_demo == 1)).rowcount or 0)
        c_scores = int(conn.execute(delete(trader_scores).where(trader_scores.c.is_demo == 1)).rowcount or 0)
        c_alerts = int(conn.execute(delete(alerts).where(alerts.c.is_demo == 1)).rowcount or 0)
        if c_trades > 0 or c_posts > 0:
            bump_trade_records_revision_in_conn(conn)
    api_cache.clear()
    return {
        "deleted_posts": c_posts,
        "deleted_trades": c_trades,
        "deleted_flips": c_flips,
        "deleted_scores": c_scores,
        "deleted_alerts": c_alerts,
    }

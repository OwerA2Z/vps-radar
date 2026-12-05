from __future__ import annotations

import argparse
import json
import logging
import math
import os
from pathlib import Path
import signal
import sys
import time

from app.collector import sync_rss_once
from app.config import (
    configure_logging,
    get_database_display_target,
    get_sync_interval_seconds,
    get_worker_heartbeat_file,
)
from app.db import dispose_all_engines, init_db
from app.parser import close_llm_client

logger = logging.getLogger("nodeseek.worker")

HEARTBEAT_REFRESH_SECONDS = 30
_STOP = False


def _handle_signal(signum: int, _frame: object) -> None:
    global _STOP
    logger.info("收到退出信号 (%s)，等待当前轮次完成后退出...", signum)
    _STOP = True


def compute_backoff_seconds(interval: int, consecutive_failures: int) -> int:
    """连续失败时指数退避等待，不超过正常轮询间隔且不低于 5 秒。"""
    if consecutive_failures <= 0:
        return max(1, int(interval))
    backoff = 10 * (2 ** min(consecutive_failures - 1, 4))
    return max(5, min(int(interval), int(backoff)))


def get_heartbeat_max_age_seconds(sync_interval: int | None = None) -> int:
    interval = int(sync_interval) if sync_interval is not None else get_sync_interval_seconds()
    return max(interval * 3, 300)


def invalidate_heartbeat(path: Path | None = None) -> None:
    """启动初始化前立即清除或清空旧心跳，避免重启卡在 init_db 时复用旧心跳误报健康。"""
    target = path if path is not None else get_worker_heartbeat_file()
    if not target.exists():
        return
    try:
        target.unlink()
    except OSError as exc:
        try:
            target.write_text("", encoding="utf-8")
        except OSError as trunc_exc:
            logger.warning("清除旧 Worker 心跳文件失败 (%s): unlink=%s, truncate=%s", target, exc, trunc_exc)


def write_heartbeat(
    path: Path | None = None,
    *,
    now: float | None = None,
    pid: int | None = None,
    status: str = "ok",
) -> Path:
    """以临时文件 + os.replace 原子写入结构化 Worker 心跳（含 pid、status 与时间戳）。"""
    target = path if path is not None else get_worker_heartbeat_file()
    ts = time.time() if now is None else float(now)
    proc_pid = os.getpid() if pid is None else int(pid)
    payload = json.dumps(
        {
            "ts": round(ts, 3),
            "pid": proc_pid,
            "status": status,
        },
        ensure_ascii=False,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(f"{payload}\n")
            fh.flush()
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def _safe_write_heartbeat(path: Path) -> None:
    try:
        write_heartbeat(path)
    except OSError as exc:
        logger.warning("写入 Worker 心跳文件失败 (%s): %s", path, exc)


def check_heartbeat(
    path: Path | None = None,
    *,
    max_age_seconds: float | None = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """校验 Worker 心跳文件存在、JSON 格式与 status/pid 合法且时间戳未超时。"""
    target = path if path is not None else get_worker_heartbeat_file()
    threshold = (
        float(max_age_seconds)
        if max_age_seconds is not None
        else float(get_heartbeat_max_age_seconds())
    )
    if not target.is_file():
        return False, f"heartbeat file not found: {target}"
    try:
        raw = target.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return False, f"cannot read heartbeat file: {exc}"
    if not raw:
        return False, "heartbeat file is empty"

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return False, f"invalid heartbeat json: {exc}"

    if not isinstance(data, dict):
        return False, "heartbeat payload must be a JSON object"
    if data.get("status") != "ok":
        return False, f"heartbeat status is not ok: {data.get('status')!r}"

    pid_val = data.get("pid")
    if isinstance(pid_val, bool) or not isinstance(pid_val, int) or pid_val <= 0:
        return False, "heartbeat pid is invalid"

    ts_val = data.get("ts")
    if isinstance(ts_val, bool) or not isinstance(ts_val, (int, float)):
        return False, "heartbeat timestamp is missing or invalid"
    recorded = float(ts_val)
    if not math.isfinite(recorded):
        return False, "heartbeat timestamp is not finite"

    current = time.time() if now is None else float(now)
    age = current - recorded
    if age > threshold:
        return False, f"heartbeat expired: age={age:.1f}s > threshold={threshold:.0f}s"
    return True, f"ok: pid={pid_val} age={age:.1f}s <= threshold={threshold:.0f}s"


def run_sync_iteration() -> tuple[bool, dict | None]:
    """执行单轮 RSS 同步，兜底捕获所有未预期异常，确保不打死 Worker 进程。"""
    try:
        result = sync_rss_once()
        if result.get("status") == "ok":
            if result.get("not_modified"):
                logger.info("同步完成 (304 Not Modified): 无新变更，跳过解析与重算")
            else:
                logger.info(
                    "同步完成: fetched=%s added=%s updated=%s skipped=%s trades=%s flips=%s alerts=%s recomputed=%s",
                    result.get("fetched"),
                    result.get("added"),
                    result.get("updated", 0),
                    result.get("skipped_unchanged", 0),
                    result.get("parsed_trades"),
                    result.get("flip_pairs"),
                    result.get("alerts"),
                    result.get("recomputed", 1),
                )
            return True, result
        logger.warning("同步异常: %s", result.get("error"))
        return False, result
    except Exception:
        logger.exception("Worker 同步轮次发生未捕获异常，将退避后继续运行")
        return False, None


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="VPS Radar 独立 RSS 采集 Worker")
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="检查 Worker 心跳文件是否在允许时间窗内，健康返回 0，超时或缺失返回 1",
    )
    parser.add_argument(
        "--heartbeat-file",
        default=None,
        help="覆盖心跳文件路径（默认读取 WORKER_HEARTBEAT_FILE）",
    )
    parser.add_argument(
        "--max-age",
        type=float,
        default=None,
        help="覆盖心跳最大允许超时秒数（默认 max(SYNC_INTERVAL_SECONDS * 3, 300)）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    heartbeat_path = Path(args.heartbeat_file).expanduser() if args.heartbeat_file else get_worker_heartbeat_file()

    if args.healthcheck:
        ok, detail = check_heartbeat(heartbeat_path, max_age_seconds=args.max_age)
        if not ok:
            print(f"worker unhealthy: {detail}", file=sys.stderr)
            return 1
        return 0

    configure_logging()
    # 启动伊始立即失效旧心跳，防止重启后卡在 init_db 时复用残留心跳误报健康
    invalidate_heartbeat(heartbeat_path)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    interval = get_sync_interval_seconds()
    logger.info(
        "独立 RSS 采集 Worker 启动，DB=%s，间隔=%ss，心跳=%s",
        get_database_display_target(),
        interval,
        heartbeat_path,
    )

    # 容器启动时等待 PostgreSQL 就绪（最多重试 15 次，支持秒级响应 SIGTERM）
    for attempt in range(1, 16):
        try:
            init_db(retries=1)
            break
        except Exception as exc:
            logger.warning("数据库尚未就绪 (%s/15): %s", attempt, exc)
            if attempt == 15 or _STOP:
                raise
            time.sleep(2)

    _safe_write_heartbeat(heartbeat_path)

    consecutive_failures = 0
    try:
        while not _STOP:
            ok, _ = run_sync_iteration()
            try:
                from app.digest import maybe_run_scheduled_digests

                maybe_run_scheduled_digests()
            except Exception:
                logger.warning("Worker 定时行情简报检查异常（已隔离，不影响心跳）", exc_info=True)
            _safe_write_heartbeat(heartbeat_path)
            if ok:
                consecutive_failures = 0
                wait_seconds = interval
            else:
                consecutive_failures += 1
                wait_seconds = compute_backoff_seconds(interval, consecutive_failures)
                logger.warning(
                    "连续失败 %s 次，将在 %s 秒后重试",
                    consecutive_failures,
                    wait_seconds,
                )

            # 分片 sleep 以便秒级响应 SIGTERM，并定期刷新心跳避免长间隔误判
            slept = 0
            while not _STOP and slept < wait_seconds:
                time.sleep(1)
                slept += 1
                if slept % HEARTBEAT_REFRESH_SECONDS == 0:
                    _safe_write_heartbeat(heartbeat_path)
    finally:
        invalidate_heartbeat(heartbeat_path)
        close_llm_client()
        dispose_all_engines()
        logger.info("独立 RSS 采集 Worker 已退出。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

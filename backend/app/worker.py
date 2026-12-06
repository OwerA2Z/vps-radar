from __future__ import annotations

import argparse
import json
import logging
import math
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Literal

from app.admin_store import (
    RSS_SYNC_MAX_INTERVAL_SECONDS,
    RSS_SYNC_MIN_INTERVAL_SECONDS,
    read_rss_sync_settings_state,
)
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
CONFIG_POLL_SECONDS = 5
CONFIG_POLL_FAST_WAIT_SECONDS = 0.05
CONFIG_POLL_SLOW_WARN_SECONDS = 10
DIGEST_CHECK_INTERVAL_SECONDS = 60
DIGEST_CHECK_SLOW_WARN_SECONDS = 30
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


def _read_worker_rss_config(
    prev_cfg: tuple[bool, int] | None = None,
) -> tuple[Literal["ok", "error"], tuple[bool, int] | None]:
    """三态安全热读取 RSS 定时采集配置；读错时绝不覆盖已生效配置，冷启动读错返回 None 保守暂停。"""
    try:
        state, cfg = read_rss_sync_settings_state()
        if state == "error" or cfg is None:
            return "error", prev_cfg
        enabled = bool(cfg["enabled"])
        interval = int(cfg["interval_seconds"])
        clamped = max(RSS_SYNC_MIN_INTERVAL_SECONDS, min(RSS_SYNC_MAX_INTERVAL_SECONDS, interval))
        return "ok", (enabled, clamped)
    except Exception:
        logger.warning("Worker 读取 RSS 定时采集配置异常，沿用上次有效配置", exc_info=True)
        return "error", prev_cfg


def _safe_run_scheduled_digests() -> None:
    try:
        from app.digest import maybe_run_scheduled_digests

        maybe_run_scheduled_digests()
    except Exception:
        logger.warning("Worker 定时行情简报检查异常（已隔离，不影响心跳）", exc_info=True)


def _log_worker_rss_config_change(
    prev_state: tuple[bool, int] | str | None,
    new_state: tuple[bool, int],
) -> tuple[bool, int]:
    if prev_state == new_state:
        return new_state
    enabled, interval = new_state
    if enabled:
        if not isinstance(prev_state, tuple):
            logger.info("Worker 生效 RSS 采集配置：运行中，间隔=%ss", interval)
        elif not prev_state[0]:
            logger.info("Worker 检测到 RSS 定时采集已恢复运行，当前间隔=%ss", interval)
        else:
            logger.info("Worker 检测到 RSS 采集间隔热更新：%ss -> %ss", prev_state[1], interval)
    else:
        logger.info("Worker 检测到 RSS 定时采集已暂停，跳过自动采集并继续保持心跳与定时简报检查")
    return new_state


class _AsyncConfigPoller:
    """
    单非重叠后台 daemon 线程配置轮询器：
    - 同一时刻最多 1 个在途查询线程，防止 DB 阻塞时堆积线程；
    - 仅在刚启动新查询时做极短有界等待（默认 50ms），快查询当拍即得结果，慢/卡死查询立即返回不阻塞心跳与 SIGTERM 退出；
    - 慢查询超过告警阈值仅记 1 次 warning，待完成后正常交付结果并恢复后续轮询。
    """

    def __init__(
        self,
        *,
        fast_wait_seconds: float = CONFIG_POLL_FAST_WAIT_SECONDS,
        slow_warn_seconds: float = CONFIG_POLL_SLOW_WARN_SECONDS,
    ) -> None:
        self._lock = threading.Lock()
        self._in_flight = False
        self._started_at: float | None = None
        self._in_flight_ticks = 0
        self._slow_warned = False
        self._has_result = False
        self._result: tuple[Literal["ok", "error"], tuple[bool, int] | None] | None = None
        self._done_event: threading.Event | None = None
        self._fast_wait_seconds = max(0.0, float(fast_wait_seconds))
        self._slow_warn_seconds = max(1.0, float(slow_warn_seconds))

    def _run_fetch(self, done_event: threading.Event) -> None:
        res = _read_worker_rss_config(None)
        with self._lock:
            self._result = res
            self._has_result = True
            self._in_flight = False
            self._started_at = None
            self._in_flight_ticks = 0
            self._slow_warned = False
        done_event.set()

    def start_if_idle(self) -> tuple[bool, threading.Event | None]:
        """若当前无在途查询，则启动 1 个 daemon 线程读取配置，返回 (started_new, done_event)。"""
        with self._lock:
            if self._in_flight:
                return False, self._done_event
            self._in_flight = True
            self._started_at = time.monotonic()
            self._in_flight_ticks = 0
            self._slow_warned = False
            done_event = threading.Event()
            self._done_event = done_event
        thread = threading.Thread(
            target=self._run_fetch,
            args=(done_event,),
            name="worker-rss-config-poller",
            daemon=True,
        )
        thread.start()
        return True, done_event

    def trigger_and_collect(
        self,
        prev_cfg: tuple[bool, int] | None,
        *,
        wait_seconds: float | None = None,
    ) -> tuple[bool, Literal["ok", "error"], tuple[bool, int] | None]:
        started_new, done_event = self.start_if_idle()
        if started_new and done_event is not None and not _STOP:
            budget = self._fast_wait_seconds if wait_seconds is None else max(0.0, float(wait_seconds))
            if budget > 0:
                done_event.wait(timeout=budget)
        return self.collect(prev_cfg)

    def collect(
        self,
        prev_cfg: tuple[bool, int] | None,
    ) -> tuple[bool, Literal["ok", "error"], tuple[bool, int] | None]:
        should_warn = False
        elapsed_for_log = 0.0
        with self._lock:
            if self._has_result and self._result is not None:
                status, cfg = self._result
                self._has_result = False
                self._result = None
                if status == "ok" and cfg is not None:
                    return True, "ok", cfg
                return True, "error", prev_cfg
            if self._in_flight and not self._slow_warned and self._started_at is not None:
                elapsed = time.monotonic() - self._started_at
                if elapsed >= self._slow_warn_seconds or self._in_flight_ticks >= self._slow_warn_seconds:
                    self._slow_warned = True
                    should_warn = True
                    elapsed_for_log = max(elapsed, float(self._in_flight_ticks))
        if should_warn:
            logger.warning(
                "Worker 后台读取 RSS 定时采集配置耗时已超过 %.1fs，继续维持心跳并等待其完成（不堆积新查询）",
                elapsed_for_log,
            )
        return False, "error", prev_cfg

    def on_tick(self) -> None:
        with self._lock:
            if self._in_flight:
                self._in_flight_ticks += 1

    def is_in_flight(self) -> bool:
        with self._lock:
            return self._in_flight


class _AsyncDigestChecker:
    """
    单非重叠后台 daemon 线程定时简报巡检器：
    - 同一时刻最多 1 个在途巡检线程，防止数据库卡死时阻塞心跳刷新与 SIGTERM 退出；
    - 触发时仅做极短有界等待（默认 50ms），快检查当拍完成，慢/卡死检查立即交还主循环控制权；
    - 超过慢告警阈值仅记 1 次 warning，绝不堆积新线程。
    """

    def __init__(
        self,
        *,
        fast_wait_seconds: float = CONFIG_POLL_FAST_WAIT_SECONDS,
        slow_warn_seconds: float = DIGEST_CHECK_SLOW_WARN_SECONDS,
    ) -> None:
        self._lock = threading.Lock()
        self._in_flight = False
        self._started_at: float | None = None
        self._in_flight_ticks = 0
        self._slow_warned = False
        self._fast_wait_seconds = max(0.0, float(fast_wait_seconds))
        self._slow_warn_seconds = max(1.0, float(slow_warn_seconds))

    def _run_check(self, done_event: threading.Event) -> None:
        try:
            _safe_run_scheduled_digests()
        finally:
            with self._lock:
                self._in_flight = False
                self._started_at = None
                self._in_flight_ticks = 0
                self._slow_warned = False
            done_event.set()

    def _maybe_log_slow(self) -> None:
        should_warn = False
        elapsed_for_log = 0.0
        with self._lock:
            if self._in_flight and not self._slow_warned and self._started_at is not None:
                elapsed = time.monotonic() - self._started_at
                if elapsed >= self._slow_warn_seconds or self._in_flight_ticks >= self._slow_warn_seconds:
                    self._slow_warned = True
                    should_warn = True
                    elapsed_for_log = max(elapsed, float(self._in_flight_ticks))
        if should_warn:
            logger.warning(
                "Worker 后台定时简报巡检耗时已超过 %.1fs，继续维持心跳并等待其完成（不堆积新巡检）",
                elapsed_for_log,
            )

    def trigger(self, *, wait_seconds: float | None = None) -> bool:
        """若当前无在途简报巡检，则启动 1 个 daemon 线程执行并做极短有界等待；返回是否新启动。"""
        with self._lock:
            if self._in_flight:
                started_new = False
                done_event = None
            else:
                self._in_flight = True
                self._started_at = time.monotonic()
                self._in_flight_ticks = 0
                self._slow_warned = False
                done_event = threading.Event()
                started_new = True
        if not started_new:
            self._maybe_log_slow()
            return False
        thread = threading.Thread(
            target=self._run_check,
            args=(done_event,),
            name="worker-digest-checker",
            daemon=True,
        )
        thread.start()
        budget = self._fast_wait_seconds if wait_seconds is None else max(0.0, float(wait_seconds))
        if done_event is not None and budget > 0 and not _STOP:
            done_event.wait(timeout=budget)
        return True

    def on_tick(self) -> None:
        with self._lock:
            if self._in_flight:
                self._in_flight_ticks += 1
        self._maybe_log_slow()


def run_worker_loop(heartbeat_path: Path) -> None:
    consecutive_failures = 0
    last_valid_cfg: tuple[bool, int] | None = None
    last_logged_state: tuple[bool, int] | str | None = None
    # 距离上一轮采集完成已累计等待的秒数；None 表示尚无上一轮或刚从暂停态恢复，应立即采集
    slept_since_last_round: int | None = None
    poller = _AsyncConfigPoller(fast_wait_seconds=CONFIG_POLL_FAST_WAIT_SECONDS)
    digest_checker = _AsyncDigestChecker(fast_wait_seconds=CONFIG_POLL_FAST_WAIT_SECONDS)

    while not _STOP:
        ready, read_status, effective_cfg = poller.trigger_and_collect(last_valid_cfg)
        if _STOP:
            break

        if effective_cfg is None:
            # 首次冷启动配置查询失败或仍在阻塞中：保守暂不启动自动采集，持续维持心跳与秒级退出
            consecutive_failures = 0
            slept_since_last_round = None
            if ready and last_logged_state != "cold_error":
                logger.warning("Worker 首次读取 RSS 定时采集配置失败，暂不启动自动采集，等待配置恢复")
                last_logged_state = "cold_error"
            elif not ready and last_logged_state is None:
                logger.info("Worker 首次读取 RSS 定时采集配置耗时较长，先维持心跳并等待配置返回")
                last_logged_state = "cold_pending"
            _safe_write_heartbeat(heartbeat_path)
            digest_checker.trigger()
            if _STOP:
                break
            paused_ticks = 0
            while not _STOP:
                time.sleep(1)
                if _STOP:
                    break
                paused_ticks += 1
                poller.on_tick()
                digest_checker.on_tick()
                if paused_ticks % HEARTBEAT_REFRESH_SECONDS == 0:
                    _safe_write_heartbeat(heartbeat_path)
                if paused_ticks % DIGEST_CHECK_INTERVAL_SECONDS == 0:
                    digest_checker.trigger()
                    if _STOP:
                        break
                if paused_ticks % CONFIG_POLL_SECONDS == 0:
                    p_ready, poll_status, polled_cfg = poller.trigger_and_collect(last_valid_cfg)
                else:
                    p_ready, poll_status, polled_cfg = poller.collect(last_valid_cfg)
                if _STOP:
                    break
                if p_ready and poll_status == "ok" and polled_cfg is not None:
                    last_valid_cfg = polled_cfg
                    break
                if p_ready and poll_status == "error" and last_logged_state != "cold_error":
                    logger.warning("Worker 首次读取 RSS 定时采集配置失败，暂不启动自动采集，等待配置恢复")
                    last_logged_state = "cold_error"
            continue

        # 若到达派发点但本次配置查询仍在途（如耗时 > 50ms 或 DB 阻塞），延后派发并持续保活，
        # 待该次配置查询返回结果后再按最新配置重新判定，绝不按旧配置多跑一轮采集！
        if not ready or poller.is_in_flight():
            defer_ticks = 0
            while not _STOP and (not ready or poller.is_in_flight()):
                time.sleep(1)
                if _STOP:
                    break
                defer_ticks += 1
                if slept_since_last_round is not None:
                    slept_since_last_round += 1
                poller.on_tick()
                digest_checker.on_tick()
                hb_tick = slept_since_last_round if slept_since_last_round is not None else defer_ticks
                if hb_tick % HEARTBEAT_REFRESH_SECONDS == 0:
                    _safe_write_heartbeat(heartbeat_path)
                if hb_tick % DIGEST_CHECK_INTERVAL_SECONDS == 0:
                    digest_checker.trigger()
                    if _STOP:
                        break
                p_ready, poll_status, polled_cfg = poller.collect(last_valid_cfg)
                if _STOP:
                    break
                if p_ready:
                    ready = True
                    read_status = poll_status
                    effective_cfg = polled_cfg
                    break
            if _STOP or effective_cfg is None:
                continue

        if ready and read_status == "ok":
            last_valid_cfg = effective_cfg
        enabled, interval = effective_cfg
        last_logged_state = _log_worker_rss_config_change(last_logged_state, effective_cfg)

        if not enabled:
            consecutive_failures = 0
            slept_since_last_round = None
            _safe_write_heartbeat(heartbeat_path)
            digest_checker.trigger()
            if _STOP:
                break
            paused_ticks = 0
            while not _STOP:
                time.sleep(1)
                if _STOP:
                    break
                paused_ticks += 1
                poller.on_tick()
                digest_checker.on_tick()
                if paused_ticks % HEARTBEAT_REFRESH_SECONDS == 0:
                    _safe_write_heartbeat(heartbeat_path)
                if paused_ticks % DIGEST_CHECK_INTERVAL_SECONDS == 0:
                    digest_checker.trigger()
                    if _STOP:
                        break
                if paused_ticks % CONFIG_POLL_SECONDS == 0:
                    p_ready, poll_status, polled_cfg = poller.trigger_and_collect(last_valid_cfg)
                else:
                    p_ready, poll_status, polled_cfg = poller.collect(last_valid_cfg)
                if _STOP:
                    break
                if p_ready and poll_status == "ok" and polled_cfg is not None:
                    last_valid_cfg = polled_cfg
                    last_logged_state = _log_worker_rss_config_change(last_logged_state, polled_cfg)
                    if polled_cfg[0]:
                        break
            continue

        # 若上一轮已完成且最新配置把间隔从短调长，先继续补足剩余等待，绝不误触发新一轮采集
        wait_seconds = compute_backoff_seconds(interval, consecutive_failures)
        if slept_since_last_round is None or slept_since_last_round >= wait_seconds:
            if _STOP:
                break
            ok, _ = run_sync_iteration()
            if _STOP:
                break
            _safe_write_heartbeat(heartbeat_path)
            digest_checker.trigger()
            if _STOP:
                break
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
            slept_since_last_round = 0

        # 分片 1 秒 sleep：秒级响应 SIGTERM、每 5s 非阻塞热读配置、每 30s 刷新心跳、每 60s 非阻塞检查简报
        while not _STOP and slept_since_last_round < wait_seconds:
            time.sleep(1)
            if _STOP:
                break
            slept_since_last_round += 1
            poller.on_tick()
            digest_checker.on_tick()
            if slept_since_last_round % HEARTBEAT_REFRESH_SECONDS == 0:
                _safe_write_heartbeat(heartbeat_path)
            if slept_since_last_round % DIGEST_CHECK_INTERVAL_SECONDS == 0:
                digest_checker.trigger()
                if _STOP:
                    break
            if slept_since_last_round % CONFIG_POLL_SECONDS == 0:
                p_ready, poll_status, polled_cfg = poller.trigger_and_collect(last_valid_cfg)
            else:
                p_ready, poll_status, polled_cfg = poller.collect(last_valid_cfg)
            if _STOP:
                break
            if p_ready and poll_status == "ok" and polled_cfg is not None:
                last_valid_cfg = polled_cfg
                last_logged_state = _log_worker_rss_config_change(last_logged_state, polled_cfg)
                new_enabled, new_interval = polled_cfg
                if not new_enabled:
                    consecutive_failures = 0
                    slept_since_last_round = None
                    break
                if new_interval != interval:
                    interval = new_interval
                    wait_seconds = compute_backoff_seconds(interval, consecutive_failures)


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

    default_interval = get_sync_interval_seconds()
    logger.info(
        "独立 RSS 采集 Worker 启动，DB=%s，默认间隔=%ss（支持后台热更新），心跳=%s",
        get_database_display_target(),
        default_interval,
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

    try:
        run_worker_loop(heartbeat_path)
    finally:
        invalidate_heartbeat(heartbeat_path)
        close_llm_client()
        dispose_all_engines()
        logger.info("独立 RSS 采集 Worker 已退出。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

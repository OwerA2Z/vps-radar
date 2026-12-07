from __future__ import annotations

import argparse
import getpass
import os
import sys

from app.admin_auth import (
    AdminAuthConflictError,
    AdminAuthNotFoundError,
    AdminAuthValidationError,
    count_active_admin_sessions,
    create_initial_admin,
    get_admin_account,
    reset_admin_password,
)
from app.config import configure_logging, get_admin_token, is_public_mode
from app.db import init_db
from app.service_access import reset_service_access_policy


def _resolve_password(args: argparse.Namespace, *, prompt_label: str) -> str:
    if getattr(args, "password", None) is not None:
        return str(args.password)

    env_name = getattr(args, "password_env", None)
    if env_name:
        val = os.getenv(env_name)
        if val is None or val == "":
            raise AdminAuthValidationError(f"环境变量 {env_name} 未设置或为空")
        return val

    if not sys.stdin.isatty():
        raise AdminAuthValidationError(
            "当前标准输入非交互终端（TTY），无法安全读取密码，请改用 --password-env <环境变量名> 或在交互终端执行"
        )

    first = getpass.getpass(f"{prompt_label}: ")
    confirm = getpass.getpass("请再次输入密码确认: ")
    if first != confirm:
        raise AdminAuthValidationError("两次输入的密码不一致")
    return first


def _cmd_init_admin(args: argparse.Namespace) -> int:
    init_db()
    password = _resolve_password(args, prompt_label="请输入初始管理员密码 (8~128位)")
    account = create_initial_admin(args.username, password)
    print(f"管理员账号初始化成功: username={account['username']} created_at={account['created_at']}")
    return 0


def _cmd_reset_password(args: argparse.Namespace) -> int:
    init_db()
    password = _resolve_password(args, prompt_label="请输入新的管理员密码 (8~128位)")
    account, _tok, _exp = reset_admin_password(
        password,
        username=args.username,
        must_change_password=bool(getattr(args, "force_change", False)),
        issue_new_session=False,
    )
    force_hint = "，下次登录须强制改密" if account.get("must_change_password") else ""
    print(
        f"管理员密码重置成功: username={account['username']} updated_at={account['updated_at']} "
        f"（已吊销全部存量登录会话{force_hint}）"
    )
    return 0


def _cmd_status(_args: argparse.Namespace) -> int:
    init_db()
    account = get_admin_account()
    active_sessions = count_active_admin_sessions()
    token_configured = bool(get_admin_token())
    public = is_public_mode()

    if account is None:
        print("管理员账号状态: 未初始化")
    else:
        print("管理员账号状态: 已初始化")
        print(f"管理员用户名: {account['username']}")
        print(f"需首次改密 (must_change_password): {'是' if account.get('must_change_password') else '否'}")
        print(f"创建时间 (UTC): {account['created_at']}")
        print(f"最近更新 (UTC): {account['updated_at']}")
    print(f"当前活跃会话数: {active_sessions}")
    print(f"ADMIN_TOKEN 已配置: {'是' if token_configured else '否'}")
    print(f"PUBLIC_MODE: {'1 (公开模式)' if public else '0 (本地模式)'}")
    return 0


def _cmd_reset_service_policy(_args: argparse.Namespace) -> int:
    init_db()
    snapshot = reset_service_access_policy()
    summary = snapshot.get("summary") or {}
    print(
        f"服务模块与 API 访问控制策略已重置为系统默认："
        f"revision={snapshot.get('revision', 0)}，"
        f"模块数={summary.get('total_modules', 0)}，"
        f"纳管接口数={summary.get('total_routes', 0)}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.admin_cli",
        description="VPS Radar 单管理员账号与会话运维工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-admin", help="初始化单管理员账号（仅在尚未创建时可用）")
    p_init.add_argument("--username", required=True, help="管理员用户名（3~64 位）")
    p_init.add_argument("--password", default=None, help="管理员密码（省略时支持 --password-env 或交互输入）")
    p_init.add_argument("--password-env", default=None, help="从指定环境变量读取管理员密码")
    p_init.set_defaults(func=_cmd_init_admin)

    p_reset = sub.add_parser("reset-password", help="重置管理员密码并强制吊销全部存量会话")
    p_reset.add_argument("--username", default=None, help="可选：同步更新或指定管理员用户名")
    p_reset.add_argument("--password", default=None, help="新密码（省略时支持 --password-env 或交互输入）")
    p_reset.add_argument("--password-env", default=None, help="从指定环境变量读取新密码")
    p_reset.add_argument(
        "--force-change",
        action="store_true",
        default=False,
        help="标记该账号下次登录后须强制修改密码（默认清除强制改密标记）",
    )
    p_reset.set_defaults(func=_cmd_reset_password)

    p_status = sub.add_parser("status", help="查看管理员账号初始化状态与活跃会话数")
    p_status.set_defaults(func=_cmd_status)

    p_reset_policy = sub.add_parser(
        "reset-service-policy",
        help="将服务模块开关与 API 接口访问控制策略重置为系统默认",
    )
    p_reset_policy.set_defaults(func=_cmd_reset_service_policy)

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (AdminAuthValidationError, AdminAuthConflictError, AdminAuthNotFoundError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n操作已取消", file=sys.stderr)
        return 1
    except Exception:
        print(
            "执行失败: 发生内部错误（请检查数据库连接及环境配置，敏感信息已脱敏）",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

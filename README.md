# VPS Radar（VPS 行情雷达）

面向 NodeSeek VPS 二手交易场景的行情监控、净溢价趋势分析、倒手特征观测与多通道实时推送雷达。支持 **Docker + PostgreSQL 公开开放部署**（免登录查看）以及 **本地 SQLite 零配置运行**。

- **重点优先追踪商家**：**DMIT（大妈）**、**BandwagonHost（搬瓦工）**、**VMISS**
- **兼容常见主机圈商家**：ClawCloud（爪云）、Neburst（奶爸）、GreenCloud（绿云）、WAWO、RackNerd、V.PS、Alice（均支持在管理后台动态扩展、停用、修改 SKU 匹配与负向排除规则）
- **数据来源**：仅消费 NodeSeek 官方公开 RSS（`https://rss.nodeseek.com/`），支持条件请求（ETag / Last-Modified）与防陈旧水位覆写，不触碰或绕过任何站点反爬/验证机制。

---

## 核心特性

### 1. 七大前端视图（浅/深双主题 + 响应式移动端适配 + URL 路由双向同步）
1. **总览 & 预警中心**：三大重点商家行情快捷卡、监控 KPI 卡、**行情日报/周报摘要卡**（支持历史期次查看与手动触发）、四类 Web 预警（同机低收高出 / 高频出货 / 高溢价偏离 / 低价漏油），支持按类型/级别/已读筛选、一键全读与快捷跳转。
2. **VPS 价格趋势**：ECharts **Ask（挂单）vs Bid（求购）散点 + 按展示时区（默认 `Asia/Shanghai`）聚合的日中位数双折线**，支持 `7D / 30D / 90D / 全部` 时间窗、**`dataZoom` 缩放滑块**、**多 SKU 同屏对比**（最多 4 款机型叠加）、净溢价 / 一口总价口径切换以及「仅在明细中隐藏已完结」筛选，明细行支持一键带入残值计算器。
3. **倒手特征雷达榜**：基于物化表预计算的四维可解释特征分（0–100），支持服务端分页、搜索、风险等级筛选与 5 种排序（特征分 / 闭环次数 / 近 30 天出货量 / 溢价偏离 / 最近活跃），支持公开模式本地关注列表限并发分批拉取。
4. **查人时间线**：搜索任意 NodeSeek 用户名，查看四维特征拆解、全站板块发帖成分环形图、同机低收高出记录与完整发帖时间轴（清晰标识「已出 / 已收 / 已完结」状态）。
5. **我的关注（含导入导出）**：统一管理关注的机型与用户；公开模式下独立持久化在浏览器 `localStorage`（v2 原子存储，无缝迁移 v1），支持 JSON 备份导出（超 256 KB 自动从最旧已读记录裁剪，保留最新已读）与安全校验导入（支持合并/覆盖模式、防原型污染）。
6. **残值与溢价计算器**：支持 SKU 预设一键填入官方续费价与周期、动态对接后台自定义汇率与精确十进制 `ROUND_HALF_UP` 分币舍入（与后端解析器 100% 分毫不差）、严格日历日期校验、市场基准溢价评级（捡漏 / 合理 / 偏高），以及一键复制原生兼容后端往返解析的标准挂单文案（含过期明盘 `¥0 / ¥130 / ¥2026`）。
7. **管理后台（`/?tab=admin` 或顶部入口，顶部 4 格运行状态总览条 + 7 分段子导航）**：
   - **顶部运行状态总览条**：登录后一眼可见 RSS 自动采集（带**一键启停 Toggle 开关**，即点即热生效）、AI 辅助解析、行情简报与账号安全速览卡，点击可快捷跳转对应子页。
   - **采集与运维（默认首屏）**：定时自动采集控制（大号开关、快捷频次与自定义间隔热生效）、手动触发 RSS 采集、定向/全量历史帖子重解析与本地演示数据管理。
   - **AI 与运行参数**：**系统运行参数热配置**（在线调整行情中位数窗口天数、RSS 采集源地址、展示与日聚合时区、管理员登录有效期，环境变量作默认值兜底，支持一键恢复默认）；8 家 AI 一键预设（DeepSeek、智谱 BigModel、通义千问百炼、硅基流动、OpenAI、Gemini、OpenRouter、自定义/中转站）+ JSON Mode 自动降级策略 + 单轮/每日调用配额与近 7 日用量统计条 + 连通性测试。
   - **行情简报**：行情日报/周报自动定时配置、手动一键生成与历史期次推送管理。
   - **推送通知与订阅**：支持 **Telegram / Bark / 飞书卡片 / 通用 Webhook** 四大推送通道配置与草稿连通性测试，支持自定义低价/折扣订阅规则、静默时段、每轮限流与溢出汇总、指数退避自动重试与投递审计日志。
   - **厂家与机型词典**：在线增删改查商家与 SKU 正则规则（含线性安全正则校验）、一键合并或覆盖恢复默认词典。
   - **解析质量与调试**：解析漏斗与精确 SKU 命中率看板、高频未命中词统计、异常样本一键「带入沙箱」、不写帖子库的在线规则/AI 试跑沙箱、动态汇率与非 VPS 过滤词在线维护。
   - **账号与安全**：单管理员账号初始化、在线修改用户名/密码（自动吊销其他设备存量会话）及认证安全说明与 CLI 运维参考。

### 2. 解析准确度与行情引擎升级
- **动态词典注入 + JSON Mode + 配额熔断**：LLM 提纯动态注入当前启用词典（命中商家置顶，严格 `<= 2500` 字且不截断 `sku_key`）；自动适配 `json_object` 并在上游返回 400/422 时降级重试与进程内缓存；支持单轮配额（`ContextVar`）与每日配额（DB 原子预占，存储异常或库缺失时 fail-closed 熔断）。
- **帖子生命周期与短窗去重**：精准识别 `active / closed`（支持多段「更新：…」独立切分取最新状态、全量完结与多台剩余库存守卫、否定与将来条件守卫），完结帖自动跳过/清理活跃价格预警并取消已排队重试推送；同用户 7 天内同具体 SKU 连续同向发帖自动去重（遇反向交易重置窗口）。
- **滑动窗口 + IQR 去极值基准**：统一按域内最新有效 UTC 日期锚点与滑动窗口（默认 30 天，自动降级 90 天 / 全历史）+ IQR 去极值计算基准中位数，全链路安全差值窗口比较（免疫极小/坏日期溢出）。

### 3. 安全基线与工程化保障
- **出站 SSRF 防护与 TLS 池隔离**：AI 与推送出站共用 DNS 校验与 IP 绑定直连（保留原始 `Host` 与 TLS SNI，严格校验证书主机名、`follow_redirects=False`、`trust_env=False`、流式响应字节上限与 15 秒全链路总预算，覆盖 DNS、建连、响应头与读流，超预算准时返回超时并拦截晚到响应）；AI 连接池按目标隔离。
- **凭据静态加密（可选）**：配置 `APP_SECRET_KEY` 后自动采用 Fernet 加密数据库中保存的 AI API Key 与推送通道密钥，支持 `APP_SECRET_KEY_PREVIOUS` 平滑密钥轮换。
- **限流与反代头安全**：内置服务端滑动窗口限流（保护登录校验与高频公开查询）；Uvicorn 显式 `--no-proxy-headers`，仅由应用层在校验 `TRUST_PROXY_HEADERS=1` 且直连源命中 `TRUSTED_PROXY_IPS` 白名单时单次解析代理头，杜绝伪造绕过。
- **统一鉴权策略（单管理员账号密码 + HttpOnly Session Cookie + 可选 `ADMIN_TOKEN`）**：
  - **已建管理员账号（无论 `PUBLIC_MODE=0/1`）**：全部受保护接口（`/api/admin/*`、`/api/sync`、`/api/demo*`）均要求认证，支持「用户名 + 密码」登录签发的 HttpOnly Session Cookie（`scrypt` 加盐哈希落库、会话仅存 SHA-256 摘要、支持后台在线改密并自动吊销存量会话）以及可选的 `ADMIN_TOKEN`（`Authorization: Bearer` / `X-Admin-Token`）；基于 Cookie 的写请求强制校验 `X-Requested-With: XMLHttpRequest` 与同源 `Origin`/`Referer`（防 CSRF）；
  - **未建管理员账号 + 配了 `ADMIN_TOKEN`**：保持令牌鉴权（缺失或错误返回 401）；
  - **公网首次零配置自动初始化（默认 `ADMIN_AUTO_BOOTSTRAP=1`）**：当 `PUBLIC_MODE=1`、未配置 `ADMIN_TOKEN` 与 `ADMIN_USERNAME`/`ADMIN_PASSWORD` 且数据库尚无管理员时，首次启动会自动创建默认用户 `admin` 与高强度一次性随机初始密码并输出到服务端启动日志（仅输出一次；即使 `LOG_LEVEL=ERROR` 也会直出到 `stderr`）；首次登录时系统强制要求修改初始密码（支持同时修改用户名），修改完成前仅放行改密与退出登录，其他管理接口统一返回 `403`。`ADMIN_AUTO_BOOTSTRAP=0` 仅禁用公网空库时的随机建号，不停用已建管理员账号或 `ADMIN_TOKEN`（若两者均未配置则管理写接口返回 `403`）；若仅填写 `ADMIN_USERNAME` 或 `ADMIN_PASSWORD` 其中一项，系统会记录告警并跳过自动引导；
  - **未建管理员账号 + 无 `ADMIN_TOKEN`**：`PUBLIC_MODE=1` 且 `ADMIN_AUTO_BOOTSTRAP=0` 时彻底关闭公网管理写接口（返回 403，且禁止匿名调用 `/api/admin/auth/setup` 防止公网抢注）；`PUBLIC_MODE=0` 本地模式绝不自动建号，保持免登录直通，可在后台「账号与安全」一键开启管理员密码保护；
  - `GET /api/admin/auth/status` 为登录页只读状态探针（全部 `/api/admin/auth/*` 响应带 `Cache-Control: no-store`），未认证时不泄露管理员用户名、令牌或任何敏感配置。

---

## 方式一：Docker Compose 公开部署（推荐）

```bash
# 1. 复制配置模板并修改 POSTGRES_PASSWORD（生产建议配置 ADMIN_USERNAME + ADMIN_PASSWORD 或使用 CLI 初始化，并设置 APP_SECRET_KEY）
cp .env.example .env

# 2. 一键构建共享镜像并启动 PostgreSQL + 独立 RSS Worker + 多 Worker Web 服务
docker compose up -d --build

# 3. 查看运行状态（含健康检查）与采集日志
docker compose ps
docker compose logs -f worker
```

- **管理员账号初始化与密码重置（CLI）**：
  - **方式 A（公网开箱即用，默认 `ADMIN_AUTO_BOOTSTRAP=1`）**：公网模式首次启动空库且未配置 `ADMIN_TOKEN` / `ADMIN_USERNAME`+`ADMIN_PASSWORD` 时，服务会自动生成 `admin` + 一次性随机初始密码并仅打印一次到 Web 启动日志：
    ```bash
    # 查看首次启动日志中的一次性初始密码
    docker compose logs web | grep -A 6 "自动初始化管理员账号"
    ```
    使用该初始密码登录 `/?tab=admin` 后，页面会自动进入「首次登录安全设置」，强制修改密码（可同时修改用户名）后即可进入完整管理后台。若希望彻底关闭公网后台，可在 `.env` 中设置 `ADMIN_AUTO_BOOTSTRAP=0`。
  - **方式 B（环境变量预设账号）**：在 `.env` 中同时配置 `ADMIN_USERNAME` 与 `ADMIN_PASSWORD`，服务首次启动且库中无管理员时自动创建且无需首次改密（库中已有管理员时绝不覆盖已有密码）。
  - **方式 C（运维 CLI，推荐忘记密码或手动初始化时使用）**：
    ```bash
    # Docker 容器内初始化管理员账号（交互输入密码，也支持 --password-env）
    docker compose exec web /app/backend/.venv/bin/python -m app.admin_cli init-admin --username admin

    # 忘记密码时强制重置并吊销全部存量登录会话
    docker compose exec web /app/backend/.venv/bin/python -m app.admin_cli reset-password

    # 查看管理员初始化状态与活跃会话数（绝不打印密码或哈希）
    docker compose exec web /app/backend/.venv/bin/python -m app.admin_cli status
    ```
    本地环境可在 `backend/` 目录下运行 `uv run python -m app.admin_cli <init-admin|reset-password|status>`。
- **端口绑定、反向代理与跨源 Cookie 说明**：
  - 默认仅绑定 `127.0.0.1:8000`（由 `WEB_BIND_HOST` / `WEB_PORT` 控制），前端构建产物 `frontend/dist` 默认由后端在同源路径下直接托管（与 `/api` 同源），推荐前置 Caddy（参考 [Caddyfile.example](Caddyfile.example)）或 Nginx 提供同源 HTTPS 反代；
  - 前置 HTTPS 反代时，请设置 `TRUST_PROXY_HEADERS=1` 并将反代网段加入 `TRUSTED_PROXY_IPS`，且**可信反代必须覆盖（而非透传追加）客户端传入的 `X-Forwarded-Proto` 与 `X-Forwarded-Host` 请求头**，使服务端正确识别真实客户端 IP、同源 Origin 与 `X-Forwarded-Proto: https`（在 `SESSION_COOKIE_SECURE=auto` 下自动为 Session Cookie 附加 `Secure` 属性，也可按需显式设置 `SESSION_COOKIE_SECURE=true/false`）；
  - 若前后端跨源分离部署，需在 `CORS_ALLOW_ORIGINS` 填写显式前端源（不能为 `*`，否则浏览器拒绝携带跨源凭证且 CSRF 校验会拦截跨源写请求），并确保前端请求携带 `credentials` 与 `X-Requested-With: XMLHttpRequest`。
- **数据库连接**：Compose 使用 `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` 独立参数，后端通过 `SQLAlchemy URL.create` 安全构造连接串，密码支持 `@:/#%?` 等特殊字符。
- **健康探活**：
  - Web 服务：`GET /api/healthz` 执行轻量 `SELECT 1` 探活（正常 `200 {"status": "ok"}`，数据库不可用返回 `503`）；`GET /api/health` 查看详细运行指标。
  - Worker 服务：周期性原子更新心跳文件（`WORKER_HEARTBEAT_FILE`），容器 `healthcheck` 调用 `python -m app.worker --healthcheck` 校验心跳未超时。

---

## 方式二：本地单机开发 / 快速体验（SQLite）

前置环境：`uv`（Python 3.12+）与 `Node.js`（22.12+）。

```bash
cp .env.example .env
./start.sh
```

- `.env.example` 默认留空 `POSTGRES_HOST` 与 `DATABASE_URL` 时，本地自动使用 SQLite（`backend/data/radar.db`）；
- `.env.example` 中 `PUBLIC_MODE` 默认保持注释，避免无意覆盖 Docker Compose 的安全默认值 `PUBLIC_MODE=1`；本地运行 `./start.sh` 默认 `PUBLIC_MODE=0`，保留本地调试操作入口。

---

## 环境变量速查表（`.env.example`）

| 分类 | 变量 | 默认值 | 说明 |
|---|---|---|---|
| 数据库 | `POSTGRES_HOST` | 本地留空（Docker 中为 `postgres`） | PostgreSQL 主机地址；与 `DATABASE_URL` 均留空时回退本地 SQLite |
| 数据库 | `POSTGRES_PORT` / `POSTGRES_DB` / `POSTGRES_USER` | `5432` / `radar` / `radar` | PostgreSQL 端口、库名与用户名 |
| 数据库 | `POSTGRES_PASSWORD` | `change_me_strong_password` | PostgreSQL 密码（`URL.create` 安全编码，生产务必修改） |
| 数据库 | `DATABASE_URL` | 空（可选） | 显式数据库连接串，优先级高于 `POSTGRES_*` |
| Web 服务 | `WEB_BIND_HOST` / `WEB_PORT` / `WEB_WORKERS` | `127.0.0.1` / `8000` / `2` | Docker Web 容器绑定地址、端口与 Uvicorn worker 数 |
| 安全鉴权 | `PUBLIC_MODE` | Docker `1` / 本地 `0` | 公开模式开关（免登录开放查看，访客偏好存浏览器本地） |
| 安全鉴权 | `ADMIN_USERNAME` / `ADMIN_PASSWORD` | 空 | 可选首次启动单管理员引导账号密码（须同时配置，仅填一项会告警并跳过；仅库为空时创建且无需首次改密，绝不覆盖已有密码） |
| 安全鉴权 | `ADMIN_AUTO_BOOTSTRAP` | `1` | 公开模式空库且无令牌/预设账号时是否自动生成 `admin` + 一次性随机初始密码（设为 `0` 仅禁用公网空库随机建号，不停用已建账号或 `ADMIN_TOKEN`） |
| 安全鉴权 | `SESSION_TTL_HOURS` / `SESSION_COOKIE_SECURE` | `168` / `auto` | Session Cookie 有效期（1~2160 小时，支持后台「AI 与运行参数 → 系统运行参数」在线热调整，环境变量兜底）与 `Secure` 标志策略（`auto` / `true` / `false`） |
| 安全鉴权 | `ADMIN_TOKEN` | 空 | 可选管理员 API/运维令牌；可与账号密码并存，用于脚本调用或后台重置密码 |
| 安全鉴权 | `APP_SECRET_KEY` / `APP_SECRET_KEY_PREVIOUS` | 空 | 可选 Fernet 静态加密主密钥与轮换期旧主密钥，用于加密库内 AI/推送凭据 |
| 安全限流 | `CORS_ALLOW_ORIGINS` | `*` | 允许跨域来源白名单（逗号分隔） |
| 安全限流 | `RATE_LIMIT_ENABLED` | `1` | 是否启用服务端滑动窗口限流 |
| 安全限流 | `TRUST_PROXY_HEADERS` / `TRUSTED_PROXY_IPS` | `0` / `127.0.0.0/8,::1/128` | 是否由应用层信任反代 `X-Forwarded-For` / `X-Real-IP` 及可信反代 CIDR 白名单 |
| 缓存与时区 | `API_CACHE_TTL_SECONDS` / `DISPLAY_TIMEZONE` | `30` / `Asia/Shanghai` | 只读接口有界 LRU+TTL 缓存秒数与展示/日聚合/简报期次时区（`DISPLAY_TIMEZONE` 支持后台「AI 与运行参数 → 系统运行参数」在线热调整，环境变量兜底） |
| 采集调度 | `NODESEEK_RSS_URL` / `SYNC_INTERVAL_SECONDS` | `https://rss.nodeseek.com/` / `120` | 官方 RSS 地址（支持后台「AI 与运行参数 → 系统运行参数」在线热调整，防 SSRF）与默认采集间隔（30~86400 秒；支持后台顶部一键开关或「采集与运维」在线热调整） |
| 采集调度 | `ENABLE_SCHEDULER` / `WORKER_HEARTBEAT_FILE` | `1`（Docker web `0`） / `/tmp/vps-radar-worker.heartbeat` | 是否在 Web 进程内启调度器、独立 Worker 心跳文件路径 |
| 日志 | `LOG_LEVEL` | `INFO` | 服务端与 Worker 统一日志级别（`DEBUG` / `INFO` / `WARNING` / `ERROR`） |
| 行情与推送 | `MEDIAN_WINDOW_DAYS` / `NOTIFY_ALLOW_PRIVATE_URLS` | `30` / `0` | 基准中位数滑动窗口天数（7~365，支持后台「AI 与运行参数 → 系统运行参数」在线热调整，环境变量兜底）；是否允许向内网/本机出站（推送与 RSS 防 SSRF 默认关） |
| AI 提纯 | `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` / `LLM_TIMEOUT_SECONDS` | 空 / 空 / 空 / `15` | 可选环境变量级 OpenAI 兼容配置（后台数据库配置优先） |
| 默认汇率 | `FX_USD_CNY` / `FX_CAD_CNY` / `FX_EUR_CNY` / `FX_HKD_CNY` / `FX_JPY_CNY` | `7.25` / `5.25` / `7.85` / `0.93` / `0.048` | 各币种对人民币默认汇率（管理后台可动态覆盖与重置） |

---

## 测试与构建

```bash
# 后端全量单元测试（161 项，覆盖解析/生命周期/净溢价/物化评分/推送重试/简报/账号会话鉴权与CSRF/安全加密与限流/管理后台）
cd backend && uv run pytest -v

# 前端单元测试（Vitest：本地存储迁移与 256KB 裁剪 / 残值计算器精确舍入与文案 / 主题持久化）
cd frontend && npm test

# 前端类型检查与生产构建（tsc -b && vite build，React.lazy + ECharts 按需拆包）
cd frontend && npm run build

# 校验 Docker Compose 配置渲染
docker compose --env-file .env.example config -q
```

---

## 架构与设计文档

- **当前完整系统架构（推荐阅读）**：[docs/solution/radar-v2-architecture.md](docs/solution/radar-v2-architecture.md)
- **初版 MVP 核心算法设计**：[docs/solution/radar-mvp-design.md](docs/solution/radar-mvp-design.md)
- **历史工程体检与核销记录**：[docs/analysis/project-audit.md](docs/analysis/project-audit.md)

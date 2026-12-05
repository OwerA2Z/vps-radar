# VPS Radar（VPS 行情雷达）

面向 NodeSeek VPS 二手交易场景的行情监控、净溢价趋势分析与交易特征观测雷达。支持 **Docker + PostgreSQL 公开开放部署**（免登录查看）以及 **本地 SQLite 零配置运行**。

- **重点优先追踪商家**：**DMIT（大妈）**、**BandwagonHost（搬瓦工）**、**VMISS**
- **兼容常见主机圈商家**：ClawCloud（爪云）、Neburst（奶爸）、GreenCloud（绿云）、WAWO、RackNerd、V.PS、Alice（支持在管理后台自定义扩展）
- **数据来源**：仅使用 NodeSeek 官方公开 RSS（`https://rss.nodeseek.com/`），不触碰或绕过任何站点反爬/验证机制。

## 核心特性

1. **总览 & 预警中心**：三大重点商家行情快捷卡、监控指标卡、自动生成的四类 Web 预警（同机低收高出 / 高频出货 / 高溢价偏离 / 低价漏油），支持按类型/级别/已读筛选与一键跳转。
2. **VPS 价格趋势**：按商家与 SKU 查看 ECharts **Ask（挂单）vs Bid（求购）散点 + 按展示时区（默认北京时间 `Asia/Shanghai`）聚合的日中位数双折线**，支持「净溢价 / 一口总价」口径切换与原始交易记录回溯。
3. **倒手特征雷达榜**：物化预计算四维可解释特征分（同机低收高出闭环、交易帖占比、近 30 天出货频次、相对同 SKU 溢价偏离度），零全表扫描秒开。
4. **查人时间线**：搜索任意 NodeSeek 用户名，查看四维特征拆解、全站板块发帖成分环形图、同机低收高出记录与完整发帖时间轴。
5. **管理后台（`/?tab=admin` 或页面顶部入口）**：
   - **AI 提纯配置**：可视化配置 OpenAI 兼容 API（Base URL / Model / Key / 超时）并支持一键连通性测试；
   - **厂家与机型词典**：支持新增/编辑/启停/删除商家及 SKU 匹配规则、一键合并或重置默认词典；
   - **运维操作**：手动触发 RSS 同步、按最新词典对历史帖子执行重解析、演示数据加载/清空与跨进程持久化任务状态查询。
   - **统一鉴权策略**：
     - 只要配置了 `ADMIN_TOKEN`（无论 `PUBLIC_MODE=0` 还是 `1`），全部受保护管理接口（`/api/admin/*`、`/api/sync`、`/api/demo*`）均需提供 `X-Admin-Token` 或 `Authorization: Bearer <token>`；
     - 未配置 `ADMIN_TOKEN` 时：`PUBLIC_MODE=1` 彻底关闭公网管理写接口（返回 403），`PUBLIC_MODE=0` 本地免登录直通；
     - 例外：`GET /api/admin/auth/status` 为登录页所需的公开只读布尔状态探针（仅返回 `public_mode` / `admin_token_configured` / `authenticated`，绝不泄露任何密钥或配置值）。
6. **公开开放模式（免登录）与工程化基线**：
   - PostgreSQL 连接池 + 独立后台 RSS 采集 Worker（带心跳探活）+ 多 Worker FastAPI + 30s 只读 TTL 缓存；
   - 访客的「关注用户/机型」与「预警已读状态」独立保存在各自浏览器 `localStorage`，互不干扰；
   - 容器采用锁版本依赖（`npm ci` + `uv sync --frozen`）、非 root 用户运行，并通过 `GET /api/healthz` 与 `python -m app.worker --healthcheck` 分别提供 Web 与 Worker 健康探活。

---

## 方式一：Docker Compose 公开部署（推荐）

```bash
# 1. 复制配置模板并修改 POSTGRES_PASSWORD（可选设置 ADMIN_TOKEN / CORS_ALLOW_ORIGINS）
cp .env.example .env

# 2. 一键构建共享镜像并启动 PostgreSQL + 独立 RSS Worker + 多 Worker Web 服务
docker compose up -d --build

# 3. 查看运行状态（含健康检查）与采集日志
docker compose ps
docker compose logs -f worker
```

- **端口绑定**：默认仅绑定 `127.0.0.1:8000`（由 `WEB_BIND_HOST` / `WEB_PORT` 控制），避免直接将服务裸露到公网；推荐前置 Caddy（参考 [Caddyfile.example](Caddyfile.example)）或 Nginx 提供 HTTPS 与限流。
- **数据库连接**：Compose 使用 `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` 独立参数，后端通过 `SQLAlchemy URL.create` 安全构造连接串，密码中包含 `@:/#%?` 等特殊字符不会解析异常。
- **健康探活**：
  - Web 服务：`GET /api/healthz` 执行轻量 `SELECT 1` 探活（正常返回 `200 {"status": "ok"}`，数据库不可用时返回结构化 `503`）；原有 `GET /api/health` 保留用于查看详细运行指标。
  - Worker 服务：周期性原子更新心跳文件（`WORKER_HEARTBEAT_FILE`，默认 `/tmp/vps-radar-worker.heartbeat`），容器 `healthcheck` 调用 `python -m app.worker --healthcheck` 校验心跳未超时。

---

## 方式二：本地单机开发 / 快速体验（SQLite）

前置环境：`uv`（Python 3.12+）与 `Node.js`（v20+）。

```bash
cp .env.example .env
./start.sh
```

- `.env.example` 默认留空 `POSTGRES_HOST` 与 `DATABASE_URL` 时，本地自动使用 SQLite（`backend/data/radar.db`）；
- `.env.example` 中 `PUBLIC_MODE` 默认保持注释，避免无意覆盖 Docker Compose 的安全默认值 `PUBLIC_MODE=1`；本地运行 `./start.sh` 默认 `PUBLIC_MODE=0`，保留本地调试操作入口。

---

## 常用环境变量（`.env.example`）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `POSTGRES_HOST` | 本地留空（Docker 中为 `postgres`） | PostgreSQL 主机地址；与 `DATABASE_URL` 均留空时自动回退本地 SQLite |
| `POSTGRES_PORT` / `POSTGRES_DB` / `POSTGRES_USER` | `5432` / `radar` / `radar` | PostgreSQL 端口、库名与用户名（已有默认值，启用 `POSTGRES_HOST` 时生效） |
| `POSTGRES_PASSWORD` | `change_me_strong_password`（示例占位） | PostgreSQL 密码（经 `URL.create` 安全编码，支持 `@:/#%?` 等特殊字符；生产部署务必修改） |
| `WEB_BIND_HOST` / `WEB_PORT` / `WEB_WORKERS` | `127.0.0.1` / `8000` / `2` | Docker Web 容器宿主机绑定地址、端口与 Uvicorn worker 数 |
| `PUBLIC_MODE` | Docker `1` / 本地 `0` | 公开模式开关（免登录开放查看，访客偏好存浏览器本地） |
| `ADMIN_TOKEN` | 空 | 管理员令牌；配置后保护全部受保护管理接口与 `/?tab=admin` 后台 |
| `DISPLAY_TIMEZONE` | `Asia/Shanghai` | 价格趋势按日聚合与正午点位所使用的展示时区（非法值自动安全回退北京时间） |
| `LOG_LEVEL` | `INFO` | 服务端与 Worker 统一日志级别（`DEBUG` / `INFO` / `WARNING` / `ERROR`） |
| `SYNC_INTERVAL_SECONDS` | `120` | RSS 定时同步间隔（秒） |
| `WORKER_HEARTBEAT_FILE` | `/tmp/vps-radar-worker.heartbeat` | 独立 Worker 心跳文件路径 |

---

## 测试与构建

```bash
# 后端单元测试（61 项，覆盖解析/净溢价/物化评分/时区聚合/管理后台与跨进程租约防重/探活/安全加固）
cd backend && uv run pytest -v

# 前端类型检查与按需拆包构建（React.lazy + ECharts 按需引入）
cd frontend && npx tsc --noEmit && npm run build

# 校验 Docker Compose 配置渲染
docker compose --env-file .env.example config -q
```

详细架构与算法说明见 [docs/solution/radar-mvp-design.md](docs/solution/radar-mvp-design.md)。

# VPS Radar（VPS 行情雷达）系统设计文档（MVP 基线版）

> **导览提示**：本文档记录项目初版 MVP 的核心算法推演与基础设计。当前最新全量架构（含 13 张表、全局锁序、实时多通道推送、LLM 配额与解析质量看板、8 大前端视图、行情简报、静态加密与限流）请优先阅读 [radar-v2-architecture.md](radar-v2-architecture.md)。

## 1. 目标与范围

「VPS 行情雷达（VPS Radar）」是一款面向 NodeSeek VPS 二手交易场景的轻量级行情监控、净溢价趋势分析与倒手特征观测工具。系统通过定时拉取 NodeSeek 官方公开 RSS（`https://rss.nodeseek.com/`），对交易帖进行结构化解析与净溢价折算，重点覆盖 **DMIT（大妈）**、**BandwagonHost（搬瓦工）**、**VMISS** 三大热门 VPS 商家，并兼容 ClawCloud、Neburst（奶爸）、GreenCloud（绿云）、WAWO、RackNerd、V.PS、Alice 等常见主机圈商家（亦可通过管理后台在线维护扩展词典）。

核心能力：
- **公开 RSS 幂等采集**：仅使用官方 RSS（支持 ETag / Last-Modified 条件请求与防陈旧水位覆写），不触发或绕过任何站点反爬机制。
- **双层交易解析**：零配置内置规则与可在线维护的商家 SKU 词典 + 可选 OpenAI 兼容 LLM 提纯回退层（带字段级强校验与词典收敛）。
- **净溢价统一折算与北京时间日聚合**：支持多币种折算、「纯溢价 / 剩余价值+溢价 / 一口总价按剩余天数反推净溢价」三种模式，以及按 `DISPLAY_TIMEZONE`（默认 `Asia/Shanghai`）对齐的日聚合中位数趋势。
- **倒手特征雷达与自动预警**：同用户同具体 SKU 先收后出闭环配对、物化预计算的四维可解释倒手特征分（0–100）、四类自动预警。
- **可视化管理后台与生产安全基线**：支持 AI API 提纯配置、厂家/机型词典管理、历史重解析与统一鉴权；容器侧具备锁版本构建、非 root 用户、轻量探活与 Worker 心跳检查。
- **真实数据与演示数据严格隔离**：全部业务表带 `is_demo` 标志，支持本地模式下实时切换 `全部 / 仅真实 / 仅演示` 及一键导入/清空演示数据。

---

## 2. 系统架构

```mermaid
flowchart LR
    RSS["NodeSeek 官方 RSS\nhttps://rss.nodeseek.com/"] --> Worker["backend/app/worker.py\n独立采集 Worker + 心跳探活"]
    Worker --> Collector["backend/app/collector.py\nhttpx + feedparser + ETag"]
    Collector --> Parser["backend/app/parser.py\n规则词典(正则缓存) + 可选 LLM"]
    AdminStore["backend/app/admin_store.py\nAI 配置与厂家词典存储"] --> Parser
    Collector --> DB[("PostgreSQL 16 / SQLite WAL")]
    Parser --> DB
    DB --> Analyzer["backend/app/analyzer.py\n时区日聚合 / 闭环配对 / 物化评分 / 预警"]
    Analyzer --> DB
    DB --> API["backend/app/main.py\nFastAPI REST + TTL 缓存 + 静态托管"]
    API --> UI["frontend/dist\nReact 懒加载拆包 + ECharts 按需引入"]
```

- **单端口部署**：FastAPI（容器默认绑定宿主机 `127.0.0.1:8000`）同时提供 `/api/*` REST API 与 `frontend/dist` 静态资源（`/assets/*` 强缓存 + `index.html` `no-cache` SPA fallback）。
- **采集解耦**：Docker 生产模式由独立 `worker` 容器定时采集（默认间隔 **120 秒**，支持失败指数退避与原子心跳文件写入），`web` 容器设 `ENABLE_SCHEDULER=0` 以多 worker 运行 Uvicorn；本地单机模式在 FastAPI `lifespan` 中启用后台定时任务（默认 120 秒，可通过 `ENABLE_SCHEDULER=0` 关闭）。

---

## 3. 数据表设计（PostgreSQL 16 / SQLite WAL 双引擎）

后端基于 SQLAlchemy 2.x Core 统一封装 PostgreSQL（`psycopg3` + 连接池）与 SQLite（`PRAGMA journal_mode=WAL; synchronous=NORMAL; foreign_keys=ON;`）：

| 表名 | 核心字段 | 说明与索引 |
|---|---|---|
| `raw_posts` | `post_id (PK)`, `title`, `description`, `category`, `creator`, `link`, `pub_date`, `fetched_at`, `is_demo` | 全站 RSS 元数据，按 `post_id` 幂等 UPSERT。索引：`(creator, pub_date)`, `(category, is_demo)`, `(pub_date)` |
| `trade_records` | `post_id (PK)`, `creator`, `direction`, `asset_type`, `vendor`, `sku_key`, `sku_label`, `region`, `price_mode`, `ask_price_cny`, `renew_price`, `renew_currency`, `billing_cycle`, `expire_date`, `residual_value_cny`, `net_premium_cny`, `transfer_type`, `parse_source`, `confidence`, `pub_date`, `is_demo` | 结构化交易记录。`direction`: `sell`/`buy`/`unknown`；`asset_type`: `vps`/`non_vps`/`unknown`；`price_mode`: `premium`/`residual_plus`/`total`/`unknown`。索引：`(sku_key, is_demo, pub_date)`, `(creator, is_demo, pub_date)`, `(vendor, is_demo)`, `(asset_type, is_demo)`, `(is_demo, asset_type, direction, pub_date)` |
| `flip_pairs` | `id (PK)`, `creator`, `sku_key`, `sku_label`, `buy_post_id`, `sell_post_id`, `buy_price_cny`, `sell_price_cny`, `buy_premium_cny`, `sell_premium_cny`, `profit_cny`, `hold_days`, `buy_date`, `sell_date`, `is_demo` | 同用户同具体 SKU 先收后出配对（排除 `unknown` 与 `*:general`，唯一约束 `buy_post_id`, `sell_post_id`）。索引：`(creator, is_demo)`, `(sku_key, is_demo)` |
| `trader_scores` | `creator`, `is_demo`, `score`, `risk_level`, `flip_score`, `ratio_score`, `freq_score`, `premium_score`, `flip_count`, `est_profit_cny`, `total_posts`, `vps_trade_posts`, `trade_ratio`, `recent_30d_buys`, `recent_30d_sells`, `avg_premium_deviation`, `tags_json`, `top_vendors_json`, `latest_pub_date`, `updated_at` | 物化四维倒手特征评分表，每次采集/重算时更新，避免公开接口全表扫描 |
| `alerts` | `id (PK)`, `alert_key (UNIQUE)`, `alert_type`, `severity`, `creator`, `sku_key`, `post_id`, `title`, `summary`, `detail_json`, `is_read`, `created_at`, `is_demo` | Web 预警。`alert_key` 保证重算时幂等保留 `is_read` 状态。`alert_type`: `flip_loop`/`high_freq_trader`/`price_spike`/`bargain_drop`。索引：`(is_demo, is_read, created_at)`, `(alert_type, severity)` |
| `watchlist` | `id (PK)`, `target_type`, `target_value`, `note`, `created_at` | 本地模式关注列表（`user` / `sku`），唯一约束 `(target_type, target_value)`；公开模式改由浏览器 `localStorage` 独立存储 |
| `sync_meta` | `id (PK=1)`, `last_sync_at`, `status`, `last_added`, `last_total`, `error_message` | 最近一次 RSS 同步状态记录 |
| `http_fetch_state` | `url (PK)`, `etag`, `last_modified`, `updated_at` | RSS 条件请求水位状态，支持 `304 Not Modified` 跳过无效解析 |
| `app_settings` | `key (PK)`, `value_json`, `updated_at` | 管理后台配置存储（如 AI 提纯 API 配置、词典变更版本号） |
| `vendor_catalog` | `vendor_id (PK)`, `name`, `display_name`, `priority`, `enabled`, `aliases_json`, `skus_json`, `updated_at` | 在线可维护的商家与 SKU 词典表（首次启动自动由 `vendors.json` 初始化） |

---

## 4. 重点商家词典结构 (`backend/app/vendors.json` 与 `vendor_catalog`)

词典分为 `vendors` 数组与 `non_vps_keywords` 过滤表（系统启动后同步到 `vendor_catalog` 表，并支持在管理后台实时增删改查及合并/覆盖恢复默认）：
- 每个 vendor 包含 `id`, `name`, `display_name`, `priority`（DMIT / BandwagonHost / VMISS 设为 `1`，其余为 `2`）, `enabled`, `aliases`（中英文简称、常见黑话，如「大妈」「瓦工」「搬瓦工」「vmiss」）以及 `skus` 列表。
- 每个 SKU 包含 `sku_key`（全局唯一规范键，如 `dmit:lax-eb-wee`、`bwh:biggerbox-pro`、`vmiss:la-cn2-gia`）、`label`、`region`、`default_renew_price`、`default_renew_currency`、`default_billing_cycle`、`patterns`（正则/关键词组）、`standalone_patterns`（不写商家名即可直接识别的独占规则）和 `negative_patterns`（避免如 `BiggerBox` 误匹配 `BiggerBox Pro`）。
- 重点精配 SKU 覆盖：
  - **DMIT（大妈）**：`LAX.EB.WEE`、`LAX.EB.CORONA`、`LAX.EB.TINY`、`LAX.Pro.MALIBU`、`LAX.Pro.WEE`、`LAX.Pro.TINY`、`TYO.Pro`、`TYO.EB`、`HKG.EB`、`HKG.Pro`
  - **BandwagonHost（搬瓦工）**：`The Plan`、`BiggerBox Pro`、`BiggerBox`、`MegaBox Pro`、`MiniBox`、`DC6 CN2 GIA-E`、`DC9 CN2 GIA`
  - **VMISS**：`LA.CN2.GIA`、`LA.9929`、`LA.CMIN2`、`JP.IIJ`、`JP.BGP`、`HK.INTL`、`HK.BGP`
  - **其他兼容商家**：ClawCloud、Neburst（奶爸）、GreenCloud（绿云）、WAWO、RackNerd、V.PS、Alice

---

## 5. 解析、净溢价与时区日聚合算法

### 5.1 交易识别与非 VPS 剔除
1. **是否为交易帖**：`category == "trade"`，或标题匹配强交易特征（包含 `出/收/卖/求/蹲/转/溢价/剩余价值` 且包含价格、溢价、商家名或机器配置信息）。
2. **非 VPS 过滤**：检测苹果礼品卡/余额、1Password、Netflix/Spotify/YouTube/ChatGPT 拼车、域名、手机卡/eSIM、宽带/路由器实物、账号会员等关键词；短英文多义别名（如 `rn` / `claw` / `alice`）要求具备明确 VPS/主机语境，杜绝普通实物误判。
3. **正则安全与缓存**：词典写入时校验线性安全正则避免 ReDoS；运行期使用 `lru_cache(maxsize=1024)` 缓存已编译正则，并对匹配文本设置长度上限。
4. **买卖方向 (`direction`) 与交割方式 (`transfer_type`)**：识别 `sell` / `buy` / `unknown`，以及 `原油`、`改邮`、`Push`、`带号`。

### 5.2 多币种与净溢价计算
默认汇率常量（均支持 `.env` 覆盖，如 `FX_USD_CNY`）：
- `CNY = 1.0`, `USD = 7.25`, `CAD = 5.25`, `EUR = 7.85`, `HKD = 0.93`, `JPY = 0.048`

三种价格模式：
1. **`premium`（纯溢价）**：如「溢价 120 出」「加价 80 收」「平价/原价出（溢价 0）」「折价 30 出（溢价 -30）」，直接设定 `net_premium_cny`。
2. **`residual_plus`（剩余价值 + 溢价）**：如「剩余价值 + 150 出」「残值+80」「剩值-20」，提取加减价部分直接作为 `net_premium_cny`；若同时解析出续费信息与到期日，仍补充估算 `residual_value_cny` 与 `ask_price_cny = residual_value_cny + net_premium_cny`。
3. **`total`（一口总价）**：
   - 解析一口价并按币种折算为 `ask_price_cny`。
   - 若帖子给出（或已知 SKU 缺省 + 到期日明确）续费价 `renew_price`、币种 `renew_currency`、周期 `billing_cycle`（月付 30 / 季付 90 / 半年 180 / 年付 365 / 两年 730 / 三年 1095 天）及到期日 `expire_date`：
     - `remaining_days = max(0, (expire_date - pub_date).days)`
     - `residual_value_cny = renew_price_cny * (remaining_days / cycle_days)`
     - `net_premium_cny = round(ask_price_cny - residual_value_cny, 2)`

### 5.3 可选 LLM 提纯层
支持通过管理后台 `app_settings` 或环境变量（`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`）启用；仅对 `asset_type == 'vps'` 且规则解析置信度 `< 0.78`（或关键字段缺失）的交易帖调用 OpenAI 兼容 `/chat/completions` 接口请求 JSON 提纯。出站请求带防 SSRF 校验（禁止内网/环回/元数据地址与重定向绕过）和流式响应体积上限，返回结果经 Pydantic 强校验与词典收敛，任何异常静默回退规则结果。

### 5.4 北京时间日聚合与正午点位对齐 (`DISPLAY_TIMEZONE`)
- `get_sku_trend` 在聚合按日中位数时，先将每条记录的 `pub_date` 转换到 `DISPLAY_TIMEZONE`（默认 `Asia/Shanghai`，若非法或缺少时区库则自动警告并安全回退 `Asia/Shanghai` / 固定 `UTC+8`），再按本地日期 `YYYY-MM-DD` 分组，确保北京时间 `00:00–08:00` 的交易帖正确归入当天。
- 每个日聚合点同时返回 `midday_iso`（该日在 `DISPLAY_TIMEZONE` 下 `12:00:00` 的完整带偏移 ISO 时间戳，如 `2026-12-05T12:00:00+08:00`），响应顶层附带 `timezone` 名称；前端趋势图优先使用 `midday_iso` 绘制日中位数折线，与同日散点在时间轴上精准对齐。

---

## 6. 倒手闭环配对、倒手特征综合分与预警规则

### 6.1 同机低收高出闭环配对 (`flip_pairs`)
- 仅在同一数据隔离域（`is_demo = 0` 或 `is_demo = 1` 内部）进行配对，避免真实与演示数据交叉。
- 筛选同一 `creator` + 同一有效已注册具体 `sku_key`（排除 `unknown` 与 `*:general`）的 VPS 交易帖，按发布时间升序排列。
- 贪心按时间先后配对未使用的 `buy` 与其后 0~30 天内（`0 <= hold_days <= 30`）未使用的 `sell`：
  - 优先比较净溢价（`sell_premium_cny > buy_premium_cny`），若一方缺净溢价则比较一口总价（`sell_price_cny > buy_price_cny`）。
  - 满足正向价差条件则生成配对记录，计算 `hold_days` 与 `profit_cny`，并将该 `buy` 与 `sell` 标记为已消费，杜绝重复配对。

### 6.2 倒手特征综合分（0–100，可解释四维拆解）
针对每个有 VPS 交易记录的用户，按四个维度独立打分并求和（上限 100）：
1. **同机低收高出闭环分（0–40 分）**：存在 `flip_pairs` 时基础 20 分，每多 1 次闭环 +10 分；若平均持有 ≤ 10 天或累计盈利 ≥ 150 元额外加成，封顶 40 分。
2. **交易帖占全站发帖比（0–20 分）**：`trade_ratio = vps_trade_count / total_post_count`。发帖 ≥ 2 条时按梯度映射（`>= 0.85` 满 20 分，`>= 0.70` 得 16 分，`>= 0.50` 得 11 分等），单帖样本施加折扣防止误判新人。
3. **近 30 天出货频次（0–20 分）**：统计该用户最近 30 天内（相对当前域最新时间）的 VPS 卖出帖数，按出货频次梯度给分（1 单 3 分、2 单 8 分、3 单 13 分、4 单 17 分、≥5 单 20 分）。
4. **相对同 SKU 中位数的溢价偏离度（0–20 分）**：对比用户各笔具体 SKU 卖出帖 `net_premium_cny` 与同 SKU 同期所有卖出中位数 `median_premium` 的正向偏离均值（平均高出 ≥ 80 元得 20 分，按线性插值缩放）。

**特征等级（`risk_level`）**：
- `high`（高特征等级）：总分 `>= 65` 或存在 ≥ 2 次同机低收高出闭环
- `medium`（中等特征等级）：总分 `35 ~ 64` 或存在 1 次同机低收高出闭环
- `low`（低特征等级）：总分 `< 35` 且无闭环

**中文行为标签**：
- 「同机低收高出」（`flip_count >= 1`）
- 「短期快转」（存在持有天数 `<= 7` 天的闭环记录）
- 「高交易占比」（发帖 ≥ 3 且交易占比 `>= 80%`）
- 「高频出货」（近 30 天卖出 `>= 3` 次）
- 「高溢价挂单」（相对同 SKU 中位数平均高出 `>= 40` 元）
- 「常规活跃」（低特征等级且无上述标签）

### 6.3 自动预警规则 (`alerts`)
重算分析时按域（真实/演示分开）幂等批量 UPSERT 以下四类预警：
1. **`flip_loop`（同机低收高出记录）**：每条 `flip_pairs` 生成 1 条预警；估算价差 ≥ 100 元或持有 ≤ 7 天为 `high`，其余为 `medium`。
2. **`high_freq_trader`（高频出货监测）**：用户近 30 天卖出 ≥ 4 帖为 `high`，卖出 == 3 帖为 `medium`。
3. **`price_spike`（高溢价偏离挂单）**：具体 SKU 单条 `sell` 记录的 `net_premium_cny` 超过同 SKU 中位数 + 60 元（或相对中位数上浮 ≥ 50% 且差额 ≥ 40 元），`high`（差额 ≥ 120）或 `medium`。
4. **`bargain_drop`（低价漏油提醒）**：具体 SKU 单条 `sell` 记录的 `net_premium_cny` 低于同 SKU 中位数 - 40 元（或低于中位数 35% 且差额 ≥ 30 元），标记为 `low` / `medium` 机会提醒。

---

## 7. 管理后台、前端性能优化与生产安全架构

### 7.1 管理后台 (`/?tab=admin` 与 `/api/admin/*`)
- **AI 提纯配置**：支持启停开关、Base URL、Model、API Key（服务端仅返回脱敏掩码，支持留空保留旧密钥或显式清除）、超时秒数以及在线连通性测试（`POST /api/admin/settings/ai/test`）。
- **厂家与机型词典管理**：支持列表查看、新建/编辑/删除厂家与 SKU 规则、`merge`/`replace` 恢复默认词典；词典修改自动推进修订号并清理进程缓存。
- **运维操作与跨进程互斥保护**：支持一键触发 RSS 同步（`POST /api/sync`）、对历史帖子重新解析（`POST /api/admin/reparse`，词典并发变更时自动跳过陈旧写回）、加载/清空演示数据；运行占位与状态（`ops_state:sync` / `ops_state:reparse`）持久化至共享数据库 `app_settings` 表，在多 Uvicorn worker 之间原子防重（409）并通过 `/api/admin/ops/status` 一致查询。

### 7.2 生产安全与公开部署架构
1. **双引擎数据层与安全 DSN 构造**：
   - Docker Compose 生产环境默认使用 **PostgreSQL 16**（`POSTGRES_*` 独立参数经 `URL.create` 安全编码，支持特殊字符密码；带连接池与 `pool_pre_ping=True`）；日志中仅输出脱敏后的连接目标。
   - 本地开发与 pytest 单测默认无缝使用 **SQLite WAL**。
2. **物化评分表 (`trader_scores`) + Singleflight 只读 TTL 缓存**：
   - 采集完成后写入 `trader_scores` 表，公开接口配合 30s 只读内存 TTL 缓存（含 LRU 上限、Singleflight 防击穿、空结果不缓存）扛住高并发访问。
3. **统一管理员鉴权与免登录访客隔离 (`PUBLIC_MODE=1`)**：
   - 配置 `ADMIN_TOKEN` 后所有受保护管理接口与写接口（`/api/admin/*`、`/api/sync`、`/api/demo*`）一律校验定长 UTF-8 令牌（缺失/错误返回 401）；未配置 `ADMIN_TOKEN` 时公开模式一律 403 禁用写操作；仅 `GET /api/admin/auth/status` 作为登录页公开只读布尔探针例外（仅返回 `public_mode` / `admin_token_configured` / `authenticated`）。
   - 公开模式下访客个人「关注用户/机型」与「预警已读状态」独立保存在浏览器 `localStorage`，不写不泄露服务端全局表；同步错误对公网访客自动脱敏。
4. **静态资源与防穿越加固**：
   - 静态资源与 `/assets/*` 严格校验解析后真实路径位于 `frontend/dist` 及其严格子目录内，阻断路径穿越、同前缀逃逸与符号链接循环/外指；前端外链与 ECharts Tooltip 均做协议校验与 HTML 转义。
5. **前端首屏按需拆包**：
   - 路由与非首屏面板采用 `React.lazy` 代码分割，ECharts 采用按需模块化引入以压缩首屏体积。
6. **容器安全基线、统一日志与探活**：
   - `Dockerfile` 锁定 `ghcr.io/astral-sh/uv:0.13.9`，前端采用 `npm ci`、后端采用 `uv sync --frozen --no-dev`，安装 `tzdata` 并以非特权用户 `app` 运行（源码与 `.venv` 保持只读可执行，仅 `/app/backend/data` 可写）；
   - `docker-compose.yml` 共享单一 `vps-radar:local` 镜像，Web 默认绑定 `127.0.0.1:8000`；
   - `config.py` 提供 `configure_logging()` 与 `LOG_LEVEL` 统一日志配置；
   - Web 提供轻量 `GET /api/healthz`（`SELECT 1`，DB 故障返回结构化 503）；Worker 启动初始化前立即失效旧心跳，仅 `init_db` 成功后原子写入含 `pid` / `status="ok"` / 时间戳的结构化心跳文件，并提供 `python -m app.worker --healthcheck` 容器健康检查。

---

## 8. 启动与配置方法

### Docker Compose 公开部署
```bash
cp .env.example .env   # 修改 POSTGRES_PASSWORD，可选配置 ADMIN_TOKEN / DISPLAY_TIMEZONE / LOG_LEVEL
docker compose up -d --build
```
默认绑定 `127.0.0.1:8000`，配合 [Caddyfile.example](../../Caddyfile.example) 或 Nginx 即可挂域名开启 HTTPS。

### 本地单机启动（SQLite）
```bash
cp .env.example .env
./start.sh
```
默认访问 `http://127.0.0.1:8000`。


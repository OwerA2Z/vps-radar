# 服务模块与 API 接口动态开关 / 访问控制管理中心

## 1. 背景与目标

VPS Radar 同时支持本地免登模式（`PUBLIC_MODE=0`）与公网只读模式（`PUBLIC_MODE=1`）。随着功能演进，运维侧提出了三类核心诉求：

1. **按需停用/开放服务模块与单接口**：支持在管理后台热切换全站任意业务模块的启停及单 API 接口的公开/仅管理员/停用策略，无需修改代码或重启容器。
2. **解决 `PUBLIC_MODE=1` 下关注/已读写入恒返回 `403` 的痛点**：在严格保持默认向后兼容的前提下，允许管理员显式将关注与预警已读写入接口设为 `admin_only`（管理员写入服务端并读取服务端关注列表，匿名访客仍走浏览器本地存储）或 `public`。
3. **补齐 Docker Compose 基础设施环境变量透传**：将 `LLM_ALLOW_PRIVATE_URLS`、`LLM_ALLOW_INSECURE_HTTP`、`NOTIFY_ALLOW_PRIVATE_URLS`（默认值 `0`）与 `RSS_USE_SYSTEM_PROXY`（默认值 `auto`，保留既有本地代理策略兼容）透传至 `web` 与 `worker`。

---

## 2. 架构与两层粒度模型

### 2.1 两层策略模型

核心策略引擎位于 `backend/app/service_access.py`，通过 `ServiceAccessRoute(APIRoute)` 挂接于 FastAPI 路由层，直接基于已匹配的路由模板（`self.path`）和 HTTP 方法进行判定，从根源阻断 URL 编码或路径穿越绕过：

- **第一层：服务模块总开关（`modules`）**
  - **前台联动模块**：
    - `overview`（总览与预警，`frontend_tab="overview"`）
    - `trends`（行情与价格趋势，`frontend_tab="trends"`）
    - `traders`（倒手雷达榜，`frontend_tab="traders"`）
    - `timeline`（查人时间线，`frontend_tab="timeline"`）
    - `watchlist`（关注列表，`frontend_tab="watchlist"`）
    - `calculator`（残值计算器，`frontend_tab="calculator"`）
    - `digests`（行情简报，联动总览页简报卡片展示）
  - **运维与后台模块**：`sync_ops`、`demo`、`ai_parser`、`notify`、`vendor_catalog`
  - **核心受保护模块**：`core_system`（`protected=True`，永久锁定不可关闭、不可改策略）
  - **自动路由发现兜底**：启动时调用 `sync_discovered_routes(app)` 与 `app.routes` 自动对齐，未在静态注册表中声明的 `/api/*` 路由自动归入 `unclassified` 模块并按安全默认值（`/api/admin/*` 强制 `min_access="admin_only"`，其余默认 `public`）纳管。

- **第二层：单接口访问控制（`routes`）**
  - 以 `(method, path)` 唯一标识，支持三种模式：
    - `public`：公开免登访问
    - `admin_only`：仅已认证管理员可访问（支持 HttpOnly Session Cookie + CSRF 校验，或 `ADMIN_TOKEN`；本地无账号无令牌模式保持直通兼容）
    - `disabled`：临时停用，返回 HTTP `503` 及可读中文 `detail`
  - 若所属模块已关闭，则模块下全部非保护路由统一生效 `disabled`（返回 `503`）。
  - 对于原路由已挂载 `Depends(_require_admin)` 的接口，`ServiceAccessRoute` 自动识别并交由原依赖完成鉴权，避免重复鉴权造成防爆破计数翻倍。

### 2.2 持久化、原子事务、多 Worker 热同步与 Fail-Safe

- 复用现有 `app_settings` 表，新增两个配置键：
  - `service_access_policy`：JSON 覆盖字典（`modules`、`routes`、`updated_at`）
  - `service_access_revision`：单调递增修订号
- **事务内原子 Read-Modify-Write**：所有增量修改（`PATCH` 模块/路由）都在同一个 `get_write_conn(lock_id=ADVISORY_LOCK_ADMIN)` 写锁事务内完成“读取最新原记录 → 校验 → 合并修改 → `dialect_insert` 写回 + 递增 revision”，彻底杜绝并发 PATCH 丢失限制，并严格兼容 SQLite 与 PostgreSQL；写后更新进程内缓存并调用 `api_cache.clear()`。
- **单飞单调缓存与 `min_revision` 强一致刷新**：进程内所有缓存更新（读刷新、写提交、重置、损坏快照）均走唯一持锁入口 `_publish_cached_snapshot`，严格拒绝 `candidate.revision < existing.revision` 的迟到旧快照回退；同时 `GET /api/services/status` 与 `GET /api/watchlist` 支持可选 `min_revision` 查询参数，在多 Worker 写入后按需触发单飞直读一次 DB，前端同步维护已见最大 revision 并在必要时短重试。
- **已读状态跨 Worker 缓存一致性**：在 `app_settings` 维护 `alerts_read_revision` 并在已读写事务内原子递增，将其拼入服务端已读视图下的 `GET /api/overview` 与 `GET /api/alerts` 缓存键，确保多 Worker 之间立即可见。
- **Fail-Safe 与防静默覆写**：
  - 当数据库读取异常或 `service_access_policy` 的 JSON / 结构损坏时，读路径仅记录 `WARNING` 日志并安全回退内置默认策略，**严禁静默覆写数据库原记录**；
  - 增量写入（`PATCH`）在事务内检测到原记录损坏时，拒绝修改并返回 HTTP `409 Conflict`（原记录与 `revision` 保持不变），仅允许通过 `POST /api/admin/settings/services/reset`、`PUT` 全量覆盖或 CLI `reset-service-policy` 恢复。
- **严格请求体校验**：`PATCH` / `PUT` 模型统一开启 `ConfigDict(extra="forbid")`，并将 `enabled`、`access_mode`、`modules`、`routes` 设为必填（仅显式传 `"access_mode": null` 才还原单路由默认），漏字段或拼错字段一律返回 HTTP `422`，防止误解除已有访问限制。
- **导入防越权回显与关注页来源冲突防护**：`POST /api/watchlist/import` 在调用方不具备 `GET /api/watchlist` 读权限时不查询/不返回全局关注列表（返回 `items: []` 与 `items_redacted: true`）；前端 `WatchlistTab` 显式追踪实际加载来源 `loadedStorage`，当与策略预期存储源不一致时锁定写入并提示重新拉取，杜绝“读本地却写全局”的误覆盖风险。

---

## 3. 防锁死与防降级安全护栏

系统在前后端与运行时三层同时落实硬性护栏：

1. **防锁死硬保护（`protected=True`）**
   - `core_system` 模块及其全部路由（`GET /api/healthz`、`GET /api/health`、`GET /api/services/status`、全部 `/api/admin/auth/*`、全部 `/api/admin/settings/services*`）永久锁定。
   - `ServiceAccessRoute` 对静态受保护核心路由直接零查库短路放行；任何关闭该模块或修改其下路由策略的 API 请求一律返回 HTTP `422`；运行时执行层同样永久忽略针对受保护项的任何数据库覆盖。
2. **权限防降级硬约束（`min_access="admin_only"`）**
   - 全部 `/api/admin/*` 受保护管理接口，以及 `POST /api/sync`、`POST /api/demo/load`、`DELETE /api/demo`，强制 `min_access="admin_only"`。
   - 尝试将其修改为 `public` 一律返回 HTTP `422`（允许切换为 `disabled` 临时停用）；即便数据库记录被手工篡改，运行时也会强制钳制回 `admin_only` 且绝不跳过 `_require_admin`。
3. **静默身份探针不污染防爆破桶**
   - `GET /api/services/status` 使用静默管理员检测 `_is_request_admin_silent(request)`，在携带无效令牌或过期 Cookie 时仅返回 `is_admin: false`，绝不写入防爆破失败计数、绝不返回 `401`/`429`。

---

## 4. `PUBLIC_MODE=1` 关注与已读写入接口联动

涉及 5 个本地状态写入接口：
- `POST /api/alerts/{alert_id}/read`
- `POST /api/alerts/read-all`
- `POST /api/watchlist`
- `POST /api/watchlist/import`
- `DELETE /api/watchlist`

策略联动规则：

| 策略配置状态 | `PUBLIC_MODE=0` | `PUBLIC_MODE=1` |
| --- | --- | --- |
| 默认（未覆盖） | 允许写入服务端，`GET /api/watchlist` 返 `storage="server"` | 保持兼容：写接口返 `403`，`GET /api/watchlist` 返 `[]` + `storage="browser_local"` |
| 覆盖为 `admin_only` | 需管理员认证写入 | 管理员认证（Token 或 Session+CSRF）可写入服务端，`GET /api/watchlist` 对管理员返 `storage="server"`；匿名写返 `401`、读返 `browser_local` |
| 覆盖为 `public` | 允许写入服务端 | 允许公开写入服务端，`GET /api/watchlist` 返 `storage="server"` |
| 覆盖为 `disabled` | 返回 `503` | 返回 `503` |

---

## 5. 新增 API、CLI 与前端联动

### 5.1 新增 API 接口

- `GET /api/services/status`（公开只读，受保护，带 `Cache-Control: no-store`）：仅返回前台业务模块状态 `modules[id]`（不暴露后台运维模块详情），并附带 `is_admin`、`public_mode`、`revision` 与按调用方身份实时计算的结构化 `capabilities`（`watchlist`、`alerts_read`、`digest_card_visible`）。
- `GET /api/admin/settings/services`（管理员）：返回全站模块列表、全量纳管路由清单、摘要统计与 `revision`。
- `PUT /api/admin/settings/services`（管理员）：批量保存模块与路由访问策略（`modules`、`routes` 均必填，禁止未知字段）。
- `PATCH /api/admin/settings/services/modules/{module_id}`（管理员）：一键切换单个模块启停（原记录损坏时返回 `409 Conflict`）。
- `PATCH /api/admin/settings/services/routes`（管理员）：切换单个接口的 `public` / `admin_only` / `disabled` 或显式 `null`（还原默认；原记录损坏时返回 `409 Conflict`）。
- `POST /api/admin/settings/services/reset`（管理员）：一键恢复全部默认策略。

### 5.2 CLI 兜底重置命令

当出现误配置或数据库策略记录损坏时，可在宿主机或容器内执行：

```bash
python -m app.admin_cli reset-service-policy
```

该命令初始化数据库连接后直接重置 `service_access_policy` 并递增 `service_access_revision`，立即恢复全部服务模块与接口为系统默认策略。

### 5.3 前端管理中心与前台导航联动

- **管理后台**：`frontend/src/components/AdminServicesSection.tsx` 挂载于 `AdminTab` 的「服务开关与白名单」子页，提供统计概览条、模块总开关卡片网格、支持模块/状态/关键词筛选的 API 列表与三态分段切换器、受保护锁标与防降级禁用提示；全页面统一写操作互斥锁与单调加载序号，损坏状态自动锁定增量开关防误覆盖。
- **前台联动与首屏解耦**：`App.tsx` 以受保护核心接口 `GET /api/services/status` 初始化运行模式、导航可见性与 `capabilities`：
  - `GET /api/overview` 仅负责总览页自身数据与错误提示，即使总览返回普通 `503` 故障也不会阻塞 `?tab=trends`、`?tab=traders`、`?tab=admin` 等其他可用页面；
  - 顶部导航栏自动隐藏 `enabled === false` 的前台业务 Tab，「管理后台」永久可见；
  - 通过 URL `?tab=...` 访问被停用或仅限管理员的 Tab 时，展示清晰的状态提示卡片及「切换到可用页面」「前往管理后台」快捷入口；
  - `OverviewTab`、`WatchlistTab`、`TrendTab`、`TradersTab`、`UserTimelineTab` 全部解耦 `publicMode` 与本地/服务端存储，按 `capabilities.watchlist` 与 `capabilities.alerts_read` 精确切换服务端 API / `localStorage` 并分别控制增删导入/已读按钮态；
  - `OverviewTab` 的简报卡片精准跟随 `capabilities.digest_card_visible`（`GET /api/digests` 可用性）。

---

## 6. Docker Compose 环境变量透传修复

在 `docker-compose.yml` 的 `x-common-env` 中补齐了 4 个此前漏透传给 `web` 与 `worker` 容器的环境变量（出站安全开关默认保持 `0`，`RSS_USE_SYSTEM_PROXY` 保持 `auto` 以兼容既有本地代理策略）：

```yaml
LLM_ALLOW_PRIVATE_URLS: ${LLM_ALLOW_PRIVATE_URLS:-0}
LLM_ALLOW_INSECURE_HTTP: ${LLM_ALLOW_INSECURE_HTTP:-0}
NOTIFY_ALLOW_PRIVATE_URLS: ${NOTIFY_ALLOW_PRIVATE_URLS:-0}
RSS_USE_SYSTEM_PROXY: ${RSS_USE_SYSTEM_PROXY:-auto}
```

同步在 `.env.example` 中补齐了 `LLM_ALLOW_PRIVATE_URLS` 与 `LLM_ALLOW_INSECURE_HTTP` 的配置注释说明。

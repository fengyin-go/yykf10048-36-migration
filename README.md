# 租约调度网关

接收执行请求，按任务类型分配带过期时间的租约并核对抗体回执与超时回收。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 接收端点 | `endpoint` | 接收端点 | 端点地址、协议类型、认证方式 |
| 租约分配 | `lease` | 租约 | 租约编号、任务类型、分配时间 |
| 回执核验 | `callback` | 回执 | 回执编号、关联租约、回执状态 |
| 超时回收 | `timeout` | 超时回收 | 租约编号、超时时长、回收时间 |
| 队列管理 | `queue` | 队列 | 队列名称、最大长度、当前积压 |
| 重试策略 | `retry` | 重试策略 | 策略名称、最大次数、退避间隔 |
| 流量控制 | `throttle` | 流量控制 | 控制名称、窗口时长、请求上限 |
| 执行器状态 | `worker` | 执行器 | 执行器编号、运行状态、当前任务 |
| 路由规则 | `routing` | 路由规则 | 规则名称、匹配条件、目标队列 |
| 审计日志 | `audit` | 审计日志 | 事件时间、事件类型、租约编号 |
| 黑名单 | `blacklist` | 黑名单 | 来源标识、封禁原因、封禁时间 |
| 配额配置 | `quota` | 配额 | 配额名称、周期类型、最大调用 |
| 定时任务 | `schedule` | 定时任务 | 任务名称、cron表达式、上次执行 |
| 依赖检查 | `dependency` | 依赖检查 | 检查名称、前置任务、超时阈值 |
| 优雅停服 | `drain` | 优雅停服 | 停服时间、排空窗口、未完成任务 |
| 告警规则 | `alert` | 告警规则 | 规则名称、监控指标、告警阈值 |
| 检查点 | `checkpoint` | 检查点 | 检查点名称、快照时间、恢复位置 |
| 死信队列 | `deadletter` | 死信 | 死信编号、原始队列、失败原因 |
| 命名空间 | `namespace` | 命名空间 | 空间名称、隔离级别、资源限制 |
| 熔断规则 | `circuit` | 熔断规则 | 规则名称、失败阈值、半开探测 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 回执受理 v1/v2 迁移

新版执行器上线期间，回执受理新旧协议并存，受理与实际交接严格分离。代码位于
`app/services/receipt.py` 与 `app/routers/receipt.py`，状态落在三张迁移表
（`receipt_acceptance` 受理凭据、`delivery_fact` 执行端交付事实、`lease_round` 租约轮次）
并回写通用 `callback` 回执清单。

| 端点 | 用途 |
| --- | --- |
| `POST /api/callback` | 旧协议受理，成功/失败字段仍为 `ok` / `message`，兼容中文与 `{values:{}}` 字段 |
| `POST /api/callback/v2/receipts` | v2 受理，与旧接口产生同一受理凭据，返回 `trace`（原回执编号 ↔ 实际采用轮次） |
| `GET /api/callback/v2/receipts/{accept_no}` | 按受理编号查凭据与交接状态 |
| `POST /api/callback/v2/executor/delivery` | 独立执行端上报交付事实（是否交付、能否重送只以执行端为准） |
| `POST /api/callback/v2/acceptances/{accept_no}/handover` | 凭原受理号继续交接 |
| `POST /api/callback/v2/leases/{lease_no}/next` | 查实上一轮交接后发下一份租约 |
| `GET /api/callback/v2/acceptances/{accept_no}/compat` | 兼容查询：原确认与实际交付两笔事实 |

契约要点：

- **同一受理凭据**：旧接口与 v2 对同一原回执编号给出相同 `受理编号`（`ACCP-{回执编号}`）。
- **受理 ≠ 交接**：受理只代表网关收下回执；是否已交付、能否重新提交只能由独立执行端核实。
- **跨版本幂等**：同一有效回执重复提交只记一次结案，重复提交返回原受理并在 `提交历史` 留痕。
- **轮次顺序**：上一轮未完成交接不得开新轮次、不得发下一份租约；交接以执行端交付事实为准。
- **C36（交付后清理断线）**：新版重送核实原交付即结案，不要求执行端再交付一次，随后可发下一份租约。
- **C37（受理但未交付）**：执行端证实未交付后原接收资格失效，仍可凭原受理号继续交接；
  兼容查询同时保留「原确认」与「实际交付」两笔事实。

# Aster service API

## Electron desktop workbench

The `desktop_workbench_v1` capability is advertised by `GET /health` and `GET /capabilities`. Electron loads the HTML and compiled frontend from its installed resources. The Runtime serves the authenticated loopback API. Its root and `/assets/` paths do not serve the workbench.

The local launcher requests a one-time ticket with bearer authentication at `POST /ui/tickets`. The Electron main process redeems it at `POST /ui/auth` in its own session before loading the workbench. The renderer uses an HttpOnly session cookie and `X-Aster-UI: 1`. Mutating cookie requests require the exact local origin. `GET /ui/bootstrap` returns startup information and `POST /ui/logout` ends the session.

This page covers command isolation, supervised subagents, and Feishu diagnostics and group task sources.

## Authentication

CLI/API clients use `Authorization: Bearer <local token>`. The token is generated
in `<data_dir>/.api-token` and is separate from provider credentials. The service
binds to loopback and validates Host and any supplied Origin. Cookie clients
must send `X-Aster-UI: 1`; POST and PATCH requests also require the exact same Origin.
Bearer clients need no browser Origin header, but any supplied Origin must be
allowed. The diagnostic endpoint is an authenticated local-operator action.

## Windows 命令沙箱

`GET /capabilities` 提供 `command_sandbox_v1` 时，`POST /sessions/{id}/runs` 可传
`sandbox_mode`，取值为 `read-only` 或 `workspace-write`。显式选择会关闭本轮命令联网，
只能收紧现有权限。省略该字段时沿用当前有效配置。

`GET /management` 返回全局 `sandbox`、`sandbox_status` 和 `revision`。修改全局模式使用
`PATCH /management`，传入 `expected_revision` 和 `sandbox`。切换到完全访问还需传
顶层布尔值 `confirm_full_access: true`。详见[命令沙箱](windows-sandbox.md)。

服务提供 `sandbox_profiles_v1` 时，管理接口的 `sandbox.profiles` 是以名称为键的目录方案表，
每项可含 `read_only`、`read_write`、`deny` 三个目录数组。`sandbox.profile` 指定当前名称。
切换时传入读取到的完整方案表和新名称，停用时保留表并省略名称，清空时传 `profiles: {}`。
Agent、项目和运行请求不能定义或选择方案。单轮 `sandbox_mode` 只能继续收紧权限。

### 文件差异、应用与恢复

能力 `workspace_changes_v1` 允许已认证的本机用户查看和处理文件记录。它不向模型注册工具。
`GET /sessions/{id}` 中的 `change_runs` 列出有变更或检查点提示的本会话运行 ID。

| 请求 | 用途 |
|---|---|
| `GET /runs/{id}/changes` | 返回 `run_id`、`revision`、`changes` 和 `warnings`。列表不含文件正文 |
| `GET /runs/{id}/changes/{change_id}` | 返回指定项、当前 `revision`、`diff`、`binary` 和 `truncated`。文本差异只按纯文本展示 |
| `POST /runs/{id}/changes/apply` | 将审查过的独立副本提案应用到原项目 |
| `POST /runs/{id}/changes/restore` | 按所选检查点撤销本轮项目修改，可能会删除新增文件 |

列表项包含 `id`、`path`、`kind`（`added`、`modified` 或 `deleted`）、`action`、`state`、
`before_size`、`after_size`，有来源时还含 `worker_id` 和可选的 `worker_title`。路径仅用于展示。操作体只传
`{"revision":"<列表返回的版本>","change_ids":["<所选变更 ID>"]}`。一次只能提交同一操作下、
状态为 `ready` 的不同文件。两个 Worker 对同一个文件的提案只能选一个。

两个写入接口均要求明确的人工确认，成功响应为更新后的列表。权限、原文件、任务状态或
检查点可能在等待期间改变。收到 403 或 409 后重新读取并审查。连接中断或出现 `unknown` 时先核对
执行记录和实际文件，多文件操作可能已经部分完成。不能自动重发。原始对话保持不变。

## 本轮子智能体

`GET /capabilities` 返回 `subagents_v1` 时，普通交互对话的 `POST /sessions/{id}/runs`
可传 `subagents`。省略或 `"off"` 沿用普通对话，`"review"` 仅分配本地只读任务，
`"work"` 可按原权限分配执行任务。支持 `subagent_workflows_v2` 的服务还接受
`"auto"`，由主智能体依照原权限直接完成或委派只读任务。服务返回 `subagent_workflows_v3` 时，
`"auto"` 也可提议 `worker`，默认仍为 `reader`。选项只作用于此次请求。无人值守、侧边聊天和
Worker 会话不能启用，运行中向 `/messages` 补充内容也不能切换模式。

仅在启用且支持 `subagent_workflows_v2` 时传 `subagent_options`。各字段均可省略。

| 字段 | 约束 |
|---|---|
| `edit_plan` | 布尔值。开启后要求每批分工审批，允许修改本批完整方案 |
| `verify` | 布尔值。每批 1 至 4 项，另加 1 名后置只读复核员，占用工单人数和本轮预算 |
| `workspace_strategy` | 要求 `isolated_workspaces_v1`。默认 `shared`，`isolated` 让可写执行者在独立副本工作。只读角色不获得写入权限 |
| `profiles` | 最多 16 个当前可用角色 ID。提交时固定指令和同提供商内的模型选择 |
| `share_attachments` | 最多 20 个 ID，必须是本轮 `attachments` 的子集。任务实际接收的 ID 还须列入分工 |
| `followup` | `{run_id,worker_id}` 指向同一会话内已结束且无未决影响的一项。只允许 `review` 或 `work` 开启一项新工作 |

`GET /runs/{id}` 返回本轮模式、可见选项和 `subagent_ticket`，未建单时工单为 `null`。
启用分工的运行在有快照时提供 `subagent_sandbox`，说明子任务的沙箱上限。
子任务详情的 `workers[].sandbox` 来自实际执行快照，包含模式和命令联网状态。
只读上限不允许声明必需写入。对编辑后的方案，校验失败时可以在原审批仍有效期间更正。
从 `subagent_ticket.workers[].pending_requests` 获取子任务待办，沿用批准和回答接口。
可编辑审批在 `POST /approvals/{id}/decision` 上提交 `{approved:true,subagent_plan:{title,goal,workers}}`。
每项要求 `title`、`goal`，可选 `role`（默认 `reader`）、`profile`、`weight`（1 至 100 的整数）、
`attachments`、`required_reads`、`required_writes`。两组文件分别最多 24 条，路径相对原工作区。
执行角色才可声明写入。不同子任务不得声明同一输出。分工审批不替代后续操作的批准。

在 `subagent_workflows_v3` 下，主智能体可在本批成功后再次单独调用 `task_delegate`。
每次使用新调用 ID 和独立的审批及执行记录，沿用同一工单、请求预算和截止时间。
追加方案只包含新增成员。分工审批的 `payload.batch` 从 1 开始，`remaining_workers`
包含本批复核员的名额，`verify` 表示是否预留该名额。定向跟进和手动恢复不开放追加。

`GET /runs/{id}` 的 `subagent_ticket` 和 `GET /runs/{id}/subagents` 均提供
`batch_count`、`workers[].batch` 与 `peer_messages[]`。同级消息记录含
`id`、`from_worker_id`、`to_worker_id`、`text` 和 `created_at`（Unix 秒）。
消息由受限工具 `subagent_message` 接受 `{to_worker_id,text}`，发送者由运行绑定确定。
正文是未受信任的纯文本，最多 500 字。仅确认发送，不代表已读。消息不会启动新运行。

分工详情 `GET /runs/{id}/subagents` 还提供以下面板数据。兼容旧服务的客户端应允许字段缺失。

| 字段 | 范围 |
|---|---|
| `worker_usage` | 当次工单所有子任务和复核员合计，含 `model_requests`、`tool_calls`、`input_tokens`、`output_tokens` 和 `cost_estimate`。不计父运行。缺失的计数为 `null`，价格缺失、币种或计价版本不同则费用状态为 `unknown` |
| `workers[].activity` | 最多最近 24 条关键事件，按事件 ID 递增。每项含 `event_id`、`at`（Unix 秒）和 `type`，按类型可带工具名 `name`、`duration_ms`、`is_error`、`outcome` 或运行 `status`。任务是否完成以 `workers[].state` 为准 |
| `workers[].activity_truncated` | 有更早的关键事件时为 `true`。无运行或已删除的成员返回空活动列表 |

面板读取只查询已有记录。轻量运行接口不包含上述详情，活动摘要不返回工具参数、请求头、消息正文或原始输出。

| 接口 | 用途 |
|---|---|
| `GET /subagents/profiles` | 读取全局角色及独立的 `revision` |
| `PATCH /subagents/profiles` | 传 `{expected_revision,profiles}` 替换全部自定义角色，最多 64 个。每项包含 `id,name,description,instructions,role`，可选 `model,reasoning_effort`。内置项不参与提交 |
| `GET /runs/{id}/subagents` | 读取工单、各项状态、回执摘要、缺口、成果、耗时和控制权限。支持 `subagent_details_v1` 的服务提供此接口 |
| `POST /runs/{id}/subagents/{worker_id}/steer` | 提交 `{text,request_id,expected_revision}`，向仍在执行的该项补充指令。相同 ID 与相同内容去重 |
| `POST /runs/{id}/subagents/{worker_id}/cancel` | 提交 `{expected_revision}`，仅停止该项 |

单项操作使用详情最新的 `revision`。它随人工控制变化，自动进度仍发出 `task.updated` 事件。
冲突时重新核对当前目标和权限。人工核验未知操作时，在 `POST /executions/{id}/reconcile`
的实际结果和证据之外，传 `supervision:{parent_run_id,worker_id,run_id}` 核对主轮次、子项及子运行。

`GET /runs/{id}/performance` 的 `subagent_summary` 单列整组请求、输入输出 token 和估算费用，
`subagent_workers` 给出逐项用量和耗时，`subagent_wall_seconds` 给出整组历时。
原用量字段仍只统计父运行。调用示例、权限和恢复条件见[子智能体](subagents.md)。

## 人工核验

运行返回 `requires_reconciliation: true` 时，先核实文件、外部服务或操作日志中的实际变化。
确认后调用 `POST /executions/{id}/reconcile`，填写实际结果 `content`、核验依据 `evidence`，
操作失败或未发生时附加 `is_error: true`。工作台从分工详情登记时还须提供对应的 `supervision`。
登记只补记证据，不重放原操作，不能把未完成的工作改成已完成。

## Feishu CLI diagnostics (0.1.13)

Capability `feishu_cli_status_v1` adds explicit `POST /feishu/check` on the
existing Bearer or UI-cookie boundary. Cookie requests require `X-Aster-UI: 1`
and exact same Origin. It is not a public health endpoint; clients discover the
capability instead of guessing from the version.

| Request | Behavior |
|---|---|
| No body, `{}`, or `{"verify_business":false}` | Runs only the managed native CLI's fixed local `auth status` diagnostic |
| `{"verify_business":true}` | Also performs one fixed `calendar +agenda` read with `identity=user` in this daemon's execution context |

`verify_business` is a strict boolean, default false. Additional body fields,
non-boolean values and all query parameters return 422. No caller-supplied argv,
executable, environment, profile, identity or business target is accepted. The
check never starts a model, creates a session/run or writes Runtime database,
configuration or provider credentials. The optional business probe is a real network
read; it cannot send messages or modify cloud documents.

The response is a bounded diagnostic projection:

| Field | Meaning |
|---|---|
| `cli_installed`, `app_configured` | Boolean installation/application status |
| `user` | `available`, nullable `token_status`, nullable `scope_count`, and `scopes` names |
| `bot` | `available` and nullable `token_status` |
| `account_fingerprint`, `user_binding_fingerprint` | Optional anonymous 16-hex SHA256 prefixes for comparing bindings; no raw account IDs |
| `windows_registry` | `supported`, nullable `key_exists` and `value_count`; only fixed HKCU `lark-cli` key metadata is queried, never value names or credential values |
| `diagnostic_only`, `business_access_verified` | Safe diagnostic output marker; business verification is false unless the fixed real user read succeeds |
| `business_probe` | Present when requested: `attempted`, `success`, with optional bounded `error_type`, `error_subtype`, integer `error_code` |
| `is_error`, `outcome`, optional `error_type` / `error_subtype` | Check result and safe failure categories |

HTTP 200 means the requested check completed without a diagnostic error. Local
`ready` or a successful local-only check does not prove business access; inspect
`business_access_verified`. Failed diagnostics/probes return 503 with safe
categories, without calendar content, IDs, secrets, raw CLI output or recovery
URLs. The adapter never responds to an auth failure by switching `user` to `bot`,
initiating OAuth/login or retrying under another identity. The model tool permits only exact
`argv=["auth","status"]` as a read-only management exception; login/config remain
human setup. See [Feishu usage](feishu-cli.md).

## Feishu group task sources (0.1.20)

Capability `feishu_task_sources_v1` enables the Workbench’s Feishu management page.
The application owns the native CLI event subscription. Incoming group messages
enter the shared task triage and Worker pipeline through their verified app,
group, sender and mention metadata. [Feishu task source setup](feishu-task-sources.md)

| Method and path | Result |
| --- | --- |
| `POST /feishu/discover` | Verify the current bot and list joined groups through read-only Feishu calls |
| `GET /feishu/sources` | List local sources, optionally filtered by `source_session_id` |
| `POST /feishu/sources` | Create a disabled source with `source_session_id`, `chat_id`, optional `name`, `allowed_senders` and `required_keywords` |
| `GET /feishu/sources/{id}` | Read a source and its connection status |
| `PATCH /feishu/sources/{id}` | Edit `name`, `allowed_senders`, `required_keywords` or `enabled` using `expected_revision` |
| `GET /feishu/sources/{id}/events` | Read newest-first receipts with `limit` and optional `before` pagination |
| `GET /feishu/sources/{id}/tickets` | Read linked local task tickets |

These routes use the existing local Runtime authentication. Management GETs
read local state. A source retains its verified application and target group
binding. The native event consumer supplies events to the Runtime, and SQLite
ties each accepted receipt to its task and authorization. A ticket includes a
bounded `feishu` origin projection for navigation and authorization state.
The shared `/tasks/triage/settings` endpoint controls the classification model.

# Windows 命令沙箱

在「我的工作空间 → 设置 → 工具权限 → 命令沙箱」查看本机检测结果。默认选择**工作区写入**，关闭「允许命令出站联网」。要检查陌生项目，可以选**只读**，然后点「保存工具权限」。

审批卡显示这次操作的沙箱范围。批准一次操作仍受该范围、工具权限和当前 Skill 限制。工作区里获准的写入会**直接修改本机文件**，没有自动回滚或合并步骤。需要保留原件时，请在独立副本中工作。

## 选模式

| 模式 | 工作区 | 普通命令的网络 | 适合的工作 |
| --- | --- | --- | --- |
| `read-only` 只读 | 允许读取，禁止文件工具和命令修改项目 | 默认关闭，可单独允许出站 | 查资料、审查代码 |
| `workspace-write` 工作区写入 | 可读写获准目录中的普通文件 | 默认关闭，可单独允许出站 | 写代码、运行测试、生成文件 |
| `danger-full-access` 完全访问 | 命令直接使用当前 Windows 账户权限，可访问工作区外的文件和凭据 | 使用宿主网络，无法通过此开关禁网 | 经过人工确认、确实需要宿主环境的任务 |

**完全访问是全局高风险设置。** 在工作台切换时须勾选风险确认，并保存。信任对话内容并不能保证仓库脚本、依赖或外部消息安全。运行 WSL 需要有人值守的完全访问模式，并显式指定发行版和 Linux 绝对工作目录。用完请恢复受限模式。完全访问时内置文件工具仍有自身的工作区限制。

受限命令通过随 Aster 分发的 Microsoft MXC 1.2.0 ProcessContainer 启动。一次 `shell_exec` 或 `process_exec` 对应一个受限进程树和独立临时目录。连续命令可以看到已保存的工作区文件，不能依靠上一次的环境变量、后台进程或临时目录继续工作。只读模式也允许写入专用临时目录，Runtime 仍保存对话、执行记录和登记的产物。

### Worker 和子智能体

Worker、子智能体和无人值守运行最多使用工作区写入，普通命令始终禁网。来源策略更严时继续收紧。只读 Worker 的工具角色另有限制，不能借沙箱运行 Shell。GitHub、飞书来源的任务也遵守这些限制。

普通工单和可写子任务的起始目录为 `<工作区>/.aster/work/<工单>/<Worker>`。新建的只读子任务使用 Runtime 单独分配的空目录，审查时不在项目里创建工作目录。每项只能使用自己的专属目录，不能访问其他 Worker 的目录。**不同 Worker 可能读写同一份获准的项目文件。** 分工时明确每个人负责的路径。一次工单不会自动给每个 Worker 复制仓库或分配虚拟机。

## 配置和升级

已有配置没有 `sandbox` 字段时，新 Runtime 默认执行工作区写入并禁用命令联网。升级前能运行的 WSL、依赖宿主环境变量的脚本、非标准位置的程序、需要联网的安装命令可能停止工作。请先检查工作目录、所需工具和网络范围。旧 Runtime 未提供这项保护。升级后请重启后台服务，并确认设置页显示 MXC 检测结果。

可将下列内容合入全局 `<data_dir>/config.yaml`。已有 `sandbox` 段时修改原段，保留其他配置。

```yaml
sandbox:
  mode: workspace-write
  network_access: false
```

全局配置决定权限上限。Agent、项目和单次请求只能收紧。设置变更不会修改已有运行快照。旧运行等待批准时，如果权限被收回，即使之后批准，也可能需要重新发起任务。更改设置不会撤销已经完成的文件写入。

使用命令行时，可以为这次调用的每一轮明确禁用命令联网，并限制最高访问模式。以下示例会发起正常模型请求，可能产生费用。

```powershell
aster run --sandbox read-only --cwd (Get-Location).Path '检查项目结构并说明主要模块'
```

`--sandbox` 仅接受 `read-only` 和 `workspace-write`。不传时沿用当前有效设置。向已有对话补充消息不能放宽正在运行的策略。

### 本机 API

- 认证后调用 `GET /capabilities`，检查 `command_sandbox_v1`。后端缺少该能力时请先升级，避免把依赖沙箱的请求提交给旧版本。
- 向 `POST /sessions/{id}/runs` 提交 `{"text":"检查项目结构","sandbox_mode":"read-only"}` 可限制本轮执行。可选值和禁网行为与命令行一致。省略表示沿用设置，不能传 `null`、完全访问或网络授权。
- `GET /management` 返回全局 `sandbox`、离线检测 `sandbox_status` 和设置版本 `revision`。`PATCH /management` 修改全局设置时要传当前 `expected_revision` 和 `sandbox` 对象。切换到完全访问还须在请求顶层传 `confirm_full_access: true`。版本冲突时重新读取并核对更改。详见[服务接口](service-api.md)。

## 保护范围

### 文件和程序

默认只把会话工作区作为项目根。若指定了 `allowed_roots`，请仅授权确有需要的本地目录，并让工作目录位于授权范围内。避免使用卷根、用户主目录、UNC、设备路径、目录联接和其他路径别名。Runtime 根目录不能作为工作区，默认的 `<data_dir>/workspace` 可以使用。运行时的配置、凭据和历史记录不随工作区一并授权。

受限模式保护获准根、来源项目和 Worker 目录下的 `.aster`、`.env`、`credentials.yaml`、`.ssh` 等敏感路径，限制修改 `AGENTS.md`、`.git`、当前 Python 和 Aster 包。宿主文件工具还会逐个检查路径，递归搜索时跳过受保护项。已登记附件与产物可按当前会话的精确文件权限读取，不会因此开放其相邻目录。受限文档和图像解析使用单独的离线进程，只授予指定输入、必要运行库、临时目录及本次渲染的输出目录。

**请将密钥和无关资料移出授权目录。** 启动命令前不会递归扫描整棵项目树。未知文件名、深层嵌套的另一个仓库、已有硬链接别名或并发替换的路径都可能超出按路径防护的范围。Windows 也可能通过系统 ACL 向应用提供隐式读取权限。受限进程仍能使用必要的系统文件和受信工具安装目录。参见 [MXC 文件访问说明](https://github.com/microsoft/mxc/blob/v1.2.0/docs/backends/process-container/filesystem.md)和[嵌套授权规则](https://github.com/microsoft/mxc/blob/v1.2.0/docs/schema.md#filesystem-policy)。

受限命令使用精简环境，不继承完整宿主 `PATH`、代理变量、Skill 密钥或模型凭据。支持系统 Windows PowerShell、受信安装的 PowerShell 7、当前 Python 以及标准安装位置的 Git 和 Node.js。工作区内的 `.exe` 可以按现有权限运行，指定可执行文件不会增加其父目录的访问权限。临时变量使用普通名称，避免覆盖 `PATH`、`HOME`、`TEMP` 和安全相关变量。不要将秘密写入参数、环境值或命令输出。

Git 元数据只读。普通本地仓库及部分 GitHub 克隆仓库可在命令沙箱中离线运行 `git status` 和 `git log`。只有通过逐行校验并保持只读锁的简短 `.git/config` 才对命令可见，工作区进程也能读到其中的仓库名和地址。允许的配置包括 Git 初始化生成的常规 `[core]` 项、单个 `origin` 的标准抓取规则，以及可选的 `main` 或 `master` 同名分支跟踪设置。地址仅接受无凭据的 `https://github.com/组织/仓库`（可以带 `.git`）或 `git@github.com:组织/仓库.git`，组织和仓库名限安全的 ASCII 字符。

含用户凭据、疑似令牌、额外选项、注释、其他站点、其他分支或非标准格式的配置会被保护，此时 Git 查询可能失败。可用文件工具检查源码，或使用不带敏感配置的独立副本。不要为排查问题复制带凭据的配置。链接工作树中的 `.git` 文件不会授权外部仓库目录。

### 网络、界面与扩展

受限模式打开联网只允许普通命令出站访问，仍禁止入站连接和宿主回环访问。该设置没有按域名逐项审核的功能。联网程序可能发送它能读到的项目内容。为兼容 PowerShell，进程保留 Win32k，限制跨进程窗口句柄、全局原子表、剪贴板、输入注入和系统桌面控制。需要更强的隔离来运行来源不明的程序时，应使用单独的虚拟机。

模型请求、HTTP、浏览器及其用户登录状态、飞书、GitHub、MCP 和 Hooks 各自遵守原有配置和审批。命令禁网不会阻断这些通道。宿主 Hooks 和本地 MCP 服务仍可执行本机程序。只启用可信的全局 Hooks 和全局或 Agent 管理的 MCP 服务，项目或单次请求不能自行加入宿主程序。只读工作区不等于禁止外部服务写入。

在支持诊断上报的 Windows 环境中，MXC 会收集必要的诊断数据并发送给 Microsoft，涉及启动、结束、错误分类和进程退出。命令禁网、关闭可选遥测及未选择加入都不会关闭这些必要事件。参见 [MXC 诊断数据声明](https://github.com/microsoft/mxc/blob/v1.2.0/docs/telemetry.md)和 [Microsoft 隐私声明](https://privacy.microsoft.com/privacystatement)。

## 检查与排错

1. **显示暂不可用。** 当前组件面向 Windows 11 x64 和 x64 Python。安装 Windows 累积更新，检查 [MXC 1.2.0 进程隔离版本要求](https://github.com/microsoft/mxc/blob/v1.2.0/docs/backends/process-container/os-version-support.md)与 Aster 安装。离线检测确认本机基础能力，每次启动还会验证实际策略。无法落实时停止受限操作，不自动回退到宿主。
2. **程序或目录不可用。** 核对程序安装位置、项目目录是否存在、路径是否经过联接以及环境变量是否受限。若上级目录被拒绝，PowerShell 可能显示临时的 `Aster:\` 驱动器，它只指向当前工作目录。请使用工作目录内的相对文件名。
3. **命令已启动，结果未知。** 超时或取消后可能已留下部分修改。先核对文件和外部操作记录，再按运行界面进行核验。不能假定未执行，也不要自动重跑。

在已安装开发依赖的源码目录，可用下列命令验证。第一条只检查本机沙箱能力。测试使用临时数据和本机回环监听器，无需模型密钥或外网。查看跳过项以确认实际运行了 Windows 集成测试。

```powershell
.\.venv\Scripts\python.exe -I -c "from aster.sandbox import sandbox_status; print(sandbox_status())"
.\.venv\Scripts\python.exe -m pytest -q -rs tests/test_sandbox_paths.py tests/test_sandbox_launch.py tests/test_sandbox_parsers.py
```

已有 CLI 的用户也可运行 `aster doctor --json`，查看 `checks.sandbox`。该命令还会检查其他本机依赖，诊断结果可包含本地路径，分享前请先检查。

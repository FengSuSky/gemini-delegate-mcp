# gemini-delegate

把本机安装的 **Claude Code CLI（`claude`）** 接入 **Gemini Mac App** 的本地 MCP 服务。Gemini 负责拆解、调度与验收，短命令在本机同步快速执行，长编码任务则交由后台脱离进程调用 `claude -p` 异步运行，并支持进度轮询、会话续接与 Git Worktree 隔离。

- **零外部脚本依赖**：直接管理 MCP 协议、安全护栏、任务生命周期与 `claude` CLI 调用。
- **可控的安全护栏**：目录白名单、角色权限、全局并发上限、同工作树互斥锁与进程组超时保护。
- **突破客户端 30s 超时**：任务状态持久化在 `tasks/<task_id>/`，即使重启 MCP 服务也能继续查询或续接。
- **原生兼容第三方端点**：不修改你现有的配置，模型映射与端点仍沿用 `~/.claude/settings.json` 中的 `env`。

## 工作原理

```mermaid
flowchart LR
    G["Gemini Mac App"] -->|"MCP 工具调用"| S["gemini-delegate (护栏校验)"]
    S -->|"local_exec (<=20s 同步)"| L["本机短命令执行"]
    S -->|"delegate_start (后台脱离)"| W["claude -p 任务进程"]
    W -.->|"可选 worktree=true"| WT["独立 detached git worktree"]
    W -->|"写入状态与流式事件"| ST["tasks/<task_id>/"]
    G -->|"delegate_check 轮询进度"| ST
    G -->|"needs_input / 超时 -> resume_task"| W
```

- **快路径（`local_exec`）**：适合 `ls`、`git status`、`git push` 等短命令，或当沙盒工具因凭证、权限限制失败时直接在本机执行。
- **慢路径（`delegate_start` + `delegate_check`）**：适合需要读写代码、跑全量测试或多轮工具调用的任务，执行完毕后自动附带结构化 Git `changes` 摘要。

## 快速开始

**前置要求**：macOS、Python ≥ 3.11，以及已安装并完成登录的 Claude Code CLI（终端运行 `claude --version` 可正常输出）。

### 1. 安装与初始化

```bash
cd ~/work/gemini-delegate-mcp
python3 -m venv .venv
.venv/bin/python -m pip install -e .
cp config.example.json config.json
```

编辑 `config.json` 中的 `allowed_dirs`（建议只放 Git 仓库，改坏了方便回退）：

```json
"allowed_dirs": ["/Users/you/work/some-repo"]
```

运行自检命令，验证 `claude` 可用性、角色解析以及 `~/.claude/settings.json` 端点映射：

```bash
~/work/gemini-delegate-mcp/.venv/bin/python ~/work/gemini-delegate-mcp/server.py --check-config
```

### 2. 接入 Gemini App

打开 **Gemini Mac App → 设置 → Connectors → 自定义应用 → 添加**，按以下内容填写：

| 字段 | 填写内容 |
|---|---|
| 名称 | `gemini-delegate` |
| 命令 | `/Users/you/work/gemini-delegate-mcp/.venv/bin/python` |
| 参数 | `/Users/you/work/gemini-delegate-mcp/server.py` |
| 完全访问文件（Allow full file access） | **勾选**（否则添加时可能直接校验失败） |

完成后还需注意两件事：
1. 将上面配置的仓库目录同步添加为 Gemini 的 **Connected folder**，确保 Gemini 自身工具也能读写该目录。
2. 首次在对话中触发任务时，允许 Gemini 联网（Claude Code 需要访问模型端点）。

### 3. 首次验证

在 Gemini 新建任务并挂载目标目录，按顺序测试：
1. 让 Gemini 列出目录文件，确认其自身文件视图正常。
2. 让 Gemini“只读地看一下这个项目的结构，不要改任何文件”，确认弹窗放行后能正常返回结果。
3. 使用 `delegate_list` 查看刚才的任务，确认状态为 `done`。

如需在本地脱离 Gemini 直接跑通端到端链路（会消耗真实模型额度）：

```bash
~/work/gemini-delegate-mcp/.venv/bin/python ~/work/gemini-delegate-mcp/tests/e2e_real.py ~/work/some-empty-dir
```

## 提供的工具

| 工具 | 作用 |
|---|---|
| `local_exec` | 同步执行一条短命令（默认 15s、上限 20s），返回退出码及截断后的 stdout / stderr |
| `delegate_start` | 派发简报给本地 `claude` 后台执行，立即返回 `task_id`；支持 `worktree=true` 创建隔离工作树，支持 `resume_task` 续接会话 |
| `delegate_check` | 阻塞等待最多 20s（默认 15s）并查询实时进度；任务结束时返回 Git `changes` 摘要与下一步动作建议 |
| `delegate_list` | 列出最近的任务记录（默认 10 条，最多 50 条） |
| `delegate_cancel` | 立即终止运行中的任务及整个子进程组，释放目录锁并汇报已产生的改动 |

<details>
<summary>异步轮询与会话续接流程（协议细节）</summary>

```mermaid
sequenceDiagram
    participant G as Gemini
    participant M as gemini-delegate
    participant C as "claude -p (后台)"

    G->>M: delegate_start(brief, cwd)
    M-->>G: 返回 task_id
    loop action_required == keep_polling
        G->>M: delegate_check(task_id, wait_seconds=15)
        M-->>G: 解析 out.json.events.jsonl 返回进度
    end
    alt action_required == respond_or_escalate
        Note over G: 若上下文已能安全作答，直接续接会话
        G->>M: delegate_start(resume_task=task_id, brief="回答或指引")
    else action_required == verify_and_report
        G->>G: 核对 changes 后向用户汇报
    end
```

`delegate_check` 会根据运行状态和 agent 结尾输出（`STATUS: done / partial / blocked / needs_input`）返回 `action_required`：
- `keep_polling`：任务仍在运行，继续调用 `delegate_check`，不要提前结束回合。
- `respond_or_escalate`：遇到 `needs_input` / `blocked` / `partial` 或权限拒绝；非高风险情况由 Gemini 直接通过 `resume_task` 续接作答，高风险或缺失信息再询问用户。
- `resume_or_report`：任务超时，可按需用 `resume_task` 延长超时继续，或向用户汇报。
- `verify_and_report`：正常完成，核对 `changes` 后交付用户。
- `report_to_user`：任务处于 `failed` / `cancelled` / `lost`，直接说明原因。

</details>

## 安全边界与权限模式

接入服务并授予完整文件访问与联网权限后，约束执行行为的是本服务的白名单规则：

- **目录白名单**：`cwd` 经符号链接解析后必须落在 `allowed_dirs` 之内，且必须位于当前用户家目录下。
- **角色限制**：仅允许 `allowed_roles` 中配置的角色。内置 `coder`（`acceptEdits` 读写 + `test_cmd` 命令白名单）与只读 `scout`（`plan` 模式，仅 `Read,Glob,Grep`）。
- **并发与 Worktree 隔离**：全局最多同时运行 `max_concurrent`（默认 2）个任务；同一 Git 工作树及其子目录同时只允许 1 个任务。开启 `worktree=true` 会在 `${TMPDIR:-/tmp}/delegate-worktrees/<repo>/<name>` 创建 detached worktree 并独立加锁，允许同仓库多路并行；该 worktree **不会自动删除**，用完需自行清理。
- **命令白名单与“完全开放”**：`test_cmd` 中的每个逗号分隔前缀都会生成 `Bash(<前缀>:*)` 规则追加给 `coder`（运行时启用 `--permission-prompts none`，超范围操作会被拒绝并在结果中返回 `permission_denials`）。若希望在单个仓库内放开任意命令，可在目标仓库的 `.claude/settings.json` 中放行 `Bash`——它对该仓库下所有 Claude 会话生效（注意未提交的 `.claude/settings.json` 不会自动带入新建的 worktree，此时仍由 `test_cmd` 兜底）。
- **超时与人工闸门**：超时后会连同子进程组一并终止。一旦放行 `python3`、`bash` 等通用解释器，技术上等价于可执行任意本机代码，因此 **你在 Gemini 中对每次 `delegate_start` 简报的审批才是真正的安全闸门**。

## 配置参考

`config.json` 修改后即时生效，无需重启 MCP 服务。模型别名（默认 `"sonnet"`）与实际 API 端点由 `~/.claude/settings.json` 控制。

<details>
<summary>展开全部配置项（config.json）</summary>

| 键 | 默认值 | 说明 |
|---|---|---|
| `allowed_dirs` | `[]` | 允许派发任务的目录列表，为空时拒绝所有目录 |
| `allowed_roles` | `["coder"]` | 允许使用的角色列表（未内置的角色沿用 `coder` 预设） |
| `max_concurrent` | `2` | 全局同时运行的任务数上限 |
| `min_timeout_seconds` | `30` | 单任务超时下限（秒） |
| `default_timeout_seconds` | `900`（示例配置为 `1800`） | 单任务默认超时（秒） |
| `max_timeout_seconds` | `3600` | 单任务超时上限（秒） |
| `max_brief_chars` | `20000` | 简报最大字符数 |
| `test_cmd` | `""` | 逗号分隔的命令前缀，各自生成 `Bash(<前缀>:*)` 允许规则 |
| `keep_session` | `true` | 预分配并保留 `session_id`，支持超时或失败后 `resume_task` 续接 |
| `retention_days` | `14` | 已结束任务目录的保留天数 |
| `shell` | `/bin/zsh` | 加载登录环境变量所用的 shell |
| `login_shell` | `true` | 是否以登录 shell 启动任务，以继承 `PATH`、代理等环境变量 |
| `claude_bin` | `"claude"` | Claude Code CLI 名称或绝对路径 |
| `model` | `"sonnet"` | 传给 `claude --model` 的模型别名 |
| `effort` | `"high"` | 传给 `claude --effort`（`low` / `medium` / `high` / `xhigh` / `max`） |
| `no_skills` | `false` | 为 `true` 时附加 `--disable-slash-commands` |
| `strict_mcp` | `false` | 为 `true` 时附加 `--strict-mcp-config` |
| `max_budget_usd` | `""` | 非空且不为 `none` / `0` 时附加 `--max-budget-usd` |
| `role_overrides` | `{}` | 按角色覆盖 `model`、`effort`、`permission_mode`、`allowed_tools`、`base_url`、`api_key_env` |
| `state_dir` | `~/work/gemini-delegate-mcp/tasks` | 任务状态与日志存储目录 |

</details>

## 排查、测试与卸载

### 常见问题

- **Gemini 添加服务失败**：在 Gemini 中查看该服务的 Server logs，或在终端执行 `server.py --check-config` 排查 `claude` 路径与环境变量问题。
- **任务失败或异常结束**：检查 `delegate_check` 返回的 `is_error`、`exit_code`、`subtype`，完整结果与日志位于 `tasks/<task_id>/`（`out.json`、`out.json.events.jsonl`、`runner.log`）。超过时限仍未退出的任务会被标记为 `lost`。
- **命令被拒绝（`permission_denials`）**：确认 `test_cmd` 已包含目标命令前缀（如 `uv`、`git push`），并避免使用 `cd ... && ...` 复合命令绕过前缀匹配。
- **第三方端点报 `unrecognized_model` 并提前退出**：通常因内置计价表不识别自定义模型而触发预算截断，将 `max_budget_usd` 设为 `""`（或 `"none"` / `"0"`）即可。
- **旧配置升级**：`config.json` 中废弃的 `run_delegate` / `allow_fallback` 字段会被自动忽略，按需清理即可。

### 运行测试

```bash
cd ~/work/gemini-delegate-mcp
.venv/bin/python -m unittest discover -s tests      # 守卫与生命周期测试（mock claude，不消耗额度）
.venv/bin/python tests/smoke.py                     # 模拟 Gemini 裸环境走真实 MCP 协议冒烟测试
.venv/bin/python server.py --check-config           # 校验本机 claude 与角色配置
```

### 卸载

在 Gemini App 中删除 `gemini-delegate` 服务即可；如需彻底移除，删掉 `~/work/gemini-delegate-mcp` 目录并清理 `delegate_start(worktree=true)` 遗留的 worktree。

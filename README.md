# gemini-delegate

把本机安装的 **Claude Code CLI（`claude`）** 接进 Gemini Mac App 的本地 MCP 服务。
Gemini 负责拆解、轮询和复盘，重活交给 `coder` 角色在后台直接调用 `claude -p` 执行；
不需要 `multi-agent-delegation-kit`，也不需要 `run_delegate.sh`。

## 前置依赖与项目关系

本仓库是一层 **Gemini Desktop App 的本地能力扩展**：它把 Gemini 拆解出的任务，通过 MCP
工具交给本机已装的 Claude Code 执行，让 Gemini 在桌面端获得本地读写、跑测试和调度长任务的
能力。本仓库自己负责 MCP 协议、护栏（目录 / 角色 / 并发 / 时限）、任务生命周期、结果整理，
以及直接拼装 `claude` 命令行。

依赖只有两样：

1. 已安装并登录的 Claude Code CLI（`claude --version` 能输出版本号）。
2. Python ≥ 3.11、`mcp`、`pydantic`。建议在虚拟环境里装：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

`config.json` 的 `claude_bin` 默认是 `"claude"`。`login_shell=true` 时，服务会在登录 shell
里解析它（和 `--check-config` 的检查方式一致）；也可以直接写绝对路径。

### 模型与端点

`model` 默认是 Claude 的别名 `"sonnet"`，实际供应商和端点仍由 `~/.claude/settings.json`
的 `env` 决定（例如 `ANTHROPIC_BASE_URL`、`ANTHROPIC_DEFAULT_SONNET_MODEL`）。也就是说，
本服务只负责把别名传给 `claude`，不改动你已有的 Claude Code 供应商配置，因此可以对接任何
Anthropic 兼容端点。

`--check-config` 除了打印生效配置，还会：

- 在登录 shell 里解析 `claude_bin`，运行 `claude --version` 验证可用；找不到时以退出码 2
  结束并给出修复指引。
- 对 `allowed_roles` 里的每个角色解析出实际生效的 `model`、`effort`、`permission_mode`、
  `allowed_tools`，并结合 `~/.claude/settings.json` 显示端点主机和别名映射后的模型。
- 兼容旧配置：如果 `config.json` 里还有 `run_delegate` / `allow_fallback`，只在 stderr 提示
  已废弃并忽略，不会报错退出。

## 它提供五个工具

| 工具 | 作用 | Gemini 侧的性质 |
|---|---|---|
| `local_exec` | 同步跑一条短命令（默认 **15 秒**、上限 **20 秒**），返回退出码、stdout、stderr；输出按 `max_chars` 保留尾部 | 执行本机命令，`destructiveHint=false`，目录受白名单约束 |
| `delegate_start` | 把一份简报派给本地 `claude`，立即返回 `task_id`。可选 `worktree=true`（及 `worktree_name`，仅限 `[A-Za-z0-9._-]`）让本服务直接创建一个 detached git worktree（默认名 `lane-<id>`），立即返回 `worktree_path`，该 worktree **不会自动删除** | 写操作；`destructiveHint=false` 以避免每次重复弹确认，安全由先审简报与白名单把关 |
| `delegate_check` | 查进度和结果（`wait_seconds` 默认 15 秒、上限 20 秒，避免客户端超时）；运行中解析 `out.json.events.jsonl` 实时进度，结束时附带结构化 Git `changes` 摘要和 `action_required` | 只读 |
| `delegate_list` | 列出最近的任务 | 只读 |
| `delegate_cancel` | 立即终止运行中的任务及子进程组，释放目录锁并汇报已产生的 Git 改动；已结束的任务原样返回 `outcome=already_terminal` | 会终止进程，标记为破坏性操作 |

快命令（`ls`、`git status`、`cat`）直接用 `local_exec`。当内置沙盒工具因凭证、权限或网络
限制失败（例如 `git push` 读不到 `~/.git-credentials` / SSH key），而用户已经明确要求执行时，
优先回退到 `local_exec`（推送这类快命令）；命令本身较长或需要多轮工具调用时再用
`delegate_start`，不要因为沙盒失败就直接放弃。

Gemini 客户端单次工具调用约 30 秒就会超时，所以长任务被拆成“启动 + 轮询”两步：启动交给
一个独立的脱离进程去跑，状态全部落在 `tasks/<task_id>/` 下。即使 Gemini 中途重启了 MCP
进程，`delegate_check` 照样能查到。

## 持续轮询与自动应答

这是本服务最重要的协作约定，`delegate_check` 的返回值里始终带有 `action_required`：

| `action_required` | 何时出现 | Gemini 应该做什么 |
|---|---|---|
| `keep_polling` | `status == "running"` | **不要结束回合、不要先回复用户**；立即再次调用 `delegate_check(task_id=..., wait_seconds=15)`，直到 `status` 离开 `"running"` |
| `respond_or_escalate` | `status == "done"` 且 `outcome` 是 `needs_input` / `blocked` / `partial`，或存在 `permission_denials` | 如果根据当前对话和代码库已经能安全回答或解除阻塞（非破坏性、在范围内），**不要停下来问用户**，直接 `delegate_start(resume_task='<task_id>', brief='<回答 / 指引>')` 并继续轮询直到 `STATUS: done`；只有高风险、不可逆或只有用户才知道的信息才暂停询问用户 |
| `resume_or_report` | `status == "timeout"` | 适合继续时用 `resume_task` 续接同一会话（可给更长的 `timeout_seconds`），否则向用户报告超时 |
| `verify_and_report` | `status == "done"` 且无阻塞 outcome / 无权限拒绝 | 自己核对 `changes` 后再向用户汇报 |
| `report_to_user` | `status` 为 `failed` / `cancelled` / `lost` | 向用户说明原因；不要自行反复重试 |

为了让这条链路闭合，派出去的 agent 被要求在结尾输出四种状态之一：

- `STATUS: done`：验收标准已满足。
- `STATUS: partial`：部分完成，还有剩余工作。
- `STATUS: blocked`：遇到非提问型的阻塞。
- `STATUS: needs_input`：需要 Gemini 或用户给出决定 / 信息才能继续；要求同时给出具体问题和
  推荐默认答案。

因此典型流程是：`delegate_start` → 循环 `delegate_check` → 遇到 `needs_input` 时由 Gemini
直接 `delegate_start(resume_task=...)` 回答 → 继续轮询 → `done` 后核对并汇报。

## 先读这一节：安全模型

在 Gemini 里给这个服务打开“完全访问文件”和“联网”之后，**约束它的就不再是 Gemini 的沙盒，而是本服务的白名单**。

白名单管住的：

- **目录**：`cwd` 必须落在 `allowed_dirs` 之内（解析过符号链接，`..` 和软链接都出不去），且必须在家目录下。
- **角色**：默认只有 `coder`。`scout` 默认是只读的（`permission_mode="plan"`，只放行
  `Read,Grep,Glob`）；`allowed_roles` 里没有的角色一律拒绝。
- **并发**：最多 2 个任务同时跑；同一个 git 工作树（含其子目录）同时只允许 1 个。
  独立的 git worktree 各有自己的顶层目录，可以并行。`worktree=true` 时由本服务直接在
  `${TMPDIR:-/tmp}/delegate-worktrees/<repo>/<name>` 创建 detached worktree，并以
  `lock_key=worktree_path` 加锁，因此同一仓库的多个 worktree 任务不会互相阻塞。
- **命令**：`test_cmd` 里的每个前缀各成一条 `Bash(<前缀>:*)` 规则，追加到 `coder` 的
  `--allowedTools`；`delegate_start` 没有参数能改它，只能改 `config.json`。
  为空时 `coder` 只拿到读写文件和搜索工具。注意：目标仓库自己的 `.claude/settings.json`
  如果放行了 `Bash`，对仓库内所有 Claude Code 会话生效，包括这里派出的任务，上面的命令
  限制就不再起作用。
- **权限提示**：以 `--permission-prompts none` 运行，没有交互式批准通道；不在允许范围内的
  操作会被拒绝，并在结果里体现为 `permission_denials`（此时 `action_required` 会是
  `respond_or_escalate`）。
- **时限**：到点连子进程组一起结束，时长见 `default_timeout_seconds`。

白名单**管不住**的，需要你知道：

- `coder` 通道通常会放行 `python3`、`bash` 等命令，这实际上等于能在本机执行任意代码。
  这是给编码 agent 的既有能力，本服务没有放宽也没有收紧。
- 所以真正的闸门是**你在 Gemini 里对每次 `delegate_start` 的确认**，以及你确认时看到的那份
  简报。不要不看简报就放行。

## 接入 Gemini

1. **生成本机配置。** 仓库里只带示例，`config.json` 属于本机文件（已加入 `.gitignore`）：

   ```bash
   cd ~/work/gemini-delegate-mcp
   cp config.example.json config.json
   ```

2. **打开一个目录。** 编辑 `config.json` 的 `allowed_dirs`，例如：

   ```json
   "allowed_dirs": ["/Users/you/work/some-repo"]
   ```

   建议只放 git 仓库，这样改坏了能回退。

3. **取出要填的命令，并顺手校验配置：**

   ```bash
   ~/work/gemini-delegate-mcp/.venv/bin/python ~/work/gemini-delegate-mcp/server.py --check-config
   ```

4. **在 Gemini App 里添加本地 MCP 服务**（设置 → Connectors → 自定义应用 → 添加）：

   | 字段 | 填写内容 |
   |---|---|
   | 名称 | `gemini-delegate` |
   | 命令 | `/Users/you/work/gemini-delegate-mcp/.venv/bin/python` |
   | 参数 | `/Users/you/work/gemini-delegate-mcp/server.py` |
   | 完全访问文件（Allow full file access） | **勾选** |

   界面文案随版本变化，以上是从 v1.150.3 的安装包里读到的标签。添加时 Gemini 会实际拉起一次服务做校验，
   不勾“完全访问文件”可能直接失败。

5. **把第 2 步的目录也加为 Connected folder。** Gemini 自己的文件工具只能看这些目录，两边要一致。

6. **第一次对话时允许联网。** Claude Code 要访问模型端点。Gemini 会问“本次对话允许联网”还是“始终允许”。

## 第一次验证

在 Gemini 里新建一个 Task，挂上那个目录，按这个顺序试：

1. 让它列出目录里的文件 → 确认 Gemini 自己能读到。
2. 让它“只读地看一下这个项目的结构，不要改任何文件” → 会弹一次确认，放行后看它能否回报结果。
3. 用 `delegate_list` 查到刚才的任务 → 确认状态是 `done`。

想绕开 Gemini、直接在本机验证整条链路（会花真实模型额度）：

```bash
~/work/gemini-delegate-mcp/.venv/bin/python \
  ~/work/gemini-delegate-mcp/tests/e2e_real.py ~/work/some-empty-dir
```

## 想要"完全开放"时怎么配

如果目标是让 Claude Code 在某个仓库里自由动手，可以这样配（代价是该仓库内任意命令都能被派出执行，谨慎使用）：

- `allowed_dirs` 只放那一个仓库目录，主工作区和 `.trees/` 下的 worktree 都能派活。
- 目标仓库的 `.claude/settings.json` 里放行 `Bash`，则仓库内**所有** Claude Code 会话都能运行任意命令
  （包括 `git commit` 和 `git reset --hard`）：你自己的交互会话、这里派出的任务。
- `test_cmd` 仍然保留，给没有放行文件的 worktree 兜底：新建的 worktree 里不会有未提交的 `.claude/settings.json`，
  想让 worktree 也放行，就把它提交。
- `default_timeout_seconds` 按目标仓库一轮全量测试的耗时来定。

服务自己还在管的只有：目录必须在白名单内、同一目录同时只跑一个任务、最多两个任务并行、到时限结束进程。

还有一个容易忽略的事实：如果目标仓库有由 launchd 或 CI 从主工作区启动的定时任务，改到一半的代码会被当晚的任务执行。
建议把这条写进目标仓库的 `AGENTS.md`，并约定「推送、部署、碰生产数据只在你明确要求时做」——这是给模型的约定，不是技术限制。

## 配置项

都在 `config.json` 里，改完即生效，不用重启。

| 键 | 默认值 | 说明 |
|---|---|---|
| `allowed_dirs` | `[]` | 允许派活的目录。为空时任何目录都会被拒绝 |
| `allowed_roles` | `["coder"]` | 允许 Gemini 使用的角色 |
| `max_concurrent` | `2` | 同时运行的任务上限 |
| `min_timeout_seconds` | `30` | 单个任务时限的下限 |
| `default_timeout_seconds` | `900`（代码默认；示例配置为 `1800`） | 单个任务时限的默认值 |
| `max_timeout_seconds` | `3600` | 单个任务时限的上限 |
| `max_brief_chars` | `20000` | 简报长度上限 |
| `test_cmd` | `""` | 逗号分隔的命令前缀，每条成为 `coder` 的一条 `Bash(<前缀>:*)` 允许规则 |
| `keep_session` | `true` | 启动前就分配并保留 `session_id`；任务超时或失败后仍可用 `resume_task` 续接同一会话 |
| `retention_days` | `14` | 已结束任务的保留天数 |
| `shell` | `/bin/zsh` | 用来加载登录环境的 shell |
| `login_shell` | `true` | 用登录 shell 启动任务，以获得 PATH、代理等变量 |
| `claude_bin` | `"claude"` | Claude Code CLI 名称或绝对路径；`login_shell=true` 时在登录 shell 里解析 |
| `model` | `"sonnet"` | 传给 `claude --model` 的别名，实际模型由 `~/.claude/settings.json` 映射 |
| `effort` | `"high"` | 传给 `claude --effort`（`low` / `medium` / `high` / `xhigh` / `max`） |
| `no_skills` | `false` | 为真时加 `--disable-slash-commands` |
| `strict_mcp` | `false` | 为真时加 `--strict-mcp-config` |
| `max_budget_usd` | `""` | 非空且不为 `none` / `0` 时加 `--max-budget-usd` |
| `role_overrides` | `{}` | 按角色覆盖 `model`、`effort`、`permission_mode`、`allowed_tools`、`base_url`、`api_key_env` |
| `state_dir` | `~/work/gemini-delegate-mcp/tasks` | 任务状态目录 |

内置角色：

- `coder`：`permission_mode="acceptEdits"`，`allowed_tools="Read,Edit,Write,Glob,Grep"`，
  再追加 `test_cmd` 生成的 `Bash(<前缀>:*)` 规则。
- `scout`：只读，`permission_mode="plan"`，`allowed_tools="Read,Glob,Grep"`。
- 其它未列出的角色沿用 `coder` 的预设，可用 `role_overrides` 调整。

## 排查

- **Gemini 里添加失败**：点该服务的 Server logs 看日志；或在终端直接运行第 3 步的
  `--check-config`。它会明确提示 `claude` 是否可执行、角色解析结果和端点映射。
- **任务失败**：`delegate_check` 会带出 `is_error`、`exit_code`、`subtype` 等字段，原始
  `claude` 结果在 `tasks/<task_id>/out.json`，完整流式事件在 `out.json.events.jsonl`，
  stderr 与过程日志在 `runner.log`。
- **任务卡在 running**：运行中的进程超过时限仍未结束，会被标记为 `lost`。
- **测试命令被拒绝**（结果里有 `permission_denials`）：确认 `test_cmd` 已包含所需前缀。
  每条前缀会生成独立的 `Bash(<前缀>:*)` 规则；`uv` 项目和需要委派推送的仓库要包含 `uv`、
  `git push`，并且不要用 `cd ... && ...` 复合命令绕过前缀匹配。
- **第三方端点提前失败并报 `unrecognized_model`**：这通常是 Claude Code 内置计价表不认识
  模型名时的 stderr 警告；如果同时按美元单价估算出虚拟费用触发了预算上限，可把
  `max_budget_usd` 设为 `""` / `"none"` / `"0"` 取消截断。
- **旧配置升级**：`run_delegate` / `allow_fallback` 已废弃，保留也不会报错，但会被忽略；
  删掉即可。`--check-config` 会在 stderr 提醒。

## 测试

```bash
cd ~/work/gemini-delegate-mcp
.venv/bin/python -m unittest discover -s tests      # 守卫与生命周期，用替身 claude，不花额度
.venv/bin/python tests/smoke.py                     # 走真实 MCP 协议，按 Gemini 的方式（裸环境）启动
.venv/bin/python server.py --check-config           # 验证本机 claude 与角色解析
```

## 停用

在 Gemini 里删除这个 MCP 服务即可。要彻底移除，再删掉 `~/work/gemini-delegate-mcp` 目录。
`delegate_start(worktree=true)` 创建的 worktree 不会自动删除，不再需要时自行清理。

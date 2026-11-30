# gemini-delegate

把本机现成的多 Agent 委派脚本 `run_delegate.sh` 接进 Gemini Mac App 的本地 MCP 服务。
Gemini 负责拆解和复盘，重活交给 `coder` 通道（Claude Code，走智谱 GLM Coding Plan），
AGY 和 Claude 的额度都不动。

## 前置依赖与项目关系

本仓库不是一套独立的委派引擎，而是 **Gemini Desktop App 的本地能力扩展层**：它把 Gemini
拆解出的任务，通过 MCP 工具交给本机已装的编码 agent 执行，让 Gemini 在桌面端获得更强的
本地读写、运行测试和调度 agent 的能力。

真正的角色路由与执行由上游项目
[multi-agent-delegation-kit](https://github.com/FengSuSky/multi-agent-delegation-kit) 的
`run_delegate.sh` 完成。本仓库只负责 MCP 协议、护栏（目录 / 角色 / 并发 / 时限）、任务
生命周期与结果整理，**不复制** 上游的模型路由逻辑。

```bash
git clone https://github.com/FengSuSky/multi-agent-delegation-kit.git
cd multi-agent-delegation-kit && ./install.sh
```

装好后确认 `config.json` 的 `run_delegate` 指向 `install.sh` 安装的脚本（默认
`~/.agents/skills/multi-agent-delegation/scripts/run_delegate.sh`）。

两套配置各管各的：

| 配置 | 位置 | 负责 |
|---|---|---|
| kit `config.env` | 用户级 `~/.config/multi-agent-delegation/config.env`；项目级 `<repo>/.agents/delegation/config.env`（项目覆盖用户） | `scout` / `fast` / `coder` / `heavy` / `architect` 到 harness、模型、端点的映射，以及预算、降级链、effort、默认测试命令 |
| MCP `config.json` | 本仓库根目录（本机文件，不入库） | 允许的目录与角色、并发数、任务时限、简报上限、是否允许降级、`run_delegate` 路径、状态目录 |

本仓库用 `pyproject.toml` 声明运行依赖（Python ≥ 3.11、`mcp`、`pydantic`）。建议在虚拟环境里装：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

`--check-config` 除了打印生效配置，还会预检上游兼容性：确认 `run_delegate.sh --help`
支持本服务用到的 `--resolve-only`、`--fallback`、`--timeout`、`--session-id`、`--resume`、
`--no-skills`、`--strict-mcp`，并对 `allowed_roles` 里的每个角色执行一次 `--resolve-only`
解析，打印真正会用的 harness、模型和端点。上游版本过旧或角色配置有误时以退出码 2 结束，
并给出升级与修复指引。

## 它提供四个工具

| 工具 | 作用 | Gemini 侧的性质 |
|---|---|---|
| `delegate_start` | 把一份简报派给本地 agent，立即返回 `task_id`（支持可选 `worktree=true` 自动隔离） | 写操作，默认 `destructiveHint=false` 避免重复弹窗，安全由先审简报与白名单把关 |
| `delegate_check` | 查进度和结果（`wait_seconds` 默认 15 秒、上限 20 秒，避免客户端超时）；运行中解析 `out.json.events.jsonl` 实时进度，结束时附带结构化 Git `changes` 摘要 | 只读 |
| `delegate_list` | 列出最近的任务 | 只读 |
| `delegate_cancel` | 立即终止运行中的任务及子进程组，写入 `cancelled` 完成标记，释放目录锁并汇报已产生的 Git 改动；已结束的任务原样返回 `outcome=already_terminal` | 会终止进程，标记为破坏性操作 |

Gemini 客户端单次工具调用约 30 秒就会超时，所以任务被拆成“启动 + 轮询”两步：
启动交给一个独立的脱离进程去跑，状态全部落在 `tasks/<task_id>/` 下。
即使 Gemini 中途重启了 MCP 进程，`delegate_check` 照样能查到。

## 完成标记（/tmp）

任务进入终态时，服务会在 `/tmp/gemini-delegate-status/<task_id>.done` 留下一个小的 JSON 标记，
形如 `{"task_id": "...", "status": "done", "finished_at": "...Z"}`；`status` 为 `done`、`failed`、
`cancelled`、`lost` 或 `timeout`。主会话可以在任意对话里直接读这个文件，不必轮询 `delegate_check`，
也不用挂载本仓库目录，最长可静默等待数百秒。

- **写法**：先在同一目录写入临时文件，再用 `os.replace` 原子替换成 `.done`，文件权限 `0o600`，
  目录权限 `0o700`；目录不存在时自动创建。不会写入简报、路径或其他内容。
- **时机**：后台 runner 落盘 `done` / `failed` / `timeout`、`delegate_cancel` 取消运行中任务、
  `delegate_check` / `delegate_list` 判定任务 `lost` 时写入。
- **清理**：按 `retention_days` 删除过期任务目录时，一并删除对应的标记文件。
- **隔离**：优先读 `GDM_STATUS_DIR`，未设置时回退到旧变量 `GEMINI_DELEGATE_STATUS_DIR`
  （单元测试用它避免污染真实 `/tmp`）。
- **容错**：创建、写入、删除标记的 `OSError` 只记日志，不会影响任务状态或 MCP 工具的返回。

## 用量日志（usage.jsonl）

每个任务进入终态时，服务会向 `<state_dir>/usage.jsonl` 追加一行（权限 `0o600`），记录
`ts`、`task_id`、`role`、`cwd`、`status`、`outcome`、`elapsed_seconds`、`total_cost_usd`
和 `cost_bucket`（`api` 表示真金白银的 Anthropic API 花费，`virtual` 表示走第三方端点或别的
harness 时的名义成本）。超时任务的这一行还会带上 `suggested_timeout_seconds`：至少三次同目录
历史运行后，按耗时 p90 的 1.5 倍给出建议时限。写入失败同样只记日志，不影响任务。

## 先读这一节：安全模型

在 Gemini 里给这个服务打开“完全访问文件”和“联网”之后，**约束它的就不再是 Gemini 的沙盒，而是本服务的白名单**。

白名单管住的：

- **目录**：`cwd` 必须落在 `allowed_dirs` 之内（解析过符号链接，`..` 和软链接都出不去），且必须在家目录下。
- **角色**：默认只有 `coder`。会动 AGY 额度的 `scout` / `fast` / `heavy` / `architect` 要手动加。
- **降级**：`run_delegate.sh` 失败时默认会降到 `fast`（AGY）。这里默认传 `--fallback none`，失败就返回失败报告。
- **并发**：最多 2 个任务同时跑；同一个 git 工作树（含其子目录）同时只允许 1 个。
  独立的 git worktree 各有自己的顶层目录，可以并行；`delegate_start` 传 `worktree=true`
  会在 `<repo>/.trees/gdm-<task_id>` 建一个隔离 worktree 和 `gdm/<task_id>` 分支。
- **命令**：`test_cmd` 里的每个前缀各成一条 `Bash(<前缀>:*)` 规则，coder 只能运行这些命令，加上读写目录内的文件。
  为空时沿用 `run_delegate.sh` 自己的默认值（只有 `python3`，在 Node / uv / Go 项目里跑不了测试）。
  这个值只来自 `config.json`，模型没有任何参数可以改它。
  但仓库自己的 `.claude/settings.json` 范围更大：那里如果放行了 `Bash`，对仓库内所有 Claude Code 会话生效，
  包括这里派出的任务，上面的命令限制就不再起作用。
- **时限**：到点连子进程一起结束，时长见 `default_timeout_seconds`。

白名单**管不住**的，需要你知道：

- `coder` 通道允许 agent 运行 `python3` 开头的命令，这实际上等于能在本机执行任意代码。这是 `run_delegate.sh` 的既有设计，本服务没有放宽也没有收紧。
- 所以真正的闸门是**你在 Gemini 里对每次 `delegate_start` 的确认**，以及你确认时看到的那份简报。不要不看简报就放行。
- 目录白名单是“路由守卫”，不是针对恶意简报的隔离墙。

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

想绕开 Gemini、直接在本机验证整条链路（会花一点 GLM 额度）：

```bash
~/work/gemini-delegate-mcp/.venv/bin/python \
  ~/work/gemini-delegate-mcp/tests/e2e_real.py ~/work/some-empty-dir
```

## 想要"完全开放"时怎么配

如果目标是让 Claude Code 在某个仓库里自由动手，可以这样配（代价是该仓库内任意命令都能被派出执行，谨慎使用）：

- `allowed_dirs` 只放那一个仓库目录，主工作区和 `.trees/` 下的 worktree 都能派活。
- 目标仓库的 `.claude/settings.json` 里放行 `Bash`，则仓库内**所有** Claude Code 会话都能运行任意命令
  （包括 `git commit` 和 `git reset --hard`）：你自己的交互会话、AGY 委派的 coder、这里派出的任务。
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
| `default_timeout_seconds` | `900` | 单个任务时限的默认值 |
| `max_timeout_seconds` | `3600` | 单个任务时限的上限 |
| `max_brief_chars` | `20000` | 简报长度上限 |
| `test_cmd` | `""` | coder 可以运行的命令前缀，逗号分隔，每条成为一条独立的 `Bash(<前缀>:*)` 规则 |
| `allow_fallback` | `false` | 是否允许 `run_delegate.sh` 在失败时降级到其他通道 |
| `keep_session` | `true` | 启动前就分配并保留 `session_id`；任务超时或失败后仍可用 `resume_task` 续接同一会话 |
| `retention_days` | `14` | 已结束任务的保留天数 |
| `shell` | `/bin/zsh` | 用来加载登录环境的 shell |
| `login_shell` | `true` | 用登录 shell 启动任务，以获得 PATH、代理等变量 |
| `run_delegate` | `~/.agents/skills/...` | 委派脚本的路径 |
| `state_dir` | `~/work/gemini-delegate-mcp/tasks` | 任务状态目录 |

## 排查

- **Gemini 里添加失败**：点该服务的 Server logs 看日志；或在终端直接运行第 3 步的命令和参数。
- **任务失败**：`delegate_check` 的结果里会带 `failed.attempts` 和 `failed.next`。原始输出在
  `tasks/<task_id>/out.json`，过程日志在同目录的 `runner.log`。
- **任务卡在 running**：运行中的进程超过时限仍未结束，会被标记为 `lost`。
- **测试命令被拒绝**（结果里有 `permission_denials`，或 agent 回报“被权限系统拦截”）：检查
  `run_delegate.sh` 是否给每个前缀生成了独立的 `Bash(<前缀>:*)` 规则。
  它曾把多条规则拼成 `Bash(a:*,b:*)`，Claude Code 不会在括号内按逗号拆分，结果一条都匹配不上；
  另注意 `uv` 项目和需要委派推送的仓库需在 `test_cmd` 中包含 `uv`、`git push`，且不要用 `cd ... && ...` 复合命令绕过前缀匹配。
- **第三方模型（如 GLM）提前失败并报 `[claude-code:unrecognized_model]`**：这只是 Claude Code CLI 内置计价表不认识模型名时的 stderr 警告；真实原因常是按默认美元单价估算出虚拟费用并撞上 `DELEGATE_DEFAULT_MAX_BUDGET=1.00`（见 `out.json` 的 `terminal_reason` / `errors`）。在 `multi-agent-delegation-kit` 或项目级 `.agents/delegation/config.env` 中设置 `DELEGATE_DEFAULT_MAX_BUDGET=none` 即可取消虚拟费用截断。

## 测试

```bash
cd ~/work/gemini-delegate-mcp
.venv/bin/python -m unittest discover -s tests      # 守卫与生命周期，用替身脚本，不花额度
.venv/bin/python tests/smoke.py                     # 走真实 MCP 协议，按 Gemini 的方式（裸环境）启动
```

## 停用

在 Gemini 里删除这个 MCP 服务即可。要彻底移除，再删掉 `~/work/gemini-delegate-mcp` 目录；
任务结束时留下的完成标记在 `/tmp/gemini-delegate-status/`，一并删除即可。

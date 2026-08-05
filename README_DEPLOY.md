# coolest-bot

飞书个人助手 bot：收飞书消息 → Claude Code headless（`claude -p`）回复。自管理常驻进程。

**代码 / 运行态分离（核心设计）**：
- **代码就地在 git 仓库内运行，永不拷贝出仓库**（规避“拷代码外泄”监控，也合规于禁止 shell 拷贝）。
- **运行态集中在 `~/coolest-bot/`**：只放 `config.json` + `var/`（日志/pid/session/记忆/各 state），**零代码**。
- `~/coolest-bot/coolestctl` 只是指向仓库脚本的**符号链接**（指针，无代码内容）。

> **For automated agents**：部署 = `<repo>/coolestctl install` → 填 `~/coolest-bot/config.json` 的 `owner_open_id` → `~/coolest-bot/coolestctl start`。判成功见第 7 节「验证清单」。**不要**手改 `~/.claude/settings.json` / crontab，也**不要** `cp` 代码到 `~/coolest-bot`——用 `coolestctl` 子命令。回滚用 `coolestctl uninstall`。

---

## 安全模型（与同仓 wlm-proxy / hmi-bot **不同**，先读）

**coolest-bot 没有 OS 用户隔离。** supervisor、bot 主进程、以及它 subprocess 起的 agent（claude
或 codex）全部以 **机主本人账号** 身份运行。同机部署的 `wlm-proxy` 和 `hmi-bot`
都做了降权：root 拥有的 wrapper + `sudo -n -iu <专用受限用户>`，那层 OS 边界是它们文档里所说的
「唯一可信的保证」。**coolest-bot 目前没有这一层**，别按同一套安全假设推断三个 bot。

因此对 coolest-bot 而言，agent 的 sandbox 是**唯一的进程级约束**，而它的实际边界很窄：

- 可写域 = cwd = `behavior.project_dir`，默认值就是 `~`（codex `sandbox_mode=workspace-write`）；
  claude 引擎跑的是 `--dangerously-skip-permissions`，连这层都没有。
- **读无限制**：codex 的 workspace-write 本身允许全盘读。
- `network_access=true`，读到的东西可以外传。
- 净效果：`~/.store/gitlab_token.sh`（全部 GitLab PAT）、`~/.codex/auth.json`、`~/.ssh`
  都在**可读、可外传**范围内（机主账号往往还持有免密 sudo）。

> **真正的边界是 `allowed_senders` 白名单。** `owner_open_id` ∪ `allowed_senders` 是阻止任意人驱动
> 这个 bot 的**唯一**屏障，必须维护好：飞书 app 可见范围设为「仅自己」，白名单只放机主本人，
> 非白名单消息一律忽略。coolest 是机主私人助手，**不能作为公开 bot 或团队 bot 部署**。

**待办（未完成）**——想要与 wlm-proxy / hmi-bot 同等的隔离级别，需要：新建专用系统用户 →
root 拥有的 wrapper + `sudo -n -iu` 降权 → 迁移 HOME / 会话 / 记忆 / 凭据（飞书 app 凭证、
agent 登录态）到该用户 → 重新部署。本轮**明确不做**（工作量与停机成本，机主决定暂缓）。
在此之前，收窄可写域的低成本缓解是把 `behavior.project_dir` 指到专用工作目录（见第 6 节）。

---

## 1. TL;DR

```bash
# 代码源：你 clone / checkout 本仓库的路径（就地运行，不拷贝）
REPO=/path/to/coolest-bot      # ← 改成你的实际路径

# 安装（不拷代码：只生成 ~/coolest-bot/{config.json,var} + 符号链接 coolestctl）
$REPO/coolestctl install

# 填配置（至少 owner_open_id），然后启动
$EDITOR ~/coolest-bot/config.json
~/coolest-bot/coolestctl start
~/coolest-bot/coolestctl status        # ● running vX.Y.Z
~/coolest-bot/coolestctl logs -f

# 更新：在当前仓库（或 COOLEST_CANON_SRC 指定的规范源）git pull + 切新版重启（无文件拷贝）
~/coolest-bot/coolestctl update --pull
# 或在飞书里发 /update 让 bot 自更新

# 卸载（保留配置/记忆；--purge 连目录一起删）
~/coolest-bot/coolestctl uninstall
```

---

## 2. 前置条件

| 依赖 | 检测命令 | 期望 |
|---|---|---|
| python3 | `python3 --version` | ≥ 3.8 |
| claude CLI | `command -v claude` | 有路径 |
| lark-cli（bot 身份已登录） | `lark-cli auth status` | 已登录；`apps[]` 含你的 app |
| jq | `command -v jq` | 有路径 |

**密钥不进仓库、不进 config**：飞书 app_id/secret 由 lark-cli 自管（`~/.lark-cli/config.json`），GitLab token 由 `gitlab.token_sh` 指向的脚本（默认 `~/.store/gitlab_token.sh`）启动时读取。

> ⚠️ **安全**：bot 用 `--dangerously-skip-permissions` 跑 claude，能在机主目录任意读写。务必：① 把飞书 app 可见范围设为「仅自己」；② bot 只响应白名单发送方（`owner_open_id` ∪ `allowed_senders`），非白名单消息一律忽略。

---

## 3. `coolestctl install` 做了什么（不拷代码）

1. 建 `~/coolest-bot/var/`，记录代码源路径到 `var/source`
2. `~/coolest-bot/config.json` 不存在则从仓库 `config.example.json` **自动生成**
3. 建符号链接 `~/coolest-bot/coolestctl → <仓库>/coolestctl`（指针，非拷贝）
4. **不碰** systemd / crontab / `~/.claude/settings.json`——零系统侵入

代码全程留在 git 仓库；`start` 时以 `COOLEST_HOME=~/coolest-bot` 直接 `python3 <仓库>/coolest_bot.py`。

---

## 4. 配置项（`~/coolest-bot/config.json`）

| 字段 | 含义 | 默认 | 必填 |
|---|---|---|---|
| `owner_open_id` | 机主 open_id，主动消息（心跳/任务完成/早报）发给谁 | — | ✅ |
| `bot_open_id` | bot 自身 open_id，群聊 @ 判断；留空则启动探测 | `""` | 否 |
| `allowed_senders` | 允许触发 bot 的 open_id 白名单；owner 始终允许，非白名单一律忽略 | `[]` | 否 |
| `gitlab.author_id` | `/mrs`、MR 监控、早报 查谁的 MR；`0` = 关闭 | `0` | 否 |
| `gitlab.host` / `project_id` / `project_path` | 你的 GitLab 基地址 / 项目数字 ID / `group/project`（拼 web 链接）；启用 GitLab 功能前必填 | 空 / `0` / 空 | 用到才填 |
| `gitlab.token_sh` | 一个 `export GITLAB_TOKEN=...` 的脚本路径 | `~/.store/gitlab_token.sh` | 否 |
| `nightly.status_tsv` | 可选外部集成：`/build`、早报 读的 TSV 状态日志；留空则不显示该段 | 空 | 否 |
| `behavior.default_model` / `timeout` / `project_dir` | 默认模型 / 超时（`off` 或秒数）/ claude 工作目录 | `sonnet` / `off` / `~` | 否 |
| `behavior.heartbeat` | 长任务进度提醒间隔（秒），`0`=关闭（默认）；`/heartbeat` 可临时开 | `0` | 否 |

---

## 5. 可配置模块（`config.json` 的 `modules.*`）

每个模块独立 `enabled`；早报与 MR 监控**收在进程内定时线程**，不用 crontab。

| 模块 | 作用 | 关键参数 | 默认 |
|---|---|---|---|
| `startup_greeting` | 启动时发问候（天气+时段） | `city` | on |
| `morning_summary` | 每日早报（天气/名言/MR/nightly/sync） | `at`(HH:MM)、`show_mr`、`show_nightly`、`show_sync`(默认关)、`sync_log` | off |
| `tmux_monitor` | tmux 里 claude 任务跑完(>阈值)刷面板 | `threshold`、`events_dir`、`start_dir`、`mode` | off（需 hook） |
| `waiting_notify` | agent 卡住等你（授权/必选项）或结束一轮 → **真推送** | （冷却在 hook 侧env） | on（需 hook） |
| `mr_monitor` | 巡检名下 open MR 风吹草动（推「变化」） | `interval`(秒) | off |
| `mr_panel` | 名下 open MR 现状 → 常驻卡（显示「现状」） | `interval`(秒)、`pin` | off |
| `tmux_send` | `/tmux` 向 tmux 窗口/pane 注入命令（=远程执行，敏感） | `capture_lines` | off |

coolest 每次启动会先清空与机主私聊会话里的全部 Pin，再由启用的 tmux/MR 面板重新发卡并置顶，避免重启后残留旧 Pin。

**tmux_monitor 需 claude hook**（在 claude 进程侧触发，不在 bot 内）：
```bash
~/coolest-bot/coolestctl enable-tmux-monitor    # 注册 hook → ~/.claude/settings.json
# 再把 modules.tmux_monitor.enabled 设 true，restart
~/coolest-bot/coolestctl disable-tmux-monitor   # 移除 hook
```

**waiting_notify 需 Notification hook**（claude ≥ 2.1）。手动注册到
`~/.claude/settings.json`（两个 matcher 分别注册，claude 按 `notification_type` 过滤）：
```jsonc
"Notification": [
  {"matcher": "permission_prompt",   // 弹授权框，立即触发
   "hooks": [{"type": "command", "command": "[ -f <BOT>/hooks/task_waiting.py ] && COOLEST_EVENTS_DIR=/tmp/coolest-events COOLEST_WAITING_DIR=/tmp/coolest-waiting COOLEST_WAITING_COOLDOWN=60 python3 <BOT>/hooks/task_waiting.py || true"}]},
  {"matcher": "idle_prompt", "hooks": [ /* 同上 */ ]}   // 等你输入满阈值后触发
]
```
- `[ -f … ] && … || true` 守卫不能去掉：代码没部署到位时静默跳过，避免「新 hook + 旧
  watcher」把 waiting 事件当成完成事件塞进 tmux 面板亮假灯。
- idle 阈值是 claude 自身设置 `messageIdleNotifThresholdMs`（`~/.claude.json`，默认
  60000ms）；想更早被叫醒就调小。
- **AskUserQuestion（选择题）不单独发通知**。hook 会在 `idle_prompt` 时读取
  `transcript_path`，仅当存在尚未返回 `tool_result` 的 AskUserQuestion 才标成粉色
  「等你选择」；普通 idle 使用蓝色「状态待确认」，不会冒充必选项。
- Codex 没有可预置的可信 hook，轮询只在终端出现明确的授权框或题目提交控件时标粉色；
  识别不清的 idle 同样使用蓝色「状态待确认」。
- hook 改动要**新开 session 才生效**，已开的 tmux 窗口得重启 claude。

---

## 6. 飞书指令（私聊 / 群聊 @bot）

- 对话：普通消息默认保留上下文；`!! <消息>` 不带上下文；`!t<秒>`/`!toff` 临时改超时
- `/stop` 立即停止正在执行的任务（即使没超时/没完成）并清空排队
- `/new` 重置会话；`/timeout`、`/heartbeat`（关/调进度提醒）、`/model`；`/remember`、`/forget`、`/memory`
- `timeout` 默认 `off`（不限时）；需要限制时用 `/timeout <秒>` 临时设置，或将 `behavior.timeout` 持久设为秒数。
- `/engine <claude|codex>` 一键切换对话引擎（会话级；上下文、模型按引擎独立保存，切回可续聊）。
  codex 引擎需先 `npm install -g @openai/codex` 并 `codex login`；切换和每次调用前都会检查
  `codex login status`，未登录时拒绝运行。持久默认用 `/config behavior.engine codex`，
  codex 模型可用 `/model sol|terra|luna` 会话级切换，或用
  `/config behavior.codex_model <sol|terra|luna|完整 id>` 持久设置（空=用 codex 自己的默认）。Codex 使用
  `approval_policy=never` + `sandbox_mode=workspace-write` 无人值守运行并保留联网能力，不再绕过 sandbox。
  **别高估这层 sandbox 的收益**：workspace-write 的可写根 = cwd = `behavior.project_dir`，而默认就是
  `~`，且叠加了 `network_access=true`，codex 的 workspace-write 本身还允许**全盘读**。净效果 =
  可写域是整个 `$HOME`、读无限制、可外传，`~/.store/gitlab_token.sh`（GitLab PAT）、`~/.codex/auth.json`、
  `~/.ssh` 仍然可读可写可外传；相比 `--dangerously-bypass-approvals-and-sandbox` 只多了「`$HOME`
  之外不可写」这一层。**真实安全边界仍是 `allowed_senders` 白名单**：coolest 是机主私人助手，必须保持
  `owner_open_id` / `allowed_senders` 白名单，不能作为公开 bot 部署。想真正收窄可写域，把
  `behavior.project_dir` 指到一个专用工作目录（如 `~/coolest-workspace`）；默认值保持 `~` 是为了不破坏
  现有部署，改这个值前先确认 agent 常用的仓库路径仍在可写域内。
  另外注意：**bot 进程本身以机主账号身份运行，没有 OS 用户隔离**，与同机 wlm-proxy / hmi-bot 的
  安全模型不同——详见开头「安全模型」一节。
- supervisor 给 bot 及其 agent 子进程设置 nice 5，并把 fd 软限**抬高**到至少 `behavior.agent_nofile`
  （默认 4096）。fd 限额**只抬不降**：本机系统软限是 1048576，压到 4096 会让 agent 派生的 node
  watcher / bazel 并发 action 撞 EMFILE，表现为难以归因的随机构建失败。hard limit 不足时抬高失败会被
  忽略，不阻断启动。`/stop` 和超时会清理整个 agent 进程组。
- **不用 `ulimit -v` 限内存**：RLIMIT_AS 限的是**单进程虚拟地址空间**，N 个 agent 各占 16 GiB 照样能压垮
  61G 主机（正是想防的「主机假死」场景，它防不住），反向代价却是真实的 —— bazel 的 JVM、nvcc/CUDA 会保留
  巨量虚拟地址，`ulimit -v` 破坏构建是经典坑。要限总内存请走 **cgroup**（把 bot 挂到 systemd unit 用
  `MemoryMax=`，对整棵进程树的 RSS 生效），或依赖本机已装的 **earlyoom**。
- ⚠️ `behavior.agent_nofile` / `agent_nice` 只在 **supervisor 启动时读一次**（在守护循环之外），
  改完后**仅重启 bot 不生效**，必须 `coolestctl stop && coolestctl start`。
- `/version` 看版本；`/update` 在当前仓库（或 `COOLEST_CANON_SRC`）找更新版本，有就更新重启
- `/build`、`/mrs`、`/weather`、`/cd`、`/tasks`、`/help`
- `/mrpanel`（需 `/config mrpanel on`）：把 MR 面板重发到会话最底部并置顶；面板本身每 `interval` 秒静默原地刷新，不推送
- `/tmux`（需 `/config tmux_send on`）：`/tmux` 列窗口 · `/tmux <目标> <命令>` 发命令并回显 · `/tmux cap <目标> [n]` 只看屏幕

---

## 7. 版本与更新（任务 3 / 4）

- 版本号在 `VERSION`（随代码进仓库）。`coolestctl version` / 飞书 `/version` 查看。
- `coolestctl update [--pull]`：以当前仓库（或 `COOLEST_CANON_SRC` 指定的规范源）为更新源，
  （`--pull` 时先 `git pull --ff-only`）比对 `VERSION`；**更高版本才**切到新源重启，否则不动。
- 飞书 `/update`：bot 后台拉起 `coolestctl update --pull --from-bot`（detached，扛重启），
  更新完成 / 已最新都会回一条飞书消息。
- 全程 `git pull` 就地更新，**无任何文件拷贝**。

---

## 8. 验证清单（装完应满足，agent 收尾自检用）

```bash
~/coolest-bot/coolestctl status          # 期望：● running vX.Y.Z (pid ...)
python3 -c "import json;print(json.load(open('$HOME/coolest-bot/config.json'))['owner_open_id'].startswith('ou_'))"  # True
grep -q "coolest_bot start" ~/coolest-bot/var/coolest_bot.log && echo OK
# 语法自检（在代码源跑；REPO=你的 checkout 路径）
REPO=/path/to/coolest-bot
python3 -m py_compile $REPO/coolest_bot.py $REPO/coolest_config.py $REPO/mr_monitor.py $REPO/morning_summary.py && echo "compile OK"
python3 -m unittest discover -s $REPO/tests -p 'test_*.py'
```
飞书给 bot 私聊发 `/help`，应秒回指令列表。

---

## 9. 故障排查

| 现象 | 命令 | 处理 |
|---|---|---|
| start 后立刻 stopped | `~/coolest-bot/coolestctl logs` | 看 traceback；多为 lark-cli 未登录或 config 错 |
| 收不到消息 | `lark-cli auth status` | 未登录则 `lark-cli auth login --as bot` |
| 主动推送无目标 | 日志含 `owner_open_id 未配置` | 填 `config.json` 后 restart |
| 群聊 @ 不响应 | 日志含 `bot_open_id ...探测失败` | config 手填 `bot_open_id`（私聊不受影响） |
| `/mrs` 报未配置 | — | 填 `gitlab.author_id` |
| `/update` 说已最新但确有新代码 | — | 先在代码源仓库 `git pull`，并确认 `VERSION` 已提升 |

---

## 10. 目录结构

```
<your-checkout>/coolest-bot/   ← 代码源（git 仓库，就地运行，不拷贝）
├── VERSION                    版本号
├── coolest_bot.py             主程序
├── coolest_config.py          统一 config loader（兼 shell getter / version）
├── mr_monitor.py              MR 巡检（模块 / 独立可跑）
├── morning_summary.py         早报（模块 / 独立可跑）
├── hooks/{task_start,task_done}.py   tmux 任务监控 hook
├── hooks/task_waiting.py             「在等你回复」通知 hook（Notification）
├── coolestctl                 控制脚本
├── config.example.json        配置模板
└── README_DEPLOY.md

~/coolest-bot/                  ← 运行态（零代码）
├── config.json                你的配置（install 自动生成）
├── coolestctl  ->  仓库/coolestctl   符号链接（指针）
└── var/                       log / pid / source / session / 记忆 / 各 state
```

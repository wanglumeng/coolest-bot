# coolest-bot

飞书个人助手 bot：收飞书消息 → Claude Code headless（`claude -p`）回复。自管理常驻进程。

**代码 / 运行态分离（核心设计）**：
- **代码就地在 git 仓库内运行，永不拷贝出仓库**（规避“拷代码外泄”监控，也合规于禁止 shell 拷贝）。
- **运行态集中在 `~/coolest-bot/`**：只放 `config.json` + `var/`（日志/pid/session/记忆/各 state），**零代码**。
- `~/coolest-bot/coolestctl` 只是指向仓库脚本的**符号链接**（指针，无代码内容）。

> **For automated agents**：部署 = `<repo>/coolestctl install` → 填 `~/coolest-bot/config.json` 的 `owner_open_id` → `~/coolest-bot/coolestctl start`。判成功见第 7 节「验证清单」。**不要**手改 `~/.claude/settings.json` / crontab，也**不要** `cp` 代码到 `~/coolest-bot`——用 `coolestctl` 子命令。回滚用 `coolestctl uninstall`。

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
| `behavior.default_model` / `timeout` / `project_dir` | 默认模型 / 超时秒 / claude 工作目录 | `sonnet` / `300` / `~` | 否 |
| `behavior.heartbeat` | 长任务进度提醒间隔（秒），`0`=关闭（默认）；`/heartbeat` 可临时开 | `0` | 否 |

---

## 5. 可配置模块（`config.json` 的 `modules.*`）

每个模块独立 `enabled`；早报与 MR 监控**收在进程内定时线程**，不用 crontab。

| 模块 | 作用 | 关键参数 | 默认 |
|---|---|---|---|
| `startup_greeting` | 启动时发问候（天气+时段） | `city` | on |
| `morning_summary` | 每日早报（天气/名言/MR/nightly/sync） | `at`(HH:MM)、`show_mr`、`show_nightly`、`show_sync`(默认关)、`sync_log` | off |
| `tmux_monitor` | tmux 里 claude 任务跑完(>阈值)推送 | `threshold`、`events_dir`、`start_dir` | off（需 hook） |
| `mr_monitor` | 巡检名下 open MR 风吹草动 | `interval`(秒) | off |
| `tmux_send` | `/tmux` 向 tmux 窗口/pane 注入命令（=远程执行，敏感） | `capture_lines` | off |

**tmux_monitor 需 claude hook**（在 claude 进程侧触发，不在 bot 内）：
```bash
~/coolest-bot/coolestctl enable-tmux-monitor    # 注册 hook → ~/.claude/settings.json
# 再把 modules.tmux_monitor.enabled 设 true，restart
~/coolest-bot/coolestctl disable-tmux-monitor   # 移除 hook
```

---

## 6. 飞书指令（私聊 / 群聊 @bot）

- 对话：普通消息默认保留上下文；`!! <消息>` 不带上下文；`!t<秒>`/`!toff` 临时改超时
- `/stop` 立即停止正在执行的任务（即使没超时/没完成）并清空排队
- `/new` 重置会话；`/timeout`、`/heartbeat`（关/调进度提醒）、`/model`；`/remember`、`/forget`、`/memory`
- `/engine <claude|codex>` 一键切换对话引擎（会话级；上下文、模型按引擎独立保存，切回可续聊）。
  codex 引擎需先 `npm install -g @openai/codex` 并 `codex login`；持久默认用 `/config behavior.engine codex`，
  codex 模型用 `/config behavior.codex_model <id>`（空=用 codex 自己的默认）。
- `/version` 看版本；`/update` 在当前仓库（或 `COOLEST_CANON_SRC`）找更新版本，有就更新重启
- `/build`、`/mrs`、`/weather`、`/cd`、`/tasks`、`/help`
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
├── coolestctl                 控制脚本
├── config.example.json        配置模板
└── README_DEPLOY.md

~/coolest-bot/                  ← 运行态（零代码）
├── config.json                你的配置（install 自动生成）
├── coolestctl  ->  仓库/coolestctl   符号链接（指针）
└── var/                       log / pid / source / session / 记忆 / 各 state
```

# coolest-bot — 飞书个人 AI 助手（Claude Code headless 桥）

把一个全能 AI 编码 agent 装进飞书私聊：在飞书里发消息，bot 调 `claude -p`（Claude Code
headless）作答，等于随身遥控你机器上的 Claude——查代码、跑命令、看 MR、问问题、发图分析都行，
长任务跑完还会主动推回飞书。

> 这是**脱敏快照**：公司 / 实例 / 凭证等标识已占位化，跑起来前按下面 config 填你自己的值。

## 亮点

- **手机随时驱动本机 Claude**：飞书私聊 = 一个带完整文件/命令能力的 agent 终端。
- **持久记忆**：`var/COOLEST_MEMORY.md` 每次调用注入，扛 `/new`、compact、重启。
- **主动能力（可开关）**：开机问候、每日早报、名下 MR 巡检、tmux 任务跑完推送。
- **远程操控 tmux**：`/tmux` 往指定窗口/pane 发命令并回显（默认关，等于远程执行）。
- **代码 / 运行态分离**：代码就地在仓库里运行、永不拷出；`~/coolest-bot/` 只放配置与运行态。

## 快速开始

```bash
<repo>/coolestctl install           # 生成 ~/coolest-bot/{config.json,var} + 符号链接（不拷代码）
$EDITOR ~/coolest-bot/config.json   # 至少填 owner_open_id（你的飞书 open_id）
~/coolest-bot/coolestctl start      # 启动（自管进程，不依赖 systemd）
~/coolest-bot/coolestctl status | logs -f | restart | stop
~/coolest-bot/coolestctl enable-autostart    # 开机自启
```

前置：`lark-cli` 已登录 bot 身份；`python3` / `claude` / `jq` / `tmux` 在 PATH。

## 常用飞书指令

- **对话**：普通消息保留上下文；`!! <消息>` 独立提问；`/new` 重置会话；`/stop` 停当前任务。
- **记忆**：`/remember`、`/forget`、`/memory`（跨会话持久）。
- **配置**：`/config`（持久改，重启保留）、`/model`、`/timeout`、`/heartbeat`。
- **查询**：`/mrs`、`/build`、`/weather`、`/tasks`。
- **tmux**：`/tmux` 列窗口 · `/tmux <目标> <命令>` 发命令 · `/tmux cap <目标> [n]`（需 `/config tmux_send on`）。
- `/help` 看全部。

## 可配置模块（`config.json` 的 `modules.*`）

| 模块 | 作用 | 默认 |
|---|---|---|
| `startup_greeting` | 启动发问候 | on |
| `morning_summary` | 每日早报（天气 / MR / …） | off |
| `mr_monitor` | 名下 open MR 巡检 | off |
| `tmux_monitor` | tmux 里任务跑完推送（需挂 claude hook） | off |
| `tmux_send` | `/tmux` 注入命令（敏感） | off |

## 安全

bot 用 `--dangerously-skip-permissions` 跑 claude = 机器完整权限、`/tmux` 可注入命令 ≈ 远程 shell。
防线：① 飞书 app 可见范围设「仅自己」；② 发送方白名单（owner ∪ `allowed_senders`），非白名单一律忽略；
③ `tmux_send` 默认关、显式开。密钥不进仓库、不进 config。

## 结构

`coolest_bot.py` 主程序 · `coolest_config.py` 三层配置 · `mr_monitor.py` / `morning_summary.py`
定时模块 · `hooks/` tmux 监控 hook · `coolestctl` 控制脚本 · `config.example.json` 配置模板 ·
`README_DEPLOY.md` 部署细节。

#!/usr/bin/env python3

"""coolest_config.py — coolest-bot 统一配置加载（所有组件共读这一份）。

设计目标 —— 三层配置 + 集中一处：

  A 层 · 系统默认路径读取（不进 config、不存密钥，启动时从标准位置读）
       - GitLab token  ← gitlab.token_sh 指向的脚本（默认 ~/.store/gitlab_token.sh）
       - 飞书 app 凭证  ← lark-cli 自己的 ~/.lark-cli/config.json
                          （收发全部交给 `lark-cli --as bot`，本程序不碰 secret）
       - bot_open_id   ← config 留空则尝试自动探测

  B 层 · 身份 + 集成（config.json 里的非密钥配置）
       - owner_open_id / gitlab / nightly

  C 层 · 模块开关（config.json 的 modules.*）
       - startup_greeting / morning_summary / tmux_monitor / mr_monitor

代码 / 运行态分离（关键：代码永不离开 git 仓库，规避“拷代码出仓库”被监控）：
  - CODE_DIR  代码所在（本文件所在目录，在 git 仓库内）→ 就地运行，不拷贝
  - DATA_DIR  运行态目录（默认 ~/coolest-bot，可用 COOLEST_HOME 覆盖）
              只放 config.json + var/（日志/pid/session/记忆/各 state），零代码
卸载只需停进程 + 删 DATA_DIR；更新只需对仓库 git pull（见 coolestctl update）。

版本号：CODE_DIR/VERSION（随代码进仓库），用于 install / update 的版本比对。

兼作 shell getter：
    python3 coolest_config.py get gitlab.author_id
    python3 coolest_config.py version
供 shell 脚本读 config / 版本而无需自行解析 JSON。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

# ─── 路径：代码（仓库内，就地运行）vs 运行态（~/coolest-bot）──────
CODE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(
    os.environ.get("COOLEST_HOME", str(Path.home() / "coolest-bot"))
).expanduser()
CONFIG_FILE = DATA_DIR / "config.json"  # 用户配置（运行态，不进仓库）
EXAMPLE_FILE = CODE_DIR / "config.example.json"  # 模板（随代码）
VERSION_FILE = CODE_DIR / "VERSION"  # 版本号（随代码）
VAR_DIR = DATA_DIR / "var"
# 向后兼容别名
BASE_DIR = CODE_DIR


def version() -> str:
    try:
        return VERSION_FILE.read_text().strip()
    except Exception:
        return "0.0.0"


# ─── 内置默认（与 config.example.json 保持一致）────────────────
DEFAULTS = {
    "owner_open_id": "",  # 机主 open_id：主动消息（心跳/任务完成/早报）发给谁
    "bot_open_id": "",  # bot 自身 open_id：群聊 @ 判断；留空则启动探测
    # 允许触发 bot 的发送方白名单（open_id）。owner 始终允许；非白名单消息一律忽略。
    # 安全关键：Claude 无审批运行，Codex 也能在 workspace 内自动执行，必须限制可触发者。
    "allowed_senders": [],
    "gitlab": {
        "author_id": 0,  # /mrs、mr_monitor、早报 查谁的 MR；0 = 关闭相关功能
        # 启用 GitLab 相关功能（/mrs、mr_monitor、早报 MR 段）前，按你的实例填这三项：
        "host": "",  # 例 https://gitlab.example.com（含或不含 /api/v4 均可）
        "project_id": 0,  # 你的项目数字 ID
        "project_path": "",  # 例 group/project，用于拼 MR 网页链接
        "token_sh": "~/.store/gitlab_token.sh",  # 一个 export GITLAB_TOKEN=... 的脚本
    },
    "nightly": {
        # 可选外部集成（非本工具自带）：一个 TSV 状态日志路径；留空则 /build、早报不显示该段
        "status_tsv": "",
    },
    "behavior": {
        "engine": "claude",  # 对话引擎：claude|codex（/engine 可会话级切换）
        "default_model": "sonnet",  # claude 引擎模型：opus|sonnet|haiku|fable 或完整 model id
        "codex_model": "",  # codex 模型；sol|terra|luna|完整 id；空=引擎默认
        "timeout": "off",  # 引擎调用默认不限时；也可填秒数
        "project_dir": "~",  # 引擎的默认工作目录（/cd 可改，存 var/project_dir）
        "heartbeat": 0,  # 长任务进度提醒间隔（秒）；0=关闭（默认）。/heartbeat 可临时开
        # fd 软限的目标下界：只在系统软限低于它时抬高，绝不下调。
        # 内存总量不在这里限（RLIMIT_AS 限不住多进程且会破坏构建），走 cgroup / earlyoom。
        "agent_nofile": 4096,
        "agent_nice": 5,  # 降低 bot/agent CPU 调度优先级，避免挤占交互任务
    },
    "modules": {
        "startup_greeting": {
            "enabled": True,
            "city": "北京",
        },
        "morning_summary": {
            "enabled": False,
            "city": "北京",
            "at": "10:00",  # 每日发送时刻 HH:MM（进程内定时，不用 crontab）
            "show_mr": True,
            "show_tasks": False,  # 飞书未完成任务（需 lark-cli user OAuth task:task:read）
            # nightly-build / sync_knowledge_index 是可选外部集成（非本工具功能），
            # 默认关：没有这些数据源的用户不会看到「无记录」噪音。
            "show_nightly": False,
            "show_sync": False,
            "sync_log": "",  # 可选外部集成日志路径；留空则早报不显示该段
            # 日线文档同步（飞书→本地镜像 / 设计→Notion）结果，读 sync_docs_daily.sh 写的状态文件
            "show_docs_sync": False,
            "docs_sync_status": "~/docs/logs/sync_docs_daily.status.json",
        },
        "tmux_monitor": {  # tmux 里的 claude 任务跑完（>阈值）→ 刷新面板卡片
            "enabled": False,  # 需挂 claude hook，见 README；默认关、零侵入
            "threshold": 60,
            "events_dir": "/tmp/coolest-events",
            "start_dir": "/tmp/coolest-tmux_monitor",
            # panel（默认）= 一张常驻卡原地刷新、每个窗口一行、完事亮 🔔 灯，全程不推送；
            # message = 旧的逐条推送（每完成一个窗口震一次，任务一多就吵到没法用）；both = 都要。
            "mode": "panel",
            "panel_refresh": 15,  # 定时重绘间隔（秒）：让「已跑时长」和灯的状态跟着动
            "panel_pin": True,  # 首次发出后置顶（当「底栏」用，免得被新消息挤走）
        },
        "mr_monitor": {  # 巡检名下 open MR 的风吹草动
            "enabled": False,
            "interval": 300,
        },
        "waiting_notify": {  # claude 卡住等你（授权框 / 空闲满阈值）→ 真推送
            # 与 tmux_monitor 相反：完成只刷面板（不打扰），等你回复是卡死不动，该打扰。
            # 需挂 Notification hook：coolestctl enable-waiting-notify
            "enabled": False,
            # 同一 pane 的推送冷却秒数。注册 hook 时注入成 env（hook 侧读），
            # 改了要重新 enable-waiting-notify 才会生效。
            "cooldown": 60,
        },
        "mr_panel": {  # 名下 open MR 现状 → 一张常驻卡原地刷新（不推送）
            # 与 mr_monitor 分工：那个推「变化」，这个显示「现状」。
            "enabled": False,  # 每轮每条 MR 4 次 API 调用，默认关
            "interval": 180,
            "pin": True,
        },
        "tmux_send": {  # /tmux：向 tmux 窗口/pane 注入命令（=远程执行，默认关）
            "enabled": False,
            "capture_lines": 25,  # 发送后回显的屏幕行数
        },
    },
}


def _deep_merge(base: dict, over: dict) -> dict:
    """递归合并：over 覆盖 base，缺失的键保留 base 默认。"""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


_cache = None


def load(force: bool = False) -> dict:
    """加载并缓存合并后的 config（DEFAULTS ← config.json）。缺文件用纯默认。"""
    global _cache
    if _cache is not None and not force:
        return _cache
    user = {}
    if CONFIG_FILE.exists():
        try:
            user = json.loads(CONFIG_FILE.read_text())
        except Exception as e:
            print(f"[coolest_config] 解析 {CONFIG_FILE} 失败：{e}", file=sys.stderr)
    _cache = _deep_merge(DEFAULTS, user)
    return _cache


def reload() -> dict:
    """重新从 config.json 读取（应用手动编辑 / set_value 后的变更）。"""
    return load(force=True)


def set_value(path: str, value) -> None:
    """把点路径键写入 config.json 并持久化（仅改用户文件，保留其它键），随后刷新缓存。
    用于 bot 自助持久改本机配置（/config set）。"""
    cfg = {}
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text())
        except Exception:
            cfg = {}
    node = cfg
    parts = path.split(".")
    for p in parts[:-1]:
        nxt = node.get(p)
        if not isinstance(nxt, dict):
            nxt = {}
            node[p] = nxt
        node = nxt
    node[parts[-1]] = value
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = str(CONFIG_FILE) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)
    reload()


def get(path: str, default=None):
    """点路径取值：get('gitlab.author_id')。"""
    node = load()
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return default
    return node


def expand(p: str) -> str:
    """展开 ~ 和环境变量。"""
    return os.path.expandvars(os.path.expanduser(p)) if p else p


# ─── 便捷访问 ──────────────────────────────────────────────
def owner_open_id() -> str:
    return get("owner_open_id", "") or ""


def allowed_senders() -> set:
    """允许触发 bot 的发送方集合 = owner ∪ allowed_senders 配置。"""
    s = set(get("allowed_senders", []) or [])
    owner = owner_open_id()
    if owner:
        s.add(owner)
    return s


def is_allowed_sender(sender: str) -> bool:
    """非白名单一律拒绝。白名单为空（owner 也未配）时拒绝所有，安全优先。"""
    return bool(sender) and sender in allowed_senders()


def behavior() -> dict:
    return get("behavior", {})


def gitlab() -> dict:
    return get("gitlab", {})


def nightly() -> dict:
    return get("nightly", {})


def module(name: str) -> dict:
    return get(f"modules.{name}", {}) or {}


def module_enabled(name: str) -> bool:
    return bool(module(name).get("enabled"))


def ensure_var() -> Path:
    VAR_DIR.mkdir(parents=True, exist_ok=True)
    return VAR_DIR


def ensure_config() -> bool:
    """config.json 不存在则自动在 DATA_DIR（=~/coolest-bot）生成：
    优先复制 CODE_DIR/config.example.json，否则用内置 DEFAULTS 写出。
    返回 True 表示本次为新建（调用方可提示用户去填 owner_open_id）。"""
    if CONFIG_FILE.exists():
        return False
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if EXAMPLE_FILE.exists():
        CONFIG_FILE.write_text(EXAMPLE_FILE.read_text())
    else:
        CONFIG_FILE.write_text(
            json.dumps(DEFAULTS, ensure_ascii=False, indent=2) + "\n"
        )
    return True


# ─── A 层：系统默认路径读取 ─────────────────────────────────
def gitlab_token() -> str:
    """从 gitlab.token_sh 指向的脚本读 GITLAB_TOKEN，不污染当前 shell rc。
    优先用已存在的环境变量。"""
    tok = os.environ.get("GITLAB_TOKEN")
    if tok:
        return tok
    path = expand(gitlab().get("token_sh", "~/.store/gitlab_token.sh"))
    if not os.path.exists(path):
        return ""
    try:
        out = subprocess.run(
            ["bash", "-c", f'. {path} >/dev/null 2>&1; printf %s "$GITLAB_TOKEN"'],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return out.stdout.strip()
    except Exception:
        return ""


def detect_bot_open_id() -> str:
    """启动探测 bot 自身 open_id（用于群聊 @ 判断）。
    先读 config；为空则尝试 lark-cli 拿 bot info；都失败返回 ""。"""
    cfg = get("bot_open_id", "") or ""
    if cfg:
        return cfg
    # 尝试探测（不同 lark-cli 版本命令可能不同，失败则静默降级）
    for args in (
        ["bot", "+info", "--as", "bot", "--format", "json"],
        ["im", "+bot-info", "--as", "bot", "--format", "json"],
    ):
        try:
            r = subprocess.run(
                ["lark-cli", *args], capture_output=True, text=True, timeout=10
            )
            if r.returncode == 0 and r.stdout.strip():
                d = json.loads(r.stdout)
                # 常见字段位置兜底
                for key in ("open_id", "bot_open_id"):
                    v = d.get(key) or d.get("data", {}).get(key)
                    if v:
                        return v
        except Exception:
            continue
    return ""


# ─── shell getter CLI ──────────────────────────────────────
def _main(argv):
    if argv and argv[0] == "version":
        print(version())
        return 0
    if len(argv) >= 2 and argv[0] == "get":
        val = get(argv[1])
        if val is None:
            return 1
        if isinstance(val, (dict, list)):
            print(json.dumps(val, ensure_ascii=False))
        elif isinstance(val, bool):
            print("true" if val else "false")
        else:
            print(val)
        return 0
    print("用法: coolest_config.py get <dotted.path> | version", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))

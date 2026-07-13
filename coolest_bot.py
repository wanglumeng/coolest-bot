#!/usr/bin/env python3

"""
coolest_bot.py — 飞书个人助手 bot（coolest）主程序
收飞书消息 → ACK → Claude Code headless 回复。

✅ 消息去重（60s TTL message_id 缓存）
✅ 进度提醒（"还在思考"，默认关闭；behavior.heartbeat / /heartbeat 可开或调间隔）
✅ 长消息自动分段（> 4000 字符）
✅ Session 自愈（仅会话失效才重置，抖动不清记忆）
✅ 持久记忆（var/COOLEST_MEMORY.md，--append-system-prompt 注入）
✅ 指令（/build /mrs /weather /new /remember /forget /memory /stop /help …）
✅ /stop 立即停止正在执行的任务（即使没超时/没完成）+ 清空排队
✅ 批量组团（2.5s 窗口合并连发）+ 默认持续对话 + !! 跳过上下文
✅ 图片/附件（下载 → /tmp → Claude Read 分析）
✅ 群聊 @ 触发
✅ 可配置模块（按 config.json 开关）：开机问候 / 早报 / tmux 任务监控 / MR 监控
   —— 早报与 MR 监控收进进程内定时线程，不再依赖 crontab

所有配置走 coolest_config（三层：系统读取 / 身份集成 / 模块开关）。
运行态全在 BASE_DIR/var（session / 记忆 / 日志 / 各 state）。
"""
import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import coolest_config as C


# ─── PATH（确保子进程能找到 lark-cli / claude / node）──────────
# 运行时探测 node 目录，避免硬编码用户名/版本号导致不可移植：
# 1) $NVM_BIN  2) which node 的目录。
def _ensure_node_on_path():
    if shutil.which("lark-cli") and shutil.which("claude"):
        return
    candidates = [os.environ.get("NVM_BIN")]
    node = shutil.which("node")
    if node:
        candidates.append(os.path.dirname(node))
    for cand in candidates:
        if cand and os.path.isdir(cand):
            os.environ["PATH"] = cand + ":" + os.environ.get("PATH", "")
            if shutil.which("lark-cli"):
                return


_ensure_node_on_path()

# ─── 路径 / 运行态（全部在 BASE_DIR/var）──────────────────────
C.ensure_var()
SESSION_FILE = C.VAR_DIR / "session_id"
SESSION_FILE_CODEX = C.VAR_DIR / "session_id_codex"
PROJECT_FILE = C.VAR_DIR / "project_dir"
MEMORY_FILE = C.VAR_DIR / "COOLEST_MEMORY.md"
LOG_FILE = str(C.VAR_DIR / "coolest_bot.log")

# ─── 常量 ──────────────────────────────────────────────────
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[mABCDEFGHJKSTfnsuhl]")
ACK_TEXT = "⏳ 收到，正在思考中…"
MAX_MSG_LEN = 4000
DEDUP_TTL = 60
NO_TYPES = {"sticker", "system", "merge_forward", "recall"}
BATCH_WINDOW = 2.5
MAX_BATCH = 10
TMUX_MONITOR_POLL = 3

# 行为默认（来自 config.behavior）
_BEH = C.behavior()
TIMEOUT = int(_BEH.get("timeout", 300))
DEFAULT_PROJ = C.expand(_BEH.get("project_dir", "~"))
DEFAULT_HEARTBEAT = int(_BEH.get("heartbeat", 0))  # 进度提醒间隔（秒）；0=关闭（默认）

# 仅 FileHandler：coolestctl 以 nohup `>>log 2>&1` 启动，若再挂 StreamHandler(stderr)
# 会把同一行写进日志两遍（stderr 也被重定向到该文件）。shell 的 2>&1 仍兜住 traceback。
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_FILE)],
)
log = logging.getLogger(__name__)


def owner() -> str:
    """机主 open_id（主动推送目标）。"""
    return C.owner_open_id()


# ─── Message dedup ─────────────────────────────────────────
_seen: dict = {}
_seen_lock = threading.Lock()


def is_duplicate(mid: str) -> bool:
    now = time.time()
    with _seen_lock:
        for k in [k for k, t in _seen.items() if now - t > DEDUP_TTL]:
            del _seen[k]
        if mid in _seen:
            return True
        _seen[mid] = now
        return False


# ─── Feishu send ───────────────────────────────────────────
def strip_ansi(t: str) -> str:
    return ANSI_RE.sub("", t)


def _lark_send(uid: str, text: str, *, markdown: bool = True):
    if not uid:
        log.error("_lark_send: 空 uid（owner_open_id 未配置？）")
        return
    try:
        # 用 --flag=value 等号形式：否则当 text 以 -/--/--- 开头（如 markdown 分隔线、
        # 列表项）时，lark-cli 会把它当命令行 flag 解析报 "bad flag syntax"。
        base = ["lark-cli", "im", "+messages-send", "--as", "bot", "--user-id", uid]
        # 幂等 key（含秒级时间戳）：同一次发送（含 lark-cli 内部重试）共用 key 去重；
        # 不同时刻的相同回复仍各自送达，不会误删用户重复提问的回复。
        key = hashlib.md5(
            f"{int(time.time())}:{uid}:{text}".encode("utf-8")
        ).hexdigest()
        if markdown:
            cmd = base + [f"--markdown={text}", f"--idempotency-key={key}"]
        else:
            cmd = base + [
                "--msg-type",
                "text",
                f"--text={text}",
                f"--idempotency-key={key}",
            ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            log.error("_lark_send rc=%d %s", r.returncode, r.stderr[:200])
        else:
            log.info("send ok (%d chars → %s)", len(text), uid)
    except Exception as e:
        log.error("_lark_send exc: %s", e)


def split_message(text: str) -> list:
    if len(text) <= MAX_MSG_LEN:
        return [text]
    parts, current = [], ""
    for para in re.split(r"\n{2,}", text):
        if len(current) + len(para) + 2 > MAX_MSG_LEN:
            if current:
                parts.append(current.rstrip())
            if len(para) > MAX_MSG_LEN:
                cur = ""
                for line in para.split("\n"):
                    if len(cur) + len(line) + 1 > MAX_MSG_LEN:
                        if cur:
                            parts.append(cur.rstrip())
                        cur = line
                    else:
                        cur += ("\n" if cur else "") + line
                current = cur
            else:
                current = para
        else:
            current += ("\n\n" if current else "") + para
    if current:
        parts.append(current.rstrip())
    return parts or [text[:MAX_MSG_LEN]]


def send_feishu(text: str, uid: str = None):
    uid = uid or owner()
    chunks = split_message(text)
    for i, chunk in enumerate(chunks):
        if len(chunks) > 1:
            chunk = f"**[{i+1}/{len(chunks)}]**\n\n{chunk}"
        _lark_send(uid, chunk, markdown=True)
        if i < len(chunks) - 1:
            time.sleep(0.3)


def send_card(
    title: str,
    body_md: str,
    uid: str = None,
    template: str = "blue",
    buttons: list = None,
):
    """发飞书交互卡片（header 上色做消息分级）。任何失败自动降级为纯文本，保证消息不丢。

    template 取飞书 header 主题色，约定：
      green  = tmux 任务完成（后台流水，低调）
      blue   = MR 动态（后台流水，可点进去）
      orange = 提醒 / 需你决策（要你注意）
      red    = 任务出错
    buttons: [(文本, url), …] → 生成跳转按钮（url 为空的项跳过）。
    """
    uid = uid or owner()
    if not uid:
        log.error("send_card: 空 uid（owner_open_id 未配置？）")
        return
    # 用 markdown 组件（非 div+lark_md）：飞书卡片里 <font> 上色写法要它才渲染。
    elements = [{"tag": "markdown", "content": body_md}]
    btns = [b for b in (buttons or []) if b and b[1]]
    if btns:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": t},
                        "url": u,
                        "type": "default",
                    }
                    for t, u in btns
                ],
            }
        )
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": elements,
    }
    try:
        content = json.dumps(card, ensure_ascii=False)
        key = hashlib.md5(
            f"{int(time.time())}:{uid}:{title}:{body_md}".encode("utf-8")
        ).hexdigest()
        cmd = [
            "lark-cli",
            "im",
            "+messages-send",
            "--as",
            "bot",
            "--user-id",
            uid,
            "--msg-type",
            "interactive",
            f"--content={content}",
            f"--idempotency-key={key}",
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            log.error("send_card rc=%d %s → 降级纯文本", r.returncode, r.stderr[:200])
            send_feishu(f"**{title}**\n\n{body_md}", uid=uid)
        else:
            log.info("card ok (%s → %s)", title, uid)
    except Exception as e:
        log.error("send_card exc: %s → 降级纯文本", e)
        send_feishu(f"**{title}**\n\n{body_md}", uid=uid)


def send_ack(sender: str):
    try:
        subprocess.run(
            [
                "lark-cli",
                "im",
                "+messages-send",
                "--as",
                "bot",
                "--user-id",
                sender,
                "--msg-type",
                "text",
                f"--text={ACK_TEXT}",
            ],
            capture_output=True,
            timeout=10,
        )
    except Exception as e:
        log.error("send_ack: %s", e)


# ─── Progress heartbeat ────────────────────────────────────
# 进度提醒间隔（秒）；0=关闭。会话级，可用 /heartbeat 临时改。
_session_heartbeat = DEFAULT_HEARTBEAT


def heartbeat_thread(uid: str, stop_ev: threading.Event):
    interval = _session_heartbeat
    if not interval or interval <= 0:
        return  # 关闭：长任务不再周期推送（省得手机一直震）
    elapsed = 0
    while not stop_ev.wait(interval):
        elapsed += interval
        _lark_send(uid, f"⏳ 还在思考，已用 {elapsed}s…", markdown=False)


# ─── Session management ────────────────────────────────────
# 会话 epoch：每次 /new（或自愈清空）自增。在途 claude 调用结束回写 session 前，
# 若 epoch 已变（说明期间发生过 /new），就放弃回写，避免「在途调用把刚 /new 清掉的
# 会话 id 又写回去」导致 /new 不生效的竞态。
_session_epoch = 0
_epoch_lock = threading.Lock()


def _session_file():
    """当前引擎的 session 持久化文件（claude / codex 各存各的，互不串号）。"""
    return SESSION_FILE_CODEX if _session_engine == "codex" else SESSION_FILE


def load_cfg():
    sf = _session_file()
    sid = sf.read_text().strip() if sf.exists() else ""
    proj = PROJECT_FILE.read_text().strip() if PROJECT_FILE.exists() else DEFAULT_PROJ
    return sid, proj


def current_epoch() -> int:
    with _epoch_lock:
        return _session_epoch


def clear_session():
    global _session_epoch
    with _epoch_lock:
        _session_epoch += 1
    C.ensure_var()
    _session_file().write_text("")
    log.warning(
        "session cleared (engine=%s, epoch=%d)", _session_engine, _session_epoch
    )


def save_session(sid: str, epoch: int = None):
    """持久化引擎返回的 session id 以链式累积上下文（按当前引擎分文件存）。
    epoch 不为 None 且与当前不一致时跳过（期间发生过 /new，不复活旧会话）。"""
    if not sid:
        return
    if epoch is not None and epoch != current_epoch():
        log.info(
            "skip save_session: epoch changed (%s→%s), /new wins",
            epoch,
            current_epoch(),
        )
        return
    C.ensure_var()
    _session_file().write_text(sid)


def _parse_claude_json(raw: str):
    try:
        d = json.loads(raw)
        return (d.get("result") or "").strip(), d.get("session_id", "")
    except Exception:
        return raw, ""


def _parse_codex_jsonl(raw: str):
    """解析 `codex exec --json` 的 JSONL 事件流，返回 (回复文本, session/thread id)。

    兼容两代事件 schema：
    - 新版：{"type":"thread.started","thread_id":…} / {"type":"item.completed",
      "item":{"type":"agent_message","text":…}}
    - 旧版：{"msg":{"type":"session_configured","session_id":…}} /
      {"msg":{"type":"agent_message","message":…}}
    解析不出任何 agent_message 时回退原文（截尾），避免静默吞输出。"""
    texts, sid, errors = [], "", []
    for line in raw.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        t = ev.get("type", "")
        if t == "thread.started":
            sid = ev.get("thread_id", "") or sid
        elif t == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                texts.append(item["text"])
        elif t == "error":
            m = ev.get("message") or ""
            if m:
                errors.append(m)
        msg = ev.get("msg")
        if isinstance(msg, dict):
            mt = msg.get("type", "")
            if mt == "session_configured":
                sid = msg.get("session_id", "") or sid
            elif mt == "agent_message" and msg.get("message"):
                texts.append(msg["message"])
            elif mt == "error" and msg.get("message"):
                errors.append(msg["message"])
    if texts:
        return "\n\n".join(texts).strip(), sid
    if errors:
        return "⚠️ codex 报错：" + "；".join(errors)[:500], sid
    return raw.strip()[-1500:], sid


def _is_session_error(stderr: str) -> bool:
    s = stderr.lower()
    return any(
        n in s
        for n in (
            "no conversation found",
            "conversation not found",
            "session not found",
            "no such session",
            "no session",
            "could not find session",
            "invalid session",
            "--resume",
            # codex resume 失效的常见报错措辞
            "thread not found",
            "no thread",
            "rollout",
        )
    )


# ─── Durable memory ────────────────────────────────────────
MEMORY_HEADER = (
    "# Coolest 持久记忆\n" "# 跨会话长期记住的事实，每次调用都会注入。飞书 /remember 增、/forget 删、/memory 查。\n"
)


def memory_items() -> list:
    if not MEMORY_FILE.exists():
        return []
    return [
        l
        for l in MEMORY_FILE.read_text().splitlines()
        if l.strip() and not l.lstrip().startswith("#")
    ]


def load_memory() -> str:
    return "\n".join(memory_items()).strip()


def _write_items(items: list):
    C.ensure_var()
    body = "\n".join(items)
    MEMORY_FILE.write_text(MEMORY_HEADER + (body + "\n" if body else ""))


def add_memory(fact: str) -> int:
    fact = fact.strip()
    items = memory_items()
    if fact and fact not in (i.split("] ", 1)[-1].strip() for i in items):
        items.append(f"- [{time.strftime('%Y-%m-%d')}] {fact}")
        _write_items(items)
    return len(items)


def forget_memory(arg: str) -> str:
    arg = arg.strip()
    items = memory_items()
    if not items:
        return "🧠 持久记忆本就为空。"
    if arg in ("all", "全部", "*", "clear"):
        _write_items([])
        return "🧠 已清空全部持久记忆。"
    if arg.isdigit():
        n = int(arg)
        if not (1 <= n <= len(items)):
            return f"❌ 序号 {n} 不存在（共 {len(items)} 条）。用 /memory 查看。"
        removed = items.pop(n - 1)
        _write_items(items)
        return f"🧠 已删除：{removed.split('] ', 1)[-1].strip()}"
    keep = [it for it in items if arg not in it]
    if len(keep) == len(items):
        return f"未找到含「{arg}」的记忆。用 /memory 查看。"
    _write_items(keep)
    return f"🧠 已删除 {len(items) - len(keep)} 条含「{arg}」的记忆。"


# ─── Timeout override ──────────────────────────────────────
_session_timeout = TIMEOUT
_TIMEOUT_DEFAULT = object()


def _fmt_timeout(t) -> str:
    return "不限时" if t is None else f"{t}s"


def parse_msg_timeout(content: str):
    m = re.match(r"^!t(off|无|none|\d+)(?:\s+|$)", content, re.IGNORECASE)
    if not m:
        return content, "default"
    spec = m.group(1).lower()
    override = None if spec in ("off", "无", "none", "0") else int(spec)
    return content[m.end() :], override


def _resolve_timeout(items):
    ovs = [it.get("timeout", "default") for it in items]
    if any(o is None for o in ovs):
        return None
    ints = [o for o in ovs if isinstance(o, int)]
    if ints:
        return max(ints)
    return _TIMEOUT_DEFAULT


# ─── Engine（claude / codex）────────────────────────────────
ENGINES = ("claude", "codex")
ENGINE_ALIASES = {
    "claude": "claude",
    "cc": "claude",
    "claudecode": "claude",
    "claude-code": "claude",
    "codex": "codex",
    "cx": "codex",
    "openai": "codex",
}


def _resolve_engine(name: str) -> str:
    return ENGINE_ALIASES.get(name.strip().lower(), "")


DEFAULT_ENGINE = _resolve_engine(_BEH.get("engine", "claude")) or "claude"
_session_engine = DEFAULT_ENGINE

# ─── Model override ────────────────────────────────────────
MODEL_ALIASES = {
    "opus": "claude-opus-4-8",
    "sonnet": "claude-sonnet-5",
    "sonnet5": "claude-sonnet-5",
    "sonnet4": "claude-sonnet-4-6",
    "haiku": "claude-haiku-4-5-20251001",
    "fable": "claude-fable-5",
}


def _resolve_model(name: str) -> str:
    raw = name.strip()
    key = raw.lower()
    if key in MODEL_ALIASES:
        return MODEL_ALIASES[key]
    # 宽容口语写法：sonnet 5 / sonnet-5 / sonnet 5.0 / opus 4.8 …
    norm = re.sub(r"[\s._-]+", "", key)  # 去空格/点/下划线/连字符
    norm = re.sub(r"(\d)0+$", r"\1", norm)  # 5.0→5, 4.80→4.8 尾零收敛
    if norm in MODEL_ALIASES:
        return MODEL_ALIASES[norm]
    return raw


DEFAULT_MODEL = _resolve_model(_BEH.get("default_model", "sonnet"))
# codex 默认不指定模型（用 codex 自己 ~/.codex/config.toml 的默认），除非 behavior.codex_model 配了
DEFAULT_MODEL_CODEX = str(_BEH.get("codex_model", "") or "").strip()
# 会话级模型按引擎分开存：/model 只改当前引擎的
_session_models = {"claude": DEFAULT_MODEL, "codex": DEFAULT_MODEL_CODEX}

# ─── Stop / cancel running task ────────────────────────────
_current_proc = None
_proc_lock = threading.Lock()
_stop_flag = threading.Event()


def _clean_claude_env() -> dict:
    """给 spawn 的 claude 子进程用的干净环境：剥掉 Claude Code 注入的会话变量。

    若 bot 本身是从某个 Claude Code 会话里启动的（如通过 claude 跑 coolestctl），
    进程环境会带 CLAUDECODE=1 / CLAUDE_CODE_CHILD_SESSION=1 等。这些会被子进程继承，
    让我们 spawn 的 `claude -p` 误判自己是嵌套/子会话，从而禁用 Bash 等工具（现象：
    bot 里「bash 用不了」）。这里剥掉它们，让子 claude 当全新顶层会话跑。
    保留 ANTHROPIC_* 等鉴权变量。"""
    return {
        k: v
        for k, v in os.environ.items()
        if k != "CLAUDECODE"
        and k != "CLAUDE_EFFORT"
        and not k.startswith("CLAUDE_CODE_")
    }


def _run_agent(cmd: list, cwd: str, timeout):
    """以 Popen 启动引擎子进程（claude / codex）并登记到 _current_proc，使 /stop 能终止它。
    返回 (returncode, stdout, stderr)；超时则先 kill 再抛 TimeoutExpired。
    timeout=None 表示不限时。"""
    global _current_proc
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=_clean_claude_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    with _proc_lock:
        _current_proc = proc
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        return proc.returncode, out, err
    finally:
        with _proc_lock:
            if _current_proc is proc:
                _current_proc = None


def stop_current_task() -> str:
    """终止当前正在执行的引擎子进程，并清空排队中的批次。"""
    cleared = 0
    while True:
        try:
            mq.get_nowait()
            mq.task_done()
            cleared += 1
        except queue.Empty:
            break

    with _proc_lock:
        proc = _current_proc
    running = proc is not None and proc.poll() is None

    if not running:
        if cleared:
            return f"🟢 当前无正在执行的任务，已清空 {cleared} 个排队任务。"
        return "🟢 当前没有正在执行的任务。"

    _stop_flag.set()
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except Exception:
        proc.kill()
    log.warning("task stopped by /stop (cleared %d queued)", cleared)
    msg = "🛑 已停止正在执行的任务。"
    if cleared:
        msg += f"（另清空 {cleared} 个排队任务）"
    return msg


# ─── Agent call（claude / codex 统一入口）───────────────────
_MEM_PREAMBLE = "以下是你（coolest）跨会话的长期记忆，请始终据此理解与回答；" "如与本次对话内容冲突，以用户最新消息为准：\n"


def _build_claude_cmd(msg: str, sid: str, use_resume: bool, mem: str) -> list:
    cmd = [
        "claude",
        "-p",
        "--dangerously-skip-permissions",
        "--output-format",
        "json",
    ]
    model = _session_models["claude"]
    if model:
        cmd += ["--model", model]
    if mem:
        cmd += ["--append-system-prompt", _MEM_PREAMBLE + mem]
    if use_resume and sid:
        cmd += ["--resume", sid]
    cmd += ["--", msg]
    return cmd


def _build_codex_cmd(msg: str, sid: str, use_resume: bool, mem: str) -> list:
    # codex 没有 --append-system-prompt，持久记忆以前导文本并入消息
    if mem:
        msg = _MEM_PREAMBLE + mem + "\n\n---\n\n" + msg
    cmd = ["codex", "exec"]
    if use_resume and sid:
        cmd += ["resume", sid]
    # --dangerously-bypass-approvals-and-sandbox 与 claude 的
    # --dangerously-skip-permissions 同级：headless 无人审批，安全靠 allowed_senders 白名单
    cmd += [
        "--json",
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
    ]
    model = _session_models["codex"]
    if model:
        cmd += ["-m", model]
    cmd += ["--", msg]
    return cmd


def call_agent(msg: str, fresh: bool = False, timeout=_TIMEOUT_DEFAULT) -> str:
    """调当前引擎（claude / codex）。fresh=True 跳过 resume（一次性，无对话上下文）。
    持久记忆始终注入。timeout: 秒 | None（不限时）| _TIMEOUT_DEFAULT（会话级）。"""
    engine = _session_engine
    sid, proj = load_cfg()
    use_resume = not fresh and bool(sid)
    mem = load_memory()
    _stop_flag.clear()
    epoch = current_epoch()  # 记下起始 epoch；期间若 /new 或 /engine，则结束时不回写 session
    if timeout is _TIMEOUT_DEFAULT:
        timeout = _session_timeout

    for attempt in range(2):
        if engine == "codex":
            cmd = _build_codex_cmd(msg, sid, use_resume, mem)
        else:
            cmd = _build_claude_cmd(msg, sid, use_resume, mem)

        log.info(
            "%s attempt=%d resume=%s fresh=%s mem=%dB timeout=%s model=%s msg=%r",
            engine,
            attempt,
            use_resume,
            fresh,
            len(mem),
            _fmt_timeout(timeout),
            _session_models[engine] or "default",
            msg[:80],
        )
        try:
            rc, stdout_raw, stderr_raw = _run_agent(cmd, proj, timeout)

            if _stop_flag.is_set():
                _stop_flag.clear()
                log.info("%s run stopped by user (/stop)", engine)
                return "🛑 任务已被 /stop 停止。"

            raw_out = strip_ansi(stdout_raw).strip()
            if engine == "codex":
                out, new_sid = _parse_codex_jsonl(raw_out)
            else:
                out, new_sid = _parse_claude_json(raw_out)

            if rc != 0 and not out:
                stderr = strip_ansi(stderr_raw)
                if attempt == 0 and use_resume and _is_session_error(stderr):
                    log.warning("stale session, healing: %s", stderr[:160])
                    clear_session()
                    sid, use_resume = "", False
                    threading.Thread(
                        target=send_feishu,
                        args=("⚠️ 上下文会话已失效，已重置并重试（持久记忆不受影响）…",),
                        daemon=True,
                    ).start()
                    continue
                if attempt == 0:
                    log.warning(
                        "transient error, retry keeping session: %s", stderr[:160]
                    )
                    time.sleep(1.0)
                    continue
                out = f"[exit {rc}] {stderr[:300]}"

            if new_sid and not fresh:
                save_session(new_sid, epoch=epoch)

            log.info(
                "%s done: %d chars, sid=%s→%s",
                engine,
                len(out),
                (sid or "-")[:8],
                (new_sid or "-")[:8],
            )
            return out or "（无输出）"

        except subprocess.TimeoutExpired:
            log.warning("%s timeout (%s)", engine, _fmt_timeout(timeout))
            return (
                f"（处理超时 {_fmt_timeout(timeout)}）可重试，或用 `/timeout <秒>`/`/timeout off` "
                "调整本会话上限，或单条加前缀 `!t<秒>`（如 `!t600 …`）。"
            )
        except FileNotFoundError:
            log.error("%s binary not found", engine)
            return f"❌ 找不到 `{engine}` 可执行文件。" + (
                "先 `npm install -g @openai/codex` 并登录，或 `/engine claude` 切回。"
                if engine == "codex"
                else "请检查 claude 安装。"
            )
        except Exception as e:
            log.error("%s exc: %s", engine, e)
            return f"（内部错误：{e}）"

    return f"（多次尝试均失败，请检查 {engine} 状态）"


# ─── Image / file support ──────────────────────────────────
def _image_key(message_id: str) -> str:
    try:
        r = subprocess.run(
            [
                "lark-cli",
                "api",
                "GET",
                f"/open-apis/im/v1/messages/{message_id}",
                "--as",
                "bot",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        d = json.loads(r.stdout)
        items = d.get("data", {}).get("items", [])
        if not items:
            return ""
        content_raw = items[0].get("body", {}).get("content", "{}")
        content = (
            json.loads(content_raw) if isinstance(content_raw, str) else content_raw
        )
        return content.get("image_key", "")
    except Exception as e:
        log.error("_image_key: %s", e)
        return ""


def download_image(message_id: str) -> str:
    key = _image_key(message_id)
    if not key:
        return ""
    img_path = f"/tmp/feishu_{key}.jpg"
    dl = subprocess.run(
        [
            "lark-cli",
            "im",
            "+messages-resources-download",
            "--message-id",
            message_id,
            "--file-key",
            key,
            "--output",
            img_path,
            "--as",
            "bot",
        ],
        capture_output=True,
        timeout=20,
    )
    return img_path if dl.returncode == 0 else ""


# ─── GitLab helper ─────────────────────────────────────────
def _gitlab_api_base() -> str:
    host = C.gitlab().get("host", "").rstrip("/")
    return host if host.endswith("/api/v4") else host + "/api/v4"


def _gitlab_web_mr(iid) -> str:
    host = C.gitlab().get("host", "").rstrip("/")
    host = host[: -len("/api/v4")] if host.endswith("/api/v4") else host
    path = C.gitlab().get("project_path", "")
    return f"{host}/{path}/-/merge_requests/{iid}"


def gitlab_get(path: str):
    tok = C.gitlab_token()
    if not tok:
        return None
    url = f"{_gitlab_api_base()}{path}"
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": tok})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except Exception as e:
        log.error("gitlab_get %s: %s", path, e)
        return None


# ─── Command handlers ──────────────────────────────────────
def cmd_build() -> str:
    tsv = C.expand(C.nightly().get("status_tsv", ""))
    if not tsv or not Path(tsv).exists():
        return "⚠️ nightly-build 日志未配置或不存在（config.nightly.status_tsv）"
    lines = [l for l in Path(tsv).read_text().splitlines() if l.strip()]
    if not lines:
        return "⚠️ nightly-build 无记录"
    p = lines[-1].split("\t")
    ts = p[0] if len(p) > 0 else "?"
    status = p[1] if len(p) > 1 else "?"
    head = p[2] if len(p) > 2 else "?"
    dur = p[3] if len(p) > 3 else "?"
    note = p[5] if len(p) > 5 else ""
    icon = "✅" if status == "OK" else "❌"
    out = [
        "**nightly-build 最新**",
        f"{icon} {status}  ·  {ts}",
        f"commit: `{head}`  耗时: {dur}",
    ]
    if note and status != "OK":
        out.append(f"原因: {note}")
    return "\n".join(out)


def cmd_mrs() -> str:
    author = C.gitlab().get("author_id", 0)
    if not author:
        return "⚠️ 未配置 gitlab.author_id，/mrs 不可用"
    mrs = gitlab_get(
        f"/merge_requests?author_id={author}&state=opened&scope=all&per_page=10"
    )
    if mrs is None:
        return "⚠️ 获取 MR 失败（检查 GitLab token）"
    if not mrs:
        return "✅ 当前无 open MR"
    lines = [f"**我的 Open MR（{len(mrs)} 条）**"]
    for mr in mrs:
        iid = mr.get("iid", "?")
        title = mr.get("title", "")[:45]
        draft = "**[Draft]** " if mr.get("draft") or mr.get("work_in_progress") else ""
        # MR 号用加粗纯文本、URL 单独一行：避免 `[!iid](url)` 在飞书手机端把号吞掉
        # （手机端 lark_md 对方括号内 `!` 开头 + 紧跟链接的处理与电脑端不同）。
        lines.append(f"- **!{iid}** {draft}{title}\n  {_gitlab_web_mr(iid)}")
    return "\n".join(lines)


def fetch_weather(city: str, fmt: str = "%C+%t+H:%h+W:%w", tries: int = 3) -> str:
    """从 wttr.in 取天气，失败重试（该免费服务间歇超时/限流）。失败返回 ""。"""
    url = f"https://wttr.in/{urllib.parse.quote(city)}?format={fmt}&m"
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/7.68"})
            with urllib.request.urlopen(req, timeout=8) as r:
                txt = r.read().decode().strip()
            # wttr.in 限流时会返回包含 "Unknown"/"Sorry" 的提示文本，视为失败
            if txt and "Unknown" not in txt and "Sorry" not in txt:
                return txt
        except Exception:
            pass
        if i < tries - 1:
            time.sleep(1.5)
    return ""


def cmd_weather(city: str = None) -> str:
    city = city or C.module("startup_greeting").get("city", "北京")
    txt = fetch_weather(city)
    return f"🌤️ **{city} 天气**：{txt}" if txt else f"⚠️ {city} 天气获取失败（wttr.in 暂时不可用，稍后再试）"


_HELP = (
    "**coolest bot 指令**\n\n"
    "**对话控制**\n"
    "- 普通消息 — 默认保留上下文持续对话\n"
    "- `!! <消息>` — 本条不带对话上下文（独立新问题，持久记忆仍生效）\n"
    "- `!t<秒> <消息>` / `!toff <消息>` — 仅本条改 claude 超时（如 `!t600 …`、`!toff …` 不限时）\n"
    "- `/timeout <秒|off|reset>` — 改本会话超时\n"
    "- `/heartbeat <秒|off|reset>` — 改/关进度提醒（长任务震动太频可关）\n"
    "- `/config` 查看全部 · `/config <键>` 查看 · `/config <键> <值>` 改（持久，重启保留）\n"
    "- `/engine <claude|codex>` — 一键切换对话引擎（上下文/模型按引擎独立保存）\n"
    "- `/model <opus|sonnet|haiku|fable|reset>` — 改当前引擎的本会话模型（codex 下原样传 model id）\n"
    "- `/new` — 清空会话，下一条起全新对话（持久记忆保留）\n"
    "- `/stop` — 立即停止正在执行的任务（即使没超时/没完成），并清空排队\n\n"
    "**持久记忆（跨会话）**\n"
    "- `/remember <事实>` — 长期记住一条事实\n"
    "- `/forget <序号|关键词|all>` — 删除记忆\n"
    "- `/memory` — 查看当前持久记忆\n\n"
    "**快捷指令**\n"
    "- `/build` — nightly-build 最新状态\n"
    "- `/mrs` — 我的 open MR 列表\n"
    "- `/weather [城市]` — 天气\n"
    "- `/remind <时间> <内容>` — 定时提醒（到点橙卡）；`/remind list` 查看 · `/remind del <序号>` 删\n"
    "- `/cd [路径]` — 查看/切换 Claude 工作目录\n"
    "- `/tasks` — 列出在跑超 1 分钟的 claude 任务\n"
    "- `/tmux [目标 命令|cap 目标]` — 给 tmux 窗口发命令并回显（需 `/config tmux_send on`）\n"
    "- `/version` — 查看当前版本\n"
    "- `/update` — 去规范代码源/当前仓库找更新版本，有就 git pull + 重启（无文件拷贝）\n"
    "- `/help` — 显示本帮助"
)


def cmd_update_self() -> str:
    """自更新：后台拉起 coolestctl update，去规范代码源/当前仓库找更新版本，
    有新版本则就地 git pull + 重启（无文件拷贝）。detached 执行以扛重启。"""
    ctl = C.CODE_DIR / "coolestctl"
    if not ctl.exists():
        return "⚠️ 找不到 coolestctl，无法自更新"
    try:
        subprocess.Popen(
            ["bash", str(ctl), "update", "--pull", "--from-bot"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        return f"⚠️ 启动更新失败：{e}"
    return (
        f"🔄 正在检查更新（当前 v{C.version()}）：去规范代码源/当前仓库找更新版本…\n"
        "有新版本会自动重启（重启后发开机问候）；已是最新则不动。"
    )


def cmd_new(args: str = "") -> str:
    clear_session()
    n = len(memory_items())
    extra = f"（持久记忆 {n} 条仍保留）" if n else ""
    return f"✅ 会话已重置，下一条消息将开启新对话。{extra}"


def cmd_cd(args: str = "") -> str:
    if not args.strip():
        _, proj = load_cfg()
        return f"📁 当前工作目录：`{proj}`"
    path = Path(C.expand(args.strip())).resolve()
    if not path.is_dir():
        return f"❌ 目录不存在：`{path}`"
    C.ensure_var()
    PROJECT_FILE.write_text(str(path))
    return f"📁 工作目录已切换为：`{path}`"


def cmd_remember(args: str = "") -> str:
    if not args.strip():
        return "用法：`/remember <要长期记住的事实>`（跨会话）"
    n = add_memory(args)
    return f"🧠 已记住（共 {n} 条）：{args.strip()}"


def cmd_forget(args: str = "") -> str:
    if not args.strip():
        return "用法：`/forget <序号>` | `/forget <关键词>` | `/forget all`"
    return forget_memory(args)


def cmd_memory(args: str = "") -> str:
    items = memory_items()
    if not items:
        return "🧠 持久记忆为空。用 `/remember <事实>` 添加。"
    body = "\n".join(
        f"{i+1}. {it.split('] ', 1)[-1].strip()}" for i, it in enumerate(items)
    )
    return f"**🧠 持久记忆（{len(items)} 条）**\n{body}"


def cmd_version(args: str = "") -> str:
    return f"📦 coolest v{C.version()}（代码：{C.CODE_DIR}）"


# ─── /remind 定时提醒 ──────────────────────────────────────
# 提醒持久化到 var/reminders.json，reminder_thread 轮询到点用 🟠橙卡推送；
# 落盘 → 扛重启/OOM（供 supervisor 拉回后继续待触发）。
REMINDERS_FILE = C.VAR_DIR / "reminders.json"
_reminders_lock = threading.Lock()
# 新提醒写入/删除时 set()，唤醒 reminder_thread 立即重算下次唤醒时刻（事件驱动，非固定轮询）
_reminder_wake = threading.Event()


def _load_reminders() -> list:
    try:
        if REMINDERS_FILE.exists():
            return json.loads(REMINDERS_FILE.read_text() or "[]")
    except Exception as e:
        log.error("load reminders: %s", e)
    return []


def _save_reminders(items: list):
    try:
        tmp = str(REMINDERS_FILE) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(REMINDERS_FILE))
    except Exception as e:
        log.error("save reminders: %s", e)


def parse_when(s: str, now: float = None):
    """把中英文时间表达解析成目标 epoch（失败返回 None）。now 便于单测注入。
    支持：相对「30分钟后 / 2小时后 / 90s / 1天后」；绝对「明天9:00 / 今天20点 / 18:30」。
    """
    now = now if now is not None else time.time()
    base = dt.datetime.fromtimestamp(now)
    t = (s or "").strip()
    m = re.match(
        r"^(\d+)\s*(秒|s|sec|分钟|分|min|m|小时|时|h|hour|天|日|day|d)\s*(后|later)?$",
        t,
        re.I,
    )
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        mult = (
            1
            if unit in ("秒", "s", "sec")
            else 60
            if unit in ("分钟", "分", "min", "m")
            else 3600
            if unit in ("小时", "时", "h", "hour")
            else 86400
        )
        return now + n * mult
    day_off = 0
    dmatch = re.match(r"^(今天|明天|后天|tomorrow|today)?\s*(.*)$", t)
    label, rest = dmatch.group(1), dmatch.group(2)
    if label in ("明天", "tomorrow"):
        day_off = 1
    elif label == "后天":
        day_off = 2
    hm = re.match(r"^(\d{1,2})\s*[:：点]\s*(\d{1,2})?\s*分?$", rest.strip())
    if hm:
        hh, mm = int(hm.group(1)), int(hm.group(2) or 0)
        if hh > 23 or mm > 59:
            return None
        target = base.replace(
            hour=hh, minute=mm, second=0, microsecond=0
        ) + dt.timedelta(days=day_off)
        if target.timestamp() <= now and day_off == 0:
            target += dt.timedelta(days=1)  # 只写了时刻且今天已过 → 顺延到明天
        return target.timestamp()
    return None


def _fmt_at(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch).strftime("%m-%d %H:%M")


_REMIND_USAGE = (
    "用法：`/remind <时间> <内容>`\n"
    "例：`/remind 30分钟后 起身活动` · `/remind 明天9:00 站会` · `/remind 18:30 下班`\n"
    "管理：`/remind list` 查看 · `/remind del <序号>` 删除"
)


def cmd_remind(args: str = "") -> str:
    a = (args or "").strip()
    if not a or a in ("list", "ls", "列表"):
        with _reminders_lock:
            items = sorted(_load_reminders(), key=lambda x: x.get("at", 0))
        if not items:
            return "**🔔 提醒**\n" + _REMIND_USAGE
        lines = [
            f"{i+1}. [{_fmt_at(it['at'])}] {it['text']}" for i, it in enumerate(items)
        ]
        return "**🔔 待触发提醒（%d）**\n%s" % (len(items), "\n".join(lines))
    d = re.match(r"^(del|rm|delete|删除|删)\s+(\d+)$", a, re.I)
    if d:
        idx = int(d.group(2)) - 1
        with _reminders_lock:
            items = sorted(_load_reminders(), key=lambda x: x.get("at", 0))
            if 0 <= idx < len(items):
                gone = items.pop(idx)
                _save_reminders(items)
                _reminder_wake.set()
                return f"🗑️ 已删除：[{_fmt_at(gone['at'])}] {gone['text']}"
        return "没有这个序号，先 `/remind list` 看看。"
    # 新建：首段当时间；若首段解析失败，再试「前两段合并」（如 "明天 9:00"）
    when, text = None, ""
    p1 = a.split(None, 1)
    if p1:
        when = parse_when(p1[0])
        text = p1[1].strip() if len(p1) > 1 else ""
    if when is None:
        p2 = a.split(None, 2)
        if len(p2) >= 2:
            when = parse_when(p2[0] + p2[1])
            if when is not None:
                text = p2[2].strip() if len(p2) > 2 else ""
    if when is None:
        return "没看懂时间。" + _REMIND_USAGE
    if not text:
        return "提醒内容不能为空：`/remind <时间> <内容>`"
    item = {"id": int(now_ms()), "at": when, "text": text, "target": owner()}
    with _reminders_lock:
        items = _load_reminders()
        items.append(item)
        _save_reminders(items)
    _reminder_wake.set()
    return f"✅ 已设提醒：**[{_fmt_at(when)}]** {text}"


def now_ms() -> int:
    return int(time.time() * 1000)


def reminder_thread():
    """事件驱动的提醒调度：处理到点提醒 → 睡到「下一条最近提醒」的时刻（而非固定 15s
    轮询，几乎零延迟且不空转）；新增/删除提醒会 set(_reminder_wake) 立即唤醒重算。
    上限 3600s 兜底：防外部直接改 reminders.json（不经 cmd_remind、不会 set 事件）时错过。
    """
    while True:
        try:
            now = time.time()
            due = []
            with _reminders_lock:
                items = _load_reminders()
                keep = [it for it in items if it.get("at", 0) > now]
                due = [it for it in items if it.get("at", 0) <= now]
                if due:
                    _save_reminders(keep)
            for it in due:
                send_card(
                    "🔔 提醒",
                    it.get("text", ""),
                    uid=it.get("target") or owner(),
                    template="orange",
                )
                log.info("reminder fired: %s", str(it.get("text", ""))[:40])
            # 算出到下一条最近提醒还有多久，睡到那个时刻（有新增/删除会被 wake 提前唤醒）
            with _reminders_lock:
                future = [
                    it.get("at", 0)
                    for it in _load_reminders()
                    if it.get("at", 0) > time.time()
                ]
            nap = (min(future) - time.time()) if future else 3600
            nap = max(1.0, min(nap, 3600.0))
            _reminder_wake.wait(nap)
            _reminder_wake.clear()
        except Exception as e:
            log.error("reminder_thread: %s", e)
            time.sleep(15)


# 指令分派表：别名 → handler(args:str)->str。集中注册，handle_command 保持低复杂度。
def _build_commands() -> dict:
    table: dict = {}

    def reg(names, fn):
        for n in names:
            table[n] = fn

    reg(("build", "构建", "b"), lambda a: cmd_build())
    reg(("mrs", "mr", "merge"), lambda a: cmd_mrs())
    reg(("weather", "天气", "w"), lambda a: cmd_weather(a or None))
    reg(("new", "reset", "重置"), cmd_new)
    reg(("cd", "chdir", "dir"), cmd_cd)
    reg(("remember", "记住", "rem"), cmd_remember)
    reg(("forget", "忘记", "fgt"), cmd_forget)
    reg(("memory", "记忆", "mem"), cmd_memory)
    reg(("stop", "停止", "停", "cancel", "abort", "取消任务"), lambda a: stop_current_task())
    reg(("update", "更新", "升级"), lambda a: cmd_update_self())
    reg(("version", "版本", "ver", "v"), cmd_version)
    reg(("tasks", "任务", "task"), lambda a: cmd_tasks())
    reg(("tmux", "窗口"), cmd_tmux)
    reg(("timeout", "超时", "to"), cmd_timeout)
    reg(("heartbeat", "心跳", "提醒", "hb"), cmd_heartbeat)
    reg(("remind", "提醒我", "remindme", "闹钟"), cmd_remind)
    reg(("config", "配置", "cfg"), cmd_config)
    reg(("model", "模型", "m"), cmd_model)
    reg(("engine", "引擎", "eng"), cmd_engine)
    reg(("help", "帮助", "h", "?"), lambda a: _HELP)
    return table


_COMMANDS = None


def handle_command(text: str):
    global _COMMANDS
    if _COMMANDS is None:
        _COMMANDS = _build_commands()
    text = text.strip()
    if not text.startswith("/"):
        return None
    parts = text[1:].split(None, 1)
    cmd = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""
    fn = _COMMANDS.get(cmd)
    return fn(args) if fn else None


def cmd_timeout(args: str) -> str:
    global _session_timeout
    a = args.strip().lower()
    if not a:
        return (
            f"⏱ 当前会话超时：**{_fmt_timeout(_session_timeout)}**（默认 {TIMEOUT}s）\n"
            "- `/timeout <秒>` 设新值（≥10）\n- `/timeout off` 取消限时\n"
            "- `/timeout reset` 恢复默认\n"
            "单条临时改：消息前缀 `!t<秒>` 或 `!toff`。"
        )
    if a in ("off", "0", "无", "none", "disable", "取消", "去掉"):
        _session_timeout = None
        return "⏱ 已取消本会话超时限制。\n⚠️ 长任务会一直占用串行队列；卡住可 `/stop` 或 `/timeout reset`。"
    if a in ("reset", "default", "默认", "恢复"):
        _session_timeout = TIMEOUT
        return f"⏱ 已恢复默认超时 {TIMEOUT}s。"
    if a.isdigit():
        n = int(a)
        if n < 10:
            return "❌ 超时太小（至少 10s）。"
        _session_timeout = n
        return f"⏱ 本会话超时已设为 {n}s（`/timeout reset` 恢复默认）。"
    return "用法：`/timeout <秒>` | `/timeout off` | `/timeout reset`"


def cmd_heartbeat(args: str = "") -> str:
    """进度提醒（"还在思考"）的间隔控制：/heartbeat <秒> | off | reset。"""
    global _session_heartbeat
    a = args.strip().lower()
    cur = (
        "关闭"
        if not _session_heartbeat or _session_heartbeat <= 0
        else f"{_session_heartbeat}s"
    )
    if not a:
        return (
            f"💓 当前进度提醒间隔：**{cur}**（默认 {DEFAULT_HEARTBEAT}s，0=关闭）\n"
            "- `/heartbeat <秒>` 设间隔（≥10）\n- `/heartbeat off` 关闭（长任务不再震）\n"
            "- `/heartbeat reset` 恢复默认\n"
            "_想永久改：编辑 config.json 的 behavior.heartbeat。_"
        )
    if a in ("off", "0", "无", "none", "关", "关闭", "取消"):
        _session_heartbeat = 0
        return "💓 已关闭进度提醒，长任务执行时不再周期推送（省得手机一直震）。"
    if a in ("reset", "default", "默认", "恢复", "on"):
        _session_heartbeat = DEFAULT_HEARTBEAT
        return f"💓 已恢复默认提醒间隔 {DEFAULT_HEARTBEAT}s。"
    if a.isdigit():
        n = int(a)
        if n < 10:
            return "❌ 间隔太小（至少 10s）。"
        _session_heartbeat = n
        return f"💓 进度提醒间隔已设为 {n}s（`/heartbeat off` 关闭）。"
    return "用法：`/heartbeat <秒>` | `/heartbeat off` | `/heartbeat reset`"


def _refresh_behavior_runtime():
    """从 config 重新加载 behavior 到运行期（/config set|reload 后调用），
    使持久改动立即生效（同时重置会话级临时设置为新的默认值）。"""
    global TIMEOUT, DEFAULT_MODEL, DEFAULT_MODEL_CODEX, DEFAULT_HEARTBEAT, DEFAULT_ENGINE
    global _session_timeout, _session_heartbeat, _session_engine
    beh = C.behavior()
    TIMEOUT = int(beh.get("timeout", 300))
    DEFAULT_MODEL = _resolve_model(beh.get("default_model", "sonnet"))
    DEFAULT_MODEL_CODEX = str(beh.get("codex_model", "") or "").strip()
    DEFAULT_HEARTBEAT = int(beh.get("heartbeat", 0))
    DEFAULT_ENGINE = _resolve_engine(beh.get("engine", "claude")) or "claude"
    _session_timeout = TIMEOUT
    _session_models["claude"] = DEFAULT_MODEL
    _session_models["codex"] = DEFAULT_MODEL_CODEX
    _session_heartbeat = DEFAULT_HEARTBEAT
    _session_engine = DEFAULT_ENGINE


def _coerce(s: str):
    """把字符串值转成合适类型：true/false → bool；整数 → int；否则原样字符串。"""
    t = s.strip()
    low = t.lower()
    if low in ("true", "yes", "on", "是"):
        return True
    if low in ("false", "no", "off", "否"):
        return False
    if re.fullmatch(r"-?\d+", t):
        return int(t)
    return t


# /config set 的友好 key 别名 → 实际点路径（容忍 `/config set tmux_monitor on` 等简写）
_MODULE_NAMES = (
    "startup_greeting",
    "morning_summary",
    "tmux_monitor",
    "mr_monitor",
    "tmux_send",
)
_CONFIG_KEY_ALIASES = {
    "mr": "modules.mr_monitor.enabled",
    "morning": "modules.morning_summary.enabled",
    "早报": "modules.morning_summary.enabled",
    "greeting": "modules.startup_greeting.enabled",
    "开机问候": "modules.startup_greeting.enabled",
    "heartbeat": "behavior.heartbeat",
    "心跳": "behavior.heartbeat",
    "timeout": "behavior.timeout",
    "超时": "behavior.timeout",
    "model": "behavior.default_model",
    "模型": "behavior.default_model",
    "engine": "behavior.engine",
    "引擎": "behavior.engine",
    "codex_model": "behavior.codex_model",
    "owner": "owner_open_id",
    "机主": "owner_open_id",
}


def _normalize_config_key(key: str) -> str:
    """裸模块名 → modules.<名>.enabled；常见简写 → 实际点路径。"""
    if "." in key:
        return key
    if key in _MODULE_NAMES:
        return f"modules.{key}.enabled"
    return _CONFIG_KEY_ALIASES.get(key, key)


def cmd_config(args: str = "") -> str:
    """持久改本机 config.json（重启保留），区别于 /timeout·/model·/heartbeat 的会话级。

    语法（带参数=改，不带=查）：
      /config                  查看全部
      /config <键>             查看某项，如 /config heartbeat
      /config <键> <值>        修改某项，如 /config tmux_monitor on
      /config reload           重新加载 config.json
    """
    parts = args.strip().split(None, 1)
    head = parts[0] if parts else ""

    # 无参数 → 查看全部
    if not head or head in ("show", "查看"):
        try:
            txt = C.CONFIG_FILE.read_text()
        except Exception:
            txt = "(无 config.json)"
        if len(txt) > 1400:
            txt = txt[:1400] + "\n…(截断)"
        return f"**📄 config.json**\n`{C.CONFIG_FILE}`\n```json\n{txt}\n```"

    # reload 保留字
    if head in ("reload", "重载", "重新加载"):
        C.reload()
        _refresh_behavior_runtime()
        return "✅ 已重新加载 config.json（手动编辑后也可这样应用，无需重启）。"

    key = _normalize_config_key(head)
    alias = f"（识别为 `{key}`）" if key != head else ""

    # 只有 key → 查看
    if len(parts) == 1:
        return f"`{head}`{alias} = {C.get(key)!r}"

    # key + 值 → 修改
    val = _coerce(parts[1])
    try:
        C.set_value(key, val)
    except Exception as e:
        return f"❌ 写入失败：{e}"
    _refresh_behavior_runtime()
    note = ""
    if key.startswith("modules.") or key == "bot_open_id":
        note = "\n⚠️ 该项（模块开关 / bot_open_id）需 `coolestctl restart` 才完全生效。"
    return f"✅ 已持久化：`{head}`{alias} = {val!r}（重启保留）。{note}"


def cmd_model(args: str) -> str:
    engine = _session_engine
    a = args.strip()
    al = a.lower()
    cur = _session_models[engine] or "（引擎默认）"
    default = DEFAULT_MODEL if engine == "claude" else (DEFAULT_MODEL_CODEX or "引擎默认")
    if not a:
        tip = (
            "- `/model <名字>` 切换（别名："
            + "、".join(f"`{k}`→{v}" for k, v in MODEL_ALIASES.items())
            + "）\n"
            if engine == "claude"
            else "- `/model <model id>` 切换（如 `gpt-5.2`；无别名，原样传给 codex）\n"
        )
        return (
            f"🧠 当前引擎 **{engine}** 模型：**{cur}**（默认 {default}）\n"
            + tip
            + "- `/model reset` 恢复默认\n_会话级，只改当前引擎，下一条消息起生效；重启复位。_"
        )
    if al in ("reset", "default", "off", "默认", "恢复", "取消"):
        _session_models[engine] = (
            DEFAULT_MODEL if engine == "claude" else DEFAULT_MODEL_CODEX
        )
        return f"🧠 已恢复 {engine} 默认模型 **{_session_models[engine] or '（引擎默认）'}**。"
    resolved = _resolve_model(a) if engine == "claude" else a
    _session_models[engine] = resolved
    note = f"（别名 {a} → {resolved}）" if resolved != a else ""
    return (
        f"🧠 本会话 {engine} 模型已设为 **{resolved}**{note}，下一条消息起生效。\n"
        f"⚠️ 若为无效 model id，{engine} 调用会报错，用 `/model reset` 撤销。"
    )


def cmd_engine(args: str) -> str:
    """一键切换对话引擎：/engine claude | codex。会话/模型按引擎分开保存。"""
    global _session_engine, _session_epoch
    a = args.strip().lower()
    codex_ok = bool(shutil.which("codex"))
    if not a or a in ("show", "查看", "status"):
        return (
            f"🚂 当前引擎：**{_session_engine}**（默认 {DEFAULT_ENGINE}）\n"
            f"- claude：{'✅ 可用' if shutil.which('claude') else '❌ 未安装'}\n"
            f"- codex：{'✅ 可用' if codex_ok else '❌ 未安装（npm install -g @openai/codex 并登录）'}\n"
            "- `/engine claude` / `/engine codex` 切换（各自的对话上下文、模型独立保存）\n"
            "- 持久改默认：`/config behavior.engine codex`\n"
            "_会话级切换重启复位；切换不清对话，切回可续聊。_"
        )
    target = _resolve_engine(a)
    if not target:
        return f"❌ 未知引擎 `{a}`。可选：`claude`、`codex`。"
    if target == _session_engine:
        return f"🚂 已经在用 **{target}**。"
    if target == "codex" and not codex_ok:
        return "❌ codex CLI 未安装：`npm install -g @openai/codex`，装好并 `codex login` 后再切。"
    with _epoch_lock:
        _session_epoch += 1  # 在途调用结束后不回写 session，避免串到新引擎的文件
    _session_engine = target
    sf = _session_file()
    resumed = (
        "将续上该引擎此前的对话" if (sf.exists() and sf.read_text().strip()) else "该引擎暂无历史对话，将开新会话"
    )
    return (
        f"🚂 引擎已切换为 **{target}**，下一条消息起生效（{resumed}）。\n"
        f"模型：{_session_models[target] or '（引擎默认）'}，可用 `/model` 调整。"
    )


# ─── Batch processing ──────────────────────────────────────
def process_batch(sender: str, items: list) -> str:
    fresh = any(item.get("fresh", False) for item in items)
    to = _resolve_timeout(items)

    if len(items) == 1:
        item = items[0]
        if item["mtype"] == "image":
            path = download_image(item["message_id"])
            if not path:
                return "（图片下载失败）"
            prompt = f"用户发来了一张图片，已保存到 {path}。" "请用 Read 工具读取并分析这张图片，描述你看到的内容。"
            return call_agent(prompt, fresh=fresh, timeout=to)
        return call_agent(item["content"], fresh=fresh, timeout=to)

    parts = []
    for i, item in enumerate(items, 1):
        if item["mtype"] == "image":
            path = download_image(item["message_id"])
            label = f"图片（已保存到 {path}，用 Read 工具分析）" if path else "图片（下载失败）"
            parts.append(f"[消息 {i}] {label}")
        elif item["mtype"] == "file":
            parts.append(f"[消息 {i}] 文件：{item['content'] or '（附件）'}")
        else:
            text = item["content"].strip()
            if text:
                parts.append(f"[消息 {i}] {text}")

    combined = f"用户连续发来了 {len(items)} 条消息，请整体理解后统一回复：\n\n" + "\n\n".join(parts)
    log.info(
        "batch %d msgs → combined %d chars, fresh=%s", len(items), len(combined), fresh
    )
    return call_agent(combined, fresh=fresh, timeout=to)


# ─── Per-sender batch buffer ────────────────────────────────
class BatchBuffer:
    def __init__(self):
        self._items: dict = {}
        self._timers: dict = {}
        self._lock = threading.Lock()

    def add(self, sender: str, item: dict) -> bool:
        with self._lock:
            bucket = self._items.setdefault(sender, [])
            is_first = len(bucket) == 0
            bucket.append(item)
            old = self._timers.pop(sender, None)
            if old:
                old.cancel()
            if len(bucket) >= MAX_BATCH:
                items = bucket[:]
                self._items[sender] = []
                threading.Thread(
                    target=_enqueue_batch, args=(sender, items), daemon=True
                ).start()
            else:
                t = threading.Timer(BATCH_WINDOW, self._flush, args=(sender,))
                t.daemon = True
                self._timers[sender] = t
                t.start()
        return is_first

    def _flush(self, sender: str):
        with self._lock:
            items = self._items.pop(sender, [])
            self._timers.pop(sender, None)
        if items:
            _enqueue_batch(sender, items)


_batcher = BatchBuffer()


def _enqueue_batch(sender: str, items: list):
    mq.put((sender, items))


# ─── Worker ────────────────────────────────────────────────
mq: queue.Queue = queue.Queue()


def worker():
    while True:
        sender, items = mq.get()
        stop_ev = threading.Event()
        threading.Thread(
            target=heartbeat_thread, args=(sender, stop_ev), daemon=True
        ).start()
        try:
            resp = process_batch(sender, items)
            send_feishu(resp, uid=sender)
        except Exception as e:
            log.error("worker exc: %s", e)
            send_card(
                "⚠️ 任务出错", f"处理你的消息时出错，需你留意：\n\n{_hl(e)}", uid=sender, template="red"
            )
        finally:
            stop_ev.set()
            mq.task_done()


# ─── Task monitor (tmux claude agents) ─────────────────────
def _fmt_dur(sec: int) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"


def _hl(v) -> str:
    """卡片里高亮一个值：加粗 + 蓝色。飞书卡片无行内 code，用它做等效视觉强调。"""
    return f'**<font color="blue">{v}</font>**'


def format_task_event(e: dict) -> str:
    """tmux 任务完成卡片的正文（不含标题，标题由卡片 header 承担）。"""
    lines = [
        f"**窗口:** {_hl(e.get('win', '?'))}",
        f"**耗时:** {_fmt_dur(e.get('elapsed', 0))}",
    ]
    first = (e.get("first") or "").strip()
    if first:
        lines.append(f"**首句:** {first}")
    return "\n".join(lines)


def tmux_monitor_watcher(events_dir: str):
    os.makedirs(events_dir, exist_ok=True)
    while True:
        try:
            for name in sorted(os.listdir(events_dir)):
                if not name.endswith(".json"):
                    continue
                path = os.path.join(events_dir, name)
                try:
                    with open(path) as f:
                        e = json.load(f)
                except Exception:
                    os.remove(path)
                    continue
                send_card("✅ tmux 任务完成", format_task_event(e), template="green")
                log.info("tmux_monitor push: %s %ds", e.get("win"), e.get("elapsed"))
                os.remove(path)
        except Exception as ex:
            log.error("tmux_monitor_watcher: %s", ex)
        time.sleep(TMUX_MONITOR_POLL)


def cmd_tasks() -> str:
    tm = C.module("tmux_monitor")
    start_dir = tm.get("start_dir", "/tmp/coolest-tmux_monitor")
    thresh = int(tm.get("threshold", 60))
    try:
        names = [n for n in os.listdir(start_dir) if n.endswith(".start")]
    except FileNotFoundError:
        names = []
    now = int(time.time())
    rows = []
    for n in names:
        try:
            with open(os.path.join(start_dir, n)) as f:
                raw = f.read().split("\t", 1)
            elapsed = now - int(raw[0])
            first = raw[1] if len(raw) > 1 else ""
        except Exception:
            continue
        if elapsed >= thresh:
            rows.append((elapsed, first))
    if not rows:
        return "🟢 当前没有运行超过 1 分钟的 claude 任务。"
    rows.sort(reverse=True)
    body = "\n".join(f"- {_fmt_dur(el)}  {fst or '(无首句)'}" for el, fst in rows)
    return f"**⏳ 在跑的长任务（{len(rows)}）**\n{body}"


# ─── /tmux：向 tmux 窗口/pane 发命令（默认关，modules.tmux_send.enabled）────
def _tmux(*args, timeout=8):
    """跑一条 tmux 命令，返回 (rc, stdout, stderr)。"""
    try:
        r = subprocess.run(
            ["tmux", *args], capture_output=True, text=True, timeout=timeout
        )
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", "未找到 tmux"
    except Exception as e:
        return 1, "", str(e)


def _tmux_targets() -> list:
    """当前所有 pane 目标（session:window.pane 列表）。"""
    rc, out, _ = _tmux(
        "list-panes", "-a", "-F", "#{session_name}:#{window_index}.#{pane_index}"
    )
    return [l.strip() for l in out.splitlines() if l.strip()] if rc == 0 else []


def _tmux_resolve(target: str):
    """把用户给的目标归一到真实 pane，返回 (resolved|None, 可用目标列表)。
    - 只取首个空白 token（防止把命令/换行/@人 等当成目标的一部分）；
    - 精确匹配 session:window.pane；
    - 只给到 window（无 .pane）→ 默认该 window 的 pane .0（如 4 → 0:4.0）；
    - 无法解析则返回 (None, panes) 交给调用方给友好提示。"""
    panes = _tmux_targets()
    toks = (target or "").replace("\\n", " ").strip().split()
    t = toks[0] if toks else ""
    if not t:
        return None, panes
    if ":" not in t:
        t = "0:" + t  # 没带冒号 → 默认 session 0，按 tab.pane（如 0.0/3.0）解析
    if t in panes:
        return t, panes
    # 只给到 window（无 .pane）→ 默认 pane .0（如 4 → 0:4.0、0:4 → 0:4.0）
    if "." not in t.split(":", 1)[1]:
        cand = t + ".0"
        if cand in panes:
            return cand, panes
    same_win = [p for p in panes if p.rsplit(".", 1)[0] == t]
    if same_win:
        return same_win[0], panes
    return None, panes


def _tmux_bad_target(target: str, panes: list) -> str:
    raw = ((target or "").strip().split() or [target])[0]
    listing = "、".join(f"`{p}`" for p in panes) if panes else "（当前无 tmux pane）"
    return f"⚠️ 目标无效：`{raw}`。可用目标：{listing}\n（用 `/tmux` 看详情）"


def _tmux_capture(target: str, n=None, header: bool = True) -> str:
    resolved, panes = _tmux_resolve(target)
    if not resolved:
        return _tmux_bad_target(target, panes)
    target = resolved
    rc, out, err = _tmux("capture-pane", "-p", "-t", target)
    if rc != 0:
        return f"⚠️ 抓屏失败（目标 `{target}`）：{err.strip()}"
    lines = out.rstrip("\n").split("\n")
    if n:
        lines = lines[-n:]
    body = "\n".join(lines).rstrip() or "(空)"
    block = f"```\n{body}\n```"
    return f"**🖥 `{target}` 最近 {len(lines)} 行**\n{block}" if header else block


def _tmux_list() -> str:
    rc, out, err = _tmux(
        "list-panes",
        "-a",
        "-F",
        "#{session_name}:#{window_index}.#{pane_index}\t"
        "#{window_name}\t#{pane_current_command}",
    )
    if rc != 0:
        return f"⚠️ 列 tmux 失败（无 tmux 会话？）：{err.strip()}"
    lines = [l for l in out.splitlines() if l.strip()]
    if not lines:
        return "（当前无 tmux pane）"
    rows = []
    for l in lines:
        p = l.split("\t")
        tgt = p[0]
        name = p[1] if len(p) > 1 else ""
        cmd = p[2] if len(p) > 2 else ""
        rows.append(f"- `{tgt}`  {name}  ({cmd})")
    return (
        "**🖥 tmux 窗口/pane**\n"
        + "\n".join(rows)
        + "\n\n用法：`/tmux <目标>` 看屏 · `/tmux <目标> <命令>` 发命令并回显"
    )


def _tmux_send(target: str, command: str) -> str:
    resolved, panes = _tmux_resolve(target)
    if not resolved:
        return _tmux_bad_target(target, panes)
    target = resolved
    rc, _, err = _tmux("send-keys", "-t", target, "-l", command)
    if rc != 0:
        return f"⚠️ 发送失败（目标 `{target}`）：{err.strip()}"
    _tmux("send-keys", "-t", target, "Enter")  # 回车提交
    time.sleep(1.5)  # 等输出
    n = int(C.module("tmux_send").get("capture_lines", 25))
    cap = _tmux_capture(target, n, header=False)
    return f"📤 已发送到 `{target}`：`{command}`\n\n回显：\n{cap}"


_TMUX_HELP = (
    "**🖥 /tmux — 给 tmux 窗口/pane 发命令**\n"
    "_默认关闭（=远程执行）；开启：`/config tmux_send on`（即时生效，无需重启）。_\n\n"
    "- `/tmux` — 列出所有窗口/pane（拿到目标，如 `0:4` 或 `0:4.0`）\n"
    "- `/tmux <目标>` — 只给目标=看屏（抓该 pane 当前屏幕）\n"
    "- `/tmux <目标> <命令>` — 向该 pane 发命令并回车，停 1.5s 后回显屏幕\n"
    "  例：`/tmux 0:4 继续` 给 0:4 里的 claude 续一句；`/tmux 0:6 git status`\n"
    "- `/tmux cap <目标> [行数]` — 看屏并指定行数（默认 25 行）\n"
    "- `/tmux help` — 显示本帮助\n\n"
    "_配合 tmux 任务监控：某 tab 的 claude 跑完会推送，你可直接 `/tmux <目标> <下一步>` 续上。_"
)


def cmd_tmux(args: str = "") -> str:
    """向 tmux 窗口/pane 注入命令（默认关；/config tmux_send on 开启）。
    /tmux | /tmux help | /tmux <目标> <命令> | /tmux cap <目标> [行数]"""
    # 飞书消息的换行可能以字面 "\n"（反斜杠+n）传入；归一成空格，
    # 否则 split 切不开，会把命令/换行/@人 全并进目标 → 误报「目标无效」。
    args = (args or "").replace("\\n", " ")
    parts = args.strip().split(None, 1)
    sub = parts[0] if parts else ""
    if sub in ("help", "帮助", "?", "h"):  # 帮助不受开关限制
        return _TMUX_HELP
    if not C.module_enabled("tmux_send"):
        return (
            "🔒 /tmux 默认关闭（向 tmux 注入命令 = 远程执行）。\n"
            "开启：`/config tmux_send on`（即时生效，无需重启）。\n"
            "用法详情：`/tmux help`"
        )
    if not sub or sub in ("ls", "list", "列表"):
        return _tmux_list()
    if sub in ("cap", "capture", "抓屏"):
        rest = parts[1].split() if len(parts) > 1 else []
        if not rest:
            return "用法：`/tmux cap <目标> [行数]`"
        n = int(rest[1]) if len(rest) > 1 and rest[1].isdigit() else None
        return _tmux_capture(rest[0], n)
    if len(parts) < 2:
        # 只给目标、不带内容 → 抓屏（看屏，等同 cap）；发命令需带内容
        return _tmux_capture(sub)
    return _tmux_send(sub, parts[1])


# ─── 可配置模块：开机问候 / 早报 / MR 监控（进程内定时）────────
def send_startup_greeting():
    """开机问候（取代 feishu_bot_startup.sh）。"""
    city = C.module("startup_greeting").get("city", "北京")
    hour = int(time.strftime("%H"))
    greet = (
        "🌙 深夜了，注意休息"
        if hour < 6
        else "☀️ 早上好"
        if hour < 11
        else "🌤️ 中午好"
        if hour < 14
        else "🌅 下午好"
        if hour < 18
        else "🌆 晚上好"
    )
    weather = fetch_weather(city, fmt="%C,+%t,+💧%h,+🌬%w")
    weather_line = f"🌤️ {city}天气：{weather}\n" if weather else ""
    msg = (
        f"{greet}！coolest 已就绪 🚀\n\n📅 {time.strftime('%Y-%m-%d %H:%M')}\n"
        f"{weather_line}\n有什么需要尽管说。"
    )
    send_feishu(msg)


def _seconds_until(hhmm: str) -> float:
    """距下一个 HH:MM 的秒数。"""
    try:
        hh, mm = (int(x) for x in hhmm.split(":"))
    except Exception:
        hh, mm = 10, 0
    now = time.localtime()
    target = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
    want = hh * 3600 + mm * 60
    delta = want - target
    if delta <= 0:
        delta += 86400
    return delta


def morning_thread():
    """每日定时早报（取代 crontab 调 morning-summary.sh）。"""
    import morning_summary

    at = C.module("morning_summary").get("at", "10:00")
    while True:
        time.sleep(_seconds_until(at))
        try:
            morning_summary.send_summary()
            log.info("morning summary sent")
        except Exception as e:
            log.error("morning_thread: %s", e)
        time.sleep(60)  # 跨过目标分钟，避免同一分钟内重复触发


def mr_monitor_thread():
    """定时 MR 巡检（取代 crontab 调 mr_monitor.py）。"""
    import mr_monitor

    interval = int(C.module("mr_monitor").get("interval", 300))
    while True:
        try:
            mr_monitor.run_once()
        except Exception as e:
            log.error("mr_monitor_thread: %s", e)
        time.sleep(interval)


def start_modules():
    """按 config 开关启动各可选模块。"""
    if C.module_enabled("startup_greeting"):
        threading.Thread(target=send_startup_greeting, daemon=True).start()
        log.info("module: startup_greeting on")
    if C.module_enabled("tmux_monitor"):
        ev = C.module("tmux_monitor").get("events_dir", "/tmp/coolest-events")
        threading.Thread(target=tmux_monitor_watcher, args=(ev,), daemon=True).start()
        log.info("module: tmux_monitor on (events_dir=%s)", ev)
    if C.module_enabled("morning_summary"):
        threading.Thread(target=morning_thread, daemon=True).start()
        log.info(
            "module: morning_summary on (at=%s)", C.module("morning_summary").get("at")
        )
    if C.module_enabled("mr_monitor"):
        # 缺 gitlab 信息（author_id / token）则不起线程——按原则：没给配置就关，不空转
        if not C.gitlab().get("author_id", 0) or not C.gitlab_token():
            log.warning("module: mr_monitor 已启用但缺 gitlab.author_id/token，跳过不启动")
        else:
            threading.Thread(target=mr_monitor_thread, daemon=True).start()
            log.info(
                "module: mr_monitor on (interval=%ss)",
                C.module("mr_monitor").get("interval"),
            )


# ─── JQ — include group chat + mentions ────────────────────
JQ = (
    'select(.chat_type=="p2p" or .chat_type=="group") | '
    "[.create_time, .sender_id, .chat_type, .message_type, "
    '(.content // ""), .message_id, '
    '(.mentions // [] | map(.id.open_id) | join(","))] | @tsv'
)


# 单实例锁：进程级 flock，全局持有到进程退出（防多实例并发导致重复推送）。
_singleton_fd = None


def acquire_singleton() -> bool:
    """抢独占 flock。已有活实例持锁 → 返回 False，调用方应退出。

    根因记录：曾因 restart/切源没杀干净旧进程，两个 coolest 并存、各自
    mr_monitor 轮询相位错开约 1 分钟，把同一条动态发两遍。flock 保证全机
    只跑一个实例——无论被 coolestctl / 直接 python / 自启 怎么拉起。
    fd 不设 close-on-exec 由 Python3 默认保证（子进程不继承，不会误占锁）。
    """
    global _singleton_fd
    C.ensure_var()
    fd = open(C.VAR_DIR / "coolest_bot.lock", "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fd.close()
        return False
    fd.truncate(0)
    fd.write(str(os.getpid()))
    fd.flush()
    _singleton_fd = fd  # 全局保活：fd 一旦 GC 关闭，锁就释放
    return True


def main():
    C.ensure_var()
    if not acquire_singleton():
        log.error(
            "另一个 coolest 实例已在运行（flock 锁被占用）。" "本次启动退出以避免重复推送；如需重启请用 coolestctl restart。"
        )
        sys.exit(0)
    if not owner():
        log.warning(
            "owner_open_id 未配置！主动推送（心跳/任务完成/早报）将无目标。" "请在 %s 填 owner_open_id。",
            C.CONFIG_FILE,
        )
    log.info(
        "coolest_bot start v%s (code=%s, data=%s, engine=%s, model=%s, timeout=%s)",
        C.version(),
        C.CODE_DIR,
        C.DATA_DIR,
        _session_engine,
        _session_models[_session_engine] or "default",
        _fmt_timeout(_session_timeout),
    )

    bot_open_id = C.detect_bot_open_id()
    if bot_open_id:
        log.info("bot_open_id=%s", bot_open_id)
    else:
        log.warning("bot_open_id 未配置/探测失败：群聊 @ 触发将不可用（私聊不受影响）")

    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=reminder_thread, daemon=True).start()
    start_modules()

    ev = subprocess.Popen(
        ["lark-cli", "event", "consume", "im.message.receive_v1", "--as", "bot"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
        text=True,
        bufsize=1,
    )
    jq_proc = subprocess.Popen(
        ["jq", "-r", "--unbuffered", JQ],
        stdin=ev.stdout,
        stdout=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        for raw in jq_proc.stdout:
            cols = raw.rstrip("\n").split("\t")
            if len(cols) < 7:
                continue
            _, sender, chat_type, mtype, content, message_id, mentions = cols[:7]

            # 群聊：未 @bot 的消息（群里的无关聊天）先静默 drop，不记日志，
            # 避免群成员每条普通发言都触发下面的鉴权 warning（信噪比低）。
            if chat_type == "group":
                if not bot_open_id or bot_open_id not in mentions:
                    continue
                content = re.sub(r"@\S+\s*", "", content).strip()

            # 鉴权：只有白名单（owner ∪ allowed_senders）能触发 bot。
            # bot 用 --dangerously-skip-permissions 跑 claude，必须挡住任意发送方。
            # 走到这里的消息要么是私聊、要么是群里已 @bot —— 都是明确发给 bot 的，
            # 故此处拒绝时才记 warning。
            if not C.is_allowed_sender(sender):
                log.warning("rejected sender=%s (not in allowlist)", sender)
                continue

            if mtype in NO_TYPES:
                log.info("skip type=%s", mtype)
                continue
            if is_duplicate(message_id):
                log.info("dup %s, skip", message_id[:16])
                continue

            log.info(
                "recv from=%s type=%s chat=%s content=%r",
                sender,
                mtype,
                chat_type,
                content[:60],
            )

            if mtype == "text":
                resp = handle_command(content)
                if resp is not None:
                    threading.Thread(
                        target=send_feishu,
                        args=(resp,),
                        kwargs={"uid": sender},
                        daemon=True,
                    ).start()
                    continue

            fresh = False
            msg_timeout = "default"
            if mtype == "text":
                if content.startswith("!!"):
                    content = content[2:].strip()
                    fresh = True
                content, msg_timeout = parse_msg_timeout(content)

            item = {
                "mtype": mtype,
                "content": content,
                "message_id": message_id,
                "fresh": fresh,
                "timeout": msg_timeout,
            }
            is_first = _batcher.add(sender, item)
            if is_first:
                threading.Thread(target=send_ack, args=(sender,), daemon=True).start()
    finally:
        ev.terminate()
        ev.wait()


if __name__ == "__main__":
    main()

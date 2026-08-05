#!/usr/bin/env python3

"""Notification hook — claude 卡住等你时（弹授权框 / 空闲满阈值）丢一个 waiting 事件。

和 task_done 的分工是刻意的：任务跑完只刷面板（不打扰，见 coolest_bot 面板注释），
而「在等你回复」是卡住不动、你不理它就永远不动，属于该打扰的那一类 → watcher 走真推送。

claude 2.1.x 的 Notification payload：
  {hook_event_name, message, title, notification_type, session_id, transcript_path, cwd}
notification_type（同时也是 settings 里的 matcher）：
  permission_prompt  弹授权框，立即触发
  idle_prompt        等你输入满 messageIdleNotifThresholdMs（默认 60s，settings 可调）
AskUserQuestion（选择题）不单独发通知；idle_prompt 到达后，从 transcript_path
确认最后一个 AskUserQuestion 是否仍无 tool_result，只有这种正向证据才标为 choice_prompt。

快且离线（hook 会阻塞 claude）：只做本地文件 IO + 一次 tmux display-message，
发送交给 coolest 进程。

环境变量（install 注册 hook 时设置，均有默认）：
  COOLEST_EVENTS_DIR        事件目录（默认 /tmp/coolest-events，与 task_done 同一条流水线）
  COOLEST_WAITING_DIR       去重打点目录（默认 /tmp/coolest-waiting）
  COOLEST_WAITING_COOLDOWN  同一 pane 的冷却秒数（默认 60）
"""
import json
import os
import re
import subprocess
import sys
import time

EVENTS_DIR = os.environ.get("COOLEST_EVENTS_DIR", "/tmp/coolest-events")
WAIT_DIR = os.environ.get("COOLEST_WAITING_DIR", "/tmp/coolest-waiting")
COOLDOWN = int(os.environ.get("COOLEST_WAITING_COOLDOWN", "60"))
# task_start 把「本轮我发的 prompt 首句」按 session_id 存在这里。Stop 可能先于
# Notification，task_done 会把 .start 留存为 .last，避免等待卡片丢失上下文。
START_DIR = os.environ.get("COOLEST_TMUXMON_DIR", "/tmp/coolest-tmux_monitor")
TRANSCRIPT_TAIL_BYTES = 512 * 1024


def has_pending_ask_user_question(path):
    """Inspect the transcript tail for an AskUserQuestion without a tool result."""
    if not path:
        return False
    pending = ""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if size > TRANSCRIPT_TAIL_BYTES:
                f.seek(size - TRANSCRIPT_TAIL_BYTES)
                f.readline()
            for raw in f:
                try:
                    record = json.loads(raw)
                except Exception:
                    continue
                content = (record.get("message") or {}).get("content") or []
                if not isinstance(content, list):
                    continue
                ask_ids = [
                    item.get("id")
                    for item in content
                    if isinstance(item, dict)
                    and item.get("type") == "tool_use"
                    and item.get("name") == "AskUserQuestion"
                    and item.get("id")
                ]
                if ask_ids:
                    pending = ask_ids[-1]
                    continue
                if not pending:
                    continue
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if (
                        item.get("type") == "tool_result"
                        and item.get("tool_use_id") == pending
                    ):
                        pending = ""
                        break
                else:
                    # A later user/assistant message means the earlier question is
                    # no longer the active interaction, including after rewind/fork.
                    if record.get("type") in ("user", "assistant"):
                        pending = ""
    except Exception:
        return False
    return bool(pending)


# 只管 tmux 里的 claude；coolest 自己的 headless `claude -p` 无 TMUX_PANE，
# 否则 bot 调用 API 时的通知会绕回来推给自己。
pane = os.environ.get("TMUX_PANE")
if not pane:
    sys.exit(0)
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)

event = d.get("hook_event_name") or ""
ntype = d.get("notification_type") or ""
msg = (d.get("message") or "").strip().replace("\n", " ")[:120]
sid = d.get("session_id") or ""
transcript_path = d.get("transcript_path") or ""

# 本脚本只注册到 Claude Notification hook。Codex TUI 无法由 coolest 预置可信
# hook，其「等你」状态由 coolest_bot.py 抓屏轮询，不会进入本文件。
if not ntype and event == "Notification":
    # 老 Claude / 未带 notification_type 的通知，保底当空闲等待。
    ntype = "idle_prompt"

# 「我发了什么」：优先读正在进行的 .start；Stop 已发生则回退到最近的 .last。
# 文件格式 `ts \t pane \t first`（见 task_start.py），取末列当首句。
first = ""
context_suffix = ""
if sid:
    for suffix in ("start", "last"):
        try:
            with open(os.path.join(START_DIR, f"{sid}.{suffix}")) as f:
                first = f.read().split("\t")[-1].strip()
            context_suffix = suffix
            break
        except Exception:
            continue

# idle_prompt 既可能是 AskUserQuestion 等未完成交互，也可能晚于 Stop 到达。
# 只有 task_done 已把本轮 .start 原子改名为 .last 时，才有完成的正向证据。
if ntype == "idle_prompt" and context_suffix == "last":
    ntype = "turn_complete"
elif ntype == "idle_prompt" and has_pending_ask_user_question(transcript_path):
    ntype = "choice_prompt"

# 去重：同一 pane 冷却期内只推一条。idle_prompt 是「等你输入满 N 秒」的周期性判定，
# 不挡的话你离开一会儿就是一串重复推送（真震到没法用）。
key = re.sub(r"[^A-Za-z0-9]", "_", pane)
mark = os.path.join(WAIT_DIR, f"{key}.last")
now = int(time.time())
try:
    if now - int(os.path.getmtime(mark)) < COOLDOWN:
        sys.exit(0)
except Exception:
    pass  # 没打过点 = 没冷却，照推
os.makedirs(WAIT_DIR, exist_ok=True)
try:
    with open(mark, "w") as f:
        f.write(str(now))
except Exception:
    pass

try:
    win = (
        subprocess.run(
            ["tmux", "display-message", "-p", "-t", pane, "#S:#I:#W"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        or pane
    )
except Exception:
    win = pane

os.makedirs(EVENTS_DIR, exist_ok=True)
evt = {
    # kind 是新增的：老事件（task_done 发的）没有这个字段，watcher 按缺省=done 处理。
    "kind": "waiting",
    "source": "claude_hook",
    "win": win,
    "pane": pane,
    "ntype": ntype,
    "message": msg,
    "first": first,
    "session": sid,
    "ts": now,
}
path = os.path.join(EVENTS_DIR, f"{int(time.time() * 1000)}-{sid[:8]}-wait.json")
try:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(evt, f, ensure_ascii=False)
    os.replace(tmp, path)
except Exception:
    pass
sys.exit(0)

#!/usr/bin/env python3

"""Stop hook — claude 一轮结束时，计算自匹配的 UserPromptSubmit 以来的耗时。
若任务跑了 >= 阈值秒且在 tmux pane 内，丢一个完成事件给 coolest 的 watcher 推飞书。

快且离线（Stop 会阻塞 claude 收尾）：只做本地文件 IO + 一次 tmux display-message，
不在这里发网络，发送交给 coolest 进程。

环境变量（install 注册 hook 时设置，均有默认）：
  COOLEST_TMUXMON_DIR  起始记录目录（默认 /tmp/coolest-tmux_monitor）
  COOLEST_EVENTS_DIR   完成事件目录（默认 /tmp/coolest-events）
  COOLEST_TMUXMON_THRESHOLD  阈值秒（默认 60）
"""
import json
import os
import subprocess
import sys
import time

THRESHOLD = int(os.environ.get("COOLEST_TMUXMON_THRESHOLD", "60"))
START_DIR = os.environ.get("COOLEST_TMUXMON_DIR", "/tmp/coolest-tmux_monitor")
EVENTS_DIR = os.environ.get("COOLEST_EVENTS_DIR", "/tmp/coolest-events")

pane = os.environ.get("TMUX_PANE")
if not pane:
    sys.exit(0)
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
sid = d.get("session_id") or ""
start_path = os.path.join(START_DIR, f"{sid}.start")
if not sid or not os.path.exists(start_path):
    sys.exit(0)
try:
    with open(start_path) as f:
        # 新格式 `ts \t pane \t first`（pane 是 task_start 新增的）；老格式 `ts \t first`。
        # 按最大列数切、取末列当首句 —— 早先这里写死 split("\t", 1)，新格式下 pane 会被
        # 粘进首句里（`%8\t解决冲突…`），面板上直接显示出一个 pane id，很难看且没意义。
        raw = f.read().split("\t")
    start = int(raw[0])
    first = raw[-1] if len(raw) > 1 else ""
except Exception:
    sys.exit(0)
# Stop 后的 Notification 可能晚到；保留最近一轮 prompt，等待提醒仍能展示上下文。
# 下一轮 UserPromptSubmit 会写新的 .start 并优先于 .last，.last 每轮覆盖，不会累积。
try:
    os.replace(start_path, os.path.join(START_DIR, f"{sid}.last"))
except Exception:
    pass

elapsed = int(time.time()) - start
if elapsed < THRESHOLD:
    sys.exit(0)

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
    "win": win,
    # pane 是面板的真实主键：一个窗口里可以开多个 claude pane，只按 win（#S:#I:#W）认，
    # 两个 pane 会撞成同一行、亮灯还会互相覆盖。win 仅用于展示。
    "pane": pane,
    "elapsed": elapsed,
    "first": first,
    "session": sid,
    "ts": int(time.time()),
}
path = os.path.join(EVENTS_DIR, f"{int(time.time()*1000)}-{sid[:8]}.json")
try:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(evt, f, ensure_ascii=False)
    os.replace(tmp, path)
except Exception:
    pass
sys.exit(0)

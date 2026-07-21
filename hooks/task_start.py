#!/usr/bin/env python3

"""UserPromptSubmit hook — 记录任务开始时间 + 首行 prompt，按 session_id 存。
仅处理 tmux 里的 claude（coolest 自己的 headless `claude -p` 无 TMUX_PANE），
所以 bot 自身的 API 调用不会被监控。

写入目录：$COOLEST_TMUXMON_DIR（install 注册 hook 时设置）或默认 /tmp/coolest-tmux_monitor。
"""
import json
import os
import sys
import time

pane = os.environ.get("TMUX_PANE")
if not pane:
    sys.exit(0)
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
sid = d.get("session_id") or ""
if not sid:
    sys.exit(0)
first = (d.get("prompt") or "").strip().replace("\n", " ")[:80]
start_dir = os.environ.get("COOLEST_TMUXMON_DIR", "/tmp/coolest-tmux_monitor")
os.makedirs(start_dir, exist_ok=True)
try:
    # 格式：时间戳 \t pane \t 首句。pane 是新增的第 2 列 —— 面板要显示「几号窗口在跑什么」，
    # 而完成时才有 win（task_done 从 TMUX_PANE 解析），在跑的任务此前无从得知窗口号。
    # 这里只存 pane id（取环境变量，零开销）；解析成「会话:窗口号:窗口名」交给 bot 侧做，
    # 本 hook 挂在 UserPromptSubmit 上会阻塞 claude，必须保持只做本地文件 IO。
    with open(os.path.join(start_dir, f"{sid}.start"), "w") as f:
        f.write(f"{int(time.time())}\t{pane}\t{first}")
except Exception:
    pass
sys.exit(0)

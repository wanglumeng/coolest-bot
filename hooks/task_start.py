#!/usr/bin/env python3

# SPDX-FileCopyrightText: QCraft
# SPDX-License-Identifier: Proprietary
# All rights reserved.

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
    with open(os.path.join(start_dir, f"{sid}.start"), "w") as f:
        f.write(f"{int(time.time())}\t{first}")
except Exception:
    pass
sys.exit(0)

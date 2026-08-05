#!/usr/bin/env python3

"""coolestctl 共享 Claude hook 的生命周期回归测试。"""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class HookOwnershipTest(unittest.TestCase):
    def test_waiting_only_keeps_task_hooks_and_emits_completion(self):
        with tempfile.TemporaryDirectory(prefix="coolest-hook-test-") as root:
            home = pathlib.Path(root)
            data = home / "coolest-bot"
            data.mkdir()
            starts = pathlib.Path(root) / "starts"
            events = pathlib.Path(root) / "events"
            (data / "config.json").write_text(
                json.dumps(
                    {
                        "modules": {
                            "tmux_monitor": {
                                "enabled": True,
                                "events_dir": str(events),
                                "start_dir": str(starts),
                                "threshold": 9999,
                            },
                            "waiting_notify": {"enabled": True, "cooldown": 0},
                        }
                    }
                )
            )
            env = {
                **os.environ,
                "HOME": str(home),
                "COOLEST_HOME": str(data),
                "PYTHON": sys.executable,
            }
            subprocess.run(
                [ROOT / "coolestctl", "enable-tmux-monitor"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [ROOT / "coolestctl", "enable-waiting-notify"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [ROOT / "coolestctl", "disable-tmux-monitor"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            settings = json.loads((home / ".claude/settings.json").read_text())
            starts = settings["hooks"]["UserPromptSubmit"]
            self.assertTrue(
                any(
                    "task_start.py" in hook["command"]
                    for group in starts
                    for hook in group["hooks"]
                )
            )
            stops = settings["hooks"]["Stop"]
            self.assertEqual(
                sum(
                    "task_done.py" in hook["command"]
                    for group in stops
                    for hook in group["hooks"]
                ),
                1,
            )

            def hook_command(event, script):
                return next(
                    hook["command"]
                    for group in settings["hooks"][event]
                    for hook in group["hooks"]
                    if script in hook["command"]
                )

            pane = "%waiting-only-test"
            hook_env = {**env, "TMUX_PANE": pane}
            sid = "waiting-only-session"
            payloads = (
                (
                    "UserPromptSubmit",
                    "task_start.py",
                    {"session_id": sid, "prompt": "等待完成回归"},
                ),
                ("Stop", "task_done.py", {"session_id": sid}),
                (
                    "Notification",
                    "task_waiting.py",
                    {
                        "hook_event_name": "Notification",
                        "notification_type": "idle_prompt",
                        "session_id": sid,
                    },
                ),
            )
            for event, script, payload in payloads:
                subprocess.run(
                    ["bash", "-lc", hook_command(event, script)],
                    input=json.dumps(payload),
                    env=hook_env,
                    check=True,
                    capture_output=True,
                    text=True,
                )

            event_paths = sorted(events.glob("*-wait.json"))
            self.assertEqual(len(event_paths), 1)
            event = json.loads(event_paths[0].read_text())
            self.assertEqual(event["ntype"], "turn_complete")

    def test_disabling_both_modules_removes_shared_task_start(self):
        with tempfile.TemporaryDirectory(prefix="coolest-hook-test-") as root:
            home = pathlib.Path(root)
            data = home / "coolest-bot"
            data.mkdir()
            (data / "config.json").write_text(
                json.dumps(
                    {
                        "modules": {
                            "tmux_monitor": {"enabled": True},
                            "waiting_notify": {"enabled": True},
                        }
                    }
                )
            )
            env = {
                **os.environ,
                "HOME": str(home),
                "COOLEST_HOME": str(data),
                "PYTHON": sys.executable,
            }
            for command in (
                "enable-tmux-monitor",
                "enable-waiting-notify",
                "disable-tmux-monitor",
                "disable-waiting-notify",
            ):
                subprocess.run(
                    [ROOT / "coolestctl", command],
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            settings = json.loads((home / ".claude/settings.json").read_text())
            starts = settings["hooks"].get("UserPromptSubmit", [])
            self.assertFalse(
                any(
                    "task_start.py" in hook["command"]
                    for group in starts
                    for hook in group["hooks"]
                )
            )
            self.assertNotIn("Notification", settings["hooks"])
            self.assertEqual(settings["hooks"].get("Stop"), [])


if __name__ == "__main__":
    unittest.main()

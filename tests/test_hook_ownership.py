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
    def test_disabling_tmux_monitor_keeps_waiting_task_start(self):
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
            self.assertEqual(settings["hooks"].get("Stop"), [])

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

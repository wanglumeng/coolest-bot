#!/usr/bin/env python3

"""Claude Stop/Notification ordering must retain the triggering prompt."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class WaitingContextTest(unittest.TestCase):
    def test_notification_after_stop_keeps_triggering_prompt(self):
        with tempfile.TemporaryDirectory(prefix="coolest-waiting-test-") as root:
            tmp = pathlib.Path(root)
            starts = tmp / "starts"
            events = tmp / "events"
            waits = tmp / "waits"
            starts.mkdir()
            sid = "session-1"
            prompt = "触发本轮回复的用户消息"
            (starts / f"{sid}.start").write_text(
                f"{int(time.time()) - 2}\t%5\t{prompt}"
            )
            env = {
                **os.environ,
                "TMUX_PANE": "%5",
                "COOLEST_TMUXMON_DIR": str(starts),
                "COOLEST_EVENTS_DIR": str(events),
                "COOLEST_WAITING_DIR": str(waits),
                "COOLEST_TMUXMON_THRESHOLD": "9999",
                "COOLEST_WAITING_COOLDOWN": "0",
            }

            subprocess.run(
                [sys.executable, ROOT / "hooks/task_done.py"],
                input=json.dumps({"session_id": sid}),
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertFalse((starts / f"{sid}.start").exists())
            self.assertTrue((starts / f"{sid}.last").exists())

            subprocess.run(
                [sys.executable, ROOT / "hooks/task_waiting.py"],
                input=json.dumps(
                    {
                        "hook_event_name": "Notification",
                        "notification_type": "idle_prompt",
                        "session_id": sid,
                    }
                ),
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            event_paths = sorted(events.glob("*-wait.json"))
            self.assertEqual(len(event_paths), 1)
            self.assertEqual(json.loads(event_paths[0].read_text())["first"], prompt)


if __name__ == "__main__":
    unittest.main()

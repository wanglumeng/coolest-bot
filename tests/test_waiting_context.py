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
            event = json.loads(event_paths[0].read_text())
            self.assertEqual(event["first"], prompt)
            self.assertEqual(event["ntype"], "turn_complete")
            self.assertEqual(event["source"], "claude_hook")

    def test_notification_before_stop_remains_blocking_idle_prompt(self):
        with tempfile.TemporaryDirectory(prefix="coolest-waiting-test-") as root:
            tmp = pathlib.Path(root)
            starts = tmp / "starts"
            events = tmp / "events"
            waits = tmp / "waits"
            starts.mkdir()
            sid = "session-1"
            (starts / f"{sid}.start").write_text(f"{int(time.time()) - 2}\t%5\t等待用户选择")
            env = {
                **os.environ,
                "TMUX_PANE": "%5",
                "COOLEST_TMUXMON_DIR": str(starts),
                "COOLEST_EVENTS_DIR": str(events),
                "COOLEST_WAITING_DIR": str(waits),
                "COOLEST_WAITING_COOLDOWN": "0",
            }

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
            event = json.loads(event_paths[0].read_text())
            self.assertEqual(event["ntype"], "idle_prompt")

    def test_only_unanswered_ask_user_question_is_choice_prompt(self):
        ask = {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "ask-1",
                        "name": "AskUserQuestion",
                        "input": {"questions": [{"question": "选哪个？"}]},
                    }
                ]
            },
        }
        answer = {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "ask-1",
                        "content": "选项一",
                    }
                ]
            },
        }
        continued = {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": "已从回退后的分支继续执行，不再等待旧问题。",
                    }
                ]
            },
        }
        for records, expected in (
            ([ask], "choice_prompt"),
            ([ask, answer], "idle_prompt"),
            ([ask, continued], "idle_prompt"),
        ):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory(
                prefix="coolest-waiting-test-"
            ) as root:
                tmp = pathlib.Path(root)
                starts = tmp / "starts"
                events = tmp / "events"
                waits = tmp / "waits"
                starts.mkdir()
                sid = "session-choice"
                (starts / f"{sid}.start").write_text(
                    f"{int(time.time()) - 2}\t%5\t等待用户选择"
                )
                transcript = tmp / "session.jsonl"
                transcript.write_text(
                    "".join(json.dumps(record) + "\n" for record in records)
                )
                env = {
                    **os.environ,
                    "TMUX_PANE": "%5",
                    "COOLEST_TMUXMON_DIR": str(starts),
                    "COOLEST_EVENTS_DIR": str(events),
                    "COOLEST_WAITING_DIR": str(waits),
                    "COOLEST_WAITING_COOLDOWN": "0",
                }

                subprocess.run(
                    [sys.executable, ROOT / "hooks/task_waiting.py"],
                    input=json.dumps(
                        {
                            "hook_event_name": "Notification",
                            "notification_type": "idle_prompt",
                            "session_id": sid,
                            "transcript_path": str(transcript),
                        }
                    ),
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                event_paths = sorted(events.glob("*-wait.json"))
                self.assertEqual(len(event_paths), 1)
                event = json.loads(event_paths[0].read_text())
                self.assertEqual(event["ntype"], expected)


if __name__ == "__main__":
    unittest.main()

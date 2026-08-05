#!/usr/bin/env python3

import importlib.util
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_bot():
    os.environ["COOLEST_HOME"] = tempfile.mkdtemp(prefix="coolest-test-")
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location(
        "coolest_bot_tmux_send", ROOT / "coolest_bot.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TmuxSendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = load_bot()

    def test_waits_before_enter_and_does_not_retry_after_submission(self):
        tmux = mock.Mock(side_effect=[(0, "", ""), (0, "", "")])
        with mock.patch.object(
            self.bot, "_tmux_resolve", return_value=("0:3.0", ["0:3.0"])
        ), mock.patch.object(self.bot, "_tmux", tmux), mock.patch.object(
            self.bot, "_tmux_command_state", side_effect=["unknown", "unknown"]
        ) as state, mock.patch.object(
            self.bot, "_tmux_capture", return_value="```capture```"
        ), mock.patch.object(
            self.bot.time, "sleep"
        ) as sleep:
            result = self.bot._tmux_send("3", "继续排查")

        self.assertEqual(
            tmux.call_args_list,
            [
                mock.call("send-keys", "-t", "0:3.0", "-l", "继续排查"),
                mock.call("send-keys", "-t", "0:3.0", "Enter"),
            ],
        )
        self.assertEqual(
            sleep.call_args_list,
            [
                mock.call(self.bot._TMUX_INPUT_SETTLE_SEC),
                mock.call(self.bot._TMUX_OUTPUT_WAIT_SEC),
            ],
        )
        self.assertEqual(state.call_count, 2)
        self.assertIn("📤 已发送到 `0:3.0`", result)

    def test_retries_only_enter_when_command_is_still_pending(self):
        tmux = mock.Mock(side_effect=[(0, "", ""), (0, "", ""), (0, "", "")])
        with mock.patch.object(
            self.bot, "_tmux_resolve", return_value=("0:3.0", ["0:3.0"])
        ), mock.patch.object(self.bot, "_tmux", tmux), mock.patch.object(
            self.bot,
            "_tmux_command_state",
            side_effect=["pending", "pending", "submitted"],
        ), mock.patch.object(
            self.bot, "_tmux_capture", return_value="```capture```"
        ), mock.patch.object(
            self.bot.time, "sleep"
        ):
            result = self.bot._tmux_send("3", "长文本")

        self.assertEqual(
            tmux.call_args_list,
            [
                mock.call("send-keys", "-t", "0:3.0", "-l", "长文本"),
                mock.call("send-keys", "-t", "0:3.0", "Enter"),
                mock.call("send-keys", "-t", "0:3.0", "Enter"),
            ],
        )
        self.assertIn("📤 已发送到 `0:3.0`", result)

    def test_reports_enter_failure(self):
        tmux = mock.Mock(side_effect=[(0, "", ""), (1, "", "target disappeared")])
        with mock.patch.object(
            self.bot, "_tmux_resolve", return_value=("0:3.0", ["0:3.0"])
        ), mock.patch.object(self.bot, "_tmux", tmux), mock.patch.object(
            self.bot, "_tmux_command_state", return_value="unknown"
        ), mock.patch.object(
            self.bot.time, "sleep"
        ):
            result = self.bot._tmux_send("3", "继续")

        self.assertIn("文字已写入，但回车提交失败", result)
        self.assertIn("target disappeared", result)

    def test_recovers_when_text_send_times_out_after_delivery(self):
        tmux = mock.Mock(side_effect=[(124, "", "timed out"), (0, "", "")])
        with mock.patch.object(
            self.bot, "_tmux_resolve", return_value=("0:3.0", ["0:3.0"])
        ), mock.patch.object(self.bot, "_tmux", tmux), mock.patch.object(
            self.bot, "_tmux_command_state", side_effect=["pending", "submitted"]
        ), mock.patch.object(
            self.bot, "_tmux_capture", return_value="```capture```"
        ), mock.patch.object(
            self.bot.time, "sleep"
        ):
            result = self.bot._tmux_send("3", "长文本")

        self.assertEqual(
            tmux.call_args_list,
            [
                mock.call("send-keys", "-t", "0:3.0", "-l", "长文本"),
                mock.call("send-keys", "-t", "0:3.0", "Enter"),
            ],
        )
        self.assertIn("📤 已发送到 `0:3.0`", result)

    def test_does_not_resend_text_when_timeout_result_is_unknown(self):
        tmux = mock.Mock(return_value=(124, "", "timed out"))
        with mock.patch.object(
            self.bot, "_tmux_resolve", return_value=("0:3.0", ["0:3.0"])
        ), mock.patch.object(self.bot, "_tmux", tmux), mock.patch.object(
            self.bot, "_tmux_command_state", return_value="unknown"
        ), mock.patch.object(
            self.bot.time, "sleep"
        ):
            result = self.bot._tmux_send("3", "长文本")

        tmux.assert_called_once_with("send-keys", "-t", "0:3.0", "-l", "长文本")
        self.assertIn("发送结果未知", result)

    def test_reports_when_command_remains_pending_after_retry(self):
        tmux = mock.Mock(side_effect=[(0, "", ""), (0, "", ""), (0, "", "")])
        with mock.patch.object(
            self.bot, "_tmux_resolve", return_value=("0:3.0", ["0:3.0"])
        ), mock.patch.object(self.bot, "_tmux", tmux), mock.patch.object(
            self.bot,
            "_tmux_command_state",
            side_effect=["pending", "pending", "pending"],
        ), mock.patch.object(
            self.bot, "_tmux_capture", return_value="```capture```"
        ), mock.patch.object(
            self.bot.time, "sleep"
        ):
            result = self.bot._tmux_send("3", "继续")

        self.assertIn("仍停留在输入框，请重试", result)

    def test_command_state_requires_codex_composer_evidence(self):
        ready = (
            "• 上一轮回复\n\n"
            "› Comments: [High] 生产链路没有接入\n\n"
            "gpt-5.6-sol medium · weekly 94% left · Ready · Fast off\n"
        )
        with mock.patch.object(self.bot, "_tmux", return_value=(0, ready, "")):
            self.assertEqual(
                self.bot._tmux_command_state("0:3.0", "Comments: [High] 生产链路没有接入"),
                "pending",
            )
            self.assertEqual(
                self.bot._tmux_command_state("0:3.0", "另一条消息"), "submitted"
            )
        working = ready.replace("· Ready ·", "· Working ·")
        with mock.patch.object(self.bot, "_tmux", return_value=(0, working, "")):
            self.assertEqual(
                self.bot._tmux_command_state("0:3.0", "Comments: [High] 生产链路没有接入"),
                "pending",
            )
        submitted = (
            "› Comments: [High] 生产链路没有接入\n\n"
            "• Working (2s • esc to interrupt)\n\n"
            "› Run /review on my current changes\n"
        )
        with mock.patch.object(self.bot, "_tmux", return_value=(0, submitted, "")):
            self.assertEqual(
                self.bot._tmux_command_state("0:3.0", "Comments: [High] 生产链路没有接入"),
                "submitted",
            )

        placeholder = (
            "\x1b[1m›\x1b[0m \x1b[2mRun /review on my current changes\x1b[0m\n"
        )
        with mock.patch.object(self.bot, "_tmux", return_value=(0, placeholder, "")):
            self.assertEqual(
                self.bot._tmux_command_state(
                    "0:3.0", "Run /review on my current changes"
                ),
                "submitted",
            )

        with mock.patch.object(
            self.bot, "_tmux", return_value=(0, "$ echo ready\n", "")
        ):
            self.assertEqual(
                self.bot._tmux_command_state("0:3.0", "echo hello"), "unknown"
            )

        with mock.patch.object(
            self.bot, "_tmux", return_value=(1, "", "capture failed")
        ):
            self.assertEqual(
                self.bot._tmux_command_state("0:3.0", "echo hello"), "unknown"
            )

    def test_enter_timeout_without_submission_evidence_is_unknown(self):
        tmux = mock.Mock(side_effect=[(0, "", ""), (124, "", "timed out")])
        with mock.patch.object(
            self.bot, "_tmux_resolve", return_value=("0:3.0", ["0:3.0"])
        ), mock.patch.object(self.bot, "_tmux", tmux), mock.patch.object(
            self.bot, "_tmux_command_state", side_effect=["unknown", "unknown"]
        ), mock.patch.object(
            self.bot, "_tmux_capture", return_value="```capture```"
        ), mock.patch.object(
            self.bot.time, "sleep"
        ):
            result = self.bot._tmux_send("3", "echo hello")

        self.assertIn("发送结果未知", result)
        self.assertNotIn("📤 已发送到", result)

    def test_enter_timeout_with_codex_submission_evidence_succeeds(self):
        tmux = mock.Mock(side_effect=[(0, "", ""), (124, "", "timed out")])
        with mock.patch.object(
            self.bot, "_tmux_resolve", return_value=("0:3.0", ["0:3.0"])
        ), mock.patch.object(self.bot, "_tmux", tmux), mock.patch.object(
            self.bot, "_tmux_command_state", side_effect=["pending", "submitted"]
        ), mock.patch.object(
            self.bot, "_tmux_capture", return_value="```capture```"
        ), mock.patch.object(
            self.bot.time, "sleep"
        ):
            result = self.bot._tmux_send("3", "继续")

        self.assertIn("📤 已发送到 `0:3.0`", result)


if __name__ == "__main__":
    unittest.main()

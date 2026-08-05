#!/usr/bin/env python3

"""Codex tmux 轮询状态机测试。

coolest 无法替已有交互式 Codex TUI 安全地预置信任 hook，因此靠轮询抓屏判定。
这个状态机的关键约束（每条都对应一种真实误报）：
  - 必须先观察到 busy 才 armed：coolest 重启 / pane 新出现时本来就闲着的 pane
    不许在阈值秒后误报（_CODEX_WAIT 在内存里，重启即清零，不 arm 会每次重启都报）。
  - busy→idle 且静止满阈值 → 恰好推一次；持续 idle 不重复推。
  - busy→idle 立刻且只向面板写一次完成事件，包含耗时和用户 prompt。
  - 重新 busy 后再 idle → 可以再推（新的一段等待）。
"""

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
        "coolest_bot", ROOT / "coolest_bot.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PollCodexWaitingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = load_bot()

    def setUp(self):
        self.bot._CODEX_WAIT.clear()
        self.calls = []
        self.panel_calls = []
        self.now = 0
        self.busy = False
        self.turn = 0
        self.said = "最后一句"

    def _poll(self, t, busy, panel_enabled=True):
        if busy and not self.busy:
            self.turn += 1
        self.now, self.busy = t, busy

        def completed_turn(_pane):
            marker = self.turn - 1 if self.busy else self.turn
            return "用户问题", f"completed-marker-{marker}"

        with mock.patch.object(
            self.bot, "_codex_panes", return_value=[("%9", "窗口 4（codex）")]
        ), mock.patch.object(
            self.bot, "_pane_state", return_value=(self.busy, self.said)
        ), mock.patch.object(
            self.bot, "notify_waiting", side_effect=lambda e: self.calls.append(e)
        ), mock.patch.object(
            self.bot, "panel_update", side_effect=lambda e: self.panel_calls.append(e)
        ), mock.patch.object(
            self.bot, "_codex_last_prompt", return_value="用户问题"
        ), mock.patch.object(
            self.bot,
            "_codex_last_completed_turn",
            side_effect=completed_turn,
        ), mock.patch.object(
            self.bot.time, "time", return_value=self.now
        ), mock.patch.object(
            self.bot.C,
            "module",
            return_value={"enabled": True, "codex_idle_sec": 45},
        ), mock.patch.object(
            self.bot.C,
            "module_enabled",
            return_value=panel_enabled,
        ):
            self.bot.poll_codex_waiting()

    def _poll_sequence(self, states, times, prompts, completed_turns):
        panel_calls = []
        waiting_calls = []
        prompt = mock.Mock(side_effect=prompts)
        completed = mock.Mock(side_effect=completed_turns)
        with mock.patch.object(
            self.bot, "_codex_panes", return_value=[("%9", "窗口 4（codex）")]
        ), mock.patch.object(
            self.bot, "_pane_state", side_effect=states
        ), mock.patch.object(
            self.bot, "_codex_last_prompt", prompt
        ), mock.patch.object(
            self.bot, "_codex_last_completed_turn", completed
        ), mock.patch.object(
            self.bot,
            "panel_update",
            side_effect=lambda events: panel_calls.extend(events),
        ), mock.patch.object(
            self.bot,
            "notify_waiting",
            side_effect=lambda event: waiting_calls.append(event),
        ), mock.patch.object(
            self.bot.time, "time", side_effect=times
        ), mock.patch.object(
            self.bot.C,
            "module",
            return_value={"enabled": True, "codex_idle_sec": 45},
        ), mock.patch.object(
            self.bot.C, "module_enabled", return_value=True
        ):
            for _ in states:
                self.bot.poll_codex_waiting()
        return panel_calls, waiting_calls, prompt, completed

    def test_startup_idle_pane_never_fires(self):
        # 重启后 pane 本来就闲着：从未见过 busy，永不通知（独立复现过的误报）。
        for t in (0, 10, 50, 200, 1000):
            self._poll(t, busy=False)
        self.assertEqual(self.calls, [])

    def test_busy_then_idle_fires_once_after_threshold(self):
        self._poll(0, busy=True)
        self._poll(0, busy=False)
        self.assertEqual(len(self.panel_calls), 1)
        self.assertEqual(self.panel_calls[0][0]["first"], "用户问题")
        self.assertEqual(self.panel_calls[0][0]["elapsed"], 0)
        self._poll(10, busy=False)  # 10 < 45，未到阈值
        self.assertEqual(self.calls, [])
        self._poll(50, busy=False)  # 50 >= 45，恰好推一次
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["ntype"], "turn_complete")
        self.assertEqual(self.calls[0]["said"], "最后一句")
        self.assertEqual(self.calls[0]["first"], "用户问题")
        self._poll(60, busy=False)  # 持续 idle，不重复
        self._poll(500, busy=False)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.panel_calls), 1)

    def test_rebusy_then_idle_fires_again(self):
        self._poll(0, busy=True)
        self._poll(0, busy=False)
        self._poll(50, busy=False)  # 第一段 → 1 次
        self._poll(70, busy=True)  # 又忙起来，重置
        self._poll(80, busy=False)
        self._poll(130, busy=False)  # 第二段 130-80=50 >= 45 → 再推
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.panel_calls), 2)

    def test_background_terminal_wait_stays_busy_until_final_completion(self):
        panel_calls, waiting_calls, _, _ = self._poll_sequence(
            states=[
                (True, ""),
                (True, ""),
                (True, ""),
                (False, "最终回复"),
                (False, "最终回复"),
            ],
            times=[0, 50, 130, 131, 180],
            prompts=["用户问题", "用户问题", "用户问题"],
            completed_turns=[
                ("上一轮输入", "previous-marker"),
                ("用户问题", "completed-marker"),
            ],
        )

        self.assertEqual(len(panel_calls), 1)
        self.assertEqual(len(waiting_calls), 1)
        self.assertEqual(waiting_calls[0]["ntype"], "turn_complete")

    def test_disabled_module_never_fires(self):
        with mock.patch.object(self.bot.C, "module", return_value={"enabled": False}):
            self.bot.poll_codex_waiting()
        self.assertEqual(self.calls, [])

    def test_waiting_only_does_not_create_panel_event(self):
        self._poll(0, busy=True, panel_enabled=False)
        self._poll(0, busy=False, panel_enabled=False)
        self._poll(50, busy=False, panel_enabled=False)
        self.assertEqual(self.panel_calls, [])
        self.assertEqual(len(self.calls), 1)

    def test_waiting_only_starts_event_consumer(self):
        def enabled(name):
            return name == "waiting_notify"

        thread = mock.Mock()
        with mock.patch.object(
            self.bot.C, "module_enabled", side_effect=enabled
        ), mock.patch.object(
            self.bot.C,
            "module",
            return_value={"events_dir": "/tmp/test-events"},
        ), mock.patch.object(
            self.bot.threading, "Thread", return_value=thread
        ) as thread_cls:
            self.bot.start_modules()
        thread_cls.assert_called_once_with(
            target=self.bot.tmux_monitor_watcher,
            args=("/tmp/test-events",),
            daemon=True,
        )
        thread.start.assert_called_once_with()

    def test_panel_lists_both_engines(self):
        with mock.patch.object(
            self.bot, "_claude_panes", return_value=[("%3", "窗口 2（feature）")]
        ), mock.patch.object(
            self.bot, "_codex_panes", return_value=[("%5", "窗口 4（codex）")]
        ), mock.patch.object(
            self.bot, "_pane_state", return_value=(False, "")
        ):
            body = self.bot.render_panel({"done_by_pane": {}}, "/not-found")
        self.assertIn("窗口 2（feature） · Claude", body)
        self.assertIn("窗口 4（codex） · Codex", body)

    def test_waiting_card_shows_prompt_and_reply(self):
        body = self.bot.format_waiting_event(
            {
                "win": "窗口 5（codex-daily）",
                "first": "触发本轮回复的用户消息",
                "said": "它的最后一句回复",
            }
        )
        self.assertIn("**本轮输入:** 触发本轮回复的用户消息", body)
        self.assertIn("**Agent 回复:** 它的最后一句回复", body)

    def test_waiting_card_color_matches_waiting_reason(self):
        base = {"win": "窗口 5（codex-daily）", "said": "最后一句"}
        with mock.patch.object(self.bot, "send_card") as send_card:
            self.bot.notify_waiting({**base, "ntype": "turn_complete"})
            self.assertEqual(send_card.call_args[1]["template"], "green")

            self.bot.notify_waiting({**base, "ntype": "idle_prompt"})
            self.assertEqual(send_card.call_args[1]["template"], "blue")
            self.assertIn("状态待确认", send_card.call_args[0][0])

            self.bot.notify_waiting({**base, "ntype": "choice_prompt"})
            self.assertEqual(send_card.call_args[1]["template"], "carmine")
            self.assertIn("等你选择", send_card.call_args[0][0])

            self.bot.notify_waiting({**base, "ntype": "permission_prompt"})
            self.assertEqual(send_card.call_args[1]["template"], "carmine")

    def test_idle_prompt_is_promoted_only_by_blocking_ui_evidence(self):
        base = {
            "source": "codex_poll",
            "win": "窗口 5（codex-daily）",
            "said": "最后一句",
        }
        with mock.patch.object(self.bot, "send_card") as send_card, mock.patch.object(
            self.bot,
            "_pane_blocking_ntype",
            side_effect=["", "choice_prompt", "permission_prompt"],
        ):
            self.bot.notify_waiting({**base, "pane": "%9", "ntype": "idle_prompt"})
            self.assertEqual(send_card.call_args[1]["template"], "blue")

            self.bot.notify_waiting({**base, "pane": "%9", "ntype": "idle_prompt"})
            self.assertEqual(send_card.call_args[1]["template"], "carmine")
            self.assertIn("等你选择", send_card.call_args[0][0])

            self.bot.notify_waiting({**base, "pane": "%9", "ntype": "idle_prompt"})
            self.assertEqual(send_card.call_args[1]["template"], "carmine")
            self.assertIn("等你授权", send_card.call_args[0][0])

    def test_claude_idle_prompt_does_not_scan_codex_ui_text(self):
        with mock.patch.object(self.bot, "send_card") as send_card, mock.patch.object(
            self.bot, "_pane_blocking_ntype"
        ) as pane_blocking_ntype:
            self.bot.notify_waiting(
                {
                    "source": "claude_hook",
                    "win": "窗口 2（claude）",
                    "pane": "%3",
                    "ntype": "idle_prompt",
                    "said": "Would you like to run the following command?",
                }
            )

        pane_blocking_ntype.assert_not_called()
        self.assertEqual(send_card.call_args[1]["template"], "blue")

    def test_pane_blocking_reason_requires_positive_ui_markers(self):
        cases = [
            ("Waiting for background terminal\nReady · Fast on · Main\n", ""),
            (
                "Answer required fields before submitting.\n"
                "enter to submit all\n"
                "to navigate questions\n",
                "choice_prompt",
            ),
            (
                "Would you like to run the following command?\n"
                "Yes, just this once\n"
                "No, continue without running it\n",
                "permission_prompt",
            ),
            (
                "Approve app tool call?\n" "Run the tool and continue.\n",
                "permission_prompt",
            ),
            (
                "Do you trust the contents of this directory?\n",
                "permission_prompt",
            ),
            (
                "Enable full access?\n",
                "permission_prompt",
            ),
        ]
        for pane_text, expected in cases:
            with self.subTest(expected=expected), mock.patch.object(
                self.bot.subprocess,
                "run",
                return_value=mock.Mock(stdout=pane_text),
            ) as run:
                self.assertEqual(self.bot._pane_blocking_ntype("%9"), expected)
                run.assert_called_once_with(
                    ["tmux", "capture-pane", "-p", "-e", "-J", "-t", "%9"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )

    def test_send_card_retries_before_plain_text_fallback(self):
        failed = mock.Mock(returncode=5, stderr="temporary token response")
        succeeded = mock.Mock(returncode=0, stderr="")
        with mock.patch.object(
            self.bot.subprocess, "run", side_effect=[failed, succeeded]
        ) as run, mock.patch.object(self.bot.time, "sleep") as sleep, mock.patch.object(
            self.bot, "send_feishu"
        ) as send_feishu:
            self.bot.send_card("等你回复", "窗口 2", uid="ou_test", template="green")
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(0.5)
        send_feishu.assert_not_called()

    def test_send_card_plain_text_fallback_strips_font_tags(self):
        failed = mock.Mock(returncode=5, stderr="temporary token response")
        with mock.patch.object(
            self.bot.subprocess, "run", return_value=failed
        ) as run, mock.patch.object(self.bot.time, "sleep"), mock.patch.object(
            self.bot, "send_feishu"
        ) as send_feishu:
            self.bot.send_card(
                "等你回复",
                '**窗口:** **<font color="blue">窗口 2</font>**',
                uid="ou_test",
                template="green",
            )
        self.assertEqual(run.call_count, 2)
        fallback_text = send_feishu.call_args[0][0]
        self.assertNotIn("<font", fallback_text)
        self.assertIn("窗口 2", fallback_text)

    def test_codex_last_prompt_ignores_unsubmitted_composer_hint(self):
        capture = mock.Mock(
            stdout=(
                "› 上一轮输入\n\n"
                "• 上一轮回复\n\n"
                "› $fia 看没处理的问题\n\n"
                "• Working (2s • esc to interrupt)\n\n"
                "› Use /skills to list available skills\n\n"
                "gpt-5.6-sol high · Working · Fast on · Main\n"
            )
        )
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture) as run:
            self.assertEqual(self.bot._codex_last_prompt("%9"), "$fia 看没处理的问题")
        run.assert_called_once_with(
            ["tmux", "capture-pane", "-p", "-S", "-1000", "-t", "%9"],
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_codex_last_prompt_ignores_queued_composer_input(self):
        capture = mock.Mock(
            stdout=(
                "› 当前已提交的问题\n\n"
                "• Working (21s • esc to interrupt)\n\n"
                "› 已排队但尚未提交的新问题\n\n"
                "tab to queue message\n"
            )
        )
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture):
            self.assertEqual(self.bot._codex_last_prompt("%9"), "当前已提交的问题")

    def test_codex_last_prompt_without_working_marker_is_empty(self):
        capture = mock.Mock(
            stdout=(
                "› Implement {feature}\n\n"
                "gpt-5.6-sol high · Ready · Fast on · Main\n"
            )
        )
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture):
            self.assertEqual(self.bot._codex_last_prompt("%9"), "")

    def test_codex_last_prompt_does_not_reuse_previous_turn_working_marker(self):
        capture = mock.Mock(
            stdout=(
                "› 已完成的上一轮输入\n\n"
                "• Working (8s • esc to interrupt)\n\n"
                "• 上一轮回复\n\n"
                "─ Worked for 9s ─────────\n\n"
                "› 当前轮输入\n\n"
                "› Find and fix a bug in @filename\n\n"
                "gpt-5.6-sol high · Working · Fast on · Main\n"
            )
        )
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture):
            self.assertEqual(self.bot._codex_last_prompt("%9"), "")

    def test_codex_last_completed_prompt_ignores_composer_hint(self):
        capture = mock.Mock(
            stdout=(
                "› 第一轮输入\n\n"
                "• 第一轮回复\n\n"
                "─ Worked for 8s ─────────\n\n"
                "› 第二轮输入\n\n"
                "• 第二轮回复\n\n"
                "─ Worked for 2s ─────────\n\n"
                "› Improve documentation in @filename\n\n"
                "gpt-5.6-sol high · Ready · Fast on · Main\n"
            )
        )
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture):
            self.assertEqual(self.bot._codex_last_completed_prompt("%9"), "第二轮输入")

    def test_busy_poll_retries_prompt_capture_until_transcript_is_ready(self):
        _, _, prompt, _ = self._poll_sequence(
            states=[(True, ""), (True, "")],
            times=[0, 1],
            prompts=["", "稍后出现在转录区的真实输入"],
            completed_turns=[("上一轮输入", "previous-marker")],
        )

        self.assertEqual(prompt.call_count, 2)
        self.assertEqual(self.bot._CODEX_WAIT["%9"]["first"], "稍后出现在转录区的真实输入")

    def test_continuous_busy_refreshes_automatically_submitted_queued_prompt(self):
        panel_calls, waiting_calls, _, _ = self._poll_sequence(
            states=[
                (True, ""),
                (True, ""),
                (False, "第二轮回复"),
                (False, "第二轮回复"),
            ],
            times=[0, 1, 2, 50],
            prompts=["第一轮输入", "第二轮输入"],
            completed_turns=[
                ("上一轮输入", "previous-marker"),
                ("第一轮输入", "first-marker"),
                ("第二轮输入", "second-marker"),
            ],
        )

        self.assertEqual(len(panel_calls), 1)
        self.assertEqual(panel_calls[0]["first"], "第二轮输入")
        self.assertEqual(len(waiting_calls), 1)
        self.assertEqual(waiting_calls[0]["first"], "第二轮输入")
        self.assertEqual(waiting_calls[0]["ntype"], "turn_complete")

    def test_idle_edge_recovers_queued_prompt_missed_between_polls(self):
        panel_calls, waiting_calls, _, _ = self._poll_sequence(
            states=[
                (True, ""),
                (False, "第二轮回复"),
                (False, "第二轮回复"),
            ],
            times=[0, 1, 50],
            prompts=["第一轮输入"],
            completed_turns=[
                ("上一轮输入", "previous-marker"),
                ("第二轮输入", "second-marker"),
            ],
        )

        self.assertEqual(len(panel_calls), 1)
        self.assertEqual(panel_calls[0]["first"], "第二轮输入")
        self.assertEqual(len(waiting_calls), 1)
        self.assertEqual(waiting_calls[0]["first"], "第二轮输入")
        self.assertEqual(waiting_calls[0]["ntype"], "turn_complete")

    def test_noncompletion_idle_keeps_current_prompt(self):
        panel_calls, waiting_calls, _, _ = self._poll_sequence(
            states=[
                (True, ""),
                (False, "等待授权"),
                (False, "等待授权"),
            ],
            times=[0, 1, 50],
            prompts=["当前轮输入"],
            completed_turns=[
                ("上一轮输入", "previous-marker"),
                ("上一轮输入", "previous-marker"),
            ],
        )

        self.assertEqual(len(panel_calls), 1)
        self.assertEqual(panel_calls[0]["first"], "当前轮输入")
        self.assertEqual(len(waiting_calls), 1)
        self.assertEqual(waiting_calls[0]["first"], "当前轮输入")
        self.assertEqual(waiting_calls[0]["ntype"], "idle_prompt")

    def test_codex_command_does_not_depend_on_custom_statusline(self):
        panes = mock.Mock(stdout="%9\t4\tcodex\tcodex\n")
        with mock.patch.object(self.bot.subprocess, "run", return_value=panes) as run:
            self.assertEqual(self.bot._codex_panes(), [("%9", "窗口 4（codex）")])
        run.assert_called_once()

    def test_custom_ready_statusline_is_idle(self):
        capture = mock.Mock(stdout="Ready · <repo> · main\n")
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture):
            self.assertEqual(self.bot._pane_state("%9"), (False, ""))

    def test_node_codex_stays_discoverable_from_busy_to_custom_ready(self):
        phase = {"busy": True}
        panes = mock.Mock(stdout="%9\t4\tcodex\tnode\n")
        busy = mock.Mock(stdout="gpt-5.6-sol · <repo> · Working · Fast off · Main\n")
        ready = mock.Mock(stdout="Ready · <repo> · main\n")

        def run(args, **_kwargs):
            if args[1] == "list-panes":
                return panes
            return busy if phase["busy"] else ready

        panel_calls = []
        with mock.patch.object(
            self.bot.subprocess, "run", side_effect=run
        ), mock.patch.object(
            self.bot, "_codex_last_prompt", return_value="用户问题"
        ), mock.patch.object(
            self.bot,
            "_codex_last_completed_turn",
            return_value=("用户问题", "completed-marker"),
        ), mock.patch.object(
            self.bot, "panel_update", side_effect=lambda e: panel_calls.append(e)
        ), mock.patch.object(
            self.bot.time, "time", return_value=10
        ), mock.patch.object(
            self.bot.C,
            "module",
            return_value={"enabled": True, "codex_idle_sec": 45},
        ), mock.patch.object(
            self.bot.C, "module_enabled", return_value=True
        ):
            self.bot.poll_codex_waiting()
            self.assertTrue(self.bot._CODEX_WAIT["%9"]["armed"])
            phase["busy"] = False
            self.bot.poll_codex_waiting()

        self.assertIn("%9", self.bot._CODEX_WAIT)
        self.assertEqual(len(panel_calls), 1)

    def test_real_codex_working_status_is_busy(self):
        capture = mock.Mock(
            stdout=(
                "• 正在处理\n\n"
                "gpt-5.6-sol high · <repo> · master · Working · "
                "Fast off · Main [default]\n"
            )
        )
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture):
            self.assertEqual(self.bot._pane_state("%9"), (True, "正在处理"))

    def test_background_terminal_wait_is_busy(self):
        capture = mock.Mock(
            stdout=(
                "• Waiting for background terminal "
                "(1m 34s • esc to interrupt)\n\n"
                "gpt-5.6-sol high · Waiting · Fast on · Main [default]\n"
            )
        )
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture):
            self.assertEqual(self.bot._pane_state("%9"), (True, ""))

    def test_unknown_codex_status_is_not_guessed_busy(self):
        capture = mock.Mock(stdout="Sign in required · Fast off · Main [default]\n")
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture):
            self.assertEqual(self.bot._pane_state("%9"), (False, ""))

    def test_queued_prompt_keeps_working_detection_without_statusline(self):
        capture = mock.Mock(
            stdout=(
                "• 上一句回复\n\n"
                "• Working (21s • esc to interrupt)\n\n"
                "› 已排队的新问题\n\n"
                "  tab to queue message\n"
            )
        )
        with mock.patch.object(self.bot.subprocess, "run", return_value=capture):
            self.assertEqual(self.bot._pane_state("%9"), (True, "上一句回复"))

    def test_node_codex_detection_does_not_require_gpt_model_prefix(self):
        panes = mock.Mock(stdout="%9\t4\tcodex\tnode\n")
        capture = mock.Mock(
            stdout="o3 high · <repo> · master · Working · Fast on · Main\n"
        )
        with mock.patch.object(
            self.bot.subprocess, "run", side_effect=[panes, capture]
        ):
            self.assertEqual(self.bot._codex_panes(), [("%9", "窗口 4（codex）")])


if __name__ == "__main__":
    unittest.main()

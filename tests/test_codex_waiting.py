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
        self.said = "最后一句"

    def _poll(self, t, busy, panel_enabled=True):
        self.now, self.busy = t, busy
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
            return_value=("用户问题", "completed-marker"),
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
        self.assertEqual(self.calls[0]["ntype"], "idle_prompt")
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

#!/usr/bin/env python3

import importlib.util
import json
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
        "coolest_bot_startup_pins", ROOT / "coolest_bot.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StartupPinsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = load_bot()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.panel_file = root / "tmux_panel.json"
        self.mr_panel_file = root / "mr_panel.json"
        self.pin_chat_file = root / "pin_chat.json"
        self.panel_file.write_text(
            json.dumps(
                {
                    "date": "2026-07-22",
                    "message_id": "tmux-old",
                    "hash": "tmux-hash",
                    "done_by_pane": {"%1": {"ts": 1}},
                }
            )
        )
        self.mr_panel_file.write_text(
            json.dumps(
                {
                    "date": "2026-07-22",
                    "message_id": "mr-old",
                    "hash": "mr-hash",
                }
            )
        )
        self.files = mock.patch.multiple(
            self.bot,
            PANEL_FILE=self.panel_file,
            MR_PANEL_FILE=self.mr_panel_file,
            PIN_CHAT_FILE=self.pin_chat_file,
        )
        self.files.start()

    def tearDown(self):
        self.files.stop()
        self.tmp.cleanup()

    def test_restart_removes_every_pin_and_resets_panel_messages(self):
        unpin = mock.Mock(return_value=True)
        with mock.patch.object(
            self.bot, "owner", return_value="ou_owner"
        ), mock.patch.object(
            self.bot, "_message_chat_id", return_value="oc_owner"
        ) as lookup, mock.patch.object(
            self.bot, "_chat_pins", return_value=["pin-1", "pin-2", "pin-3"]
        ), mock.patch.object(
            self.bot, "_card_unpin", unpin
        ):
            reset_count = self.bot.reset_pins_on_startup()

        lookup.assert_called_once_with("tmux-old")
        self.assertEqual(reset_count, 3)
        self.assertEqual(
            [call.args[0] for call in unpin.call_args_list],
            ["pin-1", "pin-2", "pin-3"],
        )
        tmux_state = json.loads(self.panel_file.read_text())
        mr_state = json.loads(self.mr_panel_file.read_text())
        self.assertEqual(tmux_state["message_id"], "")
        self.assertEqual(tmux_state["hash"], "")
        self.assertEqual(tmux_state["done_by_pane"], {"%1": {"ts": 1}})
        self.assertEqual(mr_state["message_id"], "")
        self.assertEqual(mr_state["hash"], "")
        self.assertEqual(
            json.loads(self.pin_chat_file.read_text()),
            {"owner_open_id": "ou_owner", "chat_id": "oc_owner"},
        )

    def test_list_failure_does_not_block_startup(self):
        with mock.patch.object(
            self.bot, "owner", return_value="ou_owner"
        ), mock.patch.object(
            self.bot, "_message_chat_id", return_value="oc_owner"
        ), mock.patch.object(
            self.bot, "_chat_pins", return_value=None
        ), mock.patch.object(
            self.bot, "_card_unpin"
        ) as unpin:
            reset_count = self.bot.reset_pins_on_startup()

        self.assertEqual(reset_count, 0)
        unpin.assert_not_called()
        self.assertEqual(json.loads(self.panel_file.read_text())["message_id"], "")
        self.assertEqual(json.loads(self.mr_panel_file.read_text())["message_id"], "")

    def test_sent_panel_remembers_owner_chat(self):
        response = mock.Mock(
            stdout=json.dumps(
                {
                    "ok": True,
                    "data": {"message_id": "new-panel", "chat_id": "oc_owner"},
                }
            ),
            stderr="",
        )
        with mock.patch.object(self.bot.subprocess, "run", return_value=response):
            message_id = self.bot._card_send_get_id("title", "body", "ou_owner")

        self.assertEqual(message_id, "new-panel")
        self.assertEqual(self.bot._saved_pin_chat("ou_owner"), "oc_owner")

    def test_tmux_panel_unpins_previous_day_after_replacement(self):
        with mock.patch.object(
            self.bot, "owner", return_value="ou_owner"
        ), mock.patch.object(
            self.bot.C,
            "module",
            return_value={"start_dir": "/tmp/coolest-test", "panel_pin": True},
        ), mock.patch.object(
            self.bot.time, "strftime", return_value="2026-07-23"
        ), mock.patch.object(
            self.bot, "_starts", return_value={}
        ), mock.patch.object(
            self.bot, "_monitored_panes", return_value=[]
        ), mock.patch.object(
            self.bot, "render_panel", return_value="new body"
        ), mock.patch.object(
            self.bot, "_card_send_get_id", return_value="tmux-new"
        ), mock.patch.object(
            self.bot, "_card_unpin"
        ) as unpin, mock.patch.object(
            self.bot, "_card_pin"
        ) as pin:
            self.bot.panel_update()

        unpin.assert_called_once_with("tmux-old")
        pin.assert_called_once_with("tmux-new")
        state = json.loads(self.panel_file.read_text())
        self.assertEqual(state["message_id"], "tmux-new")
        self.assertEqual(state["date"], "2026-07-23")

    def test_mr_panel_unpins_previous_day_after_replacement(self):
        with mock.patch.object(
            self.bot, "owner", return_value="ou_owner"
        ), mock.patch.object(
            self.bot.time, "strftime", return_value="2026-07-23"
        ), mock.patch(
            "mr_monitor.panel_snapshots", return_value=[]
        ), mock.patch.object(
            self.bot, "render_mr_panel", return_value="new body"
        ), mock.patch.object(
            self.bot, "_card_send_get_id", return_value="mr-new"
        ), mock.patch.object(
            self.bot, "_card_unpin"
        ) as unpin, mock.patch.object(
            self.bot, "_card_pin"
        ) as pin:
            self.bot.mr_panel_update()

        unpin.assert_called_once_with("mr-old")
        pin.assert_called_once_with("mr-new")
        state = json.loads(self.mr_panel_file.read_text())
        self.assertEqual(state["message_id"], "mr-new")
        self.assertEqual(state["date"], "2026-07-23")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3

import importlib.util
import json
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SPEC = importlib.util.spec_from_file_location(
    "morning_summary_tasks", ROOT / "morning_summary.py"
)
MORNING_SUMMARY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MORNING_SUMMARY)


class MorningSummaryTasksTest(unittest.TestCase):
    def test_lists_incomplete_tasks(self):
        response = mock.Mock(
            returncode=0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "data": {
                        "items": [
                            {
                                "summary": (
                                    "此MRhttps://gitlab.example.com/your-group/your-project/"
                                    "-/merge_requests/123已进入当天smoke"
                                ),
                            },
                            {
                                "summary": (
                                    "此MRhttps://gitlab.example.com/your-group/your-project/"
                                    "-/merge_requests/123当天冒烟已通过"
                                ),
                            },
                            {
                                "summary": (
                                    "此MRhttps://gitlab.example.com/your-group/your-project/"
                                    "-/merge_requests/456已进入当天smoke"
                                ),
                            },
                            {
                                "summary": (
                                    "处理 https://gitlab.example.com/your-group/your-project/"
                                    "-/merge_requests/789 的评审意见"
                                ),
                            },
                            {"summary": "处理评审意见"},
                        ]
                    },
                }
            ),
        )
        with mock.patch.object(
            MORNING_SUMMARY.subprocess, "run", return_value=response
        ):
            block = MORNING_SUMMARY._task_block()

        self.assertIn("共 5 项未完成，按 MR 去重后涉及 2 个", block)
        self.assertIn("冒烟已通过：!123", block)
        self.assertIn("仍待冒烟结果：!456", block)
        self.assertIn("已合并 1 条重复或历史提醒", block)
        self.assertIn("另有 2 项非 MR 任务", block)
        self.assertNotIn("!789", block)
        self.assertNotIn("https://", block)

    def test_reports_no_incomplete_tasks(self):
        response = mock.Mock(
            returncode=0,
            stdout=json.dumps({"ok": True, "data": {"items": []}}),
        )
        with mock.patch.object(
            MORNING_SUMMARY.subprocess, "run", return_value=response
        ):
            self.assertEqual(MORNING_SUMMARY._task_block(), "✅ 无未完成任务")

    def test_query_failure_does_not_raise(self):
        response = mock.Mock(returncode=1, stdout="{}")
        with mock.patch.object(
            MORNING_SUMMARY.subprocess, "run", return_value=response
        ):
            self.assertIn("获取失败", MORNING_SUMMARY._task_block())


if __name__ == "__main__":
    unittest.main()

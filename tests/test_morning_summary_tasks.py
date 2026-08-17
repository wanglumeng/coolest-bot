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


class MorningSummaryMrTest(unittest.TestCase):
    def test_checking_mr_stays_yellow_after_approval_query(self):
        mrs = [{"iid": 1, "project_id": 4, "title": "approval known"}]
        detail = {
            "head_pipeline": {"status": "success"},
            "has_conflicts": False,
            "detailed_merge_status": "checking",
        }

        with mock.patch.object(
            MORNING_SUMMARY.C, "gitlab", return_value={"author_id": 1633}
        ), mock.patch.object(
            MORNING_SUMMARY.C, "gitlab_token", return_value="token"
        ), mock.patch.object(
            MORNING_SUMMARY.mr_monitor, "get_open_mrs", return_value=mrs
        ), mock.patch.object(
            MORNING_SUMMARY.mr_monitor, "mr_detail", return_value=detail
        ), mock.patch.object(
            MORNING_SUMMARY.mr_monitor,
            "unresolved_threads",
            return_value={"total": 0, "by_others": 0, "who": [], "query_ok": True},
        ), mock.patch.object(
            MORNING_SUMMARY.mr_monitor,
            "mr_approval_status",
            return_value={
                "approvals_left": 0,
                "approved_by": [],
                "query_ok": True,
            },
        ) as approval_status, mock.patch.object(
            MORNING_SUMMARY.time, "monotonic", return_value=100.0
        ):
            block = MORNING_SUMMARY._mr_block()

        approval_status.assert_called_once_with(4, 1, timeout=8.0)
        self.assertIn("🟡 !1 approval known · 状态确认中", block)

    def test_mr_block_uses_shared_readiness_lights(self):
        mrs = [
            {"iid": 1, "project_id": 4, "title": "pipeline failed"},
            {"iid": 2, "project_id": 4, "title": "has review comment"},
            {"iid": 3, "project_id": 4, "title": "ready to merge"},
        ]
        details = {
            1: {
                "head_pipeline": {"status": "failed"},
                "has_conflicts": False,
                "detailed_merge_status": "ci_must_pass",
            },
            2: {
                "head_pipeline": {"status": "success"},
                "has_conflicts": False,
                "detailed_merge_status": "discussions_not_resolved",
            },
            3: {
                "head_pipeline": {"status": "success"},
                "has_conflicts": False,
                "detailed_merge_status": "mergeable",
            },
        }

        with mock.patch.object(
            MORNING_SUMMARY.C, "gitlab", return_value={"author_id": 1633}
        ), mock.patch.object(
            MORNING_SUMMARY.C, "gitlab_token", return_value="token"
        ), mock.patch.object(
            MORNING_SUMMARY.mr_monitor, "get_open_mrs", return_value=mrs
        ), mock.patch.object(
            MORNING_SUMMARY.mr_monitor,
            "mr_detail",
            side_effect=lambda _pid, iid, timeout=20: details[iid],
        ), mock.patch.object(
            MORNING_SUMMARY.mr_monitor,
            "unresolved_threads",
            side_effect=lambda _pid, iid, timeout=20: {
                "total": 1 if iid == 2 else 0,
                "by_others": 1 if iid == 2 else 0,
                "who": ["reviewer"] if iid == 2 else [],
                "query_ok": True,
            },
        ):
            block = MORNING_SUMMARY._mr_block()

        self.assertIn("🔴 !1 pipeline failed · pipeline 失败", block)
        self.assertIn("🟡 !2 has review comment · 1 条未解决评论", block)
        self.assertIn("🟢 !3 ready to merge · ready", block)

    def test_mr_block_stops_detail_queries_after_total_budget(self):
        mrs = [{"iid": 1, "project_id": 4, "title": "status unknown"}]

        with mock.patch.object(
            MORNING_SUMMARY.C, "gitlab", return_value={"author_id": 1633}
        ), mock.patch.object(
            MORNING_SUMMARY.C, "gitlab_token", return_value="token"
        ), mock.patch.object(
            MORNING_SUMMARY.mr_monitor, "get_open_mrs", return_value=mrs
        ) as get_open_mrs, mock.patch.object(
            MORNING_SUMMARY.mr_monitor, "mr_detail"
        ) as mr_detail, mock.patch.object(
            MORNING_SUMMARY.time, "monotonic", side_effect=(100.0, 100.0, 109.0)
        ):
            block = MORNING_SUMMARY._mr_block()

        get_open_mrs.assert_called_once_with(1633, timeout=8.0)
        mr_detail.assert_not_called()
        self.assertIn("🟡 !1 status unknown · 状态获取超时", block)

    def test_optional_query_timeout_preserves_known_red_status(self):
        cases = (
            (
                {
                    "head_pipeline": {"status": "failed"},
                    "has_conflicts": False,
                    "detailed_merge_status": "ci_must_pass",
                },
                "pipeline 失败",
            ),
            (
                {
                    "head_pipeline": {"status": "success"},
                    "has_conflicts": True,
                    "detailed_merge_status": "checking",
                },
                "有冲突",
            ),
        )

        for detail, reason in cases:
            with self.subTest(reason=reason), mock.patch.object(
                MORNING_SUMMARY.C, "gitlab", return_value={"author_id": 1633}
            ), mock.patch.object(
                MORNING_SUMMARY.C, "gitlab_token", return_value="token"
            ), mock.patch.object(
                MORNING_SUMMARY.mr_monitor,
                "get_open_mrs",
                return_value=[
                    {"iid": 1, "project_id": 4, "title": "known hard blocker"}
                ],
            ), mock.patch.object(
                MORNING_SUMMARY.mr_monitor, "mr_detail", return_value=detail
            ), mock.patch.object(
                MORNING_SUMMARY.mr_monitor, "unresolved_threads"
            ) as unresolved_threads, mock.patch.object(
                MORNING_SUMMARY.time,
                "monotonic",
                side_effect=(100.0, 100.0, 100.0, 109.0, 109.0),
            ):
                block = MORNING_SUMMARY._mr_block()

            unresolved_threads.assert_not_called()
            self.assertIn(f"🔴 !1 known hard blocker · {reason}", block)


if __name__ == "__main__":
    unittest.main()

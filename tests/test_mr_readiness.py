#!/usr/bin/env python3

import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
os.environ["COOLEST_HOME"] = tempfile.mkdtemp(prefix="coolest-test-")
sys.path.insert(0, str(ROOT))

import coolest_bot
import mr_monitor


def _snapshot(**updates):
    snapshot = {
        "iid": 123,
        "title": "[feature][coolest-bot]: show MR readiness",
        "url": "https://gitlab.example.com/your-group/your-project/-/merge_requests/123",
        "cat": "AI",
        "labels": [],
        "marge_bot": False,
        "draft": False,
        "commits": 1,
        "threads": {"total": 0, "by_others": 0, "who": []},
        "pipeline_status": "success",
        "has_conflicts": False,
        "merge_status": "mergeable",
        "approvals_left": 0,
        "approvals_query_ok": True,
        "behind": 0,
        "updated_at": "2026-08-14T08:00:00+08:00",
    }
    snapshot.update(updates)
    return snapshot


class MrReadinessTest(unittest.TestCase):
    def test_unresolved_threads_reads_all_discussion_pages(self):
        resolved = {
            "notes": [
                {
                    "resolvable": True,
                    "resolved": True,
                    "system": False,
                }
            ]
        }
        unresolved = {
            "notes": [
                {
                    "resolvable": True,
                    "resolved": False,
                    "system": False,
                    "author": {"id": 999, "name": "reviewer"},
                }
            ]
        }
        with mock.patch.object(
            mr_monitor, "api", side_effect=[[resolved] * 100, [unresolved]]
        ) as api:
            threads = mr_monitor.unresolved_threads(4, 123)

        self.assertEqual([c[0][1]["page"] for c in api.call_args_list], [1, 2])
        self.assertEqual(threads["total"], 1)
        self.assertTrue(threads["query_ok"])
        self.assertEqual(
            mr_monitor.readiness_signal(_snapshot(threads=threads))[:2],
            ("🟡", "1 条未解决评论"),
        )

    def test_pipeline_failure_and_conflict_are_red(self):
        self.assertEqual(
            mr_monitor.readiness_signal(
                _snapshot(
                    pipeline_status="failed",
                    threads={"total": 1, "by_others": 1, "who": ["reviewer"]},
                )
            )[0],
            "🔴",
        )
        self.assertEqual(
            mr_monitor.readiness_signal(_snapshot(has_conflicts=True))[0],
            "🔴",
        )

    def test_unresolved_comment_is_yellow(self):
        signal = mr_monitor.readiness_signal(
            _snapshot(threads={"total": 1, "by_others": 1, "who": ["reviewer"]})
        )

        self.assertEqual(signal[0], "🟡")
        self.assertIn("未解决评论", signal[1])

    def test_mergeable_mr_without_comments_is_green(self):
        self.assertEqual(mr_monitor.readiness_signal(_snapshot())[:2], ("🟢", "ready"))

    def test_transient_merge_status_stays_yellow_until_mergeable(self):
        cases = (
            ("checking", ("🟡", "状态确认中")),
            ("unchecked", ("🟡", "状态确认中")),
            ("need_rebase", ("🟡", "待 rebase")),
            ("conflict", ("🔴", "有冲突")),
            ("mergeable", ("🟢", "ready")),
        )

        for merge_status, expected in cases:
            with self.subTest(merge_status=merge_status):
                self.assertEqual(
                    mr_monitor.readiness_signal(_snapshot(merge_status=merge_status))[
                        :2
                    ],
                    expected,
                )

    def test_transient_merge_status_with_unknown_approvals_is_yellow(self):
        snapshot = _snapshot(merge_status="checking")
        snapshot.pop("approvals_left")
        snapshot.pop("approvals_query_ok")

        self.assertEqual(
            mr_monitor.readiness_signal(snapshot)[:2],
            ("🟡", "审批状态未知"),
        )

    def test_transient_merge_status_keeps_real_blocker_yellow(self):
        self.assertEqual(
            mr_monitor.readiness_signal(
                _snapshot(merge_status="checking", approvals_left=1)
            )[0],
            "🟡",
        )

    def test_panel_marks_failed_approval_query_as_unknown(self):
        detail = {
            "iid": 123,
            "title": "checking approval state",
            "labels": [],
            "assignees": [],
            "head_pipeline": {"status": "success"},
            "has_conflicts": False,
            "detailed_merge_status": "checking",
        }
        with mock.patch.object(
            mr_monitor, "api", return_value=detail
        ), mock.patch.object(
            mr_monitor,
            "mr_approval_status",
            return_value={
                "approvals_left": None,
                "approved_by": [],
                "query_ok": False,
            },
        ), mock.patch.object(
            mr_monitor, "classify_mr", return_value="AI"
        ), mock.patch.object(
            mr_monitor, "commit_count", return_value=1
        ), mock.patch.object(
            mr_monitor,
            "unresolved_threads",
            return_value={"total": 0, "by_others": 0, "who": [], "query_ok": True},
        ):
            snapshot = mr_monitor.panel_snapshot(4, 123)

        self.assertFalse(snapshot["approvals_query_ok"])
        self.assertEqual(
            mr_monitor.readiness_signal(snapshot)[:2],
            ("🟡", "审批状态未知"),
        )

    def test_panel_uses_readiness_traffic_lights(self):
        body = coolest_bot.render_mr_panel(
            [
                _snapshot(iid=1, pipeline_status="failed"),
                _snapshot(
                    iid=2,
                    threads={"total": 1, "by_others": 1, "who": ["reviewer"]},
                ),
                _snapshot(iid=3),
            ]
        )

        self.assertIn("🔴 **1** 阻塞", body)
        self.assertIn("🟡 **1** 待 ready", body)
        self.assertIn("🟢 **1** ready", body)

    def test_panel_shows_unknown_query_states_without_approval_claim(self):
        snapshots = (
            _snapshot(
                merge_status="checking",
                approvals_left=None,
                approvals_query_ok=False,
            ),
            _snapshot(
                threads={
                    "total": 0,
                    "by_others": 0,
                    "who": [],
                    "query_ok": False,
                }
            ),
        )

        for snapshot, reason in zip(snapshots, ("审批状态未知", "评论状态未知")):
            with self.subTest(reason=reason):
                body = coolest_bot.render_mr_panel([snapshot])
                self.assertIn(reason, body)
                self.assertNotIn("approve 齐", body)


if __name__ == "__main__":
    unittest.main()

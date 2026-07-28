#!/usr/bin/env python3

import importlib.util
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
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


class CodexEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = load_bot()

    def test_timeout_defaults_to_unlimited(self):
        self.assertIsNone(self.bot.TIMEOUT)
        self.assertIsNone(self.bot._session_timeout)
        self.assertIn("默认 不限时", self.bot.cmd_timeout(""))

    def test_timeout_config_accepts_off_and_numeric_values(self):
        for value in (None, False, 0, "0", "off", "none"):
            with self.subTest(value=value):
                self.assertIsNone(self.bot._parse_timeout_config(value))
        self.assertEqual(self.bot._parse_timeout_config(300), 300)
        self.assertEqual(self.bot._parse_timeout_config("45"), 45)

    def test_timeout_reset_reports_unlimited_default(self):
        previous = self.bot._session_timeout
        try:
            self.bot._session_timeout = 30
            self.assertEqual(self.bot.cmd_timeout("reset"), "⏱ 已恢复默认超时：不限时。")
            self.assertIsNone(self.bot._session_timeout)
        finally:
            self.bot._session_timeout = previous

    def test_build_codex_command_uses_workspace_sandbox(self):
        cmd = self.bot._build_codex_cmd("hello", "", False, "")
        self.assertEqual(cmd[:2], ["codex", "exec"])
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd)
        self.assertIn('approval_policy="never"', cmd)
        self.assertIn('sandbox_mode="workspace-write"', cmd)
        self.assertIn("sandbox_workspace_write.network_access=true", cmd)

    def _run_supervisor_ulimit_block(self, soft_limit, target):
        """跑一段与 coolestctl supervisor 里等价的 ulimit 逻辑，验证其行为而非字面量。

        真正执行限额的是 coolestctl 的 bash，Python 侧的 DEFAULTS 断言测不到它。
        """
        script = f"""
set -euo pipefail
ulimit -S -n {soft_limit}
nofile={target}
(
  cur_nofile="$(ulimit -Sn)"
  if [[ "$cur_nofile" =~ ^[0-9]+$ ]] && ((cur_nofile < nofile)); then
    ulimit -n "$nofile" 2>/dev/null || true
  fi
  exec printf '%s' "$(ulimit -Sn)"
) & wait $!
"""
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=30
        )

    def test_nofile_raised_when_soft_limit_below_target(self):
        result = self._run_supervisor_ulimit_block(1024, 4096)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "4096")

    def test_nofile_never_lowered_when_soft_limit_above_target(self):
        # 关键回归：绝不能把系统软限（本机 1048576）压到 4096，否则
        # node watcher / bazel 并发 action 会撞 EMFILE，表现为随机构建失败。
        result = self._run_supervisor_ulimit_block(65536, 4096)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "65536")

    def test_unreachable_target_does_not_block_startup(self):
        # 关键回归：hard limit 不足时 ulimit 失败会让子 shell 在 exec 前退出，
        # supervisor 会陷入「每 3s 重启、bot 永远起不来」的死循环。
        result = self._run_supervisor_ulimit_block(1024, 99999999)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "1024")

    def test_supervisor_does_not_set_address_space_limit(self):
        # ulimit -v 限单进程虚拟地址空间：拦不住 N 个 agent 撑爆主机，
        # 却会破坏 bazel JVM / nvcc（保留巨量虚拟地址）。总量限制走 cgroup / earlyoom。
        # 只看代码行：注释里会解释「为什么不用 ulimit -v」，不算违规。
        code = "\n".join(
            line
            for line in (ROOT / "coolestctl").read_text().splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotIn("ulimit -v", code)
        self.assertNotIn("agent_memory_mb", code)
        self.assertNotIn("agent_memory_mb", self.bot.C.behavior())

    def test_resume_uses_same_sandbox_overrides(self):
        cmd = self.bot._build_codex_cmd("continue", "thread-1", True, "")
        self.assertEqual(cmd[:4], ["codex", "exec", "resume", "thread-1"])
        self.assertIn('sandbox_mode="workspace-write"', cmd)

    def test_codex_preflight_requires_login(self):
        failed = subprocess.CompletedProcess([], 1, "", "Not logged in")
        with mock.patch.object(
            self.bot.shutil, "which", return_value="/usr/bin/codex"
        ), mock.patch.object(self.bot.subprocess, "run", return_value=failed):
            self.assertIn("尚未登录", self.bot._codex_preflight())

    def test_engine_switch_rejects_unavailable_codex(self):
        previous = self.bot._session_engine
        self.bot._session_engine = "claude"
        try:
            with mock.patch.object(
                self.bot, "_codex_preflight", return_value="Codex 尚未登录"
            ):
                result = self.bot.cmd_engine("codex")
            self.assertIn("无法切换", result)
            self.assertEqual(self.bot._session_engine, "claude")
        finally:
            self.bot._session_engine = previous

    def test_model_status_does_not_repeat_unset_codex_default(self):
        previous_engine = self.bot._session_engine
        previous_model = self.bot._session_models["codex"]
        previous_default = self.bot.DEFAULT_MODEL_CODEX
        self.bot._session_engine = "codex"
        self.bot._session_models["codex"] = ""
        self.bot.DEFAULT_MODEL_CODEX = ""
        try:
            result = self.bot.cmd_model("")
            self.assertIn("模型：**（引擎默认）**\n", result)
            self.assertNotIn("（默认 引擎默认）", result)
        finally:
            self.bot._session_engine = previous_engine
            self.bot._session_models["codex"] = previous_model
            self.bot.DEFAULT_MODEL_CODEX = previous_default

    def test_codex_model_aliases(self):
        self.assertEqual(self.bot._resolve_codex_model("sol"), "gpt-5.6-sol")
        self.assertEqual(self.bot._resolve_codex_model("Terra"), "gpt-5.6-terra")
        self.assertEqual(self.bot._resolve_codex_model("luna"), "gpt-5.6-luna")
        self.assertEqual(self.bot._resolve_codex_model("custom-model"), "custom-model")

    def test_codex_model_command_resolves_alias_for_next_exec(self):
        previous_engine = self.bot._session_engine
        previous_model = self.bot._session_models["codex"]
        self.bot._session_engine = "codex"
        try:
            result = self.bot.cmd_model("terra")
            self.assertIn("gpt-5.6-terra", result)
            cmd = self.bot._build_codex_cmd("hello", "", False, "")
            self.assertIn("-m", cmd)
            self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-5.6-terra")
        finally:
            self.bot._session_engine = previous_engine
            self.bot._session_models["codex"] = previous_model

    def test_codex_jsonl_parser(self):
        raw = "\n".join(
            [
                '{"type":"thread.started","thread_id":"thread-1"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}',
            ]
        )
        self.assertEqual(self.bot._parse_codex_jsonl(raw), ("done", "thread-1"))

    def test_run_agent_starts_new_process_group(self):
        proc = mock.Mock(pid=1234)
        proc.communicate.return_value = ("ok", "")
        proc.returncode = 0
        with mock.patch.object(
            self.bot.subprocess, "Popen", return_value=proc
        ) as popen:
            self.assertEqual(self.bot._run_agent(["codex"], "/tmp", 1), (0, "ok", ""))
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_timeout_cleanup_communicate_is_bounded(self):
        # 孙进程自己 setsid 逃出进程组并继承 stdout 管道时，无超时的 communicate
        # 会永久阻塞、卡死 worker 线程；这里要求二次 communicate 限时且吞掉超时。
        proc = mock.Mock(pid=1234)
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired("codex", 1),
            subprocess.TimeoutExpired("codex", 5),
        ]
        with mock.patch.object(
            self.bot.subprocess, "Popen", return_value=proc
        ), mock.patch.object(self.bot.os, "killpg"):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.bot._run_agent(["codex"], "/tmp", 1)
        self.assertEqual(proc.communicate.call_args.kwargs.get("timeout"), 5)

    def test_timeout_kills_process_group(self):
        proc = mock.Mock(pid=1234)
        proc.communicate.side_effect = [subprocess.TimeoutExpired("codex", 1), ("", "")]
        with mock.patch.object(
            self.bot.subprocess, "Popen", return_value=proc
        ), mock.patch.object(self.bot.os, "killpg") as killpg:
            with self.assertRaises(subprocess.TimeoutExpired):
                self.bot._run_agent(["codex"], "/tmp", 1)
        killpg.assert_called_once_with(1234, signal.SIGKILL)

    def test_stop_kills_process_group(self):
        proc = mock.Mock(pid=4321)
        proc.poll.return_value = None
        previous = self.bot._current_proc
        self.bot._current_proc = proc
        try:
            # 组在 SIGTERM 宽限期内彻底消失：探测抛 ProcessLookupError，不该再补 SIGKILL。
            def killpg(pgid, sig):
                if sig == 0:
                    raise ProcessLookupError
                return None

            with mock.patch.object(
                self.bot.os, "killpg", side_effect=killpg
            ) as patched:
                result = self.bot.stop_current_task()
            self.assertIn("已停止", result)
            self.assertEqual(
                patched.call_args_list,
                [mock.call(4321, signal.SIGTERM), mock.call(4321, 0)],
            )
        finally:
            self.bot._current_proc = previous
            self.bot._stop_flag.clear()

    def test_stop_probes_group_even_when_leader_wait_succeeds(self):
        # 回归（mock 版）：leader 正常退出、wait() 不超时时，也必须探测整组并补 SIGKILL。
        proc = mock.Mock(pid=4321)
        proc.poll.return_value = None
        proc.wait.return_value = -15  # leader 被 SIGTERM 收走，wait() 成功返回
        previous = self.bot._current_proc
        self.bot._current_proc = proc
        try:
            with mock.patch.object(self.bot.os, "killpg") as killpg:
                # 未设 side_effect：探测不抛异常 == 组里还有成员活着。
                self.bot.stop_current_task()
            self.assertEqual(
                killpg.call_args_list,
                [
                    mock.call(4321, signal.SIGTERM),
                    mock.call(4321, 0),
                    mock.call(4321, signal.SIGKILL),
                ],
            )
        finally:
            self.bot._current_proc = previous
            self.bot._stop_flag.clear()

    def test_agent_group_alive_handles_missing_group_and_permission(self):
        with mock.patch.object(self.bot.os, "killpg", side_effect=ProcessLookupError):
            self.assertFalse(self.bot._agent_group_alive(4321))
        with mock.patch.object(self.bot.os, "killpg", side_effect=PermissionError):
            self.assertTrue(self.bot._agent_group_alive(4321))
        with mock.patch.object(self.bot.os, "killpg", side_effect=OSError):
            self.assertFalse(self.bot._agent_group_alive(4321))
        # 无权限时补发 SIGKILL 同样失败，但不得把异常抛给 /stop 调用方。
        with mock.patch.object(self.bot.os, "killpg", side_effect=PermissionError):
            self.bot._signal_agent_group(mock.Mock(pid=4321), signal.SIGKILL)

    def test_stop_reaps_group_when_child_ignores_sigterm(self):
        """真进程回归：leader 对 SIGTERM 默认退出，孙进程忽略 SIGTERM 继续跑。

        修复前 proc.wait(timeout=3) 正常返回（leader returncode=-15），
        stop_current_task() 直接报「已停止」，孙进程仍在原进程组里活着。
        """
        child_code = (
            "import signal,time;"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
            "print('child-ready', flush=True);"
            "time.sleep(120)"
        )
        leader_code = (
            "import subprocess,sys,time;"
            f"subprocess.Popen([sys.executable,'-c',{child_code!r}]);"
            "time.sleep(120)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", leader_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        pgid = proc.pid
        previous = self.bot._current_proc
        try:
            # 等孙进程真正起来（它会往继承来的 stdout 管道写一行）。
            deadline = time.time() + 15
            while time.time() < deadline:
                if os.getpgid(proc.pid) == pgid and self._group_member_count(pgid) >= 2:
                    break
                time.sleep(0.1)
            self.assertGreaterEqual(self._group_member_count(pgid), 2, "孙进程没起来，场景没构造成功")

            self.bot._current_proc = proc
            result = self.bot.stop_current_task()
            self.assertIn("已停止", result)
            self.assertEqual(proc.returncode, -signal.SIGTERM, "leader 应被 SIGTERM 收走")

            deadline = time.time() + 10
            while time.time() < deadline and self.bot._agent_group_alive(pgid):
                time.sleep(0.1)
            self.assertFalse(
                self.bot._agent_group_alive(pgid),
                "/stop 报告已停止，但原进程组仍有成员存活（孙进程忽略了 SIGTERM）",
            )
        finally:
            self.bot._current_proc = previous
            self.bot._stop_flag.clear()
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()

    @staticmethod
    def _group_member_count(pgid):
        out = subprocess.run(
            ["ps", "-eo", "pgid="], capture_output=True, text=True
        ).stdout
        return sum(1 for line in out.split() if line.strip() == str(pgid))


if __name__ == "__main__":
    unittest.main()

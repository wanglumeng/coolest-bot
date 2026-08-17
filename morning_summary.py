#!/usr/bin/env python3

# -*- coding: utf-8 -*-
"""
morning_summary.py — 结构化早报，直接调 API（不过 Claude），经 coolest bot 发飞书。

内容（按 config.modules.morning_summary 开关）：
  - 天气 + 一言名言
  - 我的 open MR 状态（show_mr）
  - 飞书未完成任务（show_tasks）
  - nightly-build 最新（show_nightly）
  - sync_knowledge_index 最近一行（sync_log 路径存在时）
  - 日线文档同步（飞书→本地镜像 / 设计→Notion）结果（show_docs_sync + docs_sync_status）

用法：
  - 作为模块：coolest_bot 的 morning_thread 到点调用 send_summary()
  - 独立运行：python3 morning_summary.py
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import coolest_config as C
import mr_monitor

_CITY_CODE_CACHE = {}  # 城市名 -> 编号，解析一次后复用
_MR_QUERY_BUDGET_SECONDS = 8.0


def _remaining_timeout(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("MR query budget exhausted")
    return remaining


def _city_code(city: str) -> str:
    # 中国天气网按城市名搜编号（JSONP）：无需硬编码，取精确同名结果的编号。结果缓存。
    if city in _CITY_CODE_CACHE:
        return _CITY_CODE_CACHE[city]
    url = f"http://toy1.weather.com.cn/search?cityname={urllib.parse.quote(city)}&callback=c"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "Referer": "http://www.weather.com.cn/",
                "User-Agent": "curl/7.68",
            },
        )
        with urllib.request.urlopen(req, timeout=6) as r:
            txt = r.read().decode("utf-8", "ignore")
        # 形如 c([{"ref":"101010100~beijing~北京~Beijing~..."}, ...])
        code = None
        for cd, name in re.findall(r'"ref":"(\d[0-9A-Za-z]*)~[^~]*~([^~]+)~', txt):
            if name == city:  # 精确同名优先，避免命中景点/区县
                code = cd
                break
        if not code:
            m = re.findall(r'"ref":"(\d[0-9A-Za-z]*)~', txt)
            code = m[0] if m else None
        if code:
            _CITY_CODE_CACHE[city] = code
        return code
    except Exception:
        return None


def _weather(city: str) -> str:
    # 优先国内源（中国天气网/itboy）：按城市名查编号 -> itboy 取天气；失败再回退 wttr.in。
    code = _city_code(city)
    if code:
        w = _weather_itboy(code)
        if w:
            return w
    return _weather_wttr(city) or "（获取失败）"


def _weather_itboy(code: str) -> str:
    url = f"http://t.weather.itboy.net/api/weather/city/{code}"
    for i in range(3):  # 间歇超时/限流，重试几次
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/7.68"})
            with urllib.request.urlopen(req, timeout=8) as r:
                d = json.loads(r.read().decode())
            if d.get("status") == 200 and d.get("data"):
                data = d["data"]
                fc = (data.get("forecast") or [{}])[0]
                parts = []
                if fc.get("type"):
                    parts.append(fc["type"])  # 晴 / 多云 / 阴 …
                if data.get("wendu"):
                    parts.append(f"{data['wendu']}°C")  # 实时温度
                if data.get("shidu"):
                    parts.append(f"💧{data['shidu']}")  # 湿度(含%)
                if fc.get("fx") or fc.get("fl"):
                    parts.append(f"🌬{fc.get('fx', '')}{fc.get('fl', '')}")  # 风向+风力
                if parts:
                    return ", ".join(parts)
        except Exception:
            pass
        if i < 2:
            time.sleep(1.5)
    return ""


def _weather_wttr(city: str) -> str:
    url = f"https://wttr.in/{urllib.parse.quote(city)}?format=%C,+%t,+💧%h,+🌬%w&m"
    for i in range(3):  # wttr.in 境外，间歇超时/限流，重试几次
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/7.68"})
            with urllib.request.urlopen(req, timeout=8) as r:
                txt = r.read().decode().strip()
            if txt and "Unknown" not in txt and "Sorry" not in txt:
                return txt
        except Exception:
            pass
        if i < 2:
            time.sleep(1.5)
    return ""


def _quote() -> str:
    try:
        req = urllib.request.Request(
            "https://v1.hitokoto.cn/?c=b&c=i&c=k", headers={"User-Agent": "curl/7.68"}
        )
        with urllib.request.urlopen(req, timeout=6) as r:
            d = json.loads(r.read().decode())
        who = d.get("from_who") or d.get("from") or ""
        return d["hitokoto"] + (" ——" + who if who else "")
    except Exception:
        return "（名言获取失败）"


def _mr_block() -> str:
    g = C.gitlab()
    author = g.get("author_id", 0)
    if not author:
        return "⚠️ 未配置 gitlab.author_id"
    tok = C.gitlab_token()
    if not tok:
        return "⚠️ GITLAB_TOKEN 未配置"
    deadline = time.monotonic() + _MR_QUERY_BUDGET_SECONDS
    try:
        mrs = mr_monitor.get_open_mrs(author, timeout=_remaining_timeout(deadline))
    except TimeoutError:
        return "⚠️ 获取超时"
    except Exception as e:
        return f"⚠️ 获取失败: {e}"
    if not isinstance(mrs, list):
        return "⚠️ 获取失败"
    if not mrs:
        return "✅ 无 open MR"
    out = [f"共 {len(mrs)} 条 open MR："]
    for mr in mrs[:5]:
        iid = mr["iid"]
        pid = mr.get("project_id") or g.get("project_id", 4)
        draft = "[Draft] " if mr.get("draft") or mr.get("work_in_progress") else ""
        try:
            detail = mr_monitor.mr_detail(
                pid, iid, timeout=_remaining_timeout(deadline)
            )
            pipeline = detail.get("head_pipeline") or {}
            merge_status = detail.get("detailed_merge_status")
            approval = {
                "approvals_left": None,
                "approved_by": [],
                "query_ok": False,
            }
            if merge_status in ("checking", "unchecked"):
                try:
                    approval = mr_monitor.mr_approval_status(
                        pid, iid, timeout=_remaining_timeout(deadline)
                    )
                except TimeoutError:
                    pass
            threads = {
                "total": 0,
                "by_others": 0,
                "who": [],
                "query_ok": False,
            }
            try:
                threads = mr_monitor.unresolved_threads(
                    pid, iid, timeout=_remaining_timeout(deadline)
                )
            except TimeoutError:
                pass
            snapshot = {
                "draft": bool(detail.get("draft") or detail.get("work_in_progress")),
                "labels": detail.get("labels") or [],
                "threads": threads,
                "pipeline_status": pipeline.get("status"),
                "has_conflicts": bool(detail.get("has_conflicts")),
                "merge_status": merge_status,
                "approvals_left": approval["approvals_left"],
                "approvals_query_ok": approval["query_ok"],
            }
            light, reason, _ = mr_monitor.readiness_signal(snapshot)
        except TimeoutError:
            light, reason = "🟡", "状态获取超时"
        except Exception:
            light, reason = "🟡", "状态获取失败"
        out.append(f"  {light} !{iid} {draft}{mr.get('title','')[:40]} · {reason}")
    if len(mrs) > 5:
        out.append(f"  …（还有 {len(mrs)-5} 条）")
    return "\n".join(out)


def _task_block() -> str:
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    try:
        result = subprocess.run(
            [
                "lark-cli",
                "task",
                "+get-my-tasks",
                "--complete=false",
                "--page-all",
                "--as",
                "user",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
        payload = json.loads(result.stdout)
        if result.returncode != 0 or not payload.get("ok"):
            raise ValueError("task query failed")
        data = payload.get("data") or {}
        tasks = data.get("tasks") or data.get("items") or []
        if not isinstance(tasks, list):
            raise ValueError("invalid task response")
    except Exception:
        return "⚠️ 获取失败（不影响其他早报内容）"
    if not tasks:
        return "✅ 无未完成任务"
    mr_status = {}
    mr_record_count = 0
    for task in tasks:
        summary = task.get("summary") or ""
        match = re.search(r"/merge_requests/(\d+)", summary)
        if not match or not ("已进入当天smoke" in summary or "当天冒烟已通过" in summary):
            continue
        mr_record_count += 1
        iid = int(match.group(1))
        mr_status[iid] = mr_status.get(iid, False) or "当天冒烟已通过" in summary
    other_count = len(tasks) - mr_record_count
    duplicate_count = mr_record_count - len(mr_status)
    out = [f"共 {len(tasks)} 项未完成，按 MR 去重后涉及 {len(mr_status)} 个："]
    line_number = 1
    passed = [f"!{iid}" for iid, is_passed in sorted(mr_status.items()) if is_passed]
    waiting = [
        f"!{iid}" for iid, is_passed in sorted(mr_status.items()) if not is_passed
    ]
    if passed:
        out.append(f"  {line_number}）冒烟已通过：{'、'.join(passed)}")
        line_number += 1
    if waiting:
        out.append(f"  {line_number}）仍待冒烟结果：{'、'.join(waiting)}")
        line_number += 1
    if duplicate_count:
        out.append(f"  {line_number}）已合并 {duplicate_count} 条重复或历史提醒。")
        line_number += 1
    if other_count:
        out.append(f"  {line_number}）另有 {other_count} 项非 MR 任务，请在飞书任务中查看。")
    return "\n".join(out)


def _nightly_block() -> str:
    tsv = C.expand(C.nightly().get("status_tsv", ""))
    if not tsv or not Path(tsv).exists():
        return "⚠️ 无记录"
    lines = [l for l in Path(tsv).read_text().splitlines() if l.strip()]
    if not lines:
        return "⚠️ 无记录"
    p = lines[-1].split("\t")
    st = p[1] if len(p) > 1 else "?"
    head = p[2] if len(p) > 2 else "?"
    dur = p[3] if len(p) > 3 else "?"
    note = p[5] if len(p) > 5 else ""
    if st == "OK":
        return f"✅ 成功  commit: {head}  耗时: {dur}"
    return f"❌ 失败  commit: {head}  耗时: {dur}\n   原因: {note}"


def _docs_sync_block(status_path: str) -> str:
    """读日线文档同步状态文件（sync_docs_daily.sh 写的 JSON），汇成一行早报。"""
    try:
        d = json.loads(Path(status_path).read_text())
    except Exception:
        return "⚠️ 无记录"
    icon = "✅" if d.get("ok") else "⚠️"
    mirror = d.get("mirror", "?")
    notion = d.get("notion", "?")
    bitable = d.get("bitable", "")
    msg = f"{icon} {d.get('ts','?')}\n   {mirror}\n   {notion}"
    if bitable:
        msg += f"\n   bitable: {bitable}"
    return msg


def build_message() -> str:
    m = C.module("morning_summary")
    city = m.get("city", "北京")
    dow = "周一周二周三周四周五周六周日"[
        time.localtime().tm_wday * 2 : time.localtime().tm_wday * 2 + 2
    ]
    blocks = [
        f"☀️ **{time.strftime('%Y-%m-%d')} {dow} 早上好！**\n",
        f"🌤️ {city}天气：{_weather(city)}",
        f"💬 {_quote()}",
        "\n---\n",
    ]
    # 各段缺数据源则静默跳过，不显示「未配置/无记录」噪音（默认关，按需开）
    if m.get("show_mr", True) and C.gitlab().get("author_id", 0):
        blocks.append(f"**📋 我的 MR 状态**\n{_mr_block()}\n")
    if m.get("show_tasks", False):
        blocks.append(f"**📌 飞书未完成任务**\n{_task_block()}\n")
    if m.get("show_nightly", False):
        blocks.append(f"**🔨 nightly-build**\n{_nightly_block()}\n")
    sync_log = C.expand(m.get("sync_log", ""))
    if m.get("show_sync", False) and sync_log and Path(sync_log).exists():
        try:
            last = [l for l in Path(sync_log).read_text().splitlines() if l.strip()][-1]
            blocks.append(f"**📚 sync_knowledge_index**\n✅ {last}")
        except Exception:
            pass
    docs_sync_status = C.expand(m.get("docs_sync_status", ""))
    if (
        m.get("show_docs_sync", False)
        and docs_sync_status
        and Path(docs_sync_status).exists()
    ):
        blocks.append(
            f"**📄 文档同步（镜像 / Notion）**\n{_docs_sync_block(docs_sync_status)}\n"
        )
    return "\n".join(blocks).rstrip()


def send_summary() -> bool:
    """发送早报，失败重试 3 次（间隔 30s）。返回是否成功。"""
    uid = C.owner_open_id()
    if not uid:
        print("WARN: owner_open_id 未配置，跳过早报", file=sys.stderr)
        return False
    msg = build_message()
    # 幂等 key：3 次重试共用同一 key，若某次「超时但其实已送达」飞书按此去重，避免重复早报。
    key = hashlib.md5(msg.encode("utf-8")).hexdigest()
    for attempt in (1, 2, 3):
        try:
            r = subprocess.run(
                # --markdown=value 等号形式：早报含 --- 分隔线，空格形式会被当 flag
                [
                    "lark-cli",
                    "im",
                    "+messages-send",
                    "--as",
                    "bot",
                    "--user-id",
                    uid,
                    f"--markdown={msg}",
                    f"--idempotency-key={key}",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            compact = r.stdout.replace(" ", "")
            if r.returncode == 0 and ('"ok":true' in compact or '"code":0' in compact):
                return True
        except Exception as e:
            print(f"morning_summary 发送失败(attempt {attempt}): {e}", file=sys.stderr)
        if attempt < 3:
            time.sleep(30)
    print("morning_summary 三次发送均失败", file=sys.stderr)
    return False


if __name__ == "__main__":
    sys.exit(0 if send_summary() else 1)

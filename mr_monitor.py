#!/usr/bin/env python3

# -*- coding: utf-8 -*-
"""
mr_monitor.py — 巡检名下 open MR 的风吹草动，经 coolest bot 发飞书私聊。

检测项（与上轮快照 diff）：
  - 新评论（user_notes_count 增加）→ 列出最新评论作者 + 摘要
  - pipeline 进入终态（failed / canceled / success）
  - 合并状态变成冲突 / 不可合并
  - approve 状态变化（被 approve / 撤销）
  - draft 状态翻转
  - MR 被 merged / closed（移除跟踪并通知）
  - 新出现的 open MR（开始跟踪并通知）

首轮（无状态文件）只建立快照 + 发一条「监控已启动」消息，不为现状刷屏。
状态文件：BASE_DIR/var/mr_monitor_state.json

用法：
  - 作为模块：coolest_bot 的 mr_monitor_thread 周期调用 run_once()
  - 独立运行：python3 mr_monitor.py
配置全部走 coolest_config（gitlab.* / owner_open_id / modules.mr_monitor）。
"""
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import coolest_config as C

STATE_FILE = str(C.VAR_DIR / "mr_monitor_state.json")
CONFLICT_STATES = {"conflict", "broken_status"}


def readiness_signal(snapshot: dict) -> tuple:
    """Return the MR readiness traffic light, reason, and sort rank.

    Red is reserved for hard failures (conflicts, failed pipeline, or an
    otherwise broken merge state). Yellow means the MR is not ready yet,
    including unresolved review comments. Green means GitLab has finished
    computing mergeability and reports the MR as mergeable, with no readiness
    blocker visible.
    """
    merge_status = snapshot.get("merge_status") or snapshot.get(
        "detailed_merge_status", ""
    )
    pipeline_status = snapshot.get("pipeline_status")
    if snapshot.get("has_conflicts") or merge_status == "conflict":
        return "🔴", "有冲突", 0
    if pipeline_status == "failed":
        return "🔴", "pipeline 失败", 0
    if merge_status == "broken_status":
        return "🔴", "不可合", 0

    threads = snapshot.get("threads") or {}
    if threads.get("query_ok") is False:
        return "🟡", "评论状态未知", 1
    if threads.get("total"):
        return "🟡", f"{threads['total']} 条未解决评论", 1
    labels = snapshot.get("labels") or []
    if "ai-review-reject" in labels or merge_status == "requested_changes":
        return "🟡", "review 待修改", 1
    if snapshot.get("draft") or merge_status == "draft_status":
        return "🟡", "Draft", 1
    if merge_status in ("checking", "unchecked"):
        approvals_left = snapshot.get("approvals_left")
        if snapshot.get("approvals_query_ok") is not True or approvals_left is None:
            return "🟡", "审批状态未知", 1
        if approvals_left != 0:
            return "🟡", "待 approve", 1
        return "🟡", "状态确认中", 1
    if snapshot.get("approvals_left") or merge_status == "not_approved":
        return "🟡", "待 approve", 1
    if merge_status == "need_rebase":
        return "🟡", "待 rebase", 1
    if merge_status == "blocked_status":
        return "🟡", "待前置 MR", 1
    if merge_status == "discussions_not_resolved":
        return "🟡", "有未解决评论", 1
    if pipeline_status and pipeline_status not in ("success", "skipped"):
        return "🟡", f"pipeline {pipeline_status}", 1
    if merge_status != "mergeable":
        return "🟡", "状态确认中", 1
    return "🟢", "ready", 2


def _gl():
    return C.gitlab()


def _api_base() -> str:
    host = _gl().get("host", "").rstrip("/")
    return host if host.endswith("/api/v4") else host + "/api/v4"


def _web_mr(iid) -> str:
    host = _gl().get("host", "").rstrip("/")
    host = host[: -len("/api/v4")] if host.endswith("/api/v4") else host
    return f"{host}/{_gl().get('project_path', '')}/-/merge_requests/{iid}"


def api(path, params=None, timeout=20):
    tok = C.gitlab_token()
    if not tok:
        raise RuntimeError("GITLAB_TOKEN 未配置")
    url = f"{_api_base()}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": tok})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def get_open_mrs(author_id, timeout=20):
    return api(
        "merge_requests",
        {
            "author_id": author_id,
            "state": "opened",
            "scope": "all",
            "per_page": 50,
        },
        timeout=timeout,
    )


def mr_detail(pid, iid, timeout=20):
    return api(f"projects/{pid}/merge_requests/{iid}", timeout=timeout)


def mr_approval_status(pid, iid, timeout=20) -> dict:
    out = {"approvals_left": None, "approved_by": [], "query_ok": False}
    try:
        approval = api(
            f"projects/{pid}/merge_requests/{iid}/approvals", timeout=timeout
        )
    except Exception:
        return out
    if not isinstance(approval, dict) or "approvals_left" not in approval:
        return out
    out["approvals_left"] = approval["approvals_left"]
    out["approved_by"] = [
        (item.get("user") or {}).get("name", "?")
        for item in approval.get("approved_by", [])
    ]
    out["query_ok"] = True
    return out


def mr_approvals(pid, iid):
    try:
        a = api(f"projects/{pid}/merge_requests/{iid}/approvals")
        return sorted(u["user"]["username"] for u in a.get("approved_by", []))
    except Exception:
        return []


def latest_user_notes(pid, iid, limit=5):
    try:
        notes = api(
            f"projects/{pid}/merge_requests/{iid}/notes",
            {"sort": "desc", "order_by": "created_at", "per_page": 20},
        )
    except Exception:
        return []
    out = []
    for n in notes:
        if n.get("system"):
            continue
        body = (n.get("body") or "").strip().replace("\n", " ")
        if len(body) > 80:
            body = body[:80] + "…"
        out.append({"author": n.get("author", {}).get("name", "?"), "body": body})
        if len(out) >= limit:
            break
    return out


def commit_count(pid, iid) -> int:
    """MR 的 commit 数。用 per_page=1 拿 X-Total 头，别把上百个 commit 全拉回来。"""
    tok = C.gitlab_token()
    url = f"{_api_base()}/projects/{pid}/merge_requests/{iid}/commits?per_page=1"
    try:
        req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": tok})
        with urllib.request.urlopen(req, timeout=20) as r:
            total = r.headers.get("X-Total")
            if total is not None:
                return int(total)
            return len(json.loads(r.read().decode()))
    except Exception:
        return 0


def unresolved_threads(pid, iid, timeout=20) -> dict:
    """未收口（未 resolved）的讨论串。

    别用 MR detail 的 user_notes_count —— 那是评论总数（含已解决、含自己发的），
    回答不了「还剩几条要我处理」。只有 discussions 接口带 resolvable/resolved。

    返回 {"total": N, "by_others": M, "who": [...], "query_ok": bool}：
    by_others = 别人挑起且未收口的，才是真正欠你处理的部分
    （你自己发的未收口串不该催你）。query_ok=False 时不得误判为 ready。
    """
    me = int(_gl().get("author_id", 0) or 0)
    out = {"total": 0, "by_others": 0, "who": [], "query_ok": False}
    deadline = time.monotonic() + timeout
    discussions = []
    try:
        page = 1
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return out
            batch = api(
                f"projects/{pid}/merge_requests/{iid}/discussions",
                {"page": page, "per_page": 100},
                timeout=remaining,
            )
            if not isinstance(batch, list):
                return out
            discussions.extend(batch)
            if len(batch) < 100:
                break
            page += 1
    except Exception:
        return out
    out["query_ok"] = True
    who = []
    for d in discussions:
        pending = [
            n
            for n in (d.get("notes") or [])
            if n.get("resolvable") and not n.get("resolved") and not n.get("system")
        ]
        if not pending:
            continue
        out["total"] += 1
        author = pending[0].get("author") or {}
        if int(author.get("id") or 0) != me:
            out["by_others"] += 1
            name = author.get("name") or author.get("username") or "?"
            if name not in who:
                who.append(name)
    out["who"] = who[:3]
    return out


# 按「改动落在哪」判 MR 类别 —— 标题前缀是手写的，同一类能写出 hmi / hmi-CustomerA /
# proto / hmi-bot 好几种，不可靠；路径才是硬证据。
# 用前缀匹配而非关键词：例如 experimental/users/<user>/hmi-bot 含 "hmi" 却是 AI 类，
# 关键词匹配会判错。
_CAT_RULES = (
    (
        "AI",
        (
            "skills/",
            ".cursor/skills/",
            ".claude/",
            "docs/agents/",
            "experimental/users/",
        ),
    ),
    ("HMI", ("src/hmi/", "src/proto/hmi/", "src/data_forwarding/")),
)
_PATHS_CACHE = {}  # (iid, sha) → 类别；路径只随 sha 变，缓存掉可省一次接口/轮


def mr_paths(pid, iid, limit=30) -> list:
    """MR 改动的文件路径。GitLab 没有「只要路径」的接口，diffs 会带上 patch 正文，
    故限 per_page —— 判类别用不着看全量。"""
    try:
        d = api(f"projects/{pid}/merge_requests/{iid}/diffs", {"per_page": limit})
    except Exception:
        return []
    return [x.get("new_path") or x.get("old_path") or "" for x in d]


def classify_mr(pid, iid, sha=None) -> str:
    """→ "HMI" / "AI" / ""（判不出）。

    按命中文件数投票，不是命中即判：!<MR_ID> 那种迁 proto 的会顺带改一个 skills/ 下的
    脚本，命中即判会把 87 个 HMI 文件的 MR 判成 AI。
    """
    key = (iid, sha)
    if sha and key in _PATHS_CACHE:
        return _PATHS_CACHE[key]
    score = {}
    for p in mr_paths(pid, iid):
        for cat, prefixes in _CAT_RULES:
            if any(p.startswith(x) for x in prefixes):
                score[cat] = score.get(cat, 0) + 1
                break
    cat = max(score, key=score.get) if score else ""
    if sha:
        _PATHS_CACHE[key] = cat
    return cat


def panel_snapshot(pid, iid) -> dict:
    """面板用的单条 MR 状态。比 snapshot() 多 commit 数 / 未收口讨论 / approve 缺口，
    这些要额外接口（每条 MR 4 次调用），故与 snapshot()（推送用，走轻量 diff）分开。

    必须走单条详情接口：列表接口（get_open_mrs）不返回 head_pipeline / has_conflicts
    / diverged_commits_count，拿列表对象直接填会得到一片空值。
    diverged_commits_count 还要显式带 include_diverged_commits_count 才给。
    """
    d = api(
        f"projects/{pid}/merge_requests/{iid}",
        {"include_diverged_commits_count": "true"},
    )
    hp = d.get("head_pipeline") or {}
    approval = mr_approval_status(pid, iid)
    return {
        "iid": iid,
        "title": d.get("title", ""),
        # 用 _web_mr（按配置的 host 拼，= gitlab-ro）而不是接口回的 web_url：
        # web_url 永远是写实例 gitlab-cn，贴给人看要 ro。
        "url": _web_mr(iid),
        "cat": classify_mr(pid, iid, d.get("sha")),
        "labels": d.get("labels") or [],
        # 挂没挂 merge queue bot：assignee 含 uid 78 或带 ai-mergebot-enable 标签。
        # 只读上报，本模块从不代加 —— 加 bot 是合入授权，得机主自己来。
        "marge_bot": bool(
            any(int(a.get("id") or 0) == 78 for a in d.get("assignees") or [])
            or "ai-mergebot-enable" in (d.get("labels") or [])
        ),
        "draft": bool(d.get("draft") or d.get("work_in_progress")),
        "commits": commit_count(pid, iid),
        "threads": unresolved_threads(pid, iid),
        "pipeline_status": hp.get("status"),
        "has_conflicts": bool(d.get("has_conflicts")),
        "merge_status": d.get("detailed_merge_status"),
        "approvals_left": approval["approvals_left"],
        "approvals_query_ok": approval["query_ok"],
        "approved_by": approval["approved_by"],
        "behind": d.get("diverged_commits_count"),
        "updated_at": d.get("updated_at"),
        "target": d.get("target_branch"),
    }


def panel_snapshots() -> list:
    """名下全部 open MR 的面板状态。列表接口一次拿全，再逐条补细节。"""
    author = int(_gl().get("author_id", 0) or 0)
    if not author:
        return []
    pid = _gl().get("project_id", 4)
    out = []
    for m in get_open_mrs(author):
        try:
            out.append(panel_snapshot(m.get("project_id", pid), m["iid"]))
        except Exception:
            continue
    return out


def snapshot(pid, iid):
    d = mr_detail(pid, iid)
    hp = d.get("head_pipeline") or {}
    return {
        "iid": iid,
        "state": d.get("state", "opened"),
        "title": d.get("title", ""),
        "draft": bool(d.get("draft") or d.get("work_in_progress")),
        "sha": d.get("sha"),
        "user_notes_count": d.get("user_notes_count", 0),
        "detailed_merge_status": d.get("detailed_merge_status"),
        "has_conflicts": bool(d.get("has_conflicts")),
        "pipeline_id": hp.get("id"),
        "pipeline_status": hp.get("status"),
        "approvals": mr_approvals(pid, iid),
        "updated_at": d.get("updated_at"),
    }


def diff_mr(pid, prev, cur):
    lines = []
    if cur["user_notes_count"] > prev["user_notes_count"]:
        n_new = cur["user_notes_count"] - prev["user_notes_count"]
        notes = latest_user_notes(pid, cur["iid"], limit=min(n_new, 3))
        lines.append(f"  💬 新增 {n_new} 条评论")
        for nt in notes:
            lines.append(f"     · **{nt['author']}**: {nt['body']}")

    if (
        cur["pipeline_id"] != prev["pipeline_id"]
        or cur["pipeline_status"] != prev["pipeline_status"]
    ):
        st = cur["pipeline_status"]
        if st == "failed":
            lines.append(f"  ❌ pipeline 失败（{prev.get('pipeline_status')} → {st}）")
        elif st == "canceled":
            lines.append("  ⚠️ pipeline 被取消")
        elif st == "success":
            lines.append("  ✅ pipeline 通过")

    if cur["has_conflicts"] and not prev["has_conflicts"]:
        lines.append("  ⚠️ 出现合并冲突")
    elif (
        cur["detailed_merge_status"] in CONFLICT_STATES
        and prev["detailed_merge_status"] not in CONFLICT_STATES
    ):
        lines.append(f"  ⚠️ 合并状态: {cur['detailed_merge_status']}")

    if cur["approvals"] != prev["approvals"]:
        added = set(cur["approvals"]) - set(prev["approvals"])
        removed = set(prev["approvals"]) - set(cur["approvals"])
        if added:
            lines.append(f"  👍 新 approve: {', '.join(sorted(added))}")
        if removed:
            lines.append(f"  ↩️ 撤销 approve: {', '.join(sorted(removed))}")

    if cur["draft"] != prev["draft"]:
        lines.append("  📝 转为 Draft" if cur["draft"] else "  🚀 取消 Draft（ready）")
    return lines


def send_feishu(markdown):
    uid = C.owner_open_id()
    if not uid:
        print("WARN: owner_open_id 未配置，跳过发送", file=sys.stderr)
        return
    # 幂等 key = 内容哈希：投递层若重试（首次已送达但 ack 超时）飞书按此去重，避免重复推送。
    key = hashlib.md5(markdown.encode("utf-8")).hexdigest()
    # --markdown=value 等号形式：避免以 -/--- 开头的内容被 lark-cli 当 flag
    r = subprocess.run(
        [
            "lark-cli",
            "im",
            "+messages-send",
            "--as",
            "bot",
            "--user-id",
            uid,
            f"--markdown={markdown}",
            f"--idempotency-key={key}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    # mr_monitor 在 coolest 线程内 print 到 stderr → 落进 coolest_bot.log（恢复推送可观测性）
    print(
        f"[mr_monitor] send rc={r.returncode} key={key[:8]} len={len(markdown)}",
        file=sys.stderr,
    )


def _hl(v):
    """卡片里高亮一个值：加粗 + 蓝色（飞书卡片无行内 code，用它做等效强调）。"""
    return f'**<font color="blue">{v}</font>**'


def send_card(title, body_md, template="blue", buttons=None):
    """发飞书交互卡片（MR 动态用蓝卡 + 跳转按钮）。失败降级为纯文本，保证消息不丢。"""
    uid = C.owner_open_id()
    if not uid:
        print("WARN: owner_open_id 未配置，跳过发送", file=sys.stderr)
        return
    # markdown 组件（非 div+lark_md）：飞书卡片里 <font> 上色写法要它才渲染。
    elements = [{"tag": "markdown", "content": body_md}]
    btns = [b for b in (buttons or []) if b and b[1]]
    if btns:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": t},
                        "url": u,
                        "type": "default",
                    }
                    for t, u in btns
                ],
            }
        )
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": elements,
    }
    content = json.dumps(card, ensure_ascii=False)
    key = hashlib.md5(f"{title}:{body_md}".encode("utf-8")).hexdigest()
    r = subprocess.run(
        [
            "lark-cli",
            "im",
            "+messages-send",
            "--as",
            "bot",
            "--user-id",
            uid,
            "--msg-type",
            "interactive",
            f"--content={content}",
            f"--idempotency-key={key}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    print(f"[mr_monitor] card rc={r.returncode} key={key[:8]}", file=sys.stderr)
    if r.returncode != 0:
        print(f"[mr_monitor] card 降级纯文本: {r.stderr[:150]}", file=sys.stderr)
        send_feishu(f"**{title}**\n\n{body_md}")


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return None


def save_state(state):
    C.ensure_var()
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def run_once() -> str:
    """巡检一次。返回简短状态串（供日志）。"""
    author = _gl().get("author_id", 0)
    if not author:
        return "skip: gitlab.author_id 未配置"
    if not C.gitlab_token():
        return "skip: 无 GITLAB_TOKEN"
    if not _gl().get("host"):
        return "skip: gitlab.host 未配置"
    pid = _gl().get("project_id", 0)
    interval_min = int(C.module("mr_monitor").get("interval", 300)) // 60

    open_mrs = get_open_mrs(author)
    cur_state = {}
    for m in open_mrs:
        iid = str(m["iid"])
        try:
            s = snapshot(pid, int(iid))
            if s.get("state") != "opened":
                # get_open_mrs 偶发返回刚关闭的 MR（API 竞态），直接跳过避免噪音通知
                print(f"skip !{iid} state={s.get('state')}", file=sys.stderr)
                continue
            cur_state[iid] = s
        except Exception as e:
            print(f"snapshot !{iid} 失败: {e}", file=sys.stderr)

    prev_state = load_state()

    if prev_state is None:
        lines = [
            f"  !{s['iid']} {'[Draft] ' if s['draft'] else ''}{s['title'][:48]}"
            for s in cur_state.values()
        ]
        body = (
            f"每 {interval_min} 分钟巡检一次，当前跟踪 {len(cur_state)} 个 open MR：\n"
            + "\n".join(lines)
            + "\n\n有新评论 / pipeline 失败 / 冲突 / approve 变化 / 合并 时会第一时间通知你。"
        )
        send_card("🛰️ MR 监控已启动", body, template="blue")
        save_state(cur_state)
        return f"首轮快照，跟踪 {len(cur_state)} 个 MR"

    # 收集 (iid, 文本块)：iid 用于给卡片生成「打开 !iid」跳转按钮
    changes = []
    for iid, cur in cur_state.items():
        prev = prev_state.get(iid)
        if prev is None:
            changes.append(
                (iid, f"🆕 新 MR {_hl('!' + iid)} {cur['title'][:48]}\n  {_web_mr(iid)}")
            )
            continue
        lines = diff_mr(pid, prev, cur)
        if lines:
            changes.append(
                (
                    iid,
                    f"🔔 {_hl('!' + iid)} {cur['title'][:42]}\n"
                    + "\n".join(lines)
                    + f"\n  {_web_mr(iid)}",
                )
            )

    for iid, prev in prev_state.items():
        if iid not in cur_state:
            try:
                st = mr_detail(pid, int(iid)).get("state")
            except Exception:
                st = "unknown"
            tag = {"merged": "✅ 已合并", "closed": "🚫 已关闭"}.get(st, f"({st})")
            changes.append(
                (iid, f"{tag} {_hl('!' + iid)} {prev['title'][:42]}\n  {_web_mr(iid)}")
            )

    if changes:
        body = "\n\n".join(t for _, t in changes)
        # 前 3 个变动 MR 给醒目跳转按钮（其余仍能点正文内嵌链接，不丢入口）
        btns = [(f"打开 !{iid}", _web_mr(iid)) for iid, _ in changes[:3]]
        send_card("📣 MR 动态", body, template="blue", buttons=btns)
        save_state(cur_state)
        return f"发送 {len(changes)} 条动态"
    save_state(cur_state)
    return "无变化"


if __name__ == "__main__":
    print(run_once())

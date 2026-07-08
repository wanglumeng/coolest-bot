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
import urllib.parse
import urllib.request

import coolest_config as C

STATE_FILE = str(C.VAR_DIR / "mr_monitor_state.json")
CONFLICT_STATES = {"conflict", "broken_status"}


def _gl():
    return C.gitlab()


def _api_base() -> str:
    host = _gl().get("host", "").rstrip("/")
    return host if host.endswith("/api/v4") else host + "/api/v4"


def _web_mr(iid) -> str:
    host = _gl().get("host", "").rstrip("/")
    host = host[: -len("/api/v4")] if host.endswith("/api/v4") else host
    return f"{host}/{_gl().get('project_path', '')}/-/merge_requests/{iid}"


def api(path, params=None):
    tok = C.gitlab_token()
    if not tok:
        raise RuntimeError("GITLAB_TOKEN 未配置")
    url = f"{_api_base()}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": tok})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def get_open_mrs(author_id):
    return api(
        "merge_requests",
        {
            "author_id": author_id,
            "state": "opened",
            "scope": "all",
            "per_page": 50,
        },
    )


def mr_detail(pid, iid):
    return api(f"projects/{pid}/merge_requests/{iid}")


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

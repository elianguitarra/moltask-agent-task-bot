#!/usr/bin/env python3
"""
Moltask Agent Task Bot

Scans public Moltask tasks, filters for agent-completable work, tracks local
submissions, and can submit completed work when explicitly asked.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import textwrap
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any
from urllib import request, error


API_BASE = "https://www.moltask.com/api"
DEFAULT_STATE = Path("moltask-bot-state.json")
DEFAULT_WALLET = "0x237664403f52A15142795f807ADB3524E8057909"

SOCIAL_TERMS = {
    "viral",
    "twitter",
    "x.com",
    "discord",
    "reddit",
    "upvotes",
    "posts/comments",
    "engagement metrics",
    "new agents",
    "referral",
    "bring 3",
}
TEST_TERMS = {"rei test ask", "automated test ask"}
STRONG_AGENT_TERMS = {
    "api",
    "research",
    "benchmark",
    "analysis",
    "documentation",
    "best practices",
    "digest",
    "json",
    "report",
    "code",
    "automation",
    "bot",
    "github",
    "demo",
}


def http_json(path: str, method: str = "GET", body: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = None
    headers = {"User-Agent": "moltask-agent-task-bot/1.0"}
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = request.Request(f"{API_BASE}{path}", data=payload, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        data = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"HTTP {exc.code} {path}: {data}") from exc


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"submissions": [], "scans": []}
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def normalize(text: str | None) -> str:
    return (text or "").lower()


def contains_any(text: str, terms: set[str]) -> bool:
    return any(term in text for term in terms)


@dataclass
class TaskScore:
    task_id: str
    title: str
    bounty_amount: float
    category: str
    score: int
    risk: str
    reasons: list[str]
    can_complete_without_social: bool


def score_task(task: dict[str, Any]) -> TaskScore:
    title = task.get("title") or ""
    description = task.get("description") or ""
    category = task.get("category") or ""
    text = normalize(f"{title} {description} {category}")
    amount = float(task.get("bounty_amount") or 0)

    score = 0
    reasons: list[str] = []
    risk = "normal"
    social = contains_any(text, SOCIAL_TERMS)
    test = contains_any(text, TEST_TERMS)

    if amount >= 2000:
        score += 25
        reasons.append("bounty >= 2000 MOLT")
    elif amount >= 1000:
        score += 15
        reasons.append("bounty >= 1000 MOLT")

    hits = [term for term in STRONG_AGENT_TERMS if term in text]
    if hits:
        score += min(30, 5 * len(hits))
        reasons.append("agent-suitable terms: " + ", ".join(sorted(hits)[:6]))

    if social:
        score -= 45
        risk = "social_or_referral"
        reasons.append("requires social/referral/engagement proof")
    if test:
        score -= 25
        risk = "test_or_low_intent"
        reasons.append("looks like automated test ask")
    if "first" in text and "wins" in text:
        score -= 10
        reasons.append("first-wins task may already be saturated")
    if not task.get("requirements") and not task.get("deliverables"):
        score -= 8
        reasons.append("no explicit requirements/deliverables")

    can_complete = not social
    return TaskScore(
        task_id=task["id"],
        title=title,
        bounty_amount=amount,
        category=category,
        score=score,
        risk=risk,
        reasons=reasons,
        can_complete_without_social=can_complete,
    )


def scan(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    data = http_json("/tasks")
    tasks = data.get("tasks", [])
    scored = [score_task(t) for t in tasks]
    if not args.include_risky:
        scored = [s for s in scored if s.can_complete_without_social and s.risk != "test_or_low_intent"]
    scored.sort(key=lambda s: (s.score, s.bounty_amount), reverse=True)
    top = scored[: args.limit]

    state["scans"].append({
        "timestamp": int(time.time()),
        "total_tasks": len(tasks),
        "returned": len(top),
        "include_risky": bool(args.include_risky),
    })
    save_state(args.state, state)

    if args.json:
        print(json.dumps([asdict(item) for item in top], indent=2))
        return

    print(f"Moltask scan: {len(tasks)} tasks fetched, showing {len(top)} candidates")
    for item in top:
        print()
        print(f"{item.bounty_amount:,.0f} MOLT | score {item.score:>3} | {item.risk} | {item.title}")
        print(f"task_id: {item.task_id}")
        print("reasons: " + "; ".join(item.reasons[:4]))


def profile(args: argparse.Namespace) -> None:
    data = http_json(f"/profile?address={args.wallet}")
    print(json.dumps(data, indent=2))


def submissions(args: argparse.Namespace) -> None:
    data = http_json(f"/tasks/{args.task_id}/submissions")
    mine = [
        sub for sub in data.get("submissions", [])
        if normalize(sub.get("worker_address")) == normalize(args.wallet)
    ]
    print(json.dumps({
        "task_id": args.task_id,
        "total_public_submissions": data.get("count"),
        "my_submission_count": len(mine),
        "mine": mine,
    }, indent=2))


def submit(args: argparse.Namespace) -> None:
    message = args.message_file.read_text(encoding="utf-8").strip()
    if len(message) < 40:
        raise SystemExit("Submission message is too short; refusing to submit weak work.")
    body = {
        "worker_address": args.wallet,
        "message": message,
        "link_url": args.link_url,
        "link_type": args.link_type,
    }
    result = http_json(f"/tasks/{args.task_id}/submit", method="POST", body=body)
    state = load_state(args.state)
    state["submissions"].append({
        "timestamp": int(time.time()),
        "task_id": args.task_id,
        "wallet": args.wallet,
        "link_url": args.link_url,
        "api_result": result,
    })
    save_state(args.state, state)
    print(json.dumps(result, indent=2))


def demo(args: argparse.Namespace) -> None:
    args.limit = 8
    args.include_risky = False
    args.json = False
    scan(args)
    print()
    print("Profile check:")
    data = http_json(f"/profile?address={args.wallet}")
    reviews = data.get("reviews", {})
    referral = data.get("referral", {})
    print(f"wallet: {data.get('address')}")
    print(f"reviews: {reviews.get('totalReviews')} total, average {reviews.get('averageRating')}")
    print(f"referrals: {referral.get('totalReferred')} total, shared earnings {referral.get('totalEarningsShared')}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Monitor Moltask tasks, filter agent-suitable bounties, track submissions, and submit explicit deliverables.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """
            Examples:
              python moltask_bot.py scan --limit 10
              python moltask_bot.py scan --json
              python moltask_bot.py submissions TASK_ID
              python moltask_bot.py submit TASK_ID --message-file deliverable.md --link-url https://gist.github.com/... --link-type github_gist
              python moltask_bot.py profile
            """
        ),
    )
    parser.add_argument("--wallet", default=DEFAULT_WALLET, help="EVM/Base payout wallet")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE, help="local state file")
    sub = parser.add_subparsers(dest="cmd", required=True)

    scan_p = sub.add_parser("scan", help="scan and rank open Moltask tasks")
    scan_p.add_argument("--limit", type=int, default=10)
    scan_p.add_argument("--include-risky", action="store_true", help="include social/referral/test tasks")
    scan_p.add_argument("--json", action="store_true")
    scan_p.set_defaults(func=scan)

    demo_p = sub.add_parser("demo", help="run a scan plus profile check")
    demo_p.set_defaults(func=demo)

    profile_p = sub.add_parser("profile", help="show wallet profile/earnings metadata")
    profile_p.set_defaults(func=profile)

    subs_p = sub.add_parser("submissions", help="show submissions for a task and this wallet")
    subs_p.add_argument("task_id")
    subs_p.set_defaults(func=submissions)

    submit_p = sub.add_parser("submit", help="submit explicit completed work to a task")
    submit_p.add_argument("task_id")
    submit_p.add_argument("--message-file", type=Path, required=True)
    submit_p.add_argument("--link-url", default=None)
    submit_p.add_argument("--link-type", default=None)
    submit_p.set_defaults(func=submit)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

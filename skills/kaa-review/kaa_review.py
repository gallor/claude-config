#!/usr/bin/env python3
"""Request kaa (`srv-chippy`) as a PR reviewer, poll for its review, gather findings.

Usage:
    kaa_review.py <owner> <repo> <pr> [--budget=SEC] [--resume] [--force]

A review counts as "the" review when it is a non-dismissed kaa review whose
`commit_id` is the PR's *current head SHA*. Success is judged by commit, not by
a review-id baseline, so it is immune to the race where a push triggers kaa's
`review-on-sync` and the review lands before this script starts (a baseline
taken afterwards would wait forever). The head is re-read on every poll, so a
push mid-wait moves the target to the new commit without respawning anything.

Fresh run: if a kaa review for the current head already exists, print it and
exit without requesting another (`--force` requests anyway and waits for a
review newer than the existing one). Otherwise request `srv-chippy` as a
reviewer (which (re)triggers a kaa review: a plain push does NOT, since
submitting a review drops kaa from the requested list), then poll until a
matching review appears or the per-invocation budget elapses.

- On success: prints the gathered findings for EVERY kaa review on the head
  (each review's verdict, body, and inline comments, with ids and totals) and
  clears the state file. Kaa posts a main review plus a body-less thread-reply
  review per head; printing only one dropped findings. After the first match it
  waits SETTLE_SEC so the follow-up review is included.
- On budget exhaustion: prints `KAA_PENDING …` so the caller re-invokes with
  `--resume` (which reuses the baseline and does NOT re-request).

`gh` inherits `GH_HOST` from the environment; source the repo's gh-env first for
GitHub Enterprise. Requesting the reviewer uses the REST `requested_reviewers`
endpoint (not `gh pr edit`, which is broken on our GHE).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

# kaa now submits its review as the GitHub App `kaa[bot]`; older PRs may still
# carry reviews under the `srv-chippy` service account, so match either on the
# read side. The reviewer *request* still routes through the service account:
# requesting `srv-chippy` (re)triggers a kaa review, which then posts as `kaa[bot]`.
KAA_LOGINS = frozenset({"srv-chippy", "kaa[bot]"})
KAA_REQUEST = "srv-chippy"
DEFAULT_BUDGET_SEC = 540  # keep under the 600s Bash-tool cap; caller resumes
POLL_INTERVAL_SEC = 45
SETTLE_SEC = 30  # kaa's thread-reply review lands ~10-20s after its main review


def _api(path: str, extra: list[str] | None = None):
    """Return parsed JSON from `gh api`, or None; (rc, stderr) via _api_raw for writes."""
    rc, out, _ = _api_raw(path, extra)
    if rc != 0 or not out.strip():
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _api_raw(path: str, extra: list[str] | None = None) -> tuple[int, str, str]:
    """Run `gh api <path> [extra...]`; return (returncode, stdout, stderr)."""
    r = subprocess.run(
        ["gh", "api", path, *(extra or [])],
        capture_output=True,
        text=True,
        check=False,
    )
    return r.returncode, r.stdout, r.stderr


def _api_all(path: str) -> list[dict]:
    """Return every item of a list endpoint, following pages (100 per page).

    `gh api` returns only the first 30 items by default, which silently drops
    reviews and inline comments on a busy PR; `gh` 2.45 has no `--slurp`, so page
    by hand until a short page.
    """
    items: list[dict] = []
    page = 1
    while True:
        batch = _api(f"{path}?per_page=100&page={page}")
        if not isinstance(batch, list):
            return items
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


def kaa_reviews(owner: str, repo: str, pr: str) -> list[dict]:
    """Return all reviews on the PR authored by the kaa bot."""
    revs = _api_all(f"repos/{owner}/{repo}/pulls/{pr}/reviews")
    return [x for x in revs if (x.get("user") or {}).get("login") in KAA_LOGINS]


def head_sha(owner: str, repo: str, pr: str) -> str | None:
    """Current head commit SHA of the PR (None if the lookup fails)."""
    data = _api(f"repos/{owner}/{repo}/pulls/{pr}")
    return ((data or {}).get("head") or {}).get("sha")


def reviews_for_head(
    owner: str, repo: str, pr: str, head: str | None, min_id: int = 0
) -> list[dict]:
    """Every non-dismissed kaa review on `head` with id > `min_id`, oldest first.

    Kaa often posts more than one review on a head: a main review (body plus the
    new inline comments) and a second, usually body-less review carrying only
    thread replies, seconds apart. Returning just the newest one dropped the main
    review's findings (tortilla-aggregator#29), so callers get all of them.
    """
    if not head:
        return []
    hits = [
        x
        for x in kaa_reviews(owner, repo, pr)
        if x.get("commit_id") == head and x.get("state") != "DISMISSED" and x["id"] > min_id
    ]
    return sorted(hits, key=lambda x: x["id"])


def request_reviewer(owner: str, repo: str, pr: str) -> None:
    """Request srv-chippy as a reviewer (REST). A 422 (already requested) is fine."""
    _api_raw(
        f"repos/{owner}/{repo}/pulls/{pr}/requested_reviewers",
        ["-X", "POST", "-f", f"reviewers[]={KAA_REQUEST}"],
    )


def progress_present(owner: str, repo: str, pr: str) -> bool:
    """Whether kaa has an open `kaa-progress` 'reviewing…' comment on the PR."""
    comments = _api(f"repos/{owner}/{repo}/issues/{pr}/comments") or []
    return any(
        (c.get("user") or {}).get("login") in KAA_LOGINS and "kaa-progress" in (c.get("body") or "")
        for c in comments
    )


def gather(owner: str, repo: str, pr: str, reviews: list[dict]) -> str:
    """Render EVERY given review: verdict, body, and each review's inline comments.

    The first line is `KAA_REVIEW <STATE>` for the newest review that has a body
    (the main review), falling back to the newest review. Each review is then
    printed in full under its own header with its id, so a body-less thread-reply
    review can never stand in for the main review.
    """
    comments = [
        c
        for c in _api_all(f"repos/{owner}/{repo}/pulls/{pr}/comments")
        if (c.get("user") or {}).get("login") in KAA_LOGINS
    ]
    with_body = [r for r in reviews if (r.get("body") or "").strip()]
    lead = (with_body or reviews)[-1]
    total = sum(
        1 for c in comments if c.get("pull_request_review_id") in {r["id"] for r in reviews}
    )
    ids = ", ".join(f"#{r['id']}" for r in reviews)
    out = [
        f"KAA_REVIEW {lead.get('state', '')}",
        f"PR {owner}/{repo}#{pr}",
        f"{len(reviews)} kaa review(s) on this head: {ids}; {total} inline comment(s) in total",
    ]
    for review in reviews:
        body = (review.get("body") or "").strip()
        out += [
            "",
            f"##### REVIEW #{review['id']} ({review.get('state', '')}, {review.get('submitted_at', '?')}) #####",
            "=== REVIEW BODY ===",
            body or "(no body: a thread-reply review; its comments are below)",
        ]
        mine = [c for c in comments if c.get("pull_request_review_id") == review["id"]]
        out.append(f"\n=== INLINE COMMENTS ({len(mine)}) ===")
        for c in mine:
            loc = c.get("line") or c.get("original_line") or "?"
            reply = " (reply)" if c.get("in_reply_to_id") else ""
            out.append(f"\n--- {c.get('path', '?')}:{loc}{reply} ---")
            out.append((c.get("body") or "").strip())
    return "\n".join(out)


def _state_path(owner: str, repo: str, pr: str) -> str:
    d = os.path.expanduser("~/.cache/kaa-review")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{owner}-{repo}-{pr}.json")


def main() -> None:
    """Request (unless resuming), then poll until a new kaa review or budget end."""
    flags = [a for a in sys.argv[1:] if a.startswith("--")]
    pos = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(pos) < 3:
        print("usage: kaa_review.py <owner> <repo> <pr> [--budget SEC] [--resume]")
        raise SystemExit(2)
    owner, repo, pr = pos[0], pos[1], pos[2]
    resume = "--resume" in flags
    force = "--force" in flags
    budget = DEFAULT_BUDGET_SEC
    for f in flags:
        if f.startswith("--budget="):
            budget = int(f.split("=", 1)[1])

    sp = _state_path(owner, repo, pr)
    state = None
    if resume and os.path.exists(sp):
        with open(sp, encoding="utf-8") as fh:
            state = json.load(fh)
    if state is None:
        head = head_sha(owner, repo, pr)
        existing = reviews_for_head(owner, repo, pr, head)
        if existing and not force:
            print(gather(owner, repo, pr, existing))
            return
        # With --force, only a review newer than the existing ones counts.
        state = {"head": head, "min_id": existing[-1]["id"] if existing else 0}
        request_reviewer(owner, repo, pr)
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)

    deadline = time.time() + budget
    while True:
        head = head_sha(owner, repo, pr)
        # A push since the request moved the target: any review of the new head counts.
        min_id = state["min_id"] if head == state["head"] else 0
        found = reviews_for_head(owner, repo, pr, head, min_id)
        if found:
            # Kaa posts its follow-up (thread-reply) review seconds after the main
            # one; let it land so one invocation returns the whole response.
            time.sleep(SETTLE_SEC)
            found = reviews_for_head(owner, repo, pr, head, min_id) or found
            print(gather(owner, repo, pr, found))
            try:
                os.remove(sp)
            except OSError:
                pass
            return
        if time.time() >= deadline:
            tail = " (kaa is reviewing…)" if progress_present(owner, repo, pr) else ""
            print(f"KAA_PENDING{tail} — no kaa review on the current head of {owner}/{repo}#{pr} yet")
            return
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()

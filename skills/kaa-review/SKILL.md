---
name: kaa-review
description: Request the kaa bot (srv-chippy) as a reviewer on a pull request, poll until its review lands, then gather and report the verdict + findings. Use whenever the user wants a kaa review kicked off and watched; triggers on "get kaa to review PR N", "request a kaa review", "poll for kaa's review", "run kaa on this PR". Also the right tool to re-trigger kaa after new commits (a push alone does not).
user-invocable: true
---

# Kaa Review

Request `srv-chippy` (the kaa review bot) on a PR, wait for the review, and report back the findings. Re-requesting is also how you get a *re-review* after pushing fixes: a plain push does not re-trigger kaa, because submitting a review drops it from the requested-reviewer list.

The work is a script (`kaa_review.py`, in this skill's directory): it looks for a kaa review on the PR's *current head commit*; if one exists it prints it and exits, otherwise it requests `srv-chippy` and polls (re-reading the head each time, so a push mid-wait is followed) until one appears, and prints EVERY kaa review on the head (each under its own `##### REVIEW #id` header with body and inline comments, plus a count line; it waits 30s after the first match so the follow-up thread-reply review lands). **Step 2b is still mandatory as a cross-check: confirm the script's review count against GitHub.** Polling is slow, mechanical, and token-light, so **run it on Haiku**: the calling session resolves the PR, delegates the polling, then verifies completeness itself (Step 2b) before relaying.

## Step 1: Resolve the PR (calling session)

From the args accept a bare number `97` (infer repo from the cwd git remote), `owner/repo#97`, or a full PR URL. Infer the repo from the remote (not `gh repo view`; `--hostname` errors on GHE):
```bash
git remote get-url origin   # git@git.drwholdings.com:Chippy/tortilla.git → Chippy / tortilla
```
If the cwd is not a git repo and no `owner/repo#N` was given, ask which repo the PR is in.

## Step 2: Delegate the request + poll + gather to Haiku (calling session)

Spawn a Haiku subagent (the **`Agent`** tool, `subagent_type: "general-purpose"`, **`model: "haiku"`**) with the brief below (filling in the resolved `<owner> <repo> <pr>`). The subagent does the GitHub writes/reads and the waiting; the calling session only relays its final output.

> **Brief for the subagent:**
> You are requesting a kaa review and watching for it. Do this:
> 1. `source ~/.claude/skills/lib/gh-env.sh 2>/dev/null || true`
> 2. Run (allow it to block; set the Bash timeout to 600000 ms):
>    `python3 ~/.claude/skills/kaa-review/kaa_review.py <owner> <repo> <pr>`
>    This requests `srv-chippy` and polls for ~9 minutes.
> 3. If its output begins with `KAA_PENDING`, kaa hasn't finished, so run it again with `--resume` appended (same 600000 ms timeout). This reuses the saved state and does **not** re-request. Repeat up to **4** times total (~36 min).
> 4. When the output begins with `KAA_REVIEW`, stop and return that full output verbatim as your final message. If still `KAA_PENDING` after 4 rounds, return that `KAA_PENDING` line so the caller knows kaa is still slow.
> Do not edit code or post anything; this only requests a review and reads the result.

## Step 2b: Fetch EVERY kaa response from GitHub (calling session; mandatory, every time a review lands)

**The script's output is a convenience, never the source of truth.** It now prints every review on the head, but verify that. Kaa routinely posts **more than one review on the same head commit**: a main review (a body plus the new inline comments) and a second, usually body-less review that carries only thread replies. The script can pick the wrong one (seen on tortilla-aggregator#29, round 3: it printed the empty reply review and the whole 4,170-character main review with its five new findings was missed, and the user had to point it out). So **whenever a kaa review lands, whether from this skill, a `KAA_REVIEW` result, a notification, or the user saying "kaa reported", fetch all of kaa's responses directly before saying anything about them.** Do not skip this because the script output looked complete, and do not report the script's output as the review.

Run these as separate simple commands (worktree-isolated sessions refuse compound shell lines). Kaa's GitHub login is `kaa[bot]` (the requested reviewer is `srv-chippy`); match both.

```bash
# 1. Every kaa review on the PR (id, state, commit, body length). A review with
#    body_len=0 is a thread-reply review, NOT the whole response.
gh api repos/{owner}/{repo}/pulls/{pr}/reviews --paginate \
  --jq '.[] | select(.user.login=="kaa[bot]" or .user.login=="srv-chippy") | "\(.id) \(.state) commit=\(.commit_id[0:7]) \(.submitted_at) body_len=\(.body|length)"'

# 2. For EACH review id on the current head (and any earlier one not yet reported):
gh api repos/{owner}/{repo}/pulls/{pr}/reviews/{review_id} --jq .body
gh api repos/{owner}/{repo}/pulls/{pr}/reviews/{review_id}/comments --jq '.[] | "--- \(.path):\(.line // .original_line)\n\(.body)\n"'

# 3. Conversation-level comments kaa may have posted outside any review:
gh api repos/{owner}/{repo}/issues/{pr}/comments --paginate \
  --jq '.[] | select(.user.login=="kaa[bot]" or .user.login=="srv-chippy") | "\(.id) \(.created_at)\n\(.body)\n"'
```

Rules:
- Read **every** review id on the current head, plus the body and inline comments of each. Never stop at the first or the last one.
- **Red flags that mean you fetched too little:** `(no body)`, a body that says "N of M threads addressed" but you saw fewer than N resolutions, an inline-comment count lower than what the user reports, or the check link (`gh pr checks`'s `kaa review` row) pointing at a review id you did not read.
- **State the counts** in your report ("2 reviews on `<sha>`: #1865835 with body + 5 inline comments, #1865837 thread reply only") so the user can verify nothing was dropped. Tally the severities (issues / suggestions / nits / questions) from the comments you actually read.
- If the user says kaa posted something you did not report, assume you dropped it: re-run the three fetches above before answering, and say what you missed.

## Step 3: Present (calling session)

Present only what Step 2b fetched, not just the script's output. Relay:
- `KAA_REVIEW <STATE>` → lead with the verdict (`🟢 APPROVE` / `🔴 REQUEST_CHANGES` / `🔵 COMMENT`), then the review body and the inline findings (grouped `file:line`), verbatim from the script. Summarize the headline in one line (e.g. "kaa requested changes: 1 critical, 2 issues"). An `APPROVE` is a code-review verdict, **not** merge-readiness; before describing the PR as mergeable or recommending a merge, run Step 4.
- `KAA_PENDING …` → **before assuming kaa is just slow, verify the PR has no merge conflicts.** kaa's bot cannot review an unmergeable PR — its `review-on-request` job checks out the PR's merge ref, which does not exist when the PR conflicts with its base, so **no Kaa run fires and the poll will time out forever**. Check:
  ```bash
  gh pr view {pr} --repo {owner}/{repo} --json mergeable,mergeStateStatus
  ```
  If `mergeable` is `CONFLICTING` (or `mergeStateStatus` is `DIRTY`), the timeout is due to **merge conflicts, not kaa being slow** — tell the user that, and that the fix is to resolve the conflicts (rebase or merge the base branch), push, then re-request kaa (remove + re-add `srv-chippy`, since a stale request already in the reviewer list does not re-fire the event). Do **not** keep re-requesting or re-polling a conflicting PR; it cannot produce a review. Only when the PR is cleanly mergeable is a timeout genuinely "kaa still reviewing / slow" — then tell the user it's still reviewing and offer to keep polling (re-invoke the skill, which resumes without re-requesting).

## Step 4: Merge-readiness check (calling session; required before any merge recommendation)

A kaa verdict is a **code-review** result, not a merge gate. A PR can be kaa-`APPROVE`d while its CI checks (unit tests, **integration tests**, lint, build) are **failing or still pending**: kaa reviews the diff, it does not run the suite (it says so itself: *"I didn't run the suite, because that is CI's job"*). So **never tell the user a PR is "ready to merge" from the review verdict alone.** Whenever you are about to describe a PR as mergeable (or the user asks whether it can merge), verify the checks and mergeability directly first:

```bash
source ~/.claude/skills/lib/gh-env.sh && export GH_HOST
gh pr checks {pr} --repo {owner}/{repo}        # per-check name + state (pass/fail/pending)
gh pr view {pr} --repo {owner}/{repo} --json mergeable,mergeStateStatus,statusCheckRollup
```

Report alongside the verdict, and gate the recommendation on it:
- **Name every check that is failing, errored, or still pending.** A failing check (e.g. a red integration-tests job) is not a nit; it blocks the merge.
- Call the PR **mergeable only** when the review is `APPROVE` **AND** every required check has passed **AND** `mergeStateStatus` is `CLEAN` (or the repo's green-equivalent).
- If any check is red or pending, say so explicitly and **do not recommend merging**: a green kaa review over a red CI run is *not* mergeable. Offer to investigate the failing check's logs, not to merge.

`gh pr checks` exits non-zero when checks are failing/pending, so treat a non-zero exit as "not mergeable", not an error to swallow. If `--json mergeStateStatus` is unavailable on the GHE version, fall back to `gh pr checks` plus the `statusCheckRollup` array for the state.

## Notes

- **Re-review after fixes:** invoking this skill again on the same PR re-requests `srv-chippy`, which re-triggers kaa on the latest commit. That is the intended way to get round 2+. Some repos also run `review-on-sync`, so a push can trigger kaa on its own; the script handles both, because success is "a non-dismissed kaa review exists for the current head SHA", not "a review newer than a baseline". If a review for the head already exists, the script returns it without re-requesting; pass `--force` to request a fresh review of an unchanged head.
- **State:** a per-PR `{head, min_id}` record is cached under `~/.cache/kaa-review/`; it's written when a request is made and removed once a matching review is found, so `--resume` can keep polling across invocations without re-requesting.
- **Completeness:** the script prints all reviews on the head (older versions printed one); the skill's contract is *all* of kaa's responses on the head. Step 2b is not optional and not skippable on "the output looked fine".
- **Scope:** this requests a review and reports it; it never posts comments, approves, or merges. An `APPROVE` reported here is a review verdict only; **merge-readiness is gated separately on CI checks (Step 4)**, which a kaa approval does not imply.

# vrc-responder-public

Public shell repository for the Discord bunshin bot's **recent-reply and posting components**. This repo holds **code only** — workflows and responder
scripts. It must never contain data: no snapshots, no message bodies,
no ledger, no logs. All data lives in the private repository
`KagirizukiR/vrc-news-discord`, which remains the canonical store
(ledger / outbox / snapshots).

## Why this repo exists

GitHub Actions minutes on the private repo are capped (2,000/month),
which cannot sustain a 5-minute fetch + decision cadence. Public
repos get unlimited standard-runner minutes, so the scheduled
computation moved here; the data did not.

## How it works

### Recent component

The workflow is triggered primarily by the VM-side hook acting as a
timer (timer model, approved 2026-12-07): every 3 minutes the hook
unconditionally pushes a request file under `fetch-requests/` in
this repo, and that push starts a run. The `*/5` schedule is kept
only as insurance in case the VM/hook is down (GitHub schedule
firing was thinned to roughly one run per hour in practice). The
old freshness fallback — fire only when the latest snapshot was
stale — is abolished; the timer never inspects snapshot age.

Each run:

1. Checks out this repo (code) and the private data repo side by side.
2. Copies `responder/scripts/*.py` into the private checkout (the
   scripts resolve `responder/config.json` relative to their own
   location, so they must run inside the private tree).
3. Runs `fetch_messages.py` with the bot token, then
   `recent_decision.py` (deterministic set operations — response
   triggers + truly-new recent candidates only; no LLM, no reply text
   is created here).
4. Prunes the private working tree to the newest 48 snapshots
   (older bodies remain in git history), then commits the new snapshot, the recent metadata log and
   `responder/recent/decision.json` back to the **private** repo.
   Snapshot bodies exist only in the runner's memory and in the
   private repo.

The VM-side hook watches `decision.json` in the private repo and
wakes an LLM only when it carries a new `decision=reply`.

### Posting component

Posting also moved here (2026-12-07). The VM hook pushes a request
under `post-requests/` when the private outbox is non-empty; a
`*/30` schedule is insurance. Each run checks out the private data
repo, copies the responder scripts in as runtime code, posts every
pending outbox file with the bot token, and commits the ledger /
posted / failed / outbox changes back to the private repo. The
private `responder-post.yml` is manual-only spare capacity and must
not be run in parallel with this workflow.

## Setup (owner steps)

1. Create this repository as **public** under `KagirizukiR`
   (name: `vrc-responder-public`) and push this scaffold.
2. Create a fine-grained personal access token:
   - Resource owner: `KagirizukiR`
   - Repository access: only `vrc-news-discord`
   - Permissions: Contents — Read and write
   - Set an expiry date.
3. In **this** repo's Settings → Secrets and variables → Actions, add:
   - `DISCORD_BOT_TOKEN` — the same bot token used by the private
     repo's workflows.
   - `PRIVATE_REPO_TOKEN` — the fine-grained PAT from step 2.
4. Run the workflow once manually (Actions → "Responder recent
   component (public shell)" → Run workflow) and confirm a
   "Responder recent decision" commit lands in the private repo.
5. Only after that confirmation, remove the `schedule:` trigger from
   the private repo's own `responder-recent.yml` (keep its push
   trigger as a spare receiver) and note the switch in the
   private repo's MODULES.md / update log. (Done 2026-12-06;
   superseded by the timer model on 2026-12-07, where the VM hook
   pushes fetch requests to THIS repo instead.)

## Security notes

- Secrets are never readable from a public repo; scheduled workflows
  run only from the default branch, and fork PRs receive no secrets.
- The PAT is scoped to one repository's contents with an expiry; if
  it ever leaks, the blast radius is write access to that one repo —
  revoke and re-issue.
- Never commit `responder/config.json`, snapshots, or any data file
  here. Config (channel IDs etc.) stays in the private repo.

### VRChat news collector

The news collector also runs here (2026-12-07) as a mechanical
pre-collection component. A VM hook pushes a request under
`news-collect-requests/` about 90 minutes before each 3-hourly news
slot; the workflow schedule at the same nominal times is insurance.
Each run fetches public APIs/RSS feeds and a small number of public
listing pages listed in `news/scripts/sources.json`, drops old or
obviously irrelevant metadata, deduplicates candidates, records
source health, and commits `news-collector/latest.json`,
`latest.md`, and `state.json` to the private repo. No candidate data
is committed to this public repo, and no editorial judgment or article
body storage happens in the collector.

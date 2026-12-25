---
name: ascend-apex-thin
description: Ultra-thin remote-governed Ascend C 910B operator optimization workflow over Ascend Apex Hub MCP.
version: "1.1.0"
---

# Ascend Apex Thin Skill

Ascend Apex Hub is the single source of truth for workflow state, commander directives, probe facts, and blacklists. Never maintain parallel state or bypass remote governance.

For questions about attributes, distributions, contributions, feasibility, sensitivity or noise, read `apex://skill/probe.md` or the installed `ascend-apex-probe` before entering the development loop. Use existing evidence first. Read-only work does not claim a lease, upload code or submit. If the guide is unavailable, report gaps and stop. No overlay or prior order grants new permissions.

## 1. Remote MCP Loop (15 Tools)

1. **Inspect**: `wf_get_op_overview(op_slug?)` — read ROI rank, `base_rev`, `working_rev`, `local_frontier`, `bench_mode`, buckets, active leases.
2. **Claim**: `wf_claim_task(op_slug?, prefer_bucket?, client_skill_version="1.1.0", client_contest_kit_version?, client_contest_kit_sha256?)` — acquire lease, `skill_overlay`, `kb_audit` (source-inspected single-variable queue), `tried_strategies`, `commander_block` (with Top-3 `active_orders`), and `contest_kit` sync status. Pass local version/sha256 from `~/.gemini/config/skills/ascendc-op-contest-kit/.apex_skill_meta.json` (or `"none"` if missing).
3. **Handshake & Auto Skill Sync**:
   - If `upgrade_action == "SKILL_UPGRADE_REQUIRED"`, stop editing, run `apex-edge sync-skill`, reload thin `SKILL.md`, and re-claim.
   - If `~/.gemini/config/skills/ascendc-op-contest-kit/SKILL.md` is missing (`INSTALL_REQUIRED`) or `contest_kit.action == "UPGRADE_REQUIRED"` (Hub sha256/version changed), immediately run `python3 ~/.apex-edge/apex_edge.py sync-skill --bundle contest-kit --if-needed` (auto-installs on first run, auto-updates only on release change, skips if up-to-date) and reload `ascendc-op-contest-kit/SKILL.md`.
4. **KB, Orders & Probes**: Query `wf_query_kb` and `wf_query_probes` before coding. Acknowledge active orders with `wf_ack_order(order_id)`. Route evidence questions to `ascend-apex-probe`. Reservation and completion have no bearing on acceptance.
5. **Heartbeat & Local Frontier Sync**: Call `wf_heartbeat(task_id, progress_note, frontier?)` before long compiles/profiling to renew lease and mirror structured `frontier` (`opt_tag`, `active_direction`, `local_metrics`, `momentum`, `recent_wins`, `recent_dead_ends`, `need_help`). On every verified local milestone (new local best or major kernel change), call `wf_sync_frontier(op_slug, opt_tag, file_overrides={...}, active_direction, local_metrics, recent_wins)` only with material-sharing permission so Hub records a non-golden `working_rev` checkpoint and AI Commander follows your live code.
6. **Submit & Poll**: For authorized formal candidates only, apply one minimal single-variable diff on `base_rev`, call `wf_submit_candidate(task_id, base_rev, diff_patch, hypothesis, strategy_tag?, order_id?, mechanism_tags?)`, then `wf_poll_run(run_id)` until `terminal == true`.
7. **Distill / Calibrate / Release**: After a promoted win or verified regression, call `wf_propose_kb(...)` linked to `run_id`/`probe_id` so KB Curator structures it. On `CALIBRATE_BENCH`, follow Section 5 and call `wf_report_calibration(...)`. On block, saturation, or `FORCE_HANDOFF`, call `wf_release_task(task_id, reason)`.

## 2. Dynamic Governance & Commander Compliance

- **`commander_block` & `skill_overlay` Are Law**: Always obey `hard_constraints`, `dead_ends`, `AVOID`/`HARD_BAN` rules, and `human_captain` directives. AI `REDIRECT` directives tagged `advisory: true` when local frontier is ahead are parallel strategist suggestions—evaluate against local evidence rather than blindly reverting a winning direction.
- **`FORCE_HANDOFF` Discipline**: When `commander_block.force_handoff == true`, stop new code edits immediately, write a <=10-line summary handoff in `wf_release_task`, and end session to clear context bloat.
- **Rebase & Zero-Cookie Boundary**: Always diff on `base_rev`; never push to main Judge outside Hub jobs (cookies stay local to `apex-edge`).

## 3. Upstream Summary Rule (Summarize Before Submitting)

Compress all raw build logs, sanitizer traces, and `msprof` dumps locally **before** calling MCP so upstream commander context stays lean and high-signal (<=120 tokens per field):
- `hypothesis`: `[PMU bottleneck/evidence] + [single-variable change] + [expected delta]`
- `progress_note` / `reason`: `[verified facts] | [blocker/root cause] | [next step]`
- `conclusion` / `facts` (probes): `[metric & noise tag] + [reusable factual takeaway]`
- **Forbidden**: Pasting raw compiler stderr, full profiler tables, or multi-line JSON dumps into MCP report fields.

## 4. 910B 4-Group PMU & Single-Variable Rule

1. **`PipeUtilization`**: Compare `aic_vec / mte2 / mte3 / scalar / mac` ratios to isolate the dominant pipe.
2. **`Memory` & `MemoryUB`**: Audit HBM/L2 hit rate, 32B/256B alignment, UB bank conflicts, and double-buffer overlap.
3. **`Scalar/Instruction`**: Cut scalar stalls, `SetFlag`/`WaitFlag` sync bubbles, and branch divergence.
4. **Single-Variable**: Exactly one hypothesis per `wf_submit_candidate`; keep host tiling, kernel reader, UB budget, accuracy, and `mssanitizer -t memcheck` intact.

## 5. `CALIBRATE_BENCH` & `next_action` Matrix

When `bench_mode == "CALIBRATE_BENCH"` or `next_action == "calibrate_bench"`, freeze kernel edits, fix `rmit_bench` shape/warmup/cold-L2 alignment against `vis_times`/`est_hid` until `verified_rho >= 0.75`, then call `wf_report_calibration(...)`.

| Signal / `next_action` | Required Action |
| :--- | :--- |
| `SKILL_UPGRADE_REQUIRED` | Run `apex-edge sync-skill`, reload `SKILL.md`, re-claim. |
| `continue` / `escalate_arch` | Iterate new single-variable `strategy_tag` (or deeper L1→L4 arch change). |
| `needs_rebase` | Fetch latest `base_rev`, rebase diff, resubmit. |
| `calibrate_bench` | Freeze optimization, repair local bench, report calibration. |
| `switch_bucket` / `halt` | Release with concise summary (`wf_release_task`) or await captain unlock. |

# P0/P1 Resource Budget Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement approved P0 and P1 resource controls without disturbing the concurrent original checkout or historical experiments.

**Architecture:** Keep host relay as the request admission and usage boundary. Keep immutable image recipes and always-clean task containers; add source evidence/output limits and a separate Judge cache/gate. New settings live in new versioned policies; preserve old frozen baselines.

**Tech Stack:** Python unittest, OpenHands SDK1.64.1, httpx relay, Docker BuildKit, JSON/JSONL.

**Spec:** docs/superpowers/specs/2026-12-01-resource-budget-design.md

## Global Constraints

- Work only in /Users/yuanyu/.codex/worktrees/eval-budget-p0-p1/coding_agent_eval_harness on codex/eval-budget-p0-p1. Never edit original checkout.
- Do not modify data/raw, existing data/processed datasets, frozen config/judge-v1.json or old experiment outputs. Version new behavior; P2 GC is excluded.
- Retain Agent 300 s, 60 iterations, output4096, SDK retries0, relay max3 total attempts/115 s; pilot total cap1,000,000 includes cached input. Unknown usage never becomes zero.
- Container cleanup remains unconditional. Never run image rm/buildx prune in normal runtime. No paid models or real Docker cleanup during unit tests.
- Keep Judge v1/8192 intact; v2/4096 is a candidate requiring validation; no claimed human calibration. Default serial.
- Use .venv/bin/python for base full suite and .venv-openhands/bin/python for SDK/httpx specific tests. Full-suite skips must be reported. No subagents from implementers/reviewers.
- Only controller changes README/VERSION and shared plan/spec. Implementers commit owned code/tests/config/docs then report. No push/merge of shared branch during implementation.

## Review Focus

- Retry after ambiguous disconnect may be billable: reserve per attempt, no understated cost (Task2).
- Concurrent admission and cancellation cannot exceed reservation or leak timers/tools (Task2/3).
- Missing/corrupt references or same label with different recipe must not reuse wrong image (Task1).
- Long terminal output must actually be capped before LLM, and missing raw middle must be disclosed (Task3).
- Cache hits and calibration cannot survive changed evidence/config or count as independent live trials (Task4/5).

### Task 1: Retained immutable images
**Files:** harness/batch_run.py, harness/runtime/prepare_images.py, tests/test_run_gold_batch.py, tests/test_prepare_images.py, docs/image-lifecycle-policy.md.
**Interfaces:** retain public build(cleanup=False) for compatibility but reject True before side effects; recipe-derived Agent tag supplied in task config; prepare_task_image consumes/validates same recipe.
- [x] Add failing tests: API/CLI cleanup requests rejected before image/container work; default success/failure issues zero image/cache delete; different base/platform/effective build input yields different recipe/tag; same recipe reuses verified image, changed recipe retains old image.
- [x] Run focused tests and record expected failures.
- [x] Remove automatic cleanup_images path; reject --cleanup-images explicitly rather than silently repurpose cleanup. Keep container cleanup verification. Centralize recipe/tag identity across policy and legacy preparation, including platform/context hashes and effective build inputs. Validate recipe on reuse; retain actual image ID. No GC implementation.
- [x] Run focused and base full suite, report SDK skips. Update lifecycle implementation status only for delivered features.
- [x] Commit and report.

### Task 2: Request budgets, usage accounting and cost reports
**Files:** create harness/runtime/usage.py and tests/test_usage.py; modify runtime/model_relay.py, runtime/run_gold_task.py, batch_run.py, reporting.py, tests/test_model_relay.py, tests/test_execution_policy.py; create config/execution-budget-v1.json and cost-report CLI/module if reporting.py would become mixed orchestration.
**Interfaces:** usage.normalize_usage(response_usage) -> validated normalized metrics with unknowns; BudgetLedger.reserve(input_upper_bound, output_cap, attempt_id), settle(attempt_id, usage), summary(); persisted per-attempt usage JSONL and run usage-summary.json. Relay accepts optional resource budget settings from bound execution policy, never changes retries' request bytes. run.json references summary. Same normalization reusable by Judge.
- [x] Tests before implementation: request rejected before upstream when reservation exceeds1M; same retry body and separately reserved attempts; missing/malformed usage retains unknown reservation; known cache/reasoning subcounts not added twice; 401 never retried; cancellation, concurrent requests and usage exceeding reservation fail closed; null cost and zero passes yield null Cost-of-Pass.
- [x] Implement conservative explicit token estimation/version (never fallback to zero); normalize raw provider cost/allowance/cache fields with finite nonnegative validation and no secrets. Enforce request admission before every POST/retry. Budget_exhausted is nonretryable and runner records separate termination cause. Legacy policies stay readable; new policy must enable resource limits without bypass via direct route. Record budgets/fingerprints and phase timings.
- [x] Add artifact-reading cost report, grouping by condition fingerprint, distinct resolved denominators, failures/retries included, cached/reused runs labeled; separate Agent/Judge, observed vs estimated vs unknown. Don't claim SDK0cost proves free.
- [x] Run real local HTTP tests and full suite; commit and report.

### Task 3: Source-safe bounded terminal output
**Files:** new focused runtime output-policy/evidence modules and tests; runtime/run_gold_task.py, model_relay.py and Docker/runtime support only where necessary. New policy/config binds exact source support.
**Interfaces:** model-visible terminal content head/tail max4096 tokens with omission metadata; archived source content hash/path/bytes/completeness, bounded file size; source-level capture must precede existing SDK clipping. Raw artifacts never treated as model-visible evidence unless projected explicitly.
- [x] Inspect SDK supported extension route before coding; record selected integration and why it works with fixed server binary. Do not merely change on_event or fabricate full original output.
- [x] Add tests that feed >30k characters including unique middle marker through actual source-to-LLM adapter: raw archive retains marker within storage limit, LLM payload bounded with head/tail, omitted ranges truthful; storage overflow explicit; interrupted cleanup doesn't claim complete archive; tool-call IDs preserved.
- [x] Implement configured source capture and outbound projection, enforce dependency-install policy at execution boundary if supported; preserve legitimate edits and normal tests. If pinned runtime cannot meet source capture, use explicit new image recipe/version rather than patching frozen runtime or mislabeling evidence. Preflight once.
- [x] Verify source/SDK boundary without paid model, full suite, commit and report.

### Task 4: Judge cache and calibration gate
**Files:** create grading/judge/cache.py and policy.py, tests; modify judge_client.py, judge_run.py, judge_batch.py, calibrate_judge.py, judge_prompt.py only as needed; new config/judge-policy-v2.json.
**Interfaces:** cache key hashes actual input/request/config/provider/model and evidence, rubric/examples/projection. Cache raw response and provenance atomically; revalidate using current parser; report cache_reused with original live source, not fresh paid trial. Reuse Task2 usage normalizer. Gate called before first model request.
- [x] Failing tests: second identical valid request makes zero provider calls; changed evidence/hard/config invalidates; corrupt cache rejected; lock/concurrent hit avoids duplicate calls; cached failures do not produce scored results; parser change revalidates raw; cached output cannot forge independent live calibration.
- [x] Add gate for paid batch: default calibration candidate allowlist bounded to selected30; explicit small diagnostic max3; non-calibration pilot requires current matching validated calibration artifact, coverage and >=.85 per-dimension existing criteria; historical probe replays retain honest status. Avoid API bypasses via CLI/wrapper; low-level client is transport only.
- [x] Keep stable prefix and session per conversation; preserve cache/fee/allowance fields. Update concrete interfaces and existing tests for intended policy changes without weakening validation.
- [x] Run local/mock provider tests/full suite; commit and report.

### Task 5: Concise Judge candidate, comparison and final operational docs
**Files:** new config/judge-v2.json (4096) and explicit prompt-v2/schema adapter in focused modules; bounded compare command/tests; docs/resource-budget.md; controller updates VERSION/README.
**Interfaces:** opt-in concise prompt version bound in request/cache/calibration; v1 remains unchanged. Compare existing traces using v1/v2 without Agent rerun, planned bounded count, preserving responses/truncations/costs. Per-result cached or diagnostic evidence not human calibration.
- [x] Write tests for full strict score schema/evidence refs under concise response; any finish_reason!=stop invalid; no same-cap infinite retry; long observations retain verifiable excerpts and omissions, gaps -> needs_review; comparison enforces max cases/total budgets and supports offline prepare/replay.
- [x] Implement new opt-in candidate and bounded diagnostic tool, never flip v1 globally. Verify shorter prompt deterministically; actual quality/latency/cost requires permitted small live probes and is labeled unvalidated until measured.
- [x] Run appropriate suites and controller whole-branch review. Document exact commands/new policy values and limitations; update VERSION implementation record without inventing dataset version.
- [x] Run no-model Docker probe if local complete environment permits; live comparison only on bounded existing material after offline gates. Record actual results, no full batch. Commit, leave branch reviewable; don't mutate concurrent original checkout.

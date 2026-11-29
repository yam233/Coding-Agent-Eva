# SWE-bench single-task implementation plan

User requested direct execution of the complete pipeline; continue the established inline workflow.

## Design

- Deterministically select `sympy__sympy-20590` and `django__django-11099` from the pinned Lite test mother dataset. Official installation example and public resolved records are selection evidence, not an official difficulty label.
- Store full rows for the evaluator and a separate allowlisted agent-input file in `data/processed/smoke-v1/`; record parent SHA, rules, generation date and content hashes in the manifest and `VERSION.md`.
- Run SymPy first using the official AMD64 instance image pinned by digest, extended with `/usr/local/bin/openhands-agent-server` from the pinned OpenHands 1.64.1 image (manifest inspection confirmed the published artifact is the binary target). Preserve the instance's Python/test environment. No mother dataset or answer files mounted in the agent container.
- Save SDK events as structured JSONL with explicit secret redaction, model-generated diff, official prediction JSONL, run metadata, and official logs/report. Respect an explicit iteration/token/time limit; do not edit the agent's patch after generation.
- Grade in a clean instance container with official `swebench==4.1.0` `run_evaluation`, using the local pinned rows. Run reference-patch validation only if needed to diagnose environment failures, never provide it to the agent.
- Explain actual event structure, linking actions to observations, and actual FAIL_TO_PASS/PASS_TO_PASS grading using inspectable evidence.

## Steps

- [x] Export and version the two-instance smoke set; verify exact row correspondence and input-field isolation.
- [x] Prepare independent grader environment, lock dependencies/source version, pull and pin images, build task agent image.
- [x] Implement and test event redaction, prediction generation and runner lifecycle; save pre-run Git state and verify base commit.
- [x] Execute one bounded task with Flash and persist its real patch/trajectory.
- [x] Run the official evaluator and inspect report/test logs (resolved or unresolved is a valid grading result; do not substitute the reference fix).
- [x] Review integration and write a source-backed walkthrough with concrete artifact links.

## Observed outcome

Final clean run `20261129T004338-ae6853d2`: finished, 933-byte patch touching 2 files, 94 native events, official resolved=true (F2P 1/1, P2P 21/21). All 15 local tests passed and task containers were removed. Initial runtime-directory pollution was fixed; an intermediate 30-iteration exhaustion remains recorded. Current smoke budget is 60 iterations / 1200 seconds. See docs/swebench-single-task.md for all attempts and evidence.

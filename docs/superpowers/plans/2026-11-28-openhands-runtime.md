# OpenHands Runtime Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement task-by-task in this session. User approved direct implementation.

**Goal:** Run pinned OpenHands in Docker with OpenCode Go and a repeatable smoke command.
**Architecture:** Python 3.12 SDK client in `.venv-openhands`, ephemeral DockerWorkspace agent server, local secret file, JSON configuration and verification output.
**Tech Stack:** OpenHands SDK/tools/workspace 1.64.1, Docker, uv, Python 3.12.
**Spec:** `docs/superpowers/specs/2026-11-28-openhands-runtime-design.md`

## Global Constraints

- SDK `1.64.1`; image pinned to `sha256:1f8b6ea3e45da7433d6de7bc7f1e9b885a4888837b02a63a13d9fddec89b1772`.
- OpenCode Go Base URL `https://opencode.ai/inference/go/openai/v1`; default model `openai/deepseek-v4.1-flash`, explicit Pro switch.
- Use ARM64 on this host, one container per smoke run; no dataset or Docker socket mounted into agent sandbox.
- Credentials excluded from Git and reports. No dataset changes or full evaluation.

## Review Focus

- Missing/blank secrets must fail before starting a paid agent task.
- Invalid model selections must not silently fall back.
- Provider requests must carry real client identification and a stable conversation session header.
- Failed agent task must not be reported as success; sandbox must be cleaned up.
- Preserve dataset checksums and existing Docker services.

## Task 1: Configuration and environment

Files: `config/openhands.json`, `requirements-openhands.in`, `requirements-openhands.lock.txt`, `.secrets/opencode_api_key`, `tests/test_openhands_config.py`, `harness/openhands_config.py`.

- [x] Test missing/blank secrets and unsupported models using unittest before implementation.
- [x] Implement configuration/secret loading; secret values must not appear in errors.
- [x] Install separate Python 3.12 environment, pin all resolved dependencies, pull pinned image.
- [x] Verify tests, package consistency and image architecture.

## Task 2: Docker and agent smoke entry point

Files: `harness/openhands_smoke.py`, `docs/openhands.md`, `README.md`, `config/openhands.runtime.json`.
Interface: `python -m harness.openhands_smoke --check docker|agent --model flash|pro` reads config from Task 1; JSON evidence in `outputs/openhands/`.

- [x] Implement Docker-only command/file IO validation and bounded agent task; require actual file output and finished state for success.
- [x] Add user-agent and stable x-opencode-session headers; use random sandbox session authentication.
- [x] Verify Docker smoke, container cleanup, and unit tests.
- [x] Run agent smoke after local key is supplied; explicitly record pending if not supplied.
- [x] Record image identity, SDK version, platform, setup date and verification results; document setup, key entry and switching models.
- [x] Request final independent code review and resolve material findings.

## Execution notes

- Reuse the current checkout as instructed by the desktop workflow; no initial commit exists, so preserve all prior untracked project files and do not create commits automatically.
- This is environment provisioning; configuration and documentation use direct validation. Tests target credential handling and runner failure behavior, not static file contents.

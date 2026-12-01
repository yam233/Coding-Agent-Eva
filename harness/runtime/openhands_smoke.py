"""Run a bounded OpenHands readiness check in an ephemeral Docker workspace."""

import argparse
import json
import logging
import os
import secrets
import sys
import uuid
from collections import Counter
from datetime import datetime
from importlib.metadata import version
from zoneinfo import ZoneInfo

from harness.runtime.openhands_config import (
    ROOT, load_config, read_api_key, select_model, verify_smoke_result,
)
from harness.runtime.openhands_runtime import ensure_container_removed


def main() -> int:
    config = load_config()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', choices=('docker', 'agent'), default='docker')
    parser.add_argument('--model', choices=tuple(config['models']), default=config['default_model'])
    args = parser.parse_args()
    # Fail before creating a container if the user has not configured the key.
    try:
        key = read_api_key(ROOT / config['api_key_file']) if args.check == 'agent' else None
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    # SDK/provider logs can contain request bodies; persist only our allowlisted report.
    os.environ['LITELLM_LOG'] = 'ERROR'
    logging.disable(logging.CRITICAL)
    from openhands.sdk import LLM, Agent, Conversation, Tool
    from openhands.tools.file_editor import FileEditorTool
    from openhands.tools.terminal import TerminalTool
    from openhands.workspace import DockerWorkspace

    session_id = uuid.uuid4()
    timestamp = datetime.now(ZoneInfo('Asia/Shanghai'))
    report = {
        'check': args.check,
        'status': 'failed',
        'started_at': timestamp.isoformat(),
        'session_id': str(session_id),
        'sdk_version': version('openhands-sdk'),
        'server_image': config['server_image'],
        'platform': config['platform'],
        'base_url': config['base_url'],
        'model': select_model(config, args.model) if key else None,
    }
    event_counts = Counter()

    def on_event(event):
        # Do not persist raw messages, LLM config, or exception bodies.
        event_counts[type(event).__name__] += 1

    old_session_key = os.environ.get('OH_SESSION_API_KEYS_0')
    os.environ['OH_SESSION_API_KEYS_0'] = secrets.token_urlsafe(32)
    container_id = None
    try:
        if report['sdk_version'] != config['sdk_version']:
            raise RuntimeError('Installed SDK version does not match the locked configuration.')
        print(f"Starting {args.check} check ({config['platform']})...", flush=True)
        with DockerWorkspace(
            server_image=config['server_image'],
            platform=config['platform'],
            working_dir='/workspace',
            volumes=[],
            forward_env=['OH_SESSION_API_KEYS_0'],
            detach_logs=False,
            health_check_timeout=180,
        ) as workspace:
            # The pinned SDK exposes its created container only as a private field.
            # Capture it before SDK cleanup clears it, then independently verify removal.
            container_id = workspace._container_id
            if not container_id:
                raise RuntimeError('SDK did not expose the created container ID.')
            report['container_id'] = container_id
            result = workspace.execute_command(
                "mkdir -p /workspace && printf 'docker-io-ok\\n' > /workspace/docker-check.txt "
                "&& test \"$(cat /workspace/docker-check.txt)\" = docker-io-ok "
                "&& rm /workspace/docker-check.txt && printf 'docker-io-ok\\n'"
            )
            if result.exit_code != 0 or result.stdout.strip() != 'docker-io-ok':
                raise RuntimeError('Docker workspace command/file IO check failed.')
            report['docker_file_io'] = 'passed'

            if args.check == 'agent':
                llm = LLM(
                    model=report['model'],
                    api_key=key,
                    base_url=config['base_url'],
                    max_output_tokens=config['max_output_tokens'],
                    timeout=config['request_timeout_seconds'],
                    num_retries=config['num_retries'],
                    extra_headers={
                        'User-Agent': 'coding-agent-eval-harness/0.1 OpenHands/1.64.1',
                        'x-opencode-session': str(session_id),
                    },
                )
                agent = Agent(
                    llm=llm,
                    tools=[Tool(name=TerminalTool.name), Tool(name=FileEditorTool.name)],
                )
                conversation = Conversation(
                    agent=agent,
                    workspace=workspace,
                    conversation_id=session_id,
                    max_iteration_per_run=config['max_iterations'],
                    callbacks=[on_event],
                    visualizer=None,
                )
                try:
                    conversation.send_message(
                        'This is a coding-agent installation smoke test. Use your terminal '
                        'or file editor tool to create /workspace/openhands-smoke.txt with '
                        'exactly one line: openhands-smoke-ok. Read the file with a tool '
                        'to verify its contents, then finish. Do not install anything '
                        'or access external services.'
                    )
                    conversation.run()
                    result = workspace.execute_command('cat /workspace/openhands-smoke.txt')
                    report['execution_status'] = verify_smoke_result(
                        conversation.state, result.exit_code, result.stdout,
                    )
                    report['agent_file_io'] = 'passed'
                finally:
                    conversation.close()
        # The context must exit successfully before reporting overall success.
        report['status'] = 'passed'
    except Exception as exc:
        # Exception messages from HTTP libraries may include credentials; omit them.
        report['error_type'] = type(exc).__name__
        status_code = getattr(exc, 'status_code', None)
        if isinstance(status_code, int):
            report['http_status'] = status_code
    finally:
        if container_id:
            try:
                ensure_container_removed(container_id)
                report['container_cleanup'] = 'passed'
            except Exception as exc:
                report['status'] = 'failed'
                report['container_cleanup'] = 'failed'
                report['cleanup_error_type'] = type(exc).__name__
        if old_session_key is None:
            os.environ.pop('OH_SESSION_API_KEYS_0', None)
        else:
            os.environ['OH_SESSION_API_KEYS_0'] = old_session_key

    report['event_counts'] = dict(event_counts)
    report['finished_at'] = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    output_dir = ROOT / 'outputs/openhands'
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / f'{timestamp:%Y%m%dT%H%M%S}-{args.check}-{session_id.hex[:8]}.json'
    report_path.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
    print(f'Report: {report_path}')
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())

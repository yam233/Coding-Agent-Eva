"""Run one pinned SWE-bench task and preserve native OpenHands events and diff."""

import argparse
from collections import Counter
from datetime import datetime
import hashlib
from importlib.metadata import version
import json
import logging
import os
from pathlib import Path
import secrets
import shlex
import signal
import subprocess
import uuid
from zoneinfo import ZoneInfo

from harness.runtime.openhands_config import ROOT, load_config, read_api_key, select_model
from harness.runtime.openhands_runtime import ensure_container_removed
from harness.common.swebench_artifacts import agent_input, prediction, redact


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', default='flash', choices=('flash', 'pro'))
    args = parser.parse_args()
    cfg = json.loads((ROOT / 'config/swebench-smoke.json').read_text())
    oh = load_config()
    key = read_api_key(ROOT / oh['api_key_file'])
    if version('openhands-sdk') != oh['sdk_version']:
        raise RuntimeError('SDK version differs from the pinned version')
    dataset = ROOT / cfg['derived_dataset']
    manifest = json.loads((dataset / 'manifest.json').read_text())
    for name, expected in manifest['files_sha256'].items():
        if hashlib.sha256((dataset / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f'Dataset integrity check failed: {name}')
    rows = [json.loads(line) for line in (dataset / 'agent-inputs.jsonl').read_text().splitlines()]
    row, = [agent_input(row) for row in rows if row['instance_id'] == cfg['instance_id']]
    image = json.loads(subprocess.check_output(
        ['docker', 'image', 'inspect', cfg['agent_image_tag']], text=True))[0]
    if image['Architecture'] != 'amd64':
        raise RuntimeError('Task image must be amd64')
    official = json.loads(subprocess.check_output(
        ['docker', 'image', 'inspect', cfg['official_image']], text=True))[0]
    base_layers = official['RootFS']['Layers']
    if image['RootFS']['Layers'][:len(base_layers)] != base_layers:
        raise RuntimeError('Agent image is not based on the pinned official task image')
    session = uuid.uuid4()
    run_id = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%dT%H%M%S') + '-' + session.hex[:8]
    output = ROOT / 'outputs/swebench' / run_id
    output.mkdir(parents=True)
    model = select_model(oh, args.model)
    session_key = secrets.token_urlsafe(32)
    secret_values = [key, session_key]
    report = {
        'run_id': run_id, 'started_at': now(), 'status': 'failed',
        'instance_id': row['instance_id'], 'base_commit': row['base_commit'],
        'dataset_manifest': manifest, 'sdk_version': version('openhands-sdk'),
        'model': model, 'base_url': oh['base_url'], 'config': cfg,
        'litellm_local_model_cost_map': True,
        'agent_image_id': image['Id'], 'agent_image_created': image['Created'],
        'official_base_image_id': official['Id'],
        'conversation_id': str(session), 'event_counts': {},
        'source_sha256': {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in [Path(__file__), ROOT / 'config/openhands.json',
                                    ROOT / 'docker/swebench-agent/Dockerfile',
                                    ROOT / 'requirements-openhands.lock.txt']},
    }
    prompt = (
        'Fix the following issue in the repository /testbed. Inspect the code, implement '
        'the fix and run relevant local tests. The existing test environment uses '
        '/opt/miniconda3/envs/testbed/bin/python. Do not commit your changes. '
        'Do not fetch external solutions or reference patches. Leave your final changes '
        'in the working tree.\n\n' + row['problem_statement']
    )
    (output / 'issue.md').write_text(prompt)
    counts = Counter()
    events = (output / 'events.jsonl').open('w')

    def on_event(event):
        counts[type(event).__name__] += 1
        payload = redact(event.model_dump(mode='json'), secret_values)
        if payload['kind'] == 'ConversationStateUpdateEvent' and payload.get('key') == 'execution_status':
            report['execution_status'] = payload['value']
        if payload['kind'] == 'ConversationErrorEvent':
            report['termination_reason'] = payload['code']
            report.setdefault('conversation_errors', []).append(payload)
        events.write(json.dumps(payload, ensure_ascii=False) + '\n')
        events.flush()

    def timeout_handler(signum, frame):
        raise TimeoutError('Agent wall-clock budget exhausted')

    os.environ['LITELLM_LOG'] = 'ERROR'
    os.environ['LITELLM_LOCAL_MODEL_COST_MAP'] = 'True'
    logging.disable(logging.CRITICAL)
    from openhands.sdk import LLM, Agent, Conversation, Tool
    from openhands.tools.file_editor import FileEditorTool
    from openhands.tools.terminal import TerminalTool
    from openhands.workspace import DockerWorkspace

    old_key = os.environ.get('OH_SESSION_API_KEYS_0')
    os.environ['OH_SESSION_API_KEYS_0'] = session_key
    container_id = None
    try:
        with DockerWorkspace(
            server_image=image['Id'], platform=cfg['platform'], working_dir='/testbed',
            volumes=[], forward_env=['OH_SESSION_API_KEYS_0', 'LITELLM_LOCAL_MODEL_COST_MAP'], detach_logs=False,
            health_check_timeout=300,
        ) as workspace:
            container_id = workspace._container_id
            report['container_id'] = container_id
            server_info = workspace.get_server_info()
            report['server_info'] = {key: server_info.get(key) for key in (
                'version', 'sdk_version', 'tools_version', 'workspace_version',
                'build_git_sha', 'build_git_ref', 'python_version',
            )}
            for package in ('version', 'sdk_version', 'tools_version', 'workspace_version'):
                if server_info.get(package) != oh['sdk_version']:
                    raise RuntimeError(f'Container version mismatch: {package}')
            base = shlex.quote(row['base_commit'])
            setup = workspace.execute_command(
                'set -eu; echo ' + shlex.quote(cfg['agent_binary_sha256'] + '  /usr/local/bin/openhands-agent-server')
                + ' | sha256sum -c -; git config --global --add safe.directory /testbed; cd /testbed; '
                f'git checkout --detach {base}; git reset --hard {base}; git clean -ffd; '
                "git for-each-ref --format='delete %(refname)' | git update-ref --stdin; "
                'for remote in $(git remote); do git remote remove "$remote"; done; '
                'git reflog expire --expire=now --all; git gc --prune=now; '
                f'test "$(git rev-parse HEAD)" = {base}; '
                'test -z "$(git status --porcelain)"; '
                'test -z "$(git rev-list --all --not HEAD)"; '
                'git rev-parse HEAD; /opt/miniconda3/envs/testbed/bin/python --version', timeout=180,
            )
            (output / 'preflight.json').write_text(json.dumps(redact({
                'exit_code': setup.exit_code, 'stdout': setup.stdout, 'stderr': setup.stderr,
            }, secret_values), indent=2) + '\n')
            if setup.exit_code != 0:
                raise RuntimeError('Repository preflight failed; see preflight.json')
            agent = Agent(llm=LLM(
                model=model, api_key=key, base_url=oh['base_url'],
                max_output_tokens=cfg['max_output_tokens'], timeout=cfg['request_timeout_seconds'],
                num_retries=0, extra_headers={
                    'User-Agent': 'coding-agent-eval-harness/0.1 OpenHands/1.64.1',
                    'x-opencode-session': str(session),
                },
            ), tools=[Tool(name=TerminalTool.name), Tool(name=FileEditorTool.name)])
            conversation = Conversation(
                agent=agent, workspace=workspace, conversation_id=session,
                max_iteration_per_run=cfg['max_iterations'], callbacks=[on_event], visualizer=None,
            )
            try:
                clean = workspace.execute_command('cd /testbed && git status --porcelain', timeout=30)
                if clean.exit_code != 0 or clean.stdout.strip():
                    raise RuntimeError('Conversation initialization polluted the repository')
                previous_handler = signal.signal(signal.SIGALRM, timeout_handler)
                signal.alarm(cfg['agent_timeout_seconds'])
                try:
                    conversation.send_message(prompt)
                    conversation.run()
                    report['execution_status'] = conversation.state.execution_status.value
                    report['termination_reason'] = 'completed'
                except Exception as exc:
                    report.setdefault('termination_reason', type(exc).__name__)
                    report['agent_error'] = redact({'type': type(exc).__name__, 'message': str(exc)}, secret_values)
                    # A client timeout does not stop the remote agent. Withhold
                    # predictions and exit into container cleanup, rather than
                    # exporting a working tree that may still be changing.
                    raise RuntimeError('Agent run interrupted; submission withheld') from exc
                finally:
                    signal.alarm(0)
                    signal.signal(signal.SIGALRM, previous_handler)
                diff = workspace.execute_command(
                    f'cd /testbed && git add -N . && git diff --binary {base}', timeout=60)
                if diff.exit_code != 0:
                    raise RuntimeError('Could not export the agent patch')
                patch = redact(diff.stdout, secret_values)
                # Never silently change a credential-bearing patch into a different submission.
                if patch != diff.stdout:
                    raise RuntimeError('Credential detected in patch; submission withheld')
                (output / 'patch.diff').write_text(patch)
                (output / 'predictions.jsonl').write_text(json.dumps(prediction(
                    row['instance_id'], 'openhands-1.64.1-' + args.model, patch)) + '\n')
                report['patch_sha256'] = hashlib.sha256(patch.encode()).hexdigest()
                report['patch_bytes'] = len(patch.encode())
                report['status'] = 'patch_exported'
            finally:
                conversation.close()
    except Exception as exc:
        report['status'] = 'failed'
        report['error'] = redact({'type': type(exc).__name__, 'message': str(exc)}, secret_values)
    finally:
        if container_id:
            try:
                ensure_container_removed(container_id)
                report['container_cleanup'] = 'passed'
            except Exception as exc:
                report['status'] = 'failed'
                report['container_cleanup'] = type(exc).__name__
        if old_key is None:
            os.environ.pop('OH_SESSION_API_KEYS_0', None)
        else:
            os.environ['OH_SESSION_API_KEYS_0'] = old_key
        events.close()
        report['event_counts'] = dict(counts)
        report['finished_at'] = now()
        (output / 'run.json').write_text(json.dumps(redact(report, secret_values), indent=2) + '\n')
    print(json.dumps({'output': str(output), 'status': report['status'], 'event_counts': dict(counts)}))
    return 0 if report['status'] == 'patch_exported' else 1


if __name__ == '__main__':
    raise SystemExit(main())

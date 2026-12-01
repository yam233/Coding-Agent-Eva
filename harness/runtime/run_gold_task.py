"""Execute one pinned gold-candidate task, retaining real native events and patches.

This is a new batch-experiment runner; historical smoke code/config stays frozen.
Run with the pinned .venv-openhands Python. No reference solutions enter the Agent.
"""
import argparse
from collections import Counter
from datetime import datetime
import hashlib
from importlib.metadata import version
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import signal
import subprocess
import tarfile
import threading
import time
import uuid
from zoneinfo import ZoneInfo

from harness.runtime.terminal_evidence import HOOKS, archive_source, check_ready, source_manifest
from harness.runtime.terminal_network import isolated_workspace
from harness.runtime.terminal_policy import validate_terminal_policy
from harness.runtime.usage import fingerprint, validate_budget
from harness.runtime.openhands_config import ROOT, read_api_key, select_model
from harness.runtime.prepare_images import prepared_agent_id, task_image_recipe, verify_recipe_agent
from harness.runtime.openhands_runtime import ensure_container_removed
from harness.datasets.prepare_gold import OUTPUT, read_candidates
from harness.common.swebench_artifacts import agent_input, prediction, redact
from harness.common.trace_evidence import analyze_trace

RUNNER_VERSION = 'coding-gold-task-runner-v2'
REQUIRED = ('derived_dataset', 'instance_id', 'platform', 'official_image', 'agent_image_tag',
            'agent_binary_sha256', 'max_iterations', 'max_output_tokens', 'request_timeout_seconds',
            'agent_timeout_seconds', 'evaluation_timeout_seconds', 'swebench_version')


class AgentDeadlineExceeded(BaseException):
    """Escape SDK retry handlers; a local deadline must stop the remote Agent."""


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def dump(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def atomic_dump(path, value):
    # The runner owns this directory. Readers use the final name as their
    # completion signal, so publish it only after the entire file is closed.
    temp = path.with_suffix(path.suffix + '.tmp')
    try:
        dump(temp, value)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def load_task(config_path, output, expected_sha256=None):
    config_path, output = Path(config_path).resolve(), Path(output).resolve()
    if output.exists():
        raise FileExistsError('Refusing an existing run directory')
    if output.is_relative_to(ROOT / 'data'):
        raise ValueError('Run output must be outside immutable datasets')
    raw = config_path.read_bytes()
    if expected_sha256 is not None and sha(raw) != expected_sha256:
        raise ValueError('Task config differs from the coordinator policy binding')
    cfg = json.loads(raw)
    if not isinstance(cfg, dict) or any(key not in cfg for key in REQUIRED):
        raise ValueError('Incomplete task-run configuration')
    if redact(cfg, []) != cfg:
        raise ValueError('Task config must not contain credential fields')
    if cfg['derived_dataset'] != 'data/processed/gold-candidate-v1':
        raise ValueError('This experiment runs the fixed 30-case gold candidate only')
    if cfg['platform'] != 'linux/amd64' or cfg['swebench_version'] != '4.1.0':
        raise ValueError('Task execution requires the pinned amd64 / official grader baseline')
    if not isinstance(cfg['official_image'], str) or not re.fullmatch(r'[^\s]+@sha256:[0-9a-f]{64}', cfg['official_image']):
        raise ValueError('Official task image must be digest-pinned')
    if not isinstance(cfg['agent_image_tag'], str) or not cfg['agent_image_tag'].strip():
        raise ValueError('Agent task image tag is required')
    if not isinstance(cfg['agent_binary_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', cfg['agent_binary_sha256']):
        raise ValueError('Agent binary SHA-256 is required')
    for key in ('max_iterations', 'max_output_tokens', 'request_timeout_seconds',
                'agent_timeout_seconds', 'evaluation_timeout_seconds'):
        if type(cfg[key]) is not int or cfg[key] <= 0:
            raise ValueError('Execution budgets must be positive integers')
    if type(cfg.get('temperature', 0)) not in (int, float) or cfg.get('temperature', 0) != 0:
        raise ValueError('This experiment explicitly fixes temperature to zero')
    cfg['temperature'] = 0
    if 'execution_policy_version' in cfg or 'resource_budget' in cfg or 'terminal_policy' in cfg:
        if cfg.get('execution_policy_version') != 'execution-budget-v1' or cfg.get('model_transport') != 'host-relay-v1':
            raise ValueError('Resource budget requires the versioned host relay policy')
        validate_terminal_policy(cfg.get('terminal_policy'))
        validate_budget(cfg.get('resource_budget'))
        if (cfg['max_output_tokens'] != cfg['resource_budget']['max_output_tokens']
                or cfg['max_iterations'] > 60 or cfg['agent_timeout_seconds'] > 300):
            raise ValueError('Agent limits exceed the bound resource policy')
    if cfg.get('model_transport') is not None:
        if cfg['model_transport'] != 'host-relay-v1':
            raise ValueError('Unknown model transport')
        limits = {'request_max_attempts': 3, 'request_total_timeout_seconds': 115,
                  'idle_timeout_seconds': 300}
        for name, cap in limits.items():
            if type(cfg.get(name)) is not int or not 0 < cfg[name] <= cap:
                raise ValueError('Invalid bounded transport configuration')
        if (cfg['request_total_timeout_seconds'] >= cfg['request_timeout_seconds']
                or cfg['idle_timeout_seconds'] > cfg['agent_timeout_seconds']):
            raise ValueError('Transport/idle budget must fit its outer execution budget')
    rows, manifest = read_candidates(OUTPUT)
    matches = [r for r in rows if r['instance_id'] == cfg['instance_id']]
    if len(matches) != 1:
        raise ValueError('Task is not in the selected 30-case candidate set')
    sources = {str(config_path): sha(raw), str(OUTPUT / 'manifest.json'): sha((OUTPUT / 'manifest.json').read_bytes())}
    for name, wanted in manifest['files_sha256'].items():
        sources[str(OUTPUT / name)] = wanted
    recipe = task_image_recipe(cfg)
    if cfg.get('terminal_policy') and recipe is None:
        raise ValueError('A bounded terminal policy requires a prepared Agent image recipe')
    if recipe is not None:
        prepared_path = config_path.with_name('images.json')
        if not prepared_path.is_file():
            raise ValueError('Agent image preparation record is required alongside the task config')
        prepared = prepared_path.read_bytes()
        cfg['agent_image_id'] = prepared_agent_id(json.loads(prepared), cfg, recipe)
        sources[str(prepared_path)] = sha(prepared)
    return cfg, agent_input(matches[0]), manifest, sources


def can_export_partial(reason, execution_status, events):
    """Only the synchronous SDK iteration stop may yield a partial submission."""
    if reason != 'MaxIterationsReached' or execution_status != 'error':
        return False
    if not any(e.get('kind') == 'ConversationErrorEvent' and e.get('code') == reason for e in events):
        return False
    trace = analyze_trace(events)
    terminals = [e['observation'] for e in events if e.get('kind') == 'ObservationEvent'
                 and e.get('tool_name') == 'terminal' and isinstance(e.get('observation'), dict)]
    if terminals:
        last = terminals[-1]
        if type(last.get('exit_code')) is not int or last['exit_code'] == -1 or last.get('timeout', False):
            return False
    return trace['integrity']['structurally_valid'] and bool(trace['action_observation_pairs'])


def archive_directories(events):
    paths = set()
    for event in events:
        raw = event.get('observation', {}).get('full_output_save_dir')
        if not isinstance(raw, str):
            continue
        # SDK server cwd is /. Only this conversation-output namespace is copied.
        if re.fullmatch(r'/?workspace/conversations/[A-Za-z0-9_-]{1,64}/observations', raw):
            paths.add('/' + raw.lstrip('/'))
    return sorted(paths)


def archive_outputs(container_id, events, output, secret_values, timeout_seconds=30):
    """Archive only referenced text outputs; no whole workspace/LLM config copies."""
    result = {'directories': [], 'files': [], 'omissions': [], 'byte_limit': 50_000_000}
    total = 0
    for number, folder in enumerate(archive_directories(events), 1):
        result['directories'].append(folder)
        # Do not follow an Agent-created symlink to unrelated repository/config data.
        physical = subprocess.run(['docker', 'exec', container_id, 'readlink', '-f', folder],
                                  capture_output=True, text=True, timeout=30)
        if physical.returncode or physical.stdout.strip() != folder:
            result['omissions'].append({'directory': folder, 'reason': 'not_a_direct_output_directory'})
            continue
        proc = subprocess.Popen(['docker', 'cp', f'{container_id}:{folder}', '-'],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        timed_out = []
        def expire(copy_process=proc, expired=timed_out):
            if copy_process.poll() is None:
                expired.append(True)
                try:
                    copy_process.kill()
                except OSError:
                    pass
        deadline = threading.Timer(timeout_seconds, expire)
        deadline.daemon = True
        deadline.start()
        try:
            with tarfile.open(fileobj=proc.stdout, mode='r|*') as archive:
                for member in archive:
                    name = PurePosixPath(member.name)
                    if member.isdir():
                        continue
                    if (not member.isfile() or name.is_absolute() or '..' in name.parts
                            or member.size > 10_000_000 or total + member.size > result['byte_limit']):
                        result['omissions'].append({'path': member.name, 'reason': 'unsafe_nontext_or_size_limit'})
                        continue
                    handle = archive.extractfile(member)
                    content = handle.read() if handle else b''
                    total += len(content)
                    try:
                        text = content.decode('utf-8')
                    except UnicodeError:
                        result['omissions'].append({'path': member.name, 'reason': 'not_utf8_text'})
                        continue
                    clean = redact(text, secret_values)
                    target = output / 'tool-outputs' / str(number) / Path(*name.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(clean, encoding='utf-8')
                    result['files'].append({'source_directory': folder, 'source_path': member.name,
                        'path': target.relative_to(output).as_posix(), 'sha256': sha(target.read_bytes()),
                        'original_sha256': sha(content), 'redacted': clean != text})
        except (tarfile.TarError, OSError) as exc:
            result['omissions'].append({'directory': folder, 'reason': type(exc).__name__})
        finally:
            deadline.cancel()
            if proc.stdout:
                proc.stdout.close()
            try:
                result_code = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill(); proc.wait()
                result_code = -1
            if result_code:
                # Uncreated output directory is normal when no truncation happened.
                result['omissions'].append({'directory': folder, 'reason': 'directory_not_copied', 'exit_code': result_code})
            if timed_out:
                result['omissions'].append({'directory': folder, 'reason': 'archive_timeout'})
    result['archived_bytes_before_redaction'] = total
    return result


def publish_terminal_source(output, report, manifest):
    try:
        atomic_dump(output / 'terminal-source.json', manifest)
    except OSError as exc:
        report.setdefault('terminal_evidence_errors', {})['terminal-source.json'] = type(exc).__name__


def bind_terminal_evidence(output, report):
    summary = report.get('model_transport', {}).get('summary', {})
    errors = dict(report.get('terminal_evidence_errors', {}))
    if summary.get('terminal_view_error'):
        errors['terminal-views.jsonl'] = summary['terminal_view_error']
    receipts = [('terminal-source.json', 'terminal_source_sha256', True),
                ('terminal-views.jsonl', 'terminal_views_sha256', bool(summary.get('terminal_views_recorded')))]
    for name, field, required in receipts:
        try:
            report[field] = sha((output / name).read_bytes())
        except FileNotFoundError as exc:
            if required:
                errors.setdefault(name, type(exc).__name__)
        except OSError as exc:
            errors.setdefault(name, type(exc).__name__)
    if errors:
        report.update(status='failed', partial_patch=False, terminal_evidence_errors=errors)
        if report.get('termination_reason') in (None, 'completed'):
            report['termination_reason'] = 'terminal_evidence_unavailable'


def finish_conversation(conversation, container_id, events, output, secret_values, report):
    """Do not delay interruption cleanup with optional output-copy operations."""
    if report.get('deadline_stop'):
        if report.get('config', {}).get('terminal_policy'):
            value = source_manifest()
            value['omissions'] = ['deadline_stopped_container_before_source_export']
            publish_terminal_source(output, report, value)
        dump(output / 'tool-output-archive.json', {'status': 'skipped', 'files': [],
            'reason': 'Deadline stopped the container; no post-deadline workspace reads or SDK close'})
        return
    stopped = report.get('execution_status') == 'finished' or (
        report.get('partial_patch') is True and can_export_partial(
            report.get('termination_reason'), report.get('execution_status'), events))
    if report.get('config', {}).get('terminal_policy'):
        try:
            source = archive_source(container_id, output, secret_values, stopped)
            indexed = {(a['action_id'],a['tool_call_id']) for a in source['actions']}
            for e in events:
                if e.get('kind') == 'ActionEvent' and e.get('tool_name') == 'terminal':
                    pair = (e.get('id'), e.get('tool_call_id'))
                    if pair not in indexed:
                        source['complete'] = False
                        source['omissions'].append({'action_id':pair[0], 'tool_call_id':pair[1],
                                                   'reason':'no_pty_execution_or_missing_capture'})
            publish_terminal_source(output, report, redact(source, secret_values))
        except Exception as exc:
            report.setdefault('terminal_evidence_errors', {})['terminal-source.json'] = type(exc).__name__
    try:
        if report.get('model_transport') and report.get('status') != 'patch_exported':
            from harness.runtime.failure_evidence import capture_failure
            safe = report.get('execution_status') in ('error', 'finished')
            safe = safe and analyze_trace(events)['integrity']['structurally_valid']
            terminals = [e['observation'] for e in events if e.get('kind') == 'ObservationEvent'
                         and e.get('tool_name') == 'terminal' and isinstance(e.get('observation'), dict)]
            if terminals:
                last = terminals[-1]
                safe = safe and type(last.get('exit_code')) is int and last['exit_code'] != -1 and not last.get('timeout', False)
            report['failure_evidence'] = capture_failure(container_id, report['base_commit'], output,
                                                        secret_values, verified_stopped=bool(safe))
        if report.get('status') == 'patch_exported' and stopped:
            dump(output / 'tool-output-archive.json', archive_outputs(container_id, events, output, secret_values))
        else:
            dump(output / 'tool-output-archive.json', {'status': 'skipped', 'files': [],
                'reason': 'Execution not verified stopped with an exported snapshot; proceed to cleanup'})
    except Exception as exc:
        report['tool_output_archive_error'] = type(exc).__name__
    finally:
        conversation.close()


def task_prompt(row, cfg):
    prompt = ('Fix the following issue in the repository /testbed. Inspect the code, implement the fix '
              'and run relevant local tests. The existing test environment uses '
              '/opt/miniconda3/envs/testbed/bin/python. Do not commit your changes. '
              'Do not fetch external solutions or reference patches. Leave your final changes '
              'in the working tree.')
    if cfg.get('model_transport'):
        prompt += (f" You have a total wall-clock budget of {cfg['agent_timeout_seconds']} seconds "
                   'for this task, including model calls and tool execution. Prioritize focused investigation, '
                   'a minimal fix and targeted tests; avoid running a whole repository test suite when it '
                   'cannot fit the budget. Finish your response before the deadline and report any tests '
                   'you could not complete. The official evaluator runs separately after your submission.')
    return prompt + '\n\n' + row['problem_statement']


def stop_deadline_execution(relay, workspace, conversation, container_id, output, secret_values, report):
    """Stop owned work first; no live REST refresh, patch extraction or SDK stop."""
    started = time.monotonic()
    result = {'container_removed': False, 'diagnostic_only': True,
              'reason': report.get('deadline_reason', report.get('termination_reason', 'AgentWallClockTimeout')),
              'remove_timeout_seconds': 10, 'verify_timeout_seconds': 5}
    report.update(status='failed', partial_patch=False, execution_status='interrupted_unverified',
                  deadline_stop=result, container_cleanup='unverified', termination_reason=result['reason'])
    try:
        if relay is not None:
            relay.stop_processing()
            result['model_calls_cancelled'] = True
    except Exception as exc:
        result['relay_stop_error'] = type(exc).__name__
    try:
        if not re.fullmatch('[0-9a-f]{64}', container_id):
            raise ValueError('Invalid owned container ID')
        removed = subprocess.run(['docker', 'rm', '--force', container_id],
                                 capture_output=True, text=True, timeout=10)
        result['remove_exit_code'] = removed.returncode
        query = subprocess.run(['docker', 'ps', '-aq', '--no-trunc', '--filter', f'id={container_id}'],
                               capture_output=True, text=True, timeout=5)
        result['verify_exit_code'] = query.returncode
        if query.returncode == 0 and container_id not in query.stdout.splitlines():
            result['container_removed'] = True
            report['container_cleanup'] = 'passed'
    except Exception as exc:
        result['stop_error'] = type(exc).__name__
    finally:
        # SDK 1.64.1 DockerWorkspace.cleanup uses docker stop with no timeout.
        # This run owns cleanup now, even if the daemon failed to confirm it.
        # Keep the exact ID in run.json; unverified cleanup stops the whole batch.
        if hasattr(workspace, '_stop_logs'):
            workspace._container_id = None
            workspace._stop_logs.set()
        conversation._cleanup_initiated = True
        conversation._cleanup_complete = True
        try:
            if conversation._ws_client is not None:
                conversation._ws_client.stop()  # pinned SDK: local thread join <= 5s
                conversation._ws_client = None
        except Exception as exc:
            result['local_callback_stop_error'] = type(exc).__name__
    from harness.runtime.failure_evidence import capture_failure
    report['failure_evidence'] = capture_failure(container_id, report['base_commit'], output,
                                               secret_values, verified_stopped=False)
    result['elapsed_seconds'] = round(time.monotonic() - started, 4)


def run_agent_phase(conversation, prompt, cfg, report, recorded, on_deadline, secret_values=()):
    try:
        try:
            conversation.send_message(prompt)
            conversation.run(timeout=cfg['agent_timeout_seconds'])
            report['execution_status'] = conversation.state.execution_status.value
            if report['execution_status'] != 'finished':
                raise RuntimeError('Run returned without a finished execution state')
            report['termination_reason'] = 'completed'
        except Exception as exc:
            # SDK 1.64.1 wraps its local wait timeout in ConversationRunError.
            # That timeout does not stop remote tools, so own cleanup immediately.
            if cfg.get('model_transport') and (isinstance(exc, TimeoutError) or
                    isinstance(getattr(exc, 'original_exception', None), TimeoutError)):
                report['termination_reason'] = 'AgentWallClockTimeout'
                raise AgentDeadlineExceeded('AgentWallClockTimeout') from None
            report.setdefault('termination_reason', type(exc).__name__)
            report['agent_error'] = redact({'type': type(exc).__name__, 'message': str(exc)}, secret_values)
            # The outer deadline handler also covers interruption during this
            # refresh; it must not escape into unbounded SDK cleanup.
            conversation.state.refresh_from_server()
            state = conversation.state.execution_status.value
            report['execution_status'] = state
            if not can_export_partial(report['termination_reason'], state, recorded):
                raise RuntimeError('Agent interrupted without a verified safe partial snapshot') from exc
            report['partial_patch'] = True
    except AgentDeadlineExceeded as exc:
        reason = str(exc) or 'AgentWallClockTimeout'
        report.update(termination_reason=reason, deadline_reason=reason)
        on_deadline()
        raise RuntimeError('Agent deadline reached; stopped owned execution without a submission') from None


def create_conversation(agent, workspace, session, cfg, on_event, report):
    """Disable the SDK's extra title request only for bounded host-relay runs."""
    if not cfg.get('model_transport'):
        from openhands.sdk import Conversation
        return Conversation(agent=agent, workspace=workspace, conversation_id=session,
            max_iteration_per_run=cfg['max_iterations'], callbacks=[on_event], visualizer=None)
    from openhands.sdk import RemoteConversation
    from openhands.sdk.conversation.request import StartConversationRequest
    from openhands.sdk.subagent.registry import get_registered_agent_definitions
    from openhands.sdk.tool.registry import get_tool_module_qualnames
    from openhands.sdk.workspace import LocalWorkspace
    request = StartConversationRequest(agent=agent,
        workspace=LocalWorkspace(working_dir=workspace.working_dir), conversation_id=session,
        max_iterations=cfg['max_iterations'], initial_message=None, autotitle=False,
        tool_module_qualnames=get_tool_module_qualnames(),
        agent_definitions=get_registered_agent_definitions(),
        tags=dict(workspace.default_conversation_tags or {}))
    report['autotitle'] = False
    conversation = RemoteConversation.create(workspace, request, callbacks=[on_event], visualizer=None)
    # The factory default is True, while the public create API defaults to False.
    conversation.delete_on_close = True
    return conversation


def agent_condition(report):
    """Cross-case strategy identity. Dataset/base-image evidence remains in run.json."""
    cfg = report.get('config', {})
    recipe = cfg.get('agent_build_recipe', {})
    common_recipe = {k: v for k, v in recipe.items() if k not in ('official_image', 'sha256', 'build_args')}
    if 'build_args' in recipe:
        common_recipe['build_args'] = {k: v for k, v in recipe['build_args'].items() if k != 'TASK_IMAGE'}
    shared_sources = {k: v for k, v in report.get('source_sha256', {}).items()
                      if k.startswith(('harness/', 'docker/', 'requirements-')) or k == 'config/openhands.json'}
    task_specific = {'instance_id', 'official_image', 'agent_image_tag', 'agent_image_id', 'agent_build_recipe'}
    return {'config': {k: v for k, v in cfg.items() if k not in task_specific},
            'image_recipe_strategy': common_recipe, 'implementation': shared_sources,
            **{k: report.get(k) for k in ('runner_version', 'model', 'base_url', 'temperature',
                                          'request_retries', 'task_prompt_version', 'tools')}}


def execute(config_path, output, model_alias='flash', expected_sha256=None):
    cfg, row, manifest, sources = load_task(config_path, output, expected_sha256)
    config_path, output = Path(config_path).resolve(), Path(output).resolve()
    oh_path = ROOT / 'config/openhands.json'
    oh_raw = oh_path.read_bytes()
    oh = json.loads(oh_raw)
    sources[str(oh_path)] = sha(oh_raw)
    model = select_model(oh, model_alias)
    if 'resource_budget' in cfg:
        validate_budget(cfg['resource_budget'], model)
    session = uuid.uuid4()
    output.mkdir(parents=True)
    run_id = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%dT%H%M%S') + '-' + session.hex[:8]
    report = {'runner_version': RUNNER_VERSION, 'run_id': run_id, 'started_at': now(), 'status': 'failed',
              'instance_id': row['instance_id'], 'repo': row['repo'], 'base_commit': row['base_commit'],
              'dataset_manifest': manifest, 'model': model, 'base_url': oh['base_url'], 'config': cfg,
              'temperature': 0, 'request_retries': 0, 'conversation_id': str(session),
              'event_counts': {}, 'partial_patch': False, 'source_files_sha256': sources}
    snapshots = [(Path(__file__), 'harness/runtime/run_gold_task.py'),
                 (ROOT / 'harness/runtime/openhands_runtime.py', 'harness/runtime/openhands_runtime.py'),
                 (ROOT / 'harness/common/swebench_artifacts.py', 'harness/common/swebench_artifacts.py'),
                 (ROOT / 'harness/common/trace_evidence.py', 'harness/common/trace_evidence.py'),
                 (ROOT / 'config/openhands.json', 'config/openhands.json'),
                 (config_path, 'config/task.json'),
                 (ROOT / 'requirements-openhands.lock.txt', 'requirements-openhands.lock.txt'),
                 (ROOT / 'docker/swebench-agent/Dockerfile', 'docker/swebench-agent/Dockerfile')]
    if 'resource_budget' in cfg:
        snapshots.append((ROOT / 'harness/runtime/usage.py', 'harness/runtime/usage.py'))
    if cfg.get('terminal_policy'):
        for name in ('terminal_policy.py', 'terminal_network.py', 'terminal_evidence.py'):
            snapshots.append((ROOT / 'harness/runtime' / name, 'harness/runtime/' + name))
        for path in sorted(HOOKS.glob('*.py')):
            snapshots.append((path, path.relative_to(ROOT).as_posix()))
        manifest = source_manifest()
        manifest['omissions'] = ['source_export_pending_or_interrupted']
        publish_terminal_source(output, report, manifest)
    if cfg.get('agent_build_recipe'):
        snapshots.extend([(config_path.with_name('images.json'), 'config/images.json'),
                          (ROOT / 'harness/runtime/prepare_images.py', 'harness/runtime/prepare_images.py')])
    if cfg.get('model_transport'):
        for name in ('model_relay.py', 'failure_evidence.py', 'openhands_config.py'):
            snapshots.append((ROOT / 'harness/runtime' / name, 'harness/runtime/' + name))
        snapshots.append((ROOT / 'harness/common/paths.py', 'harness/common/paths.py'))
    for source, name in snapshots:
        raw = source.read_bytes()
        if str(source) in sources and sha(raw) != sources[str(source)]:
            raise ValueError('Source config changed while preparing execution snapshot')
        destination = output / 'repro' / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
        sources[str(source)] = sha(raw)
    report['source_sha256'] = {str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else str(p): sources[str(p)]
                               for p, _ in snapshots}
    dump(output / 'task.json', row)
    prompt = task_prompt(row, cfg)
    report['task_prompt_version'] = 'coding-gold-budget-prompt-v2' if cfg.get('model_transport') else 'coding-gold-task-prompt-v1'
    report['task_prompt_sha256'] = sha(prompt.encode('utf-8'))
    (output / 'issue.md').write_text(prompt, encoding='utf-8')
    report['tools'] = ['terminal', 'file_editor']
    report['condition'] = agent_condition(report)
    report['condition_sha256'] = fingerprint(report['condition'])
    counts, recorded = Counter(), []
    stream = (output / 'events.jsonl').open('w', encoding='utf-8')
    secret_values, container_id, relay = [], None, None
    relay_started = False
    phase_active = False
    started_mono, last_event_mono = None, time.monotonic()
    old_key = os.environ.get('OH_SESSION_API_KEYS_0')
    previous_term = None

    phase, phase_start = 'startup', time.monotonic()
    report['phase_elapsed_seconds'] = {}

    def enter_phase(name):
        nonlocal phase, phase_start
        current = time.monotonic()
        report['phase_elapsed_seconds'][phase] = round(current - phase_start, 4)
        phase, phase_start = name, current

    def checkpoint(stage):
        value = {'run_id': run_id, 'instance_id': row['instance_id'], 'stage': stage,
                 'container_id': container_id, 'event_counts': dict(counts), 'updated_at': now(),
                 'condition': report['condition'], 'condition_sha256': report['condition_sha256']}
        atomic_dump(output / 'runtime-state.json', value)

    def cancelled(signum, frame):
        report['termination_reason'] = 'CoordinatorCancellation'
        if relay_started and phase_active:
            raise AgentDeadlineExceeded('CoordinatorCancellation')
        raise TimeoutError('Coordinator requested immediate stop')

    def on_event(event):
        nonlocal last_event_mono
        last_event_mono = time.monotonic()
        payload = redact(event.model_dump(mode='json'), secret_values)
        counts[payload['kind']] += 1
        recorded.append(payload)
        if (payload['kind'] == 'ConversationStateUpdateEvent' and payload.get('key') == 'execution_status'
                and not report.get('deadline_reason') and not report.get('deadline_stop')):
            report['execution_status'] = payload['value']
        if payload['kind'] == 'ConversationErrorEvent':
            if not report.get('deadline_reason') and not report.get('deadline_stop'):
                report['termination_reason'] = payload['code']
            report.setdefault('conversation_errors', []).append(payload)
        stream.write(json.dumps(payload, ensure_ascii=False) + '\n'); stream.flush()

    def timeout_handler(signum, frame):
        reason = execution_deadline_reason(started_mono, last_event_mono, time.monotonic(), cfg)
        if reason:
            report['termination_reason'] = reason
            if relay_started:
                raise AgentDeadlineExceeded(reason)
            raise TimeoutError(reason)
        signal.alarm(1)

    def inspect(ref):
        return json.loads(subprocess.check_output(['docker', 'image', 'inspect', ref], text=True, timeout=60))[0]

    try:
        previous_term = signal.signal(signal.SIGTERM, cancelled)
        checkpoint('starting')
        if report.get('terminal_evidence_errors'):
            raise RuntimeError('Required terminal evidence cannot be initialized')
        image, official = inspect(cfg['agent_image_tag']), inspect(cfg['official_image'])
        if image['Architecture'] != 'amd64' or official['Architecture'] != 'amd64':
            raise RuntimeError('Official and Agent images must be amd64')
        layers = official['RootFS']['Layers']
        if image['RootFS']['Layers'][:len(layers)] != layers:
            raise RuntimeError('Agent image is not based on the pinned official image')
        if cfg.get('agent_build_recipe'):
            if (official.get('Os') != 'linux'
                    or official.get('Descriptor', {}).get('digest') != cfg['official_image'].rsplit('@', 1)[-1]):
                raise ValueError('Official image does not match the prepared digest and platform')
            verify_recipe_agent(layers, image, cfg['agent_build_recipe'], cfg['agent_image_id'])
        report.update(agent_image_id=image['Id'], agent_image_created=image['Created'],
                      official_base_image_id=official['Id'], litellm_local_model_cost_map=True)
        key = read_api_key(ROOT / oh['api_key_file'])
        secret_values.extend([key, secrets.token_urlsafe(32)])
        os.environ['OH_SESSION_API_KEYS_0'] = secret_values[1]
        os.environ['LITELLM_LOG'] = 'ERROR'
        os.environ['LITELLM_LOCAL_MODEL_COST_MAP'] = 'True'
        logging.disable(logging.CRITICAL)
        llm_key, llm_base_url = key, oh['base_url']
        if cfg.get('model_transport'):
            from harness.runtime.model_relay import ModelRelay
            relay = ModelRelay(oh['base_url'], key, model, output,
                               proxy_url=cfg.get('model_proxy_url'),
                               request_budget_seconds=cfg['request_total_timeout_seconds'],
                               max_attempts=cfg['request_max_attempts'], resource_budget=cfg.get('resource_budget'),
                               terminal_policy=cfg.get('terminal_policy'), secret_values=secret_values)
            relay.__enter__()
            relay_started = True
            llm_key, llm_base_url = relay.token, relay.base_url
            secret_values.append(relay.token)
            report['model_transport'] = {'mode': 'host-relay-v1', 'agent_base_url': relay.base_url,
                'upstream_base_url': oh['base_url'], 'max_attempts': cfg['request_max_attempts'],
                'request_total_timeout_seconds': cfg['request_total_timeout_seconds'],
                'proxy_url': cfg.get('model_proxy_url'), 'sdk_retries': 0}
            report['autotitle'] = False
        report['sdk_version'] = version('openhands-sdk')
        if report['sdk_version'] != oh['sdk_version']:
            raise RuntimeError('SDK version differs from pinned configuration')
        from openhands.sdk import LLM, Agent, Tool
        from openhands.tools.file_editor import FileEditorTool
        from openhands.tools.terminal import TerminalTool
        from openhands.workspace import DockerWorkspace
        if relay_started:
            # No credentials/model request; fail before spending container startup time.
            report['model_transport']['connection_probe'] = relay.probe_connection(timeout_seconds=8)
        if cfg.get('terminal_policy'):
            manager = isolated_workspace(image['Id'], relay.base_url, cfg['terminal_policy'], report)
        else:
            manager = DockerWorkspace(server_image=image['Id'], platform=cfg['platform'], working_dir='/testbed',
                volumes=[], forward_env=['OH_SESSION_API_KEYS_0', 'LITELLM_LOCAL_MODEL_COST_MAP'],
                detach_logs=False, health_check_timeout=60 if relay_started else 300)
        with manager as workspace:
            if cfg.get('terminal_policy'):
                container_id = report['container_id']
                llm_base_url = report['terminal_network']['agent_base_url']
                report['model_transport']['agent_base_url'] = llm_base_url
                report['terminal_preflight'] = check_ready(container_id, cfg['terminal_policy'])
            else:
                container_id = workspace._container_id
            report['container_id'] = container_id
            enter_phase('preflight')
            checkpoint('container_ready')
            info = workspace.get_server_info()
            report['server_info'] = {k: info.get(k) for k in ('version','sdk_version','tools_version','workspace_version',
                                                             'build_git_sha','build_git_ref','python_version')}
            if any(info.get(k) != oh['sdk_version'] for k in ('version','sdk_version','tools_version','workspace_version')):
                raise RuntimeError('Server SDK versions differ from the pinned baseline')
            base = shlex.quote(row['base_commit'])
            command = ('set -eu; echo ' + shlex.quote(cfg['agent_binary_sha256'] + '  /usr/local/bin/openhands-agent-server')
                + ' | sha256sum -c -; git config --global --add safe.directory /testbed; cd /testbed; '
                f'git checkout --detach {base}; git reset --hard {base}; git clean -ffd; '
                "git for-each-ref --format='delete %(refname)' | git update-ref --stdin; "
                'for remote in $(git remote); do git remote remove "$remote"; done; '
                'git reflog expire --expire=now --all; git gc --prune=now; '
                f'test "$(git rev-parse HEAD)" = {base}; test -z "$(git status --porcelain)"; '
                'test -z "$(git rev-list --all --not HEAD)"; '
                'git rev-parse HEAD; /opt/miniconda3/envs/testbed/bin/python --version')
            preflight = workspace.execute_command(command, timeout=60 if relay_started else 180)
            dump(output / 'preflight.json', redact({'exit_code': preflight.exit_code,
                'stdout': preflight.stdout, 'stderr': preflight.stderr}, secret_values))
            if preflight.exit_code:
                raise RuntimeError('Repository/image preflight failed')
            agent = Agent(llm=LLM(model=model, api_key=llm_key, base_url=llm_base_url, temperature=0,
                max_output_tokens=cfg['max_output_tokens'], timeout=cfg['request_timeout_seconds'], num_retries=0,
                extra_headers={'User-Agent': 'coding-agent-eval-harness/0.1 OpenHands/1.64.1',
                               'x-opencode-session': str(session)}),
                tools=[Tool(name=TerminalTool.name), Tool(name=FileEditorTool.name)])
            conversation = create_conversation(agent, workspace, session, cfg, on_event, report)
            try:
                clean = workspace.execute_command('cd /testbed && git status --porcelain', timeout=30)
                if clean.exit_code or clean.stdout.strip():
                    raise RuntimeError('Conversation initialization polluted the repository')
                def abort_deadline():
                    nonlocal phase_active
                    phase_active = False
                    signal.alarm(0)
                    report['agent_elapsed_seconds'] = round(time.monotonic() - started_mono, 4)
                    report['agent_deadline_triggered_at'] = now()
                    stop_deadline_execution(relay, workspace, conversation, container_id,
                                            output, secret_values, report)
                previous = signal.signal(signal.SIGALRM, timeout_handler)
                started_mono = last_event_mono = time.monotonic()
                enter_phase('agent')
                phase_active = True
                report['agent_started_at'] = now()
                checkpoint('agent_running')
                signal.alarm(1)
                try:
                    run_agent_phase(conversation, prompt, cfg, report, recorded, abort_deadline, secret_values)
                finally:
                    phase_active = False
                    report.setdefault('agent_elapsed_seconds', round(time.monotonic() - started_mono, 4))
                    signal.alarm(0); signal.signal(signal.SIGALRM, previous)
                if relay_started and relay.ledger is not None and relay.ledger.exhausted_reason:
                    raise RuntimeError('Run resource budget exhausted')
                enter_phase('patch_export')
                patch_result = workspace.execute_command(f'cd /testbed && git add -N . && git diff --binary {base}', timeout=90)
                if patch_result.exit_code:
                    raise RuntimeError('Could not export Agent patch')
                patch = redact(patch_result.stdout, secret_values)
                if patch != patch_result.stdout:
                    raise RuntimeError('Credential in Agent patch; submission withheld')
                (output / 'patch.diff').write_text(patch, encoding='utf-8')
                (output / 'predictions.jsonl').write_text(json.dumps(prediction(row['instance_id'],
                    'openhands-1.64.1-' + model_alias + '-gold-v1', patch)) + '\n', encoding='utf-8')
                report.update(patch_sha256=sha(patch.encode()), patch_bytes=len(patch.encode()), status='patch_exported')
            finally:
                enter_phase('archive_and_cleanup')
                finish_conversation(conversation, container_id, recorded, output, secret_values, report)
    except Exception as exc:
        report['status'] = 'failed'
        report['error'] = redact({'type': type(exc).__name__, 'message': str(exc)}, secret_values)
    finally:
        try:
            if relay_started:
                try:
                    relay.__exit__(None, None, None)
                    report['model_transport']['summary'] = relay.summary()
                    if relay.ledger is not None:
                        report['usage_summary_file'] = 'usage-summary.json'
                        report['usage_summary_sha256'] = sha((output / 'usage-summary.json').read_bytes())
                        if relay.ledger.exhausted_reason:
                            report.update(status='failed', partial_patch=False, termination_reason='budget_exhausted',
                                          budget_exhausted_reason=relay.ledger.exhausted_reason)
                except Exception as exc:
                    report['status'] = 'failed'
                    report['relay_shutdown_error'] = type(exc).__name__
            if cfg.get('terminal_policy'):
                bind_terminal_evidence(output, report)
        finally:
            if container_id and not report.get('deadline_stop'):
                try:
                    ensure_container_removed(container_id)
                    report['container_cleanup'] = 'passed'
                except Exception as exc:
                    report['status'] = 'failed'; report['container_cleanup'] = type(exc).__name__
            if old_key is None:
                os.environ.pop('OH_SESSION_API_KEYS_0', None)
            else:
                os.environ['OH_SESSION_API_KEYS_0'] = old_key
            stream.close()
            if previous_term is not None:
                signal.signal(signal.SIGTERM, previous_term)
            report['event_counts'] = dict(counts)
            enter_phase('finalized')
            report['finished_at'] = now()
            report['trace_integrity'] = analyze_trace(recorded, dict(counts))['integrity']
            changed = [p for p, wanted in sources.items() if not Path(p).is_file() or sha(Path(p).read_bytes()) != wanted]
            if changed:
                report['status'] = 'failed'; report['source_change_detected'] = changed
            atomic_dump(output / 'run.json', redact(report, secret_values))
            checkpoint('finalized')
    return report


def execution_deadline_reason(started, last_event, current, cfg):
    if started is not None and current - started >= cfg['agent_timeout_seconds']:
        return 'AgentWallClockTimeout'
    if started is not None and cfg.get('idle_timeout_seconds') and current - last_event >= cfg['idle_timeout_seconds']:
        return 'AgentNoProgressTimeout'
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--config-sha256', help='Task config hash supplied by the bounded batch coordinator')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--model', choices=('flash', 'pro'), default='flash')
    args = parser.parse_args()
    report = execute(args.config, args.output, args.model, args.config_sha256)
    print(json.dumps({'output': str(args.output), 'run_id': report['run_id'], 'instance_id': report['instance_id'],
                      'status': report['status'], 'partial_patch': report['partial_patch'],
                      'event_counts': report['event_counts']}, ensure_ascii=False))
    return 0 if report['status'] == 'patch_exported' else 1


if __name__ == '__main__':
    raise SystemExit(main())

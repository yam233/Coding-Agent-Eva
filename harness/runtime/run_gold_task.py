"""执行一个锁定的黄金候选任务，保留真实原生事件和补丁。

这是独立的批量实验运行器；历史冒烟实验的配置和证据保持冻结。
使用锁定的 .venv-openhands Python 运行。参考解答不会传入 Agent。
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

from harness.runtime.terminal_evidence import HOOKS, archive_source, check_ready, source_manifest, rejected_terminal_action_ids
from harness.runtime.terminal_network import isolated_workspace
from harness.runtime.terminal_policy import validate_terminal_policy
from harness.runtime.usage import fingerprint, validate_budget
from harness.runtime.openhands_config import ROOT, read_api_key, select_model
from harness.runtime.prepare_images import prepared_agent_id, task_image_recipe, verify_recipe_agent
from harness.runtime.openhands_runtime import ensure_container_removed
from harness.datasets.prepare_gold import OUTPUT, read_candidates
from harness.common.swebench_artifacts import agent_input, prediction, redact
from harness.common.trace_evidence import analyze_trace
from harness.runtime.execution_guard import ExecutionGuard

RUNNER_VERSION = 'coding-gold-task-runner-v6'
REQUIRED = ('derived_dataset', 'instance_id', 'platform', 'official_image', 'agent_image_tag',
            'agent_binary_sha256', 'max_iterations', 'max_output_tokens', 'request_timeout_seconds',
            'agent_timeout_seconds', 'evaluation_timeout_seconds', 'swebench_version')


class AgentDeadlineExceeded(BaseException):
    """绕过 SDK 重试处理器；本地截止时间必须停止远程 Agent。"""


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def dump(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def atomic_dump(path, value):
    # 运行器拥有此目录。读取方以最终文件名作为
    # 完成信号，因此只在整个文件关闭后发布。
    temp = path.with_suffix(path.suffix + '.tmp')
    try:
        dump(temp, value)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def load_task(config_path, output, expected_sha256=None):
    config_path, output = Path(config_path).resolve(), Path(output).resolve()
    if output.exists():
        raise FileExistsError('拒绝使用已有运行目录')
    if output.is_relative_to(ROOT / 'data'):
        raise ValueError('运行输出必须位于不可变数据集之外')
    raw = config_path.read_bytes()
    if expected_sha256 is not None and sha(raw) != expected_sha256:
        raise ValueError('任务配置与协调进程策略绑定不一致')
    cfg = json.loads(raw)
    if not isinstance(cfg, dict) or any(key not in cfg for key in REQUIRED):
        raise ValueError('任务运行配置不完整')
    if redact(cfg, []) != cfg:
        raise ValueError('任务配置不能包含凭据字段')
    if cfg['derived_dataset'] != 'data/processed/gold-candidate-v1':
        raise ValueError('本实验仅运行固定的 30 条黄金候选用例')
    if cfg['platform'] != 'linux/amd64' or cfg['swebench_version'] != '4.1.0':
        raise ValueError('任务执行需要锁定的 amd64 架构和官方判分器基线')
    if not isinstance(cfg['official_image'], str) or not re.fullmatch(r'[^\s]+@sha256:[0-9a-f]{64}', cfg['official_image']):
        raise ValueError('官方任务镜像必须通过摘要锁定')
    if not isinstance(cfg['agent_image_tag'], str) or not cfg['agent_image_tag'].strip():
        raise ValueError('必须提供 Agent 任务镜像标签')
    if not isinstance(cfg['agent_binary_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', cfg['agent_binary_sha256']):
        raise ValueError('必须提供 Agent 二进制文件的 SHA-256')
    for key in ('max_iterations', 'max_output_tokens', 'request_timeout_seconds',
                'agent_timeout_seconds', 'evaluation_timeout_seconds'):
        if type(cfg[key]) is not int or cfg[key] <= 0:
            raise ValueError('执行预算必须为正整数')
    if type(cfg.get('temperature', 0)) not in (int, float) or cfg.get('temperature', 0) != 0:
        raise ValueError('本实验明确将 temperature 固定为零')
    cfg['temperature'] = 0
    if 'execution_policy_version' in cfg or 'resource_budget' in cfg or 'terminal_policy' in cfg:
        if cfg.get('execution_policy_version') != 'execution-budget-v1' or cfg.get('model_transport') != 'host-relay-v1':
            raise ValueError('资源预算需要版本化的主机转发策略')
        validate_terminal_policy(cfg.get('terminal_policy'))
        validate_budget(cfg.get('resource_budget'))
        if (cfg['max_output_tokens'] != cfg['resource_budget']['max_output_tokens']
                or cfg['max_iterations'] > 60 or cfg['agent_timeout_seconds'] > 300):
            raise ValueError('Agent 限额超出绑定的资源策略')
    if cfg.get('model_transport') is not None:
        if cfg['model_transport'] != 'host-relay-v1':
            raise ValueError('未知的模型传输方式')
        limits = {'request_max_attempts': 3, 'request_total_timeout_seconds': 115,
                  'idle_timeout_seconds': 300}
        for name, cap in limits.items():
            if type(cfg.get(name)) is not int or not 0 < cfg[name] <= cap:
                raise ValueError('有时限的传输配置无效')
        if (cfg['request_total_timeout_seconds'] >= cfg['request_timeout_seconds']
                or cfg['idle_timeout_seconds'] > cfg['agent_timeout_seconds']):
            raise ValueError('传输或空闲预算不能超过外层执行预算')
    rows, manifest = read_candidates(OUTPUT)
    matches = [r for r in rows if r['instance_id'] == cfg['instance_id']]
    if len(matches) != 1:
        raise ValueError('任务不在所选的 30 条候选用例集中')
    sources = {str(config_path): sha(raw), str(OUTPUT / 'manifest.json'): sha((OUTPUT / 'manifest.json').read_bytes())}
    for name, wanted in manifest['files_sha256'].items():
        sources[str(OUTPUT / name)] = wanted
    recipe = task_image_recipe(cfg)
    if cfg.get('terminal_policy') and recipe is None:
        raise ValueError('有界终端策略需要准备好的 Agent 镜像配方')
    if recipe is not None:
        prepared_path = config_path.with_name('images.json')
        if not prepared_path.is_file():
            raise ValueError('任务配置旁必须有 Agent 镜像准备记录')
        prepared = prepared_path.read_bytes()
        cfg['agent_image_id'] = prepared_agent_id(json.loads(prepared), cfg, recipe)
        sources[str(prepared_path)] = sha(prepared)
    return cfg, agent_input(matches[0]), manifest, sources


def can_export_partial(reason, execution_status, events):
    """只有 SDK 同步触发的迭代停止才允许生成部分提交。"""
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
        # SDK 服务端的 cwd 为 /。只复制此会话输出命名空间。
        if re.fullmatch(r'/?workspace/conversations/[A-Za-z0-9_-]{1,64}/observations', raw):
            paths.add('/' + raw.lstrip('/'))
    return sorted(paths)


def output_persistence_expected(events, folder):
    """根据锁定 SDK 的 30k 终端输出限制提取保守证据。"""
    for event in events:
        observation = event.get('observation', {})
        if '/' + str(observation.get('full_output_save_dir', '')).lstrip('/') != folder:
            continue
        text = ''.join(item.get('text', '') for item in observation.get('content', [])
                       if item.get('type') == 'text')
        metadata = observation.get('metadata', {})
        rendered = metadata.get('prefix', '') + text + metadata.get('suffix', '')
        # 按上游 SDK 原文重建长度并识别截断标记；这些协议文本不能翻译。
        for label, field in (('Current working directory', 'working_dir'), ('Python interpreter', 'py_interpreter_path')):
            if metadata.get(field):
                rendered += f'\n[{label}: {metadata[field]}]'
        if metadata.get('exit_code') != -1:
            rendered += f"\n[Command finished with exit code {metadata.get('exit_code')}]"
        if ('<response clipped>' in rendered or 'The complete output has been saved to ' in rendered
                or len(rendered) > 30_000):
            return True
    return False


def archive_outputs(container_id, events, output, secret_values, timeout_seconds=30):
    """仅归档被引用的文本输出；不复制整个工作区或 LLM 配置。"""
    result = {'directories': [], 'files': [], 'omissions': [], 'not_needed': [], 'byte_limit': 50_000_000}
    total = 0
    for number, folder in enumerate(archive_directories(events), 1):
        result['directories'].append(folder)
        # 不沿 Agent 创建的符号链接访问无关仓库或配置数据。
        probe = ('if [ ! -e "$1" ] && [ ! -L "$1" ]; then exit 3; fi; '
                 'if [ ! -d "$1" ]; then exit 4; fi; readlink -f "$1"')
        physical = subprocess.run(['docker', 'exec', container_id, 'sh', '-c', probe, 'archive-probe', folder],
                                  capture_output=True, text=True, timeout=30)
        if physical.returncode == 3:
            # SDK 仅在需要持久化输出时创建此目录。
            if output_persistence_expected(events, folder):
                result['omissions'].append({'directory': folder, 'reason': 'expected_output_directory_missing'})
            else:
                result['not_needed'].append({'directory': folder, 'reason': 'output_directory_not_created'})
            continue
        if physical.returncode:
            result['omissions'].append({'directory': folder, 'reason': 'output_directory_probe_failed',
                                        'exit_code': physical.returncode})
            continue
        if physical.stdout.strip() != folder:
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
                # 没有发生截断时，输出目录未创建属于正常情况。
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
    """不得让可选的输出复制操作延迟中断清理。"""
    if report.get('deadline_stop'):
        if report.get('config', {}).get('terminal_policy'):
            value = source_manifest()
            value['omissions'] = ['deadline_stopped_container_before_source_export']
            publish_terminal_source(output, report, value)
        dump(output / 'tool-output-archive.json', {'status': 'skipped', 'files': [],
            'reason': '截止时间已触发容器停止；到期后不再读取工作区或关闭 SDK'})
        return
    stopped = report.get('execution_status') == 'finished' or (
        report.get('partial_patch') is True and can_export_partial(
            report.get('termination_reason'), report.get('execution_status'), events))
    if report.get('config', {}).get('terminal_policy'):
        try:
            source = archive_source(container_id, output, secret_values, stopped)
            indexed = {(a['action_id'],a['tool_call_id']) for a in source['actions']}
            rejected = rejected_terminal_action_ids(events)
            for e in events:
                if (e.get('kind') == 'ActionEvent' and e.get('tool_name') == 'terminal'
                        and e.get('id') not in rejected):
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
                'reason': '未验证执行已停止且已导出快照；继续清理'})
    except Exception as exc:
        report['tool_output_archive_error'] = type(exc).__name__
    finally:
        conversation.close()


def task_budget_clock(agent_started_at, budget_seconds):
    # 与 `date +%s` 返回的整数秒保持一致并向下取整，确保
    # 可见截止时间不会晚于运行器的总预算截止时间。
    start = int(datetime.fromisoformat(agent_started_at).timestamp())
    deadline = start + budget_seconds
    reserve = min(60, budget_seconds // 5)
    return {'start_unix_seconds': start, 'hard_deadline_unix_seconds': deadline,
            'finish_by_unix_seconds': deadline - reserve, 'finalization_reserve_seconds': reserve}


def task_prompt(row, cfg, budget_clock):
    prompt = ('修复仓库 /testbed 中的以下问题。检查代码、实现修复并运行相关本地测试。'
              '现有测试环境使用 /opt/miniconda3/envs/testbed/bin/python。不要提交 Git commit。'
              '不要获取外部解答或参考补丁。将最终修改保留在工作树中。'
              '面向人的说明和最终总结使用简体中文；以下官方问题原文保持原样。')
    if budget_clock is not None:
        prompt += (f" 本任务的实际耗时总预算为 {cfg['agent_timeout_seconds']} 秒，包含模型调用和工具执行。"
                   f"硬截止时间为 Unix 时间戳 {budget_clock['hard_deadline_unix_seconds']} 秒。"
                   f"请在 Unix 时间戳 {budget_clock['finish_by_unix_seconds']} 秒之前完成调查、编辑和测试。"
                   f"用最后 {budget_clock['finalization_reserve_seconds']} 秒检查工作树，"
                   '并在硬截止时间前提交最终回复。官方评测器会在提交后独立运行。')
        prompt += (' 在首次终端读取命令中加入 `date +%s`。每次运行针对性测试前，'
                   '在同一条 shell 命令中立即检查 `date +%s`，计算距离调查、编辑和测试截止时间的剩余秒数。'
                   '如果没有剩余时间，跳过测试。使用操作系统进程时限，'
                   '例如 `timeout --signal=KILL <seconds>s <test-command>`，'
                   '取 30 秒与剩余时间中的较小值。运行能在此限制内完成的针对性测试。'
                   '终端工具的 timeout 仅限制等待观察结果的时间。每次终端调用都将其设为最多 10 秒，'
                   '且每次只发送一个终端调用。如果 exit_code=-1 表示进程仍在运行，'
                   '用空命令轮询，或通过 `C-c`（`is_input=true`）取消。不要重新提交该命令。'
                   '进入收尾时间窗口后，取消仍在运行的测试，且不要启动新测试。')
        prompt += (' 使用简短计划：复现问题、定位原因、做最小修改并添加回归测试，然后运行针对性测试。'
                   '合并相关读取和编辑。在猜测测试路径或安装依赖前，先确认仓库测试入口和已安装工具。'
                   '终端是持久 shell：不要使用会终止它的顶层 `exit` 或 `exec`；'
                   '改用子 shell 或 `test "$status" -eq 0`。直接运行测试，让进度和退出状态保持可见；'
                   '避免将测试通过管道传给 tail。若必须使用管道，在子 shell 中启用 pipefail，'
                   '并保留测试退出状态。根据报错证据修正失败命令一次；不要对未作改变的失败反复重试。'
                   '列出实际运行的测试、通过或失败或出错结果，以及跳过或未完成的事项，包括超时测试。'
                   '披露所有测试异常，即使异常发生在目标模块之外。只有在未修改的基线上验证过，'
                   '才能称某个错误为原有错误；否则说明原因尚未验证。'
                   '除非实际观察到修复前的问题复现，否则不要声称已经复现。')
    return prompt + '\n\n' + row['problem_statement']


def prepare_task_prompt(row, cfg, report, output):
    clock = None
    version = 'coding-gold-task-prompt-v2'
    if cfg.get('model_transport'):
        clock = task_budget_clock(report['agent_started_at'], cfg['agent_timeout_seconds'])
        report['agent_budget_clock'] = clock
        version = 'coding-gold-budget-prompt-v5'
    prompt = task_prompt(row, cfg, clock)
    raw = prompt.encode('utf-8')
    (output / 'issue.md').write_bytes(raw)
    report.update(task_prompt_version=version, task_prompt_sha256=sha(raw))
    return prompt


def stop_deadline_execution(relay, workspace, conversation, container_id, output, secret_values, report):
    """先停止所拥有的工作；不执行实时 REST 刷新、补丁提取或 SDK 停止。"""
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
            raise ValueError('当前拥有的容器 ID 无效')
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
        # SDK 1.64.1 的 DockerWorkspace.cleanup 使用没有超时的 docker stop。
        # 即使守护进程未能确认，本次运行也已接管清理。
        # 在 run.json 保留精确 ID；未经验证的清理会停止整个批次。
        if hasattr(workspace, '_stop_logs'):
            workspace._container_id = None
            workspace._stop_logs.set()
        conversation._cleanup_initiated = True
        conversation._cleanup_complete = True
        try:
            if conversation._ws_client is not None:
                conversation._ws_client.stop()  # 锁定的 SDK：本地线程 join <= 5s
                conversation._ws_client = None
        except Exception as exc:
            result['local_callback_stop_error'] = type(exc).__name__
    from harness.runtime.failure_evidence import capture_failure
    report['failure_evidence'] = capture_failure(container_id, report['base_commit'], output,
                                               secret_values, verified_stopped=False)
    result['elapsed_seconds'] = round(time.monotonic() - started, 4)


def run_agent_phase(conversation, prepare_prompt, cfg, report, recorded, on_deadline, secret_values=()):
    try:
        prompt = prepare_prompt()
        try:
            conversation.send_message(prompt)
            conversation.run(timeout=cfg['agent_timeout_seconds'])
            if report.get('execution_guard'):
                raise AgentDeadlineExceeded(report['execution_guard']['reason'])
            report['execution_status'] = conversation.state.execution_status.value
            if report['execution_status'] != 'finished':
                raise RuntimeError('运行返回时尚未进入 finished 执行状态')
            report['termination_reason'] = 'completed'
        except Exception as exc:
            if report.get('execution_guard'):
                raise AgentDeadlineExceeded(report['execution_guard']['reason']) from None
            # SDK 1.64.1 将本地等待超时包装为 ConversationRunError。
            # 该超时不会停止远程工具，因此立即接管清理。
            if cfg.get('model_transport') and (isinstance(exc, TimeoutError) or
                    isinstance(getattr(exc, 'original_exception', None), TimeoutError)):
                report['termination_reason'] = 'AgentWallClockTimeout'
                raise AgentDeadlineExceeded('AgentWallClockTimeout') from None
            report.setdefault('termination_reason', type(exc).__name__)
            report['agent_error'] = redact({'type': type(exc).__name__, 'message': str(exc)}, secret_values)
            # 外层截止时间处理器也覆盖本次刷新期间的中断；
            # 不能让中断进入无时限的 SDK 清理。
            conversation.state.refresh_from_server()
            state = conversation.state.execution_status.value
            report['execution_status'] = state
            if not can_export_partial(report['termination_reason'], state, recorded):
                raise RuntimeError('Agent 中断，且没有经验证安全的部分快照') from exc
            report['partial_patch'] = True
    except AgentDeadlineExceeded as exc:
        reason = str(exc) or 'AgentWallClockTimeout'
        report.update(termination_reason=reason, deadline_reason=reason)
        on_deadline()
        raise RuntimeError('Agent 已达到截止时间；已停止当前执行，未生成提交') from None


def create_conversation(agent, workspace, session, cfg, on_event, report):
    """仅在有时限的主机转发运行中禁用 SDK 的额外标题请求。"""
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
    # 工厂函数默认值为 True，公开 create API 的默认值为 False。
    conversation.delete_on_close = True
    return conversation


def agent_condition(report):
    """跨用例策略身份标识；数据集与基础镜像证据保留在 run.json 中。"""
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
    runner_started = time.monotonic()
    report = {'runner_version': RUNNER_VERSION, 'run_id': run_id, 'started_at': now(), 'status': 'failed',
              'instance_id': row['instance_id'], 'repo': row['repo'], 'base_commit': row['base_commit'],
              'dataset_manifest': manifest, 'model': model, 'base_url': oh['base_url'], 'config': cfg,
              'temperature': 0, 'request_retries': 0, 'conversation_id': str(session),
              'event_counts': {}, 'partial_patch': False, 'source_files_sha256': sources}
    snapshots = [(Path(__file__), 'harness/runtime/run_gold_task.py'),
                 (ROOT / 'harness/runtime/execution_guard.py', 'harness/runtime/execution_guard.py'),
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
            raise ValueError('源配置在准备执行快照期间发生变化')
        destination = output / 'repro' / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
        sources[str(source)] = sha(raw)
    report['source_sha256'] = {str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else str(p): sources[str(p)]
                               for p, _ in snapshots}
    dump(output / 'task.json', row)
    legacy_prompt = None if cfg.get('model_transport') else prepare_task_prompt(row, cfg, report, output)

    def prepare_prompt():
        if legacy_prompt is not None:
            return legacy_prompt
        return prepare_task_prompt(row, cfg, report, output)

    report['task_prompt_version'] = 'coding-gold-budget-prompt-v5' if cfg.get('model_transport') else 'coding-gold-task-prompt-v2'
    report['tools'] = ['terminal', 'file_editor']
    report['condition'] = agent_condition(report)
    report['condition_sha256'] = fingerprint(report['condition'])
    counts, recorded = Counter(), []
    guard = ExecutionGuard() if cfg.get('model_transport') else None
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
        raise TimeoutError('协调进程请求立即停止')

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
        if guard is not None:
            guard.observe(payload)
            if guard.violation and not report.get('execution_guard'):
                report['execution_guard'] = guard.violation
                dump(output / 'execution-guard.json', guard.violation)

    def timeout_handler(signum, frame):
        reason = (report.get('execution_guard', {}).get('reason') or
                  execution_deadline_reason(started_mono, last_event_mono, time.monotonic(), cfg))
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
            raise RuntimeError('无法初始化所需终端证据')
        image, official = inspect(cfg['agent_image_tag']), inspect(cfg['official_image'])
        if image['Architecture'] != 'amd64' or official['Architecture'] != 'amd64':
            raise RuntimeError('官方镜像与 Agent 镜像都必须为 amd64')
        layers = official['RootFS']['Layers']
        if image['RootFS']['Layers'][:len(layers)] != layers:
            raise RuntimeError('Agent 镜像并非基于锁定的官方镜像构建')
        if cfg.get('agent_build_recipe'):
            if (official.get('Os') != 'linux'
                    or official.get('Descriptor', {}).get('digest') != cfg['official_image'].rsplit('@', 1)[-1]):
                raise ValueError('官方镜像与准备记录的摘要和平台不符')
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
            raise RuntimeError('SDK 版本与锁定配置不一致')
        from openhands.sdk import LLM, Agent, Tool
        from openhands.tools.file_editor import FileEditorTool
        from openhands.tools.terminal import TerminalTool
        from openhands.workspace import DockerWorkspace
        if relay_started:
            # 不使用凭据或模型请求；在消耗容器启动时间前先行检查失败。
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
                raise RuntimeError('服务端 SDK 版本与锁定基线不一致')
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
                raise RuntimeError('仓库或镜像预检失败')
            agent = Agent(llm=LLM(model=model, api_key=llm_key, base_url=llm_base_url, temperature=0,
                max_output_tokens=cfg['max_output_tokens'], timeout=cfg['request_timeout_seconds'], num_retries=0,
                extra_headers={'User-Agent': 'coding-agent-eval-harness/0.1 OpenHands/1.64.1',
                               'x-opencode-session': str(session)}),
                tools=[Tool(name=TerminalTool.name), Tool(name=FileEditorTool.name)])
            conversation = create_conversation(agent, workspace, session, cfg, on_event, report)
            try:
                clean = workspace.execute_command('cd /testbed && git status --porcelain', timeout=30)
                if clean.exit_code or clean.stdout.strip():
                    raise RuntimeError('会话初始化污染了仓库')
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
                report['pre_agent_elapsed_seconds'] = round(started_mono - runner_started, 4)
                checkpoint('agent_running')
                signal.alarm(1)
                try:
                    run_agent_phase(conversation, prepare_prompt, cfg, report, recorded, abort_deadline, secret_values)
                finally:
                    phase_active = False
                    report.setdefault('agent_elapsed_seconds', round(time.monotonic() - started_mono, 4))
                    signal.alarm(0); signal.signal(signal.SIGALRM, previous)
                if relay_started and relay.ledger is not None and relay.ledger.exhausted_reason:
                    raise RuntimeError('运行资源预算已耗尽')
                enter_phase('patch_export')
                export_started = time.monotonic()
                patch_result = workspace.execute_command(f'cd /testbed && git add -N . && git diff --binary {base}', timeout=90)
                report['patch_export_elapsed_seconds'] = round(time.monotonic() - export_started, 4)
                if patch_result.exit_code:
                    raise RuntimeError('无法导出 Agent 补丁')
                patch = redact(patch_result.stdout, secret_values)
                if patch != patch_result.stdout:
                    raise RuntimeError('Agent 补丁含有凭据；已阻止提交')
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
            report['runner_elapsed_seconds'] = round(time.monotonic() - runner_started, 4)
            if 'agent_elapsed_seconds' in report:
                report['post_agent_elapsed_seconds'] = round(max(0, report['runner_elapsed_seconds'] -
                    report['pre_agent_elapsed_seconds'] - report['agent_elapsed_seconds']), 4)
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
    parser.add_argument('--config-sha256', help='由有界批次协调进程提供的任务配置哈希')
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

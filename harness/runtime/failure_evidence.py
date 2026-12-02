"""有时限、只读的失败诊断；不能用作提交或恢复检查点。"""

import base64
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import threading

from harness.common.swebench_artifacts import redact

FILE_LIMIT = 1024 * 1024
TOTAL_LIMIT = 10 * FILE_LIMIT
WIRE_LIMIT = 20 * FILE_LIMIT

# 在现有 testbed Python 下运行，由 docker exec 设置 cwd；仅
# 读取 Git 及工作树文件并输出大小受限的 JSON，不执行 Agent 提供的代码。
COLLECT_SCRIPT = r'''
import base64, json, os, stat, subprocess, sys, threading, time
ROOT = os.getcwd()
BASE = sys.argv[1]
DEADLINE = time.monotonic() + float(sys.argv[2])
ONE = 1024 * 1024
TOTAL = 10 * ONE
env = dict(os.environ)
env.update(GIT_OPTIONAL_LOCKS='0', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null')
git = ['git', '-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false',
       '-c', 'safe.directory=' + ROOT, '--no-pager']
def command(args, limit):
    remaining = DEADLINE - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('诊断截止时间已到')
    process = subprocess.Popen(git + args, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    expired = threading.Event()
    def stop():
        expired.set()
        try:
            process.kill()
        except ProcessLookupError:
            pass
    timer = threading.Timer(remaining, stop)
    timer.daemon = True
    timer.start()
    try:
        data = process.stdout.read(limit + 1)
        truncated = len(data) > limit
        if truncated:
            stop()
        code = process.wait(timeout=max(.1, DEADLINE - time.monotonic()))
        if expired.is_set() and not truncated:
            raise TimeoutError('诊断截止时间已到')
        return data[:limit], code, truncated
    finally:
        timer.cancel()
        if process.poll() is None:
            stop()
        process.stdout.close()
        process.wait()
def encoded(value):
    return base64.b64encode(value).decode('ascii')
def record(args, limit):
    data, code, truncated = command(args, limit)
    return {'data': encoded(data), 'exit_code': code, 'truncated': truncated}, len(data)
def safe(name):
    if not name or name.startswith('/') or '\\' in name or '\x00' in name:
        return False
    parts = name.split('/')
    if any(p in ('', '.', '..') for p in parts):
        return False
    return not any(p.lower() in ('.git', '.ssh', '.aws', '.netrc', 'id_rsa', 'id_ed25519') or p.lower().startswith('.env')
                   or any(w in p.lower() for w in ('secret', 'credential'))
                   or p.lower().endswith(('.pem', '.key')) for p in parts)
omissions = []
exclude = [':(exclude)**/.env*', ':(exclude).env*', ':(exclude)**/*secret*',
           ':(exclude)*secret*', ':(exclude)**/*credential*', ':(exclude)*credential*',
           ':(exclude)**/*.pem', ':(exclude)*.pem', ':(exclude)**/*.key', ':(exclude)*.key',
           ':(exclude).ssh/**', ':(exclude)**/.ssh/**', ':(exclude).aws/**',
           ':(exclude)**/.aws/**', ':(exclude).netrc', ':(exclude)**/.netrc',
           ':(exclude)**/id_rsa', ':(exclude)id_rsa', ':(exclude)**/id_ed25519', ':(exclude)id_ed25519']
diff, used = record(['diff', '--no-ext-diff', '--no-textconv', '--binary',
                    '--ignore-submodules=all', BASE, '--', '.', *exclude], TOTAL)
status, status_bytes = record(['status', '--porcelain=v1', '-z', '--untracked-files=no',
                              '--ignore-submodules=all'], ONE)
names, code, truncated = command(['ls-files', '--others', '--exclude-standard', '-z'], ONE)
if code or truncated:
    omissions.append({'reason': 'untracked_listing_incomplete'})
files = []
all_names = names.split(b'\x00')
for raw in all_names[:1000]:
    if not raw:
        continue
    if time.monotonic() >= DEADLINE:
        omissions.append({'reason': 'collection_deadline'})
        break
    try:
        name = raw.decode('utf-8')
        if not safe(name):
            omissions.append({'reason': 'excluded_path'})
            continue
        # 目录文件描述符配合 O_NOFOLLOW，拒绝最终路径及其祖先中的符号链接。
        directory = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
        try:
            parts = name.split('/')
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
            descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(descriptor, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > ONE or used + info.st_size > TOTAL:
                omissions.append({'reason': 'nonregular_or_size_limit'})
                continue
            data = handle.read(ONE + 1)
        if len(data) > ONE or used + len(data) > TOTAL:
            omissions.append({'reason': 'size_limit'})
            continue
        data.decode('utf-8')
        used += len(data)
        files.append({'path': name, 'data': encoded(data)})
    except (OSError, UnicodeError):
        omissions.append({'reason': 'unreadable_symlink_or_non_utf8'})
if len(all_names) > 1000:
    omissions.append({'reason': 'file_count_limit'})
print(json.dumps({'diff': diff, 'status': status, 'untracked': files, 'omissions': omissions}))
'''


def _safe_name(name):
    if (not isinstance(name, str) or not name or PurePosixPath(name).is_absolute()
            or '\\' in name or '\x00' in name or any(p in ('', '.', '..') for p in name.split('/'))):
        return False
    return not any(p.lower() in ('.git', '.ssh', '.aws', '.netrc', 'id_rsa', 'id_ed25519') or p.lower().startswith('.env')
                   or any(w in p.lower() for w in ('secret', 'credential'))
                   or p.lower().endswith(('.pem', '.key')) for p in name.split('/'))


def _collect(container_id, base_commit, timeout_seconds):
    process = subprocess.Popen(['docker', 'exec', '-w', '/testbed', container_id,
        '/opt/miniconda3/envs/testbed/bin/python', '-c', COLLECT_SCRIPT, base_commit,
        str(max(.01, timeout_seconds - 1))], stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True)
    expired = threading.Event()

    def stop():
        expired.set()
        try:
            process.kill()
        except ProcessLookupError:
            pass

    timer = threading.Timer(timeout_seconds, stop)
    timer.daemon = True
    timer.start()
    try:
        raw = process.stdout.read(WIRE_LIMIT + 1)
        if len(raw) > WIRE_LIMIT:
            stop()
            raise ValueError('失败证据超出响应大小限制')
        code = process.wait(timeout=1)
        if expired.is_set():
            raise TimeoutError('失败证据收集超时')
        if code:
            raise RuntimeError('失败证据收集命令执行失败')
        return json.loads(raw)
    finally:
        timer.cancel()
        if process.poll() is None:
            stop()
        process.stdout.close()
        process.wait()


def capture_failure(container_id, base_commit, output, secret_values, *, verified_stopped: bool,
                    timeout_seconds=30):
    """仅在调用方确认没有工具仍在运行后保存诊断。

    超时或执行状态不确定时仅保留元数据。收集的文件明确属于不完整诊断，
    不能作为自动恢复来源。
    """
    if not isinstance(container_id, str) or re.fullmatch('[0-9a-f]{64}', container_id) is None:
        raise ValueError('必须提供完整准确的容器 ID')
    if not isinstance(base_commit, str) or re.fullmatch('[0-9a-f]{40}', base_commit) is None:
        raise ValueError('必须提供完整准确的基准提交')
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 30:
        raise ValueError('失败证据收集超时必须在 30 秒以内')
    output = Path(output).resolve()
    destination = output / 'failure-evidence'
    destination.mkdir(exist_ok=False)
    result = {'status': 'skipped', 'diagnostic_only': True, 'resume_supported': False,
              'complete_workspace': False, 'files': [], 'omissions': [],
              'reason': 'execution_not_verified_stopped', 'byte_limit': TOTAL_LIMIT,
              'timeout_seconds': timeout_seconds}
    used = 0

    def save(relative, content, source_path=None):
        clean = redact(content.decode('utf-8'), secret_values)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(clean, encoding='utf-8')
        item = {'path': target.relative_to(output).as_posix(),
                'sha256': hashlib.sha256(target.read_bytes()).hexdigest(), 'redacted': clean != content.decode('utf-8')}
        if source_path is not None:
            item['source_path'] = redact(source_path, secret_values)
        result['files'].append(item)

    try:
        if verified_stopped is not True:
            return result
        payload = _collect(container_id, base_commit, timeout_seconds)
        if not isinstance(payload, dict):
            raise ValueError('证据响应无效')
        for key, filename, cap in [('diff', 'tracked.diff', TOTAL_LIMIT), ('status', 'git-status.txt', FILE_LIMIT)]:
            item = payload[key]
            content = base64.b64decode(item['data'], validate=True)
            if len(content) > cap:
                raise ValueError('证据响应过大')
            if key == 'diff':
                used += len(content)
            if item['exit_code'] or item['truncated']:
                result['omissions'].append({'reason': key + '_incomplete'})
            try:
                save(filename, content)
            except UnicodeError:
                result['omissions'].append({'reason': key + '_non_utf8'})
        files = payload['untracked']
        if not isinstance(files, list) or len(files) > 1000:
            raise ValueError('未跟踪文件列表无效')
        for index, item in enumerate(files):
            try:
                if not _safe_name(item['path']):
                    raise ValueError('excluded_path')
                content = base64.b64decode(item['data'], validate=True)
                if len(content) > FILE_LIMIT or used + len(content) > TOTAL_LIMIT:
                    raise ValueError('size_limit')
                content.decode('utf-8')
                used += len(content)
                save(f'untracked/{index:04d}.txt', content, item['path'])
            except (KeyError, ValueError, UnicodeError):
                result['omissions'].append({'reason': 'untracked_path_content_or_size_rejected'})
        allowed_reasons = {'untracked_listing_incomplete', 'collection_deadline', 'excluded_path',
                           'nonregular_or_size_limit', 'size_limit', 'unreadable_symlink_or_non_utf8',
                           'file_count_limit'}
        for item in payload.get('omissions', [])[:1001]:
            # 只保留已知代码，不保留容器提供的任意字符串或路径。
            reason = item.get('reason') if isinstance(item, dict) else None
            result['omissions'].append({'reason': reason if reason in allowed_reasons else 'container_collection_omission'})
        result.update(status='captured', reason='verified_stop_diagnostic_snapshot', captured_bytes=used)
        return result
    except Exception as exc:
        result.update(status='failed', error_type=type(exc).__name__, reason='collection_failed')
        return result
    finally:
        (destination / 'manifest.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

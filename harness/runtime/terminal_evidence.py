"""Export a bounded, allowlisted source archive from one owned task container."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import threading

from harness.common.paths import ROOT
from harness.runtime.terminal_policy import POLICY

SOURCE = '/tmp/eval-terminal-source-v1'
HOOKS = ROOT / 'docker/swebench-agent/hooks'


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def check_ready(container_id, policy):
    raw = subprocess.check_output(['docker', 'exec', container_id, 'cat', SOURCE + '/ready.json'], timeout=5)
    ready = json.loads(raw)
    wanted = {p.name: digest(p.read_bytes()) for p in HOOKS.glob('*.py')}
    if (
        ready.get('modules_sha256') != wanted
        or ready.get('policy') != policy
        or ready.get('preflight') != 'tmux-source-and-render-passed'
    ):
        raise RuntimeError('Prepared terminal extension differs from the checked runtime')
    return ready


def source_manifest():
    return {
        'version': POLICY['version'],
        'scope': 'merged tmux PTY per pane, including echoes and prompts',
        'completeness_scope': 'from attachment after shell setup through the observed export fence',
        'action_mapping': 'pane association; concurrent and background output can share a stream',
        'model_visible': False,
        'storage': 'prefix',
        'bytes_per_pane': POLICY['source_bytes_per_pane'],
        'max_panes': POLICY['source_max_panes'],
        'complete': False,
        'panes': [],
        'actions': [],
        'omissions': [],
    }


def export_pane(output, name, raw, status, secrets, stopped):
    final = status.get('drained') is True
    stored = status.get('stored_bytes')
    observed = status.get('observed_bytes')
    omitted = status.get('omitted_bytes')
    source_hash = status.get('observed_sha256')
    valid = (
        type(stored) is int
        and stored == len(raw)
        and type(observed) is int
        and observed >= stored
        and omitted == observed - stored
        and isinstance(source_hash, str)
        and bool(re.fullmatch('[a-f0-9]{64}', source_hash))
        and (omitted or digest(raw) == source_hash)
    )
    # Replace in bytes to preserve ANSI, invalid UTF-8 and original offsets.
    # Mask a cut-off secret prefix as well when the stored prefix is incomplete.
    complete = bool(stopped and valid and final and status.get('fenced') is True and not omitted)
    clean = bytearray(raw)
    for value in {secret.encode() for secret in secrets if secret}:
        start = raw.find(value)
        while start >= 0:
            clean[start:start + len(value)] = b'*' * len(value)
            start = raw.find(value, start + 1)
        if not complete:
            for n in range(min(len(value) - 1, len(raw)), 0, -1):
                if raw.endswith(value[:n]):
                    clean[-n:] = b'*' * n
                    break
    target = output / 'terminal-source' / (name + '.pty')
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(clean)
    return {
        'pane': name,
        'path': target.relative_to(output).as_posix(),
        'stored_bytes': len(raw),
        'sha256': digest(clean),
        'stored_sha256_before_redaction': digest(raw),
        'redacted': clean != raw,
        'observed_bytes': observed if valid and final else None,
        'observed_sha256': source_hash if valid and final else None,
        'omitted_bytes': omitted if valid and final else None,
        'omitted_source_range': [stored, observed] if valid and final and omitted else None,
        'source_complete': complete,
        'drained': bool(valid and final),
        'verified_cut': bool(valid and final and status.get('fenced') is True),
    }


def archive_source(container_id, output, secrets, stopped):
    result = source_manifest()
    if not stopped:
        result['omissions'].append('execution_not_verified_stopped')
        return result
    try:
        subprocess.run(
            [
                'docker',
                'exec',
                container_id,
                '/opt/miniconda3/bin/python',
                '-I',
                '/opt/eval-hooks/pty_capture.py',
                'finish',
                SOURCE,
            ],
            check=True,
            capture_output=True,
            timeout=6,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        result['omissions'].append('unverified_drain:' + type(exc).__name__)
    files = {}
    proc = subprocess.Popen(
        ['docker', 'cp', f'{container_id}:{SOURCE}', '-'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    timer = threading.Timer(8, proc.kill)
    timer.start()
    try:
        with tarfile.open(fileobj=proc.stdout, mode='r|') as stream:
            for i, entry in enumerate(stream):
                if i > 6 * POLICY['source_max_panes'] + 6:
                    raise ValueError('Too many source archive entries')
                parts = PurePosixPath(entry.name).parts
                if not parts or parts[0] != SOURCE.rsplit('/', 1)[1] or '..' in parts:
                    raise ValueError('Unexpected source archive member')
                if entry.isdir():
                    continue
                key = '/'.join(parts[1:])
                if key.startswith('pane-') and (
                    len(parts) != 3
                    or not re.fullmatch(r'pane-[0-9]{4}', parts[1])
                    or not 1 <= int(parts[1][5:]) <= POLICY['source_max_panes']
                ):
                    raise ValueError('Invalid source pane index')
                if key == 'actions.jsonl':
                    cap = POLICY['source_max_actions'] * 3400
                elif key == 'ready.json' or re.fullmatch(r'pane-[0-9]{4}/(state|pane).json', key):
                    cap = 4096
                elif re.fullmatch(r'pane-[0-9]{4}/stream\.pty', key):
                    cap = POLICY['source_bytes_per_pane']
                else:
                    raise ValueError('Unexpected source archive member')
                if not entry.isfile() or not 0 <= entry.size <= cap or key in files:
                    raise ValueError('Invalid source archive member')
                files[key] = stream.extractfile(entry).read()
    except (OSError, tarfile.TarError, ValueError) as exc:
        result['omissions'].append('partial_archive:' + type(exc).__name__)
    finally:
        proc.stdout.close()
        if proc.wait(timeout=10):
            result['omissions'].append('docker_copy_failed')
        timer.cancel()
    names = sorted({key.split('/')[0] for key in files if key.startswith('pane-')})
    if len(names) > POLICY['source_max_panes']:
        raise ValueError('Source pane count exceeds configured limit')
    for name in names:
        try:
            raw = files[name + '/stream.pty']
            status = json.loads(files.get(name + '/state.json', b'{}'))
            result['panes'].append(export_pane(output, name, raw, status, secrets, stopped))
        except (KeyError, ValueError, TypeError, AttributeError):
            result['omissions'].append('invalid_or_missing_stream:' + name)
    for line in files.get('actions.jsonl', b'').splitlines():
        try:
            action = json.loads(line)
            if (
                set(action) != {'pane', 'action_id', 'tool_call_id'}
                or action['pane'] not in names
                or any(not isinstance(v, str) or not v or len(v.encode()) > 256 for v in action.values())
                or len(result['actions']) >= POLICY['source_max_actions']
            ):
                raise ValueError('Invalid action index')
            result['actions'].append(action)
        except (ValueError, TypeError, AttributeError):
            result['omissions'].append('invalid_action_index')
            break
    if 'ready.json' not in files or (names and not result['actions']):
        result['omissions'].append('missing_source_index')
    result['complete'] = not result['omissions'] and all(p['source_complete'] for p in result['panes'])
    return result

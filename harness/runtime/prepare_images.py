"""Prepare one registry-pinned image within one wall-clock deadline.

This module never starts an Agent, pulls an unpinned image, or retries a whole
preparation. Existing caches are read-only; new blobs live in .cache/harness-images.
Run in the main thread on POSIX so the deadline also interrupts stalled I/O.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
from http.client import IncompleteRead
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import tarfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

from harness.common.paths import ROOT

CHUNK_BYTES = 16 * 1024 * 1024
ARCHIVE_REPORT_GLOB = 'outputs/*/recovery-*/oci-{instance_id}-download*.json'
APT_MIRROR = 'https://mirrors.aliyun.com/ubuntu/'
DEFAULT_IMAGE_PROXY = 'http://127.0.0.1:7890'
AGENT_PLATFORM = 'linux/amd64'
AGENT_RECIPE_VERSION = 'agent-image-recipe-v2'
PRIMARY_CONTEXT = Path('docker/swebench-agent')
BINARY_CONTEXT = Path('.cache/agent-binary-context')
BINARY_PATH = Path('usr/local/bin/openhands-agent-server')
BINARY_MODE = 0o755
RECIPE_LABEL = 'org.coding-agent-eval.build-recipe-sha256'
MIRROR_LABEL = 'org.coding-agent-eval.apt-mirror'


class PreparationTimeout(TimeoutError):
    """The complete image-preparation budget, not one request budget, expired."""


class PreparationTerminated(KeyboardInterrupt):
    """An external SIGTERM requests cleanup before the helper exits."""


class AptFetchError(RuntimeError):
    def __init__(self, kind):
        self.kind = kind
        super().__init__('APT fetch failed: ' + kind)


class Budget:
    def __init__(self, seconds):
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError('Preparation timeout must be a positive finite duration')
        self.started = time.monotonic()
        self.deadline = self.started + seconds
        self.progress = {'stage': 'starting', 'bytes': 0}

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise PreparationTimeout('Image preparation deadline exceeded')
        return remaining

    def emit(self):
        print(json.dumps({'image_preparation': self.progress,
                          'elapsed_seconds': round(time.monotonic() - self.started, 2)}), flush=True)


@contextmanager
def wall_deadline(budget):
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, 'setitimer'):
        raise RuntimeError('Bounded image preparation requires the POSIX main thread; use its CLI')
    previous = signal.getsignal(signal.SIGALRM)
    previous_term = signal.getsignal(signal.SIGTERM)
    if signal.getitimer(signal.ITIMER_REAL)[0]:
        raise RuntimeError('Cannot replace an existing process alarm')
    def expire(signum, frame):
        raise PreparationTimeout('Image preparation deadline exceeded')
    def terminate(signum, frame):
        raise PreparationTerminated('Image preparation received SIGTERM')
    signal.signal(signal.SIGALRM, expire)
    signal.signal(signal.SIGTERM, terminate)
    signal.setitimer(signal.ITIMER_REAL, budget.remaining())
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        signal.signal(signal.SIGTERM, previous_term)


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def save(path, value):
    path = Path(path)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temp.replace(path)


def digest(path, budget):
    value = hashlib.sha256()
    path = Path(path)
    if path.is_symlink():
        raise ValueError('Image artifacts must not be symlinks')
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b''):
            budget.remaining()
            value.update(chunk)
    return 'sha256:' + value.hexdigest()


def _descriptor(item):
    if (not isinstance(item, dict) or not re.fullmatch(r'sha256:[0-9a-f]{64}', item.get('digest', ''))
            or type(item.get('size')) is not int or item['size'] < 0):
        raise ValueError('Invalid content-addressed image descriptor')


def load_record(registry_path, instance_id):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', instance_id):
        raise ValueError('Invalid instance identifier')
    raw_registry = Path(registry_path).read_bytes()
    rows = json.loads(raw_registry)['instances']
    matches = [row for row in rows if row.get('instance_id') == instance_id]
    if len(matches) != 1:
        raise ValueError('Instance must occur exactly once in the pinned registry')
    record = matches[0]
    descriptor = record['amd64_manifest']
    _descriptor(descriptor)
    raw = descriptor['raw_json'].encode()
    repository = 'swebench/sweb.eval.x86_64.' + instance_id.replace('__', '_1776_')
    tag = 'docker.io/' + repository + ':latest'
    if (record.get('status') != 'resolved' or record.get('repository') != repository
            or record.get('tag_ref') != tag or record.get('pinned_ref') != tag + '@' + descriptor['digest']
            or len(raw) != descriptor['size']
            or 'sha256:' + hashlib.sha256(raw).hexdigest() != descriptor['digest']):
        raise ValueError('Registry manifest or pinned repository integrity mismatch')
    manifest = json.loads(raw)
    if manifest.get('schemaVersion') != 2 or not isinstance(manifest.get('layers'), list):
        raise ValueError('Expected an OCI/Docker schema-2 image manifest')
    for item in [manifest['config'], *manifest['layers']]:
        _descriptor(item)
    config = record['image_config']
    if (config.get('digest') != manifest['config']['digest'] or config.get('size') != manifest['config']['size']
            or config.get('architecture') != 'amd64' or config.get('os') != 'linux'
            or not isinstance(config.get('rootfs_diff_ids'), list)):
        raise ValueError('Registry config is not the pinned linux/amd64 image')
    return record, manifest, hashlib.sha256(raw_registry).hexdigest()


def verify_official(record, image):
    layers = ((image or {}).get('RootFS') or {}).get('Layers')
    if (not image or image.get('Architecture') != 'amd64' or image.get('Os') != 'linux'
            or (image.get('Descriptor') or {}).get('digest') != record['amd64_manifest']['digest']
            or not isinstance(layers, list)):
        raise ValueError('Docker official image differs from pinned descriptor or RootFS')
    # The bounded registry always includes independently pinned RootFS metadata.
    # For older manifest-only records, use layers from the verified digest.
    if 'image_config' in record and layers != (record['image_config'] or {}).get('rootfs_diff_ids'):
        raise ValueError('Docker official image differs from pinned descriptor or RootFS')
    return layers


def _image_id_valid(value):
    return isinstance(value, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', value) is not None


def verify_agent(base_layers, image):
    layers = ((image or {}).get('RootFS') or {}).get('Layers')
    if (not image or image.get('Architecture') != 'amd64' or image.get('Os') != 'linux'
            or not _image_id_valid(image.get('Id'))
            or not isinstance(layers, list) or layers[:len(base_layers)] != base_layers
            or any(item.lower().startswith(('http_proxy=', 'https_proxy=', 'all_proxy='))
                   for item in (image.get('Config') or {}).get('Env') or [])):
        raise ValueError('Agent image ID/base/architecture/proxy environment is invalid')


def image_summary(image):
    return {key: image[key] for key in ('Id', 'Architecture', 'Os', 'Created', 'Descriptor', 'RootFS') if key in image}


def _recipe_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _primary_context_hash(budget):
    context = ROOT / PRIMARY_CONTEXT
    if context.is_symlink() or not (context / 'Dockerfile').is_file():
        raise ValueError('Agent build context must contain a regular Dockerfile')
    entries = []
    for path in sorted(context.rglob('*')):
        budget.remaining()
        name, mode = path.relative_to(context).as_posix(), path.lstat().st_mode
        if stat.S_ISREG(mode):
            entries.append((name, stat.S_IMODE(mode), digest(path, budget)))
        elif stat.S_ISDIR(mode):
            entries.append((name + '/', stat.S_IMODE(mode), None))
        else:
            raise ValueError('Agent build context contains a symlink or special file')
    return _recipe_hash(entries)


def _proxy_port(proxy_url):
    parsed = urlsplit(proxy_url)
    if (parsed.scheme != 'http' or parsed.hostname not in ('localhost', '127.0.0.1') or parsed.username
            or parsed.password or parsed.path or parsed.query or parsed.fragment or not parsed.port):
        raise ValueError('Image preparation requires a credential-free local HTTP proxy with a port')
    return parsed.port


def agent_recipe(record, apt_mirror, budget, *, platform=AGENT_PLATFORM, proxy_url=None):
    if apt_mirror not in (None, APT_MIRROR):
        raise ValueError('Unsupported APT mirror')
    binary = json.loads((ROOT / 'config/swebench-agent-binary.json').read_text())['binary_sha256']
    if not re.fullmatch(r'[0-9a-f]{64}', binary):
        raise ValueError('Invalid pinned Agent binary SHA-256')
    docker_proxy = f'http://host.docker.internal:{_proxy_port(proxy_url)}' if proxy_url else ''
    proxies = {'HTTP_PROXY': docker_proxy, 'HTTPS_PROXY': docker_proxy,
               'NO_PROXY': 'localhost,127.0.0.1,host.docker.internal' if docker_proxy else '',
               'ALL_PROXY': '', 'FTP_PROXY': ''}
    # Explicit values keep Docker client proxy defaults from becoming hidden build inputs.
    build_args = {'TASK_IMAGE': record['pinned_ref'], 'APT_MIRROR': apt_mirror or '',
                  **proxies, **{key.lower(): value for key, value in proxies.items()}}
    fields = {'version': AGENT_RECIPE_VERSION, 'official_image': record['pinned_ref'], 'platform': platform,
              'dockerfile_sha256': digest(ROOT / PRIMARY_CONTEXT / 'Dockerfile', budget),
              'binary_sha256': binary, 'apt_mirror': apt_mirror or '',
              'primary_context_sha256': _primary_context_hash(budget),
              'agent_context_sha256': _recipe_hash([(BINARY_PATH.as_posix(), BINARY_MODE, 'sha256:' + binary)]),
              'build_args': build_args}
    return dict(fields, sha256=_recipe_hash(fields))


def agent_image_tag(record, recipe):
    return 'coding-agent-eval/gold30-' + record['instance_id'].lower().replace('__', '-') + ':recipe-' + recipe['sha256']


def task_image_recipe(cfg):
    recipe = cfg.get('agent_build_recipe')
    if recipe is None and not cfg['agent_image_tag'].rsplit(':', 1)[-1].startswith('recipe-'):
        return None
    if (not isinstance(recipe, dict) or recipe.get('version') != AGENT_RECIPE_VERSION
            or recipe.get('sha256') != _recipe_hash({k: v for k, v in recipe.items() if k != 'sha256'})
            or recipe.get('official_image') != cfg['official_image'] or recipe.get('platform') != cfg['platform']
            or recipe.get('binary_sha256') != cfg['agent_binary_sha256']
            or cfg['agent_image_tag'] != agent_image_tag(cfg, recipe)):
        raise ValueError('Task config has an invalid Agent image recipe')
    return recipe


def prepared_agent_id(images, cfg, recipe):
    if (not isinstance(images, dict)
            or images.get('pinned_ref') != cfg['official_image']
            or images.get('agent_image_tag') != cfg['agent_image_tag']
            or images.get('build_recipe') != recipe
            or not isinstance(images.get('agent'), dict)
            or not _image_id_valid(images['agent'].get('Id'))):
        raise ValueError('Agent image preparation record does not match the task recipe or lacks a valid image ID')
    return images['agent']['Id']


def recipe_matches(image, recipe):
    labels = (image.get('Config') or {}).get('Labels') or {}
    return labels.get(RECIPE_LABEL) == recipe['sha256'] and labels.get(MIRROR_LABEL) == recipe['apt_mirror']


def verify_recipe_agent(base_layers, image, recipe, expected_id=None):
    verify_agent(base_layers, image)
    if not recipe_matches(image, recipe):
        raise ValueError('Agent image recipe/mirror labels differ from the immutable tag')
    if expected_id and image['Id'] != expected_id:
        raise ValueError('Agent image ID differs from the recorded preparation')


@contextmanager
def _preparation_lock(path, conflict):
    with path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(conflict) from None
        yield


@contextmanager
def image_output_lock(output):
    output = Path(output).resolve()
    if output.is_relative_to(ROOT / 'data'):
        raise ValueError('Image preparation cannot write inside datasets')
    output.mkdir(parents=True, exist_ok=True)
    with _preparation_lock(output / '.image-preparation.lock', 'Another preparation owns this output directory'):
        yield output


def agent_build_lock(recipe):
    locks = ROOT / '.cache/harness-images/locks'
    locks.mkdir(parents=True, exist_ok=True)
    return _preparation_lock(locks / (recipe['sha256'] + '.lock'), 'Another preparation owns this Agent image recipe')


def agent_build_command(recipe, tag, metadata, budget):
    binary = ROOT / BINARY_CONTEXT / BINARY_PATH
    if (not binary.is_file() or stat.S_IMODE(binary.stat().st_mode) != BINARY_MODE
            or digest(binary, budget) != 'sha256:' + recipe['binary_sha256']):
        raise ValueError('Local OpenHands binary differs from the pinned executable build input')
    if _primary_context_hash(budget) != recipe['primary_context_sha256']:
        raise ValueError('Agent build context changed after recipe calculation')
    args = ['docker', 'build', '--progress=plain', '--platform', recipe['platform'],
            '--build-context', f'agent={BINARY_CONTEXT}']
    for name, value in dict(recipe['build_args'], HARNESS_RECIPE_SHA256=recipe['sha256']).items():
        args.extend(('--build-arg', f'{name}={value}'))
    return [*args, '--metadata-file', str(metadata), '-t', tag, str(PRIMARY_CONTEXT)]


class AptFailureDetector:
    """Recognize only APT fetch diagnostics, including BuildKit's two-line Err format."""
    def __init__(self):
        self.pending_step = None

    def feed(self, line):
        prefix = re.match(r'^(#\d+)\s+\d+(?:\.\d+)?\s+(.*)$', line.strip())
        step, text = (prefix[1], prefix[2].strip()) if prefix else ('apt', line.strip())
        fetch = re.match(r'^(?:Err:\d+|[EW]: Failed to fetch)\s+https?://\S+(.*)$', text)
        if fetch:
            self.pending_step = step
            detail = fetch[1]
        elif self.pending_step == step:
            detail = text
            self.pending_step = None
        else:
            return None
        if re.search(r'\b502\s+Bad Gateway\b', detail, re.I):
            return 'http_502'
        if re.search(r'\b503\s+Service Unavailable\b', detail, re.I):
            return 'http_503'
        if re.search(r'\b(?:Temporary failure resolving|Could not resolve)\b', detail, re.I):
            return 'dns'
        if re.search(r'\b(?:Could not handshake|Certificate verification failed|TLS connection|SSL connection)\b', detail, re.I):
            return 'tls'
        if re.search(r'\b(?:Could not connect|Connection timed out|Connection failed)\b', detail, re.I):
            return 'connection'
        return None


def _cancel_group(process):
    """The build client owns a fresh process group; never signal a parent/shared group."""
    result = {'process_group': process.pid, 'term_sent': False, 'kill_sent': False}
    try:
        os.killpg(process.pid, signal.SIGTERM)
        result['term_sent'] = True
    except ProcessLookupError:
        pass
    limit = time.monotonic() + 1
    while time.monotonic() < limit:
        process.poll()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break
        except PermissionError:
            # macOS can briefly report EPERM while a signalled child is exiting.
            # Treat this as still present, poll/reap it, and keep the bounded wait.
            pass
        time.sleep(.05)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
            result['kill_sent'] = True
        except ProcessLookupError:
            pass
    process.wait(timeout=1)
    try:
        os.killpg(process.pid, 0)
        result['group_absent'] = False
    except ProcessLookupError:
        result['group_absent'] = True
    except PermissionError:
        result['group_absent'] = False
    return result


@contextmanager
def _cleanup_signals(error):
    """Defer process-wide control signals until bounded child cleanup completes.

    Blocking only the main thread is insufficient when the heartbeat can receive
    the signal: Python still runs that signal's handler on the main thread.
    """
    watched = (signal.SIGALRM, signal.SIGINT, signal.SIGTERM)
    previous = {item: signal.getsignal(item) for item in watched}
    pending = []
    def defer(signum, frame):
        if signum not in pending:
            pending.append(signum)
    for item in watched:
        signal.signal(item, defer)
    remaining, interval = signal.setitimer(signal.ITIMER_REAL, 0)
    started = time.monotonic()
    try:
        yield pending
    finally:
        elapsed = time.monotonic() - started
        for item, handler in previous.items():
            signal.signal(item, handler)
        if error is not None:
            # The original failure remains authoritative; record later stop
            # requests instead of letting them replace it or interrupt reaping.
            error.deferred_signals = [signal.Signals(item).name for item in pending]
        else:
            if remaining:
                if remaining <= elapsed:
                    pending.append(signal.SIGALRM)
                else:
                    signal.setitimer(signal.ITIMER_REAL, remaining - elapsed, interval)
            for item in pending:
                handler = previous[item]
                if callable(handler):
                    handler(item, None)
                elif handler == signal.SIG_DFL:
                    signal.raise_signal(item)


def run_build(args, budget, log):
    """Stop a failed APT fetch immediately; always cancel owned children on interruption."""
    budget.remaining()
    process = subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    error, detector, pending = None, AptFailureDetector(), b''
    with Path(log).open('ab') as stream, selectors.DefaultSelector() as watcher:
        stream.write((json.dumps({'started_at': now(), 'command': args, 'process_group': process.pid}) + '\n').encode())
        stream.flush()
        try:
            watcher.register(process.stdout, selectors.EVENT_READ)
            reading = True
            while reading or process.poll() is None:
                ready = watcher.select(min(.25, budget.remaining()))
                if not ready:
                    continue
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    watcher.unregister(process.stdout)
                    reading = False
                    continue
                stream.write(chunk)
                stream.flush()
                pending += chunk
                lines = pending.split(b'\n')
                pending = lines.pop()
                for line in lines:
                    kind = detector.feed(line.decode('utf-8', errors='replace'))
                    if kind:
                        raise AptFetchError(kind)
                if len(pending) > 1_000_000:
                    pending = b''  # An unbounded non-APT log line is not a fetch diagnostic.
            if pending:
                kind = detector.feed(pending.decode('utf-8', errors='replace'))
                if kind:
                    raise AptFetchError(kind)
            return subprocess.CompletedProcess(args, process.wait(timeout=budget.remaining()))
        except BaseException as exc:
            error = exc
            raise
        finally:
            with _cleanup_signals(error):
                if error is not None or process.poll() is None:
                    cleanup = _cancel_group(process)
                    stream.write((json.dumps({'owned_process_cleanup': cleanup}) + '\n').encode())
                    stream.flush()
                    if error is not None:
                        error.owned_process_cleanup = cleanup
                process.stdout.close()


def run_command(args, budget, log=None, *, capture=False):
    """A child can use only the remaining total budget; a timeout is never retried."""
    options = {'cwd': ROOT, 'stdin': subprocess.DEVNULL, 'text': True, 'timeout': budget.remaining()}
    if capture:
        result = subprocess.run(args, capture_output=True, **options)
    else:
        with Path(log).open('a') as stream:
            stream.write(json.dumps({'started_at': now(), 'command': args}) + '\n')
            stream.flush()
            result = subprocess.run(args, stdout=stream, stderr=subprocess.STDOUT, **options)
    budget.remaining()
    return result


def inspect_image(reference, budget):
    result = run_command(['docker', 'image', 'inspect', reference], budget, capture=True)
    if result.returncode:
        if 'No such image' in result.stderr:
            return None
        raise RuntimeError('Docker image inspection failed; stop preparation')
    return json.loads(result.stdout)[0]


def reuse_blob(destination, item, directories, budget):
    if destination.exists():
        if destination.stat().st_size != item['size'] or digest(destination, budget) != item['digest']:
            raise ValueError('Existing destination blob is corrupt; refusing to replace it')
        return destination
    for directory in directories:
        source = Path(directory) / item['digest'][7:]
        if not source.exists():
            continue
        if source.stat().st_size != item['size'] or digest(source, budget) != item['digest']:
            raise ValueError('Existing reusable blob failed checksum validation')
        os.link(source, destination)
        return source
    return None


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        if urlsplit(newurl).scheme != 'https':
            raise ValueError('Registry redirect must use HTTPS')
        redirected = super().redirect_request(request, fp, code, message, headers, newurl)
        if redirected is not None and urlsplit(request.full_url).netloc != urlsplit(newurl).netloc:
            redirected.remove_header('Authorization')
        return redirected


class _Response:
    def __init__(self, response):
        self.response, self.status_code, self.headers = response, response.status, response.headers

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.response.close()

    def raise_for_status(self):
        pass  # urllib raises HTTPError before constructing this wrapper.

    def iter_content(self, size):
        return iter(lambda: self.response.read(size), b'')


class _Session:
    def __init__(self, proxy_url):
        self.opener = build_opener(ProxyHandler({'http': proxy_url, 'https': proxy_url}), _Redirect())

    def get(self, url, *, headers=None, timeout=30):
        return _Response(self.opener.open(Request(url, headers=headers or {}), timeout=timeout))


def download_blob(session, repository, token, item, destination, budget, errors):
    partial = destination.with_suffix('.part')
    if partial.is_symlink() or (partial.exists() and partial.stat().st_size > item['size']):
        raise ValueError('Invalid partial blob; refusing to replace it')
    while not partial.exists() or partial.stat().st_size < item['size']:
        start = partial.stat().st_size if partial.exists() else 0
        end = min(start + CHUNK_BYTES, item['size']) - 1
        for attempt in (1, 2):
            budget.remaining()
            offset = partial.stat().st_size if partial.exists() else 0
            if offset > end:
                break
            try:
                headers = {'Authorization': 'Bearer ' + token(), 'Range': f'bytes={offset}-{end}'}
                with session.get(f'https://registry-1.docker.io/v2/{repository}/blobs/{item["digest"]}',
                                 headers=headers, timeout=min(30, budget.remaining())) as response:
                    response.raise_for_status()
                    if response.status_code == 206:
                        expected = f'bytes {offset}-{end}/{item["size"]}'
                        if response.headers.get('Content-Range') != expected:
                            raise ValueError('Registry returned an unexpected Content-Range')
                        length = end - offset + 1
                    elif response.status_code == 200 and offset == 0:
                        length = item['size']
                    else:
                        raise ValueError('Registry ignored a nonzero byte-range request')
                    count = 0
                    with partial.open('ab') as stream:
                        for chunk in response.iter_content(1024 * 1024):
                            budget.remaining()
                            count += len(chunk)
                            if count > length:
                                raise ValueError('Response exceeds the pinned blob/range size')
                            stream.write(chunk)
                            budget.progress['bytes'] += len(chunk)
                    if count != length:
                        raise URLError('Incomplete blob range')
                break
            except (URLError, ConnectionError, OSError, IncompleteRead) as exc:
                if isinstance(exc, PreparationTimeout):
                    raise
                code = exc.code if isinstance(exc, HTTPError) else None
                errors.append({'blob': item['digest'][7:19], 'attempt': attempt,
                               'error_type': type(exc).__name__, 'http_status': code, 'at': now()})
                retryable = code is None or code == 429 or 500 <= code < 600
                if attempt == 2 or not retryable:
                    raise
                time.sleep(min(.25, budget.remaining()))
    if partial.stat().st_size != item['size'] or digest(partial, budget) != item['digest']:
        raise ValueError('Downloaded blob checksum mismatch; not publishing it')
    partial.replace(destination)


def ready_archive(record, registry_sha, budget):
    for report_path in sorted(ROOT.glob(ARCHIVE_REPORT_GLOB.format(instance_id=record['instance_id'])), reverse=True):
        budget.remaining()
        report = json.loads(report_path.read_text())
        if (report.get('status') != 'ready_for_import' or report.get('instance_id') != record['instance_id']
                or report.get('registry_sha256') != registry_sha or report.get('pinned_ref') != record['pinned_ref']):
            continue
        path = Path(report['archive_path'])
        if not path.is_absolute() or not path.resolve().is_relative_to(ROOT / '.cache'):
            raise ValueError('Ready OCI archive must be inside the local cache')
        if path.stat().st_size != report['archive_bytes'] or digest(path, budget) != report['archive_sha256']:
            raise ValueError('Ready OCI archive checksum mismatch')
        return path, {'path': str(report_path), 'sha256': digest(report_path, budget),
                      'archive_sha256': report['archive_sha256']}
    return None, None


def build_archive(record, manifest, output, proxy_url, budget, audit):
    cache = ROOT / '.cache/harness-images/blobs/sha256'
    cache.mkdir(parents=True, exist_ok=True)
    reuse = sorted(ROOT.glob('.cache/oci*/blobs/sha256'))
    session = _Session(proxy_url)
    cached_token, refreshed = None, 0.0
    def token():
        nonlocal cached_token, refreshed
        if cached_token is None or time.monotonic() - refreshed > 120:
            url = 'https://auth.docker.io/token?' + urlencode({'service': 'registry.docker.io',
                   'scope': f'repository:{record["repository"]}:pull'})
            with session.get(url, timeout=min(15, budget.remaining())) as response:
                payload = b''.join(response.iter_content(65536))
            cached_token = json.loads(payload)['token']
            refreshed = time.monotonic()
        return cached_token
    paths = []
    for item in [*manifest['layers'], manifest['config']]:
        target = cache / item['digest'][7:]
        origin = reuse_blob(target, item, reuse, budget)
        if origin is None:
            download_blob(session, record['repository'], token, item, target, budget, audit['network_errors'])
        audit['blobs'].append({'digest': item['digest'], 'size': item['size'],
                               'origin': 'verified_cache' if origin else 'downloaded', 'path': str(target)})
        paths.append(target)
    config = json.loads(paths[-1].read_text())
    if (config.get('architecture') != 'amd64' or config.get('os') != 'linux'
            or config.get('rootfs', {}).get('diff_ids') != record['image_config']['rootfs_diff_ids']):
        raise ValueError('Downloaded config disagrees with the pinned registry metadata')
    layout = output / 'oci-layout.json'
    layout.write_text('{"imageLayoutVersion":"1.0.0"}\n')
    index = output / 'oci-index.json'
    descriptor = record['amd64_manifest']
    index.write_text(json.dumps({'schemaVersion': 2, 'manifests': [{
        'mediaType': manifest['mediaType'], 'digest': descriptor['digest'], 'size': descriptor['size'],
        'platform': {'os': 'linux', 'architecture': 'amd64'},
        'annotations': {'org.opencontainers.image.ref.name': record['tag_ref']}}]}) + '\n')
    manifest_path = output / 'oci-manifest.json'
    manifest_path.write_text(descriptor['raw_json'])
    archive = output / 'official.oci.tar'
    if archive.exists():
        raise FileExistsError('Refusing to replace an existing OCI archive')
    with tarfile.open(archive, 'w') as target:
        for path, name in [(layout, 'oci-layout'), (index, 'index.json'),
                           (manifest_path, 'blobs/sha256/' + descriptor['digest'][7:]),
                           *((p, 'blobs/sha256/' + p.name) for p in paths)]:
            budget.remaining()
            target.add(path, arcname=name, recursive=False)
    audit['archive_sha256'] = digest(archive, budget)
    return archive


def _cache_records(budget):
    result = run_command(['docker', 'buildx', 'du', '--format', 'json'], budget, capture=True)
    if result.returncode:
        raise RuntimeError('Cannot record build cache ownership')
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def prepare(registry_path, instance_id, output, proxy_url=DEFAULT_IMAGE_PROXY, timeout=600, *,
            apt_mirror=None, task_config_path=None):
    budget = Budget(timeout)
    _proxy_port(proxy_url)
    record, manifest, registry_sha = load_record(registry_path, instance_id)
    recipe = agent_recipe(record, apt_mirror, budget, proxy_url=proxy_url)
    if task_config_path is not None:
        task = json.loads(Path(task_config_path).read_text())
        if task['instance_id'] != instance_id or task_image_recipe(task) != recipe:
            raise ValueError('Task config differs from the requested Agent image recipe')
    with image_output_lock(output) as output:
        return _prepare_locked(record, manifest, registry_sha, output, proxy_url, timeout, budget, recipe)


def _prepare_locked(record, manifest, registry_sha, output, proxy_url, timeout, budget, recipe):
    instance_id = record['instance_id']
    agent_tag = agent_image_tag(record, recipe)
    cfg = {'official_image': record['pinned_ref'], 'agent_image_tag': agent_tag}
    number = 1
    while (output / f'image-preparation-{number:03}.json').exists():
        number += 1
    audit_path = output / f'image-preparation-{number:03}.json'
    audit = {'version': 'bounded-image-preparation-v2', 'instance_id': instance_id,
             'started_at': now(), 'status': 'preparing', 'timeout_seconds': timeout,
             'registry_sha256': registry_sha, 'pinned_ref': record['pinned_ref'],
             'proxy_url': proxy_url, 'network_errors': [], 'blobs': [], 'created_cache_ids': [],
             'build_recipe': recipe}
    images_path = output / 'images.json'
    expected_id = prepared_agent_id(json.loads(images_path.read_text()), cfg, recipe) if images_path.exists() else None
    def stage(name):
        budget.progress['stage'] = audit['stage'] = name
        save(audit_path, audit)
        budget.emit()
    stop = threading.Event()
    def heartbeat():
        while not stop.wait(5):
            budget.emit()
    ticker = threading.Thread(target=heartbeat, daemon=True)
    ticker.start()
    try:
        with wall_deadline(budget):
            stage('inspect_official')
            official = inspect_image(record['pinned_ref'], budget)
            if official is None:
                stage('prepare_archive')
                archive, previous = ready_archive(record, registry_sha, budget)
                if previous:
                    audit['reused_archive'] = previous
                else:
                    archive = build_archive(record, manifest, output, proxy_url, budget, audit)
                stage('import_archive')
                result = run_command(['docker', 'load', '--platform', 'linux/amd64', '-i', str(archive)],
                                     budget, output / 'image-import.log')
                if result.returncode:
                    raise RuntimeError('Docker OCI import failed')
                official = inspect_image(record['pinned_ref'], budget)
            base_layers = verify_official(record, official)
            with agent_build_lock(recipe):
                stage('inspect_agent')
                agent = inspect_image(agent_tag, budget)
                if agent is None and expected_id is None:
                    stage('build_agent')
                    args = agent_build_command(recipe, agent_tag, output / 'image-build-metadata.json', budget)
                    before = {row['ID'] for row in _cache_records(budget)}
                    audit['build_cache_before_ids'] = sorted(before)
                    save(audit_path, audit)
                    result = run_build(args, budget, output / 'image-build.log')
                    added = [row['ID'] for row in _cache_records(budget)
                             if row['ID'] not in before and row.get('Reclaimable') is True]
                    audit['created_cache_ids'] = sorted(added)
                    if result.returncode:
                        raise RuntimeError('Agent image build failed')
                    agent = inspect_image(agent_tag, budget)
                verify_recipe_agent(base_layers, agent, recipe, expected_id)
            budget.remaining()
            if expected_id is None:
                images = {'pinned_ref': record['pinned_ref'], 'official': image_summary(official),
                          'agent': image_summary(agent), 'agent_image_tag': agent_tag,
                          'build_recipe': recipe, 'created_cache_ids': audit['created_cache_ids']}
                save(images_path, images)
            audit.update(status='ready', official_image_id=official['Id'], agent_image_id=agent['Id'])
            stage('ready')
    except BaseException as exc:
        audit.update(status='needs_investigation', error_type=type(exc).__name__,
                     note='No automatic whole-task retry. Docker daemon completion may need inspection after interruption.')
        if isinstance(exc, AptFetchError):
            audit['apt_error_kind'] = exc.kind
        if hasattr(exc, 'owned_process_cleanup'):
            audit['owned_process_cleanup'] = exc.owned_process_cleanup
        if getattr(exc, 'deferred_signals', None):
            audit['deferred_signals'] = exc.deferred_signals
        raise
    finally:
        stop.set()
        ticker.join(timeout=.1)
        audit.update(finished_at=now(), elapsed_seconds=round(time.monotonic() - budget.started, 3),
                     transferred_bytes=budget.progress['bytes'])
        save(audit_path, audit)
    return audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry', required=True, type=Path)
    parser.add_argument('--instance-id', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--proxy-url', default=DEFAULT_IMAGE_PROXY)
    parser.add_argument('--timeout', type=float, default=600)
    parser.add_argument('--apt-mirror', choices=[APT_MIRROR])
    parser.add_argument('--task-config', type=Path)
    args = parser.parse_args()
    try:
        result = prepare(args.registry, args.instance_id, args.output, args.proxy_url, args.timeout,
                         apt_mirror=args.apt_mirror, task_config_path=args.task_config)
    except (Exception, KeyboardInterrupt) as exc:
        print(json.dumps({'status': 'needs_investigation', 'error_type': type(exc).__name__}), flush=True)
        return 1
    print(json.dumps({key: result[key] for key in ('instance_id', 'status', 'official_image_id', 'agent_image_id', 'elapsed_seconds')}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

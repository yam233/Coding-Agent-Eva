"""提供不可变、去重镜像内容的离线 OCI 冷存储。

导出完整索引，包括 BuildKit 证明材料。保存或加载时筛选平台会改变 containerd
镜像 ID，因此不允许这样做。本模块的任何函数都不会移除 Docker 镜像或调用远程镜像仓库。
"""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import shutil
import subprocess
import tarfile
import tempfile

from harness.common.paths import ROOT
from harness.runtime.prepare_images import (
    Budget, _cancel_group, _cleanup_signals, digest, inspect_image, now,
    run_command, save, stream_archive, wall_deadline,
)

INDEX_TYPES = {'application/vnd.oci.image.index.v1+json',
               'application/vnd.docker.distribution.manifest.list.v2+json'}
MANIFEST_TYPES = {'application/vnd.oci.image.manifest.v1+json',
                  'application/vnd.docker.distribution.manifest.v2+json'}
MAX_METADATA_BYTES = 16 * 1024 * 1024


def _reference(reference):
    if not isinstance(reference, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:@-]{0,1023}', reference):
        raise ValueError('镜像引用无效')
    return reference


def _restore_name(reference):
    name = _reference(reference).split('@', 1)[0]
    first = name.split('/', 1)[0]
    if '/' not in name or ('.' not in first and ':' not in first and first != 'localhost'):
        name = 'docker.io/' + name
    if name.startswith('docker.io/') and '/' not in name[len('docker.io/'):]:
        name = 'docker.io/library/' + name[len('docker.io/'):]
    if ':' not in name.rsplit('/', 1)[-1]:
        name += ':latest'
    return name


def _require_space(path, reserve, additional):
    if type(reserve) is not int or reserve < 0:
        raise ValueError('归档磁盘预留空间必须为非负整数')
    if shutil.disk_usage(path).free < reserve + additional:
        raise OSError('保留预留空间后，磁盘容量不足以创建冷存储归档')


def _safe_path(path):
    path = Path(path).absolute()
    if any(part.is_symlink() for part in [path, *path.parents]):
        raise ValueError('冷存储路径不能包含符号链接')
    return path


def record_path(reference, store):
    reference = _reference(reference)
    return _safe_path(store) / 'records' / (hashlib.sha256(reference.encode()).hexdigest() + '.json')


def _identity(image):
    if (not image or image.get('Architecture') != 'amd64' or image.get('Os') != 'linux'
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', image.get('Id', ''))
            or image.get('Descriptor', {}).get('digest') != image['Id']):
        raise ValueError('需要锁定的 linux/amd64 containerd 镜像身份标识')
    result = {key: image[key] for key in ('Id', 'Descriptor', 'Architecture', 'Os', 'RootFS')}
    result['config_sha256'] = hashlib.sha256(json.dumps(image.get('Config'), sort_keys=True).encode()).hexdigest()
    return result


@contextmanager
def _deadline(budget):
    # 镜像准备等调用方可能已经设置了更严格的进程定时信号。
    # 此处每个管道或命令也都使用本次操作自身的剩余预算。
    if signal.getitimer(signal.ITIMER_REAL)[0]:
        yield
    else:
        with wall_deadline(budget):
            yield


@contextmanager
def _store_lock(store):
    store = _safe_path(store)
    store.mkdir(parents=True, exist_ok=True)
    path = _safe_path(store / '.cold-store.lock')
    with path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('另一个冷存储归档操作正在占用该存储') from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _descriptor(value):
    if (not isinstance(value, dict) or not re.fullmatch(r'sha256:[0-9a-f]{64}', value.get('digest', ''))
            or type(value.get('size')) is not int or value['size'] < 0):
        raise ValueError('OCI 描述符无效')
    return value


def _blob_path(store, descriptor):
    _descriptor(descriptor)
    return _safe_path(Path(store) / 'blobs' / 'sha256' / descriptor['digest'][7:])


def _read_json(path):
    path = _safe_path(path)
    if path.stat().st_size > MAX_METADATA_BYTES:
        raise ValueError('OCI 元数据过大')
    return json.loads(path.read_bytes())


def _graph(index, store, budget):
    if not isinstance(index, dict) or index.get('schemaVersion') != 2 or not isinstance(index.get('manifests'), list):
        raise ValueError('OCI 索引无效')
    if len(index['manifests']) != 1:
        raise ValueError('归档必须恰好绑定一个镜像引用')
    found, visiting = {}, set()
    configs = []
    def visit(value):
        budget.remaining(); descriptor = _descriptor(value); key = descriptor['digest']
        if key in visiting:
            raise ValueError('OCI 描述符存在循环引用')
        if key in found:
            if found[key]['size'] != descriptor['size']:
                raise ValueError('OCI 描述符大小相互冲突')
            return
        if len(found) > 4096:
            raise ValueError('OCI 内容图超出归档限制')
        path = _blob_path(store, descriptor)
        if not path.exists():
            raise FileNotFoundError('冷存储归档中缺少 OCI blob')
        if not path.is_file():
            raise ValueError('冷存储归档 blob 必须是普通文件')
        if path.stat().st_size != descriptor['size'] or digest(path, budget) != key:
            raise ValueError('冷存储归档 blob 大小或摘要不匹配')
        found[key] = {'digest': key, 'size': descriptor['size'], 'mediaType': descriptor.get('mediaType', '')}
        kind = descriptor.get('mediaType')
        if kind in INDEX_TYPES | MANIFEST_TYPES:
            visiting.add(key)
            doc = _read_json(path)
            if doc.get('schemaVersion') != 2:
                raise ValueError('OCI manifest 结构无效')
            if kind in INDEX_TYPES:
                children = doc.get('manifests')
                if not isinstance(children, list) or not children:
                    raise ValueError('嵌套 OCI 索引无效')
            else:
                if not isinstance(doc.get('layers'), list):
                    raise ValueError('OCI manifest 的镜像层无效')
                children = [doc['config'], *doc['layers']]
                configs.append(doc['config'])
            for child in children:
                visit(child)
            visiting.remove(key)
    for root in index['manifests']:
        visit(root)
    return sorted(found.values(), key=lambda item: item['digest']), configs


def _validate_record(record, reference, store, budget):
    if (not isinstance(record, dict) or record.get('version') != 'oci-cold-image-v1'
            or record.get('reference') != reference or record.get('status') != 'verified'):
        raise ValueError('冷存储归档记录的身份标识不匹配')
    identity = record['identity']; roots = record['index']['manifests']
    if (len(roots) != 1 or roots[0]['digest'] != identity['Id']
            or identity['Descriptor']['digest'] != identity['Id']
            or identity.get('Architecture') != 'amd64' or identity.get('Os') != 'linux'):
        raise ValueError('OCI 根节点未保留原始镜像身份标识')
    if any(identity['Descriptor'].get(key) != roots[0].get(key) for key in ('digest', 'mediaType', 'size')):
        raise ValueError('归档描述符元数据与原始身份标识不一致')
    annotations = roots[0].get('annotations', {})
    restore_name = _restore_name(reference)
    original_annotations = identity['Descriptor'].get('annotations', {})
    if (original_annotations.get('io.containerd.image.name') not in (None, restore_name)
            or original_annotations.get('org.opencontainers.image.ref.name') not in
                (None, restore_name, restore_name.rsplit(':', 1)[-1])):
        raise ValueError('原始描述符的导入引用绑定不匹配')
    if annotations.get('org.opencontainers.image.ref.name') not in (restore_name, restore_name.rsplit(':', 1)[-1]):
        raise ValueError('冷存储归档的备选引用绑定不匹配')
    if annotations.get('io.containerd.image.name') != restore_name:
        raise ValueError('冷存储归档的导入引用绑定不匹配')
    if '@' in reference and reference.split('@', 1)[1] != identity['Id']:
        raise ValueError('锁定引用与归档身份标识不一致')
    graph, configs = _graph(record['index'], store, budget)
    if graph != record['blobs']:
        raise ValueError('归档内容图与已发布的 blob 清单不一致')
    matching = []
    for descriptor in configs:
        config = _read_json(_blob_path(store, descriptor))
        if config.get('architecture') == 'amd64' and config.get('os') == 'linux':
            matching.append(config)
    if (len(matching) != 1 or matching[0].get('rootfs', {}).get('diff_ids') != identity['RootFS']['Layers']):
        raise ValueError('归档配置与原始镜像 RootFS 不一致')
    if matching[0].get('rootfs', {}).get('type') != identity['RootFS'].get('Type'):
        raise ValueError('归档配置的 RootFS 类型与原始身份标识不一致')
    config_hash = hashlib.sha256(json.dumps(matching[0].get('config'), sort_keys=True).encode()).hexdigest()
    if config_hash != identity['config_sha256']:
        raise ValueError('归档镜像配置与检查到的配置不一致')
    return record


def _publish(record, store):
    path = record_path(record['reference'], store)
    _safe_path(path.parent).mkdir(parents=True, exist_ok=True)
    if path.exists():
        previous = _read_json(path)
        for key in ('version', 'reference', 'identity', 'index', 'blobs'):
            if previous.get(key) != record.get(key):
                raise ValueError('拒绝替换身份标识不同的冷存储归档')
        return previous
    fd, temporary = tempfile.mkstemp(prefix='record-', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(json.dumps(record, ensure_ascii=False, indent=2) + '\n')
            stream.flush(); os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return record


def _ingest_export(source, reference, image, store, budget, *, publish=True, min_free_bytes=0):
    """消费 Docker OCI 保存流；绝不解压任意 tar 路径。"""
    _reference(reference); identity = _identity(image); store = _safe_path(store)
    directory = _safe_path(store / 'blobs' / 'sha256'); directory.mkdir(parents=True, exist_ok=True)
    _require_space(directory, min_free_bytes, MAX_METADATA_BYTES)
    metadata = {}; seen = set(); stored_bytes = 0
    with tarfile.open(fileobj=source, mode='r|', bufsize=1024 * 1024) as archive:
        for member in archive:
            budget.remaining(); name = member.name
            if member.isdir() and name in ('blobs', 'blobs/sha256'):
                continue
            if not member.isfile() or name in seen:
                raise ValueError('OCI tar 成员不安全或重复')
            seen.add(name)
            is_blob = re.fullmatch(r'blobs/sha256/([0-9a-f]{64})', name)
            if not is_blob and name not in ('index.json', 'oci-layout', 'manifest.json', 'repositories'):
                raise ValueError('不支持此 OCI tar 成员')
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError('缺少 OCI 成员内容')
            if not is_blob:
                if member.size > MAX_METADATA_BYTES:
                    raise ValueError('OCI 元数据过大')
                data = stream.read()
                if len(data) != member.size:
                    raise ValueError('OCI 元数据成员不完整')
                metadata[name] = json.loads(data)
                continue
            target = _safe_path(directory / is_blob[1]); existing = target.exists()
            fd = temporary = None
            value = hashlib.sha256(); count = 0
            if not existing:
                fd, temporary = tempfile.mkstemp(prefix='incoming-', suffix='.part', dir=directory)
            try:
                target_stream = os.fdopen(fd, 'wb') if fd is not None else None
                try:
                    while True:
                        budget.remaining(); chunk = stream.read(4 * 1024 * 1024)
                        if not chunk: break
                        count += len(chunk); value.update(chunk)
                        if target_stream is not None:
                            _require_space(directory, min_free_bytes, len(chunk) + MAX_METADATA_BYTES)
                            target_stream.write(chunk)
                    if count != member.size or value.hexdigest() != is_blob[1]:
                        raise ValueError('导出的 OCI blob 摘要不匹配')
                    if target_stream is not None:
                        target_stream.flush(); os.fsync(target_stream.fileno())
                finally:
                    if target_stream is not None: target_stream.close()
                if existing:
                    if target.stat().st_size != count or digest(target, budget) != 'sha256:' + is_blob[1]:
                        raise ValueError('已有冷存储 blob 摘要不匹配；拒绝替换')
                else:
                    try:
                        os.link(temporary, target); stored_bytes += count
                    except FileExistsError:
                        if digest(target, budget) != 'sha256:' + is_blob[1]:
                            raise ValueError('并发写入的冷存储 blob 摘要不匹配')
            finally:
                if temporary is not None: Path(temporary).unlink(missing_ok=True)
    if metadata.get('oci-layout') != {'imageLayoutVersion': '1.0.0'} or 'index.json' not in metadata:
        raise ValueError('OCI 导出元数据不完整')
    index = metadata['index.json']; graph, _ = _graph(index, store, budget)
    root = index['manifests'][0]
    annotations = root.setdefault('annotations', {})
    exported_name = annotations.get('io.containerd.image.name')
    if exported_name is not None and exported_name != _restore_name(reference):
        raise ValueError('导出的镜像引用与请求的引用不一致')
    annotations['io.containerd.image.name'] = _restore_name(reference)
    annotations.setdefault('org.opencontainers.image.ref.name', _restore_name(reference))
    record = {'version': 'oci-cold-image-v1', 'status': 'verified', 'reference': reference,
              'archived_at': now(), 'identity': identity, 'index': index, 'blobs': graph,
              'new_blob_bytes': stored_bytes, 'image_size_bytes': image.get('Size')}
    _validate_record(record, reference, store, budget)
    _require_space(directory, min_free_bytes, MAX_METADATA_BYTES)
    return _publish(record, store) if publish else record


class _PipeReader:
    """有界、非阻塞的 stdout 读取器，同时排空 stderr。"""
    def __init__(self, process, budget):
        self.process = process; self.budget = budget; self.output_bytes = 0
        self.watcher = selectors.DefaultSelector(); self.open_streams = {process.stdout, process.stderr}
        for stream in self.open_streams:
            os.set_blocking(stream.fileno(), False); self.watcher.register(stream, selectors.EVENT_READ)
        self.buffer = bytearray()

    def read(self, size=-1):
        if size < 0: size = 1024 * 1024
        while len(self.buffer) < size and self.process.stdout in self.open_streams:
            self.budget.remaining()
            for key, _ in self.watcher.select(min(.25, self.budget.remaining())):
                chunk = os.read(key.fileobj.fileno(), 1024 * 1024)
                if not chunk:
                    self.watcher.unregister(key.fileobj); self.open_streams.remove(key.fileobj)
                elif key.fileobj is self.process.stdout:
                    self.buffer.extend(chunk)
                else:
                    self.output_bytes += len(chunk)  # 绝不发布可能包含敏感信息的 stderr。
        data = bytes(self.buffer[:size]); del self.buffer[:size]; return data

    def finish(self):
        while self.open_streams or self.process.poll() is None:
            self.read(1024 * 1024)
            if self.process.stdout not in self.open_streams:
                for key, _ in self.watcher.select(min(.25, self.budget.remaining())):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    self.output_bytes += len(chunk)
                    if not chunk:
                        self.watcher.unregister(key.fileobj); self.open_streams.remove(key.fileobj)
        if self.process.wait(timeout=self.budget.remaining()):
            raise RuntimeError('Docker 镜像导出失败')

    def close(self):
        self.watcher.close()


def _verify(reference, store, budget):
    path = record_path(reference, store)
    record = _validate_record(_read_json(path), reference, store, budget)
    return dict(record, record_path=str(path))


def verify_archive(reference, store, timeout=300):
    """重新计算每个被引用 blob 的哈希，不信任先前写入的就绪标记。"""
    budget = Budget(timeout)
    with _deadline(budget):
        return _verify(reference, store, budget)


def _seed_root_manifest(raw, image, store, budget, min_free_bytes):
    """仅发布精确锁定的元数据；绝不替换已有损坏内容。"""
    if raw is None:
        return 0
    if isinstance(raw, str):
        raw = raw.encode()
    if not isinstance(raw, bytes) or len(raw) > MAX_METADATA_BYTES:
        raise ValueError('根 manifest 必须为大小受限的 JSON 字节串或文本')
    descriptor = _descriptor(image['Descriptor'])
    if (descriptor.get('mediaType') not in INDEX_TYPES | MANIFEST_TYPES
            or len(raw) != descriptor['size']
            or 'sha256:' + hashlib.sha256(raw).hexdigest() != descriptor['digest']):
        raise ValueError('锁定的根 manifest 大小或摘要不匹配')
    target = _blob_path(store, descriptor)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.stat().st_size != descriptor['size'] or digest(target, budget) != descriptor['digest']:
            raise ValueError('已有根 manifest 摘要不匹配；拒绝替换')
        return 0
    _require_space(target.parent, min_free_bytes, len(raw) + MAX_METADATA_BYTES)
    fd, temporary = tempfile.mkstemp(prefix='incoming-', suffix='.part', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            budget.remaining(); stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            if target.stat().st_size != len(raw) or digest(target, budget) != descriptor['digest']:
                raise ValueError('并发写入的根 manifest 摘要不匹配')
            return 0
        return len(raw)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _record_from_local_graph(reference, image, store, budget, new_blob_bytes=0):
    """识别先前下载或中断导出所保留的内容。"""
    identity = _identity(image)
    root = dict(identity['Descriptor'])
    root['annotations'] = dict(root.get('annotations', {}))
    root['annotations']['io.containerd.image.name'] = _restore_name(reference)
    root['annotations'].setdefault('org.opencontainers.image.ref.name', _restore_name(reference))
    index = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json', 'manifests': [root]}
    graph, _ = _graph(index, store, budget)
    record = {'version': 'oci-cold-image-v1', 'status': 'verified', 'reference': reference,
              'archived_at': now(), 'identity': identity, 'index': index, 'blobs': graph,
              'new_blob_bytes': new_blob_bytes, 'image_size_bytes': image.get('Size'),
              'archive_mode': 'verified_local_graph'}
    return _validate_record(record, reference, store, budget)


def archive_image(reference, store, output, timeout=300, *, min_free_bytes=0, root_manifest_bytes=None):
    """归档一个当前已安装镜像，不创建完整 tar 副本。"""
    budget = Budget(timeout); _reference(reference); output = _safe_path(output)
    output.mkdir(parents=True, exist_ok=True)
    audit = {'operation': 'archive_image', 'reference': reference, 'started_at': now(), 'status': 'starting'}
    audit_path = output / ('archive-' + hashlib.sha256(reference.encode()).hexdigest()[:16] + '.json')
    try:
        with _deadline(budget), _store_lock(store):
            _require_space(store, min_free_bytes, MAX_METADATA_BYTES)
            before = inspect_image(reference, budget)
            identity = _identity(before)
            seeded_bytes = _seed_root_manifest(root_manifest_bytes, before, store, budget, min_free_bytes)
            if record_path(reference, store).exists():
                result = _verify(reference, store, budget)
                if result['identity'] != identity:
                    raise ValueError('已安装镜像的身份标识与已有冷存储归档不一致')
                audit.update(status='verified', reused=True, record_path=result['record_path'])
                return result
            try:
                record = _record_from_local_graph(reference, before, store, budget, seeded_bytes)
            except FileNotFoundError:
                # 只有缺少数据时才允许导出。内容损坏、身份标识错误、
                # 路径无效或元数据格式错误必须继续作为硬失败处理。
                pass
            else:
                after = inspect_image(reference, budget)
                if _identity(after) != identity:
                    raise ValueError('镜像身份标识在本地归档校验期间发生变化')
                _require_space(store, min_free_bytes, MAX_METADATA_BYTES)
                _publish(record, store)
                result = dict(record, record_path=str(record_path(reference, store)))
                audit.update(status='verified', archive_mode='verified_local_graph',
                             new_blob_bytes=seeded_bytes, record_path=result['record_path'])
                return result
            process = subprocess.Popen(['docker', 'image', 'save', reference], cwd=ROOT,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True, bufsize=0)
            error = None; reader = _PipeReader(process, budget)
            try:
                record = _ingest_export(reader, reference, before, store, budget, publish=False,
                                        min_free_bytes=min_free_bytes)
                reader.finish()
                record['archive_mode'] = 'docker_export'
                record['new_blob_bytes'] += seeded_bytes
                after = inspect_image(reference, budget)
                if _identity(after) != identity:
                    raise ValueError('镜像身份标识在导出期间发生变化')
                _publish(record, store)
                result = dict(record, record_path=str(record_path(reference, store)))
                audit.update(status='verified', archive_mode='docker_export', new_blob_bytes=record['new_blob_bytes'],
                             record_path=result['record_path'], diagnostic_bytes=reader.output_bytes)
                return result
            except BaseException as exc:
                error = exc; raise
            finally:
                with _cleanup_signals(error):
                    if error is not None or process.poll() is None:
                        audit['owned_process_cleanup'] = _cancel_group(process)
                    reader.close(); process.stdout.close(); process.stderr.close()
    except BaseException as exc:
        audit.update(status='failed', error_type=type(exc).__name__)
        raise
    finally:
        audit['finished_at'] = now(); save(audit_path, audit)


def restore_image(reference, store, output, timeout=300):
    """导入完整校验的本地 OCI 内容图，并比对准确的原始 ID。"""
    budget = Budget(timeout); output = _safe_path(output); output.mkdir(parents=True, exist_ok=True)
    audit = {'operation': 'restore_image', 'reference': reference, 'started_at': now(), 'status': 'starting'}
    name = hashlib.sha256(reference.encode()).hexdigest()[:16]
    try:
        with _deadline(budget), _store_lock(store):
            record = _verify(reference, store, budget)
            current = inspect_image(reference, budget)
            if current is not None:
                if _identity(current) != record['identity']:
                    raise ValueError('已安装镜像的身份标识与冷存储归档冲突')
                audit.update(status='restored', reused_installed=True)
                return dict(record, status='restored', reused_installed=True)
            restore_name = _restore_name(reference)
            if restore_name != reference:
                alias = inspect_image(restore_name, budget)
                if alias is not None and _identity(alias) != record['identity']:
                    raise ValueError('恢复引用属于另一个已安装镜像的身份标识')
            layout = output / (name + '-oci-layout.json')
            index = output / (name + '-oci-index.json')
            layout.write_text('{"imageLayoutVersion":"1.0.0"}\n')
            # 保存或导出会添加传输注解，Docker load 会将其持久化到
            # Descriptor 中。此处改为逐字节恢复原始描述符。
            # 未命名描述符按摘要加载；只有校验完整原始身份标识后
            # 才绑定其标签。
            index.write_text(json.dumps({'schemaVersion': 2,
                'manifests': [record['identity']['Descriptor']]}) + '\n')
            members = [(layout, 'oci-layout'), (index, 'index.json')]
            members += [(_blob_path(store, d), 'blobs/sha256/' + d['digest'][7:]) for d in record['blobs']]
            stream_archive(members, ['docker', 'load'], budget, output / (name + '-restore.log'), audit)
            loaded = inspect_image(record['identity']['Id'], budget)
            if _identity(loaded) != record['identity']:
                raise ValueError('恢复后的镜像身份标识与原始冷存储归档不一致')
            current = inspect_image(reference, budget)
            if current is None:
                # 在赋予名称前立即复查目标；
                # 绝不覆盖另一个任务刚创建的引用。
                alias = inspect_image(restore_name, budget)
                if alias is not None and _identity(alias) != record['identity']:
                    raise ValueError('恢复引用属于另一个已安装镜像的身份标识')
                result = run_command(['docker', 'image', 'tag', record['identity']['Id'], restore_name],
                                     budget, output / (name + '-tag.log'))
                if result.returncode:
                    raise RuntimeError('无法绑定恢复后的镜像引用')
                current = inspect_image(reference, budget)
            if _identity(current) != record['identity']:
                raise ValueError('恢复后的引用身份标识与原始冷存储归档不一致')
            audit.update(status='restored', record_path=record['record_path'])
            return dict(record, status='restored', reused_installed=False)
    except BaseException as exc:
        audit.update(status='failed', error_type=type(exc).__name__)
        raise
    finally:
        audit['finished_at'] = now(); save(output / ('restore-' + name + '.json'), audit)

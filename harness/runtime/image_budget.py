"""根据经过完整测量和校验的 OCI 层估算本地镜像准入条件。

此处不修改 Docker，也不下载。仅在验证压缩摘要和展开后的 diff ID 后，
才在当前进程中缓存测量结果。持久化测量 JSON 是证据，不能作为未来准入的可信依据。
"""

import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import zlib

_DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
_CHUNK = 4 * 1024 * 1024
_GZIP_MEDIA = {'application/vnd.oci.image.layer.v1.tar+gzip',
               'application/vnd.docker.image.rootfs.diff.tar.gzip'}
_RAW_MEDIA = {'application/vnd.oci.image.layer.v1.tar',
              'application/vnd.docker.image.rootfs.diff.tar'}
_MEASUREMENTS = {}


def _descriptor(item):
    if (not isinstance(item, dict) or not _DIGEST.fullmatch(item.get('digest', ''))
            or type(item.get('size')) is not int or item['size'] < 0):
        raise ValueError('镜像描述符无效')


def _identifiers(values):
    result = set(values)
    if any(not isinstance(value, str) or not _DIGEST.fullmatch(value) for value in result):
        raise ValueError('镜像身份标识必须是完整的 sha256 摘要')
    return result


def _locate(item, directories):
    for directory in directories:
        path = directory / item['digest'][7:]
        if path.is_symlink():
            raise ValueError('缓存 blob 不能是符号链接')
        if path.exists():
            return path
    raise FileNotFoundError('缺少已校验的本地镜像 blob：' + item['digest'])


def _open_blob(path):
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError('缓存 blob 必须是普通文件')
    return os.fdopen(descriptor, 'rb')


def _fingerprint(stream):
    value = os.fstat(stream.fileno())
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _verify_bytes(stream, item):
    if _fingerprint(stream)[2] != item['size']:
        raise ValueError('缓存 blob 大小不匹配')
    digest = hashlib.sha256()
    for data in iter(lambda: stream.read(_CHUNK), b''):
        digest.update(data)
    if 'sha256:' + digest.hexdigest() != item['digest']:
        raise ValueError('缓存 blob 摘要不匹配')
    stream.seek(0)


def _measure(item, expected_diff_id, directories):
    path = _locate(item, directories)
    media = item.get('mediaType')
    if media not in _GZIP_MEDIA | _RAW_MEDIA:
        raise ValueError('不支持此 OCI 层压缩格式')
    with _open_blob(path) as stream:
        fingerprint = _fingerprint(stream)
        _verify_bytes(stream, item)
        key = item['digest'], item['size'], expected_diff_id, media
        memoized = key in _MEASUREMENTS
        if memoized:
            size = _MEASUREMENTS[key]
        else:
            content = gzip.GzipFile(fileobj=stream, mode='rb') if media in _GZIP_MEDIA else stream
            digest, size = hashlib.sha256(), 0
            try:
                for chunk in iter(lambda: content.read(_CHUNK), b''):
                    digest.update(chunk)
                    size += len(chunk)
            except (OSError, EOFError, zlib.error) as error:
                raise ValueError('压缩镜像层已损坏') from error
            finally:
                if content is not stream:
                    content.close()
            if 'sha256:' + digest.hexdigest() != expected_diff_id:
                raise ValueError('展开的镜像层与锁定的 diff ID 不一致')
        if _fingerprint(stream) != fingerprint:
            raise ValueError('缓存 blob 在测量期间发生变化')
    _MEASUREMENTS[key] = size
    return {'digest': item['digest'], 'diff_id': expected_diff_id, 'compressed_bytes': item['size'],
            'uncompressed_bytes': size, 'path': str(path.resolve()),
            'measurement': 'verified_process_cache' if memoized else 'verified_decompression'}


def _manifest(record, directories):
    descriptor = record['amd64_manifest']
    _descriptor(descriptor)
    raw = descriptor['raw_json'].encode()
    if (len(raw) != descriptor['size']
            or 'sha256:' + hashlib.sha256(raw).hexdigest() != descriptor['digest']):
        raise ValueError('锁定的 manifest 摘要或大小不匹配')
    manifest = json.loads(raw)
    if manifest.get('schemaVersion') != 2 or not isinstance(manifest.get('layers'), list):
        raise ValueError('需要 OCI schema-2 manifest')
    if 'layers' in record and record['layers'] != manifest['layers']:
        raise ValueError('镜像注册清单中的层列表与锁定 manifest 不一致')
    config_descriptor = manifest['config']
    _descriptor(config_descriptor)
    config_path = _locate(config_descriptor, directories)
    if config_descriptor['size'] > 32 * 1024 * 1024:
        raise ValueError('镜像配置过大')
    with _open_blob(config_path) as source:
        before = _fingerprint(source)
        _verify_bytes(source, config_descriptor)
        config = json.load(source)
        if _fingerprint(source) != before:
            raise ValueError('镜像配置在检查期间发生变化')
    diffs = config.get('rootfs', {}).get('diff_ids')
    pinned = record['image_config']
    if (config.get('architecture') != 'amd64' or config.get('os') != 'linux'
            or not isinstance(diffs, list) or len(diffs) != len(manifest['layers'])
            or diffs != pinned.get('rootfs_diff_ids')
            or pinned.get('digest') != config_descriptor['digest']
            or pinned.get('size') != config_descriptor['size']):
        raise ValueError('镜像配置与锁定的平台或 RootFS 不一致')
    _identifiers(diffs)
    return manifest, diffs, descriptor['size'] + config_descriptor['size']


def _write_measurements(path, value):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('测量报告不能是符号链接')
    if re.fullmatch(r'[0-9a-f]{64}', path.name):
        raise ValueError('测量报告不能覆盖内容寻址的 blob')
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', prefix=path.name + '.', suffix='.tmp',
                                         dir=path.parent, delete=False) as output:
            temp = Path(output.name)
            json.dump(value, output, ensure_ascii=False, indent=2)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        temp.replace(path)
    finally:
        if temp is not None and temp.exists():
            temp.unlink()


def estimate_required_bytes(record, blob_directories, installed_diff_ids,
                            reserve_bytes, workspace_bytes, *, measurement_cache=None,
                            installed_blob_digests=(), installed_prefix_length=None):
    """返回此锁定镜像所需主机可用空间的保守估计。

    调用方必须将 ``installed_diff_ids`` 限定为已安装父层链与此镜像匹配的层
    （例如 RootFS 前缀匹配），因为任意镜像层的并集不能证明快照共享。
    未显式提供 ``installed_prefix_length`` 时，只将该集合中开头连续、不重复的前缀
    视为已安装；后续出现的层仍保守计入空间。比较过完整 RootFS 序列的调用方可以
    提供准确的匹配前缀长度，包括重复层。除非压缩内容的精确摘要另外出现在
    ``installed_blob_digests`` 中，否则计入其空间。
    镜像数据经过精确测量后，再加入展开文件的 20% 开销、调用方提供的运行及构建
    工作区空间和主机预留空间。实际文件系统峰值仍需在运行时检查可用空间。
    ``measurement_cache`` 是原子写入的审计目标，不是可信的持久化输入。
    """
    for value in (reserve_bytes, workspace_bytes):
        if type(value) is not int or value < 0:
            raise ValueError('存储预留空间必须为非负整数个字节')
    installed = _identifiers(installed_diff_ids)
    installed_blobs = _identifiers(installed_blob_digests)
    directories = [Path(directory) for directory in blob_directories]
    if not directories or any(directory.is_symlink() for directory in directories):
        raise ValueError('至少需要一个非符号链接的 blob 目录')
    manifest, diff_ids, metadata_bytes = _manifest(record, directories)
    if installed_prefix_length is None:
        installed_prefix_length, prefix_diffs = 0, set()
        for diff_id in diff_ids:
            if diff_id not in installed or diff_id in prefix_diffs:
                break
            prefix_diffs.add(diff_id)
            installed_prefix_length += 1
    elif (type(installed_prefix_length) is not int
          or not 0 <= installed_prefix_length <= len(diff_ids)):
        raise ValueError('已安装前缀长度必须为镜像层序列范围内的整数')
    if any(diff_id not in installed for diff_id in diff_ids[:installed_prefix_length]):
        raise ValueError('已安装前缀长度与已安装的 diff ID 不一致')
    layers, seen, expanded = [], {}, set()
    compressed_bytes = uncompressed_bytes = 0
    chain_id = None
    for position, (item, diff_id) in enumerate(zip(manifest['layers'], diff_ids)):
        _descriptor(item)
        if item['digest'] in seen:
            previous_item, previous_diff, measured = seen[item['digest']]
            if (previous_item, previous_diff) != (item, diff_id):
                raise ValueError('重复的 blob 包含相互冲突的描述符或 diff ID')
        else:
            measured = _measure(item, diff_id, directories)
            measured.update(compressed_present=item['digest'] in installed_blobs,
                            unpacked_present=True, occurrence_count=0,
                            missing_uncompressed_occurrences=0, chain_ids=[])
            seen[item['digest']] = item, diff_id, measured
            layers.append(measured)
            if not measured['compressed_present']:
                compressed_bytes += measured['compressed_bytes']
        chain_id = (diff_id if chain_id is None else
                    'sha256:' + hashlib.sha256((chain_id + ' ' + diff_id).encode()).hexdigest())
        measured['chain_ids'].append(chain_id)
        measured['occurrence_count'] += 1
        if position >= installed_prefix_length:
            measured['unpacked_present'] = False
            measured['missing_uncompressed_occurrences'] += 1
            if chain_id not in expanded:
                uncompressed_bytes += measured['uncompressed_bytes']
                expanded.add(chain_id)
    missing_count = sum(not layer['compressed_present'] or not layer['unpacked_present']
                        for layer in layers)
    overhead_bytes = (uncompressed_bytes + 4) // 5
    import_bytes = compressed_bytes + uncompressed_bytes + overhead_bytes + metadata_bytes
    result = {'version': 'verified-image-capacity-v1', 'instance_id': record.get('instance_id'),
              'manifest_digest': record['amd64_manifest']['digest'],
              'unique_layer_count': len(layers), 'missing_layer_count': missing_count,
              'installed_prefix_length': installed_prefix_length,
              'missing_uncompressed_layer_count': len(expanded),
              'missing_compressed_bytes': compressed_bytes,
              'missing_uncompressed_bytes': uncompressed_bytes,
              'uncompressed_overhead_bytes': overhead_bytes, 'metadata_bytes': metadata_bytes,
              'import_bytes': import_bytes, 'reserve_bytes': reserve_bytes,
              'workspace_bytes': workspace_bytes,
              'required_free_bytes': import_bytes + reserve_bytes + workspace_bytes,
              'layers': layers}
    if measurement_cache is not None:
        _write_measurements(measurement_cache, result)
    return result


def estimate_archived_image_bytes(archive, store, installed_diff_ids,
                                  reserve_bytes=0, workspace_bytes=0, *,
                                  installed_prefix_length=None):
    """为已经校验过的完整 OCI 归档计算预算，包括证明材料。

    调用方先通过 ``image_store.verify_archive`` 获取 ``archive``。
    展开层共享必须具备 ``estimate_required_bytes`` 所要求的相同父层链证据。
    内容图中的每个压缩 blob 都保守计入预算，包括 ``docker load`` 导入的
    索引、配置和证明数据。
    """
    if (archive.get('version') != 'oci-cold-image-v1' or archive.get('status') != 'verified'
            or not isinstance(archive.get('blobs'), list)):
        raise ValueError('需要已完成校验的冷存储归档记录')
    identity = archive['identity']
    if identity.get('Architecture') != 'amd64' or identity.get('Os') != 'linux':
        raise ValueError('已归档的运行平台必须为 linux/amd64')
    directory = Path(store) / 'blobs' / 'sha256'
    if any(part.is_symlink() for part in [directory, *directory.parents]):
        raise ValueError('归档 blob 路径不能包含符号链接')
    graph = {}
    for item in archive['blobs']:
        _descriptor(item)
        previous = graph.get(item['digest'])
        if previous is not None and (previous['size'], previous.get('mediaType')) != (
                item['size'], item.get('mediaType')):
            raise ValueError('已归档的内容图包含相互冲突的描述符')
        path = _locate(item, [directory])
        if path.stat().st_size != item['size']:
            raise ValueError('归档 blob 大小在校验后发生变化')
        graph[item['digest']] = item

    def read_doc(item):
        if item['size'] > 32 * 1024 * 1024:
            raise ValueError('归档 JSON 元数据过大')
        path = _locate(item, [directory])
        with _open_blob(path) as source:
            before = _fingerprint(source)
            _verify_bytes(source, item)
            raw = source.read()
            if _fingerprint(source) != before:
                raise ValueError('归档元数据在读取期间发生变化')
        return raw, json.loads(raw)

    candidates, runnable_count = [], 0
    manifest_types = {'application/vnd.oci.image.manifest.v1+json',
                      'application/vnd.docker.distribution.manifest.v2+json'}
    for item in graph.values():
        if item.get('mediaType') not in manifest_types:
            continue
        raw, manifest = read_doc(item)
        config_descriptor = manifest['config']
        _descriptor(config_descriptor)
        if config_descriptor['digest'] not in graph:
            raise ValueError('已校验的内容图中缺少归档 manifest 的配置')
        _, config = read_doc(config_descriptor)
        platform = config.get('os'), config.get('architecture')
        if (platform in (('unknown', 'unknown'), (None, None))
                and not config.get('rootfs', {}).get('diff_ids')
                and all(layer.get('mediaType') == 'application/vnd.in-toto+json'
                        for layer in manifest.get('layers', []))):
            continue  # BuildKit 证明材料属于内容，不是需要展开的运行时镜像层。
        runnable_count += 1
        if (platform == ('linux', 'amd64')
                and config.get('rootfs', {}).get('diff_ids') == identity['RootFS']['Layers']):
            candidates.append((item, raw, manifest, config_descriptor, config))
    if len(candidates) != 1 or runnable_count != 1:
        raise ValueError('归档必须包含与其身份标识匹配的唯一可运行 manifest')
    item, raw, manifest, config_descriptor, config = candidates[0]
    record = {'instance_id': archive['reference'], 'layers': manifest['layers'],
              'amd64_manifest': dict(item, raw_json=raw.decode()),
              'image_config': dict(config_descriptor, architecture='amd64', os='linux',
                                   rootfs_diff_ids=config['rootfs']['diff_ids'])}
    runtime_digests = {item['digest'], config_descriptor['digest'],
                       *(layer['digest'] for layer in manifest['layers'])}
    if not runtime_digests.issubset(graph):
        raise ValueError('已校验的内容图中缺少归档运行内容')
    result = estimate_required_bytes(record, [directory], installed_diff_ids,
                                     reserve_bytes, workspace_bytes,
                                     installed_prefix_length=installed_prefix_length)
    extra_bytes = sum(entry['size'] for key, entry in graph.items() if key not in runtime_digests)
    result.update(archive_reference=archive['reference'], archive_identity=identity['Id'],
                  archive_content_bytes=sum(entry['size'] for entry in graph.values()),
                  archive_extra_blob_bytes=extra_bytes)
    result['import_bytes'] += extra_bytes
    result['required_free_bytes'] += extra_bytes
    return result


def estimate_first_build_bytes(official_measurement, binary_bytes):
    """在官方镜像导入估计之外，为 BuildKit 暂存预留空间。

    即使 containerd 已有基础镜像，首次 Agent 构建仍可能在 BuildKit 中物化完整基础镜像。
    预留一份完整展开基础镜像加 20% 文件系统余量，并为源文件、COPY 暂存和内容
    预留四份二进制文件大小。调用方另行保留运行及 APT 工作区空间和主机预留空间。
    此保守余量并不意味着 Docker 共享逻辑缓存大小等于额外物理字节数，
    也不保证构成峰值上界。
    """
    if (not isinstance(official_measurement, dict)
            or official_measurement.get('version') != 'verified-image-capacity-v1'
            or not isinstance(official_measurement.get('layers'), list)):
        raise ValueError('首次构建预算需要已校验的官方镜像层测量结果')
    if type(binary_bytes) is not int or binary_bytes <= 0:
        raise ValueError('锁定的 Agent 二进制文件大小必须为正整数')
    base_bytes = 0
    for layer in official_measurement['layers']:
        if (not isinstance(layer, dict)
                or type(layer.get('uncompressed_bytes')) is not int
                or layer['uncompressed_bytes'] < 0
                or type(layer.get('occurrence_count')) is not int
                or layer['occurrence_count'] <= 0):
            raise ValueError('首次构建预算需要准确记录每次展开的镜像层')
        base_bytes += layer['uncompressed_bytes'] * layer['occurrence_count']
    overhead_bytes = (base_bytes + 4) // 5
    binary_staging_bytes = binary_bytes * 4
    return {'version': 'first-agent-build-capacity-v1',
            'base_uncompressed_bytes': base_bytes,
            'base_overhead_bytes': overhead_bytes,
            'pinned_binary_bytes': binary_bytes,
            'binary_staging_bytes': binary_staging_bytes,
            'required_extra_bytes': base_bytes + overhead_bytes + binary_staging_bytes}

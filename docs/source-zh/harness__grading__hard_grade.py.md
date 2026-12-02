# harness/grading/hard_grade.py 中文源码对照

此文档供中文阅读，不是执行入口。对应的评分模块与当前30条A/B标注身份绑定，运行文件保留原字节；中文注释和说明在此单独提供。

原实现SHA-256：`a7be87f81eb6a663dab0bc9896437a594229c28abd1d6d6b11cac79b9771ebb9`。本对照不构成新的评分规则，也不能替换已冻结的运行模块。

```python
"""读取并校验固定版本的官方 SWE-bench 报告，不重新运行判分。"""

import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from harness.common.paths import ROOT

GRADER_COMMIT = '726c5461e2ef52d83cf1ea2107870a8bb3328d57'
GRADER_VERSION = '4.1.0'
GROUPS = ('FAIL_TO_PASS', 'PASS_TO_PASS')
BOUND_FLAGS = {'--predictions_path', '--run_id', '--instance_ids', '--dataset_name', '--split'}


def _child(root, name):
    if (not isinstance(name, str) or not name or '\\' in name or '\x00' in name
            or PurePosixPath(name).is_absolute()
            or any(part in ('', '.', '..') for part in name.split('/'))):
        raise ValueError('证据路径不安全')
    root = Path(root).resolve()
    target = root / name
    if (not target.resolve().is_relative_to(root)
            or any(p.is_symlink() for p in [target, *target.parents] if p.is_relative_to(root))):
        raise ValueError('证据路径超出根目录或使用了符号链接')
    return target


def _read(path, hashes, key):
    content = path.read_bytes()
    hashes[key] = hashlib.sha256(content).hexdigest()
    return content.decode('utf-8')


def _json(path, hashes, key):
    result = json.loads(_read(path, hashes, key))
    if not isinstance(result, dict):
        raise ValueError('应为 JSON 对象')
    return result


def _rows(path, hashes, key):
    rows = []
    for line in _read(path, hashes, key).splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError('JSONL 记录应为对象')
        rows.append(row)
    return rows


def _test_ids(value, allow_json=False):
    if allow_json and isinstance(value, str):
        value = json.loads(value)
    if (not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value)
            or len(set(value)) != len(value)):
        raise ValueError('测试标识符必须是无重复项的字符串列表')
    return value


def _verify_invocation_command(invocation, run_dir, run):
    """将记录的判分调用绑定到本次执行，不执行该调用。"""
    command = invocation.get('command')
    if (not isinstance(command, list) or len(command) < 3
            or any(not isinstance(arg, str) or not arg or '\x00' in arg for arg in command)
            or command[1:3] != ['-m', 'swebench.harness.run_evaluation']
            or not re.fullmatch(r'python(?:\d+(?:\.\d+)*)?(?:\.exe)?', Path(command[0]).name)):
        raise ValueError('官方判分命令前缀无效')
    # 解析完整的长选项组，防止多余实例 ID 被当作位置参数忽略。
    # 统一处理 --flag=value，以检测覆盖式重复选项，
    # 同时支持封装程序常用的 --flag value 形式。
    options, current = {}, None
    for arg in command[3:]:
        if arg.startswith('--'):
            name, separator, value = arg.partition('=')
            if name == '--' or name in options:
                raise ValueError('官方判分命令选项重复或无效')
            if name not in BOUND_FLAGS and any(required.startswith(name) for required in BOUND_FLAGS):
                raise ValueError('不允许缩写关键判分选项')
            current = name
            options[name] = [value] if separator else []
        else:
            if current is None or arg.startswith('-'):
                raise ValueError('存在非预期的位置参数或短判分选项')
            options[current].append(arg)
    for name in BOUND_FLAGS:
        if name not in options or len(options[name]) != 1 or not options[name][0]:
            raise ValueError(f'判分绑定选项必须恰有一个值：{name}')
    if not isinstance(run.get('run_id'), str) or not run['run_id']:
        raise ValueError('执行元数据缺少运行 ID')
    if (options['--run_id'][0] != run['run_id']
            or options['--instance_ids'][0] != run['instance_id']
            or options['--split'][0] != 'test'):
        raise ValueError('判分命令中的运行、实例或 split 与执行记录不一致')
    expected_paths = {
        '--predictions_path': _child(run_dir, 'predictions.jsonl'),
        '--dataset_name': _child(ROOT, run['config']['derived_dataset']) / 'evaluation.jsonl',
    }
    for name, expected in expected_paths.items():
        supplied = Path(options[name][0])
        # grade_swebench 使用 cwd=run_dir/grading 调用官方 CLI。
        if not supplied.is_absolute():
            supplied = run_dir / 'grading' / supplied
        if supplied.resolve() != expected.resolve():
            raise ValueError(f'判分命令路径与执行来源不一致：{name}')


def _dataset_row(run, output):
    dataset = _child(ROOT, run['config']['derived_dataset'])
    if not dataset.is_relative_to((ROOT / 'data').resolve()):
        raise ValueError('数据集必须位于项目 data 目录内')
    snapshot = run['dataset_manifest']
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('files_sha256'), dict):
        raise ValueError('缺少已记录的数据集清单')
    hashes = output['dataset_source_files']
    actual = _json(_child(dataset, 'manifest.json'), hashes, str(dataset / 'manifest.json'))
    if actual != snapshot:
        raise ValueError('数据集清单与执行快照不一致')
    if 'evaluation.jsonl' not in snapshot['files_sha256']:
        raise ValueError('数据集清单未固定评测记录')
    for name, expected in snapshot['files_sha256'].items():
        path = _child(dataset, name)
        content = path.read_bytes()
        actual_hash = hashlib.sha256(content).hexdigest()
        hashes[str(path)] = actual_hash
        if not isinstance(expected, str) or actual_hash != expected:
            raise ValueError(f'数据集校验值不匹配：{name}')
    rows = _rows(dataset / 'evaluation.jsonl', hashes, str(dataset / 'evaluation.jsonl'))
    if hashes[str(dataset / 'evaluation.jsonl')] != snapshot['files_sha256']['evaluation.jsonl']:
        raise ValueError('读取期间数据集发生变化')
    matches = [row for row in rows if row.get('instance_id') == run['instance_id']]
    if len(matches) != 1:
        raise ValueError('数据集实例缺失或重复')
    return matches[0]


def load_hard_grade(run_dir, run):
    """仅导入完整且一致的官方判定，不从日志推断判定。

    若存在官方原始布尔值，``official_reported_resolved`` 原样保留该值。
    报告缺少可用且能关联来源的测试证据时，``resolved`` 为 null。
    缺少测试时，官方默认 false 可能源于基础设施或日志解析失败，
    因此不能将其转为有效的硬分零分。
    """
    output = {
        'status': 'not_evaluated', 'resolved': None, 'official_reported_resolved': None,
        'reason': '', 'test_counts': {}, 'source_files': {}, 'dataset_source_files': {},
        'official_report_path': None,
    }
    hashes = output['source_files']

    def unavailable(reason):
        output['reason'] = reason
        return output

    try:
        run_dir = Path(run_dir).resolve()
        if not isinstance(run, dict) or not isinstance(run.get('instance_id'), str):
            raise ValueError('执行元数据缺少实例 ID')
        run_path = _child(run_dir, 'run.json')
        if run_path.exists() and _json(run_path, hashes, 'run.json') != run:
            raise ValueError('读取期间执行元数据发生变化')
        manifest = run.get('dataset_manifest', {})
        source = manifest.get('source', {}) if isinstance(manifest, dict) else {}
        if (run['instance_id'].startswith('syn-')
                or run.get('benchmark') == 'synthetic'
                or source.get('kind') == 'original_synthetic'):
            return unavailable('合成专项用例不获得官方 SWE-bench 硬分')
        if run.get('status') != 'patch_exported' or run.get('container_cleanup') != 'passed':
            return unavailable('执行未导出补丁并完成经过验证的清理')

        invocation_path = _child(run_dir, 'grading/invocation.json')
        if not invocation_path.is_file():
            return unavailable('官方判分调用记录不可用')
        invocation = _json(invocation_path, hashes, 'grading/invocation.json')
        if invocation.get('source_commit') != GRADER_COMMIT or invocation.get('swebench_version') != GRADER_VERSION:
            raise ValueError('官方判分器版本或源码提交与固定基线不一致')
        _verify_invocation_command(invocation, run_dir, run)
        reports = invocation.get('instance_reports')
        if not isinstance(reports, list):
            raise ValueError('官方报告清单无效')
        if not reports:
            return unavailable('未生成官方实例报告')
        if len(reports) != 1:
            raise ValueError('必须恰有一份官方实例报告')
        grading = _child(run_dir, 'grading')
        report_path = _child(grading, reports[0])
        report_key = report_path.relative_to(run_dir).as_posix()
        output['official_report_path'] = report_key
        if not report_path.is_file():
            return unavailable('官方实例报告不可用')
        report_map = _json(report_path, hashes, report_key)
        if set(report_map) != {run['instance_id']}:
            raise ValueError('官方报告实例与执行实例不一致')
        report = report_map[run['instance_id']]
        if not isinstance(report, dict) or type(report.get('resolved')) is not bool:
            raise ValueError('官方 resolved 标志必须是布尔值')
        output['official_reported_resolved'] = report['resolved']
        for key in ('resolved', 'patch_successfully_applied'):
            if key in invocation and (type(invocation[key]) is not bool or invocation[key] != report.get(key)):
                raise ValueError(f'调用记录与官方报告不一致：{key}')
        if type(invocation.get('exit_code')) is not int:
            raise ValueError('判分退出码无效')
        if invocation['exit_code'] != 0:
            return unavailable('官方判分调用失败')
        if type(invocation.get('evaluation_completed')) is not bool:
            raise ValueError('评测完成标志无效')
        if invocation['evaluation_completed'] is not True or 'tests_status' not in report:
            return unavailable('官方评测缺少已完成测试的证据')
        if report.get('patch_successfully_applied') is not True:
            raise ValueError('存在已完成测试的证据，但补丁未应用')
        if report.get('patch_is_None') is not False or report.get('patch_exists') is not True:
            raise ValueError('存在已完成测试的证据，但补丁不存在')

        predictions = _rows(_child(run_dir, 'predictions.jsonl'), hashes, 'predictions.jsonl')
        if len(predictions) != 1 or predictions[0].get('instance_id') != run['instance_id']:
            raise ValueError('预测实例与执行实例不一致')
        model_patch = predictions[0].get('model_patch')
        if not isinstance(model_patch, str) or hashlib.sha256(model_patch.encode()).hexdigest() != run.get('patch_sha256'):
            raise ValueError('预测补丁校验值与执行记录不一致')
        patch_path = _child(run_dir, 'patch.diff')
        if patch_path.exists():
            _read(patch_path, hashes, 'patch.diff')
            if hashes['patch.diff'] != run['patch_sha256']:
                raise ValueError('导出补丁校验值与执行记录不一致')
        row = _dataset_row(run, output)
        statuses = report['tests_status']
        if not isinstance(statuses, dict):
            raise ValueError('官方测试状态对象无效')
        all_passed = True
        for group in GROUPS:
            values = statuses.get(group)
            if not isinstance(values, dict):
                raise ValueError(f'缺少官方测试分组：{group}')
            succeeded = _test_ids(values.get('success'))
            failed = _test_ids(values.get('failure'))
            if set(succeeded) & set(failed):
                raise ValueError(f'成功与失败标识符重叠：{group}')
            declared = _test_ids(row.get(group), allow_json=True)
            if set(succeeded) | set(failed) != set(declared):
                raise ValueError(f'官方测试覆盖范围与数据集声明的测试不一致：{group}')
            output['test_counts'][group] = {'success': len(succeeded), 'failure': len(failed),
                                             'total': len(declared)}
            all_passed = all_passed and not failed
        # 按固定版本报告契约校验一致性，保留官方布尔值并拒绝矛盾；
        # 此处不替代判分器。
        if report['resolved'] != all_passed:
            raise ValueError('官方 resolved 标志与测试状态报告矛盾')
        output['resolved'] = report['resolved']
        output['status'] = 'resolved' if report['resolved'] else 'unresolved'
        output['reason'] = '已导入固定版本的官方判定，补丁一致且测试证据完整'
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError) as exc:
        output['status'] = 'invalid'
        output['resolved'] = None
        output['reason'] = str(exc)
    return output

```

"""依次使用 Judge 对已有运行评分，不执行 Agent。

映射形式为 instance_id -> 运行目录或 null。相对路径基于当前工作目录，
与既有黄金标注工作流一致。本地运行缺失或无效时逐例记录；
输出与来源重叠或批次输入变化时，中止发布。
"""

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from harness.grading.judge import cache, judge_run, policy
from harness.common.paths import ROOT
from harness.grading.score_run import digest, dump

VERSION = 'coding-judge-batch-v1'


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('运行映射中的实例 ID 重复')
        result[key] = value
    return result


def _mapping(path):
    raw = path.read_bytes()
    value = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise ValueError('运行映射必须是对象')
    for instance_id, folder in value.items():
        if (not isinstance(instance_id, str) or not instance_id.strip()
                or (folder is not None and (not isinstance(folder, str) or not folder.strip()))):
            raise ValueError('运行映射值必须为运行目录字符串或 null')
    return value, hashlib.sha256(raw).hexdigest()


def _unchanged(sources):
    if any(not Path(path).is_file() or digest(path) != wanted for path, wanted in sources.items()):
        raise ValueError('批次来源发生变化，拒绝发布来源混杂的批次')


def _preflight(mapping, output):
    cases = []
    for index, (instance_id, value) in enumerate(sorted(mapping.items()), 1):
        case = {'index': index, 'instance_id': instance_id, 'run_dir': None,
                'status': 'pending', 'stage': 'awaiting_run', 'attempted': False,
                'result_dir': None}
        cases.append(case)
        if value is None:
            continue
        try:
            run_dir = Path(value).expanduser().resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            case.update(status='failed', stage='preflight', error_type=type(exc).__name__)
            continue
        # 首次请求前检查全部路径；只要一个目标不安全，就拒绝整个批次，
        # 即使前面的用例本来有效。
        if output.is_relative_to(run_dir) or run_dir.is_relative_to(output):
            raise ValueError('批次输出与源运行目录重叠')
        case['run_dir'] = str(run_dir)
        try:
            raw = (run_dir / 'run.json').read_bytes()
            run = json.loads(raw)
            if not isinstance(run, dict) or run.get('instance_id') != instance_id:
                raise ValueError('运行实例与运行映射键不一致')
            case.update(status='ready', stage='preflight',
                        input_run_sha256=hashlib.sha256(raw).hexdigest())
        except (OSError, ValueError, TypeError) as exc:
            case.update(status='failed', stage='preflight', error_type=type(exc).__name__)
    return cases


def build(run_map_path, output, config_path=judge_run.CONFIG_PATH, grade_if_missing=False, *,
          purpose='candidate', calibration=None, cache_dir=None, fresh_candidate=False):
    """对每个可用运行评分一次，保留失败记录和校准映射。

    null 条目保持 pending。只有成功的 ``scored_candidate`` 子结果
    才进入 judge-map.json；缺失黄金用例仍计入校准分母。
    整个批次执行期间，源映射和配置必须保持不变。
    """
    if type(grade_if_missing) is not bool:
        raise ValueError('grade_if_missing 必须为布尔值')
    output = Path(output).resolve()
    if output.exists():
        raise FileExistsError(f'拒绝使用已有批次输出：{output}')
    if output.is_relative_to((ROOT / 'data').resolve()):
        raise ValueError('批次输出不能位于数据集内')
    run_map_path, config_path = Path(run_map_path).resolve(), Path(config_path).resolve()
    mapping, map_hash = _mapping(run_map_path)
    config_hash = digest(config_path)
    judge_run.load_config(config_path)
    sources = {str(run_map_path): map_hash, str(config_path): config_hash,
               str(Path(__file__).resolve()): digest(Path(__file__))}
    _unchanged(sources)
    cases = _preflight(mapping, output)
    protected = [output, ROOT / 'data', run_map_path, config_path,
                 *(Path(c['run_dir']) for c in cases if c['run_dir'])]
    if calibration is not None:
        protected.append(Path(calibration))
    cache_dir = cache.directory(cache_dir, protected)
    plan = [(c['run_dir'], config_path) for c in cases if c['status'] == 'ready']
    admission = policy.Admission(plan, purpose=purpose, calibration=calibration) if plan else None
    if admission:
        cache.directory(cache_dir, admission.source_bundles)
    if fresh_candidate and purpose != 'candidate':
        raise ValueError('仅所选候选试验可以请求新结果')
    _unchanged(sources)
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.judge-batch-', dir=output.parent))
    judge_map = {}
    batch_cache = cache.BatchPublication()
    try:
        for case in cases:
            if case['status'] != 'ready':
                continue
            run_dir = Path(case['run_dir'])
            name = f'{case["index"]:04d}'
            child = staging / 'results' / name
            final_child = output / 'results' / name
            case['stage'] = 'judge'
            try:
                if digest(run_dir / 'run.json') != case['input_run_sha256']:
                    raise ValueError('预检后运行元数据发生变化')
                _unchanged(sources)
                case['attempted'] = True
                result = judge_run.run(run_dir, child, config_path,
                                       grade_if_missing=grade_if_missing, admission=admission,
                                       cache_dir=cache_dir, fresh_candidate=fresh_candidate,
                                       _result_location=final_child, _batch_cache=batch_cache)
                if (not isinstance(result, dict)
                        or result.get('identity', {}).get('instance_id') != case['instance_id']
                        or result.get('source_run_dir') != str(run_dir)
                        or result.get('status') not in ('scored_candidate', 'needs_review')):
                    raise ValueError('Judge 返回的标识或状态无效')
                recorded = json.loads((child / 'manifest.json').read_text())
                if recorded != result:
                    raise ValueError('Judge 返回结果与已保存的子清单不一致')
                case.update(status=result['status'], result_dir=str(final_child),
                            result_manifest_sha256=digest(child / 'manifest.json'))
                if result['status'] == 'scored_candidate':
                    original = None
                    if purpose == 'candidate' and result.get('mode') == 'cache_reused':
                        receipt = json.loads((child / 'receipt.json').read_bytes())
                        original = cache.original_candidate(receipt)
                        if original:
                            batch_cache.bind_original(original, receipt)
                    judge_map[case['instance_id']] = original or str(final_child)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
                # 不保留任意服务商或文件系统异常文本。
                case.update(status='failed', error_type=type(exc).__name__)
                if child.is_dir():
                    case['result_dir'] = str(final_child)
        counts = {'requested': len(cases), 'attempted': sum(c['attempted'] for c in cases)}
        counts.update({status: sum(c['status'] == status for c in cases)
                       for status in ('scored_candidate', 'needs_review', 'failed', 'pending')})
        created = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
        report = {'batch_version': VERSION, 'created_at': created, 'timezone': 'Asia/Shanghai',
                  'counts': counts, 'cases': cases, 'calibrated': False,
                  'note': '仅使用已有运行；依次请求，不重试，也不执行 Agent。只有已评分候选进入 judge-map；校准仍计入缺失的黄金用例。'}
        dump(staging / 'batch-report.json', report)
        dump(staging / 'judge-map.json', judge_map)
        manifest = {'analysis_version': VERSION, 'stage': 'judge_batch',
                    'status': 'completed_candidate' if counts['scored_candidate'] == len(cases) and cases else 'partial',
                    'mode': 'sequential_live', 'created_at': created, 'timezone': 'Asia/Shanghai',
                    'counts': counts, 'grade_if_missing': grade_if_missing,
                    'run_map_sha256': map_hash, 'judge_config_sha256': config_hash,
                    'source_files_sha256': sources, 'calibrated': False,
                    'gold_exported': False, 'full_replacement_approved': False,
                    'files_sha256': {p.relative_to(staging).as_posix(): digest(p)
                                     for p in sorted(staging.rglob('*')) if p.is_file()}}
        dump(staging / 'manifest.json', manifest)
        batch_cache.validate()
        _unchanged(sources)
        if output.exists():
            raise FileExistsError('评分期间出现了同名批次输出')
        staging.rename(output)
        batch_cache.publish()
        return manifest
    finally:
        batch_cache.locks.close()
        if staging.exists():
            shutil.rmtree(staging)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-map', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--config', default=judge_run.CONFIG_PATH, type=Path)
    parser.add_argument('--grade-if-missing', action='store_true')
    policy.cli_arguments(parser)
    args = parser.parse_args()
    result = build(args.run_map, args.output, args.config, args.grade_if_missing, purpose=args.purpose,
                   calibration=args.calibration, cache_dir=args.cache_dir, fresh_candidate=args.fresh_candidate)
    print(json.dumps({'status': result['status'], 'counts': result['counts'], 'calibrated': False}, ensure_ascii=False))
    return 0 if result['status'] == 'completed_candidate' else 1


if __name__ == '__main__':
    raise SystemExit(main())

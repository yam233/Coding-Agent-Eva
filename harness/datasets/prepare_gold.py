"""Prepare immutable annotation candidates, without inventing trajectories or labels."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from harness.common.paths import ROOT
from harness.datasets.gold_selection import select_gold_candidates
from harness.specialty.specialty_artifacts import digest, dump_json, file_hashes, verify_bundle
from harness.common.swebench_artifacts import agent_input

PARENT = ROOT / 'data/processed/layered-candidate-v2/regression'
PARENT_SHA = '6c3b8b8ca5e38212b59c0b9f73601d3ebb378db4c9e86c54bc10adc94620e76c'
OUTPUT = ROOT / 'data/processed/gold-candidate-v1'
VERSION = 'swe-bench-lite-gold-candidate-v1'
RUBRIC = ROOT / 'config/coding-rubric-v1.json'
RUBRIC_SHA = 'cc9b2ddd1665192fb86cd227b1f7da2fbcd80ddc76b356a717d91819113218aa'
POLICY = {'expected_count': 30, 'min_pairs': 20, 'kappa_threshold': .7,
          'primary_kappa': 'unweighted', 'secondary_kappa': 'linear',
          'severe_disagreement': 2, 'self_repeat_min_days': 7,
          'score_balance': {'low_mean_max': 2, 'high_mean_min': 4,
                            'min_low': 5, 'min_high': 5, 'max_count_difference': 2,
                            'min_complete_numeric': 20},
          'mode': 'unassigned', 'human_annotations_required': True}
SOURCE_FILES = ('harness/datasets/prepare_gold.py', 'harness/datasets/gold_selection.py',
                'harness/datasets/layered_selection.py', 'harness/dataset_labels.py',
                'harness/specialty/specialty_artifacts.py', 'harness/common/swebench_artifacts.py')


def display(path):
    path = Path(path)
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)


def lines(path, rows):
    Path(path).write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')


def read_parent():
    if digest(PARENT / 'manifest.json') != PARENT_SHA:
        raise ValueError('Regression parent differs from pinned v2')
    manifest = json.loads((PARENT / 'manifest.json').read_text())
    for name, expected in manifest['files_sha256'].items():
        if digest(PARENT / name) != expected:
            raise ValueError(f'Parent checksum mismatch: {name}')
    rows = [json.loads(s) for s in (PARENT / 'evaluation.jsonl').read_text().splitlines()]
    if len(rows) != 80 or len({r['instance_id'] for r in rows}) != 80:
        raise ValueError('Expected 80 unique regression rows')
    return rows, manifest


def read_candidates(path=OUTPUT):
    path = Path(path).resolve()
    manifest = verify_bundle(path)
    if manifest.get('derived_version') != VERSION or manifest.get('num_rows') != 30:
        raise ValueError('Expected versioned 30-case annotation candidates')
    if manifest.get('parent', {}).get('manifest_sha256') != PARENT_SHA:
        raise ValueError('Wrong candidate parent')
    rows = [json.loads(s) for s in (path / 'evaluation.jsonl').read_text().splitlines()]
    upstream = {r['instance_id']: r for r in read_parent()[0]}
    if (len(rows) != 30 or len({r['instance_id'] for r in rows}) != 30
            or any(r != upstream.get(r['instance_id']) for r in rows)):
        raise ValueError('Candidate records differ from immutable parent')
    return rows, manifest


def run_inventory(runs_root, candidate_ids):
    records, matched = [], set()
    for path in sorted(Path(runs_root).glob('*/run.json')):
        try:
            run = json.loads(path.read_text())
            instance_id = run.get('instance_id')
            record = {k: run.get(k) for k in ('run_id', 'instance_id', 'status', 'termination_reason')}
            record.update(path=display(path), sha256=digest(path), in_candidates=instance_id in candidate_ids)
            if instance_id in candidate_ids:
                matched.add(instance_id)
        except (OSError, ValueError, AttributeError) as exc:
            record = {'path': display(path), 'error': str(exc), 'in_candidates': False}
        records.append(record)
    return {'gold_ready': False, 'matched_candidate_instances': len(matched),
            'missing_candidate_instances': sorted(candidate_ids - matched),
            'verified_annotation_runs': 0, 'human_annotations': 0,
            'high_low_score_balance': None, 'rubric_boundary_cases_verified': False,
            'note': 'Inventory only; matching runs must pass evidence binding before annotation. No scores inferred.',
            'observed_runs': records}


def updated_version(old, output, source, created):
    for h in ('## 衍生数据集清单', '## 实验记录索引', '## 版本变更日志'):
        if old.count(h) != 1:
            raise ValueError(f'Expected one VERSION heading: {h}')
    before, after = old.split('## 实验记录索引', 1)
    if '## 衍生数据集清单' not in before or '## 版本变更日志' not in after:
        raise ValueError('Invalid VERSION section order')
    entry = f'''### {VERSION}

- 状态：标注候选，未完成人工黄金标注；高低过程分均衡与真实Rubric边界尚未观测，不能当作LLM-as-Judge黄金答案。
- 母库：`{source['dataset_id']}`；split：`{source['split']}`；完整 HF commit：`{source['revision']}`。
- 直接上游：`swe-bench-lite-regression-candidate-v2`（`{display(PARENT)}`）；manifest SHA-256：`{PARENT_SHA}`。
- 生成日期：{created[:10]}（Asia/Shanghai）；路径：`{display(output)}`；生成条数：30。
- 筛选规则：简单9/中等15/困难6，覆盖16个已有主场景格及12仓库；难度代理分1/2/3/4各保留一个边界锚点，再按场景覆盖与多样性补齐。确定性SHA-256排序，种子`20261130`；规则版本`swe-bench-lite-gold-candidate-selection-v1`。原记录、标签均不改写。
- 标注基线：`coding-rubric-v1`，配置SHA-256 `{RUBRIC_SHA}`。当前运行就绪情况见readiness.json；具体步骤、一致性与仲裁见[极简标注规范](docs/gold-annotation.md)。

'''
    result = before.rstrip() + '\n\n' + entry + '## 实验记录索引' + after
    result = result.replace('## 版本变更日志',
        f'- {created[:10]}：[黄金标注候选覆盖]({display(output)}/coverage-report.md)，30条候选与运行缺口；未产生真实双人Kappa或正式gold标签。\n\n## 版本变更日志', 1)
    return result.rstrip() + f'\n\n- {created[:10]}（Asia/Shanghai）：新增30条标注候选及一致性/仲裁流程；不修改已有数据和Rubric v1，不将未标注候选称为黄金。\n'


def build(output_root=OUTPUT, version_path=ROOT / 'VERSION.md', runs_root=ROOT / 'outputs/swebench'):
    output, version_path = Path(output_root).resolve(), Path(version_path).resolve()
    if output.exists():
        raise FileExistsError(f'Refusing existing output: {output}')
    protected = [ROOT / 'data/raw', *(ROOT / 'data/processed' / x for x in
                 ('smoke-v1', 'layered-candidate-v1', 'layered-candidate-v2', 'specialty-candidate-v1'))]
    if (any(output.is_relative_to(p.resolve()) for p in protected)
            or version_path.is_relative_to(ROOT / 'data') or version_path.is_relative_to(output)):
        raise ValueError('Output or VERSION points into protected data')
    old = version_path.read_text()
    if VERSION in old:
        raise ValueError('Gold candidate version already recorded')
    if digest(RUBRIC) != RUBRIC_SHA:
        raise ValueError('Rubric differs from pinned annotation baseline')
    parent_rows, parent = read_parent()
    selection = select_gold_candidates(parent_rows)
    rows, coverage = selection['rows'], selection['coverage']
    created = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    new_version = updated_version(old, output, parent['source'], created)
    source_hashes = {name: digest(ROOT / name) for name in SOURCE_FILES}
    ids = {r['instance_id'] for r in rows}
    readiness = run_inventory(runs_root, ids)
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.gold-candidates-', dir=output.parent))
    published, version_tmp = False, None
    try:
        lines(staging / 'evaluation.jsonl', rows)
        lines(staging / 'agent-inputs.jsonl', [agent_input(r) for r in rows])
        (staging / 'instance_ids.txt').write_text(''.join(r['instance_id'] + '\n' for r in rows))
        dump_json(staging / 'coverage.json', coverage)
        dump_json(staging / 'boundary-candidates.json', selection['boundary_required'])
        dump_json(staging / 'readiness.json', readiness)
        dump_json(staging / 'annotation-protocol.json', POLICY)
        dump_json(staging / 'run-map.template.json', {r['instance_id']: None for r in rows})
        lines(staging / 'annotation-queue.jsonl', [
            {'instance_id': r['instance_id'], 'repo': r['repo'], 'run_id': None,
             'status': 'awaiting_run', 'round_a': None, 'round_b': None,
             'rubric_boundary_verified': False, 'process_score_stratum': None} for r in rows])
        report = ['# 黄金标注候选 v1', '', '**30条候选，0条已完成黄金标注。**', '',
                  '难度：简单9、中等15、困难6；覆盖80条回归中的全部16个已有场景组合和12仓库。',
                  '4个难度代理边界锚点见boundary-candidates.json；它们不是已验证的过程评分边界。',
                  f'发现匹配候选的历史运行：{readiness["matched_candidate_instances"]}/30；全部仍需绑定、核验并独立标注。',
                  '高/低过程分未知，尚不能宣称分数均衡；没有计算真实标注Kappa，也没有迭代冻结的Rubric v1。', '',
                  '| 实例 | 难度候选 | 仓库 |', '| --- | --- | --- |']
        report += [f'| {r["instance_id"]} | {r["evaluation_labels"]["difficulty"]["value"]} | {r["repo"]} |' for r in rows]
        report += ['', '先复制run-map.template.json并补充真实运行目录，再使用harness.gold.gold_workflow绑定标注表。',
                   '规范：项目docs/gold-annotation.md。所有原始字段与上游一致，原始母库、v1/v2、专项及Rubric v1保留不变。', '']
        (staging / 'coverage-report.md').write_text('\n'.join(report), encoding='utf-8')
        manifest = {'derived_version': VERSION, 'status': 'candidate_awaiting_trajectories_and_human_labels',
            'num_rows': 30, 'created_at': created, 'timezone': 'Asia/Shanghai', 'source': parent['source'],
            'parent': {'derived_version': parent['derived_version'], 'path': display(PARENT), 'manifest_sha256': PARENT_SHA},
            'selection': {k: v for k, v in selection.items() if k != 'rows'},
            'rubric': {'version': 'coding-rubric-v1', 'path': display(RUBRIC), 'sha256': RUBRIC_SHA},
            'provenance': {'source_files_sha256': source_hashes}, 'files_sha256': file_hashes(staging)}
        dump_json(staging / 'manifest.json', manifest)
        verify_bundle(staging)
        read_parent()
        if (version_path.read_text() != old or digest(RUBRIC) != RUBRIC_SHA
                or any(digest(ROOT / p) != h for p, h in source_hashes.items())):
            raise ValueError('Inputs changed during construction')
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=version_path.parent,
                                         prefix='.gold-version-', delete=False) as handle:
            version_tmp = Path(handle.name)
            handle.write(new_version)
        if output.exists():
            raise FileExistsError('Output appeared during build')
        staging.rename(output)
        published = True
        version_tmp.replace(version_path)
        return manifest
    except Exception:
        if published:
            shutil.rmtree(output)
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging)
        if version_tmp and version_tmp.exists():
            version_tmp.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--version-file', type=Path, default=ROOT / 'VERSION.md')
    args = parser.parse_args()
    result = build(args.output, args.version_file)
    print(json.dumps({'output': str(args.output), 'count': result['num_rows'], 'status': result['status']}, ensure_ascii=False))


if __name__ == '__main__':
    main()

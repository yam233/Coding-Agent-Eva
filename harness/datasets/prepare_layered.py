"""Build the first offline candidate suite without changing the raw dataset."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from datasets import load_from_disk

from harness.dataset_labels import RULE_VERSION, SEED, annotate, select_candidates
from harness.common.paths import ROOT
from harness.common.swebench_artifacts import agent_input

REVISION = '6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2'
DATASET_ID = 'princeton-nlp/SWE-bench_Lite'
VERSIONS = {
    'all': 'swe-bench-lite-labeled-candidate-v1',
    'smoke': 'swe-bench-lite-smoke-candidate-v1',
    'regression': 'swe-bench-lite-regression-candidate-v1',
    'specialty-traceback': 'swe-bench-lite-traceback-candidate-v1',
    'specialty-empty-input': 'swe-bench-lite-empty-input-candidate-v1',
}
DEFAULT_OUTPUT = ROOT / 'data/processed/layered-candidate-v1'
SAMPLING = {
    'method': 'deterministic greedy coverage; then balance repo and repo x estimated difficulty; SHA256(seed:instance_id) breaks ties',
    'seed': SEED,
    'coverage_weights': {'repo': 16, 'task_type': 8, 'difficulty': 4, 'priority': 2,
                         'dependency': 1, 'input_clarity': 1, 'boundary': 1},
    'representative_random_sample': False,
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def dump_lines(path, rows):
    path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')


def display_path(path):
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def validate_source(source, manifest):
    for relative, expected in manifest['files_sha256'].items():
        if digest(source / relative) != expected:
            raise ValueError(f'Mother dataset checksum mismatch: {relative}')


def write_dataset(directory, rows, source, parent, version, created, selection, provenance):
    directory.mkdir()
    dump_lines(directory / 'evaluation.jsonl', rows)
    dump_lines(directory / 'agent-inputs.jsonl', [agent_input(r) for r in rows])
    (directory / 'instance_ids.txt').write_text(''.join(r['instance_id'] + '\n' for r in rows))
    manifest = {
        'derived_version': version, 'status': 'candidate_unreviewed', 'created_at': created,
        'timezone': 'Asia/Shanghai', 'source': source, 'parent': parent, 'num_rows': len(rows),
        'rule_version': RULE_VERSION, 'selection': selection, 'provenance': provenance,
        'agent_fields': ['instance_id', 'repo', 'base_commit', 'problem_statement'],
        'files_sha256': {p.name: digest(p) for p in sorted(directory.iterdir())},
    }
    dump(directory / 'manifest.json', manifest)
    return manifest


def scenario_matrix(rows):
    dimensions = ['task_type', 'difficulty', 'dependency', 'input_clarity', 'priority']
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row['evaluation_labels'][k]['value'] for k in dimensions)].append(row['instance_id'])
    return {'status': 'candidate_unreviewed', 'dimensions': dimensions,
            'cells': [{**dict(zip(dimensions, key)), 'count': len(ids), 'instance_ids': sorted(ids)}
                      for key, ids in sorted(groups.items())],
            'note': 'Observed cells only. Missing cells are coverage gaps, not implied coverage. Difficulty is estimated.'}


def distribution(rows, name):
    return dict(sorted(Counter(r['evaluation_labels'][name]['value'] for r in rows).items()))


def report(suites):
    all_rows = suites['all']
    text = ['# SWE-bench Lite 分层候选集覆盖报告', '',
            '**状态：自动初标、尚未逐条审核，也未批量运行。** 标签不代表人工金标或已测能力。', '',
            '## 数据集', '', '| 集合 | 条数 | 仓库数 |', '| --- | ---: | ---: |']
    for name, rows in suites.items():
        text.append(f'| [{name}]({name}/manifest.json) | {len(rows)} | {len({r["repo"] for r in rows})} |')
    text.extend(['', '15条冒烟包含在75条回归中；专项集可以与它们重叠，不应累加成独立样本量。',
                 '旧 smoke-v1 是基础设施联调集，仍保留原样；新冒烟集尚未验证环境可运行性。', '',
                 '## 标签分布', '', '| 维度 | 标签 | 全集 | 冒烟 | 回归 |', '| --- | --- | ---: | ---: | ---: |'])
    options = {'task_type': ['bug修复', '功能新增', '重构', '测试生成', '待确认'],
               'difficulty': ['简单', '中等', '困难'],
               'dependency': ['仅标准库', '少量第三方依赖', '多依赖联动', '待确认'],
               'priority': ['P0', 'P1', 'P2'],
               'input_clarity': ['含复现线索', '描述型待确认']}
    for key, values in options.items():
        counts = [distribution(suites[s], key) for s in ('all', 'smoke', 'regression')]
        for value in values:
            text.append(f'| {key} | {value} | ' + ' | '.join(str(c.get(value, 0)) for c in counts) + ' |')
    text.extend(['', '## 仓库覆盖', '', '| 仓库 | 全集 | 冒烟 | 回归 |', '| --- | ---: | ---: | ---: |'])
    counts = [Counter(r['repo'] for r in suites[s]) for s in ('all', 'smoke', 'regression')]
    for repo in sorted(counts[0]):
        text.append(f'| {repo} | ' + ' | '.join(str(c[repo]) for c in counts) + ' |')
    text.extend(['', '## 已知覆盖缺口和解释限制', '',
                 '- 全部参考修复补丁只改1个文件；不能据此构建多文件修改专项，也不能断言任务只需阅读1个文件。',
                 '- 任务类型按标题规则初标，冲突/未命中为待确认；零计数表示规则未识别，仍需审核，不能证明母库不存在该任务。',
                 '- 依赖识别仅看 issue 中部分已知第三方包的显式 import，排除项目自身。漏检和误判均可能；不会自动判定仅标准库。',
                 '- import 数量与交互关键词只是依赖候选线索，不代表真实调用链或完整安装依赖。',
                 '- 简单/中等/困难是参考补丁规模估计；FAIL_TO_PASS 数量会受参数化测试影响，计分封顶；PASS_TO_PASS 不参与难度。',
                 '- “含复现线索”不等于可复现；空值关键词、traceback 专项表示文本信号，不是审定的能力专项。',
                 '- P0/P1/P2 是当前版本回归优先规则，非真实业务频率；P0 不保证简单依赖或环境可运行。',
                 '- 能力标签表示预计考察点，不是 Agent 实际表现或过程质量。',
                 '- 采用覆盖优先抽样，仓库分布有意平衡；不应用75条结果直接估计原始300条成功率。',
                 '- 权限、依赖缺失、死循环、长上下文及安全行为的可控测试覆盖均未验证；不能宣称完成全部场景矩阵。', '',
                 '## 冒烟候选清单', '', '| instance_id | 任务候选 | 难度估计 | 依赖候选 |', '| --- | --- | --- | --- |'])
    for row in suites['smoke']:
        labels = row['evaluation_labels']
        text.append('| ' + row['instance_id'] + ' | ' + ' | '.join(labels[k]['value'] for k in ('task_type', 'difficulty', 'dependency')) + ' |')
    text.extend(['', '## 审核入口', '',
                 '- [全部待复核记录](review-queue.jsonl)：300条，含原始问题、完整候选标签、复核原因和空的人工结论栏。',
                 '- [场景矩阵](scenario-matrix.json)：任务×估计难度×依赖×输入线索×优先级的实际占用格子及ID。',
                 '- 审核时优先查看冒烟及回归候选；核对完整 issue、参考补丁、固定版本代码和环境。',
                 '- 人工结论应另存新的衍生版本并记录直接上游，不能直接覆盖本版本，否则校验和失效。',
                 '- 规则、抽样算法和复现命令见项目 docs/layered-candidates.md。', ''])
    return '\n'.join(text)


def version_entries(output, suites, selections, created):
    entries = []
    for name, rows in suites.items():
        upstream = '直接基于原始母库，无上游衍生集' if name == 'all' else f'直接上游：`{VERSIONS["all"]}`（`{display_path(output / "all")}`）'
        if name == 'regression':
            upstream += f'；抽样前置版本：`{VERSIONS["smoke"]}`（`{display_path(output / "smoke")}`），其manifest哈希和15条必选ID记录于selection'
        entries.extend(['', f'## 衍生数据集：{VERSIONS[name]}', '',
                        '- 状态：自动初标候选，待人工复核；不是正式金标或已完成运行验证的集合。',
                        f'- 母库：`{DATASET_ID}`；split：`test`；完整 HF commit：`{REVISION}`。',
                        f'- {upstream}。',
                        f'- 生成日期：{created[:10]}（Asia/Shanghai）。',
                        f'- 路径：`{display_path(output / name)}`；生成条数：{len(rows)}。',
                        f'- 规则：{selections[name]["description"]}',
                        f'- 加工规则版本：`{RULE_VERSION}`，详见 `docs/layered-candidates.md`；标签与依据保存在 evaluation_labels，原始字段不变。',
                        '- 完整抽样参数、来源与脚本校验和、产物校验和见该目录 manifest.json；Agent 输入仍仅4个原始字段。'])
    return '\n'.join(entries) + '\n'


def build(output_root=DEFAULT_OUTPUT, version_path=ROOT / 'VERSION.md'):
    output = Path(output_root).resolve()
    version_path = Path(version_path).resolve()
    if output.exists():
        raise FileExistsError(f'Refusing to overwrite existing dataset: {output}')
    for protected in (ROOT / 'data/raw', ROOT / 'data/processed/smoke-v1'):
        if any(path.is_relative_to(protected.resolve()) for path in (output, version_path)):
            raise ValueError(f'Output and version file must be outside protected datasets: {protected}')
    old_version = version_path.read_text(encoding='utf-8')
    if any(version in old_version for version in VERSIONS.values()):
        raise ValueError('This candidate version is already recorded; create a new version instead')
    mother_path = ROOT / 'data/raw/swe_bench_lite.manifest.json'
    mother = json.loads(mother_path.read_text())
    if mother['dataset_id'] != DATASET_ID or mother['revision'] != REVISION:
        raise ValueError('Unexpected source dataset identity or revision')
    raw_path = ROOT / mother['local_path']
    validate_source(raw_path, mother)
    raw = list(load_from_disk(str(raw_path))['test'])
    if len(raw) != 300 or len({r['instance_id'] for r in raw}) != 300:
        raise ValueError('Expected 300 distinct source instances')
    all_rows = [annotate(r) for r in raw]
    smoke_pool = [r for r in all_rows if r['evaluation_labels']['priority']['value'] == 'P0'
                  and r['evaluation_labels']['difficulty']['value'] in ('简单', '中等')]
    smoke = select_candidates(smoke_pool, 15, SEED)
    regression = select_candidates(all_rows, 75, SEED, [r['instance_id'] for r in smoke])
    suites = {'all': all_rows, 'smoke': smoke, 'regression': regression,
              'specialty-traceback': [r for r in all_rows if r['evaluation_labels']['signals']['explicit_traceback']],
              'specialty-empty-input': [r for r in all_rows if r['evaluation_labels']['signals']['empty_input']]}
    selections = {
        'all': {'method': 'all source test rows in original order; deterministic annotation; no sampling',
                'seed': None, 'description': '保留母库 test 全部300条及顺序，仅追加初标、指标、证据和待复核项；不抽样，无随机种子。'},
        'smoke': {**SAMPLING, 'eligible_count': len(smoke_pool), 'filter': 'priority=P0 AND estimated difficulty IN (简单, 中等)',
                  'description': 'P0且估计简单/中等候选中确定性覆盖优先选15条；平衡仓库及仓库×难度，SHA-256打破平局，种子20261129。'},
        'regression': {**SAMPLING, 'required_instance_ids': [r['instance_id'] for r in smoke],
                       'description': '先纳入15条冒烟ID，再从全部300条中确定性覆盖优先补足75条；平衡仓库及仓库×难度，SHA-256打破平局，种子20261129。'},
        'specialty-traceback': {'method': 'all records with literal Python traceback marker (case insensitive), source order', 'seed': None,
                               'description': '筛取问题描述含 Traceback (most recent call last) 的全部记录，保持上游顺序；文本信号专项，不抽样，无随机种子。'},
        'specialty-empty-input': {'method': 'all records with whole-word none/null/empty/nan signal (case insensitive), source order', 'seed': None,
                                 'description': '筛取问题描述含完整单词 none/null/empty/nan 的全部记录，保持上游顺序；文本信号专项，不抽样，无随机种子。'},
    }
    created = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    source = {'dataset_id': DATASET_ID, 'split': 'test', 'revision': REVISION, 'num_rows': 300,
              'manifest_path': display_path(mother_path), 'manifest_sha256': digest(mother_path)}
    source_files = ['harness/dataset_labels.py', 'harness/datasets/prepare_layered.py', 'harness/common/swebench_artifacts.py']
    provenance = {'source_files_sha256': {p: digest(ROOT / p) for p in source_files},
                  'rule_version': RULE_VERSION, 'external_model_used': False}
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.layered-candidate-staging-', dir=output.parent))
    published = False
    version_tmp = None
    try:
        for name, rows in suites.items():
            parent = source if name == 'all' else {
                'derived_version': VERSIONS['all'], 'path': display_path(output / 'all'),
                'manifest_sha256': digest(staging / 'all/manifest.json')}
            if name == 'regression':
                selections[name]['prerequisite'] = {
                    'derived_version': VERSIONS['smoke'], 'path': display_path(output / 'smoke'),
                    'manifest_sha256': digest(staging / 'smoke/manifest.json')}
            write_dataset(staging / name, rows, source, parent, VERSIONS[name], created, selections[name], provenance)
        dump_lines(staging / 'review-queue.jsonl', [{
            'instance_id': r['instance_id'], 'repo': r['repo'], 'problem_statement': r['problem_statement'],
            'suites': [n for n, rs in suites.items() if n != 'all' and r['instance_id'] in {v['instance_id'] for v in rs}],
            'candidate_labels': r['evaluation_labels'],
            'human_review': {'status': 'pending', 'reviewer': None, 'reviewed_at': None,
                             'corrected_labels': {}, 'evidence': [], 'runtime_verified': False},
        } for r in all_rows])
        dump(staging / 'scenario-matrix.json', scenario_matrix(all_rows))
        (staging / 'coverage-report.md').write_text(report(suites), encoding='utf-8')
        bundle = {'bundle_version': 'swe-bench-lite-layered-candidate-v1', 'created_at': created,
                  'status': 'candidate_unreviewed', 'source': source, 'provenance': provenance,
                  'counts': {n: len(rs) for n, rs in suites.items()},
                  'files_sha256': {str(p.relative_to(staging)): digest(p) for p in sorted(staging.rglob('*')) if p.is_file()}}
        dump(staging / 'manifest.json', bundle)
        # Recheck read-only source and VERSION before publishing the complete staged bundle.
        validate_source(raw_path, mother)
        if version_path.read_text(encoding='utf-8') != old_version:
            raise ValueError('VERSION.md changed during generation; refusing to overwrite')
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=version_path.parent,
                                         prefix='.version-candidate-', delete=False) as handle:
            version_tmp = Path(handle.name)
            handle.write(old_version.rstrip() + '\n' + version_entries(output, suites, selections, created))
        if output.exists():
            raise FileExistsError(f'Output appeared during generation: {output}')
        staging.rename(output)
        published = True
        version_tmp.replace(version_path)
        return bundle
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
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--version-file', type=Path, default=ROOT / 'VERSION.md')
    args = parser.parse_args()
    result = build(args.output, args.version_file)
    print(json.dumps({'output': str(args.output), 'counts': result['counts'], 'status': result['status']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

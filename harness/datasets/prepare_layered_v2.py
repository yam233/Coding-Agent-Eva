"""Select quota-constrained v2 candidates from the immutable v1 labeled dataset."""

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from harness.common.paths import ROOT
from harness.datasets.prepare_layered import digest, dump, dump_lines, display_path, write_dataset
from harness.datasets.layered_selection import (
    SELECTION_VERSION, SMOKE_QUOTAS, REGRESSION_QUOTAS,
    scene_key, eligible_pools, select_with_quotas,
)

SEED = 20261129
PARENT = ROOT / 'data/processed/layered-candidate-v1/all'
PARENT_MANIFEST_SHA256 = '7506b982627f2dbe59af8a3545d61f7611979789eb9125efcb0c50e88f020606'
OUTPUT = ROOT / 'data/processed/layered-candidate-v2'
VERSIONS = {'smoke': 'swe-bench-lite-smoke-candidate-v2',
            'regression': 'swe-bench-lite-regression-candidate-v2'}
DIMENSIONS = ('priority', 'task_type', 'difficulty', 'dependency', 'input_clarity')


def read_parent(parent=PARENT):
    parent = Path(parent)
    if digest(parent / 'manifest.json') != PARENT_MANIFEST_SHA256:
        raise ValueError('Parent manifest differs from the pinned v1 manifest')
    manifest = json.loads((parent / 'manifest.json').read_text())
    for filename, expected in manifest['files_sha256'].items():
        if digest(parent / filename) != expected:
            raise ValueError(f'Parent file checksum mismatch: {filename}')
    rows = [json.loads(line) for line in (parent / 'evaluation.jsonl').read_text().splitlines()]
    if len(rows) != 300 or len({r['instance_id'] for r in rows}) != 300:
        raise ValueError('Expected 300 unique labeled parent rows')
    return rows, manifest


def coverage(rows, eligible, suites):
    available = Counter(scene_key(r) for r in rows)
    targets = Counter(scene_key(r) for r in eligible)
    smoke = Counter(scene_key(r) for r in suites['smoke'])
    regression = Counter(scene_key(r) for r in suites['regression'])
    missing = [dict(zip(DIMENSIONS, key)) for key in sorted(targets) if not regression[key]]
    return {'dimensions': list(DIMENSIONS), 'source_rows': len(rows), 'eligible_rows': len(eligible),
            'target_cells': len(targets), 'covered_cells': sum(regression[k] > 0 for k in targets),
            'missing_cells': missing,
            'regression_repos': len({r['repo'] for r in suites['regression']}),
            'cells': [{**dict(zip(DIMENSIONS, k)), 'source_count': available[k],
                       'eligible_count': targets[k], 'smoke_count': smoke[k],
                       'regression_count': regression[k], 'required': k in targets,
                       'regression_instance_ids': sorted(r['instance_id'] for r in suites['regression'] if scene_key(r) == k)}
                      for k in sorted(available)]}


def report(rows, eligible, suites, stats):
    text = ['# 三层候选评测集 v2 覆盖报告', '',
            '**自动初标候选，未人工定版、未批量运行；不作为已验证的正式上线验收集。**', '',
            '## 集合与配额', '', '| 集合 | 条数 | 简单 | 中等 | 困难 | 仓库 |', '| --- | ---: | ---: | ---: | ---: | ---: |']
    for name, values in [('上游v1', rows), ('P0及核心P1可选池', eligible), *suites.items()]:
        counts = Counter(r['evaluation_labels']['difficulty']['value'] for r in values)
        text.append(f'| {name} | {len(values)} | {counts["简单"]} | {counts["中等"]} | {counts["困难"]} | {len({r["repo"] for r in values})} |')
    text += ['', '冒烟20条全部为P0 bug修复候选，简单/中等各10条；包含在回归80条中。回归24/40/16精确对应30%/50%/20%。',
             '难度沿用v1补丁规模估计，不是Agent实测难度。“主流”在此仅用bug类型及仓库多样性近似，未验证业务频率。', '',
             '## 场景覆盖', '',
             f'回归可选池 {len(eligible)} 条，目标初标场景 {stats["target_cells"]} 格，实际覆盖 {stats["covered_cells"]} 格，缺失 {len(stats["missing_cells"])} 格。',
             '场景格定义：优先级 × 任务类型 × 估计难度 × 依赖标签 × 输入线索。覆盖全部P0场景不等于包含全部99条P0实例。',
             '核心P1定义：P1且任务候选为bug修复、功能新增、重构或测试生成；任务类型待确认的P1和全部P2不入选。', '',
             '| 场景（优先级 / 类型 / 难度 / 依赖 / 输入） | 可选 | 冒烟 | 回归 |', '| --- | ---: | ---: | ---: |']
    for c in stats['cells']:
        if c['required']:
            text.append('| ' + ' / '.join(c[d] for d in DIMENSIONS) + f' | {c["eligible_count"]} | {c["smoke_count"]} | {c["regression_count"]} |')
    text += ['', '## 标签与仓库分布', '', '| 维度 | 标签 | 可选池 | 回归 |', '| --- | --- | ---: | ---: |']
    options = {'priority': ['P0','P1','P2'], 'task_type': ['bug修复','功能新增','重构','测试生成','待确认'],
               'dependency': ['仅标准库','少量第三方依赖','多依赖联动','待确认'],
               'repo': sorted({r['repo'] for r in rows})}
    for dimension, labels in options.items():
        def counts(values):
            return Counter(r['repo'] if dimension == 'repo' else r['evaluation_labels'][dimension]['value'] for r in values)
        a, b = counts(eligible), counts(suites['regression'])
        for value in labels:
            text.append(f'| {dimension} | {value} | {a[value]} | {b[value]} |')
    text += ['', '## 已知缺口', '',
             '- 没有可确认的“仅标准库”“多依赖联动”标签；待确认不是一种已验证的依赖复杂度，不能宣称依赖维度覆盖完整。',
             '- 没有测试生成候选；重构只有1条且仍需语义审核，覆盖统计依赖初标准确性。',
             '- 困难候选池17条，本版使用16条，人工复核后的同难度替补空间只有1条。',
             '- 冒烟未覆盖Flask；回归覆盖全部12仓库。固定仓库不等于每个仓库环境已验证。',
             '- 全部参考修复只涉及1个文件，无法据此构造多文件规划专项；安全合规专项尚未设计。',
             '- 本轮不生成新专项；v1两个文本信号专项保留作为历史候选，不当作已审核能力专项。',
             '- 覆盖优先且固定难度配额的抽样并非等概率样本；结果不能直接外推母库或真实业务成功率。', '',
             '## 冒烟清单', '', '| instance_id | 估计难度 | 依赖候选 |', '| --- | --- | --- |']
    for row in suites['smoke']:
        labels = row['evaluation_labels']
        text.append(f'| {row["instance_id"]} | {labels["difficulty"]["value"]} | {labels["dependency"]["value"]} |')
    text += ['', '## 审核与复现', '',
             '- [review-queue.jsonl](review-queue.jsonl)：80条去重复核队列，标识20条冒烟的成员关系；人工结论栏留空。',
             '- [coverage.json](coverage.json)：全部上游格、可选池格、入选数量及实例ID；[excluded.jsonl](excluded.jsonl)记录153条被资格规则排除的实例和原因。',
             '- 资格符合但未入选不等于用例无效；其余67条仍在上游可选池，可用作后续复核后的备选。',
             '- 每个子集manifest记录固定母库与直接上游、配额、种子和校验和，回归另记录冒烟版本作为抽样前置。',
             '- 复现与规则详见项目 docs/layered-candidates-v2.md。所有旧版保留，不回写任何v1标签或母库。', '']
    return '\n'.join(text)


def updated_version(old, output, source, created):
    entries = []
    for name, n in [('smoke', 20), ('regression', 80)]:
        rule = ('P0 bug修复且估计简单/中等，固定10/10配额，确定性覆盖优先抽取20条。' if name == 'smoke'
                else 'P0与任务类型已知的核心P1，排除P2；固定简单24/中等40/困难16，含20条冒烟，覆盖所有16个可选初标场景格。')
        entries += [f'### {VERSIONS[name]}', '',
                    '- 状态：自动初标候选，未人工定版或批量运行；所有字段及标签原样继承v1。',
                    f'- 母库：`{source["dataset_id"]}`；split：`{source["split"]}`；完整 HF commit：`{source["revision"]}`。',
                    f'- 直接上游：`swe-bench-lite-labeled-candidate-v1`（`{display_path(PARENT)}`）；manifest SHA-256：`{PARENT_MANIFEST_SHA256}`。',
                    f'- 生成日期：{created[:10]}（Asia/Shanghai）；路径：`{display_path(output / name)}`；生成条数：{n}。',
                    f'- 筛选规则：{rule} 规则版本`{SELECTION_VERSION}`，种子`{SEED}`；同分按SHA-256(seed:instance_id)排序。',
                    '- 完整选择参数、来源链和产物哈希见目录manifest；规则详见[分层v2说明](docs/layered-candidates-v2.md)。']
        if name == 'regression':
            entries += [f'- 抽样前置：`{VERSIONS["smoke"]}`（`{display_path(output / "smoke")}`），manifest哈希及必选ID保存在selection中。']
        entries += ['']
    for heading in ('## 衍生数据集清单', '## 实验记录索引', '## 版本变更日志'):
        if old.count(heading) != 1:
            raise ValueError(f'Expected one VERSION heading: {heading}')
    before, after = old.split('## 实验记录索引', 1)
    if '## 衍生数据集清单' not in before or '## 版本变更日志' not in after:
        raise ValueError('Unexpected VERSION section order')
    text = before.rstrip() + '\n\n' + '\n'.join(entries) + '\n## 实验记录索引' + after
    marker = '## 版本变更日志'
    text = text.replace(marker, f'- {created[:10]}：[v2候选覆盖报告]({display_path(output)}/coverage-report.md)，20条冒烟及80条配额回归，尚未运行。\n\n' + marker, 1)
    return text.rstrip() + f'\n\n- {created[:10]}（Asia/Shanghai）：新增分层候选v2（20/80、回归难度30%/50%/20%）；仅重新筛选，不改变母库、v1初标、模型或判分基线。\n'


def build(output_root=OUTPUT, version_path=ROOT / 'VERSION.md'):
    output, version_path = Path(output_root).resolve(), Path(version_path).resolve()
    if output.exists():
        raise FileExistsError(f'Refusing to overwrite dataset: {output}')
    protected = [ROOT / 'data/raw', ROOT / 'data/processed/smoke-v1', ROOT / 'data/processed/layered-candidate-v1']
    if (any(output.is_relative_to(p.resolve()) for p in protected)
            or version_path.is_relative_to((ROOT / 'data').resolve())
            or version_path.is_relative_to(output)):
        raise ValueError('Output or version file points into protected data')
    old = version_path.read_text()
    if any(v in old for v in VERSIONS.values()):
        raise ValueError('Candidate v2 is already recorded; use a new version')
    rows, upstream = read_parent()
    smoke_pool, eligible = eligible_pools(rows)
    smoke = select_with_quotas(smoke_pool, SMOKE_QUOTAS, SEED, cover_cells=False)
    smoke_ids = [r['instance_id'] for r in smoke]
    regression = select_with_quotas(eligible, REGRESSION_QUOTAS, SEED, required_ids=smoke_ids)
    suites = {'smoke': smoke, 'regression': regression}
    stats = coverage(rows, eligible, suites)
    if stats['missing_cells']:
        raise ValueError('Uncovered eligible scene cells')
    created = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    source = upstream['source']
    new_version = updated_version(old, output, source, created)
    provenance = {'source_files_sha256': {name: digest(ROOT / name) for name in (
        'harness/datasets/layered_selection.py', 'harness/datasets/prepare_layered_v2.py',
        'harness/datasets/prepare_layered.py', 'harness/dataset_labels.py', 'harness/common/swebench_artifacts.py')},
        'selection_version': SELECTION_VERSION, 'external_model_used': False, 'labels_changed': False}
    parent = {'derived_version': upstream['derived_version'], 'path': display_path(PARENT),
              'manifest_sha256': PARENT_MANIFEST_SHA256}
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.layered-v2-', dir=output.parent))
    published, version_tmp = False, None
    try:
        for name, values in suites.items():
            selection = {'rule_version': SELECTION_VERSION, 'seed': SEED,
                         'method': 'exact difficulty quotas; uncovered primary cells first, then deterministic diversity and balancing',
                         'quotas': SMOKE_QUOTAS if name == 'smoke' else REGRESSION_QUOTAS,
                         'eligibility': 'P0 bug修复, simple/medium' if name == 'smoke' else 'P0 OR (P1 AND known task type); no P2',
                         'primary_cell_dimensions': list(DIMENSIONS), 'require_all_primary_cells': name == 'regression',
                         'eligible_count': len(smoke_pool) if name == 'smoke' else len(eligible),
                         'representative_random_sample': False}
            if name == 'regression':
                selection['required_instance_ids'] = smoke_ids
                selection['prerequisite'] = {'derived_version': VERSIONS['smoke'],
                                             'path': display_path(output / 'smoke'),
                                             'manifest_sha256': digest(staging / 'smoke/manifest.json')}
            write_dataset(staging / name, values, source, parent, VERSIONS[name], created, selection, provenance)
        eligible_ids = {r['instance_id'] for r in eligible}
        dump_lines(staging / 'excluded.jsonl', [{'instance_id': r['instance_id'],
                   'reason': 'P2留待专项' if r['evaluation_labels']['priority']['value'] == 'P2' else 'P1任务类型待确认，暂不归入核心P1'}
                   for r in rows if r['instance_id'] not in eligible_ids])
        dump_lines(staging / 'review-queue.jsonl', [{'instance_id': r['instance_id'], 'repo': r['repo'],
                   'problem_statement': r['problem_statement'], 'candidate_labels': r['evaluation_labels'],
                   'suites': ['smoke','regression'] if r['instance_id'] in smoke_ids else ['regression'],
                   'human_review': {'status': 'pending', 'reviewer': None, 'reviewed_at': None,
                                    'corrected_labels': {}, 'evidence': [], 'runtime_verified': False}}
                   for r in regression])
        dump(staging / 'coverage.json', stats)
        (staging / 'coverage-report.md').write_text(report(rows, eligible, suites, stats))
        bundle = {'bundle_version': 'swe-bench-lite-layered-candidate-v2', 'status': 'candidate_unreviewed',
                  'created_at': created, 'source': source, 'parent': parent, 'provenance': provenance,
                  'counts': {k: len(v) for k, v in suites.items()}, 'specialties': 'deferred; preserve v1 signal sets',
                  'files_sha256': {str(p.relative_to(staging)): digest(p) for p in sorted(staging.rglob('*')) if p.is_file()}}
        dump(staging / 'manifest.json', bundle)
        read_parent()  # Detect concurrent upstream changes before publishing.
        if version_path.read_text() != old:
            raise ValueError('VERSION changed during build')
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=version_path.parent,
                                         prefix='.version-v2-', delete=False) as handle:
            version_tmp = Path(handle.name)
            handle.write(new_version)
        if output.exists():
            raise FileExistsError('Output appeared during build')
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
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--version-file', type=Path, default=ROOT / 'VERSION.md')
    args = parser.parse_args()
    bundle = build(args.output, args.version_file)
    print(json.dumps({'output': str(args.output), 'counts': bundle['counts']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

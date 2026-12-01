"""Bind real trajectories, compare independent reviews, and publish validated gold."""

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from harness.gold.annotation_agreement import compare_reviews
from harness.gold.gold_adjudication import adjudicate, adjudication_template
from harness.common.paths import ROOT
from harness.common.provenance import resolve_source
from harness.datasets.prepare_gold import OUTPUT, PARENT, POLICY, RUBRIC, RUBRIC_SHA, read_candidates
from harness.grading.score_run import build as score_run
from harness.specialty.specialty_artifacts import digest, dump_json, file_hashes, safe_relative, verify_bundle
from harness.common.swebench_artifacts import agent_input

GOLD_VERSION = 'coding-agent-gold-labels-v1'
CODE_FILES = ('harness/common/provenance.py', 'harness/common/paths.py', 'harness/reporting.py', 'harness/gold/gold_workflow.py', 'harness/gold/annotation_agreement.py', 'harness/gold/gold_adjudication.py',
              'harness/datasets/prepare_gold.py', 'harness/datasets/gold_selection.py', 'harness/grading/score_run.py',
              'harness/grading/coding_rubric.py', 'harness/common/trace_evidence.py', 'harness/grading/hard_grade.py')


def _bytes(path, sources, expected=None):
    path = Path(path).resolve()
    content = path.read_bytes()
    actual = hashlib.sha256(content).hexdigest()
    if expected is not None and actual != expected:
        raise ValueError(f'Source checksum mismatch: {path}')
    if str(path) in sources and sources[str(path)] != actual:
        raise ValueError(f'Source changed while reading: {path}')
    sources[str(path)] = actual
    return content


def _json(path, sources):
    return json.loads(_bytes(path, sources))


def _lines(path, sources):
    rows = []
    for line in _bytes(path, sources).decode('utf-8').splitlines():
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError('JSONL records must be objects')
        rows.append(value)
    return rows


def _write_lines(path, rows):
    Path(path).write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')


def _child(root, name):
    safe_relative(name)
    root = Path(root).resolve()
    path = root / name
    if not path.resolve().is_relative_to(root) or any(p.is_symlink() for p in [path, *path.parents] if p.is_relative_to(root)):
        raise ValueError('Source path escapes its dataset or uses a symlink')
    return path


def _check_sources(sources):
    for path, wanted in sources.items():
        if not Path(path).is_file() or digest(path) != wanted:
            raise ValueError(f'Source changed or missing: {path}')


def _context(candidates):
    candidates = Path(candidates).resolve()
    rows, manifest = read_candidates(candidates)
    sources = {}
    _bytes(candidates / 'manifest.json', sources)
    for name, wanted in manifest['files_sha256'].items():
        _bytes(_child(candidates, name), sources, wanted)
    for name, wanted in manifest['provenance']['source_files_sha256'].items():
        _bytes(resolve_source(name, wanted), sources, wanted)
    _bytes(RUBRIC, sources, RUBRIC_SHA)
    for name in CODE_FILES:
        _bytes(ROOT / name, sources)
    parent_manifest = _json(PARENT / 'manifest.json', sources)
    for name, wanted in parent_manifest['files_sha256'].items():
        _bytes(_child(PARENT, name), sources, wanted)
    return {row['instance_id']: row for row in rows}, manifest, sources


def _output(path, protected=(), allow_data=False):
    path = Path(path).resolve()
    if path.exists():
        raise FileExistsError(f'Refusing existing output: {path}')
    data = (ROOT / 'data').resolve()
    if path.is_relative_to(data):
        if not allow_data or not path.is_relative_to(data / 'processed'):
            raise ValueError('Workflow output points into protected data')
        protected = [*protected, *(p for p in (data / 'processed').iterdir() if p.is_dir())]
    if any(path.is_relative_to(Path(p).resolve()) for p in protected):
        raise ValueError('Workflow output points into a source directory')
    return path


def _bind_run(run_dir, row, sources):
    run_dir = Path(run_dir).resolve()
    run = _json(run_dir / 'run.json', sources)
    if not isinstance(run, dict) or run.get('instance_id') != row['instance_id']:
        raise ValueError('Run instance differs from selected task')
    if run.get('base_commit') != row['base_commit']:
        raise ValueError('Run base_commit differs from selected task')
    if 'repo' in run and run['repo'] != row['repo']:
        raise ValueError('Run repository differs from selected task')
    dataset_name = run.get('config', {}).get('derived_dataset')
    dataset = _child(ROOT, dataset_name)
    if not dataset.is_relative_to((ROOT / 'data').resolve()):
        raise ValueError('Run dataset must be inside project data')
    manifest = _json(dataset / 'manifest.json', sources)
    if manifest != run.get('dataset_manifest') or 'evaluation.jsonl' not in manifest.get('files_sha256', {}):
        raise ValueError('Run dataset manifest differs from its execution snapshot')
    for name, wanted in manifest['files_sha256'].items():
        _bytes(_child(dataset, name), sources, wanted)
    matches = [value for value in _lines(dataset / 'evaluation.jsonl', sources)
               if value.get('instance_id') == row['instance_id']]
    if len(matches) != 1 or agent_input(matches[0]) != agent_input(row):
        raise ValueError('Run task input differs from immutable selected task')
    if any(matches[0].get(key) != value for key, value in row.items() if key != 'evaluation_labels'):
        raise ValueError('Run evaluation context differs from immutable selected task')
    return run_dir


def _future(value):
    if value is None:
        return
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('Annotation time must be an ISO timestamp') from exc
    if when.tzinfo is None:
        raise ValueError('Annotation time requires timezone')
    if when > datetime.now(timezone.utc):
        raise ValueError('Annotation timestamp is in the future')
    return when


def _merge_analysis_sources(folder, sources, excluded=None):
    manifest = json.loads((folder / 'manifest.json').read_text())
    for path, wanted in manifest['source_files_sha256'].items():
        if excluded is not None and Path(path).resolve() == Path(excluded).resolve():
            continue
        _bytes(path, sources, wanted)
    for name, wanted in manifest['implementation_sha256'].items():
        _bytes(ROOT / name, sources, wanted)


def _validate_round(wrappers, selected, sources, scratch, prefix, require_protocol=True):
    reviews, seen = [], set()
    for index, wrapper in enumerate(wrappers):
        review = wrapper.get('review')
        if not isinstance(review, dict) or not isinstance(wrapper.get('run_dir'), str):
            raise ValueError('Annotation rows require run_dir and review')
        instance_id = review.get('identity', {}).get('instance_id')
        if instance_id not in selected or instance_id in seen:
            raise ValueError('Review task is unselected or duplicated')
        seen.add(instance_id)
        if review.get('status') != 'reviewed':
            raise ValueError('Only completed reviewed annotations can be compared')
        if require_protocol and not isinstance(review.get('annotation_protocol'), dict):
            raise ValueError('Review requires an annotation protocol declaration')
        reviewed_when = _future(review.get('reviewed_at'))
        run_dir = _bind_run(wrapper['run_dir'], selected[instance_id], sources)
        run = _json(run_dir / 'run.json', sources)
        recorded_time = run.get('finished_at')
        if recorded_time is None:
            recorded_time = run.get('started_at')
        if recorded_time is not None:
            run_when = _future(recorded_time)
            if reviewed_when is not None and reviewed_when < run_when:
                raise ValueError('Review predates the recorded trajectory completion/start')
        review_path = scratch / f'{prefix}-{index}-review.json'
        dump_json(review_path, review)
        analysis = scratch / f'{prefix}-{index}-analysis'
        score = score_run(run_dir, analysis, review_path)
        evidence = json.loads((analysis / 'evidence.json').read_text())
        if score['hard']['status'] == 'invalid':
            raise ValueError('Invalid hard evidence cannot enter annotation comparison')
        if (not evidence['trace']['integrity']['structurally_valid']
                or review['trace_assessment']['complete_for_scoring'] is not True):
            raise ValueError('Source trace completeness is not established for formal annotation')
        _merge_analysis_sources(analysis, sources, excluded=review_path)
        reviews.append(review)
    return reviews


def _manifest(staging, sources, stage, candidate_manifest, **extra):
    return {'workflow_version': 'coding-gold-workflow-v1', 'stage': stage,
            'created_at': datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(), 'timezone': 'Asia/Shanghai',
            'candidate_version': candidate_manifest['derived_version'],
            'chronology_note': 'Review times checked against recorded finished_at, otherwise started_at; '
                               'absent run timestamps cannot establish trajectory chronology. '
                               'Reviewer timestamps and independence remain declarations, not authenticated submission history.',
            'source_files_sha256': dict(sources), 'gold_exported': stage == 'gold_labels',
            'files_sha256': file_hashes(staging), **extra}


def _publish(staging, output, sources, manifest):
    dump_json(staging / 'manifest.json', manifest)
    verify_bundle(staging)
    _check_sources(sources)
    if output.exists():
        raise FileExistsError('Output appeared during construction')
    staging.rename(output)


def prepare(run_map_path, output, candidates=OUTPUT):
    selected, candidate_manifest, sources = _context(candidates)
    mapping = _json(run_map_path, sources)
    if not isinstance(mapping, dict) or set(mapping) != set(selected):
        raise ValueError('Run map must contain exactly the 30 selected instance IDs')
    if any(value is not None and (not isinstance(value, str) or not value.strip()) for value in mapping.values()):
        raise ValueError('Run-map values must be real run directories or null')
    ready = [key for key in selected if mapping[key] is not None]
    if not ready:
        raise ValueError('No ready runs; populate the run map with real selected-task trajectories')
    output = _output(output, protected=[candidates, *(mapping[key] for key in ready)])
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.gold-rounds-', dir=output.parent))
    try:
        rounds = {'A': [], 'B': []}
        for key in ready:
            run_dir = _bind_run(mapping[key], selected[key], sources)
            analysis = staging / 'analyses' / key
            score = score_run(run_dir, analysis)
            evidence = json.loads((analysis / 'evidence.json').read_text())
            if score['hard']['status'] == 'invalid' or not evidence['trace']['integrity']['structurally_valid']:
                raise ValueError(f'Run evidence is invalid or structurally incomplete: {key}')
            template = json.loads((analysis / 'review-template.json').read_text())
            _merge_analysis_sources(analysis, sources)
            for slot in ('A', 'B'):
                review = deepcopy(template)
                review['annotation_protocol'] = {'round': slot, 'independent': None, 'saw_other_labels': None}
                rounds[slot].append({'run_dir': str(run_dir), 'review': review})
        _write_lines(staging / 'round-a.jsonl', rounds['A'])
        _write_lines(staging / 'round-b.jsonl', rounds['B'])
        pending = [key for key in selected if key not in ready]
        dump_json(staging / 'readiness.json', {'ready_instance_ids': ready, 'pending_instance_ids': pending,
                                             'human_labels': 0, 'gold_exported': False})
        manifest = _manifest(staging, sources, 'annotation_forms', candidate_manifest,
                             ready_instance_ids=ready, pending_instance_ids=pending)
        _publish(staging, output, sources, manifest)
        return manifest
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def _agreement(a, b, mode):
    return compare_reviews(a, b, mode, expected_count=POLICY['expected_count'],
                           min_pairs=POLICY['min_pairs'], threshold=POLICY['kappa_threshold'])


def compare(round_a_path, round_b_path, mode, output, candidates=OUTPUT):
    selected, candidate_manifest, sources = _context(candidates)
    wrappers_a, wrappers_b = _lines(round_a_path, sources), _lines(round_b_path, sources)
    run_dirs = [row['run_dir'] for row in wrappers_a + wrappers_b if isinstance(row.get('run_dir'), str)]
    output = _output(output, protected=[candidates, *run_dirs])
    with tempfile.TemporaryDirectory(prefix='gold-validate-') as td:
        scratch = Path(td)
        a = _validate_round(wrappers_a, selected, sources, scratch, 'a')
        b = _validate_round(wrappers_b, selected, sources, scratch, 'b')
        report = _agreement(a, b, mode)
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.gold-comparison-', dir=output.parent))
    try:
        _write_lines(staging / 'round-a.jsonl', wrappers_a)
        _write_lines(staging / 'round-b.jsonl', wrappers_b)
        dump_json(staging / 'comparison.json', report)
        dump_json(staging / 'adjudication-template.json', adjudication_template(report, digest(staging / 'comparison.json')))
        disagreements = [case for case in report['cases'] if case['differences']]
        dump_json(staging / 'rubric-review-queue.json', {'status': 'proposals_pending', 'cases': disagreements,
                                                      'rubric_changed': False})
        lines = ['# 原始独立标注一致性', '', '**仲裁前指标；不是正式黄金标签。**', '',
                 f'状态：{report["status"]}；有效配对：{report["counts"]["paired"]}/30；验收：{report["quality_gate_pass"]}。',
                 '| 维度 | 数值配对 | 普通Kappa（主） | 线性加权Kappa（辅） |', '| --- | ---: | ---: | ---: |']
        for name, value in report['dimensions'].items():
            lines.append(f'| {name} | {value["n_paired"]} | {value["unweighted_kappa"]["value"]} | {value["linear_weighted_kappa"]["value"]} |')
        lines += ['', '未通过原因：' + ', '.join(report['unavailable_reasons']),
                  '差≥2分必须共同复核；全部实际分歧和pending归因按仲裁模板确定，不取平均。',
                  '尚未完成仲裁和分数均衡验收，未生成gold-labels。', '']
        (staging / 'report.md').write_text('\n'.join(lines), encoding='utf-8')
        manifest = _manifest(staging, sources, 'comparison', candidate_manifest, mode=mode)
        _publish(staging, output, sources, manifest)
        return report
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def _gold_version(old, output, candidate_manifest, comparison_hash, created):
    if GOLD_VERSION in old:
        raise ValueError('Gold labels version already recorded; create a new version')
    for heading in ('## 衍生数据集清单', '## 实验记录索引', '## 版本变更日志'):
        if old.count(heading) != 1:
            raise ValueError(f'Expected one VERSION heading: {heading}')
    before, after = old.split('## 实验记录索引', 1)
    if '## 衍生数据集清单' not in before or '## 版本变更日志' not in after:
        raise ValueError('Invalid VERSION section order')
    source = candidate_manifest['source']
    local = output.relative_to(ROOT).as_posix() if output.is_relative_to(ROOT) else str(output)
    entry = f'''### {GOLD_VERSION}

- 母库：`{source['dataset_id']}`；split：`{source['split']}`；完整 HF commit：`{source['revision']}`。
- 直接上游：`{candidate_manifest['derived_version']}`；原始独立标注comparison SHA-256：`{comparison_hash}`；完整路径与哈希见产物manifest。
- 生成日期：{created[:10]}（Asia/Shanghai）；路径：`{local}`；生成条数：30。
- 规则：保留30条候选绑定的真实运行，经两轮独立人工标注、原始逐维Kappa≥0.7与配对覆盖检查、明确仲裁及高低分均衡验收后输出；不再抽样，无新增随机种子。保留双方原标注和仲裁证据，不用仲裁结果重算一致性。
- Rubric：`coding-rubric-v1`；未直接修改锚点，实际分歧提案另存rubric-revision-candidates.json。

'''
    return (before.rstrip() + '\n\n' + entry + '## 实验记录索引' + after).rstrip() + \
        f'\n\n- {created[:10]}（Asia/Shanghai）：新增{GOLD_VERSION}，30条经来源校验和人工仲裁的过程标签；保留原始候选与全部旧版。\n'


def finalize(comparison_dir, decisions_path, output, candidates=OUTPUT, version_path=ROOT / 'VERSION.md'):
    comparison_dir = Path(comparison_dir).resolve()
    selected, candidate_manifest, sources = _context(candidates)
    comparison_manifest = verify_bundle(comparison_dir)
    if comparison_manifest.get('stage') != 'comparison':
        raise ValueError('Expected a frozen pre-adjudication comparison')
    _check_sources(comparison_manifest['source_files_sha256'])
    for path, wanted in comparison_manifest['source_files_sha256'].items():
        _bytes(path, sources, wanted)
    _bytes(comparison_dir / 'manifest.json', sources)
    for name, wanted in comparison_manifest['files_sha256'].items():
        _bytes(_child(comparison_dir, name), sources, wanted)
    wrappers_a = _lines(comparison_dir / 'round-a.jsonl', sources)
    wrappers_b = _lines(comparison_dir / 'round-b.jsonl', sources)
    report = _json(comparison_dir / 'comparison.json', sources)
    decisions = _json(decisions_path, sources)
    if not isinstance(decisions, dict):
        raise ValueError('Adjudication must be a JSON object')
    _future(decisions.get('reviewed_at'))
    run_dirs = [row['run_dir'] for row in wrappers_a + wrappers_b if isinstance(row.get('run_dir'), str)]
    output = _output(output, protected=[candidates, comparison_dir, *run_dirs], allow_data=True)
    version_path = Path(version_path).resolve()
    if version_path.is_relative_to(ROOT / 'data') or version_path.is_relative_to(output):
        raise ValueError('VERSION file points into protected output/data')
    if (str(version_path) in sources or any(version_path.is_relative_to(Path(path).resolve())
                                           for path in [candidates, comparison_dir, *run_dirs])):
        raise ValueError('VERSION file points into a protected source directory/file')
    old_version = version_path.read_text()
    with tempfile.TemporaryDirectory(prefix='gold-final-validate-') as td:
        scratch = Path(td)
        a = _validate_round(wrappers_a, selected, sources, scratch, 'a')
        b = _validate_round(wrappers_b, selected, sources, scratch, 'b')
        fresh = _agreement(a, b, report.get('mode'))
        if fresh != report:
            raise ValueError('Frozen comparison differs from source-validated original reviews')
        result = adjudicate(a, b, report, decisions, digest(comparison_dir / 'comparison.json'))
        if result['status'] != 'gold_ready':
            raise ValueError('Gold labels not ready: ' + ', '.join(result['readiness']['reasons']))
        paths = {wrapper['review']['identity']['instance_id']: wrapper['run_dir'] for wrapper in wrappers_a}
        final_wrappers = [{'run_dir': paths[label['identity']['instance_id']], 'review': label}
                          for label in result['labels']]
        if len(final_wrappers) != 30 or set(paths) != set(selected):
            raise ValueError('Gold export requires exactly the 30 selected tasks')
        _validate_round(final_wrappers, selected, sources, scratch, 'final', require_protocol=False)
    created = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    new_version = _gold_version(old_version, output, candidate_manifest, digest(comparison_dir / 'comparison.json'), created)
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.gold-labels-', dir=output.parent))
    published, version_tmp = False, None
    try:
        _write_lines(staging / 'gold-labels.jsonl', final_wrappers)
        _write_lines(staging / 'round-a.jsonl', wrappers_a)
        _write_lines(staging / 'round-b.jsonl', wrappers_b)
        dump_json(staging / 'pre-adjudication-agreement.json', report)
        dump_json(staging / 'adjudication.json', decisions)
        dump_json(staging / 'readiness.json', result['readiness'])
        dump_json(staging / 'rubric-revision-candidates.json', result['rubric_revision_candidates'])
        manifest = _manifest(staging, sources, 'gold_labels', candidate_manifest,
            derived_version=GOLD_VERSION, num_rows=30, source=candidate_manifest['source'],
            parent={'derived_version': candidate_manifest['derived_version'], 'path': str(Path(candidates).resolve()),
                    'manifest_sha256': digest(Path(candidates) / 'manifest.json')},
            comparison_sha256=digest(comparison_dir / 'comparison.json'),
            selection={'method': 'human independent annotation and explicit adjudication; no further sampling', 'seed': None})
        dump_json(staging / 'manifest.json', manifest)
        verify_bundle(staging)
        _check_sources(sources)
        if version_path.read_text() != old_version:
            raise ValueError('VERSION changed during finalization')
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=version_path.parent,
                                         prefix='.gold-labels-version-', delete=False) as handle:
            version_tmp = Path(handle.name)
            handle.write(new_version)
        if output.exists():
            raise FileExistsError('Output appeared during finalization')
        staging.rename(output)
        published = True
        version_tmp.replace(version_path)
        return result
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
    commands = parser.add_subparsers(dest='command', required=True)
    prepare_parser = commands.add_parser('prepare')
    prepare_parser.add_argument('--run-map', type=Path, required=True)
    compare_parser = commands.add_parser('compare')
    compare_parser.add_argument('--round-a', type=Path, required=True)
    compare_parser.add_argument('--round-b', type=Path, required=True)
    compare_parser.add_argument('--mode', choices=('dual_human', 'self_repeat'), required=True)
    finalize_parser = commands.add_parser('finalize')
    finalize_parser.add_argument('--comparison', type=Path, required=True)
    finalize_parser.add_argument('--decisions', type=Path, required=True)
    finalize_parser.add_argument('--version-file', type=Path, default=ROOT / 'VERSION.md')
    for command in (prepare_parser, compare_parser, finalize_parser):
        command.add_argument('--output', type=Path, required=True)
        command.add_argument('--candidates', type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.command == 'prepare':
        result = prepare(args.run_map, args.output, args.candidates)
        summary = {'ready': len(result['ready_instance_ids']), 'pending': len(result['pending_instance_ids'])}
    elif args.command == 'compare':
        result = compare(args.round_a, args.round_b, args.mode, args.output, args.candidates)
        summary = {'status': result['status'], 'paired': result['counts']['paired'], 'quality_gate_pass': result['quality_gate_pass']}
    else:
        result = finalize(args.comparison, args.decisions, args.output, args.candidates, args.version_file)
        summary = {'status': result['status'], 'count': len(result['labels'])}
    print(json.dumps({'output': str(args.output), **summary}, ensure_ascii=False))


if __name__ == '__main__':
    main()

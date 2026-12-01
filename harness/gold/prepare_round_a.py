"""Build offline human Round-A materials from real, source-bound runs.

This command never invokes an Agent or a Judge, never fills subjective labels,
and never changes the immutable selected dataset or original execution records.
"""
import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from harness.grading.coding_rubric import load_rubric
from harness.gold.gold_workflow import (_bind_run, _bytes, _check_sources, _child, _context,
    _merge_analysis_sources, _output, prepare as prepare_forms)
from harness.grading.judge.judge_prompt import _project
from harness.common.paths import ROOT
from harness.datasets.prepare_gold import OUTPUT
from harness.grading.score_run import build as analyze_run, object_digest
from harness.specialty.specialty_artifacts import digest, dump_json, file_hashes
from harness.common.swebench_artifacts import agent_input

VERSION = 'coding-human-round-a-materials-v1'
JS_PATH = ROOT / 'harness/assets/round_a_page.js'
HTML_PATH = ROOT / 'harness/assets/round_a_page.html'


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate run-map instance ID')
        result[key] = value
    return result


def render_page(payload):
    """Embed data without allowing issue/output text to terminate a script tag."""
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    for char, encoded in (('<', '\\u003c'), ('>', '\\u003e'), ('&', '\\u0026'),
                          ('\u2028', '\\u2028'), ('\u2029', '\\u2029')):
        data = data.replace(char, encoded)
    return HTML_PATH.read_text(encoding='utf-8').replace(
        '@@SCRIPT@@', JS_PATH.read_text(encoding='utf-8'), 1).replace('@@DATA@@', data, 1)


def _official_logs(run_dir, target, staging, sources):
    links = []
    grading = run_dir / 'grading'
    if not grading.is_dir():
        return links
    names = {'invocation.json', 'report.json', 'test_output.txt', 'eval.sh', 'cli.log', 'run_instance.log'}
    for path in sorted(grading.rglob('*')):
        if not path.is_file() or path.name not in names:
            continue
        relative = path.relative_to(run_dir).as_posix()
        content = _bytes(_child(run_dir, relative), sources)
        dest = target / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        links.append({'name': relative, 'href': dest.relative_to(staging).as_posix()})
    return links


def build(run_map_path, output, candidates=OUTPUT):
    selected, candidate_manifest, sources = _context(candidates)
    run_map_path = Path(run_map_path).resolve()
    mapping = json.loads(_bytes(run_map_path, sources), object_pairs_hook=_unique)
    if not isinstance(mapping, dict) or set(mapping) != set(selected):
        raise ValueError('Run map must contain exactly the selected 30 instance IDs')
    if any(value is not None and (not isinstance(value, str) or not value.strip()) for value in mapping.values()):
        raise ValueError('Run map values must be real directories or null')
    output = _output(output, protected=[candidates, *(v for v in mapping.values() if v)])
    for path in (Path(__file__), JS_PATH, HTML_PATH, ROOT / 'harness/grading/judge/judge_prompt.py'):
        _bytes(path, sources)
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.round-a-materials-', dir=output.parent))
    cases, valid_map = [], {key: None for key in selected}
    try:
        for index, (key, row) in enumerate(selected.items(), 1):
            case = {'instance_id': key, 'task': agent_input(row), 'status': 'pending_run',
                    'annotatable': False, 'run_dir': mapping[key], 'template': None,
                    'hard': {'status': 'not_available', 'resolved': None, 'reason': '尚无对应真实运行'},
                    'events': [], 'sources': {}, 'official_logs': [], 'projection_issues': [],
                    'omissions': [], 'note': '等待真实运行，未生成标签'}
            cases.append(case)
            if mapping[key] is None:
                continue
            try:
                run_dir = _bind_run(mapping[key], row, sources)
                target = staging / 'cases' / f'{index:04d}'
                target.mkdir(parents=True)
                analysis = target / 'analysis'
                score = analyze_run(run_dir, analysis)
                evidence = json.loads((analysis / 'evidence.json').read_text())
                _merge_analysis_sources(analysis, sources)
                raw = _bytes(run_dir / 'events.jsonl', sources, evidence['identity']['events_sha256'])
                events = [json.loads(line) for line in raw.decode('utf-8').splitlines()]
                projection, omissions = _project(events)
                dump_json(target / 'observable-events.json', projection)
                case.update(run_dir=str(run_dir), hard=score['hard'], sources=evidence['sources'],
                            events=projection['events'], projection_issues=projection['issues'],
                            omissions=omissions, official_logs=_official_logs(run_dir, target, staging, sources),
                            observable_events_href=(target / 'observable-events.json').relative_to(staging).as_posix())
                if (score['hard']['status'] == 'invalid' or projection['needs_review']
                        or not evidence['trace']['integrity']['structurally_valid']):
                    case.update(status='needs_review', note='证据矛盾、事件计数/结构校验失败或可见轨迹有缺口，先修复材料再完成A轮')
                else:
                    valid_map[key] = str(run_dir)
                    case.update(status='ready' if score['hard']['status'] in ('resolved', 'unresolved') else 'ready_ungraded',
                                annotatable=True, note='按实际证据人工填写；未判分不能补成硬0')
            except (OSError, ValueError, KeyError, TypeError) as exc:
                case.update(status='needs_review', annotatable=False,
                            note=f'来源或证据校验失败（{type(exc).__name__}），未生成标签')

        dump_json(staging / 'run-map.validated.json', valid_map)
        if any(valid_map.values()):
            # prepare_forms binds its map as a source. Rebase only this generated
            # internal artifact's path before publication, retaining its exact hash.
            with tempfile.TemporaryDirectory(prefix='round-a-map-') as td:
                temporary_map = Path(td) / 'map.json'
                temporary_map.write_bytes((staging / 'run-map.validated.json').read_bytes())
                prepare_forms(temporary_map, staging / 'workflow', candidates)
                workflow_path = staging / 'workflow/manifest.json'
                workflow_manifest = json.loads(workflow_path.read_text())
                expected = workflow_manifest['source_files_sha256'].pop(str(temporary_map.resolve()))
                if expected != digest(staging / 'run-map.validated.json'):
                    raise ValueError('Validated run map changed while preparing forms')
                workflow_manifest['source_files_sha256'][str(output / 'run-map.validated.json')] = expected
                dump_json(workflow_path, workflow_manifest)
            wrappers = [json.loads(line) for line in (staging / 'workflow/round-a.jsonl').read_text().splitlines()]
            by_id = {w['review']['identity']['instance_id']: w for w in wrappers}
            for case in cases:
                if case['annotatable']:
                    case['template'] = by_id[case['instance_id']]
            shutil.copyfile(staging / 'workflow/round-a.jsonl', staging / 'round-a.template.jsonl')
        else:
            (staging / 'round-a.template.jsonl').write_text('')
        created = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
        rubric = load_rubric()
        for case in cases:
            case['failure_tags'] = list(rubric['failure_tags'])
        counts = {'selected': len(cases), 'annotatable': sum(c['annotatable'] for c in cases),
                  'graded': sum(c['hard']['status'] in ('resolved', 'unresolved') for c in cases),
                  'pending': sum(c['status'] == 'pending_run' for c in cases),
                  'needs_review': sum(c['status'] == 'needs_review' for c in cases), 'human_labels': 0}
        payload = {'materials_version': VERSION, 'created_at': created,
                   'package_id': object_digest({'round': 'A', 'candidate': candidate_manifest['derived_version'],
                       'identities': [c['template']['review']['identity'] if c['template'] else c['instance_id'] for c in cases]}),
                   'round': 'A', 'annotation_mode': 'self_repeat', 'counts': counts,
                   'cases': cases, 'rubric': rubric, 'gold_exported': False}
        dump_json(staging / 'materials.json', payload)
        (staging / 'index.html').write_text(render_page(payload), encoding='utf-8')
        (staging / 'README.md').write_text(
            '# A轮人工标注材料\n\n打开index.html，先读官方结果/未判分原因，再完整看可见轨迹，按Rubric填写。'
            '本包没有Judge预评分。浏览器草稿只保存在本机，请经常导出JSON备份。\n\n'
            '每条完成后点击“完成本例”，实际完成时间此时记录；全部30条完成后导出A轮JSONL并封存。'
            '至少等待7整天，再使用独立的B轮空白材料，B轮不看A标签。\n\n'
            f'当前可标注{counts["annotatable"]}/30，已有有效官方结果{counts["graded"]}/30；'
            '未判分为null，不是失败0分。存在来源/轨迹问题的条目先补材料。\n', encoding='utf-8')
        manifest = {'materials_version': VERSION, 'stage': 'human_round_a_materials', 'round': 'A',
                    'created_at': created, 'timezone': 'Asia/Shanghai', 'counts': counts,
                    'candidate_version': candidate_manifest['derived_version'],
                    'package_id': payload['package_id'], 'source_files_sha256': sources,
                    'gold_exported': False, 'judge_scores_included': False, 'files_sha256': file_hashes(staging)}
        dump_json(staging / 'manifest.json', manifest)
        _check_sources(sources)
        if output.exists():
            raise FileExistsError('Output appeared during materials construction')
        staging.rename(output)
        return manifest
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-map', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--candidates', type=Path, default=OUTPUT)
    args = parser.parse_args()
    result = build(args.run_map, args.output, args.candidates)
    print(json.dumps({'output': str(args.output), 'counts': result['counts'], 'gold_exported': False}, ensure_ascii=False))


if __name__ == '__main__':
    main()

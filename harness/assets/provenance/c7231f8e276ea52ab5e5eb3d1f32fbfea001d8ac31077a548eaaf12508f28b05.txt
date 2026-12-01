"""Compare source-verified human gold with versioned Judge results, without model calls."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from harness.coding_rubric import load_rubric
from harness.gold_adjudication import adjudicate
from harness.gold_workflow import (_agreement, _bytes, _check_sources, _child, _context,
    _future, _json, _lines, _output, _validate_round)
from harness.judge_client import load_config
from harness.judge_metrics import compare_judge_reviews
from harness.openhands_config import ROOT
from harness.prepare_gold import OUTPUT
from harness.score_run import object_digest
from harness.specialty_artifacts import digest, dump_json, file_hashes, verify_bundle
from harness.swebench_artifacts import agent_input

VERSION = 'coding-judge-calibration-v1'


def _bundle(folder, sources):
    folder = Path(folder).resolve()
    manifest = verify_bundle(folder)
    _bytes(folder / 'manifest.json', sources)
    for name, wanted in manifest['files_sha256'].items():
        _bytes(_child(folder, name), sources, wanted)
    original = manifest.get('source_files_sha256')
    if not isinstance(original, dict) or not original:
        raise ValueError('A provenance source-file inventory is required')
    _check_sources(original)
    for path, wanted in original.items():
        _bytes(path, sources, wanted)
    return manifest


def _gold(folder, candidates, selected, candidate_manifest, sources, scratch):
    manifest = _bundle(folder, sources)
    if (manifest.get('stage') != 'gold_labels' or manifest.get('gold_exported') is not True
            or manifest.get('num_rows') != 30 or manifest.get('derived_version') != 'coding-agent-gold-labels-v1'):
        raise ValueError('Expected finalized 30-case human gold, not candidates')
    if (manifest.get('source') != candidate_manifest['source']
            or manifest.get('parent', {}).get('manifest_sha256') != digest(Path(candidates) / 'manifest.json')
            or Path(manifest.get('parent', {}).get('path', '')).resolve() != Path(candidates).resolve()):
        raise ValueError('Gold candidate provenance differs from the selected baseline')
    wrappers_a = _lines(folder / 'round-a.jsonl', sources)
    wrappers_b = _lines(folder / 'round-b.jsonl', sources)
    original = _json(folder / 'pre-adjudication-agreement.json', sources)
    decisions = _json(folder / 'adjudication.json', sources)
    final = _lines(folder / 'gold-labels.jsonl', sources)
    _future(decisions.get('reviewed_at'))
    a = _validate_round(wrappers_a, selected, sources, scratch, 'gold-a')
    b = _validate_round(wrappers_b, selected, sources, scratch, 'gold-b')
    if _agreement(a, b, original.get('mode')) != original:
        raise ValueError('Gold original agreement does not reproduce from its human reviews')
    comparison_hash = digest(folder / 'pre-adjudication-agreement.json')
    if manifest.get('comparison_sha256') != comparison_hash:
        raise ValueError('Gold comparison checksum mismatch')
    result = adjudicate(a, b, original, decisions, comparison_hash)
    if result['status'] != 'gold_ready' or _json(folder / 'readiness.json', sources) != result['readiness']:
        raise ValueError('Gold adjudication/readiness does not reproduce')
    paths = {w['review']['identity']['instance_id']: w['run_dir'] for w in wrappers_a}
    expected = [{'run_dir': paths[r['identity']['instance_id']], 'review': r} for r in result['labels']]
    if final != expected or set(paths) != set(selected):
        raise ValueError('Gold labels differ from the source-verified adjudication')
    reviews = _validate_round(final, selected, sources, scratch, 'gold-final', require_protocol=False)
    return final, reviews, original, manifest


def _judge(folder, wrapper, selected, sources, scratch, index):
    from harness import judge_prompt
    folder = Path(folder).resolve()
    manifest = _bundle(folder, sources)
    if (manifest.get('stage') != 'judge_result' or manifest.get('status') != 'scored_candidate'
            or manifest.get('mode') not in ('live', 'replay')):
        raise ValueError('Calibration requires validated scored Judge results')
    review = _json(folder / 'review.json', sources)
    identity = wrapper['review']['identity']
    if (manifest.get('identity') != identity or review.get('identity') != identity
            or review.get('reviewer', {}).get('kind') != 'agent' or review.get('gold_status') == 'gold'):
        raise ValueError('Judge identity or agent reviewer differs from the gold run')
    if (review.get('trace_assessment', {}).get('complete_for_scoring') is not True
            or any(item.get('status') == 'insufficient_evidence' for item in review.get('dimensions', {}).values())):
        raise ValueError('Judge has incomplete evidence and still requires review')
    if Path(manifest.get('source_run_dir', '')).resolve() != Path(wrapper['run_dir']).resolve():
        raise ValueError('Judge source run directory differs from its gold annotation')
    prefix = f'judge-{index}'
    _validate_round([{'run_dir': wrapper['run_dir'], 'review': review}], selected, sources,
                    scratch, prefix, require_protocol=False)
    checked = scratch / f'{prefix}-0-analysis'
    evidence = _json(folder / 'evidence.json', sources)
    if evidence != json.loads((checked / 'evidence.json').read_text()):
        raise ValueError('Judge evidence differs from current source evidence')
    if _json(folder / 'score.json', sources) != json.loads((checked / 'score.json').read_text()):
        raise ValueError('Judge score does not reproduce from its review and official result')
    config_path = Path(manifest.get('judge_config_path', '')).resolve()
    if not config_path.is_file() or manifest.get('judge_config_sha256') != digest(config_path):
        raise ValueError('Judge configuration checksum is missing or differs from its source')
    _bytes(config_path, sources, manifest.get('judge_config_sha256'))
    config = load_config(config_path)
    if manifest.get('model_id') != config['model_id']:
        raise ValueError('Judge model differs from its configuration snapshot')
    prompt_hash = object_digest({'prompt_version': judge_prompt.PROMPT_VERSION,
                                'prompt': judge_prompt.PROMPT_TEXT,
                                'examples_sha256': digest(judge_prompt.EXAMPLES_PATH)})
    if manifest.get('prompt_sha256') != prompt_hash:
        raise ValueError('Judge prompt fingerprint differs from the current version')
    for path in (judge_prompt.EXAMPLES_PATH, ROOT / 'harness/judge_prompt.py', ROOT / 'harness/judge_client.py'):
        _bytes(path, sources)
    task = agent_input(selected[identity['instance_id']])
    if _json(folder / 'task.json', sources) != task:
        raise ValueError('Judge issue/task differs from its immutable dataset input')
    events_content = _bytes(Path(wrapper['run_dir']) / 'events.jsonl', sources, identity['events_sha256'])
    if _bytes(folder / 'events.jsonl', sources) != events_content:
        raise ValueError('Judge archived trajectory differs from its source')
    events = [json.loads(line) for line in events_content.decode('utf-8').splitlines() if line.strip()]
    rubric = load_rubric()
    rebuilt = judge_prompt.build_request(task['problem_statement'], events, identity,
        evidence['sources']['hard'], rubric, run_evidence=evidence['sources']['run'],
        max_input_bytes=config['max_input_bytes'])
    if rebuilt['projection']['needs_review']:
        raise ValueError('Judge projected evidence requires review and cannot qualify for calibration')
    request = _json(folder / 'request.json', sources)
    if (request != rebuilt or manifest.get('input_sha256') != rebuilt['input_sha256']
            or manifest.get('example_instance_ids') != rebuilt['example_instance_ids']):
        raise ValueError('Judge request/input/example binding does not reproduce')
    response = _json(folder / 'response.json', sources)
    if (not isinstance(response.get('model'), str) or not response['model'].strip()
            or manifest.get('returned_model') != response['model']):
        raise ValueError('Judge returned model identity is missing or inconsistent')
    parsed = judge_prompt.parse_response(response.get('content'), identity=identity,
        hard=evidence['sources']['hard'], trace=evidence['trace'], rubric=rubric,
        sources=evidence['sources'], model_id=config['model_id'], reviewed_at=review.get('reviewed_at'),
        projection=rebuilt['projection'])
    if parsed != review:
        raise ValueError('Judge review differs from its validated response')
    return review, manifest, response['model']


def _report(result):
    lines = ['# LLM-as-Judge校准报告', '',
             f'黄金标注来源：`{result["gold_annotation_mode"]}`；配对：{result["counts"]["paired"]}/30。',
             f'校准通过：{result["calibration_pass"]}；可进入人工抽查的试用：{result["eligible_for_pilot"]}。',
             '**不是独立泛化验证，也不批准完全替代人工。**', '',
             '| 维度 | 黄金数值标签 | 数值配对 | 完全一致率 | Ordinal Alpha |',
             '| --- | ---: | ---: | ---: | ---: |']
    for name, item in result['dimensions'].items():
        lines.append(f'| {name} | {item["human_numeric"]} | {item["n_paired"]} | '
                     f'{item["exact_agreement"]} | {item["ordinal_alpha"]["value"]} |')
    lines += ['', '完全一致率分母包含所有可数值评分的黄金标签；Judge弃权和缺失计未命中。',
              'Alpha只使用有效数值配对，未定义时保留null；不适用不补零。',
              '阻止通过的原因：' + (', '.join(result['unavailable_reasons']) or '无'),
              '同一批30条上的反复提示词优化只能报告校准；另留未参与调参的人工标注样本验证泛化。',
              '哈希校验验证本地记录的一致性，不独立证明人员身份、盲标或服务端模型执行真实性。', '']
    return '\n'.join(lines)


def build(gold_dir, judge_map_path, output, candidates=OUTPUT):
    """Revalidate finalized gold, Judge provenance and metrics; never run a model."""
    gold_dir, judge_map_path = Path(gold_dir).resolve(), Path(judge_map_path).resolve()
    selected, candidate_manifest, sources = _context(candidates)
    mapping = _json(judge_map_path, sources)
    if (not isinstance(mapping, dict) or any(key not in selected for key in mapping)
            or any(not isinstance(value, str) or not value.strip() for value in mapping.values())):
        raise ValueError('Judge map must map selected instance IDs to result directories')
    output = _output(output, protected=[gold_dir, candidates, *mapping.values()])
    with tempfile.TemporaryDirectory(prefix='judge-calibration-validate-') as td:
        scratch = Path(td)
        wrappers, gold_reviews, original, gold_manifest = _gold(gold_dir, candidates, selected,
                                                               candidate_manifest, sources, scratch)
        _output(output, protected=[w['run_dir'] for w in wrappers])
        indexed = {w['review']['identity']['instance_id']: w for w in wrappers}
        judge_reviews, manifests, actual_models = [], [], set()
        for i, key in enumerate(sorted(mapping)):
            review, manifest, actual_model = _judge(mapping[key], indexed[key], selected, sources, scratch, i)
            judge_reviews.append(review)
            manifests.append(manifest)
            actual_models.add(actual_model)
    fingerprints = {(m['judge_config_sha256'], m['prompt_sha256'], m['model_id']) for m in manifests}
    if len(fingerprints) > 1 or len(actual_models) > 1:
        raise ValueError('One calibration requires a single model, configuration and prompt version')
    examples = sorted({key for m in manifests for key in m['example_instance_ids']})
    result = compare_judge_reviews(gold_reviews, judge_reviews, excluded_example_instance_ids=examples)
    result.update(calibration_version=VERSION, metric_thresholds_pass=result['calibration_pass'],
                  gold_annotation_mode=original['mode'], gold_version=gold_manifest['derived_version'],
                  gold_manifest_sha256=digest(gold_dir / 'manifest.json'),
                  independent_validation=False, full_replacement_approved=False,
                  sample_role='calibration_not_held_out_validation',
                  judge_config_sha256=manifests[0]['judge_config_sha256'] if manifests else None,
                  prompt_sha256=manifests[0]['prompt_sha256'] if manifests else None,
                  requested_model=manifests[0]['model_id'] if manifests else None,
                  returned_models=sorted(actual_models),
                  provider_model_alias_differs=bool(manifests and actual_models != {manifests[0]['model_id']}),
                  example_instance_ids=examples,
                  evidence_basis='source-validated local records; human independence and transport mode are recorded declarations')
    if any(m['mode'] != 'live' for m in manifests):
        result['unavailable_reasons'].append('replay_results_exploratory_only')
    result['calibration_pass'] = not result['unavailable_reasons']
    result['eligible_for_pilot'] = result['calibration_pass']
    for name in ('harness/calibrate_judge.py', 'harness/judge_metrics.py'):
        _bytes(ROOT / name, sources)
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.judge-calibration-', dir=output.parent))
    try:
        dump_json(staging / 'calibration.json', result)
        dump_json(staging / 'judge-map.json', mapping)
        (staging / 'report.md').write_text(_report(result), encoding='utf-8')
        manifest = {'analysis_version': VERSION, 'stage': 'judge_calibration',
                    'created_at': datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(), 'timezone': 'Asia/Shanghai',
                    'gold_manifest_sha256': result['gold_manifest_sha256'], 'source_files_sha256': sources,
                    'gold_exported': False, 'full_replacement_approved': False,
                    'calibration_pass': result['calibration_pass'], 'files_sha256': file_hashes(staging)}
        dump_json(staging / 'manifest.json', manifest)
        verify_bundle(staging)
        _check_sources(sources)
        if output.exists():
            raise FileExistsError('Output appeared during calibration')
        staging.rename(output)
        return result
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gold', type=Path, required=True)
    parser.add_argument('--judge-map', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--candidates', type=Path, default=OUTPUT)
    args = parser.parse_args()
    result = build(args.gold, args.judge_map, args.output, args.candidates)
    print(json.dumps({'output': str(args.output), 'calibration_pass': result['calibration_pass'],
                      'eligible_for_pilot': result['eligible_for_pilot'], 'full_replacement_approved': False},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()

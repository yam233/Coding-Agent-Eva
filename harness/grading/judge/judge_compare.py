"""Prepare or compare two fixed Judge conditions on the same existing traces."""
import argparse
import hashlib
import json
from pathlib import Path

from harness.common.paths import ROOT
from harness.cost_report import build_report
from harness.grading.coding_rubric import DIMENSIONS
from harness.grading.hard_grade import load_hard_grade
from harness.grading.judge.judge_replay import replay_binding
from harness.grading.judge import cache, judge_client, judge_run, policy
from harness.grading.score_run import digest, dump
from harness.runtime.usage import estimate_request, normalize_usage, settle_token_reservation, strict_json
from harness.specialty.specialty_artifacts import verify_bundle

CONFIG = ROOT / 'config/judge-comparison-v1.json'
CONDITIONS = {v: ROOT / f'config/judge-{v}.json' for v in ('v1', 'v2')}


def _read(path):
    return strict_json(path.read_bytes())


def _cell(run, instance, version, output, live, replays):
    config = CONDITIONS[version]
    prepared = output / 'prepared' / instance / version
    manifest = judge_run.prepare(run, prepared, config)
    key = manifest['identity']['instance_id'] + '/' + version
    mode = 'live' if key in live else 'replay' if key in replays else 'prepare'
    cfg = judge_client.load_config(config)
    limits = {k: cfg[k] for k in ('max_input_bytes', 'max_output_tokens', 'timeout_seconds', 'num_retries',
                                  'max_response_bytes', 'observation_excerpt') if k in cfg}
    row = {'cell': key, 'instance_id': manifest['identity']['instance_id'], 'version': version,
           'source_run': str(run), 'config': str(config), 'limits': limits, 'mode': mode, 'prepared': str(prepared),
           'prepared_manifest_sha256': digest(prepared / 'manifest.json'),
           'condition': manifest['condition'], 'identity': manifest['identity'],
           'cache_key': manifest['cache_key'], 'wire_sha256': manifest['wire_sha256'],
           'evidence_sha256': digest(prepared / 'evidence.json'), 'status': manifest['status'],
           'wire_bytes': None, 'input_bound': None, 'output_cap': None, 'token_bound': None,
           'replay': None}
    if manifest['cache_key'] is not None:
        body = judge_client.wire_body(_read(prepared / 'request.json')['messages'], cfg)
        if hashlib.sha256(body).hexdigest() != manifest['wire_sha256']:
            raise ValueError('Estimated Judge wire body differs from prepared request')
        input_bound, cap = estimate_request(body, cfg['max_output_tokens'])
        row.update(wire_bytes=len(body), input_bound=input_bound, output_cap=cap, token_bound=input_bound + cap)
        if mode == 'replay':
            row['replay'] = replay_binding(replays[key], prepared, dict(manifest, max_response_bytes=cfg['max_response_bytes']))
    return row


def _check_plan(plan_path, expected, rows):
    if _read(plan_path) != expected or digest(CONFIG) != expected['comparison_config_sha256']:
        raise ValueError('Comparison plan changed')
    for row in rows:
        run, prepared = Path(row['source_run']), Path(row['prepared'])
        if digest(prepared / 'manifest.json') != row['prepared_manifest_sha256']:
            raise ValueError('Prepared comparison manifest changed')
        m = verify_bundle(prepared)
        judge_run._check(m['source_files_sha256'])
        evidence = _read(prepared / 'evidence.json')
        metadata = _read(run / 'run.json')
        if load_hard_grade(run, metadata) != evidence['sources']['hard']:
            raise ValueError('Official hard evidence changed since preparation')
        if metadata.get('config', {}).get('terminal_policy') is not None and (
                (run / 'terminal-views.jsonl').exists() != (str(run / 'terminal-views.jsonl') in m['source_files_sha256'])):
            raise ValueError('Terminal evidence changed since preparation')
        replay = row['replay']
        if replay and replay_binding(Path(replay['path']), prepared, dict(m, max_response_bytes=row['limits']['max_response_bytes'])) != replay:
            raise ValueError('Bound comparison response changed')


def _result(row, folder, manifest):
    receipt = _read(folder / 'receipt.json')
    response = _read(folder / 'response.json') if (folder / 'response.json').is_file() else {}
    review = _read(folder / 'review.json') if (folder / 'review.json').is_file() else {}
    request = _read(folder / 'request.json') if (folder / 'request.json').is_file() else {}
    replay = row['replay']
    attempted = receipt['transport_attempted']
    normalized = response.get('usage_normalized', normalize_usage(None))
    return {'cell': row['cell'], 'version': row['version'], 'instance_id': row['instance_id'],
            'artifact': str(folder), 'status': manifest['status'], 'provenance': replay['kind'] if replay else manifest['mode'],
            'model_answer': replay['model_answer'] if replay else manifest['mode'] in ('live', 'cache_reused') and bool(review),
            'wire_bytes': row['wire_bytes'], 'token_bound': row['token_bound'],
            'projection_issues': request.get('projection', {}).get('issues'), 'parsed': bool(review),
            'failure': _read(folder / 'failure.json') if (folder / 'failure.json').is_file() else None,
            'finish_reason': response.get('finish_reason'), 'transport_attempted': attempted,
            'attempt_id': receipt['attempt_id'], 'transport_elapsed_seconds': manifest['phase_elapsed_seconds']['transport'],
            'new_usage': normalized if attempted else None,
            'scores': {name: review.get('dimensions', {}).get(name, {}).get('score') for name in DIMENSIONS}}


def build(runs, output, *, live=(), replays=None, cache_dir=None, max_cases=None, max_total_tokens=None):
    settings = CONFIG.read_bytes()
    limits = strict_json(settings)
    max_cases = limits['max_cases'] if max_cases is None else max_cases
    budget = limits['max_total_tokens'] if max_total_tokens is None else max_total_tokens
    if (limits['version'] != 'judge-comparison-v1' or limits['max_paid_slots'] != 3 or limits['concurrency'] != 1
            or type(max_cases) is not int or not 1 <= max_cases <= 3 or type(budget) is not int or budget <= 0):
        raise ValueError('Invalid comparison limits')
    runs = [Path(r).resolve() for r in runs]
    if not 1 <= len(runs) <= max_cases:
        raise ValueError('Comparison case count exceeds its bound')
    ids = [judge_run._task(r)[1]['instance_id'] for r in runs]
    if len(ids) != len(set(ids)):
        raise ValueError('Comparison requires one verified run per instance')
    live, replays = list(live), dict(replays or {})
    choices = {instance + '/' + v for instance in ids for v in CONDITIONS}
    if (len(live) > limits['max_paid_slots'] or len(live) != len(set(live)) or set(live) & replays.keys()
            or (set(live) | replays.keys()) - choices):
        raise ValueError('Unknown, duplicate or excessive comparison slots')
    output = Path(output).resolve()
    cache_dir = Path(cache_dir or cache.DEFAULT_DIR).resolve()
    protected = [*runs, (ROOT / 'data').resolve()]
    for path in map(Path, replays.values()):
        folder = path.resolve() if path.is_dir() else path.resolve().parent
        if (folder / 'manifest.json').exists():
            protected.append(folder)
    if (any(path.is_relative_to(p) for path in (output, cache_dir) for p in protected)
            or output.is_relative_to(cache_dir) or cache_dir.is_relative_to(output)):
        raise ValueError('Comparison paths overlap protected artifacts')
    output.mkdir(parents=True, exist_ok=False)
    rows = []
    for run, instance in zip(runs, ids):
        pair = [_cell(run, instance, v, output, live, replays) for v in CONDITIONS]
        if pair[0]['evidence_sha256'] != pair[1]['evidence_sha256']:
            raise ValueError('Case evidence changed between conditions')
        rows.extend(pair)
    paid = [r for r in rows if r['mode'] == 'live']
    bound = sum(r['token_bound'] for r in paid if r['token_bound'] is not None)
    plan = {**limits, 'comparison_config_sha256': hashlib.sha256(settings).hexdigest(), 'max_cases': max_cases, 'max_total_tokens': budget,
            'planned_cases': len(runs), 'planned_paid_slots': len(paid), 'planned_paid_token_bound': bound,
            'cache_dir': str(cache_dir), 'cells': rows}
    plan_path = output / 'plan.json'
    dump(plan_path, plan)
    if (any(r['cache_key'] is None for r in paid) or bound > budget):
        raise ValueError('Comparison paid plan unprepared or exceeds total token bound')

    def check_plan():
        _check_plan(plan_path, plan, rows)

    check_plan()
    slots = {(r['source_run'], r['config']): r['cache_key'] for r in paid}
    admission = policy.Admission(slots, purpose='diagnostic', expected_keys=slots, check_plan=check_plan) if slots else None
    results, journals, manifests = [], [], {}
    accounted, budget_stop = 0, None
    for row in rows:
        folder = Path(row['prepared'])
        manifest = _read(folder / 'manifest.json')
        blocked = row['mode'] == 'live' and (budget_stop is not None or accounted + row['token_bound'] > budget)
        if row['mode'] != 'prepare' and row['cache_key'] and not blocked:
            folder = output / 'results' / row['instance_id'] / row['version']
            if row['mode'] == 'live':
                manifest = judge_run.run(row['source_run'], folder, row['config'], cache_dir=cache_dir, admission=admission)
            else:
                replay = row['replay']
                manifest = judge_run.run(row['source_run'], folder, row['config'], response_path=replay['path'],
                                         _response_sha256=replay['sha256'])
            if manifest['cache_key'] != row['cache_key'] or manifest['wire_sha256'] != row['wire_sha256']:
                raise ValueError('Comparison result differs from frozen request')
        result = _result(row, folder, manifest)
        if blocked:
            result['status'] = 'budget_blocked'
        if result['transport_attempted']:
            journals.append(cache_dir / 'attempts' / (result['attempt_id'] + '.json'))
            charge, overrun = settle_token_reservation(result['new_usage'], row['input_bound'], row['output_cap'])
            accounted += charge
            if overrun:
                budget_stop = 'token_reservation_exceeded'
        results.append(result)
        manifests[folder] = manifest
    check_plan()
    if any(verify_bundle(folder) != m for folder, m in manifests.items()):
        raise ValueError('Judge cell changed before comparison publication')
    counts = dict.fromkeys(DIMENSIONS, 0)
    pairs = []
    for a, b in zip(results[::2], results[1::2]):
        delta = {}
        for name in DIMENSIONS:
            valid = all(r['status'] == 'scored_candidate' and r['model_answer'] and type(r['scores'][name]) is int
                        for r in (a, b))
            delta[name] = b['scores'][name] - a['scores'][name] if valid else None
            counts[name] += int(valid)
        pairs.append({'instance_id': a['instance_id'], 'v2_minus_v1': delta})
    cost_groups = build_report(judges=[r['artifact'] for r in results], judge_attempts=journals)['judge']
    summary = {'accounted_tokens': accounted, 'budget_stop': budget_stop, 'cost_groups': cost_groups,
               'planned_cases': len(runs), 'planned_cells': len(rows), 'transport_attempts': sum(
        r['transport_attempted'] for r in results), 'numeric_pairs': counts, 'pairs': pairs, 'cells': results,
        'plan_sha256': digest(plan_path), 'calibrated': False}
    dump(output / 'comparison.json', summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runs', nargs='+', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--max-cases', type=int)
    parser.add_argument('--max-total-tokens', type=int)
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--live', action='append', default=[], metavar='INSTANCE/v1|v2')
    parser.add_argument('--replay', nargs=2, action='append', default=[], metavar=('INSTANCE/v1|v2', 'RESPONSE'))
    args = parser.parse_args()
    if len(dict(args.replay)) != len(args.replay):
        parser.error('Duplicate replay slot')
    result = build(args.runs, args.output, live=args.live, replays=dict(args.replay), cache_dir=args.cache_dir,
                   max_cases=args.max_cases, max_total_tokens=args.max_total_tokens)
    print(json.dumps({k: result[k] for k in ('planned_cases', 'planned_cells', 'transport_attempts', 'numeric_pairs')}))


if __name__ == '__main__':
    main()

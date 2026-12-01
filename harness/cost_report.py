"""Read Agent runs, batch run maps and Judge artifacts. Prints a JSON cost report."""

import argparse
from collections import Counter
import hashlib
import json
import re
from pathlib import Path

from harness.grading.hard_grade import _child, load_hard_grade
from harness.grading.judge import attempts as judge_journal
from harness.runtime.run_gold_task import agent_condition
from harness.runtime.usage import (
    METRICS, aggregate_usage, fingerprint, interrupted_usage, normalize_usage, strict_json, validate_normalized_usage,
)


def _read(path):
    return json.loads(path.read_bytes())


def _agent_usage(folder, run):
    if run.get('usage_summary_file') is None:
        count = (run.get('model_transport') or {}).get('summary', {}).get('attempts')
        return {'attempts': count, 'unknown_usage_attempts': count, 'known_subtotals': {},
                'totals': {k: 0 if count == 0 else None for k in METRICS}, 'retry_attempts': None}
    if run['usage_summary_file'] != 'usage-summary.json':
        raise ValueError('Unexpected run usage summary reference')
    raw = (folder / 'usage-summary.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != run['usage_summary_sha256']:
        raise ValueError('Usage summary differs from recorded run')
    value = json.loads(raw)
    if value.get('version') != 'usage-summary-v1':
        raise ValueError('Unknown usage summary version')
    return value


def _row(folder, run, condition, reused, status, summary, phases=None):
    hard = load_hard_grade(folder, run)
    return {'source_run': str(folder), 'run_id': run['run_id'], 'instance_id': run['instance_id'],
            'condition': condition, 'reused': reused, 'status': status, 'usage': summary,
            'hard_status': hard['status'], 'resolved': hard['status'] == 'resolved' and hard['resolved'] is True,
            'phase_elapsed_seconds': phases or {}}


def _judge_artifact(folder, name, manifest):
    path = folder / name
    bindings = manifest.get('files_sha256', {})
    if not isinstance(bindings, dict):
        raise ValueError('Invalid Judge artifact hash map')
    if not path.is_file():
        if name in bindings:
            raise ValueError('Missing bound Judge artifact: ' + name)
        return {}
    raw = path.read_bytes()
    if 'files_sha256' in manifest and bindings.get(name) != hashlib.sha256(raw).hexdigest():
        raise ValueError('Judge artifact differs from manifest: ' + name)
    result = strict_json(raw)
    if not isinstance(result, dict):
        raise ValueError('Invalid Judge artifact: ' + name)
    return result


def _judge_usage(normalized, attempted):
    return dict(aggregate_usage([normalized] if attempted else []), attempts=int(attempted),
                retry_attempts=0, unknown_usage_attempts=int(attempted and normalized.get('total_tokens') is None))


def _judge_row(folder):
    manifest = _read(folder / 'manifest.json')
    source = Path(manifest['source_run_dir']).resolve()
    run_path = source / 'run.json'
    raw = run_path.read_bytes()
    binding = 'legacy_unverified'
    if 'source_files_sha256' in manifest or 'condition' in manifest:
        sources = manifest.get('source_files_sha256')
        if not isinstance(sources, dict) or sources.get(str(run_path)) != hashlib.sha256(raw).hexdigest():
            raise ValueError('Judge source run differs from the recorded hash')
        binding = 'sha256_verified'
    run = strict_json(raw)
    if any(run[k] != manifest['identity'][k] for k in ('run_id', 'instance_id')):
        raise ValueError('Judge source run identity mismatch')
    condition = {k: manifest.get(k) for k in ('judge_version', 'model_id', 'judge_config_sha256',
                                               'prompt_version', 'prompt_sha256', 'policy_sha256')}
    if 'condition' in manifest:
        condition['judge_condition'] = manifest['condition']
    if binding == 'sha256_verified':
        condition['agent_condition'] = fingerprint(agent_condition(run))
    else:
        condition.update(agent_condition=None, legacy_source_identity=manifest['identity'])
    mode = manifest['mode']
    if mode not in ('live', 'replay', 'prepare', 'cache_reused'):
        raise ValueError('Unknown Judge execution mode')
    reused = mode != 'live' or manifest.get('cache_reused') is True
    receipt = _judge_artifact(folder, 'response.json', manifest)
    failure = _judge_artifact(folder, 'failure.json', manifest)
    # The legacy client returned only OpenAI token fields. New clients persist
    # normalized provider metrics under usage_normalized.
    normalized = receipt.get('usage_normalized')
    if normalized is None:
        normalized = normalize_usage(receipt.get('usage'))
    else:
        validate_normalized_usage(normalized)
    execution = _judge_artifact(folder, 'receipt.json', manifest)
    if execution or manifest.get('condition') is not None:
        attempted = execution.get('transport_attempted')
        if (type(attempted) is not bool or execution.get('mode') != mode
                or execution.get('version') != 'judge-execution-receipt-v1' or (reused and attempted)):
            raise ValueError('Invalid Judge execution receipt')
        ident = execution.get('attempt_id')
        if attempted and (not isinstance(ident, str) or not re.fullmatch('[0-9a-f]{32}', ident)):
            raise ValueError('Invalid Judge transport attempt ID')
        if not attempted and ident is not None:
            raise ValueError('Unexpected Judge transport attempt ID')
        if attempted and execution.get('origin') is not None and execution['origin'].get('attempt_id') != ident:
            raise ValueError('Judge execution and origin attempt IDs differ')
    else:
        attempted = not reused and failure.get('stage') != 'prepare'
    summary = _judge_usage(normalized, attempted)
    row = _row(source, run, condition, reused, manifest['status'], summary, manifest.get('phase_elapsed_seconds'))
    row.update(artifact=str(folder), mode=mode, attempt_id=execution.get('attempt_id'), source_run_binding=binding)
    if row['attempt_id']:
        row.update(cache_key=execution.get('cache_key'), wire_sha256=manifest.get('wire_sha256'),
                   identity_sha256=fingerprint(manifest['identity']), usage_sha256=fingerprint(normalized),
                   purpose=execution.get('purpose'), result_dir=str(folder))
    return row


def _journal_row(path, entry):
    cfg = entry['condition']
    condition = {k: cfg[k] for k in ('model_id', 'policy_sha256', 'judge_config_sha256', 'prompt_sha256')}
    condition.update(judge_condition=cfg, agent_condition=entry['agent_condition_sha256'],
                     judge_version=entry['judge_version'], prompt_version=entry['prompt_version'])
    normalized = entry['usage_normalized']
    # An accounting receipt alone cannot establish a source-verified official pass.
    return {**{k: entry[k] for k in ('attempt_id', 'instance_id', 'run_id', 'result_dir', 'cache_key',
                                      'wire_sha256', 'identity_sha256', 'purpose')},
            'source_run': entry['source_run_dir'], 'condition': condition, 'reused': False,
            'status': 'journal_' + entry['state'], 'usage': _judge_usage(normalized, True),
            'hard_status': 'not_verified', 'resolved': None, 'phase_elapsed_seconds': {},
            'artifact': str(path), 'mode': 'live', 'usage_sha256': fingerprint(normalized)}


def _judge_rows(judges, journals):
    rows = [_judge_row(folder) for folder in sorted({Path(p).resolve() for p in judges})]
    seen_journals = {}
    for folder in sorted({Path(p).resolve() for p in journals}):
        if not folder.is_dir() and not folder.is_file():
            raise ValueError('Judge attempt journal path is missing')
        paths = sorted(folder.glob('*.json')) if folder.is_dir() else [folder]
        for path in paths:
            entry = judge_journal.read(path)
            attempt = entry['attempt_id']
            if seen_journals.setdefault(attempt, entry) != entry:
                raise ValueError('Contradictory copies of Judge attempt journal')
            rows.append(_journal_row(path, entry))
    result, counted = [], {}
    for row in rows:
        attempt = row.get('attempt_id')
        if attempt:
            fields = ('source_run', 'run_id', 'instance_id', 'result_dir', 'condition', 'purpose',
                      'cache_key', 'wire_sha256', 'identity_sha256', 'usage_sha256')
            signature = {k: row[k] for k in fields}
            if attempt in counted:
                if signature != counted[attempt]:
                    raise ValueError('Contradictory result and journal for Judge attempt')
                continue
            counted[attempt] = signature
        result.append(row)
    return result


def _sum_complete(values):
    return sum(values) if all(n is not None for n in values) else None


def _groups(rows):
    groups = {}
    for row in rows:
        groups.setdefault(fingerprint(row['condition']), []).append(row)
    result = []
    for key, members in sorted(groups.items()):
        live = [r for r in members if not r['reused']]
        passes = {r['instance_id'] for r in live if r['resolved']}
        usages = [r['usage'] for r in live]
        totals = {m: _sum_complete([u['totals'].get(m) for u in usages]) for m in METRICS}
        known = {}
        for metric in METRICS:
            values = [u['known_subtotals'].get(metric) for u in usages]
            known[metric] = sum(n for n in values if n is not None) if any(n is not None for n in values) else None
        cost = totals['observed_cost_usd']
        result.append({'condition_sha256': key, 'condition': members[0]['condition'],
                       'runs': len(live), 'reused_references': len(members) - len(live),
                       'distinct_resolved': len(passes), 'resolved_instances': sorted(passes),
                       'attempts': _sum_complete([u['attempts'] for u in usages]),
                       'retry_attempts': _sum_complete([u.get('retry_attempts') for u in usages]),
                       'attempts_lower_bound': sum(u.get('attempts_lower_bound', u['attempts']) or 0 for u in usages),
                       'retry_attempts_lower_bound': sum(u.get('retry_attempts_lower_bound', u.get('retry_attempts')) or 0
                                                         for u in usages),
                       'unknown_usage_attempts': _sum_complete([u['unknown_usage_attempts'] for u in usages]),
                       'statuses': dict(Counter(r['status'] for r in live)), 'totals': totals,
                       'known_subtotals': known, 'observed_cost_per_pass_usd': cost / len(passes)
                       if passes and cost is not None else None,
                       'records': [{k:v for k,v in r.items() if k != 'condition'} for r in members]})
    return result


def _interrupted_row(folder, instance, state):
    path = folder / 'runtime-state.json'
    checkpoint = _read(path) if path.is_file() else {}
    if checkpoint and checkpoint.get('instance_id') != instance:
        raise ValueError('Interrupted run checkpoint identity mismatch')
    condition = checkpoint.get('condition')
    key = checkpoint.get('condition_sha256')
    if condition is not None and (not isinstance(condition, dict) or fingerprint(condition) != key):
        raise ValueError('Invalid interrupted run condition fingerprint')
    return {'source_run': str(folder), 'run_id': checkpoint.get('run_id'), 'instance_id': instance,
            'condition': condition, 'condition_sha256': key if condition is not None else None,
            'status': 'unfinalized', 'reused': False, 'hard_status': 'not_evaluated', 'resolved': None,
            'batch_stage': state.get('stage'), 'batch_error': state.get('error_type'),
            'phase_elapsed_seconds': {'batch': state.get('phase_elapsed_seconds', {})},
            'usage': interrupted_usage(folder)}


def _run_record(folder, *, unpublished=False):
    path = folder / 'run.json'
    raw = None
    try:
        raw = path.read_bytes()
        run = json.loads(raw)
        if not isinstance(run, dict) or any(not isinstance(run.get(key), str) or not run[key]
                                            for key in ('instance_id', 'run_id', 'status')):
            raise ValueError('Incomplete final run metadata')
        return run, hashlib.sha256(raw).hexdigest(), None
    except (OSError, ValueError, RecursionError) as error:
        if not unpublished:
            raise
        diagnostic = {'path': str(path), 'type': type(error).__name__}
        if raw is not None:
            diagnostic['sha256'] = hashlib.sha256(raw).hexdigest()
            diagnostic['bytes'] = len(raw)
        return None, None, diagnostic


def _execution_evidence(folder):
    hashes = {}
    paths = [_child(folder, name) for name in ('events.jsonl', 'usage-attempts.jsonl', 'predictions.jsonl', 'patch.diff')]
    grading = _child(folder, 'grading')
    invocation = _child(grading, 'invocation.json')
    if invocation.is_file():
        raw = invocation.read_bytes()
        hashes['grading/invocation.json'] = hashlib.sha256(raw).hexdigest()
        recorded = strict_json(raw)
        reports = recorded.get('instance_reports', []) if isinstance(recorded, dict) else None
        if not isinstance(reports, list):
            raise ValueError('Cannot verify Agent archive grading inventory')
        paths.extend(_child(grading, name) for name in reports)
    for path in paths:
        if path.is_file():
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            hashes[path.relative_to(folder).as_posix()] = digest.hexdigest()
    return hashes


def _coalesce_agent_copies(copies):
    if len(copies) == 1:
        return [copies[0][1]]
    record_hashes = {record_hash for record_hash, row in copies}
    folders = sorted({Path(row['source_run']) for _, row in copies})
    if len(record_hashes) != 1:
        raise ValueError('Conflicting Agent archives for the same execution')
    if len(folders) > 1:
        evidence = _execution_evidence(folders[0])
        if any(_execution_evidence(folder) != evidence for folder in folders[1:]):
            raise ValueError('Conflicting Agent archives for the same execution')

    # Only an explicitly selected location that the official verifier accepts
    # can supply a verdict. A relocated archive by itself keeps its local status.
    rows = [row for _, row in copies]
    verified = [row for row in rows if row['hard_status'] in ('resolved', 'unresolved')]
    if len({row['hard_status'] for row in verified}) > 1:
        raise ValueError('Conflicting Agent verdicts for the same execution')
    references = {}
    for row in verified + rows:
        if row['reused'] in references:
            continue
        if verified and row['hard_status'] != verified[0]['hard_status']:
            row = dict(row, hard_status=verified[0]['hard_status'], resolved=verified[0]['resolved'],
                       hard_source_run=verified[0]['source_run'])
        references[row['reused']] = row
    return references.values()


def build_report(*, runs=(), experiments=(), judges=(), judge_attempts=()):
    selected = {}
    for folder in {Path(p).resolve() for p in runs}:
        run, record_hash, _ = _run_record(folder)
        selected[folder, False] = {}, run, record_hash
    agent_rows, unattributed = [], []
    for experiment in {Path(p).resolve() for p in experiments}:
        mapping = _read(experiment / 'run-map.json')
        states = _read(experiment / 'progress.json')['states']
        if set(mapping) != set(states):
            raise ValueError('Batch case state and run map disagree')
        for instance, ref in mapping.items():
            state = states[instance]
            folder = experiment / 'runs' / instance if ref is None else Path(ref).resolve()
            if ref is None and not folder.exists() and state.get('stage') != 'agent_running':
                continue
            run, record_hash, error = _run_record(folder, unpublished=ref is None)
            if error is not None:
                incomplete = _interrupted_row(folder, instance, state)
                incomplete['final_record_error'] = error
                if incomplete['condition'] is None:
                    unattributed.append(incomplete)
                else:
                    agent_rows.append(incomplete)
                continue
            if run['instance_id'] != instance:
                raise ValueError('Batch run map identity mismatch')
            selected[folder, state.get('reused_historical_run') is True] = state, run, record_hash
    executions = {}
    for (folder, reused), (state, run, record_hash) in sorted(selected.items()):
        condition = agent_condition(run)
        if run.get('condition_sha256', fingerprint(condition)) != fingerprint(condition):
            raise ValueError('Agent condition differs from recorded fingerprint')
        phases = {'runner':run.get('phase_elapsed_seconds', {}), 'batch':state.get('phase_elapsed_seconds', {})}
        row = _row(folder, run, condition, reused, run['status'], _agent_usage(folder, run), phases)
        row.update(termination_reason=run.get('termination_reason'), batch_error=state.get('error_type'))
        executions.setdefault(run['run_id'], []).append((record_hash, row))
    for copies in executions.values():
        agent_rows.extend(_coalesce_agent_copies(copies))
    judge_rows = _judge_rows(judges, judge_attempts)
    groups = _groups(agent_rows)
    if unattributed:
        # These attempts may belong to any Agent condition in the input. Keep
        # each identified group's subtotals visible while its rate is uncertain.
        for group in groups:
            group['observed_cost_per_pass_usd'] = None
            group['cost_per_pass_unavailable_reason'] = 'unfinalized_agent_condition_unknown'
    return {'version': 'cost-report-v1', 'agent': groups, 'judge': _groups(judge_rows),
            'unattributed_agent': unattributed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('run', 'experiment', 'judge', 'judge-attempts'):
        parser.add_argument('--' + arg, action='append', type=Path, default=[], metavar='FILE_OR_DIR' if arg == 'judge-attempts' else 'DIR')
    args = parser.parse_args()
    if not any((args.run, args.experiment, args.judge, args.judge_attempts)):
        parser.error('Provide at least one Agent, Judge result or Judge attempt directory')
    print(json.dumps(build_report(runs=args.run, experiments=args.experiment, judges=args.judge,
                                  judge_attempts=args.judge_attempts),
                     ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()

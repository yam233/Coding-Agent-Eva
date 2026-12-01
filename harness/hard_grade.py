"""Read and validate pinned official SWE-bench reports without re-running grading."""

import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from harness.openhands_config import ROOT

GRADER_COMMIT = '726c5461e2ef52d83cf1ea2107870a8bb3328d57'
GRADER_VERSION = '4.1.0'
GROUPS = ('FAIL_TO_PASS', 'PASS_TO_PASS')
BOUND_FLAGS = {'--predictions_path', '--run_id', '--instance_ids', '--dataset_name', '--split'}


def _child(root, name):
    if (not isinstance(name, str) or not name or '\\' in name or '\x00' in name
            or PurePosixPath(name).is_absolute()
            or any(part in ('', '.', '..') for part in name.split('/'))):
        raise ValueError('Unsafe evidence path')
    root = Path(root).resolve()
    target = root / name
    if (not target.resolve().is_relative_to(root)
            or any(p.is_symlink() for p in [target, *target.parents] if p.is_relative_to(root))):
        raise ValueError('Evidence path escapes its root or uses a symlink')
    return target


def _read(path, hashes, key):
    content = path.read_bytes()
    hashes[key] = hashlib.sha256(content).hexdigest()
    return content.decode('utf-8')


def _json(path, hashes, key):
    result = json.loads(_read(path, hashes, key))
    if not isinstance(result, dict):
        raise ValueError('Expected a JSON object')
    return result


def _rows(path, hashes, key):
    rows = []
    for line in _read(path, hashes, key).splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError('Expected JSONL object records')
        rows.append(row)
    return rows


def _test_ids(value, allow_json=False):
    if allow_json and isinstance(value, str):
        value = json.loads(value)
    if (not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value)
            or len(set(value)) != len(value)):
        raise ValueError('Test identifiers must be a unique string list')
    return value


def _verify_invocation_command(invocation, run_dir, run):
    """Bind the recorded grader invocation to this execution, never execute it."""
    command = invocation.get('command')
    if (not isinstance(command, list) or len(command) < 3
            or any(not isinstance(arg, str) or not arg or '\x00' in arg for arg in command)
            or command[1:3] != ['-m', 'swebench.harness.run_evaluation']
            or not re.fullmatch(r'python(?:\d+(?:\.\d+)*)?(?:\.exe)?', Path(command[0]).name)):
        raise ValueError('Invalid official grader command prefix')
    # Parse complete long-option groups, so an extra instance ID cannot disappear
    # into an ignored positional argument. Normalize --flag=value to detect an
    # overriding duplicate as well as the wrapper's ordinary --flag value form.
    options, current = {}, None
    for arg in command[3:]:
        if arg.startswith('--'):
            name, separator, value = arg.partition('=')
            if name == '--' or name in options:
                raise ValueError('Duplicate or invalid official grader command option')
            if name not in BOUND_FLAGS and any(required.startswith(name) for required in BOUND_FLAGS):
                raise ValueError('Abbreviated critical grader option is not permitted')
            current = name
            options[name] = [value] if separator else []
        else:
            if current is None or arg.startswith('-'):
                raise ValueError('Unexpected positional or short grader option')
            options[current].append(arg)
    for name in BOUND_FLAGS:
        if name not in options or len(options[name]) != 1 or not options[name][0]:
            raise ValueError(f'Expected exactly one value for grader binding option: {name}')
    if not isinstance(run.get('run_id'), str) or not run['run_id']:
        raise ValueError('Execution metadata lacks a run ID')
    if (options['--run_id'][0] != run['run_id']
            or options['--instance_ids'][0] != run['instance_id']
            or options['--split'][0] != 'test'):
        raise ValueError('Grader command run, instance or split differs from execution')
    expected_paths = {
        '--predictions_path': _child(run_dir, 'predictions.jsonl'),
        '--dataset_name': _child(ROOT, run['config']['derived_dataset']) / 'evaluation.jsonl',
    }
    for name, expected in expected_paths.items():
        supplied = Path(options[name][0])
        # grade_swebench invokes the official CLI with cwd=run_dir/grading.
        if not supplied.is_absolute():
            supplied = run_dir / 'grading' / supplied
        if supplied.resolve() != expected.resolve():
            raise ValueError(f'Grader command path differs from execution source: {name}')


def _dataset_row(run, output):
    dataset = _child(ROOT, run['config']['derived_dataset'])
    if not dataset.is_relative_to((ROOT / 'data').resolve()):
        raise ValueError('Dataset must be within project data')
    snapshot = run['dataset_manifest']
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('files_sha256'), dict):
        raise ValueError('Missing recorded dataset manifest')
    hashes = output['dataset_source_files']
    actual = _json(_child(dataset, 'manifest.json'), hashes, str(dataset / 'manifest.json'))
    if actual != snapshot:
        raise ValueError('Dataset manifest differs from execution snapshot')
    if 'evaluation.jsonl' not in snapshot['files_sha256']:
        raise ValueError('Dataset manifest does not pin evaluation records')
    for name, expected in snapshot['files_sha256'].items():
        path = _child(dataset, name)
        content = path.read_bytes()
        actual_hash = hashlib.sha256(content).hexdigest()
        hashes[str(path)] = actual_hash
        if not isinstance(expected, str) or actual_hash != expected:
            raise ValueError(f'Dataset checksum mismatch: {name}')
    rows = _rows(dataset / 'evaluation.jsonl', hashes, str(dataset / 'evaluation.jsonl'))
    if hashes[str(dataset / 'evaluation.jsonl')] != snapshot['files_sha256']['evaluation.jsonl']:
        raise ValueError('Dataset changed while reading')
    matches = [row for row in rows if row.get('instance_id') == run['instance_id']]
    if len(matches) != 1:
        raise ValueError('Dataset instance missing or duplicated')
    return matches[0]


def load_hard_grade(run_dir, run):
    """Import only a complete, consistent official verdict; never infer one from logs.

    ``official_reported_resolved`` preserves a raw official boolean when available.
    ``resolved`` is null unless the report has usable, source-linked test evidence.
    An official default false with missing tests may reflect infrastructure or log
    parsing failure; it is therefore not promoted into a valid zero hard score.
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
            raise ValueError('Execution metadata lacks an instance ID')
        run_path = _child(run_dir, 'run.json')
        if run_path.exists() and _json(run_path, hashes, 'run.json') != run:
            raise ValueError('Execution metadata changed while reading')
        manifest = run.get('dataset_manifest', {})
        source = manifest.get('source', {}) if isinstance(manifest, dict) else {}
        if (run['instance_id'].startswith('syn-')
                or run.get('benchmark') == 'synthetic'
                or source.get('kind') == 'original_synthetic'):
            return unavailable('Synthetic specialties do not receive an official SWE-bench hard score')
        if run.get('status') != 'patch_exported' or run.get('container_cleanup') != 'passed':
            return unavailable('Execution did not export a patch and complete verified cleanup')

        invocation_path = _child(run_dir, 'grading/invocation.json')
        if not invocation_path.is_file():
            return unavailable('Official grading invocation is unavailable')
        invocation = _json(invocation_path, hashes, 'grading/invocation.json')
        if invocation.get('source_commit') != GRADER_COMMIT or invocation.get('swebench_version') != GRADER_VERSION:
            raise ValueError('Official grader version or source commit differs from pinned baseline')
        _verify_invocation_command(invocation, run_dir, run)
        reports = invocation.get('instance_reports')
        if not isinstance(reports, list):
            raise ValueError('Invalid official report inventory')
        if not reports:
            return unavailable('No official instance report was produced')
        if len(reports) != 1:
            raise ValueError('Expected exactly one official instance report')
        grading = _child(run_dir, 'grading')
        report_path = _child(grading, reports[0])
        report_key = report_path.relative_to(run_dir).as_posix()
        output['official_report_path'] = report_key
        if not report_path.is_file():
            return unavailable('Official instance report is unavailable')
        report_map = _json(report_path, hashes, report_key)
        if set(report_map) != {run['instance_id']}:
            raise ValueError('Official report instance differs from execution instance')
        report = report_map[run['instance_id']]
        if not isinstance(report, dict) or type(report.get('resolved')) is not bool:
            raise ValueError('Official resolved flag must be a boolean')
        output['official_reported_resolved'] = report['resolved']
        for key in ('resolved', 'patch_successfully_applied'):
            if key in invocation and (type(invocation[key]) is not bool or invocation[key] != report.get(key)):
                raise ValueError(f'Invocation and official report disagree: {key}')
        if type(invocation.get('exit_code')) is not int:
            raise ValueError('Invalid grading exit code')
        if invocation['exit_code'] != 0:
            return unavailable('Official grading invocation failed')
        if type(invocation.get('evaluation_completed')) is not bool:
            raise ValueError('Invalid evaluation completion flag')
        if invocation['evaluation_completed'] is not True or 'tests_status' not in report:
            return unavailable('Official evaluation lacks completed test evidence')
        if report.get('patch_successfully_applied') is not True:
            raise ValueError('Completed test evidence without an applied patch')
        if report.get('patch_is_None') is not False or report.get('patch_exists') is not True:
            raise ValueError('Completed test evidence without an existing patch')

        predictions = _rows(_child(run_dir, 'predictions.jsonl'), hashes, 'predictions.jsonl')
        if len(predictions) != 1 or predictions[0].get('instance_id') != run['instance_id']:
            raise ValueError('Prediction instance differs from execution instance')
        model_patch = predictions[0].get('model_patch')
        if not isinstance(model_patch, str) or hashlib.sha256(model_patch.encode()).hexdigest() != run.get('patch_sha256'):
            raise ValueError('Prediction patch checksum differs from execution record')
        patch_path = _child(run_dir, 'patch.diff')
        if patch_path.exists():
            _read(patch_path, hashes, 'patch.diff')
            if hashes['patch.diff'] != run['patch_sha256']:
                raise ValueError('Exported patch checksum differs from execution record')
        row = _dataset_row(run, output)
        statuses = report['tests_status']
        if not isinstance(statuses, dict):
            raise ValueError('Invalid official test status object')
        all_passed = True
        for group in GROUPS:
            values = statuses.get(group)
            if not isinstance(values, dict):
                raise ValueError(f'Missing official test group: {group}')
            succeeded = _test_ids(values.get('success'))
            failed = _test_ids(values.get('failure'))
            if set(succeeded) & set(failed):
                raise ValueError(f'Overlapping success/failure identifiers: {group}')
            declared = _test_ids(row.get(group), allow_json=True)
            if set(succeeded) | set(failed) != set(declared):
                raise ValueError(f'Official test coverage differs from declared dataset tests: {group}')
            output['test_counts'][group] = {'success': len(succeeded), 'failure': len(failed),
                                             'total': len(declared)}
            all_passed = all_passed and not failed
        # Consistency check against the pinned report contract, not a replacement
        # grader: preserve the official boolean and reject contradictions.
        if report['resolved'] != all_passed:
            raise ValueError('Official resolved flag contradicts its test status report')
        output['resolved'] = report['resolved']
        output['status'] = 'resolved' if report['resolved'] else 'unresolved'
        output['reason'] = 'Imported pinned official verdict with matching patch and complete test evidence'
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError) as exc:
        output['status'] = 'invalid'
        output['resolved'] = None
        output['reason'] = str(exc)
    return output

"""Invoke the unmodified official SWE-bench CLI in a fresh grading directory."""

import argparse
from datetime import datetime
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

from harness.openhands_config import ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run_dir', type=Path)
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    run = json.loads((run_dir / 'run.json').read_text())
    if run['status'] != 'patch_exported' or run.get('container_cleanup') != 'passed':
        raise RuntimeError('Run did not export a patch and clean up successfully')
    cfg = run['config']
    if version('swebench') != cfg['swebench_version']:
        raise RuntimeError('Official grader version does not match the run configuration')
    dataset = ROOT / cfg['derived_dataset']
    for name, expected in run['dataset_manifest']['files_sha256'].items():
        if hashlib.sha256((dataset / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f'Dataset integrity check failed: {name}')
    pred, = [json.loads(line) for line in (run_dir / 'predictions.jsonl').read_text().splitlines()]
    if pred['instance_id'] != run['instance_id']:
        raise RuntimeError('Prediction instance differs from execution instance')
    if hashlib.sha256(pred['model_patch'].encode()).hexdigest() != run['patch_sha256']:
        raise RuntimeError('Prediction patch differs from exported agent patch')

    def inspect(ref):
        return json.loads(subprocess.check_output(['docker', 'image', 'inspect', ref], text=True))[0]

    image = inspect(cfg['official_image'])
    if image['Architecture'] != 'amd64':
        raise RuntimeError('Official task image must be amd64')
    # The official CLI accepts tags, not digest references. Give the already verified
    # digest a local alias and verify the alias ID before letting the CLI reuse it.
    image_tag = 'harness-' + cfg['official_image'].split('sha256:')[1][:16]
    from swebench.harness.test_spec.test_spec import make_test_spec
    row, = [json.loads(line) for line in (dataset / 'evaluation.jsonl').read_text().splitlines()
            if json.loads(line)['instance_id'] == run['instance_id']]
    spec = make_test_spec(row, namespace='swebench', instance_image_tag=image_tag)
    subprocess.run(['docker', 'tag', image['Id'], spec.instance_image_key], check=True)
    if inspect(spec.instance_image_key)['Id'] != image['Id']:
        raise RuntimeError('Grader image alias verification failed')
    out = run_dir / 'grading'
    out.mkdir()  # No accidental reuse of official cached results.
    command = [sys.executable, '-m', 'swebench.harness.run_evaluation',
               '--dataset_name', str(dataset / 'evaluation.jsonl'), '--split', 'test',
               '--predictions_path', str(run_dir / 'predictions.jsonl'),
               '--instance_ids', run['instance_id'], '--run_id', run['run_id'],
               '--max_workers', '1', '--timeout', str(cfg['evaluation_timeout_seconds']),
               '--namespace', 'swebench', '--instance_image_tag', image_tag,
               '--cache_level', 'instance', '--clean', 'false']
    import swebench
    package = Path(swebench.__file__).parent
    report = {
        'started_at': datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),
        'swebench_version': version('swebench'),
        'source_repository': 'https://github.com/SWE-bench/SWE-bench',
        'source_tag': 'v4.1.0', 'source_commit': '726c5461e2ef52d83cf1ea2107870a8bb3328d57',
        'official_image': cfg['official_image'], 'official_image_id': image['Id'],
        'local_alias': spec.instance_image_key, 'command': command,
        'grader_sha256': {str(p.relative_to(package)): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in sorted((package / 'harness').rglob('*.py'))},
        'dependency_lock_sha256': hashlib.sha256((ROOT / 'requirements-swebench.lock.txt').read_bytes()).hexdigest(),
    }
    (out / 'invocation.json').write_text(json.dumps(report, indent=2) + '\n')
    with (out / 'cli.log').open('w') as log:
        completed = subprocess.run(command, cwd=out, stdout=log, stderr=subprocess.STDOUT)
    report['exit_code'] = completed.returncode
    reports = list((out / 'logs/run_evaluation').glob('**/report.json'))
    report['instance_reports'] = [str(p.relative_to(out)) for p in reports]
    report['finished_at'] = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    # A successful CLI exit alone does not prove that tests ran or the issue resolved.
    if len(reports) == 1:
        result = json.loads(reports[0].read_text())[run['instance_id']]
        report['resolved'] = result['resolved']
        report['patch_successfully_applied'] = result['patch_successfully_applied']
        report['evaluation_completed'] = 'tests_status' in result
    else:
        report['evaluation_completed'] = False
    (out / 'invocation.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({k: report[k] for k in (
        'exit_code', 'evaluation_completed', 'instance_reports',
    )} | {'resolved': report.get('resolved')}))
    return 0 if completed.returncode == 0 and report['evaluation_completed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

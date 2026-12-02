"""在新的判分目录中调用未经修改的官方 SWE-bench CLI。"""

import argparse
from datetime import datetime
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

from harness.common.paths import ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run_dir', type=Path)
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    run = json.loads((run_dir / 'run.json').read_text())
    if run['status'] != 'patch_exported' or run.get('container_cleanup') != 'passed':
        raise RuntimeError('运行未成功导出补丁并完成清理')
    cfg = run['config']
    if version('swebench') != cfg['swebench_version']:
        raise RuntimeError('官方判分器版本与运行配置不匹配')
    dataset = ROOT / cfg['derived_dataset']
    for name, expected in run['dataset_manifest']['files_sha256'].items():
        if hashlib.sha256((dataset / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f'数据集完整性校验失败：{name}')
    pred, = [json.loads(line) for line in (run_dir / 'predictions.jsonl').read_text().splitlines()]
    if pred['instance_id'] != run['instance_id']:
        raise RuntimeError('预测实例与执行实例不一致')
    if hashlib.sha256(pred['model_patch'].encode()).hexdigest() != run['patch_sha256']:
        raise RuntimeError('预测补丁与 Agent 导出的补丁不一致')

    def inspect(ref):
        return json.loads(subprocess.check_output(['docker', 'image', 'inspect', ref], text=True))[0]

    image = inspect(cfg['official_image'])
    if image['Architecture'] != 'amd64':
        raise RuntimeError('官方任务镜像必须使用 amd64 架构')
    # 官方 CLI 接受标签，不接受摘要引用。为已验证的摘要设置本地别名，
    # 在允许 CLI 复用前先验证别名 ID。
    image_tag = 'harness-' + cfg['official_image'].split('sha256:')[1][:16]
    from swebench.harness.test_spec.test_spec import make_test_spec
    row, = [json.loads(line) for line in (dataset / 'evaluation.jsonl').read_text().splitlines()
            if json.loads(line)['instance_id'] == run['instance_id']]
    spec = make_test_spec(row, namespace='swebench', instance_image_tag=image_tag)
    subprocess.run(['docker', 'tag', image['Id'], spec.instance_image_key], check=True)
    if inspect(spec.instance_image_key)['Id'] != image['Id']:
        raise RuntimeError('判分镜像别名校验失败')
    out = run_dir / 'grading'
    out.mkdir()  # 防止意外复用官方缓存结果。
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
    # 仅凭 CLI 成功退出，不能证明测试已运行或问题已解决。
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

"""从固定母库导出确定性的两实例 smoke-v1 数据集。"""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from datasets import load_from_disk

from harness.common.paths import ROOT
from harness.common.swebench_artifacts import agent_input

IDS = ['sympy__sympy-20590', 'django__django-11099']


def main():
    parent_path = ROOT / 'data/raw/swe_bench_lite.manifest.json'
    parent = json.loads(parent_path.read_text())
    source = ROOT / parent['local_path']
    for relative, digest in parent['files_sha256'].items():
        if hashlib.sha256((source / relative).read_bytes()).hexdigest() != digest:
            raise ValueError('母库校验值不匹配')
    test = load_from_disk(str(source))['test']
    assert len(test) == 300
    by_id = {row['instance_id']: row for row in test}
    rows = [by_id[instance_id] for instance_id in IDS]
    output = ROOT / 'data/processed/smoke-v1'
    output.mkdir(parents=True, exist_ok=False)
    for filename, values in (
        ('evaluation.jsonl', rows), ('agent-inputs.jsonl', [agent_input(row) for row in rows]),
    ):
        (output / filename).write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in values))
    (output / 'instance_ids.txt').write_text('\n'.join(IDS) + '\n')
    manifest = {
        'derived_version': 'swe-bench-lite-smoke-v1',
        'created_at': datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),
        'parent': {'dataset_id': parent['dataset_id'], 'split': 'test', 'revision': parent['revision'], 'num_rows': 300},
        'selection': {
            'method': '按确定性有序 instance_id 白名单选取；不随机抽样，不修改任务',
            'instance_ids': IDS,
            'num_rows': 2,
            'reason': '选取官方安装示例（SymPy），以及明确描述小型校验器修改且存在公开 OpenHands 已解决记录的 issue（Django）。这不是官方难度评级，也不是代表性样本。',
            'sources': [
                'https://github.com/SWE-bench/SWE-bench',
                'https://huggingface.co/spaces/OpenHandsCommunity/evaluation/blob/84f76a1b7c85fb41cc9c6c5c79cb85bfd41b56ba/outputs/swe_bench_lite/CodeActAgent/gpt-4o-2024-05-13_maxiter_30_N_v1.7-no-hint/README.md',
            ],
        },
        'agent_fields': list(agent_input(rows[0])),
        'files_sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(output.iterdir())},
    }
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'output': str(output), 'instance_ids': IDS, 'num_rows': len(rows)}, indent=2))


if __name__ == '__main__':
    main()

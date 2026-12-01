"""Export the deterministic two-instance smoke-v1 dataset from the pinned mother."""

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
            raise ValueError('Mother dataset checksum mismatch')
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
            'method': 'deterministic ordered instance_id allowlist; no random sampling; no task modifications',
            'instance_ids': IDS,
            'num_rows': 2,
            'reason': 'Official installation example (SymPy) plus issue explicitly describing a small validator change and public OpenHands resolved record (Django). Not an official difficulty rating or representative sample.',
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

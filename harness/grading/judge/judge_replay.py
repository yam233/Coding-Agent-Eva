"""Verify a saved response against its original case and condition before replay."""
from pathlib import Path

from harness.grading.judge import cache
from harness.grading.score_run import digest
from harness.runtime.usage import strict_json
from harness.specialty.specialty_artifacts import verify_bundle


def _read(path):
    return strict_json(path.read_bytes())


def replay_binding(source, prepared, manifest):
    source = Path(source).resolve()
    folder = source.parent if source.is_file() else source
    response_path = folder / 'response.json' if source.is_dir() else source
    if response_path.stat().st_size > manifest['max_response_bytes']:
        raise ValueError('Replay response exceeds the configured byte limit')
    if not (folder / 'manifest.json').exists():
        raw = _read(source)
        if isinstance(raw, dict) and (raw.keys() & {'cache_key', 'wire_sha256', 'input_sha256', 'identity', 'origin',
                                                   'condition', 'source_run_dir', 'judge_config_sha256'}):
            raise ValueError('Replay with provenance requires its verified result bundle')
        return {'path': str(source), 'sha256': digest(source), 'kind': 'parser_exercise', 'model_answer': False}
    old = verify_bundle(folder)
    if source not in (folder, folder / 'response.json'):
        raise ValueError('Replay must select the bound response.json')
    if (old.get('stage') != 'judge_result' or old.get('mode') not in ('live', 'replay', 'cache_reused')
            or any(old.get(k) != manifest[k] for k in ('identity', 'source_run_dir', 'judge_config_sha256',
                    'model_id', 'prompt_version', 'prompt_sha256', 'input_sha256'))
            or any(old[k] != manifest[k] for k in ('cache_key', 'wire_sha256', 'condition') if k in old)
            or any(_read(folder / f) != _read(prepared / f) for f in ('task.json', 'evidence.json', 'request.json'))):
        raise ValueError('Replay bundle differs from prepared case or condition')
    source = folder / 'response.json'
    if 'response.json' not in old['files_sha256']:
        raise ValueError('Missing bound replay response')
    model_answer = False
    if 'condition' in old and old['mode'] in ('live', 'cache_reused'):
        receipt = _read(folder / 'receipt.json')
        if (receipt['mode'] != old['mode'] or receipt['cache_key'] != manifest['cache_key']
                or receipt['transport_attempted'] is not (old['mode'] == 'live')):
            raise ValueError('Replay execution receipt differs from prepared request')
        if receipt['origin'] is not None:
            cache.verify_origin(receipt['origin'], _read(source), manifest['cache_key'])
            model_answer = True
    return {'path': str(source), 'sha256': old['files_sha256']['response.json'], 'kind': 'bound_replay',
            'manifest_sha256': digest(folder / 'manifest.json'), 'model_answer': model_answer}

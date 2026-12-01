"""Freeze a bounded plan before grading or issuing its first paid request."""
import hashlib
import json
from pathlib import Path
import re
from threading import Lock

from harness.common.paths import ROOT
from harness.common.swebench_artifacts import agent_input
from harness.datasets.prepare_gold import OUTPUT, read_candidates
from harness.grading.coding_rubric import RUBRIC_PATH
from harness.grading.judge.judge_version import JudgeVersion, SCHEMA
from harness.grading.judge.judge_client import load_config
from harness.grading.score_run import digest

POLICY_PATH = ROOT / 'config/judge-policy-v2.json'
SELECTED_MANIFEST = 'b1e4429f942644bb445560115e6d251aeb113fcdee02674cc9168bba7c5f8460'


def condition(config_path):
    config = load_config(config_path)
    version = JudgeVersion(config)
    return {'policy_sha256': digest(POLICY_PATH), 'judge_config_sha256': digest(config_path),
            'provider': config['provider'], 'endpoint': config['base_url'], 'model_id': config['model_id'],
            'prompt_sha256': version.prompt_digest(), 'examples_sha256': version.examples_digest(),
            'rubric_sha256': digest(RUBRIC_PATH), 'projection_version': version.projection_version,
            'response_schema': SCHEMA}


def pinned_candidates(folder=OUTPUT):
    folder = Path(folder)
    raw = (folder / 'manifest.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != SELECTED_MANIFEST:
        raise ValueError('Selected candidate manifest differs from pinned 30')
    rows, manifest = read_candidates(folder)
    data = (folder / 'evaluation.jsonl').read_bytes()
    if (manifest != json.loads(raw) or digest(folder / 'manifest.json') != SELECTED_MANIFEST
            or hashlib.sha256(data).hexdigest() != manifest['files_sha256']['evaluation.jsonl']
            or [json.loads(line) for line in data.splitlines()] != rows):
        raise ValueError('Selected candidate records changed')
    return {row['instance_id']: agent_input(row) for row in rows}


class Admission:
    """One operation (including mixed diagnostic conditions), one POST per planned slot."""
    def __init__(self, plan, *, purpose='candidate', calibration=None, expected_keys=None, check_plan=None):
        from harness.grading.judge.judge_run import _task
        policy = json.loads(POLICY_PATH.read_bytes())
        limits = {'candidate': 30, 'diagnostic': 3, 'pilot': 3}
        if (purpose not in limits or policy.get('version') != 'coding-judge-admission-v2'
                or policy.get('candidate_manifest_sha256') != SELECTED_MANIFEST
                or any(type(policy.get(p + '_max_requests')) is not int or policy[p + '_max_requests'] != n
                       for p, n in limits.items())):
            raise ValueError('Unsupported Judge admission purpose or policy')
        plan = tuple(plan)
        if not 1 <= len(plan) <= limits[purpose]:
            raise ValueError('Judge request plan exceeds operation limit')
        if (purpose == 'pilot') != (calibration is not None):
            raise ValueError('Pilot admission requires an explicit calibration artifact')
        self._calibration = Path(calibration).resolve() if calibration is not None else None
        self._check_plan = check_plan
        self._purpose = purpose
        self._pilot_models = {}
        self._model_drift = False
        self._slots = {}
        self._spent = set()
        self._lock = Lock()
        self._sources = {str(POLICY_PATH): digest(POLICY_PATH)}
        selected = pinned_candidates() if purpose == 'candidate' else {}
        if selected:
            self._sources[str(OUTPUT / 'manifest.json')] = SELECTED_MANIFEST
            self._sources[str(OUTPUT / 'evaluation.jsonl')] = digest(OUTPUT / 'evaluation.jsonl')
        instance_ids = set()
        for folder, config in plan:
            folder, config = Path(folder).resolve(), Path(config).resolve()
            _, task, sources = _task(folder)
            if purpose == 'candidate':
                if task != selected.get(task['instance_id']) or task['instance_id'] in instance_ids:
                    raise ValueError('Candidate plan requires distinct selected tasks')
                instance_ids.add(task['instance_id'])
            key = (folder, config)
            if key in self._slots:
                raise ValueError('Duplicate Judge request plan slot')
            self._slots[key] = condition(config)
            sources[str(folder / 'events.jsonl')] = digest(folder / 'events.jsonl')
            sources[str(config)] = self._slots[key]['judge_config_sha256']
            self._bind_sources(sources)
        self._expected_keys = {(Path(run).resolve(), Path(config).resolve()): key
                               for (run, config), key in (expected_keys or {}).items()}
        if expected_keys is not None and (self._expected_keys.keys() != self._slots.keys()
                or any(not isinstance(v, str) or not re.fullmatch('[a-f0-9]{64}', v)
                       for v in self._expected_keys.values())):
            raise ValueError('Expected one exact request key per planned slot')
        if calibration is not None:
            from harness.grading.judge.calibrate_judge import verify_pilot
            for cfg in {key[1] for key in self._slots}:
                sources, model = verify_pilot(calibration, condition(cfg))
                self._bind_sources(sources)
                self._pilot_models[cfg] = model
        self._check_sources()

    @property
    def purpose(self):
        return self._purpose

    @property
    def source_bundles(self):
        # Calibration can bind gold, candidate results and runs outside this
        # batch. Adding a cache file inside any of them changes its inventory.
        return {p.parent for p in map(Path, self._sources) if p.name in ('run.json', 'manifest.json')}

    def _bind_sources(self, sources):
        for path, sha in sources.items():
            if self._sources.setdefault(path, sha) != sha:
                raise ValueError('Judge plan source changed')

    def _check_sources(self):
        if any(digest(p) != sha for p, sha in self._sources.items()):
            raise ValueError('Judge admission source changed')

    def check(self, folder, config, cache_key=None):
        key = Path(folder).resolve(), Path(config).resolve()
        if self._slots.get(key) != condition(key[1]):
            raise ValueError('Run or condition is outside the frozen Judge plan')
        if cache_key is not None and self._expected_keys and self._expected_keys[key] != cache_key:
            raise ValueError('Judge request differs from the frozen prepared key')
        self._check_sources()
        return key

    def accepts_returned_model(self, config, model):
        if self._calibration is None:
            return True
        with self._lock:
            if model == self._pilot_models[Path(config).resolve()]:
                return True
            self._model_drift = True
            return False

    def consume(self, folder, config, cache_key, *, check_target=None):
        with self._lock:
            if self._model_drift:
                raise ValueError('Pilot paid slots closed after returned model drift')
            key = self.check(folder, config, cache_key)
            if key in self._spent:
                raise ValueError('Judge request plan slot already consumed')
            if self._calibration is not None:
                from harness.grading.judge.calibrate_judge import verify_pilot
                # A new official report or extra file is invisible to an inventory
                # of prior hashes. Reproduce the entire calibration before a POST.
                _, model = verify_pilot(self._calibration, self._slots[key])
                if model != self._pilot_models[key[1]]:
                    raise ValueError('Pilot calibration returned model changed')
                self.check(folder, config, cache_key)
            if self._check_plan is not None:
                self._check_plan()
            if check_target is not None:
                check_target()
            self._spent.add(key)


def cli_arguments(parser):
    parser.add_argument('--purpose', choices=('candidate', 'diagnostic', 'pilot'), default='candidate')
    parser.add_argument('--calibration', type=Path, help='Verified calibration bundle required for pilot')
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--fresh-candidate', action='store_true', help='Request a new eligible candidate trial')

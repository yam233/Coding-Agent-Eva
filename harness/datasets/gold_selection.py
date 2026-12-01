"""Select tasks for future gold annotation, without inventing trajectory labels."""

from collections import Counter
import hashlib

from harness.datasets.layered_selection import scene_key, select_with_quotas

SELECTION_VERSION = 'swe-bench-lite-gold-candidate-selection-v1'
SEED = 20261130
QUOTAS = {'简单': 9, '中等': 15, '困难': 6}
SCENE_DIMENSIONS = ('priority', 'task_type', 'difficulty', 'dependency', 'input_clarity')
BOUNDARY_SCORES = (1, 2, 3, 4)


def _rank(row):
    instance_id = row['instance_id']
    return hashlib.sha256(f'{SEED}:{instance_id}'.encode()).hexdigest(), instance_id


def _proxy_score(row):
    try:
        score = row['evaluation_labels']['difficulty']['evidence'][0]['score']
        difficulty = row['evaluation_labels']['difficulty']['value']
    except (KeyError, TypeError, IndexError) as exc:
        raise ValueError('Missing estimated-difficulty evidence') from exc
    if type(score) is not int or not 0 <= score <= 6:
        raise ValueError('Expected integer v1 difficulty proxy score from 0 to 6')
    expected = '简单' if score <= 1 else '中等' if score <= 3 else '困难'
    if difficulty != expected:
        raise ValueError('Estimated difficulty label contradicts its recorded proxy score')
    return score


def select_gold_candidates(rows):
    """Choose 30 original rows from the fixed 80-row regression candidate pool.

    Keep one feasible SHA-256-ranked representative at each proxy score 1, 2, 3,
    and 4, then use the unchanged quota selector to cover all observed scenes.
    These anchors straddle the v1 *estimated difficulty* cutoffs. They are not
    proven process-score boundaries, and no Agent outcome is inferred from them.

    The caller verifies the upstream manifest/hash. This function validates its
    expected pool shape and leaves all task fields and provisional labels intact.
    """
    rows = list(rows)
    if len(rows) != 80:
        raise ValueError('Gold candidates require the 80-row regression pool')
    ids = [row.get('instance_id') if isinstance(row, dict) else None for row in rows]
    if any(not isinstance(value, str) or not value for value in ids) or len(set(ids)) != 80:
        raise ValueError('Regression pool must contain 80 unique instance IDs')
    scores = {row['instance_id']: _proxy_score(row) for row in rows}
    # Fail on infeasible quotas before trying individual boundary representatives.
    select_with_quotas(rows, QUOTAS, SEED, cover_cells=True)
    required, anchors = [], []
    for score in BOUNDARY_SCORES:
        candidates = sorted((row for row in rows if scores[row['instance_id']] == score), key=_rank)
        chosen = None
        for row in candidates:
            candidate_ids = required + [row['instance_id']]
            try:
                select_with_quotas(rows, QUOTAS, SEED, required_ids=candidate_ids, cover_cells=True)
            except ValueError:
                continue
            chosen = row
            break
        if chosen is None:
            raise ValueError(f'No feasible boundary anchor at estimated proxy score {score}')
        required.append(chosen['instance_id'])
        anchors.append({'instance_id': chosen['instance_id'], 'proxy_score': score,
                        'reason': ('v1估计难度1/2分界两侧候选' if score in (1, 2)
                                   else 'v1估计难度3/4分界两侧候选')
                                  + '；不是已验证的过程Rubric边界'})
    selected = select_with_quotas(rows, QUOTAS, SEED, required_ids=required, cover_cells=True)
    source_cells = Counter(scene_key(row) for row in rows)
    selected_cells = Counter(scene_key(row) for row in selected)
    source_repos = {row['repo'] for row in rows}
    selected_repos = Counter(row['repo'] for row in selected)
    missing_cells = sorted(source_cells.keys() - selected_cells.keys())
    if missing_cells:
        raise ValueError('Selection left required observed scene cells uncovered')
    boundaries = Counter(signal['value'] for row in selected
                         for signal in row['evaluation_labels'].get('boundary_signals', []))
    coverage = {
        'source_count': len(rows), 'selected_count': len(selected), 'quotas': dict(QUOTAS),
        'difficulty_counts': dict(Counter(row['evaluation_labels']['difficulty']['value'] for row in selected)),
        'scene_dimensions': list(SCENE_DIMENSIONS), 'candidate_scene_count': len(source_cells),
        'covered_scene_count': len(selected_cells), 'missing_scene_keys': [list(key) for key in missing_cells],
        'scene_cells': [{**dict(zip(SCENE_DIMENSIONS, key)), 'source_count': source_cells[key],
                         'selected_count': selected_cells[key],
                         'selected_instance_ids': sorted(row['instance_id'] for row in selected if scene_key(row) == key)}
                        for key in sorted(source_cells)],
        'source_repo_count': len(source_repos), 'selected_repo_count': len(selected_repos),
        'repo_counts': dict(sorted(selected_repos.items())),
        'missing_repos': sorted(source_repos - selected_repos.keys()),
        'boundary_signal_counts': dict(sorted(boundaries.items())),
        'process_score_balance': 'not_observed', 'official_outcome_balance': 'not_observed',
        'rubric_boundary_coverage': 'not_verified',
    }
    return {'selection_version': SELECTION_VERSION, 'seed': SEED, 'rows': selected,
            'boundary_required': anchors, 'coverage': coverage}

"""Quota-constrained selection over immutable candidate labels."""

import hashlib
from collections import Counter
from collections.abc import Mapping

from harness.dataset_labels import features

SELECTION_VERSION = 'swe-bench-lite-selection-v2'
SMOKE_QUOTAS = {'简单': 10, '中等': 10, '困难': 0}
REGRESSION_QUOTAS = {'简单': 24, '中等': 40, '困难': 16}
DIFFICULTIES = ('简单', '中等', '困难')
CORE_TASKS = frozenset(('bug修复', '功能新增', '重构', '测试生成'))


def scene_key(row):
    """A primary scene excludes secondary repository and boundary coverage."""
    labels = row['evaluation_labels']
    return tuple(labels[name]['value'] for name in
                 ('priority', 'task_type', 'difficulty', 'dependency', 'input_clarity'))


def eligible_pools(rows):
    """Return policy-eligible pools without changing provisional labels."""
    smoke, regression = [], []
    for row in rows:
        priority, task, difficulty, _, _ = scene_key(row)
        if priority == 'P0' and task == 'bug修复' and difficulty in ('简单', '中等'):
            smoke.append(row)
        if priority == 'P0' or (priority == 'P1' and task in CORE_TASKS):
            regression.append(row)
    return smoke, regression


def select_with_quotas(rows, quotas, seed=20261129, required_ids=(), cover_cells=True):
    """Select exact difficulty quotas, retaining the required ID order first.

    Missing quota keys mean zero. With coverage enabled, every primary scene
    in the supplied pool must fit its difficulty quota, including scenes in
    zero-quota difficulties. Infeasible requests fail instead of relaxing the
    quotas or dropping required rows. Input rows and their labels are not edited.

    New scenes rank first, followed by unseen repository/task/dependency/boundary
    features (weights 16/8/1/1), repository and repository/difficulty balancing,
    and SHA-256(seed:instance_id). This is independent of pool iteration order.
    """
    if (not isinstance(quotas, Mapping) or set(quotas) - set(DIFFICULTIES)
            or any(type(count) is not int or count < 0 for count in quotas.values())):
        raise ValueError('Quotas must map known difficulties to nonnegative integers')
    targets = {difficulty: quotas.get(difficulty, 0) for difficulty in DIFFICULTIES}
    rows = list(rows)
    by_id = {row['instance_id']: row for row in rows}
    required = list(required_ids)
    if (len(by_id) != len(rows) or len(required) != len(set(required))
            or not set(required) <= by_id.keys()):
        raise ValueError('Duplicate ID or unavailable required instance')

    scenes = {instance_id: scene_key(row) for instance_id, row in by_id.items()}
    if any(scene[2] not in targets for scene in scenes.values()):
        raise ValueError('Unknown difficulty in candidate pool')
    capacity = Counter(scene[2] for scene in scenes.values())
    selected_counts = Counter(scenes[instance_id][2] for instance_id in required)
    seen_scenes = {scenes[instance_id] for instance_id in required}
    missing_counts = Counter(scene[2] for scene in set(scenes.values()) - seen_scenes)
    for difficulty, count in targets.items():
        if capacity[difficulty] < count:
            raise ValueError(f'Insufficient {difficulty} candidates: {capacity[difficulty]} < {count}')
        if selected_counts[difficulty] > count:
            raise ValueError(f'Required instances exceed {difficulty} quota')
        if cover_cells and selected_counts[difficulty] + missing_counts[difficulty] > count:
            raise ValueError(f'Required instances and missing scenes exceed {difficulty} quota')

    selected = [by_id[instance_id] for instance_id in required]
    remaining = {instance_id: row for instance_id, row in by_id.items() if instance_id not in set(required)}
    row_features = {instance_id: features(row) for instance_id, row in by_id.items()}
    seen_features, repos, strata = set(), Counter(), Counter()
    weights = {'repo': 16, 'task_type': 8, 'dependency': 1, 'boundary': 1}
    ranks = {instance_id: hashlib.sha256(f'{seed}:{instance_id}'.encode()).hexdigest()
             for instance_id in remaining}

    def register(row):
        instance_id = row['instance_id']
        seen_scenes.add(scenes[instance_id])
        seen_features.update(row_features[instance_id])
        repos[row['repo']] += 1
        strata[(row['repo'], scenes[instance_id][2])] += 1

    for row in selected:
        register(row)

    def rank(instance_id):
        row = remaining[instance_id]
        scene = scenes[instance_id]
        gain = sum(weights.get(dimension, 0)
                   for dimension, _ in row_features[instance_id] - seen_features)
        return (-(scene not in seen_scenes), -gain, repos[row['repo']],
                strata[(row['repo'], scene[2])], ranks[instance_id], instance_id)

    while len(selected) < sum(targets.values()):
        candidates = [instance_id for instance_id in remaining
                      if selected_counts[scenes[instance_id][2]] < targets[scenes[instance_id][2]]]
        # Preflight capacity and per-difficulty scene reservations guarantee this
        # choice exists. Taking unseen scenes first preserves every reservation.
        instance_id = min(candidates, key=rank)
        chosen = remaining.pop(instance_id)
        selected.append(chosen)
        selected_counts[scenes[instance_id][2]] += 1
        register(chosen)
    return selected

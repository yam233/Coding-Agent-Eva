"""在不可变候选标签上按配额筛选。"""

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
    """主场景不包含次级仓库覆盖和边界覆盖。"""
    labels = row['evaluation_labels']
    return tuple(labels[name]['value'] for name in
                 ('priority', 'task_type', 'difficulty', 'dependency', 'input_clarity'))


def eligible_pools(rows):
    """返回符合策略的候选池，不修改临时标签。"""
    smoke, regression = [], []
    for row in rows:
        priority, task, difficulty, _, _ = scene_key(row)
        if priority == 'P0' and task == 'bug修复' and difficulty in ('简单', '中等'):
            smoke.append(row)
        if priority == 'P0' or (priority == 'P1' and task in CORE_TASKS):
            regression.append(row)
    return smoke, regression


def select_with_quotas(rows, quotas, seed=20261129, required_ids=(), cover_cells=True):
    """按精确难度配额筛选，优先保留必选 ID 的既定顺序。

    缺失配额键视为零。启用覆盖时，所给候选池中的每个主场景都必须能纳入
    对应难度配额，包括零配额难度中的场景。不可行请求直接失败，
    不放宽配额或丢弃必选记录，也不编辑输入记录及其标签。

    优先选择新场景，其次考虑尚未覆盖的仓库、任务、依赖和边界特征
    （权重为 16/8/1/1）、仓库及仓库/难度均衡，最后使用
    SHA-256(seed:instance_id) 排序。结果与候选池遍历顺序无关。
    """
    if (not isinstance(quotas, Mapping) or set(quotas) - set(DIFFICULTIES)
            or any(type(count) is not int or count < 0 for count in quotas.values())):
        raise ValueError('配额必须将已知难度映射为非负整数')
    targets = {difficulty: quotas.get(difficulty, 0) for difficulty in DIFFICULTIES}
    rows = list(rows)
    by_id = {row['instance_id']: row for row in rows}
    required = list(required_ids)
    if (len(by_id) != len(rows) or len(required) != len(set(required))
            or not set(required) <= by_id.keys()):
        raise ValueError('ID 重复或必选实例不可用')

    scenes = {instance_id: scene_key(row) for instance_id, row in by_id.items()}
    if any(scene[2] not in targets for scene in scenes.values()):
        raise ValueError('候选池包含未知难度')
    capacity = Counter(scene[2] for scene in scenes.values())
    selected_counts = Counter(scenes[instance_id][2] for instance_id in required)
    seen_scenes = {scenes[instance_id] for instance_id in required}
    missing_counts = Counter(scene[2] for scene in set(scenes.values()) - seen_scenes)
    for difficulty, count in targets.items():
        if capacity[difficulty] < count:
            raise ValueError(f'数量不足：{difficulty} 候选数量：{capacity[difficulty]} < {count}')
        if selected_counts[difficulty] > count:
            raise ValueError(f'必选实例超出{difficulty} 配额')
        if cover_cells and selected_counts[difficulty] + missing_counts[difficulty] > count:
            raise ValueError(f'必选实例与未覆盖场景超出{difficulty} 配额')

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
        # 预检容量与各难度的场景预留保证可选实例存在。
        # 优先选择未见场景可保留全部预留容量。
        instance_id = min(candidates, key=rank)
        chosen = remaining.pop(instance_id)
        selected.append(chosen)
        selected_counts[scenes[instance_id][2]] += 1
        register(chosen)
    return selected

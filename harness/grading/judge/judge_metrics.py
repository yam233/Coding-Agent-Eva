"""对已验证的人工黄金评审与 Judge 评审计算独立于证据内容的指标。

这些函数只校验评分结构，不验证来源真实性。文件工作流会在使用结果前
验证黄金集来源与模型输出。有序 Alpha 使用 Krippendorff 的合并边际秩距离，
而非区间尺度上的分差平方。参考：
https://www.asc.upenn.edu/sites/default/files/2021-03/Computing%20Krippendorff%27s%20Alpha-Reliability.pdf
"""

from collections import Counter
import math
import re

from harness.gold.annotation_agreement import DIMENSIONS, HASH_FIELDS, STATUSES, _attribution_signature


def krippendorff_alpha(left, right, level='ordinal'):
    """计算两名评审者在 1 至 5 分上的有序 Alpha，排除评分少于两份的项目。"""
    if level != 'ordinal':
        raise ValueError('本实现仅支持有序 Alpha')
    if not isinstance(left, list) or not isinstance(right, list) or len(left) != len(right):
        raise ValueError('评分必须是长度相同的列表')
    if any(v is not None and (type(v) is not int or not 1 <= v <= 5) for v in left + right):
        raise ValueError('评分必须为 1 至 5 的整数，或用 None 明确表示缺失')
    coincidence = [[0 for _ in range(5)] for _ in range(5)]
    excluded = []
    for index, (a, b) in enumerate(zip(left, right)):
        if a is None or b is None:
            excluded.append(index)
        else:
            coincidence[a - 1][b - 1] += 1
            coincidence[b - 1][a - 1] += 1
    counts = [sum(row) for row in coincidence]
    n = sum(counts)
    distance = [[(sum(counts[min(i, j):max(i, j) + 1]) - (counts[i] + counts[j]) / 2) ** 2
                 if i != j else 0.0 for j in range(5)] for i in range(5)]
    result = {'value': None, 'level': level, 'labels': [1, 2, 3, 4, 5],
              'n_units': len(left), 'n_paired': n // 2, 'n_ratings': n,
              'excluded_units': excluded, 'reason': None,
              'coincidence_matrix': coincidence, 'pooled_counts': counts, 'distance_matrix': distance}
    if n < 2:
        result['reason'] = 'no_paired_numeric_scores'
        return result
    observed = sum(coincidence[i][j] * distance[i][j] for i in range(5) for j in range(5))
    expected = sum(counts[i] * counts[j] * distance[i][j] for i in range(5) for j in range(5)) / (n - 1)
    if expected == 0:
        result['reason'] = 'zero_expected_disagreement'
        return result
    result['value'] = 1 - observed / expected
    return result


def _index(reviews, kind):
    if not isinstance(reviews, list):
        raise ValueError('评审必须为列表')
    rows = {}
    for review in reviews:
        if not isinstance(review, dict) or review.get('status') != 'reviewed':
            raise ValueError('只能比较已完成的评审')
        identity = review.get('identity', {})
        if (not isinstance(identity, dict) or not all(isinstance(identity.get(k), str) and identity[k].strip()
                for k in ('run_id', 'instance_id')) or not all(isinstance(identity.get(k), str)
                and re.fullmatch('[0-9a-f]{64}', identity[k]) for k in HASH_FIELDS)):
            raise ValueError('评审标识不完整')
        if (review.get('rubric_version') != 'coding-rubric-v1' or review.get('reviewer', {}).get('kind') != kind
                or not isinstance(review['reviewer'].get('id'), str) or not review['reviewer']['id'].strip()):
            raise ValueError('固定 Rubric 下，黄金集必须由人工评审，Judge 必须为 Agent 评审')
        if kind == 'human' and review.get('gold_status') != 'gold':
            raise ValueError('候选标签不是黄金标签')
        if set(review.get('dimensions', {})) != set(DIMENSIONS):
            raise ValueError('评审必须包含全部四个维度')
        for item in review['dimensions'].values():
            if not isinstance(item, dict) or item.get('status') not in STATUSES:
                raise ValueError('维度状态无效')
            score = item.get('score')
            if ((item['status'] == 'scored' and (type(score) is not int or not 1 <= score <= 5))
                    or (item['status'] != 'scored' and score is not None)):
                raise ValueError('维度分数无效')
        _attribution_signature(review.get('attribution'))
        key = identity['instance_id']
        if key in rows:
            raise ValueError('实例评审重复')
        rows[key] = review
    return rows


def compare_judge_reviews(gold_reviews, judge_reviews, expected_count=30, min_numeric=20,
                          threshold=.85, excluded_example_instance_ids=()):
    """分别报告各维度；弃权不能提高完全一致率。

    完全一致率的分母包含每个数值黄金标签，也包括 Judge 缺失记录和状态弃权。
    Alpha 与配对一致率仅使用数值配对，并明确展示排除项。
    指标通过不等于获准部署。
    """
    if (type(expected_count) is not int or expected_count < 1 or type(min_numeric) is not int
            or not 1 <= min_numeric <= expected_count or type(threshold) not in (int, float)
            or not math.isfinite(threshold) or not 0 <= threshold <= 1):
        raise ValueError('校准数量或阈值无效')
    gold, judge = _index(gold_reviews, 'human'), _index(judge_reviews, 'agent')
    if not isinstance(excluded_example_instance_ids, (list, tuple, set)) or any(
            not isinstance(key, str) or not key.strip() for key in excluded_example_instance_ids):
        raise ValueError('示例实例 ID 必须是明确的字符串')
    if set(gold) & set(excluded_example_instance_ids):
        raise ValueError('校准任务与少样本示例实例重叠')
    if set(judge) - set(gold):
        raise ValueError('Judge 包含未知的黄金集实例')
    for key in set(gold) & set(judge):
        if gold[key]['identity'] != judge[key]['identity']:
            raise ValueError('同一任务的黄金集与 Judge 标识不一致')
    reasons = []
    if len(gold) != expected_count or len(judge) != expected_count:
        reasons.append('incomplete_expected_case_coverage')
    dimensions = {}
    for name in DIMENSIONS:
        human_numeric, left, right, matched, severe, excluded = 0, [], [], 0, [], []
        status_matrix = {status: {other: 0 for other in (*STATUSES, 'missing')} for status in STATUSES}
        human_counts, judge_counts = Counter(), Counter()
        for key in sorted(gold):
            a = gold[key]['dimensions'][name]
            b = judge[key]['dimensions'][name] if key in judge else {'status': 'missing', 'score': None}
            status_matrix[a['status']][b['status']] += 1
            human_counts[a['status']] += 1
            judge_counts[b['status']] += 1
            human_numeric += a['status'] == 'scored'
            if a['status'] == b['status'] == 'scored':
                left.append(a['score'])
                right.append(b['score'])
                matched += a['score'] == b['score']
                if abs(a['score'] - b['score']) >= 2:
                    severe.append({'instance_id': key, 'human': a['score'], 'judge': b['score'],
                                   'delta': abs(a['score'] - b['score'])})
            else:
                excluded.append({'instance_id': key, 'human_status': a['status'], 'judge_status': b['status']})
        alpha = krippendorff_alpha(left, right)
        exact = matched / human_numeric if human_numeric else None
        pass_exact = exact is not None and (exact >= threshold or math.isclose(exact, threshold, abs_tol=1e-12))
        passes = len(left) >= min_numeric and pass_exact and alpha['value'] is not None
        if len(left) < min_numeric:
            reasons.append(f'{name}:insufficient_numeric_pairs')
        if not pass_exact:
            reasons.append(f'{name}:exact_agreement_below_threshold')
        if alpha['value'] is None:
            reasons.append(f'{name}:alpha_undefined')
        dimensions[name] = {
            'human_numeric': human_numeric, 'n_paired': len(left), 'n_exact': matched,
            'exact_agreement': exact, 'exact_denominator': 'all_numeric_gold_labels',
            'paired_exact_agreement': matched / len(left) if left else None,
            'abstained_or_missing': human_numeric - len(left), 'ordinal_alpha': alpha,
            'mean_absolute_difference': sum(abs(a - b) for a, b in zip(left, right)) / len(left) if left else None,
            'severe_disagreements': severe, 'excluded': excluded,
            'human_status_counts': dict(human_counts), 'judge_status_counts': dict(judge_counts),
            'status_confusion_matrix': status_matrix,
            'status_agreement': sum(status_matrix[s][s] for s in STATUSES) / len(gold) if gold else None,
            'quality_gate_pass': passes,
        }
    attr_equal = sum(_attribution_signature(gold[key]['attribution']) == _attribution_signature(judge[key]['attribution'])
                     for key in set(gold) & set(judge))
    return {'metrics_version': 'coding-judge-metrics-v1', 'status': 'computed' if gold else 'pending',
            'expected_count': expected_count, 'min_numeric_pairs': min_numeric, 'exact_threshold': threshold,
            'counts': {'gold': len(gold), 'judge': len(judge), 'paired': len(set(gold) & set(judge)),
                       'missing_judge': sorted(set(gold) - set(judge))},
            'dimensions': dimensions, 'attribution_signature_agreement': attr_equal / len(gold) if gold else None,
            'calibration_pass': not reasons, 'unavailable_reasons': reasons,
            'full_replacement_approved': False,
            'note': '指标以评审已通过外部来源校验为前提。同一数据集上的提示词调优属于校准，不是独立验证，也不能证明可完全替代人工评审。'}

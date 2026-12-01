"""Evidence-independent metrics for already validated human gold / Judge reviews.

These functions validate rating structure, not source authenticity. The file
workflow verifies gold provenance and model outputs before using their results.
Ordinal alpha follows Krippendorff's pooled-marginal rank distance, not interval
squared score differences. Reference: https://www.asc.upenn.edu/sites/default/
files/2021-03/Computing%20Krippendorff%27s%20Alpha-Reliability.pdf
"""

from collections import Counter
import math
import re

from harness.gold.annotation_agreement import DIMENSIONS, HASH_FIELDS, STATUSES, _attribution_signature


def krippendorff_alpha(left, right, level='ordinal'):
    """Two-rater ordinal alpha on 1..5, excluding units with fewer than two ratings."""
    if level != 'ordinal':
        raise ValueError('This implementation explicitly supports ordinal alpha only')
    if not isinstance(left, list) or not isinstance(right, list) or len(left) != len(right):
        raise ValueError('Ratings must be equally sized lists')
    if any(v is not None and (type(v) is not int or not 1 <= v <= 5) for v in left + right):
        raise ValueError('Ratings must be integers 1..5 or explicit missing None')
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
        raise ValueError('Reviews must be lists')
    rows = {}
    for review in reviews:
        if not isinstance(review, dict) or review.get('status') != 'reviewed':
            raise ValueError('Only completed reviews can be compared')
        identity = review.get('identity', {})
        if (not isinstance(identity, dict) or not all(isinstance(identity.get(k), str) and identity[k].strip()
                for k in ('run_id', 'instance_id')) or not all(isinstance(identity.get(k), str)
                and re.fullmatch('[0-9a-f]{64}', identity[k]) for k in HASH_FIELDS)):
            raise ValueError('Incomplete review identity')
        if (review.get('rubric_version') != 'coding-rubric-v1' or review.get('reviewer', {}).get('kind') != kind
                or not isinstance(review['reviewer'].get('id'), str) or not review['reviewer']['id'].strip()):
            raise ValueError('Gold requires human reviews and Judge requires agent reviews under the fixed rubric')
        if kind == 'human' and review.get('gold_status') != 'gold':
            raise ValueError('Candidate labels are not gold')
        if set(review.get('dimensions', {})) != set(DIMENSIONS):
            raise ValueError('Reviews must contain all four dimensions')
        for item in review['dimensions'].values():
            if not isinstance(item, dict) or item.get('status') not in STATUSES:
                raise ValueError('Invalid dimension status')
            score = item.get('score')
            if ((item['status'] == 'scored' and (type(score) is not int or not 1 <= score <= 5))
                    or (item['status'] != 'scored' and score is not None)):
                raise ValueError('Invalid dimension score')
        _attribution_signature(review.get('attribution'))
        key = identity['instance_id']
        if key in rows:
            raise ValueError('Duplicate instance review')
        rows[key] = review
    return rows


def compare_judge_reviews(gold_reviews, judge_reviews, expected_count=30, min_numeric=20,
                          threshold=.85, excluded_example_instance_ids=()):
    """Report each dimension separately; abstention cannot improve exact agreement.

    Exact agreement's denominator is every numeric gold label, including missing
    Judge rows/status abstentions. Alpha and paired agreement use numeric pairs
    only, with exclusions visible. A passing metric is not deployment approval.
    """
    if (type(expected_count) is not int or expected_count < 1 or type(min_numeric) is not int
            or not 1 <= min_numeric <= expected_count or type(threshold) not in (int, float)
            or not math.isfinite(threshold) or not 0 <= threshold <= 1):
        raise ValueError('Invalid calibration count or threshold')
    gold, judge = _index(gold_reviews, 'human'), _index(judge_reviews, 'agent')
    if not isinstance(excluded_example_instance_ids, (list, tuple, set)) or any(
            not isinstance(key, str) or not key.strip() for key in excluded_example_instance_ids):
        raise ValueError('Example instance IDs must be explicit strings')
    if set(gold) & set(excluded_example_instance_ids):
        raise ValueError('Calibration tasks overlap few-shot example instances')
    if set(judge) - set(gold):
        raise ValueError('Judge contains unknown gold instances')
    for key in set(gold) & set(judge):
        if gold[key]['identity'] != judge[key]['identity']:
            raise ValueError('Gold/Judge identity differs for the same task')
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
            'note': 'Metrics assume externally source-validated reviews. Same-set prompt tuning is calibration, '
                    'not independent validation or proof that human review can be fully replaced.'}

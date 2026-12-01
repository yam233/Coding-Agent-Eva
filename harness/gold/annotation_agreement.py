"""Pre-adjudication agreement for source-validated, independent rubric reviews.

This module checks review structure and paired identity, not whether cited events
support a judgment or whether a human's independence declaration is truthful.
The caller must validate reviews against their immutable source evidence first.
No metric or agreement gate automatically promotes candidates to gold labels.
"""

from collections import Counter
from datetime import datetime, timedelta
import math
import re

DIMENSIONS = ('planning', 'tool_use', 'debugging', 'context_management')
STATUSES = ('scored', 'not_applicable', 'insufficient_evidence')
HASH_FIELDS = ('run_sha256', 'events_sha256', 'rubric_sha256',
               'hard_evidence_sha256', 'implementation_sha256')


def cohen_kappa(left, right, weights=None):
    """Cohen's kappa on fixed ordinal labels 1..5, with undefined results as null.

    Unweighted is the primary metric. Linear weighting uses |i-j| and is a
    separately reported ordinal sensitivity metric, never a substitute gate.
    """
    if weights not in (None, 'linear'):
        raise ValueError('weights must be None or linear')
    if not isinstance(left, list) or not isinstance(right, list) or len(left) != len(right):
        raise ValueError('Ratings must be equally sized lists')
    if any(type(v) is not int or not 1 <= v <= 5 for v in left + right):
        raise ValueError('Ratings must be integers from 1 to 5; missing values must be excluded explicitly')
    matrix = [[0 for _ in range(5)] for _ in range(5)]
    for a, b in zip(left, right):
        matrix[a - 1][b - 1] += 1
    n = len(left)
    result = {'value': None, 'n': n, 'reason': None, 'confusion_matrix': matrix,
              'labels': [1, 2, 3, 4, 5], 'weights': weights}
    if not n:
        result['reason'] = 'no_paired_numeric_scores'
        return result
    row_counts = [sum(row) for row in matrix]
    column_counts = [sum(matrix[i][j] for i in range(5)) for j in range(5)]
    distance = lambda i, j: abs(i - j) if weights == 'linear' else int(i != j)
    observed = sum(matrix[i][j] * distance(i, j) for i in range(5) for j in range(5))
    expected = sum(row_counts[i] * column_counts[j] * distance(i, j)
                   for i in range(5) for j in range(5))
    if expected == 0:
        result['reason'] = 'zero_expected_disagreement'
        return result
    result['value'] = 1 - observed * n / expected
    return result


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _evidence_shape(refs):
    if not isinstance(refs, list):
        raise ValueError('Evidence must be a list')
    for ref in refs:
        if not isinstance(ref, dict) or not _text(ref.get('supports')):
            raise ValueError('Evidence needs a support explanation')
        if 'event_id' in ref:
            if not _text(ref['event_id']) or 'source' in ref:
                raise ValueError('Invalid evidence event ID')
        elif ref.get('source') not in ('run', 'hard') or not _text(ref.get('pointer')):
            raise ValueError('Invalid typed evidence reference')


def _attribution_signature(value):
    if not isinstance(value, dict) or value.get('status') not in ('pending', 'reviewed', 'not_applicable'):
        raise ValueError('Invalid attribution status')
    items = value.get('items')
    if not isinstance(items, list):
        raise ValueError('Attribution items must be a list')
    if value['status'] != 'reviewed':
        if items:
            raise ValueError('Unreviewed attribution cannot contain final labels')
        if value['status'] == 'not_applicable' and not _text(value.get('rationale')):
            raise ValueError('Not-applicable attribution requires a reason')
        return {'status': value['status'], 'primary': None, 'contributing': []}
    if not _text(value.get('rationale')) or not items:
        raise ValueError('Reviewed attribution needs a causal explanation')
    primary, contributing, tags = [], [], set()
    for item in items:
        if not isinstance(item, dict) or not _text(item.get('tag')) or item.get('role') not in ('primary', 'contributing'):
            raise ValueError('Invalid attribution tag or role')
        if item['tag'] in tags or not _text(item.get('rationale')):
            raise ValueError('Duplicate attribution tag or missing explanation')
        tags.add(item['tag'])
        _evidence_shape(item.get('evidence'))
        if item['tag'] != 'unknown' and not item['evidence']:
            raise ValueError('Confirmed causes require evidence')
        (primary if item['role'] == 'primary' else contributing).append(item['tag'])
    if len(primary) != 1 or ('unknown' in tags and len(tags) != 1):
        raise ValueError('Attribution needs one primary; unknown must stand alone')
    return {'status': 'reviewed', 'primary': primary[0], 'contributing': sorted(contributing)}


def _validate_review(review, round_name):
    if not isinstance(review, dict) or review.get('status') != 'reviewed':
        raise ValueError('Agreement accepts reviewed records only')
    if review.get('rubric_version') != 'coding-rubric-v1':
        raise ValueError('Agreement requires one fixed coding-rubric-v1 version')
    identity = review.get('identity')
    if not isinstance(identity, dict) or not all(_text(identity.get(k)) for k in ('instance_id', 'run_id')):
        raise ValueError('Review identity lacks instance/run identity')
    if not all(isinstance(identity.get(k), str) and re.fullmatch(r'[0-9a-f]{64}', identity[k]) for k in HASH_FIELDS):
        raise ValueError('Review identity lacks complete source hashes')
    reviewer = review.get('reviewer')
    if not isinstance(reviewer, dict) or not _text(reviewer.get('id')) or reviewer.get('kind') not in ('human', 'agent'):
        raise ValueError('Reviewer must have ID and human/agent kind')
    try:
        when = datetime.fromisoformat(review['reviewed_at'])
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError('Invalid review timestamp') from exc
    if when.tzinfo is None:
        raise ValueError('Review timestamp requires a timezone')
    protocol = review.get('annotation_protocol')
    if (not isinstance(protocol, dict) or protocol.get('round') != round_name
            or type(protocol.get('independent')) is not bool
            or type(protocol.get('saw_other_labels')) is not bool):
        raise ValueError('Missing or malformed annotation round/independence declaration')
    assessment = review.get('trace_assessment')
    if (not isinstance(assessment, dict) or type(assessment.get('complete_for_scoring')) is not bool
            or not _text(assessment.get('rationale'))):
        raise ValueError('Reviewed trace completeness needs a boolean and rationale')
    dimensions = review.get('dimensions')
    if not isinstance(dimensions, dict) or set(dimensions) != set(DIMENSIONS):
        raise ValueError('Reviews must cover all four process dimensions')
    for name, item in dimensions.items():
        if not isinstance(item, dict) or item.get('status') not in STATUSES or not _text(item.get('rationale')):
            raise ValueError(f'Invalid score/status/rationale: {name}')
        score = item.get('score')
        if item['status'] == 'scored':
            if type(score) is not int or not 1 <= score <= 5:
                raise ValueError('Scores must be integers from 1 to 5')
            if not item.get('evidence'):
                raise ValueError('A score requires evidence')
        elif score is not None:
            raise ValueError('Unscored statuses require null scores')
        _evidence_shape(item.get('evidence'))
    _attribution_signature(review.get('attribution'))
    return identity['instance_id'], when


def compare_reviews(reviews_a, reviews_b, mode, expected_count=30, min_pairs=20, threshold=.7):
    """Compare original independent reviews; consensus must be recorded separately.

    The quality gate is a pre-adjudication agreement/coverage gate only. It does
    not certify gold, semantic correctness, source authenticity or real human
    independence. Empty rounds produce a pending result without invented scores.
    """
    if mode not in ('dual_human', 'self_repeat'):
        raise ValueError('mode must be dual_human or self_repeat')
    if (type(expected_count) is not int or expected_count < 1 or type(min_pairs) is not int
            or not 1 <= min_pairs <= expected_count or type(threshold) not in (int, float)
            or not math.isfinite(threshold) or not -1 <= threshold <= 1):
        raise ValueError('Invalid expected count, minimum pairs or threshold')
    if not isinstance(reviews_a, list) or not isinstance(reviews_b, list):
        raise ValueError('Reviews must be lists')
    indexed, times = {}, {}
    all_reviews = reviews_a + reviews_b
    rubric_hashes = set()
    for round_name, reviews in (('A', reviews_a), ('B', reviews_b)):
        indexed[round_name], times[round_name] = {}, []
        for review in reviews:
            key, when = _validate_review(review, round_name)
            if key in indexed[round_name]:
                raise ValueError(f'Duplicate instance in round {round_name}: {key}')
            indexed[round_name][key] = review
            times[round_name].append(when)
            rubric_hashes.add(review['identity']['rubric_sha256'])
    if len(rubric_hashes) > 1:
        raise ValueError('Reviews use different rubric hashes')
    left, right = indexed['A'], indexed['B']
    paired = sorted(left.keys() & right.keys())
    for key in paired:
        if left[key]['identity'] != right[key]['identity']:
            raise ValueError(f'Paired review identity differs: {key}')

    reasons, human_reasons = [], []
    identities = {name: sorted({r['reviewer']['id'] for r in values})
                  for name, values in (('A', reviews_a), ('B', reviews_b))}
    if not reviews_a or not reviews_b:
        human_reasons.append('missing_annotation_round')
    if any(r['reviewer']['kind'] != 'human' for r in all_reviews):
        human_reasons.append('nonhuman_annotations_exploratory_only')
    if any(len(identities[name]) != 1 for name in ('A', 'B')):
        human_reasons.append('each_round_requires_one_identified_reviewer')
    if any(not r['annotation_protocol']['independent'] or r['annotation_protocol']['saw_other_labels']
           for r in all_reviews):
        human_reasons.append('independence_or_blinding_not_declared')
    gap = None
    if times['A'] and times['B']:
        gap = (min(times['B']) - max(times['A'])).total_seconds()
    if all(len(identities[name]) == 1 for name in ('A', 'B')):
        same_person = identities['A'][0] == identities['B'][0]
        if mode == 'dual_human' and same_person:
            human_reasons.append('dual_human_requires_two_distinct_people')
        if mode == 'self_repeat':
            if not same_person:
                human_reasons.append('self_repeat_requires_the_same_person')
            if gap is None or gap < timedelta(days=7).total_seconds():
                human_reasons.append('self_repeat_requires_seven_days_between_complete_rounds')
    reasons.extend(human_reasons)
    if len(left) != expected_count or len(right) != expected_count or len(paired) != expected_count:
        reasons.append('incomplete_expected_sample_coverage')
    if any(not r['trace_assessment']['complete_for_scoring'] for r in all_reviews):
        reasons.append('source_trace_completeness_not_confirmed')

    cases = []
    for key in sorted(left.keys() | right.keys()):
        a, b = left.get(key), right.get(key)
        case = {'instance_id': key, 'identity': dict((a or b)['identity']), 'paired': bool(a and b),
                'differences': [], 'requires_adjudication': False, 'severe_dimension_ids': [],
                'attribution_pending': any(r and r['attribution']['status'] == 'pending' for r in (a, b))}
        if a is None or b is None:
            case['missing_round'] = 'A' if a is None else 'B'
        else:
            for name in DIMENSIONS:
                x, y = a['dimensions'][name], b['dimensions'][name]
                if x['status'] != y['status']:
                    case['differences'].append({'kind': 'status', 'dimension': name,
                        'left': x['status'], 'right': y['status'], 'severe': False})
                elif x['status'] == 'scored' and x['score'] != y['score']:
                    delta = abs(x['score'] - y['score'])
                    case['differences'].append({'kind': 'score', 'dimension': name,
                        'left': x['score'], 'right': y['score'], 'delta': delta, 'severe': delta >= 2})
                    if delta >= 2:
                        case['severe_dimension_ids'].append(name)
            x, y = _attribution_signature(a['attribution']), _attribution_signature(b['attribution'])
            if x != y:
                case['differences'].append({'kind': 'attribution', 'left': x, 'right': y, 'severe': False})
            case['requires_adjudication'] = bool(case['differences'])
        cases.append(case)

    dimensions = {}
    for name in DIMENSIONS:
        numeric_a, numeric_b, excluded, severe = [], [], [], []
        left_statuses = Counter(r['dimensions'][name]['status'] for r in reviews_a)
        right_statuses = Counter(r['dimensions'][name]['status'] for r in reviews_b)
        status_pairs = {status: {other: 0 for other in STATUSES} for status in STATUSES}
        numeric_ids = []
        for key in paired:
            a, b = left[key]['dimensions'][name], right[key]['dimensions'][name]
            status_pairs[a['status']][b['status']] += 1
            if a['status'] == b['status'] == 'scored':
                numeric_a.append(a['score'])
                numeric_b.append(b['score'])
                numeric_ids.append(key)
                if abs(a['score'] - b['score']) >= 2:
                    severe.append({'instance_id': key, 'left': a['score'], 'right': b['score'],
                                   'delta': abs(a['score'] - b['score'])})
            else:
                excluded.append({'instance_id': key, 'reason': 'both_numeric_scores_required',
                                 'left_status': a['status'], 'right_status': b['status']})
        n = len(numeric_a)
        primary = cohen_kappa(numeric_a, numeric_b)
        acceptable = primary['value'] is not None and (primary['value'] >= threshold
                     or math.isclose(primary['value'], threshold, rel_tol=0, abs_tol=1e-12))
        dimension_pass = n >= min_pairs and acceptable
        if n < min_pairs:
            reasons.append(f'{name}:insufficient_numeric_pairs')
        elif primary['value'] is None:
            reasons.append(f'{name}:kappa_undefined')
        elif not acceptable:
            reasons.append(f'{name}:unweighted_kappa_below_threshold')
        dimensions[name] = {
            'n_paired': n, 'paired_instance_ids': numeric_ids,
            'coverage_of_expected': n / expected_count,
            'unweighted_kappa': primary, 'linear_weighted_kappa': cohen_kappa(numeric_a, numeric_b, weights='linear'),
            'exact_agreement': sum(a == b for a, b in zip(numeric_a, numeric_b)) / n if n else None,
            'mean_absolute_difference': sum(abs(a - b) for a, b in zip(numeric_a, numeric_b)) / n if n else None,
            'severe_disagreements': severe, 'severe_disagreement_rate': len(severe) / n if n else None,
            'excluded': excluded, 'left_status_counts': {s: left_statuses[s] for s in STATUSES},
            'right_status_counts': {s: right_statuses[s] for s in STATUSES}, 'status_confusion_matrix': status_pairs,
            'status_agreement': sum(status_pairs[s][s] for s in STATUSES) / len(paired) if paired else None,
            'left_score_counts': {str(s): numeric_a.count(s) for s in range(1, 6)},
            'right_score_counts': {str(s): numeric_b.count(s) for s in range(1, 6)},
            'quality_gate_pass': dimension_pass,
        }
    return {
        'agreement_version': 'coding-annotation-agreement-v1', 'stage': 'pre_adjudication',
        'status': 'pending' if not paired or len(paired) != expected_count else 'computed',
        'mode': mode, 'expected_count': expected_count, 'min_pairs_per_dimension': min_pairs,
        'threshold': threshold, 'primary_metric': 'unweighted_cohen_kappa',
        'secondary_metric': 'linear_weighted_cohen_kappa', 'reviewers': identities,
        'round_gap_seconds': gap, 'independence_basis': 'reviewer_self_declaration_not_independently_verified',
        'counts': {'round_a': len(left), 'round_b': len(right), 'paired': len(paired), 'expected': expected_count,
                   'unmatched_a': sorted(left.keys() - right.keys()), 'unmatched_b': sorted(right.keys() - left.keys()),
                   'adjudication_cases': sum(c['requires_adjudication'] for c in cases),
                   'severe_cases': sum(bool(c['severe_dimension_ids']) for c in cases),
                   'pending_attribution_cases': sum(c['attribution_pending'] for c in cases)},
        'cases': cases, 'dimensions': dimensions, 'human_eligible': not human_reasons,
        'human_eligibility_reasons': human_reasons, 'quality_gate_pass': not reasons,
        'unavailable_reasons': reasons,
        'gold_exported': False,
        'note': 'Compute before adjudication. Keep original reviews; every label difference needs a recorded decision, '
                'differences of two or more points require joint review. Passing this gate does not certify gold.',
    }

"""Explicit consensus decisions and readiness gates for source-validated reviews.

These pure helpers do not certify event semantics, human identity, or actual
elapsed time. The caller must verify source evidence and timestamps before use.
Original independent agreement is retained; consensus is never re-scored as kappa.
"""

from copy import deepcopy
from datetime import datetime
import re

from harness.gold.annotation_agreement import (
    DIMENSIONS, STATUSES, _attribution_signature, _evidence_shape, compare_reviews,
)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _hash(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[0-9a-f]{64}', value))


def _time(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('Adjudication requires an ISO timestamp') from exc
    if parsed.tzinfo is None:
        raise ValueError('Adjudication timestamp requires timezone')
    return parsed


def _requirements(comparison):
    result = {}
    for case in comparison['cases']:
        if not case['paired']:
            continue
        dimensions = sorted({d['dimension'] for d in case['differences'] if d['kind'] in ('score', 'status')})
        attribution = case.get('attribution_pending', False) or any(
            d['kind'] == 'attribution' for d in case['differences'])
        if dimensions or attribution:
            result[case['instance_id']] = {
                'identity': case['identity'], 'dimensions': dimensions,
                'attribution_required': attribution, 'severe': bool(case['severe_dimension_ids']),
                'differences': case['differences'],
            }
    return result


def adjudication_template(comparison, comparison_sha256):
    if not _hash(comparison_sha256):
        raise ValueError('Comparison hash must be a SHA-256 hex digest')
    return {
        'adjudication_version': 'coding-gold-adjudication-v1',
        'comparison_sha256': comparison_sha256, 'status': 'draft',
        'adjudicator': {'id': None, 'kind': None}, 'reviewed_at': None,
        'participants': [], 'rationale': '',
        'cases': [{'instance_id': key, 'identity': deepcopy(value['identity']),
                   'severe': value['severe'], 'rationale': '', 'rubric_note': '',
                   'dimensions': {name: {'status': None, 'score': None, 'rationale': '', 'evidence': []}
                                  for name in value['dimensions']},
                   'attribution_required': value['attribution_required'], 'attribution': None}
                  for key, value in _requirements(comparison).items()],
    }


def _dimension_decision(value):
    if (not isinstance(value, dict) or value.get('status') not in STATUSES
            or not _text(value.get('rationale'))):
        raise ValueError('A dimension decision needs status and criterion-based rationale')
    _evidence_shape(value.get('evidence'))
    if value['status'] == 'scored':
        if type(value.get('score')) is not int or not 1 <= value['score'] <= 5:
            raise ValueError('An adjudicated score must be an integer from 1 to 5; never average')
        if not value['evidence'] or not any('event_id' in ref for ref in value['evidence']):
            raise ValueError('An adjudicated process score requires trace evidence')
    elif value.get('score') is not None:
        raise ValueError('Unscored adjudication decisions require null scores')


def _balance(labels):
    low, middle, high, incomplete = [], [], [], []
    for label in labels:
        key = label['identity']['instance_id']
        values = [label['dimensions'][name] for name in DIMENSIONS]
        if not all(value['status'] == 'scored' for value in values):
            incomplete.append(key)
            continue
        mean = sum(value['score'] for value in values) / 4
        (low if mean <= 2 else high if mean >= 4 else middle).append(key)
    complete = len(low) + len(middle) + len(high)
    passed = complete >= 20 and len(low) >= 5 and len(high) >= 5 and abs(len(low) - len(high)) <= 2
    return {'low': len(low), 'middle': len(middle), 'high': len(high),
            'complete_numeric': complete, 'incomplete_numeric': len(incomplete),
            'instance_ids': {'low': low, 'middle': middle, 'high': high, 'incomplete': incomplete},
            'definitions': {'low': 'mean of all four numeric scores <= 2',
                            'middle': '2 < mean of all four numeric scores < 4',
                            'high': 'mean of all four numeric scores >= 4'},
            'thresholds': {'minimum_complete_numeric': 20, 'minimum_low': 5,
                           'minimum_high': 5, 'maximum_low_high_count_difference': 2},
            'passed': passed,
            'note': 'Operational candidate acceptance rule; never create or change ratings to satisfy balance.'}


def adjudicate(reviews_a, reviews_b, comparison, decisions, expected_comparison_sha256):
    """Merge explicit consensus choices; return no gold labels until all gates pass.

    Malformed or stale decisions raise ValueError. Valid but draft, nonhuman,
    insufficiently balanced or otherwise unqualified inputs return not_ready.
    The comparison must be the unmodified result of compare_reviews. Final
    candidate labels still need caller-side source/evidence validation.
    """
    if (not _hash(expected_comparison_sha256) or not isinstance(decisions, dict)
            or decisions.get('comparison_sha256') != expected_comparison_sha256):
        raise ValueError('Adjudication comparison hash differs from current comparison')
    try:
        fresh = compare_reviews(reviews_a, reviews_b, comparison['mode'],
                                expected_count=comparison['expected_count'],
                                min_pairs=comparison['min_pairs_per_dimension'], threshold=comparison['threshold'])
    except (KeyError, TypeError) as exc:
        raise ValueError('Invalid comparison metadata') from exc
    if fresh != comparison:
        raise ValueError('Supplied comparison differs from the original independent reviews')
    state = decisions.get('status')
    if state not in ('draft', 'reviewed') or decisions.get('adjudication_version') != 'coding-gold-adjudication-v1':
        raise ValueError('Invalid adjudication status or version')
    if not isinstance(decisions.get('cases'), list):
        raise ValueError('Adjudication cases must be a list')
    requirements = _requirements(comparison)
    choices = {}
    for item in decisions['cases']:
        if not isinstance(item, dict) or not _text(item.get('instance_id')):
            raise ValueError('Invalid adjudication case')
        key = item['instance_id']
        if key not in requirements:
            raise ValueError('Unexpected decision for a case without a conflict or pending attribution')
        if key in choices:
            raise ValueError('Duplicate adjudication case')
        if item.get('identity') != requirements[key]['identity']:
            raise ValueError('Adjudication case identity differs from comparison')
        if set(item.get('dimensions', {})) != set(requirements[key]['dimensions']):
            raise ValueError('Dimension decisions must cover exactly the actual conflicts')
        if bool(item.get('attribution_required')) != requirements[key]['attribution_required']:
            raise ValueError('Attribution decision requirement differs from comparison')
        choices[key] = item
    if state == 'reviewed' and set(choices) != set(requirements):
        raise ValueError('Missing explicit adjudication decisions')

    reasons = []
    if not comparison['quality_gate_pass']:
        reasons.append('pre_adjudication_quality_gate_failed')
    if not comparison['human_eligible']:
        reasons.append('original_annotations_not_human_eligible')
    fixed_protocol = (comparison['expected_count'] == 30 and comparison['min_pairs_per_dimension'] >= 20
                      and comparison['threshold'] >= .7)
    if not fixed_protocol:
        reasons.append('current_gold_protocol_requires_30_cases_20_pairs_and_kappa_0_7')
    people = decisions.get('participants')
    if not isinstance(people, list) or any(not _text(p) for p in people) or len(people) != len(set(people)):
        raise ValueError('Participants must be distinct nonempty human identifiers')
    adjudicator = decisions.get('adjudicator', {})
    when = None
    if state != 'reviewed':
        reasons.append('adjudication_pending')
    else:
        if (not isinstance(adjudicator, dict) or not _text(adjudicator.get('id'))
                or adjudicator.get('kind') not in ('human', 'agent') or not _text(decisions.get('rationale'))):
            raise ValueError('Reviewed adjudication requires an identified adjudicator and rationale')
        when = _time(decisions.get('reviewed_at'))
        if adjudicator['kind'] != 'human':
            reasons.append('human_adjudicator_required')
        required_people = {r['reviewer']['id'] for r in reviews_a + reviews_b} | {adjudicator['id']}
        if not required_people <= set(people):
            reasons.append('joint_review_participants_missing')
        latest_review = max((_time(r['reviewed_at']) for r in reviews_a + reviews_b), default=None)
        if latest_review is not None and when < latest_review:
            reasons.append('adjudication_precedes_original_reviews')

    a = {r['identity']['instance_id']: r for r in reviews_a}
    b = {r['identity']['instance_id']: r for r in reviews_b}
    candidate_labels, proposals = [], []
    for key in sorted(a.keys() & b.keys()):
        label = deepcopy(a[key])
        label.pop('annotation_protocol', None)
        item = choices.get(key)
        if state == 'reviewed' and item is not None:
            if not _text(item.get('rationale')):
                raise ValueError('A conflict decision requires a joint-review rationale')
            for name, value in item['dimensions'].items():
                _dimension_decision(value)
                label['dimensions'][name] = deepcopy(value)
            if requirements[key]['attribution_required']:
                signature = _attribution_signature(item.get('attribution'))
                if signature['status'] not in ('reviewed', 'not_applicable'):
                    raise ValueError('Pending or conflicting attribution requires a final reviewed or not-applicable decision')
                label['attribution'] = deepcopy(item['attribution'])
            elif item.get('attribution') is not None:
                raise ValueError('Cannot change agreed attribution without a recorded conflict')
        if state == 'reviewed':
            label['reviewer'] = deepcopy(adjudicator)
            label['reviewed_at'] = decisions['reviewed_at']
        if label['attribution']['status'] == 'pending':
            reasons.append(f'{key}:attribution_pending')
        label['gold_provenance'] = {
            'comparison_sha256': expected_comparison_sha256,
            'adjudication_status': state,
            'source_annotations': [deepcopy(a[key]), deepcopy(b[key])],
            'decision': deepcopy(item) if state == 'reviewed' and item is not None else None,
        }
        candidate_labels.append(label)
        if key in requirements and requirements[key]['differences']:
            proposals.append({'instance_id': key, 'identity': deepcopy(a[key]['identity']),
                              'status': 'proposal_requires_review',
                              'observed_disagreements': deepcopy(requirements[key]['differences']),
                              'adjudicator_note': item.get('rubric_note', '') if state == 'reviewed' and item else '',
                              'instruction': 'Review whether anchors need clarification; no rubric change is applied.'})
    balance = _balance(candidate_labels)
    if not balance['passed']:
        reasons.append('final_score_strata_not_balanced')
    if len(candidate_labels) != 30:
        reasons.append('thirty_paired_cases_required')
    reasons = list(dict.fromkeys(reasons))
    ready = not reasons
    for label in candidate_labels:
        label['gold_status'] = 'gold' if ready else 'candidate'
    return {'status': 'gold_ready' if ready else 'not_ready',
            'labels': deepcopy(candidate_labels) if ready else [],
            'candidate_labels': candidate_labels,
            'readiness': {'ready': ready, 'reasons': reasons, 'balance': balance,
                          'pre_adjudication_quality_gate_pass': comparison['quality_gate_pass'],
                          'human_eligible': comparison['human_eligible'],
                          'fixed_protocol_satisfied': fixed_protocol,
                          'adjudication_reviewed': state == 'reviewed'},
            'rubric_revision_candidates': proposals,
            'pre_adjudication_metrics': deepcopy(comparison['dimensions']),
            'note': 'Readiness is conditional on caller-verified source evidence and real timestamps. '
                    'Original independent kappa is retained; consensus labels are not an agreement re-test.'}

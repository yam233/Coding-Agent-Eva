"""Validate evidence-backed reviews; never infer subjective scores from trace signals."""

from datetime import datetime
import json
from pathlib import Path

from harness.openhands_config import ROOT

DIMENSIONS = ('planning', 'tool_use', 'debugging', 'context_management')
RUBRIC_PATH = ROOT / 'config/coding-rubric-v1.json'


def load_rubric(path=RUBRIC_PATH):
    rubric = json.loads(Path(path).read_text())
    if (rubric.get('rubric_version') != 'coding-rubric-v1' or rubric.get('hard_weight') != .6
            or rubric.get('soft_weight') != .4 or set(rubric.get('dimensions', {})) != set(DIMENSIONS)):
        raise ValueError('Unexpected v1 rubric identity or weights')
    for value in rubric['dimensions'].values():
        if value.get('weight') != .1 or set(value.get('anchors', {})) != {'1', '2', '3', '4', '5'}:
            raise ValueError('Each v1 process dimension needs weight 0.1 and five anchors')
    if not rubric.get('failure_tags'):
        raise ValueError('Missing attribution definitions')
    return rubric


def review_template(identity, rubric, hard_status):
    return {
        'identity': dict(identity), 'rubric_version': rubric['rubric_version'], 'status': 'draft',
        'reviewer': {'id': None, 'kind': None}, 'reviewed_at': None,
        'trace_assessment': {'complete_for_scoring': None, 'rationale': ''},
        'dimensions': {name: {'status': 'insufficient_evidence', 'score': None,
                              'rationale': '', 'evidence': []} for name in DIMENSIONS},
        'attribution': {'status': 'not_applicable' if hard_status == 'resolved' else 'pending',
                        'items': [], 'rationale': 'Official task resolved' if hard_status == 'resolved' else ''},
    }


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _pointer(source, pointer):
    if not isinstance(pointer, str) or not pointer.startswith('/'):
        raise ValueError('Evidence pointer must be a nonempty JSON pointer')
    try:
        for part in pointer[1:].split('/'):
            part = part.replace('~1', '/').replace('~0', '~')
            source = source[int(part)] if isinstance(source, list) else source[part]
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise ValueError(f'Unknown evidence pointer: {pointer}') from exc
    return source


def _evidence(refs, trace, sources, event_required=False):
    if not isinstance(refs, list) or not refs:
        raise ValueError('A scored conclusion requires evidence')
    has_event = False
    for ref in refs:
        if not isinstance(ref, dict) or not _text(ref.get('supports')):
            raise ValueError('Evidence requires an explanation of what it supports')
        if 'event_id' in ref:
            if 'source' in ref or ref['event_id'] not in trace['event_index']:
                raise ValueError('Unknown or ambiguous evidence event')
            has_event = True
        elif ref.get('source') in sources:
            _pointer(sources[ref['source']], ref.get('pointer'))
        else:
            raise ValueError('Unknown evidence source')
    if event_required and not has_event:
        raise ValueError('Process scores need at least one trace event')


def _attribution(value, hard, trace, sources, rubric):
    status = value.get('status')
    items = value.get('items')
    if status not in ('pending', 'not_applicable', 'reviewed') or not isinstance(items, list):
        raise ValueError('Invalid attribution status/items')
    if status != 'reviewed':
        if items:
            raise ValueError('Unreviewed attribution cannot contain final labels')
        if status == 'not_applicable' and hard['status'] == 'unresolved':
            raise ValueError('Official unresolved cases require pending or reviewed failure attribution')
        if status == 'not_applicable' and not _text(value.get('rationale')):
            raise ValueError('Not-applicable attribution requires rationale')
        return
    if hard['status'] == 'resolved':
        raise ValueError('A resolved task cannot receive task-failure attribution')
    if not _text(value.get('rationale')) or not items:
        raise ValueError('Reviewed attribution requires a causal rationale and primary label')
    if sum(item.get('role') == 'primary' for item in items) != 1:
        raise ValueError('Attribution requires exactly one primary cause')
    tags = set()
    for item in items:
        tag = item.get('tag')
        if tag not in rubric['failure_tags'] or tag in tags or item.get('role') not in ('primary', 'contributing'):
            raise ValueError('Unknown/duplicate attribution tag or role')
        tags.add(tag)
        if not _text(item.get('rationale')):
            raise ValueError('Each cause requires a rationale')
        if tag == 'unknown':
            if len(items) != 1:
                raise ValueError('Unknown cause must stand alone')
            if item.get('evidence'):
                _evidence(item['evidence'], trace, sources)
        else:
            _evidence(item.get('evidence'), trace, sources)


def score_review(hard, trace, review, rubric, identity, sources):
    if review.get('identity') != identity or review.get('rubric_version') != rubric['rubric_version']:
        raise ValueError('Review identity differs from current run, trace, grader or rubric')
    state = review.get('status')
    if state not in ('draft', 'reviewed'):
        raise ValueError('Review status must be draft or reviewed')
    if state == 'reviewed':
        reviewer = review.get('reviewer', {})
        if not _text(reviewer.get('id')) or reviewer.get('kind') not in ('human', 'agent'):
            raise ValueError('Reviewed scores require reviewer ID and truthful human/agent kind')
        try:
            when = datetime.fromisoformat(review['reviewed_at'])
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError('Reviewed scores require an ISO review timestamp') from exc
        if when.tzinfo is None:
            raise ValueError('Review timestamp requires timezone')
    assessment = review.get('trace_assessment', {})
    complete = assessment.get('complete_for_scoring')
    if complete is not None and type(complete) is not bool:
        raise ValueError('Trace completeness must be boolean or null')
    if (state == 'reviewed' or complete is not None) and not _text(assessment.get('rationale')):
        raise ValueError('Trace completeness assessment requires rationale')
    dimensions = review.get('dimensions', {})
    if set(dimensions) != set(DIMENSIONS):
        raise ValueError('Review must explicitly cover all four dimensions')
    scored, points, detail = 0, 0.0, {}
    for name in DIMENSIONS:
        value = dimensions[name]
        status, score = value.get('status'), value.get('score')
        if status not in ('scored', 'not_applicable', 'insufficient_evidence'):
            raise ValueError(f'Invalid dimension status: {name}')
        contribution = None
        if status == 'scored':
            if type(score) is not int or not 1 <= score <= 5:
                raise ValueError(f'{name} score must be an integer from 1 to 5')
            if not _text(value.get('rationale')):
                raise ValueError('A score requires criterion-based rationale')
            _evidence(value.get('evidence'), trace, sources, event_required=True)
            contribution = round(100 * rubric['dimensions'][name]['weight'] * (score - 1) / 4, 8)
            points += contribution
            scored += 1
        else:
            if score is not None:
                raise ValueError('Unscored dimensions must have null score')
            if (status == 'not_applicable' or state == 'reviewed') and not _text(value.get('rationale')):
                raise ValueError('Missing/N/A score requires a stated reason')
            if value.get('evidence'):
                _evidence(value['evidence'], trace, sources)
        detail[name] = dict(value, weighted_points=contribution)
    attribution = review.get('attribution', {})
    _attribution(attribution, hard, trace, sources, rubric)
    if state != 'reviewed' and attribution.get('status') == 'reviewed':
        raise ValueError('Final attribution requires a reviewed document')
    known_hard = hard['status'] in ('resolved', 'unresolved') and type(hard.get('resolved')) is bool
    if known_hard and (hard['status'] == 'resolved') != hard['resolved']:
        raise ValueError('Contradictory hard result')
    hard_points = round(100 * rubric['hard_weight'] * int(hard['resolved']), 8) if known_hard else None
    reasons = []
    if not known_hard:
        reasons.append('official_result_not_validly_graded')
    if state != 'reviewed':
        reasons.append('review_pending')
    if not trace['integrity']['structurally_valid']:
        reasons.append('trace_structure_incomplete')
    if complete is not True:
        reasons.append('trace_completeness_not_confirmed')
    if scored != len(DIMENSIONS):
        reasons.append('one_or_more_process_dimensions_unscored')
    return {'rubric_version': rubric['rubric_version'], 'identity': dict(identity),
            'review_status': state, 'reviewer': review.get('reviewer'), 'reviewed_at': review.get('reviewed_at'),
            'hard': hard, 'hard_points': hard_points,
            'process': {'dimensions': detail, 'scored_dimensions': scored, 'total_dimensions': 4,
                        'coverage': scored / 4, 'observed_points': round(points, 8) if scored else None,
                        'maximum_points': 40, 'trace_assessment': assessment},
            'composite_score': round(hard_points + points, 8) if not reasons else None,
            'composite_unavailable_reasons': reasons, 'attribution': attribution,
            'note': 'Composite is supplemental; official resolved is unchanged. No missing-score imputation.'}

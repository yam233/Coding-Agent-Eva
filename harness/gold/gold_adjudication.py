"""对已验证来源的评审记录明确共识决议，并检查就绪门槛。

这些纯辅助函数不认证事件语义、人员身份或实际经过时间。
调用方必须先验证源证据和时间戳。保留原始独立一致性结果，
禁止基于共识重新计算 Kappa。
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
        raise ValueError('仲裁必须提供 ISO 格式时间戳') from exc
    if parsed.tzinfo is None:
        raise ValueError('仲裁时间戳必须包含时区')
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
        raise ValueError('比较结果哈希必须是 SHA-256 十六进制摘要')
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
        raise ValueError('维度决议必须提供状态和基于标准的理由')
    _evidence_shape(value.get('evidence'))
    if value['status'] == 'scored':
        if type(value.get('score')) is not int or not 1 <= value['score'] <= 5:
            raise ValueError('仲裁分数必须为 1 至 5 的整数，禁止取平均值')
        if not value['evidence'] or not any('event_id' in ref for ref in value['evidence']):
            raise ValueError('仲裁过程分数必须有轨迹证据')
    elif value.get('score') is not None:
        raise ValueError('未评分仲裁决议的分数必须为 null')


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
            'definitions': {'low': '四个数值分数的均值 <= 2',
                            'middle': '2 < 四个数值分数的均值 < 4',
                            'high': '四个数值分数的均值 >= 4'},
            'thresholds': {'minimum_complete_numeric': 20, 'minimum_low': 5,
                           'minimum_high': 5, 'maximum_low_high_count_difference': 2},
            'passed': passed,
            'note': '候选集操作性验收规则；禁止为满足均衡要求而创建或修改评分。'}


def adjudicate(reviews_a, reviews_b, comparison, decisions, expected_comparison_sha256):
    """合并明确的共识选择；全部门槛通过后才返回黄金标签。

    格式无效或过期决议会引发 ValueError。格式有效但处于草稿状态、
    非人工、均衡性不足或因其他原因不合格的输入返回 not_ready。
    comparison 必须是 compare_reviews 未经修改的结果。
    最终候选标签仍须由调用方验证来源与证据。
    """
    if (not _hash(expected_comparison_sha256) or not isinstance(decisions, dict)
            or decisions.get('comparison_sha256') != expected_comparison_sha256):
        raise ValueError('仲裁比较哈希与当前比较结果不一致')
    try:
        fresh = compare_reviews(reviews_a, reviews_b, comparison['mode'],
                                expected_count=comparison['expected_count'],
                                min_pairs=comparison['min_pairs_per_dimension'], threshold=comparison['threshold'])
    except (KeyError, TypeError) as exc:
        raise ValueError('比较元数据无效') from exc
    if fresh != comparison:
        raise ValueError('提供的比较结果与原始独立评审不一致')
    state = decisions.get('status')
    if state not in ('draft', 'reviewed') or decisions.get('adjudication_version') != 'coding-gold-adjudication-v1':
        raise ValueError('仲裁状态或版本无效')
    if not isinstance(decisions.get('cases'), list):
        raise ValueError('仲裁用例必须是列表')
    requirements = _requirements(comparison)
    choices = {}
    for item in decisions['cases']:
        if not isinstance(item, dict) or not _text(item.get('instance_id')):
            raise ValueError('仲裁用例无效')
        key = item['instance_id']
        if key not in requirements:
            raise ValueError('无冲突且无待定归因的用例不应出现决议')
        if key in choices:
            raise ValueError('仲裁用例重复')
        if item.get('identity') != requirements[key]['identity']:
            raise ValueError('仲裁用例标识与比较结果不一致')
        if set(item.get('dimensions', {})) != set(requirements[key]['dimensions']):
            raise ValueError('维度决议必须恰好覆盖实际冲突')
        if bool(item.get('attribution_required')) != requirements[key]['attribution_required']:
            raise ValueError('归因决议要求与比较结果不一致')
        choices[key] = item
    if state == 'reviewed' and set(choices) != set(requirements):
        raise ValueError('缺少明确的仲裁决议')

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
        raise ValueError('参与者必须是互不相同的非空人工标识')
    adjudicator = decisions.get('adjudicator', {})
    when = None
    if state != 'reviewed':
        reasons.append('adjudication_pending')
    else:
        if (not isinstance(adjudicator, dict) or not _text(adjudicator.get('id'))
                or adjudicator.get('kind') not in ('human', 'agent') or not _text(decisions.get('rationale'))):
            raise ValueError('已复核仲裁必须提供仲裁者标识和理由')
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
                raise ValueError('冲突决议必须提供联合复核理由')
            for name, value in item['dimensions'].items():
                _dimension_decision(value)
                label['dimensions'][name] = deepcopy(value)
            if requirements[key]['attribution_required']:
                signature = _attribution_signature(item.get('attribution'))
                if signature['status'] not in ('reviewed', 'not_applicable'):
                    raise ValueError('待定或冲突归因必须给出最终 reviewed 或 not_applicable 决议')
                label['attribution'] = deepcopy(item['attribution'])
            elif item.get('attribution') is not None:
                raise ValueError('没有记录冲突时不能修改已达成一致的归因')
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
                              'instruction': '复核评分锚点是否需要澄清；不修改 Rubric。'})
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
            'note': '就绪状态以调用方已验证源证据和真实时间戳为前提。保留原始独立 Kappa；共识标签不用于重新计算一致性。'}

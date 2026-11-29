"""Offline, evidence-bearing candidate labels. These are not reviewed ground truth."""

import hashlib
import json
import re
from collections import Counter

RULE_VERSION = 'swe-bench-lite-label-rules-v1'
SEED = 20261129
UNKNOWN = '待确认'
TASK_PATTERNS = {
    'bug修复': r'\b(?:bug|crash(?:es)?|fail(?:s|ure|ing)?|incorrect(?:ly)?|wrong|error|broken|regression|raises|unexpected(?:ly)?|inconsistent|does not|doesn.t|cannot|can.t|not work(?:ing)?|not respect(?:ed)?|not support(?:ed)?)\b',
    '功能新增': r'\b(?:add support|please support|support for|allow|implement|feature request|introduce|add (?:an? |the )?(?:option|parameter|argument|feature|method|function))\b|^support\b',
    '重构': r'\b(?:refactor|refactoring|restructure|clean up)\b',
    '测试生成': r'\b(?:add|write|generate|create) (?:unit |regression )?tests?\b',
}
BOUNDARY_PATTERNS = {
    '空值或空输入': r'\b(?:none|null|empty|nan)\b',
    '异常或报错': r'\b(?:traceback|\w*error|exception)\b',
    '性能或超时': r'\b(?:timeout|infinite loop|hangs|performance|slow)\b',
    '兼容性': r'\b(?:compatib\w*|regression|version mismatch)\b',
    '安全': r'\b(?:security|vulnerability|sql injection|xss|path traversal|remote code execution)\b',
}
# Evidence vocabulary, not an environment inventory or a complete dependency resolver.
THIRD_PARTY = {'numpy', 'scipy', 'pandas', 'sympy', 'matplotlib', 'seaborn', 'astropy',
               'django', 'flask', 'requests', 'urllib3', 'pytest', 'sklearn', 'xarray',
               'sphinx', 'pylint', 'PIL', 'lxml', 'jinja2', 'sqlalchemy', 'dask'}
OWN_MODULE = {'scikit-learn/scikit-learn': 'sklearn', 'sphinx-doc/sphinx': 'sphinx',
              'pylint-dev/pylint': 'pylint', 'mwaskom/seaborn': 'seaborn',
              'pallets/flask': 'flask', 'psf/requests': 'requests', 'pydata/xarray': 'xarray'}


def label(value, rule, evidence, confidence='low'):
    return {'value': value, 'rule': rule, 'evidence': evidence,
            'confidence': 'unknown' if value == UNKNOWN else confidence,
            'status': 'unconfirmed' if value == UNKNOWN else 'auto_candidate'}


def tests_list(value):
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, list) or any(not isinstance(item, str) for item in parsed):
        raise ValueError('Test list must be a JSON array of strings')
    return parsed


def patch_metrics(patch):
    files, added, deleted, hunks = [], 0, 0, 0
    in_hunk = False
    for line in patch.splitlines():
        if line.startswith('diff --git '):
            files.append(line)
            in_hunk = False
        elif line.startswith('@@ '):
            hunks += 1
            in_hunk = True
        elif in_hunk and line.startswith('+'):
            added += 1
        elif in_hunk and line.startswith('-'):
            deleted += 1
    if not files or not hunks:
        raise ValueError('Expected a nonempty unified gold patch')
    return {'gold_patch_files': len(set(files)), 'gold_patch_hunks': hunks,
            'added_lines': added, 'deleted_lines': deleted, 'changed_lines': added + deleted}


def match_evidence(pattern, text, field):
    match = re.search(pattern, text, re.I | re.M)
    if not match:
        return []
    start = max(0, text.rfind('\n', 0, match.start()) + 1)
    end = text.find('\n', match.end())
    if end < 0:
        end = len(text)
    # Exact matched excerpt plus offset remains inspectable even for long lines.
    return [{'field': field, 'match': match.group(), 'offset': match.start(),
             'excerpt': text[start:end][:500]}]


def annotate(row):
    if 'evaluation_labels' in row:
        raise ValueError('Refusing to relabel an already annotated record')
    text = row['problem_statement']
    title = next((line.strip() for line in text.splitlines() if line.strip()), '')
    metrics = patch_metrics(row['patch'])
    metrics.update(fail_to_pass_count=len(tests_list(row['FAIL_TO_PASS'])),
                   pass_to_pass_count=len(tests_list(row['PASS_TO_PASS'])),
                   test_patch_files=sum(line.startswith('diff --git ') for line in row['test_patch'].splitlines()))
    hits = {name: match_evidence(pattern, title, 'problem_statement.title')
            for name, pattern in TASK_PATTERNS.items()}
    hits = {name: ev for name, ev in hits.items() if ev}
    task = label(next(iter(hits)) if len(hits) == 1 else UNKNOWN,
                 'task.title-keywords', [{'matched_candidates': hits}], 'medium')

    boundaries = [label(name, 'boundary.issue-keywords', ev)
                  for name, pattern in BOUNDARY_PATTERNS.items()
                  if (ev := match_evidence(pattern, text, 'problem_statement'))]
    reproduction = match_evidence(r'```|^\s*>>>|Traceback \(most recent call last\)', text, 'problem_statement')
    input_label = label('含复现线索' if reproduction else '描述型待确认',
                        'input.code-or-trace-marker', reproduction)
    traceback = match_evidence(r'Traceback \(most recent call last\)', text, 'problem_statement')

    own = OWN_MODULE.get(row['repo'], row['repo'].split('/')[-1])
    imports = []
    for match in re.finditer(r'^\s*(?:>>>\s*|In \[\d+\]:\s*)?(?:from|import)\s+([A-Za-z_][\w]*)', text, re.M):
        if match.group(1) in THIRD_PARTY and match.group(1) != own:
            imports.append({'field': 'problem_statement', 'module': match.group(1),
                            'match': match.group(), 'offset': match.start()})
    modules = sorted({ev['module'] for ev in imports})
    interaction = match_evidence(r'\b(?:interoperab\w*|interact\w*|incompatible|compatibility|integration|version mismatch)\b',
                                 text, 'problem_statement')
    dependency_value = UNKNOWN
    if len(modules) >= 2 and interaction:
        dependency_value = '多依赖联动'
    elif 1 <= len(modules) <= 2:
        dependency_value = '少量第三方依赖'
    dependency = label(dependency_value, 'dependency.explicit-known-imports', imports + interaction)

    parts = {'changed_lines': 0 if metrics['changed_lines'] <= 5 else 1 if metrics['changed_lines'] <= 15 else 2,
             'hunks': min(max(metrics['gold_patch_hunks'] - 1, 0), 2),
             'fail_to_pass': 0 if metrics['fail_to_pass_count'] <= 1 else 1 if metrics['fail_to_pass_count'] <= 5 else 2}
    score = sum(parts.values())
    difficulty = label('简单' if score <= 1 else '中等' if score <= 3 else '困难',
                       'difficulty.patch-proxy', [{'score': score, 'components': parts}])
    difficulty['interpretation'] = 'estimated_only_not_observed_agent_difficulty'
    boundary_names = {b['value'] for b in boundaries}
    priority = 'P2' if '安全' in boundary_names else 'P0' if task['value'] in ('bug修复', '功能新增') and reproduction else 'P1'
    priority_label = label(priority, 'priority.regression-policy', [{
        'task_type': task['value'], 'input_clarity': input_label['value'],
        'security_signal': '安全' in boundary_names}], 'medium')
    capabilities = [label(name, 'capability.issue-resolution-expectation',
                          [{'field': 'problem_statement', 'basis': 'issue-resolution task; intended capability only'}])
                    for name in ('任务理解与定位', '代码修改正确性', '测试验证')]
    if traceback:
        capabilities.append(label('调试纠错', 'capability.traceback-signal', traceback))
    if metrics['gold_patch_hunks'] >= 2:
        capabilities.append(label('修改规划', 'capability.multihunk-signal',
                                  [{'field': 'patch', 'hunks': metrics['gold_patch_hunks']}]))
    review_reasons = ['自动规则尚未逐条人工复核', '难度仅为补丁规模估计，待运行校准',
                      '能力标签是预期考察点，待轨迹验证', '依赖需核对任务涉及代码及固定版本环境']
    if task['value'] == UNKNOWN:
        review_reasons.append('任务类型无唯一标题线索，需阅读完整 issue 判定')
    if dependency_value == UNKNOWN:
        review_reasons.append('依赖证据不足，不能推断仅标准库')
    return {**row, 'evaluation_labels': {
        'rule_version': RULE_VERSION, 'review_status': 'pending', 'review_reasons': review_reasons,
        'task_type': task, 'difficulty': difficulty, 'dependency': dependency,
        'input_clarity': input_label, 'boundary_signals': boundaries,
        'capabilities': capabilities, 'priority': priority_label, 'metrics': metrics,
        'signals': {'explicit_traceback': bool(traceback), 'empty_input': '空值或空输入' in boundary_names},
    }}


def features(row):
    labels = row['evaluation_labels']
    result = {('repo', row['repo'])}
    for name in ('task_type', 'difficulty', 'priority', 'dependency', 'input_clarity'):
        result.add((name, labels[name]['value']))
    result.update(('boundary', b['value']) for b in labels['boundary_signals'])
    return result


def select_candidates(rows, count, seed, required_ids=()):
    by_id = {r['instance_id']: r for r in rows}
    required = list(required_ids)
    if (len(by_id) != len(rows) or count < 0 or count > len(rows)
            or len(required) != len(set(required)) or len(required) > count
            or not set(required) <= by_id.keys()):
        raise ValueError('Invalid size, duplicate ID, or unavailable required instance')
    selected = [by_id[i] for i in required]
    remaining = {i: r for i, r in by_id.items() if i not in required}
    seen, repos, strata = set(), Counter(), Counter()
    weights = {'repo': 16, 'task_type': 8, 'difficulty': 4, 'priority': 2,
               'dependency': 1, 'input_clarity': 1, 'boundary': 1}

    def register(row):
        seen.update(features(row))
        repos[row['repo']] += 1
        strata[(row['repo'], row['evaluation_labels']['difficulty']['value'])] += 1

    for row in selected:
        register(row)
    ranks = {i: hashlib.sha256(f'{seed}:{i}'.encode()).hexdigest() for i in remaining}
    while len(selected) < count:
        def key(instance_id):
            row = remaining[instance_id]
            gain = sum(weights[dimension] for dimension, value in features(row) - seen)
            stratum = (row['repo'], row['evaluation_labels']['difficulty']['value'])
            return (-gain, repos[row['repo']], strata[stratum], ranks[instance_id], instance_id)
        chosen = remaining.pop(min(remaining, key=key))
        selected.append(chosen)
        register(chosen)
    return selected

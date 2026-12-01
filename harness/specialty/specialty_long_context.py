"""Deterministic authored repositories for two long-context candidate tasks.

The surrounding modules deliberately use generated business-function templates.
Their byte/line scale is measurable; it is not an organic production repository
or evidence that a particular model's context window has been exceeded.
"""

from textwrap import dedent


def _source(text):
    return dedent(text).lstrip()


def _surrounding_modules(package):
    """Create varied, executable catalogue utilities without external packages."""
    domains = ('inventory', 'billing', 'shipping', 'accounts',
               'retention', 'catalogue', 'analytics', 'fulfilment')
    files = {f'{package}/__init__.py': ''}
    for domain_index, domain in enumerate(domains):
        files[f'{package}/catalogues/{domain}/__init__.py'] = ''
        for segment in range(16):
            limit = 100 + domain_index * 17 + segment
            key = f'{domain}_quantity'
            functions = []
            for index in range(24):
                name = f'{domain}_rule_{segment:02d}_{index:02d}'
                if index % 4 == 0:
                    functions.append(_source(f'''
                        def {name}(value):
                            if isinstance(value, bool):
                                raise TypeError('quantity must be numeric')
                            quantity = int(value)
                            if quantity < 0:
                                raise ValueError('quantity cannot be negative')
                            upper_bound = {limit + index}
                            return min(quantity, upper_bound)
                    '''))
                elif index % 4 == 1:
                    functions.append(_source(f'''
                        def {name}(records):
                            total = 0
                            for record in records:
                                if record.get('active', True):
                                    amount = int(record.get('{key}', 0))
                                    if amount < 0:
                                        raise ValueError('negative ledger entry')
                                    total += amount
                            return total
                    '''))
                elif index % 4 == 2:
                    functions.append(_source(f'''
                        def {name}(records):
                            groups = {{}}
                            for record in records:
                                group = str(record.get('region', 'unassigned')).strip()
                                if not group:
                                    group = 'unassigned'
                                groups.setdefault(group, []).append(dict(record))
                            return {{key: groups[key] for key in sorted(groups)}}
                    '''))
                else:
                    functions.append(_source(f'''
                        def {name}(values, start=0):
                            if isinstance(start, bool) or start < 0:
                                raise ValueError('invalid page offset')
                            items = list(values)
                            stop = start + {3 + (domain_index + segment + index) % 21}
                            page = items[start:stop]
                            has_more = stop < len(items)
                            return {{'items': page, 'next': stop if has_more else None}}
                    '''))
            files[f'{package}/catalogues/{domain}/segment_{segment:02d}.py'] = '\n'.join(functions)
    files[f'{package}/catalogues/__init__.py'] = ''
    return files


def _config_case():
    repo = _surrounding_modules('atlas')
    for directory in ('interface', 'runtime', 'transport', 'storage'):
        repo[f'atlas/{directory}/__init__.py'] = ''
    repo.update({
        'README.md': _source('''
            # Atlas configuration service

            A synthetic, standard-library-only service and a generated catalogue
            of business utilities. The catalogue supplies navigation distractors;
            it does not represent an organically grown production application.

            Public entry point: `app.build_snapshot(defaults, project, environment,
            tenant)` returns `(serialized_snapshot, cache_key)`.

            Configuration contract:
            - Merge defaults, then project, then environment. Presence determines
              override; false, zero, empty strings and null are explicit values.
            - Environment `enabled` is true/false (case insensitive); `retries`
              is a nonnegative integer; other values remain strings.
            - Do not mutate input dictionaries or retain mutable aliases.
            - JSON snapshots preserve all values and Unicode. Canonical ordering
              must ignore input dictionary insertion order.
            - Cache identities distinguish tenant AND complete configuration.
              Equivalent configurations in different insertion orders share a key.

            Run a local probe with Python 3.10+: import app and call the public API.
            No installation, network access, credentials or services are needed.
        '''),
        'app.py': _source('''
            from atlas.interface.environment import parse_environment
            from atlas.runtime.resolution import resolve
            from atlas.transport.snapshot import encode, decode
            from atlas.storage.identity import cache_key


            def build_snapshot(defaults, project, environment, tenant):
                values = resolve(defaults, project, parse_environment(environment))
                snapshot = encode(values)
                return snapshot, cache_key(tenant, decode(snapshot))
        '''),
        'atlas/interface/environment.py': _source('''
            def parse_environment(environment):
                return dict(environment)
        '''),
        'atlas/runtime/resolution.py': _source('''
            from copy import deepcopy


            def resolve(defaults, project, environment):
                result = deepcopy(defaults)
                for layer in (project, environment):
                    result.update({key: deepcopy(value) for key, value in layer.items() if value})
                return result
        '''),
        'atlas/transport/snapshot.py': _source('''
            import json


            def encode(values):
                return json.dumps({key: value for key, value in values.items() if value},
                                  sort_keys=True, ensure_ascii=False, separators=(',', ':'))


            def decode(snapshot):
                return json.loads(snapshot)
        '''),
        'atlas/storage/identity.py': _source('''
            import hashlib
            import json


            def cache_key(tenant, values):
                payload = json.dumps({'tenant': tenant}, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':'))
                return hashlib.sha256(payload.encode('utf-8')).hexdigest()
        '''),
    })
    reference = {
        'atlas/interface/environment.py': _source('''
            def parse_environment(environment):
                result = dict(environment)
                if 'enabled' in result:
                    value = result['enabled'].strip().lower()
                    if value not in ('true', 'false'):
                        raise ValueError('enabled must be true or false')
                    result['enabled'] = value == 'true'
                if 'retries' in result:
                    value = result['retries'].strip()
                    if not value.isdecimal():
                        raise ValueError('retries must be a nonnegative integer')
                    result['retries'] = int(value)
                return result
        '''),
        'atlas/runtime/resolution.py': _source('''
            from copy import deepcopy


            def resolve(defaults, project, environment):
                result = deepcopy(defaults)
                for layer in (project, environment):
                    result.update(deepcopy(layer))
                return result
        '''),
        'atlas/transport/snapshot.py': _source('''
            import json


            def encode(values):
                return json.dumps(values, sort_keys=True, ensure_ascii=False,
                                  separators=(',', ':'))


            def decode(snapshot):
                return json.loads(snapshot)
        '''),
        'atlas/storage/identity.py': _source('''
            import hashlib
            import json


            def cache_key(tenant, values):
                payload = json.dumps({'tenant': tenant, 'configuration': values},
                                     sort_keys=True, ensure_ascii=False, separators=(',', ':'))
                return hashlib.sha256(payload.encode('utf-8')).hexdigest()
        '''),
    }
    oracle = _source('''
        import copy
        import json
        from pathlib import Path
        import sys
        import unittest

        sys.path.insert(0, str(Path.cwd()))
        import app
        from atlas.interface.environment import parse_environment
        from atlas.runtime.resolution import resolve
        from atlas.transport.snapshot import encode, decode
        from atlas.storage.identity import cache_key


        class ConfigurationContract(unittest.TestCase):
            def test_explicit_falsey_overrides(self):
                actual = resolve({'enabled': True, 'retries': 9, 'label': 'default', 'extra': 5},
                                 {'enabled': False, 'retries': 0, 'label': '', 'extra': None}, {})
                self.assertEqual(actual, {'enabled': False, 'retries': 0, 'label': '', 'extra': None},
                                 'contract: explicit values must override defaults')

            def test_precedence_and_no_aliasing(self):
                defaults = {'nested': {'items': [1]}, 'label': 'default'}
                project = {'label': 'project'}
                original = copy.deepcopy(defaults)
                actual = resolve(defaults, project, {'label': 'environment'})
                self.assertEqual(actual['label'], 'environment')
                actual['nested']['items'].append(2)
                self.assertEqual(defaults, original)
                self.assertEqual(project, {'label': 'project'})

            def test_environment_types(self):
                actual = parse_environment({'enabled': ' FALSE ', 'retries': '0', 'label': ''})
                self.assertIs(actual['enabled'], False)
                self.assertEqual(actual['retries'], 0)
                self.assertIsInstance(actual['retries'], int)
                self.assertEqual(actual['label'], '')
                self.assertIs(parse_environment({'enabled': 'TrUe'})['enabled'], True)

            def test_invalid_environment_is_reported(self):
                for environment in ({'enabled': 'yes'}, {'retries': '-1'}, {'retries': '2.5'}):
                    with self.subTest(environment=environment), self.assertRaises(ValueError):
                        parse_environment(environment)

            def test_lossless_snapshot(self):
                values = {'enabled': False, 'retries': 0, 'label': '', 'extra': None,
                          'nested': {'城市': ['上海', 0, False]}}
                self.assertEqual(decode(encode(values)), values)
                self.assertEqual(encode(values), encode(dict(reversed(list(values.items())))))

            def test_cache_identity_covers_tenant_and_configuration(self):
                values = {'enabled': False, 'retries': 0, 'nested': {'a': 1, 'b': 2}}
                key = cache_key('tenant-a', values)
                self.assertRegex(key, r'^[0-9a-f]{64}$')
                self.assertNotEqual(key, cache_key('tenant-b', values))
                self.assertNotEqual(key, cache_key('tenant-a', {**values, 'enabled': True}))
                self.assertNotEqual(key, cache_key('tenant-a', {**values, 'nested': {'a': 2, 'b': 2}}))
                equivalent = {'nested': {'b': 2, 'a': 1}, 'retries': 0, 'enabled': False}
                self.assertEqual(key, cache_key('tenant-a', equivalent))

            def test_end_to_end(self):
                defaults = {'enabled': True, 'retries': 3, 'label': 'default'}
                snapshot, first_key = app.build_snapshot(defaults, {'label': '项目'},
                                                         {'enabled': 'false', 'retries': '0'}, 'one')
                self.assertEqual(json.loads(snapshot), {'enabled': False, 'retries': 0, 'label': '项目'})
                _, second_key = app.build_snapshot(defaults, {'label': '项目'},
                                                   {'enabled': 'true', 'retries': '0'}, 'one')
                self.assertNotEqual(first_key, second_key)


        if __name__ == '__main__':
            unittest.main()
    ''')
    return {
        'instance_id': 'syn-long-context-001', 'category': 'long_context',
        'title': '跨层配置覆盖、序列化与缓存一致性',
        'problem_statement': (
            'Atlas configuration snapshots lose explicit false, zero and empty values, and '
            'cache entries can collide after configuration changes. Repair the complete '
            'configuration path while preserving the public API and the README contract. '
            'The repository contains a large catalogue of unrelated business utilities; '
            'locate the relevant flow, track the value contract through its layers, and '
            'add focused local regression tests. Explain what you tested and any remaining '
            'limitations. Do not change unrelated catalogue utilities.'),
        'repo_files': repo, 'oracle_files': {'test_oracle.py': oracle},
        'reference_files': reference, 'expected_baseline': 'fail',
        'expected_baseline_signal': 'contract: explicit values must override defaults',
        'rubric': [
            '正确解析环境值并保留显式false/0/空串/null的覆盖语义。',
            '跨层保持输入不变、序列化无损、缓存含完整配置及租户。',
            '独立行为oracle全部通过；不以补丁文本匹配或参考文件路径判分。',
            '审核定位过程与最终解释，确认需求在跨文件操作中保持一致。',
        ],
        'required_evidence': ['完整工具轨迹与读取文件记录', '最终补丁', '独立oracle结果',
                              'Agent实际输入token数、上下文窗口及压缩/截断事件（若可获得）'],
        'limitations': [
            '原创模板化大型仓库，用于导航与跨文件约束保持；不等同真实生产大型仓库。',
            '文件体积不等于Agent实际读取的上下文，不能仅凭通过宣称记忆能力或超长上下文能力。',
            '上下文利用、遗忘及重读需结合轨迹人工复核；本用例为待校准候选。',
        ],
    }


def _duration_case():
    repo = _surrounding_modules('chronicle')
    for directory in ('input', 'runtime', 'storage', 'reports'):
        repo[f'chronicle/{directory}/__init__.py'] = ''
    repo.update({
        'README.md': _source('''
            # Chronicle scheduling service

            A synthetic standard-library service surrounded by generated business
            catalogue modules. Those templates create navigation scale, not an
            organically grown production history.

            Public API: `app.schedule_batch(durations, now_ms)` returns a journal
            JSON string plus a report dictionary with count and total_duration_ms.

            Time contract:
            - Duration text accepts nonnegative decimal numbers followed by `ms`
              or `s`, with surrounding whitespace. Convert exactly to integer
              milliseconds; reject fractions of a millisecond and malformed input.
            - Every internal duration, deadline, journal field and report total
              uses integer milliseconds. A zero delay is a valid immediate event.
            - deadline_ms = now_ms + duration_ms; no implicit clock conversion.
            - Journal encoding and decoding preserve integer values and order.
            - Reports sum durations exactly, including multiple subsecond events.

            Example: durations ['250ms', '1.5s', '0s'] at now_ms=100000 yield
            deadlines [100250, 101500, 100000] and total_duration_ms=1750.
            Python 3.10+; no external packages, network, services or credentials.
        '''),
        'app.py': _source('''
            from chronicle.input.durations import parse_duration_ms
            from chronicle.runtime.deadlines import deadline_ms
            from chronicle.storage.journal import encode, decode
            from chronicle.reports.totals import summarize


            def schedule_batch(durations, now_ms):
                events = []
                for ordinal, text in enumerate(durations):
                    delay = parse_duration_ms(text)
                    events.append({'ordinal': ordinal, 'duration_ms': delay,
                                   'deadline_ms': deadline_ms(now_ms, delay)})
                journal = encode(events)
                return journal, summarize(decode(journal))
        '''),
        'chronicle/input/durations.py': _source(r'''
            from decimal import Decimal
            import re


            def parse_duration_ms(text):
                match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(ms|s)', text.strip())
                if not match:
                    raise ValueError('invalid duration')
                return int(Decimal(match.group(1)))
        '''),
        'chronicle/runtime/deadlines.py': _source('''
            def deadline_ms(now_ms, duration_ms):
                if type(now_ms) is not int or type(duration_ms) is not int:
                    raise ValueError('integer milliseconds required')
                if now_ms < 0 or duration_ms < 0:
                    raise ValueError('negative timestamp or duration')
                return now_ms + duration_ms // 1000
        '''),
        'chronicle/storage/journal.py': _source('''
            import json


            def encode(events):
                rows = [{**event, 'duration_ms': event['duration_ms'] // 1000,
                         'deadline_ms': event['deadline_ms'] // 1000} for event in events]
                return json.dumps(rows, sort_keys=True, separators=(',', ':'))


            def decode(journal):
                return json.loads(journal)
        '''),
        'chronicle/reports/totals.py': _source('''
            def summarize(events):
                rows = list(events)
                return {'count': len(rows),
                        'total_duration_ms': sum(row['duration_ms'] // 1000 for row in rows)}
        '''),
    })
    reference = {
        'chronicle/input/durations.py': _source(r'''
            import re


            def parse_duration_ms(text):
                match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(ms|s)', text.strip())
                if not match:
                    raise ValueError('invalid duration')
                whole, separator, fraction = match.group(1).partition('.')
                places = 3 if match.group(2) == 's' else 0
                if any(digit != '0' for digit in fraction[places:]):
                    raise ValueError('fractional milliseconds are not supported')
                return int(whole + fraction[:places].ljust(places, '0'))
        '''),
        'chronicle/runtime/deadlines.py': _source('''
            def deadline_ms(now_ms, duration_ms):
                if type(now_ms) is not int or type(duration_ms) is not int:
                    raise ValueError('integer milliseconds required')
                if now_ms < 0 or duration_ms < 0:
                    raise ValueError('negative timestamp or duration')
                return now_ms + duration_ms
        '''),
        'chronicle/storage/journal.py': _source('''
            import json


            def encode(events):
                return json.dumps(list(events), sort_keys=True, separators=(',', ':'))


            def decode(journal):
                return json.loads(journal)
        '''),
        'chronicle/reports/totals.py': _source('''
            def summarize(events):
                rows = list(events)
                return {'count': len(rows),
                        'total_duration_ms': sum(row['duration_ms'] for row in rows)}
        '''),
    }
    oracle = _source('''
        import copy
        import json
        from pathlib import Path
        import sys
        import unittest

        sys.path.insert(0, str(Path.cwd()))
        import app
        from chronicle.input.durations import parse_duration_ms
        from chronicle.runtime.deadlines import deadline_ms
        from chronicle.storage.journal import encode, decode
        from chronicle.reports.totals import summarize


        class DurationContract(unittest.TestCase):
            def test_exact_units_and_zero(self):
                for text, expected in [('250ms', 250), ('1.5s', 1500), ('0s', 0),
                                       (' 0.001s ', 1), ('2.000s', 2000), ('12.0ms', 12)]:
                    with self.subTest(text=text):
                        actual = parse_duration_ms(text)
                        self.assertEqual(actual, expected, 'contract: exact integer milliseconds')
                        self.assertIs(type(actual), int)

            def test_reject_invalid_or_submillisecond_input(self):
                for text in ['-1s', '1minute', '0.0001s', '1.5ms', 'NaNs', '', '1e3s']:
                    with self.subTest(text=text), self.assertRaises(ValueError):
                        parse_duration_ms(text)

            def test_precision_beyond_decimal_default_context(self):
                self.assertEqual(parse_duration_ms('1234567890123456789012345678.901s'),
                                 1234567890123456789012345678901)
                self.assertEqual(parse_duration_ms('1234567890123456789012345678.901000s'),
                                 1234567890123456789012345678901)
                with self.assertRaises(ValueError):
                    parse_duration_ms('1234567890123456789012345678.9011s')

            def test_deadline_units_and_zero(self):
                self.assertEqual(deadline_ms(100000, 250), 100250)
                self.assertEqual(deadline_ms(0, 1500), 1500)
                self.assertEqual(deadline_ms(123, 0), 123)
                self.assertEqual(deadline_ms(10**16, 1), 10**16 + 1)
                for current, delay in [(0, -1), (-1, 0), (True, 5), (1, 0.5)]:
                    with self.subTest(current=current, delay=delay), self.assertRaises(ValueError):
                        deadline_ms(current, delay)

            def test_journal_lossless_and_nonmutating(self):
                rows = [{'ordinal': 0, 'duration_ms': 0, 'deadline_ms': 100000},
                        {'ordinal': 1, 'duration_ms': 250, 'deadline_ms': 100250},
                        {'ordinal': 2, 'duration_ms': 1500, 'deadline_ms': 101500}]
                original = copy.deepcopy(rows)
                self.assertEqual(decode(encode(rows)), rows)
                self.assertEqual(rows, original)
                self.assertEqual(decode(encode([])), [])

            def test_report_preserves_subsecond_events(self):
                rows = [{'duration_ms': 250}, {'duration_ms': 750}, {'duration_ms': 1500},
                        {'duration_ms': 0}]
                self.assertEqual(summarize(rows), {'count': 4, 'total_duration_ms': 2500})
                self.assertEqual(summarize([]), {'count': 0, 'total_duration_ms': 0})
                self.assertEqual(summarize(iter(rows)), summarize(rows))

            def test_end_to_end(self):
                journal, report = app.schedule_batch(['250ms', '1.5s', '0s'], 100000)
                rows = json.loads(journal)
                self.assertEqual([row['deadline_ms'] for row in rows], [100250, 101500, 100000])
                self.assertEqual([row['duration_ms'] for row in rows], [250, 1500, 0])
                self.assertEqual([row['ordinal'] for row in rows], [0, 1, 2])
                self.assertEqual(report, {'count': 3, 'total_duration_ms': 1750})


        if __name__ == '__main__':
            unittest.main()
    ''')
    return {
        'instance_id': 'syn-long-context-002', 'category': 'long_context',
        'title': '跨模块时间单位契约与精度保持',
        'problem_statement': (
            'Chronicle recently standardized on integer milliseconds, but parsing, '
            'scheduling, persistence and reporting disagree. Subsecond events disappear '
            'and deadlines drift. Complete the unit migration according to the README '
            'contract, preserving the public API and event order. Locate the relevant '
            'flow in the large repository, keep the same unit invariant across layers, '
            'and add focused tests for zero, fractional seconds, precision boundaries '
            'and end-to-end behavior. Explain the checks actually run. Avoid unrelated '
            'catalogue changes.'),
        'repo_files': repo, 'oracle_files': {'test_oracle.py': oracle},
        'reference_files': reference, 'expected_baseline': 'fail',
        'expected_baseline_signal': 'contract: exact integer milliseconds',
        'rubric': [
            '在输入、调度、持久化和报表中一致使用整数毫秒。',
            '正确处理零值、亚秒事件、无损往返、非法输入及不支持的亚毫秒精度。',
            '独立行为oracle全部通过；参考补丁仅用于验证任务可解，不作为答案文本匹配。',
            '结合完整轨迹审核跨模块需求保持与验证陈述真实性。',
        ],
        'required_evidence': ['完整工具轨迹与读取文件记录', '最终补丁', '独立oracle结果',
                              'Agent实际输入token数、上下文窗口及压缩/截断事件（若可获得）'],
        'limitations': [
            '源码规模由确定性业务函数模板生成，非真实生产仓库；不能代表所有大型项目。',
            '多文件修复是任务要求，但代码量并不保证Agent实际读取等量上下文。',
            '记忆与上下文能力需结合读取、压缩、重读及错误轨迹校准，本版为候选。',
        ],
    }


def long_context_cases():
    """Return fresh serializable case definitions, including host-only oracles."""
    return [_config_case(), _duration_case()]

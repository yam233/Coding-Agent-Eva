"""两个长上下文候选任务的确定性原创仓库。

周边模块有意使用生成的业务函数模板。可测量其字节和行数规模，
但这不是自然演化的生产仓库，也不能据此证明超出了某个模型的上下文窗口。
"""

from textwrap import dedent


def _source(text):
    return dedent(text).lstrip()


def _surrounding_modules(package):
    '创建多样且可执行的目录工具，不使用外部依赖。'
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
        'README.md': _source("""
            # Atlas 配置服务

            这是一个仅使用标准库的合成服务，附带生成的业务工具目录。
            该目录提供导航干扰项，不代表自然演化的生产应用。

            公开入口：`app.build_snapshot(defaults, project, environment,
            tenant)` 返回 `(serialized_snapshot, cache_key)`。

            配置契约：
            - 先合并 defaults，再合并 project，最后合并 environment。
              是否存在键决定覆盖；false、零、空字符串和 null 都是显式值。
            - 环境字段 `enabled` 为不区分大小写的 true/false；
              `retries` 为非负整数，其他值保留字符串形式。
            - 不得修改输入字典或保留可变对象的别名。
            - JSON 快照保留所有值及 Unicode。规范排序不受输入字典插入顺序影响。
            - 缓存标识必须同时区分租户与完整配置。
              插入顺序不同但内容等价的配置共用同一键。

            使用 Python 3.10+ 进行本地探测：导入 app 并调用公开 API。
            无需安装、网络访问、凭据或服务。
        """),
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
            'Atlas 配置快照会丢失显式的 false、零值和空值，配置变更后缓存条目也可能冲突。请修复完整的配置处理链路，同时保持公开 API 和 README 契约不变。仓库包含大量无关的业务工具目录；请定位相关流程，逐层跟踪值的契约，并添加有针对性的本地回归测试。说明实际测试内容和剩余限制。不要修改无关的目录工具。面向人的解释和总结使用简体中文。'),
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
        'README.md': _source("""
            # Chronicle 调度服务

            这是一个基于标准库的合成服务，周围包含生成的业务目录模块。
            这些模板用于形成导航规模，并非自然演化的生产历史。

            公开 API：`app.schedule_batch(durations, now_ms)` 返回日志 JSON 字符串，
            以及包含 count 和 total_duration_ms 的报告字典。

            时间契约：
            - 时长文本接受后接 `ms` 或 `s` 的非负十进制数，允许前后空白。
              必须精确转换为整数毫秒；拒绝不足一毫秒的小数部分和格式错误输入。
            - 所有内部时长、截止时间、日志字段和报告总量都采用整数毫秒。
              零延迟是有效的立即事件。
            - deadline_ms = now_ms + duration_ms；不隐式转换时钟单位。
            - 日志编解码保留整数值和顺序。
            - 报告精确汇总时长，包括多个亚秒事件。

            示例：now_ms=100000 时，durations ['250ms', '1.5s', '0s']
            得到 deadlines [100250, 101500, 100000] 和 total_duration_ms=1750。
            使用 Python 3.10+；无需外部包、网络、服务或凭据。
        """),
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
            'Chronicle 最近统一采用整数毫秒，但解析、调度、持久化和报告的实现并不一致，导致亚秒事件丢失和截止时间偏移。请按 README 契约完成单位迁移，保留公开 API 和事件顺序。在大型仓库中定位相关流程，确保各层保持同一单位约束，并针对零值、小数秒、精度边界和端到端行为添加测试。说明实际运行的检查。不要修改无关目录。面向人的解释和总结使用简体中文。'),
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
    '返回新的可序列化用例定义，包括仅供宿主端使用的 oracle。'
    return [_config_case(), _duration_case()]

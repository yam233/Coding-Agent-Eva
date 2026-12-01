import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

from harness import batch_run
from harness.common.paths import ROOT

HOOKS = ROOT / 'docker/swebench-agent/hooks'


def setUpModule():
    # Recipe hashing covers all context files. Never emit test bytecode into it.
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(HOOKS))
    unittest.addModuleCleanup(sys.path.remove, str(HOOKS))
    unittest.addModuleCleanup(setattr, sys, 'dont_write_bytecode', previous)


class TerminalPolicyTests(unittest.TestCase):
    def test_default_policy_requires_source_capture_and_isolation(self):
        policy, _ = batch_run.load_execution_policy(ROOT / 'config/execution-budget-v1.json')
        cfg = batch_run.apply_execution_policy({}, policy)
        self.assertIn('terminal_policy', cfg)
        self.assertEqual(cfg['terminal_policy']['network'], 'internal-fixed-relay-v1')
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / 'policy.json'
            for key in ('network', 'source_max_panes', 'source_bytes_per_pane', 'view_max_utf8_bytes'):
                changed = json.loads(json.dumps(policy))
                del changed['terminal_policy'][key]
                config.write_text(json.dumps(changed))
                with self.assertRaises(ValueError):
                    batch_run.load_execution_policy(config)

    def test_source_capture_and_overflow_have_distinct_hashes(self):
        import pty_capture

        source = b'HEAD' + b'x' * 20000 + b'MIDDLE-MARK' + b'z' * 20000 + b'TAIL'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for limit in (50000, 100):
                pane = root / str(limit)
                pane.mkdir()
                pty_capture.collect(io.BytesIO(source), pane, limit)
                receipt = json.loads((pane / 'state.json').read_text())
                self.assertEqual((pane / 'stream.pty').read_bytes(), source[:limit])
                self.assertEqual(receipt['observed_sha256'], hashlib.sha256(source).hexdigest())
                self.assertEqual(receipt['omitted_bytes'], max(0, len(source) - limit))
                self.assertTrue(receipt['drained'])
                self.assertEqual(receipt['stored_bytes'], min(len(source), limit))

    def test_interrupted_source_does_not_claim_eof(self):
        import pty_capture

        class Interrupted(io.BytesIO):
            def read(self, size):
                if self.tell():
                    raise OSError('interrupted')
                return super().read(10)

        with tempfile.TemporaryDirectory() as temp:
            pane = Path(temp)
            with self.assertRaises(OSError):
                pty_capture.collect(Interrupted(b'some partial data'), pane, 50)
            state = json.loads((pane / 'state.json').read_text())
            self.assertFalse(state['drained'])
            self.assertEqual(state['observed_bytes'], 10)

    def test_unicode_projection_uses_exact_utf8_ranges(self):
        import terminal_view

        source = 'HEAD' + '熊' * 6600 + 'MIDDLE-MARK' + '🍀' * 5000 + 'TAIL'
        view, gap = terminal_view.project(source, 4096)
        raw = source.encode()
        start, end = gap['omitted_utf8_range']
        self.assertTrue(view.startswith(raw[:start].decode()))
        self.assertTrue(view.endswith(raw[end:].decode()))
        self.assertIn(f'[{start},{end})', view)
        self.assertNotIn('MIDDLE-MARK', view)
        self.assertLessEqual(len(view.encode()), 4096)
        self.assertEqual(gap['input_sha256'], hashlib.sha256(raw).hexdigest())

    def test_pinned_sdk_projects_complete_rendered_message_preserving_native_events(self):
        try:
            from openhands.sdk.event import ObservationEvent
            from openhands.sdk.llm import TextContent
            from openhands.tools.terminal.definition import TerminalObservation
        except ImportError:
            self.skipTest('pinned OpenHands SDK required')
        import terminal_view

        event = ObservationEvent(
            tool_name='terminal',
            tool_call_id='call-12',
            action_id='act-12',
            observation=TerminalObservation.from_text(
                text='HEAD' + 'x' * 35000, command='echo', is_error=True
            ),
            extended_content=[TextContent(text='extra' + '🍀' * 10000 + 'TAIL')],
        )
        native = event.model_dump(mode='json')
        wrapped = terminal_view.wrap_message(ObservationEvent.to_llm_message, 4096)
        view = wrapped(event)
        self.assertEqual(view.tool_call_id, 'call-12')
        self.assertEqual(view.name, 'terminal')
        self.assertLessEqual(len(view.content[0].text.encode()), 4096)
        self.assertIn('HEAD', view.content[0].text)
        self.assertTrue(view.content[0].text.endswith('TAIL'))
        self.assertEqual(event.model_dump(mode='json'), native)
        self.assertEqual(wrapped(event), view)
        other = event.model_copy(update={'tool_name': 'file_editor'})
        self.assertEqual(wrapped(other), other.to_llm_message())


class TerminalBoundaryTests(unittest.TestCase):
    def test_missing_or_oversized_wire_terminal_result_is_rejected(self):
        from harness.runtime.terminal_policy import wire_views

        history = [
            {'role': 'assistant', 'tool_calls': [{'id': 'abc', 'function': {'name': 'terminal'}}]},
            {'role': 'tool', 'tool_call_id': 'abc', 'content': 'X' * 4096},
        ]
        self.assertEqual(wire_views(history, 4096), [('abc', 'X' * 4096)])
        history[-1]['content'] += 'Y'
        with self.assertRaises(ValueError):
            wire_views(history, 4096)
        history[-1]['tool_call_id'] = 'missing'
        with self.assertRaises(ValueError):
            wire_views(history, 4096)

    def test_export_with_gap_or_interruption_cannot_claim_complete(self):
        from harness.runtime.terminal_evidence import export_pane

        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            raw = b'private-secret log'
            status = {
                'drained': True,
                'fenced': True,
                'observed_sha256': hashlib.sha256(raw).hexdigest(),
                'observed_bytes': len(raw),
                'stored_bytes': len(raw),
                'omitted_bytes': 0,
            }
            result = export_pane(out, 'pane-0001', raw, status, ['private-secret'], True)
            self.assertTrue(result['source_complete'])
            self.assertTrue(result['redacted'])
            self.assertNotIn(b'private-secret', (out / result['path']).read_bytes())
            status.update(observed_bytes=21, omitted_bytes=3)
            overflow = export_pane(out, 'pane-0002', raw, status, [], True)
            self.assertFalse(overflow['source_complete'])
            status.update(fenced=False, drained=False, stored_bytes=0, observed_bytes=0, omitted_bytes=0)
            interrupted = export_pane(out, 'pane-0003', raw, status, [], False)
            self.assertFalse(interrupted['source_complete'])
            self.assertIsNone(interrupted['omitted_bytes'])

    def test_network_requires_a_single_internal_interface_without_default_route(self):
        from harness.runtime.terminal_network import verify_network

        network = {
            'Id': 'a' * 64,
            'Internal': True,
            'Options': {'com.docker.network.bridge.gateway_mode_ipv4': 'isolated'},
            'EnableIPv6': False,
        }
        endpoint = {'only': {'NetworkID': 'a' * 64}}
        verify_network(network, endpoint)
        with self.assertRaises(ValueError):
            verify_network(dict(network, Internal=False), endpoint)
        with self.assertRaises(ValueError):
            verify_network(network, dict(endpoint, bridge={'NetworkID': 'b' * 64}))

    def test_real_conversation_cache_key_enters_estimate_as_wire_bytes(self):
        from harness.runtime.usage import estimate_request

        body = {
            'model': 'deepseek-v4.1-flash',
            'max_completion_tokens': 4096,
            'messages': [{'role': 'user', 'content': 'test'}],
        }
        raw = json.dumps(body).encode()
        base = estimate_request(raw, 4096)[0]
        body['prompt_cache_key'] = '1e6814b3-4df6-4614-8e92-fdb25790640c'
        with_key = json.dumps(body).encode()
        self.assertEqual(estimate_request(with_key, 4096), (base + len(with_key) - len(raw), 4096))
        for invalid in ('x' * 257, [], None):
            body['prompt_cache_key'] = invalid
            with self.assertRaises(ValueError):
                estimate_request(json.dumps(body).encode(), 4096)

    def test_terminal_relay_cannot_run_without_resource_budget(self):
        from harness.runtime.model_relay import ModelRelay
        from harness.runtime.terminal_policy import POLICY
        with self.assertRaises(ValueError):
            ModelRelay('http://127.0.0.1:9/v1', 'fixture', 'fixture', Path('.'), terminal_policy=POLICY)

    def test_masks_union_of_complete_overlapping_and_boundary_secret_spans(self):
        from harness.runtime.terminal_evidence import export_pane

        cases = [
            (b"issued synthetic-abcs", ["synthetic-abcs"], b"issued **************"),
            (b"issued synthetic-ab", ["synthetic-abcs"], b"issued ************"),
            (b"issued ababab", ["abab"], b"issued ******"),
            (b"issued abcdex", ["abcd", "dexyz"], b"issued ******"),
        ]
        for raw, secrets, expected in cases:
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as temp:
                out = Path(temp)
                observed = raw + b"further bytes"
                status = {"drained":True,"fenced":True,"observed_bytes":len(observed),
                          "stored_bytes":len(raw),"omitted_bytes":len(observed)-len(raw),
                          "observed_sha256":hashlib.sha256(observed).hexdigest()}
                pane = export_pane(out, "pane-0001", raw, status, secrets, True)
                self.assertEqual((out / pane["path"]).read_bytes(), expected)
                self.assertEqual(pane["stored_sha256_before_redaction"],hashlib.sha256(raw).hexdigest())

    def test_uncertain_end_of_stream_masks_trailing_secret_prefix(self):
        from harness.runtime.terminal_evidence import export_pane

        raw = b"issued partial-to"
        receipt = {"drained": True, "fenced": False, "observed_sha256": hashlib.sha256(raw).hexdigest(),
                   "stored_bytes": len(raw), "observed_bytes": len(raw), "omitted_bytes": 0}
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            pane = export_pane(out, "pane-0001", raw, receipt, ["partial-token"], True)
            self.assertFalse(pane["source_complete"])
            self.assertEqual((out / pane["path"]).read_bytes(), b"issued **********")

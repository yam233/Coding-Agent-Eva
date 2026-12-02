"""Opt-in Docker integration probe. Uses an existing exact image ID and a loopback fixture."""
import argparse
from contextlib import ExitStack
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from unittest.mock import patch
from uuid import uuid4

from openhands.sdk import Agent, LLM, Tool
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.terminal import TerminalTool

from harness.common.paths import ROOT
from harness.runtime.model_relay import ModelRelay
from harness.runtime import terminal_network
from harness.runtime.run_gold_task import create_conversation, finish_conversation, stop_deadline_execution
from harness.runtime.terminal_evidence import HOOKS, archive_source, check_ready
from harness.runtime.terminal_policy import POLICY, wire_views


def probe(image, output):
    if not re.fullmatch('sha256:[0-9a-f]{64}', image):
        raise ValueError('Provide the full ID of an existing local image')
    commands = {
        0: "python -c \"print('HEAD-'+str(71*13)+('x'*20000)+'MIDDLE-'+str(391*89)+('z'*20000)+'-TAIL-'+str(79*17))\"",
        2: "python -c \"print('OVERFLOW-'+('w'*540000)+'-END')\"",
        4: 'touch /tmp/eval-interrupt-started && sleep 90',
    }
    requests = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            index = len(requests)
            requests.append(body)
            if index in commands:
                response = {
                    'role': 'assistant',
                    'content': None,
                    'tool_calls': [
                        {
                            'id': f'call-{index}',
                            'type': 'function',
                            'function': {
                                'name': 'terminal',
                                'arguments': json.dumps({'command': commands[index]}),
                            },
                        }
                    ],
                }
            else:
                response = {'role': 'assistant', 'content': 'Finished fixture.'}
            wire = json.dumps(
                {
                    'id': 'fixture',
                    'object': 'chat.completion',
                    'created': 1,
                    'model': 'deepseek-v4.1-flash',
                    'choices': [
                        {
                            'index': 0,
                            'finish_reason': 'tool_calls' if index in commands else 'stop',
                            'message': response,
                        }
                    ],
                    'usage': {'prompt_tokens': 100, 'completion_tokens': 5, 'total_tokens': 105},
                }
            ).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)

    real_docker = terminal_network.docker

    def docker_with_test_hooks(*args, **kwargs):
        # Existing complete image predates these hooks. Overlay exactly the
        # recipe's hook sources read-only, preserving the actual frozen server.
        if args[0] in ('create', 'run'):
            pos = args.index('--entrypoint')
            args = (
                *args[:pos],
                '--mount',
                f'type=bind,src={HOOKS},dst=/opt/eval-hooks,readonly',
                *args[pos:],
            )
        return real_docker(*args, **kwargs)

    model = 'openai/deepseek-v4.1-flash'
    budget = json.loads((ROOT / 'config/execution-budget-v1.json').read_text())['resource_budget']
    report = {'base_commit': '0' * 40, 'config': {'terminal_policy': POLICY}}
    os.environ['OH_SESSION_API_KEYS_0'] = secrets.token_hex(24)
    with ExitStack() as stack:
        fixture = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
        stack.callback(fixture.server_close)
        stack.callback(fixture.shutdown)
        threading.Thread(target=fixture.serve_forever, daemon=True).start()
        relay = stack.enter_context(
            ModelRelay(
                f'http://127.0.0.1:{fixture.server_port}/v1',
                'placeholder',
                model,
                output,
                resource_budget=budget,
                terminal_policy=POLICY,
            )
        )
        stack.enter_context(patch.object(terminal_network, 'docker', side_effect=docker_with_test_hooks))
        workspace = stack.enter_context(
            terminal_network.isolated_workspace(image, relay.base_url, POLICY, report)
        )
        container = report['container_id']
        check_ready(container, POLICY)
        binary = json.loads((ROOT / 'config/swebench-agent-binary.json').read_text())['binary_sha256']
        assert (
            real_docker('exec', container, 'sha256sum', '/usr/local/bin/openhands-agent-server').split()[0]
            == binary
        )
        assert workspace.get_server_info()['version'] == '1.64.1'
        local_test = workspace.execute_command(
            "cd /tmp && echo 'assert 1 + 1 == 2' > eval-probe-test.py && python eval-probe-test.py"
            " && python -c \"import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); s.close()\"",
            timeout=10,
        )
        assert local_test.exit_code == 0
        for number in range(3):
            events = []
            llm = LLM(
                model=model,
                base_url=report['terminal_network']['agent_base_url'],
                api_key=relay.token,
                max_output_tokens=4096,
                num_retries=0,
                temperature=0,
                timeout=120,
            )
            session = uuid4()
            conversation = create_conversation(
                Agent(llm=llm, tools=[Tool(name=TerminalTool.name), Tool(name=FileEditorTool.name)]),
                workspace,
                session,
                {'model_transport': 'host-relay-v1', 'max_iterations': 5},
                lambda e: events.append(e.model_dump(mode='json')),
                report,
            )
            folder = output / f'case-{number}'
            folder.mkdir()
            conversation.send_message('Execute the local fixture.')
            if number == 2:
                conversation.run(blocking=False)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if real_docker(
                        'exec', container, 'sh', '-c', 'test ! -e /tmp/eval-interrupt-started || echo ready'
                    ):
                        break
                    time.sleep(0.1)
                else:
                    raise AssertionError('Interrupted command did not start')
                stop_deadline_execution(relay, workspace, conversation, container, folder, [], report)
                finish_conversation(conversation, container, events, folder, [], report)
                lost = json.loads((folder / 'terminal-source.json').read_text())
                assert report['deadline_stop']['container_removed'] and not lost['complete']
                assert not lost['panes'] and 'deadline' in lost['omissions'][0]
                break
            try:
                conversation.run(timeout=60)
                assert conversation.state.execution_status.value == 'finished'
                manifest = archive_source(
                    container, folder, [relay.token, os.environ['OH_SESSION_API_KEYS_0']], True
                )
                (folder / 'terminal-source.json').write_text(json.dumps(manifest, indent=2))
                call = 'call-' + str(number * 2)
                native = next(
                    e for e in events if e['kind'] == 'ObservationEvent' and e.get('tool_call_id') == call
                )
                link = next(a for a in manifest['actions'] if a['tool_call_id'] == call)
                assert link['action_id'] == native['action_id']
                pane = next(p for p in manifest['panes'] if p['pane'] == link['pane'])
                raw = (folder / pane['path']).read_bytes()
                assert hashlib.sha256(raw).hexdigest() == pane['sha256']
                assert requests[-1]['prompt_cache_key'] == str(session)
                content = dict(wire_views(requests[-1]['messages'], 4096))[call]
                # The upstream has exactly one SDK text block for the projected result.
                if isinstance(content, list):
                    assert len(content) == 1
                    view = content[0]['text']
                else:
                    view = content
                assert '[terminal view: omitted SDK-rendered UTF-8 bytes [' in view
                if number == 0:
                    assert pane['source_complete'] and pane['observed_bytes'] > 40000
                    assert b'MIDDLE-34799' in raw and 'MIDDLE-34799' not in view
                    assert 'HEAD-923' in view and '-TAIL-1343' in view
                else:
                    assert not pane['source_complete'] and pane['omitted_bytes'] > 0
                    assert len(raw) == POLICY['source_bytes_per_pane']
                print(
                    json.dumps(
                        {
                            'call': call,
                            'observed': pane['observed_bytes'],
                            'stored': len(raw),
                            'omitted': pane['omitted_bytes'],
                            'wire_utf8_bytes': len(view.encode()),
                        }
                    )
                )
            finally:
                conversation.close()
    assert len(requests) == 5
    assert len(report['terminal_network']['cleanup']) == 3
    assert set(report['terminal_network']['cleanup'].values()) == {'passed'}
    (output / 'probe.json').write_text(json.dumps(report, indent=2))
    print('Verified source, wire view, deadline interruption, network and owned cleanup.', output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image-id', required=True)
    args = parser.parse_args()
    probe(args.image_id, Path(tempfile.mkdtemp(prefix='eval-terminal-probe-')))

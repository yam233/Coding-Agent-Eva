"""Loaded once by the pinned frozen server before its API becomes healthy."""
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import threading
import time
import uuid

from openhands.sdk.agent.agent import Agent
from openhands.sdk.event import AgentErrorEvent, ObservationEvent, UserRejectObservation
from openhands.tools.terminal.definition import TerminalAction
from openhands.tools.terminal.impl import TerminalExecutor
from openhands.tools.terminal.terminal.terminal_session import TerminalSession
from openhands.tools.terminal.terminal.tmux_terminal import TmuxTerminal

import pty_capture
from terminal_view import wrap_message


ROOT = Path('/tmp/eval-terminal-source-v1')
POLICY = json.loads(os.environ['EVAL_TERMINAL_POLICY'])
action_ids = ContextVar('eval_terminal_action', default=None)
lock = threading.Lock()
root = ROOT
pane_count = actions = 0


def attach(original):
    def initialize(terminal):
        global pane_count
        original(terminal)
        with lock:
            if pane_count >= POLICY['source_max_panes']:
                raise RuntimeError('Terminal source pane limit reached')
            pane_count += 1
            folder = root / ('pane-%04d' % pane_count)
            folder.mkdir(mode=0o700)
        terminal._eval_source = folder
        tty = terminal.pane.cmd('display-message', '-p', '#{pane_tty}').stdout[0]
        if not re.fullmatch(r'/dev/pts/[0-9]+', tty):
            raise RuntimeError('Terminal source tty unavailable')
        pty_capture.write_json(
            folder / 'pane.json', {'tty': tty, 'fence': '__EVAL_CUT_' + uuid.uuid4().hex + '__'}
        )
        command = shlex.join(
            [
                '/opt/miniconda3/bin/python',
                '-I',
                str(Path(pty_capture.__file__).resolve()),
                str(folder),
                str(POLICY['source_bytes_per_pane']),
            ]
        )
        result = terminal.pane.cmd('pipe-pane', '-O', command)
        if result.stderr:
            raise RuntimeError('Cannot attach terminal source collector')
        deadline = time.monotonic() + 3
        while not (folder / 'state.json').is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not (folder / 'state.json').is_file():
            raise RuntimeError('Terminal source collector did not start')

    return initialize


def link_action(original):
    def execute(agent, conversation, action_event):
        token = action_ids.set((action_event.id, action_event.tool_call.id))
        try:
            return original(agent, conversation, action_event)
        finally:
            action_ids.reset(token)

    return execute


def require_source(original):
    def execute(session, action):
        global actions
        pane = getattr(session.terminal, '_eval_source', None)
        if pane is None or session.terminal.pane.cmd('display-message', '-p', '#{pane_pipe}').stdout != ['1']:
            raise RuntimeError('Required terminal source stream unavailable')
        ids = action_ids.get()
        if ids is None or any(not isinstance(i, str) or len(i.encode()) > 256 for i in ids):
            raise RuntimeError('Required terminal action identity unavailable')
        with lock:
            if actions >= POLICY['source_max_actions']:
                raise RuntimeError('Terminal source action index limit reached')
            actions += 1
            with (root / 'actions.jsonl').open('a') as log:
                print(json.dumps({'pane': pane.name, 'action_id': ids[0], 'tool_call_id': ids[1]}), file=log)
        return original(session, action)

    return execute


def install():
    global root, pane_count, actions
    import tempfile

    ROOT.mkdir(mode=0o700)
    TmuxTerminal._initialize_shell = attach(TmuxTerminal._initialize_shell)
    Agent._execute_action_event = link_action(Agent._execute_action_event)
    TerminalSession.execute = require_source(TerminalSession.execute)
    for cls in (ObservationEvent, AgentErrorEvent, UserRejectObservation):
        cls.to_llm_message = wrap_message(cls.to_llm_message, POLICY['view_max_utf8_bytes'])
    # Fail startup before a model request if the binary, image Python, tmux
    # extension, rendered view or cut/drain contract is incompatible.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        tool = TerminalExecutor(working_dir='/tmp', terminal_type='tmux')
        token = action_ids.set(('preflight-action', 'preflight-call'))
        try:
            obs = tool(TerminalAction(command="printf '%s%s\\n' source- probe"))
            event = ObservationEvent(
                tool_name='terminal',
                action_id='preflight-action',
                tool_call_id='preflight-call',
                observation=obs,
            )
            if 'source-probe' not in event.to_llm_message().content[0].text:
                raise RuntimeError('SDK terminal preflight rendering failed')
            pty_capture.finish(root)
            pane = root / 'pane-0001'
            receipt = json.loads((pane / 'state.json').read_text())
            if not receipt['fenced'] or b'source-probe' not in (pane / 'stream.pty').read_bytes():
                raise RuntimeError('SDK terminal PTY capture or drain preflight failed')
        finally:
            action_ids.reset(token)
            tool.close()
            root = ROOT
            pane_count = actions = 0
    modules = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(__file__).parent.glob('*.py')}
    pty_capture.write_json(
        ROOT / 'ready.json',
        {'policy': POLICY, 'modules_sha256': modules, 'preflight': 'tmux-source-and-render-passed'},
    )


install()

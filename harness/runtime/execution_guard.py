"""为串行 OpenHands 工具循环提供基于证据的保守停止信号。

此观察器不改写或重放操作。运行器的主线程定时信号负责停止执行；
websocket 回调只保存诊断信号。
"""
import hashlib
import re


class ExecutionGuard:
    def __init__(self):
        self.violation = None
        self._seen = set()
        self._actions = {}
        self._pending = None
        self._failed_command = None
        self._failures = []

    def observe(self, event):
        key = event.get('id')
        if self.violation or not key or key in self._seen:
            return
        self._seen.add(key)
        kind = event.get('kind')
        if kind == 'ActionEvent':
            tool = event.get('tool_name')
            args = event.get('action', {})
            # SDK 参数验证拒绝会记录 action:null，尚未执行工具；
            # 不应中断回调，也不能清除此前真实命令的监控状态。
            if not isinstance(args, dict):
                return
            if tool != 'terminal':
                if tool == 'file_editor' and args.get('command') not in ('view', None):
                    self._failed_command, self._failures = None, []
                    self._pending = None
                return
            command = args.get('command', '').strip()
            followup = not command or args.get('is_input') or re.fullmatch(r'C-[a-z\\]', command)
            self._actions[key] = (command, bool(followup))
            if followup:
                return
            if self._pending and self._pending[0] == command:
                self.violation = {'reason': 'RepeatedUnfinishedCommand',
                    'event_ids': [*self._pending[1:], key],
                    'command_sha256': hashlib.sha256(command.encode()).hexdigest()}
                return
            self._pending = None
            if command == self._failed_command and len(self._failures) >= 2:
                self.violation = {'reason': 'RepeatedFailedCommand',
                    'event_ids': [*self._failures, key], 'failed_attempts': len(self._failures),
                    'command_sha256': hashlib.sha256(command.encode()).hexdigest()}
                return
            if command != self._failed_command:
                self._failed_command, self._failures = None, []
        elif kind == 'ObservationEvent' and event.get('action_id') in self._actions:
            action_id = event['action_id']
            command, followup = self._actions[action_id]
            result = event.get('observation', {})
            code = result.get('exit_code')
            if code == -1 and not result.get('is_error') and not result.get('timeout'):
                if not followup:
                    self._pending = (command, action_id, key)
                return
            self._pending = None
            if followup:
                return
            failed = result.get('is_error') or result.get('timeout') or (type(code) is int and code != 0)
            if failed:
                if command != self._failed_command:
                    self._failures = []
                self._failed_command = command
                self._failures.append(key)
            else:
                self._failed_command, self._failures = None, []

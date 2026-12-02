"""在主机侧校验版本化终端和网络契约。"""

POLICY = {
    'version': 'terminal-pty-v1',
    'network': 'internal-fixed-relay-v1',
    'view_max_utf8_bytes': 4096,
    'source_max_panes': 32,
    'source_bytes_per_pane': 524288,
    'source_max_actions': 1024,
}


def validate_terminal_policy(value):
    if value != POLICY or any(type(value[k]) is not type(v) for k, v in POLICY.items()):
        raise ValueError('不支持此终端来源、存储、投影视图或网络策略')


def wire_views(messages, limit):
    """估算前校验最终聊天正文；不检查普通工具实现。"""
    calls, views = {}, []
    for msg in messages:
        if msg['role'] == 'assistant':
            for call in msg.get('tool_calls') or []:
                ident, name = call['id'], call['function']['name']
                if ident in calls and calls[ident] != name:
                    raise ValueError('工具调用身份标识冲突')
                calls[ident] = name
        if msg['role'] != 'tool':
            continue
        ident = msg.get('tool_call_id')
        name = calls.get(ident)
        if name is None or msg.get('name', name) != name:
            raise ValueError('模型请求包含未绑定的工具响应')
        if name != 'terminal':
            continue
        content = msg['content']
        if isinstance(content, str):
            visible_bytes = len(content.encode())
        elif isinstance(content, list) and all(
            isinstance(part, dict) and part.keys() == {'type', 'text'}
            and part['type'] == 'text' and isinstance(part['text'], str)
            for part in content
        ):
            # 与 SDK 渲染器一致，在各部分之间额外计入一个分隔符字节。
            # 回执保留未经修改的内容及其真实边界。
            visible_bytes = sum(len(part['text'].encode()) for part in content) + max(0, len(content) - 1)
        else:
            raise ValueError('不支持此终端传输内容')
        if visible_bytes > limit:
            raise ValueError('终端响应超出最终模型视图上限')
        views.append((ident, content))
    return views

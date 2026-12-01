"""Host validation for the versioned terminal and network contract."""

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
        raise ValueError('Unsupported terminal source, storage, projection or network policy')


def wire_views(messages, limit):
    """Validate the final chat body before estimating it. Ignore ordinary tool implementations."""
    calls, views = {}, []
    for msg in messages:
        if msg['role'] == 'assistant':
            for call in msg.get('tool_calls') or []:
                ident, name = call['id'], call['function']['name']
                if ident in calls and calls[ident] != name:
                    raise ValueError('Conflicting tool call identity')
                calls[ident] = name
        if msg['role'] != 'tool':
            continue
        ident = msg.get('tool_call_id')
        name = calls.get(ident)
        if name is None or msg.get('name', name) != name:
            raise ValueError('Unbound tool response in model request')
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
            # Budget an extra separator byte between parts, as the SDK renderer does.
            # The receipt retains the unmodified content and its actual boundaries.
            visible_bytes = sum(len(part['text'].encode()) for part in content) + max(0, len(content) - 1)
        else:
            raise ValueError('Unsupported terminal wire content')
        if visible_bytes > limit:
            raise ValueError('Terminal response exceeds its final model-view bound')
        views.append((ident, content))
    return views

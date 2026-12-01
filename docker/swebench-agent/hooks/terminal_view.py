"""Pinned SDK rendering boundary. The source here is the SDK-rendered view, not PTY bytes."""
import hashlib
from functools import wraps


def project(text, limit):
    raw = text.encode('utf-8')
    if len(raw) <= limit:
        return text, None
    digest = hashlib.sha256(raw).hexdigest()

    # Reserve the worst-case marker length before splitting on code point boundaries.
    def marker(start, end):
        return (
            f'\n[terminal view: omitted SDK-rendered UTF-8 bytes [{start},{end}) '
            f'of {len(raw)}; sha256={digest}]\n'
        )

    room = limit - len(marker(len(raw), len(raw)))
    head = raw[: room // 2].decode('utf-8', errors='ignore')
    tail = raw[-(room - room // 2) :].decode('utf-8', errors='ignore')
    start, end = len(head.encode()), len(raw) - len(tail.encode())
    return head + marker(start, end) + tail, {
        'input_bytes': len(raw),
        'input_sha256': digest,
        'omitted_utf8_range': [start, end],
    }


def wrap_message(original, limit):
    from openhands.sdk.llm import TextContent

    @wraps(original)
    def bounded(event):
        message = original(event)
        if event.tool_name != 'terminal':
            return message
        if any(not isinstance(part, TextContent) for part in message.content):
            raise ValueError('Unsupported terminal content at model boundary')
        rendered = '\n'.join(part.text for part in message.content)
        view, gap = project(rendered, limit)
        if gap is None:
            return message
        return message.model_copy(update={'content': [TextContent(text=view)]})

    return bounded

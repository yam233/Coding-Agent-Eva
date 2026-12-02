"""锁定的 SDK 渲染边界；此处来源是 SDK 渲染视图，不是 PTY 字节。"""
import hashlib
from functools import wraps


def project(text, limit):
    raw = text.encode('utf-8')
    if len(raw) <= limit:
        return text, None
    digest = hashlib.sha256(raw).hexdigest()

    # 先预留标记的最坏情况长度，再按码点边界切分。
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
            raise ValueError('模型边界处的终端内容不受支持')
        rendered = '\n'.join(part.text for part in message.content)
        view, gap = project(rendered, limit)
        if gap is None:
            return message
        return message.model_copy(update={'content': [TextContent(text=view)]})

    return bounded

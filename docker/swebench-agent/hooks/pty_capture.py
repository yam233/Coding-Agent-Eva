"""tmux pipe-pane 的独立标准库采集器，由任务镜像中的 Python 执行。"""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time


def write_json(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value))
    temp.replace(path)


def collect(source, pane, limit, fence=b''):
    observed = stored = 0
    digest = hashlib.sha256()
    pending = b''
    drained = fenced = False

    def receipt():
        return {
            'observed_bytes': observed,
            'stored_bytes': stored,
            'observed_sha256': digest.hexdigest(),
            'omitted_bytes': observed - stored,
            'drained': drained,
            'fenced': fenced,
        }

    with (pane / 'stream.pty').open('xb', buffering=0) as dest:
        write_json(pane / 'state.json', receipt())
        try:
            while True:
                chunk = source.read(65536)
                data = pending + chunk
                boundary = data.find(fence) if fence else -1
                if boundary >= 0:
                    data, pending, fenced = data[:boundary], b'', True
                elif chunk and fence:
                    keep = min(len(data), len(fence) - 1)
                    data, pending = data[:-keep], data[-keep:]
                else:
                    pending = b''
                digest.update(data)
                observed += len(data)
                saved = data[: max(0, limit - stored)]
                if saved:
                    dest.write(saved)
                    stored += len(saved)
                if fenced or not chunk:
                    drained = True
                    break
        finally:
            write_json(pane / 'state.json', receipt())


def finish(root):
    # 向内核 PTY 写入每个窗格独有的随机边界标记。只有采集器读取到
    # 边界标记才能确立完整截断；仅关闭管道可能丢弃队列中的数据。
    deadline = time.monotonic() + 3
    waiting = []
    for pane in root.glob('pane-*'):
        info = json.loads((pane / 'pane.json').read_text())
        if not re.fullmatch(r'/dev/pts/[0-9]+', info['tty']):
            raise ValueError('窗格 tty 无效')
        if not json.loads((pane / 'state.json').read_text())['drained']:
            try:
                fd = os.open(info['tty'], os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                try:
                    os.write(fd, info['fence'].encode())
                finally:
                    os.close(fd)
                waiting.append(pane)
            except OSError:
                pass
    while waiting and time.monotonic() < deadline:
        waiting = [p for p in waiting if not json.loads((p / 'state.json').read_text())['drained']]
        if waiting:
            time.sleep(0.025)


if __name__ == '__main__':
    if sys.argv[1] == 'finish':
        finish(Path(sys.argv[2]))
    else:
        pane = Path(sys.argv[1])
        fence = json.loads((pane / 'pane.json').read_text())['fence'].encode()
        collect(sys.stdin.buffer.raw, pane, int(sys.argv[2]), fence)

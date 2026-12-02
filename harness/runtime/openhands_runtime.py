"""确认本次运行的容器已清理，不操作其他服务。"""

import re
import subprocess
import time


def ensure_container_removed(container_id: str, timeout: float = 10) -> None:
    if not re.fullmatch(r'[0-9a-f]{64}', container_id):
        raise RuntimeError('容器 ID 无效；拒绝清理。')

    def exists() -> bool:
        query = subprocess.run(
            ['docker', 'ps', '-aq', '--no-trunc', '--filter', f'id={container_id}'],
            capture_output=True, text=True, timeout=30,
        )
        if query.returncode != 0:
            raise RuntimeError('无法验证 Docker 容器清理结果。')
        return container_id in query.stdout.splitlines()

    if exists():
        subprocess.run(
            ['docker', 'rm', '-f', container_id],
            capture_output=True, text=True, timeout=30,
        )
        # 启用 --rm 时，发出 rm 命令时 Docker 可能已在删除容器。
        # 只有查询成功且证明容器不存在，才能确认清理成功。
        deadline = time.monotonic() + timeout
        while exists():
            if time.monotonic() >= deadline:
                raise RuntimeError('未能移除本次运行的容器。')
            time.sleep(0.2)

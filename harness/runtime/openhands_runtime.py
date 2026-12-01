"""Confirm cleanup of this run's container, without touching other services."""

import re
import subprocess
import time


def ensure_container_removed(container_id: str, timeout: float = 10) -> None:
    if not re.fullmatch(r'[0-9a-f]{64}', container_id):
        raise RuntimeError('Invalid container ID; refusing cleanup.')

    def exists() -> bool:
        query = subprocess.run(
            ['docker', 'ps', '-aq', '--no-trunc', '--filter', f'id={container_id}'],
            capture_output=True, text=True, timeout=30,
        )
        if query.returncode != 0:
            raise RuntimeError('Could not verify Docker container cleanup.')
        return container_id in query.stdout.splitlines()

    if exists():
        subprocess.run(
            ['docker', 'rm', '-f', container_id],
            capture_output=True, text=True, timeout=30,
        )
        # With --rm, Docker may already be deleting it when rm is issued.
        # Only a successful query proving absence establishes cleanup success.
        deadline = time.monotonic() + timeout
        while exists():
            if time.monotonic() >= deadline:
                raise RuntimeError('Failed to remove this run\'s container.')
            time.sleep(0.2)

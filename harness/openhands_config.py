"""Configuration helpers with no SDK imports or credential output."""

import json
import os
from pathlib import Path
from typing import Mapping

ROOT = Path(__file__).resolve().parents[1]


def load_config() -> dict:
    return json.loads((ROOT / 'config/openhands.json').read_text())


def read_api_key(path: Path, environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    key = env.get('OPENCODE_API_KEY', '').strip()
    if not key:
        if not path.is_file():
            raise ValueError('API Key 文件不存在；请填写 .secrets/opencode_api_key。')
        key = path.read_text().strip()
    if not key or any(char.isspace() for char in key) or key.startswith(('OPENCODE_API_KEY=', 'export ', '"', "'")):
        raise ValueError('API Key 无效；请只填入一行密钥，不加变量名或引号。')
    return key


def select_model(config: dict, alias: str) -> str:
    if alias not in config['models']:
        raise ValueError('未知模型；请选择 flash 或 pro。')
    return config['models'][alias]


def verify_smoke_result(state, exit_code: int, content: str) -> str:
    # SDK 1.64.1 RemoteState uses execution_status, not agent_status.
    status = state.execution_status.value
    if status != 'finished' or exit_code != 0 or content.strip() != 'openhands-smoke-ok':
        raise RuntimeError('Agent 未正常完成或产物内容校验失败。')
    return status

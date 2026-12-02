"""在临时 Docker 工作区中执行有时限的 OpenHands 就绪检查。"""

import argparse
import hashlib
import json
import logging
import os
import secrets
import sys
import uuid
from collections import Counter
from datetime import datetime
from importlib.metadata import version
from zoneinfo import ZoneInfo

from harness.runtime.openhands_config import (
    ROOT, load_config, read_api_key, select_model, verify_smoke_result,
)
from harness.runtime.openhands_runtime import ensure_container_removed

RUNNER_VERSION = 'coding-openhands-smoke-runner-v2'
PROMPT_VERSION = 'coding-openhands-smoke-prompt-v2'
SMOKE_PROMPT = (
    '这是 coding-agent 安装冒烟测试。使用终端或文件编辑器工具创建 '
    '/workspace/openhands-smoke.txt，内容恰好一行：openhands-smoke-ok。'
    '通过工具读取文件并验证内容，然后结束。不要安装任何内容或访问外部服务。'
    '面向人的说明和最终总结使用简体中文。'
)


def main() -> int:
    config = load_config()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', choices=('docker', 'agent'), default='docker')
    parser.add_argument('--model', choices=tuple(config['models']), default=config['default_model'])
    args = parser.parse_args()
    # 用户尚未配置密钥时，在创建容器前报错。
    try:
        key = read_api_key(ROOT / config['api_key_file']) if args.check == 'agent' else None
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    # SDK 或服务商日志可能包含请求正文；仅持久化白名单内的自有报告。
    os.environ['LITELLM_LOG'] = 'ERROR'
    logging.disable(logging.CRITICAL)
    from openhands.sdk import LLM, Agent, Conversation, Tool
    from openhands.tools.file_editor import FileEditorTool
    from openhands.tools.terminal import TerminalTool
    from openhands.workspace import DockerWorkspace

    session_id = uuid.uuid4()
    timestamp = datetime.now(ZoneInfo('Asia/Shanghai'))
    report = {
        'runner_version': RUNNER_VERSION,
        'check': args.check,
        'status': 'failed',
        'started_at': timestamp.isoformat(),
        'session_id': str(session_id),
        'sdk_version': version('openhands-sdk'),
        'server_image': config['server_image'],
        'platform': config['platform'],
        'base_url': config['base_url'],
        'model': select_model(config, args.model) if key else None,
    }
    event_counts = Counter()

    def on_event(event):
        # 不持久化原始消息、LLM 配置或异常正文。
        event_counts[type(event).__name__] += 1

    old_session_key = os.environ.get('OH_SESSION_API_KEYS_0')
    os.environ['OH_SESSION_API_KEYS_0'] = secrets.token_urlsafe(32)
    container_id = None
    try:
        if report['sdk_version'] != config['sdk_version']:
            raise RuntimeError('已安装的 SDK 版本与锁定配置不匹配。')
        print(f"开始 {args.check} 检查（{config['platform']}）……", flush=True)
        with DockerWorkspace(
            server_image=config['server_image'],
            platform=config['platform'],
            working_dir='/workspace',
            volumes=[],
            forward_env=['OH_SESSION_API_KEYS_0'],
            detach_logs=False,
            health_check_timeout=180,
        ) as workspace:
            # 锁定的 SDK 只通过私有字段提供所创建的容器。
            # 在 SDK 清理将其清空前捕获，随后独立验证容器移除结果。
            container_id = workspace._container_id
            if not container_id:
                raise RuntimeError('SDK 未提供所创建容器的 ID。')
            report['container_id'] = container_id
            result = workspace.execute_command(
                "mkdir -p /workspace && printf 'docker-io-ok\\n' > /workspace/docker-check.txt "
                "&& test \"$(cat /workspace/docker-check.txt)\" = docker-io-ok "
                "&& rm /workspace/docker-check.txt && printf 'docker-io-ok\\n'"
            )
            if result.exit_code != 0 or result.stdout.strip() != 'docker-io-ok':
                raise RuntimeError('Docker 工作区命令及文件读写检查失败。')
            report['docker_file_io'] = 'passed'

            if args.check == 'agent':
                llm = LLM(
                    model=report['model'],
                    api_key=key,
                    base_url=config['base_url'],
                    max_output_tokens=config['max_output_tokens'],
                    timeout=config['request_timeout_seconds'],
                    num_retries=config['num_retries'],
                    extra_headers={
                        'User-Agent': 'coding-agent-eval-harness/0.1 OpenHands/1.64.1',
                        'x-opencode-session': str(session_id),
                    },
                )
                agent = Agent(
                    llm=llm,
                    tools=[Tool(name=TerminalTool.name), Tool(name=FileEditorTool.name)],
                )
                conversation = Conversation(
                    agent=agent,
                    workspace=workspace,
                    conversation_id=session_id,
                    max_iteration_per_run=config['max_iterations'],
                    callbacks=[on_event],
                    visualizer=None,
                )
                try:
                    report.update(task_prompt_version=PROMPT_VERSION,
                                  task_prompt_sha256=hashlib.sha256(SMOKE_PROMPT.encode('utf-8')).hexdigest())
                    conversation.send_message(SMOKE_PROMPT)
                    conversation.run()
                    result = workspace.execute_command('cat /workspace/openhands-smoke.txt')
                    report['execution_status'] = verify_smoke_result(
                        conversation.state, result.exit_code, result.stdout,
                    )
                    report['agent_file_io'] = 'passed'
                finally:
                    conversation.close()
        # 上下文必须成功退出后，才能报告整体成功。
        report['status'] = 'passed'
    except Exception as exc:
        # HTTP 库的异常消息可能含有凭据，因此省略。
        report['error_type'] = type(exc).__name__
        status_code = getattr(exc, 'status_code', None)
        if isinstance(status_code, int):
            report['http_status'] = status_code
    finally:
        if container_id:
            try:
                ensure_container_removed(container_id)
                report['container_cleanup'] = 'passed'
            except Exception as exc:
                report['status'] = 'failed'
                report['container_cleanup'] = 'failed'
                report['cleanup_error_type'] = type(exc).__name__
        if old_session_key is None:
            os.environ.pop('OH_SESSION_API_KEYS_0', None)
        else:
            os.environ['OH_SESSION_API_KEYS_0'] = old_session_key

    report['event_counts'] = dict(event_counts)
    report['finished_at'] = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    output_dir = ROOT / 'outputs/openhands'
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / f'{timestamp:%Y%m%dT%H%M%S}-{args.check}-{session_id.hex[:8]}.json'
    report_path.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
    print(f'报告：{report_path}')
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())

"""Run a task on one gateway-less bridge. Only the owned fixed relay has a second NIC."""
from contextlib import ExitStack, contextmanager
import json
import os
import re
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener
import uuid

from harness.runtime.openhands_runtime import ensure_container_removed
from harness.runtime.terminal_policy import validate_terminal_policy

HOOKS = '/opt/eval-hooks'
PYTHON = '/opt/miniconda3/bin/python'
LABEL = 'org.coding-agent-eval.terminal-run'
PROXY_ENV = [
    name for key in ('http_proxy', 'https_proxy', 'all_proxy', 'ftp_proxy') for name in (key, key.upper())
]


def docker(*args, **kwargs):
    return subprocess.run(
        ['docker', *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=kwargs.pop('timeout', 15),
        **kwargs,
    ).stdout.strip()


def verify_network(network, endpoints):
    if (
        network.get('Internal') is not True
        or network.get('EnableIPv6') is not False
        or network.get('Options', {}).get('com.docker.network.bridge.gateway_mode_ipv4') != 'isolated'
        or [v.get('NetworkID') for v in endpoints.values()] != [network['Id']]
    ):
        raise ValueError('Task requires exactly one isolated Docker network')


def remove_owned(kind, name, owner, cleanup):
    ids = docker(
        *(('network', 'ls', '-q', '--no-trunc') if kind == 'network' else ('ps', '-aq', '--no-trunc')),
        '--filter',
        f'label={LABEL}={owner}',
        '--filter',
        'name=' + name,
    ).splitlines()
    for item in ids:
        if not re.fullmatch('[0-9a-f]{64}', item):
            raise RuntimeError('Invalid owned Docker resource id')
        if kind == 'network':
            docker('network', 'rm', item)
        else:
            ensure_container_removed(item)
    cleanup[name] = "passed"


@contextmanager
def isolated_workspace(image, relay_url, policy, report):
    """Start new owned resources. A startup failure unwinds the same cleanup stack."""
    from openhands.sdk.workspace import RemoteWorkspace

    validate_terminal_policy(policy)
    owner = uuid.uuid4().hex
    name = 'eval-terminal-' + owner
    label = ['--label', f'{LABEL}={owner}']
    # Docker CLI injects configured proxies unless explicitly overridden.
    env = [arg for key in PROXY_ENV for arg in ('-e', key + '=')]
    env += ['-e', 'NO_PROXY=*', '-e', 'no_proxy=*']
    relay_port = urlsplit(relay_url).port
    if urlsplit(relay_url).hostname != 'host.docker.internal' or not relay_port:
        raise ValueError('Expected the bound host model relay')
    cleanup = {}
    report['terminal_network'] = {'version': policy['network'], 'owner': owner, 'cleanup': cleanup}
    with ExitStack() as stack:
        stack.callback(remove_owned, 'network', name, owner, cleanup)
        net_id = docker(
            'network',
            'create',
            '--internal',
            '--ipv6=false',
            '--opt',
            'com.docker.network.bridge.gateway_mode_ipv4=isolated',
            *label,
            name,
        )
        network = json.loads(docker('network', 'inspect', net_id))[0]
        side = name + '-relay'
        stack.callback(remove_owned, 'container', side, owner, cleanup)
        # The bridge script is installed in the recipe image. docker create lets
        # us attach both networks before the forwarder binds either listener.
        forward = docker(
            'create',
            '--pull=never',
            '--platform',
            'linux/amd64',
            '--name',
            side,
            *label,
            '--network',
            'bridge',
            '--cap-drop=ALL',
            '--security-opt',
            'no-new-privileges',
            '--read-only',
            '-p',
            '127.0.0.1::18000',
            *env,
            '-e',
            f'RELAY_PORT={relay_port}',
            '--entrypoint',
            PYTHON,
            image,
            '-I',
            HOOKS + '/relay_forwarder.py',
        )
        docker('network', 'connect', '--alias', 'eval-relay', net_id, forward)
        docker('start', forward)
        info = json.loads(docker('inspect', forward))[0]['NetworkSettings']
        inner = info['Networks'][name]['IPAddress']
        control_port = info['Ports']['18000/tcp'][0]['HostPort']
        task = name + '-task'
        stack.callback(remove_owned, 'container', task, owner, cleanup)
        container = docker(
            'run',
            '-d',
            '--rm',
            '--pull=never',
            '--platform',
            'linux/amd64',
            '--name',
            task,
            *label,
            '--network',
            net_id,
            '--network-alias',
            'eval-task',
            '--dns',
            '127.0.0.1',
            '--cap-drop',
            'NET_RAW',
            '--security-opt',
            'no-new-privileges',
            '--ulimit',
            'nofile=65536:65536',
            *env,
            '-e',
            'OH_SESSION_API_KEYS_0',
            '-e',
            'LITELLM_LOCAL_MODEL_COST_MAP=True',
            '-e',
            'EVAL_TERMINAL_POLICY=' + json.dumps(policy),
            '--entrypoint',
            'tini',
            image,
            '--',
            '/usr/local/bin/openhands-agent-server',
            '--extra-python-path',
            HOOKS,
            '--import-modules',
            'eval_terminal_hook',
            '--host',
            '0.0.0.0',
            '--port',
            '8000',
        )
        report['container_id'] = container
        info = json.loads(docker('inspect', container))[0]
        verify_network(network, info['NetworkSettings']['Networks'])
        source = f'http://{inner}:18001'
        host = f'http://127.0.0.1:{control_port}'
        report['terminal_network'].update(
            {
                'network_id': net_id,
                'forwarder_id': forward,
                'task_networks': 1,
                'agent_base_url': source + '/v1',
                'host_control_loopback': True,
            }
        )
        workspace = RemoteWorkspace(
            host=host, working_dir='/testbed', api_key=os.environ['OH_SESSION_API_KEYS_0']
        )
        stack.callback(workspace.reset_client)
        opener = build_opener(ProxyHandler({}))
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                with opener.open(host + '/health', timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                pass
            if docker('inspect', '-f', '{{.State.Running}}', container) != 'true':
                raise RuntimeError('Bounded Agent server stopped during startup')
            time.sleep(0.3)
        else:
            raise RuntimeError('Bounded Agent control route unavailable')
        # The kernel route check covers all destinations, including hosts lacking
        # a responsive public service. Exercise the configured relay and host proxy too.
        host_gateway = docker(
            'exec',
            forward,
            PYTHON,
            '-I',
            '-c',
            'import socket;print(socket.gethostbyname("host.docker.internal"))',
        )
        code = """import os,socket,urllib.request
routes = open('/proc/net/route').read().splitlines()[1:]
assert not any(r.split()[1]=='00000000' for r in routes), 'default route'
assert not any(os.getenv(k) for k in %r), 'ambient proxy'
assert urllib.request.urlopen(%r, timeout=3).read() == b'{"status":"ok"}', 'fixed relay'
for host,port in [('192.0.2.1',443),(%r,%d)]:
    try: sock=socket.create_connection((host,port),1)
    except OSError: continue
    sock.close()
    raise RuntimeError('unexpected route '+host)
print('ok')
""" % (
            PROXY_ENV,
            source + '/healthz',
            host_gateway,
            urlsplit(report.get('config', {}).get('model_proxy_url') or 'http://localhost:7890').port,
        )
        if docker('exec', container, PYTHON, '-I', '-c', code, timeout=10) != 'ok':
            raise RuntimeError('Network policy probe failed')
        report['terminal_network'].update(
            preflight='passed',
            verified_no_default_route=True,
            denied_direct_address='192.0.2.1:443',
            denied_host_proxy_ip=host_gateway,
        )
        yield workspace

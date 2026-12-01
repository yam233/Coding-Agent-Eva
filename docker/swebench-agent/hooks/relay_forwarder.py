"""Two fixed TCP destinations; no destination selection by the client."""
import asyncio
import os
import socket


async def pipe(reader, writer):
    while True:
        chunk = await reader.read(65536)
        if not chunk:
            if writer.can_write_eof():
                writer.write_eof()
            return
        writer.write(chunk)
        await writer.drain()


async def forward(reader, writer, host, port):
    peer = None
    try:
        source, peer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
        await asyncio.gather(pipe(reader, peer), pipe(source, writer))
    except (TimeoutError, OSError):
        pass
    finally:
        writer.close()
        if peer:
            peer.close()


async def main():
    inside = socket.gethostbyname('eval-relay')
    # UDP connect selects the route without sending a packet.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(('host.docker.internal', int(os.environ['RELAY_PORT'])))
        outside = route.getsockname()[0]
    relay_port = int(os.environ['RELAY_PORT'])
    control = await asyncio.start_server(lambda r, w: forward(r, w, 'eval-task', 8000), outside, 18000)
    relay = await asyncio.start_server(
        lambda r, w: forward(r, w, 'host.docker.internal', relay_port), inside, 18001
    )
    await asyncio.gather(control.serve_forever(), relay.serve_forever())


if __name__ == '__main__':
    asyncio.run(main())

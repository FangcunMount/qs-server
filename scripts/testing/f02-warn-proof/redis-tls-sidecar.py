import asyncio
import json
from pathlib import Path
import socket
import ssl
import struct
import time

control = Path("/control")
active = set()
supported = {"fault"}
trace = control / "tls-events.jsonl"


def report(event, **fields):
    with trace.open("a") as output:
        output.write(json.dumps({"event": event, "time": time.time(), **fields}) + "\n")


async def copy(incoming, outgoing):
    while data := await incoming.read(16384):
        outgoing.write(data)
        await outgoing.drain()


async def proxy(reader, writer):
    upstream = None
    active.add(writer)
    channel = writer.get_extra_info("ssl_object")
    report("tls_client_connected", version=channel.version())
    try:
        server, upstream = await asyncio.open_connection("redis", 6379)
        tasks = [asyncio.create_task(copy(reader, upstream)), asyncio.create_task(copy(server, writer))]
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        active.discard(writer)
        if upstream:
            upstream.close()
        writer.close()


async def main():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain("/tls/server.crt", "/tls/server.key")
    server = await asyncio.start_server(proxy, "0.0.0.0", 6380, ssl=context)
    report("listening")
    while True:
        for action in supported:
            requested = control / (action + ".request")
            confirmed = control / (action + ".ack")
            if requested.is_file() and not confirmed.exists():
                count = len(active)
                for writer in tuple(active):
                    wire = writer.get_extra_info("socket")
                    wire.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    writer.transport.abort()
                report("scoped_tcp_reset", active=count)
                temporary = confirmed.with_suffix(".next")
                temporary.write_text(json.dumps({"reset_connections": count, "at": time.time()}) + "\n")
                temporary.replace(confirmed)
        await asyncio.sleep(.01)


asyncio.run(main())

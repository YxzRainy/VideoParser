"""Internal HTTPS egress for the isolated page renderer. Never publish this port."""
import asyncio

from gateway import address

HOSTS = frozenset((
    "www.douyin.com", "lf-douyin-pc-web.douyinstatic.com",
    "lf9-sec.bytetos.com", "lf-security.bytegoofy.com", "lf-c-flwb.bytetos.com", "lf-cdn-tos.bytescm.com",
    "sf1-cdn-tos.douyinstatic.com", "lf-ucenter-web.yhgfb-cn-static.com",
    "p-pc-weboff.byteimg.com", "lf-rc1.yhgfb-cn-static.com", "lf-zt.douyin.com",
    "privacy.zijieapi.com", "lf3-short.ibytedapm.com", "lf-static.applogcdn.com",
))
SLOTS = asyncio.Semaphore(28)


async def copy(reader, writer, remaining):
    while block := await reader.read(65536):
        remaining -= len(block)
        if remaining < 0:
            break
        writer.write(block)
        await writer.drain()
    writer.close()


async def forward(reader, writer):
    upstream = None
    try:
        async with asyncio.timeout(36), SLOTS:
            raw = await reader.readuntil(b"\r\n\r\n")
            method, authority, version = raw.split(b"\r\n")[0].decode("ascii").split()
            host, _, port = authority.partition(":")
            if method != "CONNECT" or port != "443" or host not in HOSTS or version != "HTTP/1.1":
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            # Only the resolved public address is handed to the socket. Chromium validates TLS.
            ip = await asyncio.to_thread(address, host)
            other, upstream = await asyncio.wait_for(asyncio.open_connection(ip,443),4)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(copy(reader,upstream,2*1024*1024))
                tasks.create_task(copy(other,writer,40*1024*1024))
    except Exception:
        pass
    finally:
        writer.close()
        if upstream:
            upstream.close()


async def main():
    async with await asyncio.start_server(forward,"0.0.0.0",8091,limit=8192) as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())

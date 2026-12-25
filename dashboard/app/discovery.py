"""Ricerca delle telecamere in rete e verifica delle credenziali RTSP."""

import asyncio
import base64
import hashlib
import ipaddress
import re

MAX_HOSTS = 1024


async def _open(host: str, port: int, timeout: float) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


async def scan(subnet: str) -> list[str]:
    """IP che rispondono sia su RTSP (554) sia su ONVIF Tapo (2020)."""
    net = ipaddress.ip_network(subnet, strict=False)
    if net.num_addresses > MAX_HOSTS:
        raise ValueError("Rete troppo grande: imposta LAN_SUBNET a una /24 nel file .env")
    gate = asyncio.Semaphore(128)

    async def probe(ip: str) -> str | None:
        async with gate:
            if await _open(ip, 2020, 1.0) and await _open(ip, 554, 1.5):
                return ip
        return None

    found = await asyncio.gather(*(probe(str(ip)) for ip in net.hosts()))
    return [ip for ip in found if ip]


def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


async def check_rtsp(host: str, user: str, password: str, port: int = 554) -> str | None:
    """None se utente e password funzionano, altrimenti il motivo in italiano."""
    uri = f"rtsp://{host}:{port}/stream2"

    async def describe(reader, writer, cseq: int, auth: str = "") -> tuple[int, str]:
        writer.write(
            f"DESCRIBE {uri} RTSP/1.0\r\nCSeq: {cseq}\r\nAccept: application/sdp\r\n{auth}\r\n".encode()
        )
        await writer.drain()
        head = (await reader.readuntil(b"\r\n\r\n")).decode(errors="replace")
        length = re.search(r"(?im)^content-length:\s*(\d+)", head)
        if length:
            await reader.readexactly(int(length.group(1)))
        return int(head.split(" ", 2)[1]), head

    async def run() -> str | None:
        reader, writer = await asyncio.open_connection(host, port)
        try:
            status, head = await describe(reader, writer, 1)
            if status == 401:
                digest = re.search(r"(?im)^www-authenticate:\s*digest\s+(.*)$", head)
                if digest:
                    f = dict(re.findall(r'(\w+)="([^"]*)"', digest.group(1)))
                    ha1 = _md5(f"{user}:{f.get('realm', '')}:{password}")
                    response = _md5(f"{ha1}:{f.get('nonce', '')}:{_md5(f'DESCRIBE:{uri}')}")
                    auth = (
                        f'Authorization: Digest username="{user}", realm="{f.get("realm", "")}", '
                        f'nonce="{f.get("nonce", "")}", uri="{uri}", response="{response}"\r\n'
                    )
                else:
                    token = base64.b64encode(f"{user}:{password}".encode()).decode()
                    auth = f"Authorization: Basic {token}\r\n"
                status, _ = await describe(reader, writer, 2, auth)
            if status == 200:
                return None
            if status in (401, 403):
                return "Utente o password dell'Account telecamera non corretti."
            return f"La telecamera ha rifiutato il video (codice RTSP {status})."
        finally:
            writer.close()

    try:
        return await asyncio.wait_for(run(), 8)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, IndexError):
        return (
            "La telecamera non risponde su RTSP. Controlla l'IP e che nell'app Tapo siano "
            "attivi Account telecamera e Compatibilità con terze parti."
        )

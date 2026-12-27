import asyncio
import ipaddress
import socket
from typing import Annotated

import httpx
from bs4 import BeautifulSoup
from bs4.dammit import UnicodeDammit
from pydantic import Field

# Does not claim to be a browser. Some sites answer 403, for example Wikipedia (observed 2026-12-19)
USER_AGENT = "my-assistant/0.2 (personal assistant)"
MAX_REDIRECTS = 5
MAX_BYTES = 2_000_000
MAX_CHARACTERS = 30_000
LEFT_OUT = "…（網頁太長，後面省略）"
TIMEOUT_SECONDS = 30
# IPv6 ranges whose last 32 bits are an IPv4 address: the compatible and translated forms and NAT64
_IPV4_IN_IPV6 = tuple(map(ipaddress.ip_network, ("::/96", "::ffff:0:0:0/96", "64:ff9b::/96")))


class _Refused(Exception):
    """The page is not read. The message is our own and quotes nothing from the web site."""


async def url_fetcher(
    url: Annotated[str, Field(description="完整網址，包含 https://")],
) -> dict:
    """抓取指定 URL 的網頁內容，回傳標題與純文字。只能讀取網際網路上的公開網址。"""
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            content, charset = await _download(url)
    except _Refused as error:
        raise RuntimeError(f"無法讀取網頁：{error}") from error
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as error:
        # These can quote what the web site sent, and the message goes to the model that has the tools
        raise RuntimeError(f"無法讀取網頁：{type(error).__name__}") from error
    html = UnicodeDammit(content, [charset] if charset else []).unicode_markup or ""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else "No Title"
    for unwanted in soup(["script", "style", "nav", "footer"]):
        unwanted.decompose()
    text = soup.get_text(separator=" ", strip=True)
    return {
        "status": "success",
        "data": {"title": title, "content": text[:MAX_CHARACTERS] + (LEFT_OUT if len(text) > MAX_CHARACTERS else ""), "url": url},
    }


async def _download(address: str) -> tuple[bytes, str | None]:
    """Follow redirects one at a time, because each of them can lead to an internal address."""
    url = httpx.URL(address)
    # A proxy from the environment would resolve the name again, past the check
    async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
        for _ in range(MAX_REDIRECTS + 1):
            if url.scheme not in ("http", "https") or not url.host:
                raise _Refused("只支援 http 與 https 網址")
            # Connect to the address that was checked: a second lookup could give another answer
            pinned = url.copy_with(host=await _public_address(url.host))
            async with client.stream(
                "GET",
                pinned,
                headers={"Host": url.netloc.decode("ascii"), "User-Agent": USER_AGENT},
                extensions={"sni_hostname": url.raw_host.decode("ascii")},
            ) as response:
                if response.has_redirect_location:
                    url = url.join(response.headers["location"])
                    continue
                if response.is_error:
                    raise _Refused(f"網站回應 {response.status_code}")
                # All layers are unpacked before the first chunk arrives, so the size limit would come too late
                if "," in response.headers.get("content-encoding", ""):
                    raise _Refused("不支援多層壓縮的網頁")
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content += chunk
                    if len(content) >= MAX_BYTES:
                        break
                return bytes(content[:MAX_BYTES]), response.charset_encoding
    raise _Refused("重新導向次數過多")


async def _public_address(host: str) -> str:
    """Resolve the name. One internal address among the answers is enough to refuse it."""
    found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(entry[4][0]) for entry in found]
    if not all(_is_public(address) for address in addresses):
        raise _Refused("不能讀取內部網路的位址")
    # Not every machine has a working IPv6 connection
    return str(min(addresses, key=lambda address: address.version))


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if address.version == 6:
        if any(address in network for network in _IPV4_IN_IPV6):
            address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        else:
            address = address.ipv4_mapped or address.sixtofour or address
    return address.is_global and not address.is_multicast and not getattr(address, "is_site_local", False)

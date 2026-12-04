"""固定解析结果的 HTTP Transport，用于模型可控 URL 的 SSRF 防护。"""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import httpx


def is_public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.is_site_local:
        return False
    return address.is_global


def pinned_connect_error(message: str, stage: str) -> httpx.ConnectError:
    """构造带阶段标记的普通 ConnectError，保持下游异常类型不变。"""

    error = httpx.ConnectError(message)
    setattr(error, "stage", stage)
    return error


class PinnedTransport(httpx.AsyncBaseTransport):
    """把域名解析为已校验 IP 后再连接，并保留原 Host 与 TLS SNI。"""

    def __init__(
        self, inner: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(
        self, request: httpx.Request
    ) -> httpx.Response:
        url = request.url
        host = url.host
        port = url.port or (443 if url.scheme == "https" else 80)
        address = await _resolve_public(host, port)
        new_url = url.copy_with(host=address)
        headers = dict(request.headers)
        default_port = 443 if url.scheme == "https" else 80
        headers["host"] = host if port == default_port else f"{host}:{port}"
        extensions = dict(request.extensions)
        extensions["sni_hostname"] = host
        content = b"" if request.method in {"GET", "HEAD"} else request.read()
        pinned = httpx.Request(
            method=request.method,
            url=new_url,
            headers=headers,
            content=content,
            extensions=extensions,
        )
        try:
            return await self._inner.handle_async_request(pinned)
        except httpx.ConnectTimeout as exc:
            setattr(exc, "stage", "tcp_tls_connect")
            raise
        except httpx.ConnectError as exc:
            setattr(exc, "stage", "tcp_tls_connect")
            raise

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _resolve_public(host: str, port: int) -> str:
    if not host:
        raise pinned_connect_error("目标主机为空", "url_admission")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not is_public_ip(host):
            raise pinned_connect_error(
                "目标地址不是公网地址", "public_ip_validation"
            )
        return host
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo,
            host,
            port,
            0,
            socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise pinned_connect_error(
            "目标域名解析失败", "dns_resolution"
        ) from exc
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0])
        if address not in addresses:
            addresses.append(address)
    for address in addresses:
        if ":" not in address and is_public_ip(address):
            return address
    for address in addresses:
        if is_public_ip(address):
            return address
    raise pinned_connect_error(
        "目标域名没有公网地址", "public_ip_validation"
    )

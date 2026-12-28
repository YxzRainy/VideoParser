"""项目直接发出的 HTTP GET。逐跳校验并连接到已检查的地址，保留原域名用于 TLS。"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import requests


class Blocked(requests.RequestException):
    pass


def public_address(value):
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96"):
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback
                                 or ip.is_link_local or ip.is_unspecified)


def resolve(url):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme not in ("http", "https") or not host or "@" in parts.netloc
                or "\\" in url or "%" in host or len(url) > 16384 or parts.port == 0
                or host == "localhost" or host.endswith((".localhost", ".local", ".internal"))
                or any(ord(c) < 32 for c in url)):
            raise ValueError
        addresses = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80),
                                       type=socket.SOCK_STREAM)
        ips = [row[4][0] for row in addresses]
        if not ips or not all(public_address(ip) for ip in ips):
            raise ValueError
        return ips[0]
    except (OSError, ValueError, UnicodeError) as exc:
        raise Blocked("链接不可用，仅允许可解析的公网 HTTP(S) 地址") from exc


class _PinnedAdapter(requests.adapters.HTTPAdapter):
    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        params, options = super().build_connection_pool_key_attributes(request, verify, cert)
        if params["scheme"] == "https":
            options.update(server_hostname=params["host"], assert_hostname=params["host"])
        params["host"] = resolve(request.url)
        return params, options


def get(url, *, headers, timeout):
    # 直接用 transport adapter，避免隐式的 .netrc、系统代理、自动跳转或 Cookie 继承。
    headers = requests.structures.CaseInsensitiveDict(headers)
    headers.pop("Authorization", None)
    headers.pop("Proxy-Authorization", None)
    if not hasattr(requests.adapters.HTTPAdapter, "build_connection_pool_key_attributes"):
        raise Blocked("请按 requirements.txt 更新 requests 后重试")
    adapter = _PinnedAdapter()
    try:
        for _ in range(6):
            try:
                parts = urlsplit(url)
                if parts.scheme not in ("http", "https") or "@" in parts.netloc or "\\" in url:
                    raise ValueError
                req = requests.Request("GET", url, headers=headers).prepare()
                target = urlsplit(req.url)
            except (ValueError, UnicodeError) as exc:
                raise Blocked("无效的媒体地址") from exc
            # 抖音登录态不能随第三方 CDN 地址或重定向泄漏。
            if target.scheme != "https" or target.hostname != "www.douyin.com" or target.port not in (None, 443):
                req.headers.pop("Cookie", None)
            req.headers["Host"] = target.netloc
            # yt-dlp 也会替换 requests 的代理选择函数，该实现要求传入字典。
            response = adapter.send(req, stream=True, timeout=timeout, verify=True, proxies={})
            if not response.is_redirect:
                return response
            with response:
                url = urljoin(req.url, response.headers["Location"])
                headers.pop("Cookie", None)
                headers.pop("Referer", None)
        raise Blocked("远程地址跳转次数过多")
    finally:
        adapter.close()

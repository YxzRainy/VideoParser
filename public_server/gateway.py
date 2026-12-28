"""The worker has no internet route. This service has no accounts or shared storage."""
import base64
import ipaddress
import socket
import time
from urllib.parse import urljoin

import urllib3
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from rules import target, TYPES, MAX_SIZE

app = FastAPI(openapi_url=None)
MAX_PAGE = 3 * 1024 * 1024


def address(host):
    ips = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    for ip in ips:
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
                or ip.is_link_local or ip.is_unspecified
                or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo
                                         or ip in ipaddress.ip_network("64:ff9b::/96")))):
            raise ValueError("address")
    return str(sorted(ips, key=lambda ip: ip.version)[0])


def fetch(spec):
    url, method = spec["url"], spec["method"]
    page = method in ("GET", "POST")
    if not page and method != "HEAD":
        raise ValueError("method")
    raw = base64.b64decode(spec.get("data", ""), validate=True)
    if len(raw) > 65536 or (raw and method != "POST"):
        raise ValueError("body")
    headers = {"Accept-Encoding":"identity", "User-Agent":"Mozilla/5.0 (compatible; VideoParser/1.0)"}
    if method == "POST":
        headers["Content-Type"] = "application/json" if spec.get("json") else "application/x-www-form-urlencoded"
    deadline = time.monotonic() + 12
    for hop in range(5):
        host = target(url, page=page)
        # Never proxy writes to arbitrary routes or carry a POST through redirects.
        if method == "POST" and not (host in {"www.youtube.com", "youtubei.googleapis.com"}
                                      and urllib3.util.parse_url(url).path.startswith("/youtubei/v1/")):
            raise ValueError("post")
        headers["Host"] = host
        with urllib3.HTTPSConnectionPool(address(host), port=443, cert_reqs="CERT_REQUIRED",
                                         assert_hostname=host, server_hostname=host,
                                         timeout=urllib3.Timeout(connect=3, read=4)) as pool:
            path = urllib3.util.parse_url(url).request_uri
            res = pool.urlopen(method, path, body=raw or None, headers=headers, redirect=False,
                               retries=False, preload_content=False, decode_content=False)
            try:
                if time.monotonic() > deadline:
                    raise ValueError("timeout")
                if res.status in (301, 302, 303, 307, 308) and method != "POST":
                    url = urljoin(url, res.headers["Location"])
                    continue
                mime = res.headers.get("Content-Type", "").split(";")[0].lower().strip()
                size = int(res.headers.get("Content-Length", "0"))
                if not page:
                    if res.status != 200 or mime not in TYPES or not 0 < size <= MAX_SIZE:
                        raise ValueError("media")
                    return {"url":url, "mime":mime, "size":size}
                if (mime not in ("text/html", "application/json", "text/plain", "application/javascript",
                                 "text/javascript", "application/xml", "text/xml", "application/xhtml+xml")
                        or size > MAX_PAGE or res.headers.get("Content-Encoding", "identity") != "identity"):
                    raise ValueError("metadata")
                data = bytearray()
                for chunk in res.stream(65536, decode_content=False):
                    data.extend(chunk)
                    if len(data) > MAX_PAGE or time.monotonic() > deadline:
                        raise ValueError("metadata")
                return Response(bytes(data), status_code=res.status, media_type=mime,
                                headers={"X-Final-URL":url.encode("ascii").decode()})
            finally:
                res.close()
    raise ValueError("redirects")


@app.post("/fetch")
def get_page(spec: dict):
    try:
        return fetch(spec)
    except Exception:
        raise HTTPException(422, "Target unavailable") from None

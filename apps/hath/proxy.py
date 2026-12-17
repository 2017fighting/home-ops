#!/usr/bin/env python3
"""HTTP forward proxy for hath's cache-fill downloads (ADR-0086).

The program ships as `apps/hath/proxy.py` and is mounted from the ConfigMap at
`/app/proxy.py`; the ConfigMap's `data.proxy.py` block is generated from this
file by `scripts/embeddedpy.py --write`. A plain HTTP proxy (absolute-form GET +
CONNECT) is all it needs -- cache fetches are plain HTTP to bare IPs on port 80,
and the e-hentai control/gallery HTTPS goes through it too.

WHY THIS POD AND NOT A ROUTER RULE. Those downloads carry no domain (the URL
host is an IP), so honk's `domain()` rules -- including `geosite: ehentai` --
never see them, and the pod's `home-ops.internal/egress: direct` label sends
them down `sip(192.168.9.80/30) -> direct` from the home line, where they are
reset on send. The router cannot scope a new rule to hath: the direct pool is
shared by qbt / lancache / the canary, and proxying their port 80 would leak
tracker announces and break the canary. This proxy pod deliberately carries
NO egress label -- its egress leaves via the node address, falls to the
router's fallback (节点选择), and is proxied.

hath fetches cache misses from other H@H nodes as plain HTTP to bare IPs on
port 80 (`route::cache`, sources from the tracker's `srfetch`). hath passes
`--proxy http://hath-egress-proxy.hath.svc:3128`. Its RPC client ignores the
flag (`src/rpc.rs` hardcodes `None` -> `.no_proxy()`), so the RPC channel stays
direct and the tracker still sees the home IP for the RPC channel, which is what
the client's registration needs.

Only cluster pods (10.244.0.0/16) are accepted — the proxy is a ClusterIP
service, no route from the LAN.
"""
import ipaddress
import os
import select
import socket
import sys
import threading
from urllib.parse import urlsplit

LISTEN = ("0.0.0.0", int(os.environ.get("PROXY_PORT", "3128")))
ALLOWED = ipaddress.ip_network(os.environ.get("PROXY_ALLOW_CIDR", "10.244.0.0/16"))
CONNECT_TIMEOUT = 10
HEAD_TIMEOUT = 30
IDLE_TIMEOUT = 60
MAX_HEAD = 65536


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def allowed(addr):
    try:
        return ipaddress.ip_address(addr).is_loopback or ipaddress.ip_address(addr) in ALLOWED
    except ValueError:
        return False


def recv_head(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            return None, b""
        buf += chunk
        if len(buf) > MAX_HEAD:
            raise ValueError("header exceeds %d bytes" % MAX_HEAD)
    head, rest = buf.split(b"\r\n\r\n", 1)
    return head, rest


def header_name(line):
    return line.split(b":", 1)[0].strip().lower()


def rebuild(first_line, headers, drop, add):
    kept = [first_line]
    kept.extend(h for h in headers if header_name(h) not in drop)
    kept.extend(add)
    return b"\r\n".join(kept) + b"\r\n\r\n"


def content_length(headers):
    for line in headers:
        if header_name(line) == b"content-length":
            try:
                return int(line.split(b":", 1)[1].strip())
            except ValueError:
                return 0
    return 0


def relay(a, b):
    """Copy bytes both ways until both sides have closed their write half."""
    peer = {a: b, b: a}
    readable = [a, b]
    while readable:
        ready, _, _ = select.select(readable, [], [], IDLE_TIMEOUT)
        if not ready:
            return
        for sock in ready:
            try:
                data = sock.recv(65536)
            except OSError:
                data = b""
            if data:
                try:
                    peer[sock].sendall(data)
                except OSError:
                    return
            else:
                readable.remove(sock)
                try:
                    peer[sock].shutdown(socket.SHUT_WR)
                except OSError:
                    pass


def send_error(client, code, reason):
    body = (reason + "\n").encode()
    client.sendall(
        b"HTTP/1.1 %d %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
        % (code, reason.encode(), len(body), body)
    )


def handle(client, addr):
    upstream = None
    try:
        client.settimeout(HEAD_TIMEOUT)
        head, rest = recv_head(client)
        if head is None:
            return
        lines = head.split(b"\r\n")
        try:
            method, target, version = lines[0].decode("latin-1").split()
        except ValueError:
            send_error(client, 400, "Bad Request")
            return

        if method == "CONNECT":
            url = urlsplit("http://" + target)
            if not url.hostname:
                send_error(client, 400, "Bad Request")
                return
            upstream = socket.create_connection((url.hostname, url.port or 443), timeout=CONNECT_TIMEOUT)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                upstream.sendall(rest)
            client.settimeout(IDLE_TIMEOUT)
            upstream.settimeout(IDLE_TIMEOUT)
            relay(client, upstream)
            return

        url = urlsplit(target)
        if url.scheme != "http" or not url.hostname:
            send_error(client, 400, "Bad Request")
            return
        path = url.path or "/"
        if url.query:
            path += "?" + url.query
        headers = lines[1:]
        body_len = content_length(headers)
        head = rebuild(
            b"%s %s %s" % (method.encode("latin-1"), path.encode("latin-1"), version.encode("latin-1")),
            headers,
            drop={b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive"},
            add=[b"Connection: close"],
        )
        upstream = socket.create_connection((url.hostname, url.port or 80), timeout=CONNECT_TIMEOUT)
        upstream.settimeout(IDLE_TIMEOUT)
        upstream.sendall(head)
        if rest:
            upstream.sendall(rest)
            body_len -= len(rest)
        while body_len > 0:
            chunk = client.recv(min(65536, body_len))
            if not chunk:
                break
            upstream.sendall(chunk)
            body_len -= len(chunk)

        resp_head, resp_rest = recv_head(upstream)
        if resp_head is None:
            send_error(client, 502, "Bad Gateway")
            return
        resp_lines = resp_head.split(b"\r\n")
        client.sendall(
            rebuild(
                resp_lines[0],
                resp_lines[1:],
                drop={b"connection", b"keep-alive", b"proxy-connection"},
                add=[b"Connection: close"],
            )
            + resp_rest
        )
        client.settimeout(IDLE_TIMEOUT)
        relay(client, upstream)
    except Exception as exc:  # noqa: BLE001 — one bad connection must not kill the listener
        log("proxy %s: %r" % (addr[0], exc))
        try:
            send_error(client, 502, "Bad Gateway")
        except OSError:
            pass
    finally:
        if upstream is not None:
            try:
                upstream.close()
            except OSError:
                pass
        try:
            client.close()
        except OSError:
            pass


def main():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(LISTEN)
    server.listen(128)
    log("hath egress proxy listening on %s:%d (allow %s)" % (LISTEN[0], LISTEN[1], ALLOWED))
    while True:
        client, addr = server.accept()
        if not allowed(addr[0]):
            log("refused %s" % addr[0])
            client.close()
            continue
        threading.Thread(target=handle, args=(client, addr), daemon=True).start()


if __name__ == "__main__":
    main()

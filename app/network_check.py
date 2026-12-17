"""Диагностика доступа: python -m app.network_check --ip 82.179.192.11.

Проверки не используют токен Telegram и не отключают проверку сертификатов.
"""

import argparse
import hashlib
import json
import socket
import ssl
from time import monotonic

import certifi
from curl_cffi import CurlHttpVersion, CurlOpt
from curl_cffi.requests import Session

HOST = "lk.ks.psuti.ru"
PATH = "/?mn=2&obj=174"


def raw_probe(ip, timeout, *, tls=True, tls12=False, http10=False, path=PATH):
    name = f"raw-{'https' if tls else 'http'}-{'1.0' if http10 else '1.1'}-{'tls12' if tls12 else 'auto'}"
    result = {"probe": name, "ip": ip, "path": path, "phase": "tcp"}
    started = monotonic()
    try:
        with socket.create_connection((ip, 443 if tls else 80), timeout=timeout) as tcp:
            connection = tcp
            try:
                if tls:
                    result["phase"] = "tls"
                    context = ssl.create_default_context(cafile=certifi.where())
                    context.set_alpn_protocols(["http/1.1"])
                    if tls12:
                        context.minimum_version = ssl.TLSVersion.TLSv1_2
                        context.maximum_version = ssl.TLSVersion.TLSv1_2
                    connection = context.wrap_socket(tcp, server_hostname=HOST)
                    result.update(
                        tls=connection.version(), alpn=connection.selected_alpn_protocol(),
                        certificate_sha256=hashlib.sha256(connection.getpeercert(binary_form=True)).hexdigest(),
                    )
                version = "1.0" if http10 else "1.1"
                request = (
                    f"GET {path} HTTP/{version}\r\nHost: {HOST}\r\n"
                    "User-Agent: Mozilla/5.0\r\nAccept: text/html\r\n"
                    "Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
                )
                result["phase"] = "send-http"
                connection.sendall(request.encode("ascii"))
                result["phase"] = "read-http"
                data = bytearray()
                deadline = started + timeout
                while len(data) < 512_000:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Probe deadline exceeded")
                    connection.settimeout(remaining)
                    chunk = connection.recv(8192)
                    if not chunk:
                        break
                    data.extend(chunk)
                result.update(
                    first_line=bytes(data).split(b"\r\n", 1)[0][:200].decode("utf-8", errors="replace"),
                    bytes=len(data),
                    schedule_found="Дисциплина, преподаватель".encode() in data,
                    phase="complete",
                )
            finally:
                if connection is not tcp:
                    connection.close()
    except (OSError, ssl.SSLError) as error:
        result.update(error=type(error).__name__, detail=str(error))
    result["seconds"] = round(monotonic() - started, 2)
    return result


def curl_probe(ip, timeout, profile):
    result = {"probe": f"curl-{profile}-http1.1", "ip": ip}
    started = monotonic()
    try:
        with Session(
            impersonate=profile, trust_env=False,
            curl_options={CurlOpt.RESOLVE: [f"{HOST}:443:{ip}"]},
        ) as session:
            response = session.get(
                f"https://{HOST}{PATH}", timeout=timeout,
                http_version=CurlHttpVersion.V1_1, allow_redirects=False,
            )
            result.update(
                status=response.status_code, bytes=len(response.content),
                schedule_found="Дисциплина, преподаватель" in response.text,
                location=response.headers.get("location"),
            )
    except Exception as error:
        result.update(error=type(error).__name__, detail=str(error))
    result["seconds"] = round(monotonic() - started, 2)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip", default="82.179.192.11")
    parser.add_argument("--timeout", type=float, default=8)
    parser.add_argument("--paths", action="store_true", help="Сравнить главную страницу, CSS и разные URL расписания")
    args = parser.parse_args()
    probes = (
        lambda: raw_probe(args.ip, args.timeout),
        lambda: raw_probe(args.ip, args.timeout, tls12=True),
        lambda: raw_probe(args.ip, args.timeout, tls12=True, http10=True),
        lambda: curl_probe(args.ip, args.timeout, "chrome"),
        lambda: curl_probe(args.ip, args.timeout, "firefox"),
        lambda: raw_probe(args.ip, args.timeout, tls=False),
    )
    if args.paths:
        probes = tuple(
            lambda path=path: raw_probe(args.ip, args.timeout, path=path)
            for path in ("/", "/?mn=2", "/index.php?mn=2&obj=174", "/lib/css/wv_20230927.css")
        )
    found = False
    for probe in probes:
        result = probe()
        found = found or result.get("schedule_found", False)
        print("SCHEDULE_PROBE " + json.dumps(result, ensure_ascii=False), flush=True)
    print(f"SCHEDULE_PROTOCOL_FOUND={found}", flush=True)


if __name__ == "__main__":
    main()

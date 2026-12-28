"""Exercise rendered DNS modules with loopback-only synthetic DNS answers."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

from test_dns import SETTINGS, render

http = build_opener(ProxyHandler({}))


def reply(sock, query, address, rd):
    packet, peer = sock.recvfrom(1500)
    end = packet.index(b"\0", 12) + 5
    question = packet[12:end]
    assert question == b"".join(bytes([len(part)]) + part.encode()
                                for part in query.rstrip(".").split(".")) + b"\0\0\1\0\1"
    assert bool(packet[2] & 1) == rd
    data = b""
    if address:
        data = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + socket.inet_aton(address)
    flags = 0x8180 if rd else 0x8400
    header = struct.pack("!HHHHH", flags if data else flags | 3, 1, int(bool(data)), 0, 0)
    sock.sendto(packet[:2] + header + question + data, peer)


def exercise(url, module, query, address, success):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        server.settimeout(7)
        target = "127.0.0.1:" + str(server.getsockname()[1])
        args = urlencode({"module": module, "target": target})
        if address == "offline":
            server.close()
        else:
            pool = ThreadPoolExecutor(max_workers=1)
            future = pool.submit(reply, server, query, address, module == "dns_external_a")
        try:
            with http.open(url + "/probe?" + args, timeout=9) as response:
                result = response.read().decode()
            if address != "offline":
                future.result()
            assert re.search(r"(?m)^probe_success " + str(success) + "$", result), result[:400]
            print("PASS", module, address or "NXDOMAIN", success)
        finally:
            if address != "offline":
                pool.shutdown()


def main(binary):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        render.render(root, SETTINGS)
        cfg = root / "blackbox.yml"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            bind = "127.0.0.1:" + str(sock.getsockname()[1])
        url = "http://" + bind
        proc = subprocess.Popen([binary, "--config.file=" + str(cfg), "--web.listen-address=" + bind])
        try:
            for _ in range(60):
                if proc.poll() is not None:
                    raise RuntimeError("Blackbox failed to start")
                try:
                    with http.open(url + "/-/healthy", timeout=1):
                        break
                except OSError:
                    time.sleep(.1)
            for key, module, ip in [("internal_name", "dns_internal_a", "192.0.2.41"),
                                    ("external_name", "dns_external_a", "203.0.113.8")]:
                query = SETTINGS["dns"][key]
                exercise(url, module, query, ip, 1)
                exercise(url, module, query, None, 0)
                if key == "internal_name":
                    exercise(url, module, query, "192.0.2.42", 0)
                exercise(url, module, query, "offline", 0)
                exercise(url, module, query, ip, 1)
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    main(sys.argv[1])

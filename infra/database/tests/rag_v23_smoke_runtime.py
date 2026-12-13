"""Process and network setup for the disposable v2.3 smoke."""
import asyncio
import re
import signal
import socket
import subprocess
import sys
from contextlib import contextmanager

HOST = "127.0.0.1"


class StopRequested(Exception):
    pass


class Termination:
    signum = None

    def request(self, signum, _frame):
        # Raising here could interrupt an acquisition before its owner registers cleanup.
        if self.signum is None:
            self.signum = signum

    def check(self):
        if self.signum is not None:
            raise StopRequested(self.signum)

    async def run(self, coroutine):
        task = asyncio.create_task(coroutine)
        try:
            while not task.done():
                self.check()
                await asyncio.wait({task}, timeout=0.05)
            return task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@contextmanager
def termination_signals():
    termination = Termination()
    previous = {sig: signal.signal(sig, termination.request) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield termination
        termination.check()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@contextmanager
def postgres(config, artifacts, env, check_stop):
    pgdata = artifacts / "pg"
    pg_env = env.copy()
    if config.pg_library:
        pg_env.update(DYLD_LIBRARY_PATH=str(config.pg_library), LD_LIBRARY_PATH=str(config.pg_library))
    with (artifacts / "postgres-commands.log").open("w") as log:
        def pg(tool, *args, capture=False):
            return subprocess.run([str(config.pg_bin / tool), *map(str, args)], env=pg_env, check=True,
                                  stdout=subprocess.PIPE if capture else log, stderr=log, text=True,
                                  cwd=artifacts, start_new_session=True, timeout=60).stdout

        try:
            pg("initdb", "-D", pgdata, "-U", "postgres", "--auth-local=reject", "--auth-host=trust", "--no-locale", "-E", "UTF8")
            system_id = re.search(r"Database system identifier:\s+(\d+)", pg("pg_controldata", pgdata, capture=True))[1]
            with socket.socket() as listener:
                listener.bind((HOST, 0))
                port = listener.getsockname()[1]
            check_stop()
            pg("pg_ctl", "-D", pgdata, "-l", artifacts / "postgres.log", "-o",
               f"-p {port} -k '' -c listen_addresses={HOST} -c shared_preload_libraries=pg_textsearch", "-w", "start")
            yield port, system_id
        finally:
            if (pgdata / "postmaster.pid").exists():
                pg("pg_ctl", "-D", pgdata, "-m", "fast", "-w", "stop")


def install_network_guard(ports, violations):
    def check(event, args):
        if event == "socket.getaddrinfo":
            host, port = args[:2]
            permitted = host == HOST and port in ports
        elif event in ("socket.connect", "socket.sendto"):
            address = args[1]
            permitted = isinstance(address, tuple) and address[0] == HOST and address[1] in ports
        elif event in ("socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"):
            address = args[0]
            permitted = (address[0] if isinstance(address, tuple) else address) == HOST
        else:
            return
        if not permitted:
            with violations.open("a") as log:
                log.write(f"{event}: destination outside this smoke run\n")
            raise PermissionError("network destination outside this smoke run")

    sys.addaudithook(check)

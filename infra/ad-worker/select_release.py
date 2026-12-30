"""Offline release selector for APP01 preflight only. No Docker, PKI or directory changes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from ad_worker.candidate import check_inventory
from ad_worker.transport import context


def manifest(root, version):
    if not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version):
        raise ValueError("independent manifest digest required")
    folder = root / version
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("invalid version folder")
    def read(path, limit):
        meta = path.lstat()
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > limit or meta.st_mode & 0o022:
            raise ValueError("unsafe input")
        return path.read_bytes()
    raw = read(folder / "manifest.json", 1024)
    if hashlib.sha256(raw).hexdigest() != version:
        raise ValueError("manifest changed")
    item = json.loads(raw)
    if set(item) != {"inventory", "bundle"} or any(
        not isinstance(x, str) or not re.fullmatch("[a-f0-9]{64}", x) for x in item.values()
    ):
        raise ValueError("bad manifest")
    for part, file in (("trust", "bundle.pem"), ("inventory", "routes.json")):
        directory = folder / part
        if directory.is_symlink() or set(directory.iterdir()) != {directory / file}:
            raise ValueError("unexpected projection")
    routes = read(folder / "inventory/routes.json", 32768)
    check_inventory(routes, item["inventory"])
    bundle = folder / "trust/bundle.pem"
    read(bundle, 1024 * 1024)
    context(bundle, item["bundle"])
    return item


def select(root, mode, old, new, *, approved=""):
    import fcntl
    if not root.is_absolute() or root.resolve() != root or root.stat().st_mode & 0o022:
        raise ValueError("private absolute staging path required")
    if mode not in ("plan", "apply", "rollback") or old == new:
        raise ValueError("bad transition")
    if mode != "plan" and approved != f"{mode}:{old}:{new}":
        raise ValueError("separate approval required")
    # The selector file is consumed by a separate operator, never sourced as shell.
    target = root / "selected.json"
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.is_symlink():
            raise ValueError("invalid selector")
        current = json.loads(target.read_bytes()) if target.exists() else {"current": "none"}
        if current["current"] != old:
            raise ValueError("unexpected active version")
        if mode == "rollback" and current.get("previous") != new:
            raise ValueError("not the prior release")
        if new == "none":
            if mode != "rollback":
                raise ValueError("disable only by rollback")
            item = {}
        else:
            item = manifest(root, new)
        if mode == "plan":
            return
        with tempfile.NamedTemporaryFile(dir=root, mode="w", delete=False) as stream:
            json.dump(dict(current=new, previous=old, **item), stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, target)
        os.fsync(lock)
    finally:
        os.close(lock)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("mode", choices=("plan", "apply", "rollback"))
    parser.add_argument("old")
    parser.add_argument("new")
    parser.add_argument("--approved", default="")
    select(**vars(parser.parse_args()))
    print("Preflight selection checked. No service started.")

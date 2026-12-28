"""Offline static checks for changed source documents and infrastructure inputs."""

from pathlib import Path
import re
import subprocess


def kind(name):
    path = Path(name)
    if name.startswith("infra/rehearsal/first_admin/") and name.endswith(".py"):
        return "first_admin"
    if path.suffix.lower() in {".md", ".adoc", ".rst"}:
        return "docs"
    if name.endswith((".tf", ".tfvars")):
        return "terraform"
    if {"ansible", "ansible-vm"}.intersection(path.parts) and name.endswith((".yaml", ".yml")):
        return "ansible"
    return None


def verify(paths):
    counts = {}
    for name in paths:
        check = kind(name)
        if not check:
            continue
        path = Path(name)
        # Never traverse a symlink from a submitted checkout.
        if path.is_symlink() or any(p.is_symlink() for p in path.parents):
            raise ValueError("Expected an ordinary source path")
        if not path.exists():  # deleted or moved away
            continue
        data = path.read_bytes()
        text = data.decode("utf-8-sig")
        if "\0" in text or re.search(r"^(?:<<<<<<< |>>>>>>> |<<<<<<<$|>>>>>>>$)", text, re.M):
            raise ValueError(f"Binary input or unresolved merge in {name!r}")
        if check == "first_admin":
            # The actual exercise needs a disposable LOCAL database. Never import it here.
            compile(text, name, "exec")
        elif check == "terraform":
            # Read stdin only. No provider initialization, state access or plan.
            subprocess.run(["terraform", "fmt", "-check", "-"], input=data, check=True)
        elif check == "ansible":
            # Parse YAML without constructing objects, templating or running playbooks.
            subprocess.run(["ruby", "-rpsych", "-e", "Psych.parse_stream(STDIN.read)"],
                           input=data, check=True)
        counts[check] = counts.get(check, 0) + 1
    print("Static inputs checked:", counts)

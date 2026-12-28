"""Offline static checks for changed source documents and infrastructure inputs."""

from pathlib import Path
import re
import subprocess


def kind(name):
    path = Path(name)
    if path.suffix.lower() in {".ps1", ".psm1", ".psd1"}:
        return "powershell"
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
        elif check == "powershell":
            # Parse untrusted source as data. Do not import modules or execute bootstrap scripts.
            parser = (
                "$ErrorActionPreference='Stop'; $tokens=$null; $errors=$null; "
                "$null=[System.Management.Automation.Language.Parser]::ParseInput("
                "[Console]::In.ReadToEnd(),[ref]$tokens,[ref]$errors); "
                "if ($errors.Count) { throw 'PowerShell syntax error' }"
            )
            print(f"Parsing {name!r}")
            subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", parser],
                           input=text.encode("utf-8"), check=True)
        elif check == "terraform":
            # Read stdin only. No provider initialization, state access or plan.
            subprocess.run(["terraform", "fmt", "-check", "-"], input=data, check=True)
        elif check == "ansible":
            # Parse YAML without constructing objects, templating or running playbooks.
            subprocess.run(["ruby", "-rpsych", "-e", "Psych.parse_stream(STDIN.read)"],
                           input=data, check=True)
        counts[check] = counts.get(check, 0) + 1
    print("Static inputs checked:", counts)
    if any(p.startswith("infra/winrm/") or p == ".github/workflows/winrm-ci.yml" for p in paths):
        # This is the local AST/fixture test only. Never run the WinRM bootstrap.
        script = Path("infra/winrm/Test-DcTransportChecks.ps1")
        rollback = script.with_name("Test-DcRollback.ps1")
        windows = Path(".github/workflows/winrm-ci.yml")
        for source in (script, rollback, windows):
            if not source.is_file() or source.is_symlink() or any(p.is_symlink() for p in source.parents):
                raise ValueError(f"Missing offline WinRM contract: {source}")
        # The Windows workflow owns the actual 5.1/Core matrix and analyzer.
        workflow = windows.read_text(encoding="utf-8")
        if not all(marker in workflow for marker in ("windows-", "shell: powershell", "shell: pwsh",
                                                      "PSScriptAnalyzer", script.name, rollback.name)):
            raise ValueError("Windows compatibility checks incomplete")
        subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", str(script)], check=True)

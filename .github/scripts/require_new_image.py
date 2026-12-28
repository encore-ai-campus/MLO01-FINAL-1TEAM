"""Do not overwrite an existing commit tag, even on a rerun or manual WEB dispatch."""

import os
import re
import subprocess
import sys


def require_new(image, sha):
    if not re.fullmatch(r"ghcr.io/encore-ai-campus/mlo01-final-1team/(rag-api|upmutok-web|upmutok-pipe)", image):
        raise ValueError("Unexpected release repository")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Expected the protected dev commit")
    tag = f"{image}:sha-{sha}"
    probe = subprocess.run(["docker", "manifest", "inspect", tag], text=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=45)
    if not probe.returncode:
        raise RuntimeError(f"{tag} already exists. Verify the original signed publication before proceeding.")
    # A denied, timed out or ambiguous lookup is not evidence of an absent tag.
    if probe.stderr.strip() not in {
        f"no such manifest: {tag}", "manifest unknown", "manifest unknown: manifest unknown",
    }:
        raise RuntimeError("GHCR did not confirm a missing manifest. Publication held.")


if __name__ == "__main__":
    require_new(sys.argv[1], os.environ["GITHUB_SHA"])

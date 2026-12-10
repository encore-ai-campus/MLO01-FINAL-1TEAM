"""Validate a mounted pack or install it into the explicitly named v2.3 database."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import asyncpg

from rag_pipeline.pack_input import load_pack
from rag_shared.embed_tokens import EMBED_MAX_TOKENS, KURE_V3_TOKENIZER_SHA256, load_verified_tokenizer


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="validate local files without opening network clients")
    mode.add_argument("--apply", action="store_true", help="install the same validated bytes into the named target")
    parser.add_argument("--pack-dir", type=Path, default=Path(os.environ.get("RAG_PACK_DIR", "/packs")))
    args = parser.parse_args(argv)
    try:
        cap = int(os.environ.get("RAG_PACK_MAX_TOKENS", EMBED_MAX_TOKENS))
        if not 0 < cap <= EMBED_MAX_TOKENS:
            raise ValueError("invalid embedding limit")
        tokenizer_path = os.environ.get("RAG_PACK_TOKENIZER_PATH")
        tokenizer = (load_verified_tokenizer(tokenizer_path, os.environ.get("RAG_PACK_TOKENIZER_SHA256",
                                                                           KURE_V3_TOKENIZER_SHA256))
                     if tokenizer_path else None)
        pack = load_pack(args.pack_dir, tokenizer=tokenizer, max_tokens=cap)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        print(f"Pack validation failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    if args.check:
        print(json.dumps({"kind": pack.manifest.kind, "sha256": pack.sha256, "concepts": len(pack.concepts),
                          "law_versions": len(pack.laws), "law_chunks": sum(map(len, (pack.chunks or {}).values()))}))
        return 0
    from rag_pipeline.pack_store import InstallError, apply_from_env
    try:
        print(json.dumps(asyncio.run(apply_from_env(pack, tokenizer, cap))))
    except InstallError as exc:
        print(f"Pack install rejected: {exc}", file=sys.stderr)
        return 1
    except (asyncpg.PostgresError, OSError, ValueError) as exc:
        print(f"Pack install failed ({type(exc).__name__}, SQLSTATE={getattr(exc, 'sqlstate', None)})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

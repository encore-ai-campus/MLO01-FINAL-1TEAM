"""Validate a mounted pack or install it into the explicitly named v2.3 database."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import asyncpg

from rag_pipeline.pack_input import PackRejected, load_pack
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
        expected = os.environ.get("RAG_PACK_TOKENIZER_SHA256", KURE_V3_TOKENIZER_SHA256)
        tokenizer = load_verified_tokenizer(tokenizer_path, expected) if tokenizer_path else None
        pack = load_pack(args.pack_dir, tokenizer=tokenizer, max_tokens=cap, tokenizer_sha256=expected)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        reason = f": {exc}" if isinstance(exc, PackRejected) else ""  # 다른 예외의 글에는 팩의 내용이 들 수 있음
        print(f"Pack validation failed ({type(exc).__name__}){reason}", file=sys.stderr)
        return 1
    if args.check:
        law_chunks = sum(map(len, (pack.chunks or {}).values()))
        print(json.dumps({"kind": pack.manifest.kind, "sha256": pack.sha256, "documents": len(pack.docs), "chunks": sum(len(d.chunks) for d in pack.docs),
                          "concepts": len(pack.concepts), "law_versions": len(pack.laws), "law_chunks": law_chunks, "vectors": len(pack.vectors or ())}))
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

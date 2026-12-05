# External pack installation

The APP Dockerfile builds one image for the ordinary API and the one-shot pack importer. Unzip the delivered pack on the host. Put `manifest.json` at the root and use the matching [ontology example](pack-examples/ontology.manifest.example.json) or [law example](pack-examples/law.manifest.example.json). Replace each SHA placeholder with the SHA-256 of the unchanged file listed in the incoming checksum manifest. The names in the examples show the delivery's relative paths.

Set `RAG_IMAGE` and `RAG_PACK_DIR` in the shell or an explicit Compose environment file. For a law pack, place the verified KURE-v3 tokenizer at a separate path under the host pack directory and set `RAG_PACK_TOKENIZER_PATH` to its container path, for example `/packs/tokenizer.json`. The tokenizer has its own SHA and is not part of the pack data fingerprint.

```sh
docker build -f infra/app/Dockerfile -t "$RAG_IMAGE" .
docker compose -f infra/app/compose.pack.yml run --rm pack-import --check
```

The check command reads the same file bytes for SHA verification and parsing. It uses the local tokenizer for law chunks. The pack directory is mounted read-only and a missing host path fails. Neither the normal APP configuration nor a database connection is required for the check. The image runs as UID 10001; arrange host read permission for that UID.

Direct invocation uses the same entry point, for example `PYTHONPATH=apps python -m rag_pipeline.install_pack --check --pack-dir "$RAG_PACK_DIR"`.

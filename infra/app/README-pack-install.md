# External pack installation

The APP Dockerfile builds one image for the ordinary API and the one-shot pack importer. Unzip the delivered pack on the host. Put `manifest.json` at the root and use the matching [ontology example](pack-examples/ontology.manifest.example.json) or [law example](pack-examples/law.manifest.example.json). Replace each SHA placeholder with the SHA-256 of the unchanged file listed in the incoming checksum manifest. The names in the examples show the delivery's relative paths.

Set `RAG_IMAGE` and `RAG_PACK_DIR` in the shell or an explicit Compose environment file. For a law pack, place the verified KURE-v3 tokenizer at a separate path under the host pack directory and set `RAG_PACK_TOKENIZER_PATH` to its container path, for example `/packs/tokenizer.json`. The tokenizer has its own SHA and is not part of the pack data fingerprint.

```sh
docker build -f infra/app/Dockerfile -t "$RAG_IMAGE" .
docker compose -f infra/app/compose.pack.yml run --rm pack-import --check
```

The check command reads the same file bytes for SHA verification and parsing. It uses the local tokenizer for law chunks. The pack directory is mounted read-only and a missing host path fails. Neither the normal APP configuration nor a database connection is required for the check. The image runs as UID 10001; arrange host read permission for that UID.

Direct invocation uses the same entry point, for example `PYTHONPATH=apps python -m rag_pipeline.install_pack --check --pack-dir "$RAG_PACK_DIR"`.

## Add to a prepared database

Use a `postgresql://rag_pipeline@…/<database>` URL in `RAG_PACK_DATABASE_URL` and name the same database in `RAG_PACK_TARGET_DATABASE`. Provide any credentials through the deployment environment. For new law versions set `RAG_PACK_EMBED_BASE_URL` to the approved KURE endpoint and configure `RAG_PACK_EMBED_MODEL`, `RAG_PACK_EMBED_API_KEY` and `RAG_PACK_EMBED_SLOTS` to match the embedding runtime and the worker's shared budget.

```sh
docker compose -f infra/app/compose.pack.yml run --rm pack-import --apply
```

The installer verifies the v2.3 tables, column privileges, and login/effective role before its first write. Initial dictionary injection and installs that leave index values equal can use the base pack privileges. Source validation uses the worker's document row-lock privileges. The installer checks `UPDATE` on `chunk(tsv, concept_ids, applied_dict_version)` when document tokens or concept tags change. When dictionary changes alter existing law search tokens, the installer checks `UPDATE` on `law_chunk(tsv)` for those index updates. Check the relevant effective grants with the DBA before applying a pack that requires retagging. Roll out the corresponding publisher and restore worker code before applying a dictionary pack.

Use the law snapshot as a one-time bootstrap. The pipeline design sources later law revisions from the Ministry of Government Legislation API's incremental synchronization.

A completed pack with the same ID, version and digest is skipped. After interruption, rerun the same files. A different hash under the same identity is rejected, and a law version and its chunks commit together. The lock serializes pack installers on the same database; publisher and restore transactions take the dictionary lock before document rows. Review the returned status and existing install history for completion.

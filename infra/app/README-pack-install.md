# External pack installation

The APP Dockerfile builds one image for the ordinary API and the one-shot pack importer. Unzip the delivered pack on the host. Put `manifest.json` at the root and use the matching [ontology example](pack-examples/ontology.manifest.example.json) or [law example](pack-examples/law.manifest.example.json). Replace each SHA placeholder with the SHA-256 of the unchanged file listed in the incoming checksum manifest. The names in the examples show the delivery's relative paths.

Set `RAG_IMAGE` and `RAG_PACK_DIR` in the shell or an explicit Compose environment file. A law pack is checked with the KURE-v3 tokenizer inside the image; `RAG_PACK_TOKENIZER_PATH` replaces its path. The pack folder may hold only `manifest.json` and the files listed there: a tokenizer, a hidden file or an extra folder in it is rejected.

```sh
docker build -f infra/app/Dockerfile -t "$RAG_IMAGE" .
docker compose -f infra/app/compose.pack.yml run --rm pack-import --check
```

The check command reads the same file bytes for SHA verification and parsing. It uses the local tokenizer for law chunks. The pack directory is mounted read-only and a missing host path fails. Neither the normal APP configuration nor a database connection is required for the check. The image runs as UID 10001; arrange host read permission for that UID.

Direct invocation uses the same entry point, for example `PYTHONPATH=apps python -m rag_pipeline.install_pack --check --pack-dir "$RAG_PACK_DIR"`.

## One image per pack

`Dockerfile.pack` puts one pack folder on top of the APP image. The container installs that pack and exits, so the host needs neither the pack files nor the tokenizer. The build context is the pack folder itself. The build runs `--check` and stops when the folder holds a file that the manifest does not list. Build a separate image for each pack from the same file.

```sh
docker build -f infra/app/Dockerfile.pack --build-arg APP_IMAGE="$RAG_IMAGE" -t "$RAG_PACK_IMAGE" "$RAG_PACK_DIR"
docker run --rm -e RAG_PACK_DATABASE_URL -e RAG_PACK_TARGET_DATABASE -e RAG_PACK_EMBED_BASE_URL -e RAG_PACK_EMBED_MODEL "$RAG_PACK_IMAGE"
```

Append `--check` to verify the files without a database. The exit code is 0 when the pack is installed or was installed before, and 1 when it is rejected; standard error names the reason. The same folder also installs without Docker: `PYTHONPATH=apps python -m rag_pipeline.install_pack --apply --pack-dir "$RAG_PACK_DIR"`.

## Packs that carry their embeddings

A law pack may list one more file with its vectors and describe them in the manifest's `vectors` entry (see the [law example](pack-examples/law-vectors.manifest.example.json)). The file holds 16-bit little-endian floats, 1,024 per chunk, in the order of the chunk file. `input_sha256` is the SHA-256 of the concatenated 32-byte SHA-256 digests of the texts that were embedded (`embed_text`), in the same order; the installer computes it again from the chunk file and rejects vectors that belong to other texts. A pack without the entry installs as before and its chunks are embedded during the installation.

| `RAG_PACK_EMBED_BASE_URL` | What the installer does | `vectors` in the result |
|---|---|---|
| set, and the server returns the same vectors | embeds four chunks, compares them, uses the pack's vectors | `pack` |
| set, and the server returns other vectors | embeds every chunk again | `computed (pack vectors differ …)` |
| not set | uses the pack's vectors | `pack (not compared: no embedding server)` |

Search compares questions with these vectors, so the question must be embedded by the same model. Set the address whenever the server can be reached. If the installation stops at a comparison error, start the embedding server and run the same command again.

`scripts/build_law_pack.py` writes such a law pack from a database that the law synchronization has filled. Keep pack data out of the repository.

## Add to a prepared database

Use a `postgresql://rag_pipeline@…/<database>` URL in `RAG_PACK_DATABASE_URL` and name the same database in `RAG_PACK_TARGET_DATABASE`. Provide any credentials through the deployment environment. For new law versions without vectors in the pack set `RAG_PACK_EMBED_BASE_URL` to the approved KURE endpoint and configure `RAG_PACK_EMBED_MODEL`, `RAG_PACK_EMBED_API_KEY` and `RAG_PACK_EMBED_SLOTS` to match the embedding runtime and the worker's shared budget.

```sh
docker compose -f infra/app/compose.pack.yml run --rm pack-import --apply
```

The installer verifies the v2.3 tables, column privileges, and login/effective role before its first write. Initial dictionary injection and installs that leave index values equal can use the base pack privileges. Source validation uses the worker's document row-lock privileges. The installer checks `UPDATE` on `chunk(tsv, concept_ids, applied_dict_version)` when document tokens or concept tags change. When dictionary changes alter existing law search tokens, the installer checks `UPDATE` on `law_chunk(tsv)` for those index updates. Check the relevant effective grants with the DBA before applying a pack that requires retagging. Roll out the corresponding publisher and restore worker code before applying a dictionary pack.

Use the law pack as a one-time bootstrap. The daily job `law_sync` receives later revisions from the Ministry of Government Legislation. It does nothing while a law pack is unfinished and fails that day, so finish an interrupted installation with the same command.

A completed pack with the same ID, version and digest is skipped. After interruption, rerun the same files. A different hash under the same identity is rejected, and a law version and its chunks commit together. The lock serializes pack installers on the same database; publisher and restore transactions take the dictionary lock before document rows. Review the returned status and existing install history for completion.

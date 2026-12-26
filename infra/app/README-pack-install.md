# External pack installation

The APP Dockerfile builds one image for the ordinary API and the one-shot pack importer. Unzip the delivered pack on the host. Put `manifest.json` at the root and use the matching [knowledge example](pack-examples/knowledge.manifest.example.json), [terms-only example](pack-examples/terms.manifest.example.json) or [law example](pack-examples/law.manifest.example.json). Replace each SHA placeholder with the SHA-256 of the unchanged file listed in the incoming checksum manifest. The names in the examples show the delivery's relative paths.

Set `RAG_IMAGE` and `RAG_PACK_DIR` in the shell or an explicit Compose environment file. A pack with chunks is checked with the KURE-v3 tokenizer inside the image; `RAG_PACK_TOKENIZER_PATH` replaces its path. The pack folder may hold only `manifest.json` and the files listed there: a tokenizer, a hidden file or an extra folder in it is rejected.

```sh
docker build -f infra/app/Dockerfile -t "$RAG_IMAGE" .
docker compose -f infra/app/compose.pack.yml run --rm pack-import --check
```

The check command reads the same file bytes for SHA verification and parsing. It uses the local tokenizer for the chunks. A broken or missing file is named in the error. The pack directory is mounted read-only and a missing host path fails. Neither the normal APP configuration nor a database connection is required for the check. The image runs as UID 10001; arrange host read permission for that UID.

Direct invocation uses the same entry point, for example `PYTHONPATH=apps python -m rag_pipeline.install_pack --check --pack-dir "$RAG_PACK_DIR"`.

## Kinds and order

| Pack | `kind` | Holds | Install |
|---|---|---|---|
| Common | `knowledge` | standard templates, public references, common terms | first |
| Domain (`it_service`, `ecommerce`) | `knowledge` | the same for one industry | after the common pack |
| Law | `law` | laws and administrative rules | any time |

`requires` in the manifest lists the packs that must be installed first. The installer reads the install history (`data_sync_log`) and stops before the first write when one is missing.

A knowledge pack lists `documents.jsonl` with `chunks.jsonl`, `ontology_concepts_v2.yaml`, or all three. Each line of `documents.jsonl` holds one current document with its header; the installer computes the content hash and the version ID again, splits the document again and compares the chunks. **Company policies and onboarding guides never belong in a pack.** The builder and the installer refuse every document that is not a `standard_template` or `benchmark_reference` with `source_tier` 2, or whose number starts with a prefix that uploads give to company policies. Upload those documents after the packs are installed.

Documents of the domain packs appear in search when the matching business pack is active.

## One image per pack

`Dockerfile.pack` puts one pack folder on top of the APP image. The container installs that pack and exits, so the host needs neither the pack files nor the tokenizer. The build context is the pack folder itself. The build runs `--check` and stops when the folder holds a file that the manifest does not list. Build a separate image for each pack from the same file. Build the packs again, and their images, with every release that changes how documents are split.

```sh
docker build -f infra/app/Dockerfile.pack --build-arg APP_IMAGE="$RAG_IMAGE" -t "$RAG_PACK_IMAGE" "$RAG_PACK_DIR"
docker run --rm -e RAG_PACK_DATABASE_URL -e RAG_PACK_TARGET_DATABASE -e RAG_PACK_EMBED_BASE_URL -e RAG_PACK_EMBED_MODEL \
  -e RAG_PACK_DEPT_MAP -e GRAPH_BACKEND -e AGE_GRAPH_NAME "$RAG_PACK_IMAGE"
```

Append `--check` to verify the files without a database. The exit code is 0 when the pack is installed or was installed before, and 1 when it is rejected; standard error names the reason. The same folder also installs without Docker: `PYTHONPATH=apps python -m rag_pipeline.install_pack --apply --pack-dir "$RAG_PACK_DIR"`.

## Packs that carry their embeddings

A pack with chunks may list one more file with its vectors and describe them in the manifest's `vectors` entry (see the [law example](pack-examples/law-vectors.manifest.example.json)). The file holds 16-bit little-endian floats, 1,024 per chunk, in the order of the chunk file. `input_sha256` is the SHA-256 of the concatenated 32-byte SHA-256 digests of the texts that were embedded (`embed_text`), in the same order; the installer computes it again from the chunk file and rejects vectors that belong to other texts. A pack without the entry installs as before and its chunks are embedded during the installation.

| `RAG_PACK_EMBED_BASE_URL` | What the installer does | `vectors` in the result |
|---|---|---|
| set, and the server returns the same vectors | embeds four chunks, compares them, uses the pack's vectors | `pack` |
| set, and the server runs another model than the reference file | stops before the first write | none: `Pack install rejected` |
| set, the server matches your own reference file but not the pack's vectors | embeds every chunk again | `computed (pack vectors differ …)` |
| not set | uses the pack's vectors | `pack (not compared: no embedding server)` |

The installer first embeds two fixed sentences and compares them with a reference file, which holds the vectors of KURE-v3 by default. A company that runs another model makes its own reference file in the form of `apps/rag_shared/embed_reference.json`, with the vectors its server returns, and points `RAG_PACK_EMBED_REFERENCE_PATH` to it. The path is read inside the container, so mount the file outside `/packs`: add `-v "$PWD/embed_reference.json:/reference.json:ro" -e RAG_PACK_EMBED_REFERENCE_PATH=/reference.json` to the `run` command. The worker and the API take the same file through `EMBED_REFERENCE_PATH`.

Search compares questions with these vectors, so the question must be embedded by the same model. Set the address whenever the server can be reached. If the installation stops at a comparison error, start the embedding server and run the same command again. An interrupted installation continues with the source of vectors it began with, unless it had not put anything in yet; the installer stops when the settings would switch it.

`scripts/build_law_pack.py` writes such a law pack from a database that the law synchronization has filled. `scripts/build_knowledge_packs.py` writes the common and domain packs from the refined documents and the dictionary. It stops when the embedding server runs another model than the reference file. Pack folders and pack images never go to the git repository or to its image registry (GitHub Packages); deliver them to the company directly. Both scripts refuse to write inside a git repository.

## Add to a prepared database

Use a `postgresql://rag_pipeline@…/<database>` URL in `RAG_PACK_DATABASE_URL` and name the same database in `RAG_PACK_TARGET_DATABASE`. Provide any credentials through the deployment environment. For a pack without vectors set `RAG_PACK_EMBED_BASE_URL` to the approved KURE endpoint and configure `RAG_PACK_EMBED_MODEL`, `RAG_PACK_EMBED_API_KEY` and `RAG_PACK_EMBED_SLOTS` to match the embedding runtime and the worker's shared budget.

```sh
docker compose -f infra/app/compose.pack.yml run --rm pack-import --apply
```

| Setting | Use |
|---|---|
| `RAG_PACK_DEPT_MAP` | JSON object from the pack's department codes to the company's, for example `{"ENG": "DEV", "CX": "CS"}`. It applies to the owner and reader departments of documents and terms, not to text inside documents. Codes that the company does not have stop the installation and are listed. An installation is refused when it would send a department to another place than the most recent installation did while that place is still active; the message names the department and both places. You may add departments that earlier packs did not use, and send a department elsewhere once the earlier place is closed. An interrupted installation must be finished with the map it began with, unless it had not put anything in yet. `unused_departments` in the result lists departments of the map that this pack does not use; check them for typing errors. `installed_dept_map` shows the map of a completed installation when the present one differs. A pack that is already installed is skipped, whatever the map says. |
| `GRAPH_BACKEND`, `AGE_GRAPH_NAME` | The values of the document worker. With `age` the links between documents are also written to the graph. |

The installer verifies the v2.3 tables, column privileges, and login/effective role before its first write. A pack with terms always needs the retagging privileges, `UPDATE` on `chunk(tsv, concept_ids, applied_dict_version)` and on `law_chunk(tsv)`, because its terms change the search index of installed documents and laws. The installer checks them before its first write. Source validation uses the worker's document row-lock privileges. Check the relevant effective grants with the DBA before applying a pack with terms. Roll out the corresponding publisher and restore worker code before applying a dictionary pack.

## What the company already has

The installer adds and never replaces. The result line counts what it left alone.

| Result | Meaning |
|---|---|
| `skipped_documents` | documents whose number already exists |
| `other_documents` | numbers among them that belong to a different document the company uploaded, or to an upload in progress. The pack makes no link to these numbers. If that upload fails, the pack's document is missing: add it from the pack folder by upload |
| `revoked_links` | links that this installation had already made to a number before the company took it, turned off again: the number and how many. Links that were there before the installation stay |
| `skipped_terms` | terms whose ID exists or whose wording an active term with the same readers already uses |
| `overlapping_terms` | IDs of the terms skipped because of their wording |
| `restricted_terms` | how many terms went in switched off or narrowed because the company had closed or narrowed their source document |

Documents that an earlier pack or the development seed script put in are skipped, and links to them are made, also when the company has uploaded a newer version of them. A term whose source document the company has unpublished, narrowed or graded A goes in switched off or narrowed in the same way, and follows that document afterwards.

After the installation the documents and terms belong to the company: revise, unpublish or replace them in the ordinary screens. Uploads may continue during an installation. Publishing and dictionary edits wait while the terms are written: a few seconds for the common pack, about half a minute for a domain pack whose terms occur in many installed documents. Installing the common pack takes about ten minutes, most of it for indexing the text.

## Law packs

Use the law pack as a one-time bootstrap. The daily job `law_sync` receives later revisions from the Ministry of Government Legislation. It does nothing while a law pack is unfinished and fails that day, so finish an interrupted installation with the same command.

A database that holds an older law pack (`LAW-API-<serial>-P01` numbers) takes the new law pack first and then one run of `law_sync`. That run turns the old rows off, and the next purge job removes their chunks. A law pack cannot be installed into a database where `law_sync` has already stored the same laws under the new numbers; that database needs no pack.

## Repeat and resume

A completed pack with the same ID, version and digest is skipped. After interruption, rerun the same files. A different hash under the same identity is rejected, and a law version and its chunks commit together. The lock serializes pack installers on the same database; publisher and restore transactions take the dictionary lock before document rows. Review the returned status and existing install history for completion.

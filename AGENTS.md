# Engine

- No indicator, unit or domain name in core code. They belong to domain packs.
- Every observation keeps its source location and its original text. If a value is missing, write no row.
- Never overwrite or merge conflicting observations.
- Every task is idempotent, because delivery is at least once.
- Document content is hostile: to parsers and to language models.
- Filter by access level inside the query, before results or model context exist.
- Do not fetch URLs found in documents or metadata.
- Do not use PyMuPDF (AGPL); see technology (`docs/technology.md` in the `nuruiq` repository).

## Working here

- Run `sh scripts/test.sh` before you finish. It needs only Docker.
- `jobs.py` decides about state, always in the database. Do not keep state in Redis or in messages.
- A worker may finish only the attempt it claimed. Keep the attempt number in every update.
- Raise `ExtractionError` when the file is at fault, and let everything else be retried.
- Extraction never guesses silently. Keep the value as written, record a warning, and set `needs_review` if the reading could be wrong.
- `tests/fixtures/signature_vector.json` is identical in the CMS repository. Change both, with the contract.
- `tests/fixtures/reader_vector.json` too.
- Whatever the portal asks goes through `may_read()` or `may_find()` in `readers.py`. Without a pass from the CMS, only public documents exist.
- A model gets only passages that came through `may_find()`, and nothing that it writes is ever shown. An answer is in the words of the document.
- Ask the unseen questions of `evaluation/answers` only once for a version of the code. To improve it, use the building ones; then new unseen ones are needed.
- Never delete a `document` row: its `removed_revision_id` keeps a late request from bringing back what was withdrawn.
- Add and delete stored files only through `FileStore`, inside the transaction that changes the versions. Its lock keeps a file from being deleted while a new version arrives.
- Whoever changes what a search can find calls `note_change()` in the same transaction. Without it, a restricted document could stay in the results.
- Only the holder of the lock in `search_index.py` writes to OpenSearch.
- Error details reach the CMS. No stack traces, paths or document text in them.

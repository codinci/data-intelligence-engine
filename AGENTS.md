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
- Error details reach the CMS. No stack traces, paths or document text in them.

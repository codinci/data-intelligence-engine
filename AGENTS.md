# Engine

- No indicator, unit or domain name in core code. They belong to domain packs.
- Every observation keeps its source location and its original text. If a value is missing, write no row.
- Never overwrite or merge conflicting observations.
- Every task is idempotent, because delivery is at least once.
- Document content is hostile: to parsers and to language models.
- Filter by access level inside the query, before results or model context exist.
- Do not fetch URLs found in documents or metadata.
- Do not use PyMuPDF (AGPL); see technology (`docs/technology.md` in the `nuruiq` repository).

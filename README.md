# data-intelligence-engine

Receives published documents from the CMS and turns them into text with a known source. Finds figures in it and makes it searchable. Python 3.13, FastAPI, Celery, PostgreSQL, Redis and OpenSearch.

**Today:** signed registration and removal, extraction of CSV, DOCX and PDF, figures with their review, search in what a reader may see, and answers to questions from a local language model.

Start it through `data-intelligence-infrastructure`. The variables are in [.env.example](.env.example).

## Layout

| Path | Contents |
|---|---|
| `api.py`, `schemas.py` | HTTP endpoints and the ingestion contract |
| `signing.py` | Signature, timestamp, nonce (in PostgreSQL) and body hash |
| `jobs.py` | Registration, reprocessing, removal, claims, leases and results. All decisions about state |
| `worker.py` | Celery tasks: process one job, find lost jobs, delete unused files |
| `extraction.py`, `docx.py`, `pdf.py` | Files to sections of text |
| `pdf_page.py` | Follows the drawing commands of a PDF page |
| `canvas.py`, `blending.py`, `shapes.py` | Which characters a reader sees, once everything is painted |
| `layout.py` | Characters on a page to lines, words and columns |
| `sections.py` | What an extractor returns: text, its place, warnings |
| `domains/`, `reading.py`, `places.py` | Domain packs, and how numbers, units, periods and places are read |
| `observations.py`, `prose.py`, `tables.py`, `finder.py` | Figures in the text, with every reason to doubt them |
| `observation_store.py` | Stored figures, decisions of people, conflicts |
| `portal_figures.py` | The figures that the portal shows a reader |
| `readers.py` | Who asks, and the one rule about what that person may read |
| `search_index.py` | Keeps the search index up to date, and builds it anew |
| `search.py` | The question to the index, with who may see what, and the answer |
| `answers.py` | Passages for a question, and the check of what the model makes of them |
| `language_model.py` | The request to the model |
| `files.py` | Files stored under their SHA-256 |
| `migrations/` | Alembic; the only way the schema changes |

## How a job survives failures

PostgreSQL holds the state; a Celery message only says "look at job X". A worker claims the job with one `UPDATE` that also sets a lease and counts the attempt. If the message is lost, or the worker dies, `sweep` announces the job again. If a slow worker returns after its lease was given away, its result is dropped, because the attempt number no longer matches.

| Problem | Result |
|---|---|
| The file is unreadable, or not what it claims to be | `failed` at once, not retryable |
| A table can be read in more than one way | `needs_review`, with the reading that was used in `source_format` |
| A Word file has tracked changes | `needs_review`, read as if all were accepted |
| A PDF file is damaged, or its text was recognised from a picture | `needs_review`, with what could be read |
| No extractor for this format yet | `failed`, retryable, because a later version may have one |
| Anything unexpected | Up to 5 attempts, 10 s to 5 min apart, then `failed`, retryable |
| More than 256 MB of memory | `failed` with `too_large`, not retryable |
| Longer than 2 minutes | `failed` with `timeout`, retryable |
| Five workers died on it | `failed` with `worker_lost`, retryable |

Sending a retryable revision again starts a new job.

## Search

OpenSearch has a copy of what PostgreSQL knows, and may be deleted at any time. A change is noted in `search_change`, in the transaction that makes it. The task `nuruiq.index` writes it to the index. **Until then a search leaves the document out**, so nobody finds what was withdrawn or restricted a moment ago.

If there is no index, or the code needs another structure, the same task builds a new one from PostgreSQL. The old one answers until an alias moves to the new one. By hand:

```sh
python -m nuruiq_engine.search_index
```

Without `ENGINE_SEARCH_URL` everything else works, and a search gets `503`.

## Answers

A language model reads the five passages that fit a question best, and has to copy the sentence that proves its answer. The engine finds that sentence in the document, and checks that all numbers of the answer are in it. Otherwise there is no answer. [How good that is](evaluation/answers/README.md).

Without `ENGINE_MODEL_URL` everything else works, and a question gets `503`.

## Tests

```sh
sh scripts/test.sh    # lint, types, migrations and tests, with a real PostgreSQL, Redis and OpenSearch
```

[evaluation/](evaluation/README.md) says how many figures in real reports the finder gets right. After changing the finder, write its results anew: `python -m evaluation.measure > evaluation/results.md`.

[evaluation/answers/](evaluation/answers/README.md) says the same about answers. Asking needs a model; the tests only need the replies that were kept.

After changing a dependency in `pyproject.toml`, run `uv lock`. After changing `models.py`, add a migration; the checks fail if the two differ.

## Licence

[MIT](LICENSE)

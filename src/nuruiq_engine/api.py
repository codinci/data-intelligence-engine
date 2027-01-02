"""HTTP interface. Internal: only the CMS worker and the portal can reach it."""

import logging
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import IO, Annotated

from fastapi import Depends, FastAPI, Path, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import InternalError, OperationalError
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from nuruiq_engine import jobs, observation_store, portal_figures
from nuruiq_engine import search as document_search
from nuruiq_engine.answers import AnswerOut, Busy, Outdated, QuestionIn, answer
from nuruiq_engine.config import Settings, get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.files import FileStore
from nuruiq_engine.language_model import ModelUnavailable
from nuruiq_engine.logs import configure_logging, correlation_id
from nuruiq_engine.models import DocumentVersion, JobStatus, ProcessingJob
from nuruiq_engine.portal_figures import DomainsOut, FiguresIn, FiguresOut
from nuruiq_engine.problems import Problem, handle_problem, handle_validation, problem_response
from nuruiq_engine.schemas import (
    DocumentIn,
    JobOut,
    ObservationQuery,
    ObservationsOut,
    ReviewIn,
)
from nuruiq_engine.search import SearchIn, SearchOut
from nuruiq_engine.search_index import SearchUnavailable
from nuruiq_engine.signing import verified_body, verified_portal_body
from nuruiq_engine.worker import announce_changes, dispatch

log = logging.getLogger(__name__)
Body = Annotated[IO[bytes], Depends(verified_body)]
Revision = Annotated[int, Path(gt=0, lt=2**63)]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging(get_settings().log_level)
    yield


app = FastAPI(title="NuruIQ engine", version="1", lifespan=lifespan)
app.add_exception_handler(Problem, handle_problem)
app.add_exception_handler(RequestValidationError, handle_validation)


@app.middleware("http")
async def correlate(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    given = request.headers.get("x-correlation-id", "")
    # Written to logs, so accept only a harmless format.
    value = given if re.fullmatch(r"[0-9A-Za-z-]{8,64}", given) else uuid.uuid4().hex
    correlation_id.set(value)
    try:
        response = await call_next(request)
    except Exception:
        log.exception("Unhandled error", extra={"path": request.url.path})
        response = problem_response(500, "internal_error", "Something went wrong.")
    response.headers["X-Correlation-ID"] = value
    return response


@app.get("/health")
def health() -> JSONResponse:
    # Not Redis: without it documents are still accepted and announced later.
    try:
        with session_factory()() as session:
            session.execute(text("SELECT 1"))
    except Exception:
        log.warning("Not ready", exc_info=True)
        return JSONResponse({"status": "unavailable"}, 503)
    return JSONResponse({"status": "ok"})


async def _parse(request: Request, body: IO[bytes]) -> FormData:
    async def chunks() -> AsyncGenerator[bytes]:
        while chunk := body.read(256 * 1024):
            yield chunk

    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise Problem(415, "unsupported_media_type", "Send multipart/form-data.")
    try:
        return await MultiPartParser(
            request.headers, chunks(), max_files=1, max_fields=1, max_part_size=256 * 1024
        ).parse()
    except (MultiPartException, KeyError) as error:
        raise Problem(400, "malformed_request", "The multipart body is not valid.") from error


@app.post("/v1/documents", status_code=202, response_model=JobOut)
async def register_document(
    request: Request,
    response: Response,
    body: Body,
    settings: Annotated[Settings, Depends(get_settings)],
) -> JobOut:
    form = await _parse(request, body)
    try:
        metadata, upload = form.get("metadata"), form.get("file")
        if not isinstance(metadata, str) or not isinstance(upload, UploadFile):
            raise Problem(422, "invalid_request", "Send the parts 'metadata' and 'file'.")
        try:
            document = DocumentIn.model_validate_json(metadata)
        except ValidationError as error:
            raise Problem(422, "invalid_metadata", _invalid(error, "metadata")) from error
        if document.file.bytes > settings.max_file_bytes:
            raise Problem(413, "file_too_large", f"The limit is {settings.max_file_bytes} bytes.")

        result, created = await run_in_threadpool(_register, document, upload.file, settings)
    finally:
        await form.close()
    if not created:
        response.status_code = 200
    return result


def _register(document: DocumentIn, file: IO[bytes], settings: Settings) -> tuple[JobOut, bool]:
    files = FileStore(settings.files_path)
    with files.receive(file) as incoming:
        if (incoming.sha256, incoming.size) != (document.file.sha256, document.file.bytes):
            raise Problem(422, "file_mismatch", "The file does not match its metadata.")
        with session_factory().begin() as session:
            job, created = jobs.register(session, document, correlation_id.get())
            result = _job_out(job, document.document_uuid, document.revision_id)
            files.keep(session, incoming)
    # After the commit: a worker must be able to see the job.
    if created:
        announce_changes()
        dispatch(job.id)
        log.info("Document registered", extra={"document_uuid": document.document_uuid})
    return result, created


@app.get("/v1/documents/{document_uuid}/status", dependencies=[Depends(verified_body)])
def document_status(document_uuid: uuid.UUID) -> JobOut:
    with session_factory()() as session:
        row = session.execute(
            select(ProcessingJob, DocumentVersion)
            .join(DocumentVersion)
            .where(DocumentVersion.document_id == document_uuid)
            .order_by(DocumentVersion.revision_id.desc(), ProcessingJob.created_at.desc())
            .limit(1)
        ).first()
        if row is None:
            raise Problem(404, "unknown_document", "The engine does not have this document.")
        result = _job_out(row[0], document_uuid, row[1].revision_id)
        if row[0].status in (JobStatus.COMPLETED, JobStatus.NEEDS_REVIEW):
            result.observations = observation_store.counts(session, row[1])
    return result


@app.post("/v1/documents/{document_uuid}/observations/search")
def search_observations(document_uuid: uuid.UUID, body: Body) -> ObservationsOut:
    """The figures in the newest revision, page by page."""
    query = _parsed(ObservationQuery, body)
    with session_factory()() as session:
        return observation_store.search(session, document_uuid, query)


@app.post("/v1/documents/{document_uuid}/observations/review")
def review_observations(document_uuid: uuid.UUID, body: Body) -> dict[str, dict[str, int] | None]:
    """Store what a person decided about some figures. All of them, or none."""
    given = _parsed(ReviewIn, body)
    with session_factory().begin() as session:
        counts = observation_store.review(session, document_uuid, given)
    announce_changes()
    log.info(
        "Figures reviewed",
        extra={
            "document_uuid": document_uuid,
            "decision": given.decision,
            "figures": len(given.ids),
            "reviewer": given.reviewer,
        },
    )
    return {"counts": counts}


@app.post("/v1/search")
def search_documents(body: Annotated[IO[bytes], Depends(verified_portal_body)]) -> SearchOut:
    """Documents that the reader may see, with the passages that match and possible filters."""
    query = _parsed(SearchIn, body)
    try:
        with session_factory()() as session:
            return document_search.search(session, query)
    except SearchUnavailable as error:
        log.warning("Search failed", extra={"reason": str(error)})
        raise Problem(503, "search_unavailable", "Try again later.") from error


@app.post("/v1/answers")
def answer_question(body: Annotated[IO[bytes], Depends(verified_portal_body)]) -> AnswerOut:
    """What the documents that the reader may see say about a question, with quotes."""
    question = _parsed(QuestionIn, body)
    try:
        return answer(question)
    except Busy as error:
        raise Problem(503, "model_busy", "Another question is being answered.") from error
    except Outdated as error:
        raise Problem(503, "documents_changed", "A document changed. Ask again.") from error
    except (ModelUnavailable, SearchUnavailable) as error:
        log.warning("No answer", extra={"reason": str(error)})
        raise Problem(503, "answers_unavailable", "Try again later.") from error


@app.post("/v1/observations/search")
def search_figures(body: Annotated[IO[bytes], Depends(verified_portal_body)]) -> FiguresOut:
    """Figures that are certain, from documents that the reader may see."""
    query = _parsed(FiguresIn, body)
    try:
        with session_factory()() as session:
            return portal_figures.find(session, query)
    except (OperationalError, InternalError) as error:
        log.warning("Figures could not be read", extra={"reason": type(error.orig).__name__})
        raise Problem(503, "figures_unavailable", "Try again later.") from error


@app.get("/v1/domains", dependencies=[Depends(verified_portal_body)])
def list_domains() -> DomainsOut:
    """The domains, and what a dashboard about each shows."""
    return portal_figures.domains()


def _parsed[T: BaseModel](model: type[T], body: IO[bytes]) -> T:
    # Far more than a query or a hundred ids need.
    content = body.read(64 * 1024 + 1)
    if len(content) > 64 * 1024:
        raise Problem(413, "body_too_large", "The limit is 64 KiB.")
    try:
        return model.model_validate_json(content)
    except ValidationError as error:
        raise Problem(422, "invalid_request", _invalid(error, "body")) from error


def _invalid(error: ValidationError, whole: str) -> str:
    """Which fields are wrong. What a client made up is not repeated."""
    fields = {
        "an unknown field"
        if e["type"] == "extra_forbidden"
        else ".".join(map(str, e["loc"])) or whole
        for e in error.errors()
    }
    return "Invalid: " + ", ".join(sorted(fields))


@app.post(
    "/v1/documents/{document_uuid}/revisions/{revision_id}/reprocess",
    status_code=202,
    dependencies=[Depends(verified_body)],
)
def reprocess_document(
    document_uuid: uuid.UUID,
    revision_id: Revision,
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
) -> JobOut:
    """Read the file again, for example with a newer version of the engine."""
    files = FileStore(settings.files_path)
    with session_factory().begin() as session:
        job, created = jobs.reprocess(
            session, files, document_uuid, revision_id, correlation_id.get()
        )
        result = _job_out(job, document_uuid, revision_id)
    if created:
        dispatch(job.id)
        log.info("Document is processed again", extra={"document_uuid": document_uuid})
    else:
        response.status_code = 200
    return result


@app.delete(
    "/v1/documents/{document_uuid}/revisions/{revision_id}",
    status_code=204,
    dependencies=[Depends(verified_body)],
)
def remove_document(
    document_uuid: uuid.UUID,
    revision_id: Revision,
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    """Withdraw a document: this revision and everything before it."""
    with session_factory().begin() as session:
        hashes = jobs.remove(session, document_uuid, revision_id)
    announce_changes()
    log.info("Document removed", extra={"document_uuid": document_uuid, "revision_id": revision_id})
    # After the commit, one by one. What fails here is found by the worker.
    for sha256 in hashes:
        try:
            with session_factory().begin() as session:
                FileStore(settings.files_path).discard_unused(session, sha256)
        except Exception:
            log.warning("Could not delete a file yet", extra={"sha256": sha256}, exc_info=True)


def _job_out(job: ProcessingJob, document_uuid: uuid.UUID, revision_id: int) -> JobOut:
    return JobOut(
        job_id=job.id,
        document_uuid=document_uuid,
        revision_id=revision_id,
        status=job.status,
        attempts=job.attempts,
        error_code=job.error_code,
        error_detail=job.error_detail,
        retryable=job.retryable,
        warnings=job.warnings,
    )

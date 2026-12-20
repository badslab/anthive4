"""Exceptions raised by :class:`vark.AnthiveClient`.

Every class here subclasses :class:`requests.HTTPError`, so code that
already catches ``requests.HTTPError`` keeps working. The subclasses add
the decoded JSON body and a few named fields for the paper-upload
answers that a caller is expected to handle (403 forbidden, 503 uploads
switched off, 409 duplicate, 422 invalid, 413 too large, 415 not a PDF).

The artefact store (REST API 2.47.0+) has its own family under
:class:`ArtefactError`, and the deposit answers a caller is expected to
handle have subclasses of :class:`DatasetDepositError`
(:class:`DepositNotOwnerError`, :class:`DepositQuotaError`,
:class:`DepositHeldError`). The dataset journal (REST API 2.49.0+) has
its own family under :class:`JournalError`.

Named buckets (REST API 2.54.0+) add :class:`DatasetUnavailable` (503, the
data cannot be read now), :class:`CopiedDataset` (409, a write to a
dataset copied from another site) and :class:`DatasetsSkippedWarning`.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

import requests


class AnthiveAPIError(requests.HTTPError):
    """A non-2xx answer from ant-serve, with the decoded JSON body.

    Attributes:
        status_code: HTTP status of the answer.
        body: Decoded JSON body (``{}`` when the body was not JSON).
        message: Human-readable message taken from the body
            (``message`` or FastAPI's ``detail``), else the reason phrase.
    """

    def __init__(self, message: str, *, status_code: int,
                 body: Optional[Dict[str, Any]] = None,
                 response: Optional[requests.Response] = None):
        super().__init__(message, response=response)
        self.status_code = status_code
        self.body: Dict[str, Any] = body or {}
        self.message = message


class AnthiveWarmingUpError(AnthiveAPIError):
    """503 ``{"status": "warming_up", "retry_after": N}``: the server was
    restarted and is still building its facet caches (REST API 2.46.1+).

    :class:`vark.AnthiveClient` waits and retries on its own; this is
    raised only when the server is still warming up after
    ``warmup_max_wait`` seconds (or at once when that is 0).

    Attributes:
        retry_after: The server's last suggested wait, in seconds.
        waited: Seconds the client already waited.
    """

    def __init__(self, message: str, *, retry_after: Optional[float],
                 waited: float, body: Optional[Dict[str, Any]] = None,
                 response: Optional[requests.Response] = None):
        super().__init__(message, status_code=503, body=body,
                         response=response)
        self.retry_after = retry_after
        self.waited = waited


def _detail_dict(body: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The error fields of an answer body: FastAPI nests a dict under
    ``detail``, other answers carry the fields at the top level."""
    body = body or {}
    detail = body.get('detail')
    return detail if isinstance(detail, dict) else body


class DatasetUnavailable(AnthiveAPIError):
    """503 ``{"status": "unavailable"}`` (REST API 2.54.0+): the data of
    this dataset cannot be read now, for example a copy whose object is
    missing or whose bucket does not answer. The dataset's ``/info``
    still works; its data routes work again at the server's next
    catalogue scan. :class:`vark.AnthiveClient` does not retry this
    answer; wait ``retry_after`` seconds (or longer) before trying again.

    Attributes:
        reason: ``'missing'``, ``'unreachable'`` or ``'forbidden'``
            (``''`` when the server did not say).
        retry_after: Seconds from the ``Retry-After`` header (the server
            sends 60), or ``None``.
        db_id: The dataset id from the answer (``None`` on servers that
            do not send it).
    """

    def __init__(self, message: str, *, reason: str = '',
                 retry_after: Optional[float] = None,
                 db_id: Optional[str] = None,
                 body: Optional[Dict[str, Any]] = None,
                 response: Optional[requests.Response] = None):
        super().__init__(message, status_code=503, body=body,
                         response=response)
        self.reason = reason
        self.retry_after = retry_after
        self.db_id = db_id


class CopiedDataset(AnthiveAPIError):
    """409 ``copied_dataset`` (REST API 2.54.0+): a write route was
    called on a dataset that this site copied from another site. Its data
    belong to the owner, change them there.

    Attributes:
        site: The owner site, from the answer's ``site`` field, else
            parsed from the message of an older server (``None`` when
            neither names one).
        db_id: The dataset id from the answer (``None`` on servers that
            do not send it).
    """

    def __init__(self, message: str, *, site: Optional[str] = None,
                 db_id: Optional[str] = None,
                 body: Optional[Dict[str, Any]] = None,
                 response: Optional[requests.Response] = None):
        super().__init__(message, status_code=409, body=body,
                         response=response)
        self.site = site
        self.db_id = db_id


class DatasetsSkippedWarning(UserWarning):
    """A cross-dataset answer left out datasets that are listed but
    unreadable now (``skipped_unavailable``, REST API 2.54.0+). The result
    is complete only for the other datasets.

    Attributes:
        db_ids: The skipped dataset ids.
    """

    def __init__(self, message: str, db_ids: Optional[List[str]] = None):
        super().__init__(message)
        self.db_ids: List[str] = list(db_ids or [])


def raise_for_bucket_answer(response: requests.Response) -> None:
    """Raise :class:`DatasetUnavailable` for a 503 ``unavailable`` answer
    and :class:`CopiedDataset` for a 409 ``copied_dataset`` answer; any
    other response is left alone (the caller's own mapping applies)."""
    if response.status_code not in (409, 503):
        return
    try:
        body = response.json()
    except ValueError:
        return
    if not isinstance(body, dict):
        return
    fields = _detail_dict(body)
    message = str(fields.get('message') or '')
    if response.status_code == 503 and fields.get('status') == 'unavailable':
        try:
            retry_after: Optional[float] = float(
                response.headers.get('Retry-After'))
        except (TypeError, ValueError):
            retry_after = None
        raise DatasetUnavailable(
            message or 'the data of this dataset cannot be read now',
            reason=str(fields.get('unavailable_reason') or ''),
            retry_after=retry_after, db_id=fields.get('db_id') or None,
            body=body, response=response)
    if response.status_code == 409 and fields.get('code') == 'copied_dataset':
        site = fields.get('site') or None
        if site is None:
            match = re.search(r'copied from site (\S+?)(?:;|$)', message)
            site = match.group(1) if match else None
        raise CopiedDataset(message or 'dataset copied from another site',
                            site=site, db_id=fields.get('db_id') or None,
                            body=body, response=response)


class DatasetDepositError(AnthiveAPIError):
    """A refused answer from a ``/datasets/deposit`` route (REST API
    2.46.0+). The server answers JSON ``{"status": "<word>", "message":
    ...}``; for example 403 ``forbidden`` (not a signed-in member of
    ``datasets_upload_groups``), 404 ``not_found`` (also for another
    user's deposit), 404 ``no_report``, 429 ``rate_limited``, 503
    ``disabled``.

    Attributes:
        status: The status word of the body (``''`` when absent).
    """

    def __init__(self, message: str, *, status_code: int,
                 body: Optional[Dict[str, Any]] = None,
                 response: Optional[requests.Response] = None):
        super().__init__(message, status_code=status_code, body=body,
                         response=response)
        self.status = str((body or {}).get('status') or '')


class DepositNotOwnerError(DatasetDepositError):
    """403 ``not_owner`` (REST API 2.47.0+): a new version of an
    artefact is deposited by its owner or an admin only, and a
    ``de_table`` (or ``de_only``) deposit needs the right to update its
    dataset (admin, update policy ``any``, or the dataset's owner)."""


class DepositQuotaError(DatasetDepositError):
    """413 ``quota_exceeded``: the deposit would pass a per-user limit
    (``artefacts_max_stored_gb_per_user``, ``artefacts_max_versions`` or
    the pending bytes of dataset deposits). The message says which."""


class DepositHeldError(DatasetDepositError):
    """A deposit stopped in state ``held``: it passed its checks but
    waits for an admin (for example a public scope, a possible secret,
    donor identifiers, ``made_from_internal``). Raised by
    :meth:`vark.AnthiveClient.wait_for_deposit`, not by a refused HTTP
    answer, so ``status_code`` is the 200 of the status request.

    Attributes:
        deposit: The deposit status dict of the last poll.
        held_reasons: The reasons the server gave (list of str).
    """

    def __init__(self, message: str, *, deposit: Dict[str, Any],
                 status_code: int = 200,
                 response: Optional[requests.Response] = None):
        super().__init__(message, status_code=status_code,
                         body={'status': 'held', 'message': message},
                         response=response)
        self.deposit: Dict[str, Any] = deposit
        self.held_reasons: List[str] = list(deposit.get('held_reasons') or [])


class DepositStoppedError(DatasetDepositError):
    """A deposit ended in a state other than ``live`` or ``held``:
    ``failed``, ``needs_decision``, ``rejected``, ``withdrawn``,
    ``expired`` or ``superseded``. Raised by
    :meth:`vark.AnthiveClient.wait_for_deposit`; ``status`` holds the
    state and ``status_code`` is the 200 of the status request.

    Attributes:
        deposit: The deposit status dict of the last poll.
    """

    def __init__(self, message: str, *, deposit: Dict[str, Any],
                 status_code: int = 200,
                 response: Optional[requests.Response] = None):
        super().__init__(message, status_code=status_code,
                         body={'status': str(deposit.get('state') or ''),
                               'message': message},
                         response=response)
        self.deposit: Dict[str, Any] = deposit


class ArtefactError(AnthiveAPIError):
    """A refused answer from an ``/artefacts`` route (REST API 2.47.0+).

    The server answers JSON ``{"status": "<word>", "message": ...}``,
    often with ``ref`` and ``file``. An artefact the caller may not see
    answers the same 404 ``not_found`` as one that does not exist.

    Attributes:
        status: The status word of the body (``''`` when absent), e.g.
            ``not_found``, ``invalid_kind``, ``invalid_cursor``.
        ref: The artefact reference the server named, if any.
        file: The file name the server named, if any.
        retry_after: Seconds from the ``Retry-After`` header (429, 503),
            else ``None``.
    """

    def __init__(self, message: str, *, status_code: int,
                 body: Optional[Dict[str, Any]] = None,
                 response: Optional[requests.Response] = None,
                 retry_after: Optional[float] = None):
        super().__init__(message, status_code=status_code, body=body,
                         response=response)
        payload = body or {}
        self.status = str(payload.get('status') or '')
        self.ref: Optional[str] = payload.get('ref')
        self.file: Optional[str] = payload.get('file')
        self.retry_after = retry_after


class ServerTooOldError(ArtefactError):
    """The server does not have this route: the artefact store and the
    collection listing need anthive REST API 2.47.0 or newer, the
    catalogue search (``search``) and the front-page numbers
    (``stats``) 2.48.0 or newer, the dataset journal (``journal_*``,
    ``declare_use``) 2.49.0 or newer, the dataset status filters
    (``owner=``, ``agreement=``, ``visibility=``) 2.53.0 or newer.

    Raised instead of a bare 404 when a route answers FastAPI's generic
    ``{"detail": "Not Found"}`` (a 2.47 server always sends a status
    word on the artefact routes), and with ``status_code`` 200 when an
    older server answered but ignored the dataset status filters. It
    subclasses :class:`ArtefactError`
    for historical reasons; ``required_version`` names what the call
    needs.

    Attributes:
        required_version: The REST API version the call needs.
        server_version: What the server's ``/version`` reports, if known.
    """

    def __init__(self, message: str, *, status_code: int,
                 body: Optional[Dict[str, Any]] = None,
                 response: Optional[requests.Response] = None,
                 required_version: str = '2.47.0',
                 server_version: Optional[str] = None):
        super().__init__(message, status_code=status_code, body=body,
                         response=response)
        self.required_version = required_version
        self.server_version = server_version


class ArtefactNotFoundError(ArtefactError):
    """404 ``not_found``: no such artefact, version or file, or one the
    caller may not see (the server does not tell them apart)."""


class ArtefactFileNotFoundError(ArtefactNotFoundError):
    """404 ``file_not_found``: the artefact version exists but has no
    file of that name (REST API 2.47.0; ``ref`` names the version and
    ``file`` the name). pyvark's download methods also raise it before
    any request when the manifest has no such file."""


class ArtefactNotOnThisSiteError(ArtefactError):
    """404 ``not_on_this_site``: the file exists but this site has
    neither S3 read access nor a verified local copy; fetch it from
    another site."""


class ArtefactDeletedError(ArtefactError):
    """410 ``deleted``: the version was deleted for good (an admin's
    hard purge; REST API 2.47.0, two-stage purge). ``tombstone`` holds
    ``{version, state: "deleted", published, purged, purged_by,
    purge_reason, deleted, deleted_by, delete_reason}`` when the server
    sent it (not when every version is gone and ``latest`` was asked).

    A soft-purged version (state ``purged``) is not an error: it is
    still listed and downloadable, and its payload carries ``purge``.
    Servers from before the two-stage purge answered 410 ``purged`` for
    a removed version; that word maps here too.
    """

    @property
    def tombstone(self) -> Optional[Dict[str, Any]]:
        return self.body.get('tombstone')


#: Compatibility alias (pyvark 0.12.0 and 0.12.1): raised only for a
#: deleted version now, never for a soft-purged one.
ArtefactPurgedError = ArtefactDeletedError


class ArtefactDeletingError(ArtefactError):
    """409 ``deleting``: the version is being deleted (the older word
    ``purging`` maps here too)."""


#: Compatibility alias (pyvark 0.12.0 and 0.12.1).
ArtefactPurgingError = ArtefactDeletingError


class ArtefactPurgedWarning(UserWarning):
    """Emitted when a download reads a soft-purged version (state
    ``purged``): the files are still served, but the owner or an admin
    withdrew the version (see its ``purge`` block for who and why)."""


class ArtefactIntegrityError(ArtefactError):
    """The bytes do not match the manifest.

    Raised for the server's 502 ``integrity_error`` (the stored object
    differs from the manifest; no link was signed) and by the client
    when a downloaded file's size or sha256 differs from the manifest
    (``status`` ``checksum_mismatch``; the partial file is removed).

    Attributes:
        expected_sha256: The manifest's sha256 (client-side checks).
        actual_sha256: The sha256 of the received bytes (client-side).
    """

    def __init__(self, message: str, *, status_code: int,
                 body: Optional[Dict[str, Any]] = None,
                 response: Optional[requests.Response] = None,
                 retry_after: Optional[float] = None,
                 expected_sha256: Optional[str] = None,
                 actual_sha256: Optional[str] = None):
        super().__init__(message, status_code=status_code, body=body,
                         response=response, retry_after=retry_after)
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256


class ArtefactStorageUnavailableError(ArtefactError):
    """503 ``storage_unavailable``: the object store did not answer and
    there is no local copy. Retry after ``retry_after`` seconds."""


class ArtefactRateLimitedError(ArtefactError):
    """429 ``rate_limited``: too many downloads per minute
    (``artefacts_download_per_minute``). Retry after ``retry_after``."""


class ArtefactDownloadError(ArtefactError):
    """The signed object store link of a download failed (for example
    403 after it expired). The signed URL is kept out of the message and
    the exception (it is a bearer credential); ask the API again for a
    fresh link."""


class JournalError(AnthiveAPIError):
    """A refused answer from a dataset journal route (REST API 2.49.0+):
    ``/journal/...`` and ``/databases/{db_id}/journal...``.

    The server answers JSON ``{"status": "<word>", "message": ...}``,
    for example 400 ``bad_category``, ``bad_links``, ``bad_refs``,
    ``body_too_long``, ``changelog_required``, ``no_status``, 409
    ``hidden``. A FastAPI validation error (422) has no status word.

    Attributes:
        status: The status word of the body (``''`` when absent).
        retry_after: Seconds from the ``Retry-After`` header or the body
            (429), else ``None``.
    """

    def __init__(self, message: str, *, status_code: int,
                 body: Optional[Dict[str, Any]] = None,
                 response: Optional[requests.Response] = None,
                 retry_after: Optional[float] = None):
        super().__init__(message, status_code=status_code, body=body,
                         response=response)
        self.status = str((body or {}).get('status') or '')
        self.retry_after = retry_after


class JournalOffError(JournalError):
    """404 ``journal_off``: the journal is switched off on this site
    (``journal.enabled: false``); there are no notes, events or download
    counts. Also the base class of :class:`JournalNotesOffError`."""


class JournalNotesOffError(JournalOffError):
    """404 ``journal_notes_off``: the site has no login (``auth.mode:
    none``), so journal notes cannot be read or written. Download counts
    (:meth:`vark.AnthiveClient.journal_downloads`) still work."""


class JournalSignInRequiredError(JournalError):
    """401 ``sign_in_required``: reading and writing journal notes needs a
    signed-in caller (pass ``auth=`` or use stored credentials)."""


class JournalForbiddenError(JournalError):
    """403 ``forbidden``: the caller may not do this, e.g. edit another
    person's note, read another person's edit history, set a report's
    status without being an admin, a triage-group member or the
    dataset's owner, or hide an entry without being an admin."""


class JournalNotFoundError(JournalError):
    """404 ``not_found``: no such entry or target, or one the caller may
    not see (the server does not tell them apart)."""


class JournalRateLimitedError(JournalError):
    """429 ``too_many_writes``: more than ``journal.writes_per_minute``
    entries a minute. Retry after ``retry_after`` seconds."""


class ServerWarmingUpWarning(UserWarning):
    """Emitted (once per wait) when the client starts waiting for a
    server that answers 503 ``warming_up``."""


class QueryTruncatedWarning(UserWarning):
    """Emitted by :meth:`vark.AnthiveClient.execute_sql` when the server
    answers ``truncated: true`` (REST API 2.49.0+): more rows existed
    than ``limit`` (or than 2,000,000 cells, rows times columns), so the
    result is incomplete."""


class PaperUploadError(AnthiveAPIError):
    """Base class for every refused paper upload (and for the 403 on the
    upload requirements)."""


class PaperUploadForbiddenError(PaperUploadError):
    """403: the caller is not in the site's ``library_upload_groups``.

    The server hides the upload features from everyone else, so this is
    also what a non-uploader gets from
    :meth:`AnthiveClient.get_paper_upload_requirements`.
    """


class PaperUploadDisabledError(PaperUploadError):
    """503 ``{"status": "disabled"}``: paper uploads are switched off on
    this site (the library is mounted read-only). Nothing was written."""


class PaperDuplicateError(PaperUploadError):
    """409: the paper is already in the library.

    Attributes:
        existing_citekey: Citekey of the record that matched.
        matched_on: ``doi``, ``pmid``, ``sha256`` or ``citekey``.
    """

    @property
    def existing_citekey(self) -> Optional[str]:
        return self.body.get('existing_citekey')

    @property
    def matched_on(self) -> Optional[str]:
        return self.body.get('matched_on')


class PaperInvalidError(PaperUploadError):
    """422: the record does not validate.

    Attributes:
        errors: List of ``{"field", "message"}`` dicts.
        missing_required: Required fields that were absent.
    """

    @property
    def errors(self) -> List[Dict[str, Any]]:
        return list(self.body.get('errors') or [])

    @property
    def missing_required(self) -> List[str]:
        return list(self.body.get('missing_required') or [])


class PaperTooLargeError(PaperUploadError):
    """413: the PDF is larger than ``library_upload_max_pdf_mb``."""


class PaperNotPDFError(PaperUploadError):
    """415: the uploaded file is not a PDF (checked by its magic bytes)."""


_UPLOAD_ERRORS_BY_STATUS = {
    403: PaperUploadForbiddenError,
    409: PaperDuplicateError,
    413: PaperTooLargeError,
    415: PaperNotPDFError,
    422: PaperInvalidError,
}


def _decode_body(response: requests.Response) -> Dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {'detail': body}


def _message_from(body: Dict[str, Any], response: requests.Response) -> str:
    message = body.get('message') or body.get('detail')
    if isinstance(message, (list, dict)):
        message = str(message)
    if not message:
        message = response.reason or 'request failed'
    return f"{response.status_code} {message} (url: {response.url})"


def raise_for_upload_status(response: requests.Response) -> None:
    """Raise the matching :class:`PaperUploadError` for a refused upload
    answer, or :class:`AnthiveAPIError` for any other non-2xx."""
    if response.ok:
        return
    body = _decode_body(response)
    message = _message_from(body, response)
    status = response.status_code
    if status == 503 and body.get('status') == 'disabled':
        error_class: type = PaperUploadDisabledError
    else:
        error_class = _UPLOAD_ERRORS_BY_STATUS.get(status, AnthiveAPIError)
    raise error_class(message, status_code=status, body=body, response=response)


def raise_for_deposit_status(response: requests.Response) -> None:
    """Raise :class:`DatasetDepositError` for a non-2xx answer of a
    dataset deposit route."""
    if response.ok:
        return
    body = _decode_body(response)
    error_class = _DEPOSIT_ERRORS_BY_WORD.get(str(body.get('status') or ''),
                                              DatasetDepositError)
    raise error_class(_message_from(body, response),
                      status_code=response.status_code, body=body,
                      response=response)


_DEPOSIT_ERRORS_BY_WORD = {
    'not_owner': DepositNotOwnerError,
    'quota_exceeded': DepositQuotaError,
}

_ARTEFACT_ERRORS_BY_WORD = {
    'not_found': ArtefactNotFoundError,
    'file_not_found': ArtefactFileNotFoundError,
    'not_on_this_site': ArtefactNotOnThisSiteError,
    'deleted': ArtefactDeletedError,
    'purged': ArtefactDeletedError,      # servers before the two-stage purge
    'deleting': ArtefactDeletingError,
    'purging': ArtefactDeletingError,    # servers before the two-stage purge
    'integrity_error': ArtefactIntegrityError,
    'storage_unavailable': ArtefactStorageUnavailableError,
    'rate_limited': ArtefactRateLimitedError,
}


def _retry_after(response: requests.Response,
                 body: Dict[str, Any]) -> Optional[float]:
    raw = response.headers.get('Retry-After', body.get('retry_after'))
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def raise_for_artefact_status(response: requests.Response) -> None:
    """Raise the matching :class:`ArtefactError` for a non-2xx answer
    of an ``/artefacts`` route (chosen by the body's status word, so a
    404 ``not_found`` and a 404 ``not_on_this_site`` differ)."""
    if response.ok:
        return
    body = _decode_body(response)
    word = str(body.get('status') or '')
    error_class = _ARTEFACT_ERRORS_BY_WORD.get(word, ArtefactError)
    raise error_class(_message_from(body, response),
                      status_code=response.status_code, body=body,
                      response=response,
                      retry_after=_retry_after(response, body))


def raise_for_query_status(response: requests.Response) -> None:
    """Raise :class:`AnthiveAPIError` for a non-2xx answer of a user SQL
    route (``/query/sql``, ``/analytics/query``; REST API 2.49.0+).

    The message carries the server's ``detail`` (``Query refused: ...``
    names the table or function that is not allowed, ``Query error:
    ...`` is an error while running). A 429 (the caller already has 2
    queries running, or every slot is taken) and a 408 (the 120 s time
    limit) get a message that says what to do. The exception has a
    ``retry_after`` attribute (seconds from ``Retry-After``, else
    ``None``).
    """
    if response.ok:
        return
    body = _decode_body(response)
    retry_after = _retry_after(response, body)
    status = response.status_code
    if status == 429:
        wait = f"{retry_after:g} s" if retry_after is not None else "a few seconds"
        message = (f"429 the server is busy with other queries (at most 2 "
                   f"per caller run at once); retry after {wait} "
                   f"(url: {response.url})")
        detail = body.get('detail') or body.get('message')
        if detail:
            message += f": {detail}"
    elif status == 408:
        message = (f"408 the query hit the server's time limit and was "
                   f"stopped; filter or aggregate more on the server "
                   f"(url: {response.url})")
    else:
        message = _message_from(body, response)
    error = AnthiveAPIError(message, status_code=status, body=body,
                            response=response)
    error.retry_after = retry_after  # type: ignore[attr-defined]
    raise error


_JOURNAL_ERRORS_BY_WORD = {
    'journal_off': JournalOffError,
    'journal_notes_off': JournalNotesOffError,
    'sign_in_required': JournalSignInRequiredError,
    'forbidden': JournalForbiddenError,
    'not_found': JournalNotFoundError,
    'too_many_writes': JournalRateLimitedError,
}


def raise_for_journal_status(response: requests.Response) -> None:
    """Raise the matching :class:`JournalError` for a non-2xx answer of a
    journal route (chosen by the body's status word, so 404
    ``journal_off`` and 404 ``not_found`` differ)."""
    if response.ok:
        return
    body = _decode_body(response)
    word = str(body.get('status') or '')
    error_class = _JOURNAL_ERRORS_BY_WORD.get(word, JournalError)
    raise error_class(_message_from(body, response),
                      status_code=response.status_code, body=body,
                      response=response,
                      retry_after=_retry_after(response, body))

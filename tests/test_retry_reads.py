"""Tests that the Drive and Docs reads go through gdrives.retry.with_retry.

Each read meets one failure and then succeeds. No test waits: ``no_wait``
replaces the sleep and the jitter the wrappers look up at call time.
"""

import errno
import io
import ssl
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock

import httplib2
import pytest
from googleapiclient.http import MediaIoBaseDownload
from helpers import FOLDER_MIME, FakeDriveFiles, make_file, mock_list_response

from gdrives import cli, drives
from gdrives.docs import pull_document
from gdrives.download import download_file, download_media
from gdrives.export import export_file
from gdrives.files import get_file_metadata, paginate_files
from gdrives.retry import RetryNotice, print_retry, retry_notices, with_retry
from gdrives.revisions import download_revision
from gdrives.testing import http_error


@pytest.fixture
def no_wait(monkeypatch):
    """Record each wait instead of sleeping, with no jitter."""
    waits: list[float] = []
    monkeypatch.setattr("gdrives.retry.time.sleep", waits.append)
    monkeypatch.setattr("gdrives.retry.random.random", lambda: 0.0)
    return waits


class Flaky:
    """A call that raises each queued error in turn, then returns ``result``."""

    def __init__(self, errors: list[Exception], result: Any = "ok") -> None:
        self.errors = errors
        self.result = result
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return self.result


def run(call, **kwargs):
    """Run ``with_retry`` with recorded sleeps and fixed jitter."""
    delays: list[float] = []
    notices: list[RetryNotice] = []
    result = with_retry(
        call,
        sleep=delays.append,
        jitter=lambda: 0.25,
        on_retry=notices.append,
        **kwargs,
    )
    return result, delays, notices


class TestTransportFailures:
    @pytest.mark.parametrize(
        "error",
        [
            TimeoutError("timed out"),
            ConnectionResetError("reset"),
            ConnectionRefusedError("refused"),
            ssl.SSLError("bad record mac"),
            httplib2.ServerNotFoundError("no such host"),
            OSError(errno.ETIMEDOUT, "timed out"),
            OSError(errno.EPIPE, "broken pipe"),
        ],
        ids=lambda e: type(e).__name__,
    )
    def test_a_transient_failure_then_success_waits_once(self, error):
        call = Flaky([error])
        result, delays, notices = run(call)
        assert (result, call.calls, delays) == ("ok", 2, [1.25])
        assert notices == [
            RetryNotice(
                status=None,
                delay=1.25,
                attempt=2,
                attempts=3,
                error=type(error).__name__,
            )
        ]

    def test_three_in_a_row_raise_the_last(self):
        errors = [TimeoutError("one"), TimeoutError("two"), TimeoutError("three")]
        call = Flaky(list(errors))
        with pytest.raises(TimeoutError, match="three"):
            with_retry(call, sleep=lambda s: None)
        assert call.calls == 3

    def test_transport_false_raises_the_first(self):
        call = Flaky([TimeoutError("one")])
        with pytest.raises(TimeoutError, match="one"):
            with_retry(call, transport=False, sleep=lambda s: None)
        assert call.calls == 1

    @pytest.mark.parametrize(
        "error",
        [OSError("disk full"), OSError(errno.ENOSPC, "no space"), KeyError("x")],
        ids=["no-errno", "enospc", "keyerror"],
    )
    def test_another_error_propagates_at_once(self, error):
        call = Flaky([error])
        with pytest.raises(type(error)):
            with_retry(call, sleep=lambda s: None)
        assert call.calls == 1

    def test_the_two_counts_are_kept_apart(self):
        # Two 503s and a timeout: two of five and one of three, so two more
        # timeouts would be needed to give up, and three more 503s
        call = Flaky(
            [
                http_error(503, "down"),
                http_error(503, "down"),
                TimeoutError("slow"),
                http_error(503, "down"),
                TimeoutError("slow"),
                http_error(503, "down"),
            ]
        )
        result, delays, notices = run(call)
        assert result == "ok" and call.calls == 7
        assert [(n.status, n.attempt, n.attempts) for n in notices] == [
            (503, 2, 5),
            (503, 3, 5),
            (None, 2, 3),
            (503, 4, 5),
            (None, 3, 3),
            (503, 5, 5),
        ]
        # The wait grows with every retry made, of either kind, up to the cap
        assert delays == [1.25, 2.25, 4.25, 8.25, 16.25, 32.0]

    def test_a_fifth_status_still_raises_after_transport_retries(self):
        errors: list[Exception] = [TimeoutError("slow")]
        errors += [http_error(503, f"down {n}") for n in range(5)]
        call = Flaky(errors)
        with pytest.raises(Exception, match="down 4"):
            with_retry(call, sleep=lambda s: None)
        assert call.calls == 6

    def test_zero_transport_attempts_is_refused(self):
        with pytest.raises(ValueError, match="transport_attempts"):
            with_retry(lambda: "ok", transport_attempts=0)

    def test_print_retry_names_the_failure(self, capsys):
        print_retry(
            RetryNotice(
                status=None, delay=2.0, attempt=2, attempts=3, error="TimeoutError"
            )
        )
        assert capsys.readouterr().err == (
            "Google API request failed (TimeoutError); retrying in 2s "
            "(attempt 2 of 3)\n"
        )


FAILURES = [http_error(503, "unavailable"), TimeoutError("timed out")]
FAILURE_IDS = ["503", "timeout"]


@pytest.mark.parametrize("error", FAILURES, ids=FAILURE_IDS)
class TestReadsRetry:
    def test_get_file_metadata(self, mock_service, no_wait, error):
        execute = mock_service.files().get().execute
        execute.side_effect = [error, {"id": "F"}]
        assert get_file_metadata(mock_service, "F") == {"id": "F"}
        assert execute.call_count == 2 and no_wait == [1.0]

    def test_paginate_files_retries_the_page_that_failed(
        self, mock_service, no_wait, error
    ):
        first, second = make_file("a.txt"), make_file("b.txt")
        tokens: list[str | None] = []
        answers = [
            mock_list_response([first], next_page_token="token2"),
            error,
            mock_list_response([second]),
        ]

        def list_(**kwargs):
            tokens.append(kwargs.get("pageToken"))
            request = MagicMock()
            request.execute.side_effect = lambda: _answer(answers)
            return request

        mock_service.files().list.side_effect = list_
        result = paginate_files(mock_service, "q", "fields", "user")
        # The second page is asked for once and executed twice, with its own
        # token, and the first page's item is not listed again
        assert tokens == [None, "token2"]
        assert result == [first, second]
        assert no_wait == [1.0]

    def test_show_drives(self, mock_service, no_wait, error):
        mock_service.files().get().execute.side_effect = [error, {"id": "ROOT"}]
        mock_service.drives().list().execute.side_effect = [
            error,
            {"drives": [{"id": "D", "name": "Team"}]},
        ]
        found = drives.fetch(mock_service)
        assert [d["id"] for d in found] == ["ROOT", "D"]
        assert no_wait == [1.0, 1.0]

    def test_export_file(self, mock_service, no_wait, error, tmp_path, capsys):
        execute = mock_service.files().export().execute
        execute.side_effect = [error, b"exported"]
        out = tmp_path / "doc.txt"
        export_file(mock_service, "F", str(out))
        assert out.read_bytes() == b"exported"
        assert execute.call_count == 2 and no_wait == [1.0]

    def test_pull_document(self, mock_service, no_wait, error):
        execute = mock_service.documents().get().execute
        execute.side_effect = [error, {"documentId": "D"}]
        assert pull_document(mock_service, "D") == {"documentId": "D"}
        assert execute.call_count == 2 and no_wait == [1.0]


def _answer(answers: list[Any]) -> Any:
    answer = answers.pop(0)
    if isinstance(answer, Exception):
        raise answer
    return answer


class _MediaHttp:
    """An ``http`` that serves ``content`` by Range, failing where told to.

    ``failures`` maps the 1-based number of a request to what it meets: an
    exception to raise, or a status to answer with.
    """

    def __init__(self, content: bytes, failures: dict[int, Any]) -> None:
        self.content = content
        self.failures = failures
        self.ranges: list[str] = []

    def request(self, uri: str, method: str, headers: dict[str, str]) -> Any:
        self.ranges.append(headers["range"])
        failure = self.failures.get(len(self.ranges))
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return httplib2.Response({"status": str(failure)}), b"down"
        start, end = headers["range"].removeprefix("bytes=").split("-")
        body = self.content[int(start) : int(end) + 1]
        last = int(start) + len(body) - 1
        response = httplib2.Response(
            {
                "status": "206",
                "content-range": f"bytes {start}-{last}/{len(self.content)}",
            }
        )
        return response, body


class _MediaRequest:
    def __init__(self, http: _MediaHttp) -> None:
        self.http = http
        self.uri = "https://example.invalid/media"
        self.headers: dict[str, str] = {}


class TestDownloadChunks:
    """The real ``MediaIoBaseDownload``, so a retried chunk is seen to resume."""

    CONTENT = bytes(range(256)) * 4

    @pytest.mark.parametrize(
        "failure", [503, TimeoutError("timed out")], ids=FAILURE_IDS
    )
    def test_a_failure_between_chunks_repeats_no_bytes(
        self, mock_service, no_wait, tmp_path, monkeypatch, failure
    ):
        http = _MediaHttp(self.CONTENT, {2: failure})
        mock_service.files().get_media.return_value = _MediaRequest(http)
        monkeypatch.setattr(
            "gdrives.download.MediaIoBaseDownload",
            lambda fh, request: MediaIoBaseDownload(fh, request, chunksize=400),
        )
        out = tmp_path / "x.bin"
        assert download_file(mock_service, "F", str(out)) == len(self.CONTENT)
        assert out.read_bytes() == self.CONTENT
        # The chunk that failed is asked for again from the same position
        assert http.ranges == [
            "bytes=0-399",
            "bytes=400-799",
            "bytes=400-799",
            "bytes=800-1199",
        ]
        assert no_wait == [1.0]

    def test_the_downloader_position_is_what_the_test_relies_on(self):
        # A failed next_chunk leaves the downloader where it was
        http = _MediaHttp(self.CONTENT, {1: 503})
        downloader = MediaIoBaseDownload(
            io.BytesIO(), _MediaRequest(http), chunksize=400
        )
        with pytest.raises(Exception, match="503"):
            downloader.next_chunk()
        downloader.next_chunk()
        assert http.ranges == ["bytes=0-399", "bytes=0-399"]


class _FailingWrite(io.BytesIO):
    """An output file whose ``failing``-th write raises ``error``."""

    def __init__(self, error: Exception, failing: int = 2) -> None:
        super().__init__()
        self.error = error
        self.failing = failing
        self.writes = 0

    def write(self, data: Any) -> int:  # pyrefly: ignore[missing-override-decorator]
        self.writes += 1
        if self.writes == self.failing:
            raise self.error
        return super().write(data)


def _chunks_of_four(monkeypatch) -> None:
    monkeypatch.setattr(
        "gdrives.download.MediaIoBaseDownload",
        lambda fh, request: MediaIoBaseDownload(fh, request, chunksize=4),
    )


class TestDownloadMedia:
    CONTENT = b"AAAABBBBCCCC"

    @pytest.mark.parametrize(
        "error",
        [
            OSError(errno.ETIMEDOUT, "timed out"),
            OSError(errno.EPIPE, "broken pipe"),
            TimeoutError("timed out"),
            ConnectionResetError("reset"),
        ],
        ids=lambda e: type(e).__name__ + str(e.errno),
    )
    def test_a_failed_write_is_not_retried_and_propagates(
        self, no_wait, monkeypatch, error
    ):
        # next_chunk counts a chunk as received before it writes it, so a
        # retry after a failed write would ask for the next range and the
        # file would silently lose a chunk.
        http = _MediaHttp(self.CONTENT, {})
        fh = _FailingWrite(error)
        _chunks_of_four(monkeypatch)
        with pytest.raises(OSError) as raised:
            download_media(fh, _MediaRequest(http))
        assert raised.value is error
        assert http.ranges == ["bytes=0-3", "bytes=4-7"]
        assert no_wait == []

    def test_a_transport_failure_from_the_server_is_retried_whole(
        self, no_wait, monkeypatch
    ):
        http = _MediaHttp(self.CONTENT, {2: TimeoutError("timed out")})
        fh = io.BytesIO()
        _chunks_of_four(monkeypatch)
        download_media(fh, _MediaRequest(http))
        assert fh.getvalue() == self.CONTENT
        assert http.ranges == ["bytes=0-3", "bytes=4-7", "bytes=4-7", "bytes=8-11"]
        assert no_wait == [1.0]


class TestDownloadRevisionRetries:
    CONTENT = b"AAAABBBBCCCC"

    def test_a_binary_revision_download_retries_a_transport_failure(
        self, mock_service, no_wait, tmp_path, monkeypatch
    ):
        mock_service.files().get().execute.return_value = make_file(
            "report.pdf", id="FID", mime="application/pdf"
        )
        http = _MediaHttp(self.CONTENT, {2: TimeoutError("timed out")})
        mock_service.revisions().get_media.return_value = _MediaRequest(http)
        _chunks_of_four(monkeypatch)
        target = download_revision(mock_service, "FID", "R1", str(tmp_path / "o.pdf"))
        assert target.read_bytes() == self.CONTENT
        assert http.ranges == ["bytes=0-3", "bytes=4-7", "bytes=4-7", "bytes=8-11"]
        assert no_wait == [1.0]

    def test_a_failed_write_is_not_retried(
        self, mock_service, no_wait, tmp_path, monkeypatch
    ):
        mock_service.files().get().execute.return_value = make_file(
            "report.pdf", id="FID", mime="application/pdf"
        )
        http = _MediaHttp(self.CONTENT, {})
        mock_service.revisions().get_media.return_value = _MediaRequest(http)
        _chunks_of_four(monkeypatch)
        failing = _FailingWrite(OSError(errno.ETIMEDOUT, "timed out"))

        @contextmanager
        def sink(target):
            yield failing

        monkeypatch.setattr("gdrives.revisions.atomic_output", sink)
        with pytest.raises(OSError, match="timed out"):
            download_revision(mock_service, "FID", "R1", str(tmp_path / "o.pdf"))
        assert http.ranges == ["bytes=0-3", "bytes=4-7"]


class TestCommandsSayEachWait:
    def test_cli_errors_enters_retry_notices(self, capsys):
        call = Flaky([http_error(503, "unavailable")])
        with cli._cli_errors():
            with_retry(call, sleep=lambda s: None, jitter=lambda: 0.0)
        assert capsys.readouterr().err == (
            "Google API returned 503; retrying in 1s (attempt 2 of 5)\n"
        )

    def test_an_inner_block_still_wins(self):
        seen: list[RetryNotice] = []
        call = Flaky([http_error(503, "unavailable")])
        with cli._cli_errors(), retry_notices(seen.append):
            with_retry(call, sleep=lambda s: None, jitter=lambda: 0.0)
        assert len(seen) == 1

    def test_ls_prints_a_wait_to_stderr(self, monkeypatch, no_wait, capsys):
        drive = FakeDriveFiles(
            [
                {"id": "F", "name": "refs", "mimeType": FOLDER_MIME},
                {
                    "id": "A",
                    "name": "a.txt",
                    "mimeType": "text/plain",
                    "parents": ["F"],
                },
            ]
        )
        answers: list[Any] = [http_error(503, "unavailable")]
        real_list = drive._list

        def flaky_list(kwargs):
            if answers:
                raise answers.pop(0)
            return real_list(kwargs)

        monkeypatch.setattr(drive, "_list", flaky_list)
        monkeypatch.setattr(
            "gdrives.auth.build_drive_service", lambda scopes=None: drive
        )
        cli.ls(drive_id="F", depth=1, save_as=None, shared_with_me=False, newline=None)
        captured = capsys.readouterr()
        assert "a.txt" in captured.out
        assert "Google API returned 503; retrying in 1s (attempt 2 of 5)" in (
            captured.err
        )

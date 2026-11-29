from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import requests

from wheresmymoney import drive_inbox
from wheresmymoney.drive_inbox import (
    DRIVE_API,
    DRIVE_SCOPE,
    FOLDER_MIME,
    GOOGLE_SHEET_MIME,
    SHORTCUT_MIME,
    XLSX_MIME,
    DriveFile,
    DriveInboxError,
    GoogleDriveInbox,
    escape_query_value,
    sanitize_file_name,
)


INBOX_ID = "inbox123"
SA_EMAIL = "importer@progetto.iam.gserviceaccount.com"


@dataclass
class FakeResponse:
    status_code: int = 200
    payload: Any = None
    content: bytes = b""

    def json(self) -> Any:
        if self.payload is None:
            raise ValueError("no json")
        return self.payload

    @property
    def text(self) -> str:
        if self.payload is not None:
            return json.dumps(self.payload)
        return self.content.decode("utf-8", errors="replace")


@dataclass
class RecordedRequest:
    method: str
    path: str
    params: dict[str, str]
    json: Any
    timeout: Any


Handler = Callable[[RecordedRequest], FakeResponse]


@dataclass
class FakeSession:
    """Registra le richieste e risponde con risposte preconfigurate per (metodo, path).

    Il valore di una rotta puo' essere una FakeResponse fissa, una lista di risposte
    consumate in ordine, oppure una funzione che riceve la richiesta registrata.
    """

    routes: dict[tuple[str, str], FakeResponse | list[FakeResponse] | Handler] = field(
        default_factory=dict
    )
    requests: list[RecordedRequest] = field(default_factory=list)

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        assert url.startswith(DRIVE_API), url
        recorded = RecordedRequest(
            method=method,
            path=url[len(DRIVE_API):],
            params=dict(kwargs.get("params") or {}),
            json=kwargs.get("json"),
            timeout=kwargs.get("timeout"),
        )
        self.requests.append(recorded)
        route = self.routes.get((method, recorded.path))
        if route is None:
            raise AssertionError(f"Richiesta inattesa: {method} {recorded.path} {recorded.params}")
        if isinstance(route, list):
            if not route:
                raise AssertionError(f"Risposte esaurite per {method} {recorded.path}")
            return route.pop(0)
        if callable(route):
            return route(recorded)
        return route

    def calls(self, method: str, path: str) -> list[RecordedRequest]:
        return [item for item in self.requests if item.method == method and item.path == path]


def _item(
    file_id: str,
    name: str,
    mime_type: str = XLSX_MIME,
    modified: str | None = "2026-11-01T10:00:00.000Z",
) -> dict[str, Any]:
    item: dict[str, Any] = {"id": file_id, "name": name, "mimeType": mime_type, "parents": ["x"]}
    if modified is not None:
        item["modifiedTime"] = modified
    return item


def _children_handler(
    children_by_folder: dict[str, list[list[dict[str, Any]]]],
) -> Handler:
    """Risponde a GET /files in base alla cartella nel parametro q, con paginazione."""

    def handler(request: RecordedRequest) -> FakeResponse:
        query = request.params["q"]
        folder_id = next(
            (candidate for candidate in children_by_folder if query.startswith(f"'{candidate}' in parents")),
            None,
        )
        if folder_id is None:
            raise AssertionError(f"Query inattesa: {query}")
        pages = children_by_folder[folder_id]
        page_index = int(request.params.get("pageToken", "page-0").split("-")[1])
        payload: dict[str, Any] = {"files": pages[page_index]}
        if page_index + 1 < len(pages):
            payload["nextPageToken"] = f"page-{page_index + 1}"
        return FakeResponse(payload=payload)

    return handler


def _inbox(session: FakeSession, **kwargs: Any) -> GoogleDriveInbox:
    kwargs.setdefault("service_account_email", SA_EMAIL)
    kwargs.setdefault("sleep_func", lambda _seconds: None)
    return GoogleDriveInbox(session, INBOX_ID, **kwargs)


def _file(
    file_id: str = "f1",
    name: str = "estratto.xlsx",
    mime_type: str = XLSX_MIME,
    parent_id: str = INBOX_ID,
) -> DriveFile:
    return DriveFile(id=file_id, name=name, mime_type=mime_type, parent_id=parent_id)


# --------------------------------------------------------------------------- listing


def test_list_statement_files_follows_pagination_with_drive_v3_params() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): _children_handler(
                {
                    INBOX_ID: [
                        [_item("a", "mattia_ottobre.xlsx", modified="2026-10-01T08:00:00Z")],
                        [_item("b", "lisa_ottobre.xls", "application/vnd.ms-excel", "2026-10-02T08:00:00Z")],
                    ]
                }
            )
        }
    )

    files = _inbox(session).list_statement_files()

    assert [item.id for item in files] == ["a", "b"]
    assert files[0] == DriveFile(
        id="a",
        name="mattia_ottobre.xlsx",
        mime_type=XLSX_MIME,
        parent_id=INBOX_ID,
        folder_hint=None,
        modified_time="2026-10-01T08:00:00Z",
    )
    first, second = session.calls("GET", "/files")
    assert first.params == {
        "q": f"'{INBOX_ID}' in parents and trashed = false",
        "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,parents)",
        "pageSize": "1000",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }
    assert "pageToken" not in first.params
    assert second.params["pageToken"] == "page-1"
    assert second.params["q"] == first.params["q"]


def test_list_statement_files_reads_one_level_of_subfolders_with_hint() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): _children_handler(
                {
                    INBOX_ID: [[_item("sub-lisa", "Lisa", FOLDER_MIME), _item("root-file", "movimenti.xlsx")]],
                    "sub-lisa": [
                        [
                            _item("lisa-file", "export.xls", "application/vnd.ms-excel"),
                            _item("nested", "Archivio", FOLDER_MIME),
                        ]
                    ],
                }
            )
        }
    )

    files = _inbox(session).list_statement_files()

    by_id = {item.id: item for item in files}
    assert set(by_id) == {"root-file", "lisa-file"}
    assert by_id["root-file"].folder_hint is None
    assert by_id["root-file"].parent_id == INBOX_ID
    assert by_id["lisa-file"].folder_hint == "Lisa"
    assert by_id["lisa-file"].parent_id == "sub-lisa"
    queried = [request.params["q"] for request in session.calls("GET", "/files")]
    assert not any(query.startswith("'nested'") for query in queried)


def test_list_statement_files_skips_service_folders_and_shortcuts() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): _children_handler(
                {
                    INBOX_ID: [
                        [
                            _item("done", "importati", FOLDER_MIME),
                            _item("bad", "NON_IMPORTATI", FOLDER_MIME),
                            _item("link", "scorciatoia", SHORTCUT_MIME),
                            _item("ok", "comune_bpm.xlsx"),
                        ]
                    ]
                }
            ),
            ("PATCH", "/files/ok"): FakeResponse(payload={"id": "ok"}),
        }
    )
    inbox = _inbox(session)

    files = inbox.list_statement_files()

    assert [item.id for item in files] == ["ok"]
    queried = [request.params["q"] for request in session.calls("GET", "/files")]
    assert queried == [f"'{INBOX_ID}' in parents and trashed = false"]

    # La cartella di servizio vista nell'elenco viene riusata senza ricerca ne' creazione.
    inbox.move_to_processed(files[0])
    assert len(session.calls("GET", "/files")) == 1
    assert session.calls("POST", "/files") == []
    assert session.calls("PATCH", "/files/ok")[0].params["addParents"] == "done"


def test_list_statement_files_sorts_by_modified_time_then_name() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): _children_handler(
                {
                    INBOX_ID: [
                        [
                            _item("late", "a.xlsx", modified="2026-11-02T00:00:00Z"),
                            _item("early-b", "b.xlsx", modified="2026-11-01T00:00:00Z"),
                            _item("early-a", "a.xlsx", modified="2026-11-01T00:00:00Z"),
                            _item("unknown", "z.xlsx", modified=None),
                        ]
                    ]
                }
            )
        }
    )

    files = _inbox(session).list_statement_files()

    assert [item.id for item in files] == ["unknown", "early-a", "early-b", "late"]
    assert files[0].modified_time is None


# --------------------------------------------------------------------------- download


def test_download_binary_file_uses_alt_media(tmp_path: Path) -> None:
    session = FakeSession(
        routes={("GET", "/files/f1"): FakeResponse(content=b"PK\x03\x04binary")}
    )

    path = _inbox(session).download(_file("f1", "mattia_novembre.xlsx"), tmp_path)

    assert path == tmp_path / "f1" / "mattia_novembre.xlsx"
    assert path.read_bytes() == b"PK\x03\x04binary"
    (request,) = session.requests
    assert request.params == {"alt": "media", "supportsAllDrives": "true"}


def test_download_google_sheet_exports_xlsx_and_appends_extension(tmp_path: Path) -> None:
    session = FakeSession(
        routes={
            ("GET", "/files/sheet1/export"): FakeResponse(content=b"xlsx-1"),
            ("GET", "/files/sheet2/export"): FakeResponse(content=b"xlsx-2"),
        }
    )
    inbox = _inbox(session)

    first = inbox.download(_file("sheet1", "Lisa novembre", GOOGLE_SHEET_MIME), tmp_path)
    second = inbox.download(_file("sheet2", "Conto.XLSX", GOOGLE_SHEET_MIME), tmp_path)

    assert first == tmp_path / "sheet1" / "Lisa novembre.xlsx"
    assert first.read_bytes() == b"xlsx-1"
    assert second == tmp_path / "sheet2" / "Conto.XLSX"
    assert [request.params for request in session.requests] == [
        {"mimeType": XLSX_MIME},
        {"mimeType": XLSX_MIME},
    ]


def test_download_rejects_other_google_apps_files_without_calling_drive(tmp_path: Path) -> None:
    session = FakeSession()

    with pytest.raises(DriveInboxError, match="Google Sheet"):
        _inbox(session).download(
            _file("doc1", "Note", "application/vnd.google-apps.document"), tmp_path
        )

    assert session.requests == []


def test_download_sanitizes_malicious_names_inside_destination(tmp_path: Path) -> None:
    session = FakeSession(routes={("GET", "/files/evil"): FakeResponse(content=b"x")})

    path = _inbox(session).download(_file("evil", "../../..\\etc/passwd.xls"), tmp_path)

    assert path == tmp_path / "evil" / "etc_passwd.xls"
    assert path.resolve().is_relative_to(tmp_path.resolve())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("estratto conto.xlsx", "estratto conto.xlsx"),
        ("../../etc/passwd", "etc_passwd"),
        ("Banche/2026\\mattia.xls", "Banche_2026_mattia.xls"),
        ("..", "file"),
        ("", "file"),
        (".xlsx", "file.xlsx"),
        ('movimenti:11?"*.xls', "movimenti_11___.xls"),
        ("conto.  ", "conto"),
    ],
)
def test_sanitize_file_name(raw: str, expected: str) -> None:
    assert sanitize_file_name(raw) == expected


def test_sanitize_file_name_truncates_long_names_keeping_extension() -> None:
    cleaned = sanitize_file_name("a" * 400 + ".xlsx")

    assert cleaned.endswith(".xlsx")
    assert len(cleaned) <= 150


# --------------------------------------------------------------------------- move


def test_move_creates_service_folder_once_and_reuses_cache() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(payload={"files": []}),
            ("POST", "/files"): FakeResponse(payload={"id": "new-folder", "name": "Importati"}),
            ("PATCH", "/files/f1"): FakeResponse(payload={"id": "f1"}),
            ("PATCH", "/files/f2"): FakeResponse(payload={"id": "f2"}),
        }
    )
    inbox = _inbox(session)

    inbox.move_to_processed(_file("f1"))
    inbox.move_to_processed(_file("f2", parent_id="sub-lisa"))

    (search,) = session.calls("GET", "/files")
    assert search.params["q"] == (
        f"name = 'Importati' and '{INBOX_ID}' in parents "
        f"and mimeType = '{FOLDER_MIME}' and trashed = false"
    )
    assert search.params["supportsAllDrives"] == "true"
    assert search.params["includeItemsFromAllDrives"] == "true"
    (create,) = session.calls("POST", "/files")
    assert create.json == {"name": "Importati", "mimeType": FOLDER_MIME, "parents": [INBOX_ID]}
    assert create.params["supportsAllDrives"] == "true"

    first_move = session.calls("PATCH", "/files/f1")[0]
    assert first_move.json == {}
    assert first_move.params["addParents"] == "new-folder"
    assert first_move.params["removeParents"] == INBOX_ID
    assert first_move.params["supportsAllDrives"] == "true"
    assert session.calls("PATCH", "/files/f2")[0].params["removeParents"] == "sub-lisa"


def test_move_to_rejected_uses_existing_folder_found_by_search() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(
                payload={"files": [{"id": "rejected-folder", "name": "Non_importati"}]}
            ),
            ("PATCH", "/files/f1"): FakeResponse(payload={"id": "f1"}),
        }
    )

    _inbox(session).move_to_rejected(_file("f1"))

    assert "name = 'Non_importati'" in session.calls("GET", "/files")[0].params["q"]
    assert session.calls("POST", "/files") == []
    assert session.calls("PATCH", "/files/f1")[0].params["addParents"] == "rejected-folder"


def test_service_folder_query_escapes_apostrophes_and_backslashes() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(payload={"files": [{"id": "x", "name": "y"}]}),
            ("PATCH", "/files/f1"): FakeResponse(payload={"id": "f1"}),
        }
    )
    inbox = _inbox(session, rejected_folder_name="Non importati dell'anno \\ vecchi")

    inbox.move_to_rejected(_file("f1"))

    query = session.calls("GET", "/files")[0].params["q"]
    assert query.startswith("name = 'Non importati dell\\'anno \\\\ vecchi' and ")


def test_escape_query_value() -> None:
    assert escape_query_value("l'estratto") == "l\\'estratto"
    assert escape_query_value("a\\b") == "a\\\\b"
    assert escape_query_value("a\\'b") == "a\\\\\\'b"


def test_move_error_is_reported_with_status_and_access_hint() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(payload={"files": [{"id": "done", "name": "Importati"}]}),
            ("PATCH", "/files/f1"): FakeResponse(
                status_code=403,
                payload={"error": {"code": 403, "message": "Insufficient permissions for this file"}},
            ),
        }
    )

    with pytest.raises(DriveInboxError) as excinfo:
        _inbox(session).move_to_processed(_file("f1", "mattia.xlsx"))

    message = str(excinfo.value)
    assert "HTTP 403" in message
    assert "Insufficient permissions for this file" in message
    assert SA_EMAIL in message
    assert len(session.calls("PATCH", "/files/f1")) == 1


# --------------------------------------------------------------------------- check_access & errori


def test_check_access_returns_folder_info() -> None:
    session = FakeSession(
        routes={
            ("GET", f"/files/{INBOX_ID}"): FakeResponse(
                payload={
                    "id": INBOX_ID,
                    "name": "Estratti conto",
                    "mimeType": FOLDER_MIME,
                    "capabilities": {"canAddChildren": True},
                }
            )
        }
    )

    info = _inbox(session).check_access()

    assert info.id == INBOX_ID
    assert info.name == "Estratti conto"
    assert info.can_add_children is True
    assert info.service_account_email == SA_EMAIL
    assert session.requests[0].params == {
        "fields": "id,name,mimeType,capabilities(canAddChildren)",
        "supportsAllDrives": "true",
    }


def test_check_access_reports_read_only_folder() -> None:
    session = FakeSession(
        routes={
            ("GET", f"/files/{INBOX_ID}"): FakeResponse(
                payload={"id": INBOX_ID, "name": "Inbox", "mimeType": FOLDER_MIME, "capabilities": {}}
            )
        }
    )

    assert _inbox(session).check_access().can_add_children is False


def test_check_access_404_mentions_service_account_email_and_drive_api() -> None:
    session = FakeSession(
        routes={
            ("GET", f"/files/{INBOX_ID}"): FakeResponse(
                status_code=404,
                payload={"error": {"code": 404, "message": f"File not found: {INBOX_ID}."}},
            )
        }
    )

    with pytest.raises(DriveInboxError) as excinfo:
        _inbox(session).check_access()

    message = str(excinfo.value)
    assert "HTTP 404" in message
    assert f"condividi la cartella con {SA_EMAIL} come Editor" in message
    assert "Google Drive API sia abilitata" in message


def test_check_access_403_without_known_email_points_to_client_email() -> None:
    session = FakeSession(
        routes={
            ("GET", f"/files/{INBOX_ID}"): FakeResponse(
                status_code=403,
                payload={"error": {"code": 403, "message": "Google Drive API has not been used"}},
            )
        }
    )

    with pytest.raises(DriveInboxError, match="client_email"):
        _inbox(session, service_account_email=None).check_access()


def test_check_access_rejects_non_folder_id() -> None:
    session = FakeSession(
        routes={
            ("GET", f"/files/{INBOX_ID}"): FakeResponse(
                payload={"id": INBOX_ID, "name": "mattia.xlsx", "mimeType": XLSX_MIME}
            )
        }
    )

    with pytest.raises(DriveInboxError, match="non e' una cartella"):
        _inbox(session).check_access()


def test_http_error_body_is_truncated() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files/f1"): FakeResponse(status_code=400, content=("errore " * 200).encode())
        }
    )

    with pytest.raises(DriveInboxError) as excinfo:
        _inbox(session).download(_file("f1"), Path("/nonexistent-never-written"))

    message = str(excinfo.value)
    assert "HTTP 400" in message
    assert "Download di 'estratto.xlsx'" in message
    assert len(message) < 400


def test_get_requests_are_retried_on_transient_errors() -> None:
    sleeps: list[float] = []
    session = FakeSession(
        routes={
            ("GET", "/files"): [
                FakeResponse(status_code=503, payload={"error": {"message": "backend error"}}),
                FakeResponse(status_code=429, payload={"error": {"message": "rate limit"}}),
                FakeResponse(payload={"files": [_item("a", "a.xlsx")]}),
            ]
        }
    )

    files = _inbox(session, sleep_func=sleeps.append, retry_backoff_seconds=0.5).list_statement_files()

    assert [item.id for item in files] == ["a"]
    assert sleeps == [0.5, 1.0]


def test_get_retries_are_bounded() -> None:
    session = FakeSession(
        routes={("GET", "/files"): FakeResponse(status_code=500, payload={"error": {"message": "boom"}})}
    )

    with pytest.raises(DriveInboxError, match="HTTP 500: boom"):
        _inbox(session, max_retries=1).list_statement_files()

    assert len(session.requests) == 2


def test_writes_are_not_retried() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(payload={"files": []}),
            ("POST", "/files"): FakeResponse(status_code=503, payload={"error": {"message": "busy"}}),
        }
    )

    with pytest.raises(DriveInboxError, match="HTTP 503"):
        _inbox(session).move_to_processed(_file())

    assert len(session.calls("POST", "/files")) == 1


def test_network_errors_become_drive_inbox_errors() -> None:
    class BrokenSession:
        def __init__(self) -> None:
            self.calls = 0

        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            self.calls += 1
            raise requests.ConnectionError("connessione rifiutata")

    session = BrokenSession()

    with pytest.raises(DriveInboxError, match="errore di rete"):
        _inbox(session, max_retries=2).check_access()  # type: ignore[arg-type]

    assert session.calls == 3


def test_every_request_carries_the_timeout(tmp_path: Path) -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(payload={"files": [_item("a", "a.xlsx")]}),
            ("GET", "/files/a"): FakeResponse(content=b"x"),
        }
    )
    inbox = _inbox(session, timeout=12.5)

    inbox.download(inbox.list_statement_files()[0], tmp_path)

    assert {request.timeout for request in session.requests} == {12.5}


# --------------------------------------------------------------------------- from_service_account


def test_from_service_account_builds_authorized_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import google.auth.transport.requests as google_requests
    from google.oauth2 import service_account

    captured: dict[str, Any] = {}

    class FakeCredentials:
        service_account_email = SA_EMAIL

    def fake_from_file(filename: str, **kwargs: Any) -> FakeCredentials:
        captured["filename"] = filename
        captured["scopes"] = kwargs.get("scopes")
        return FakeCredentials()

    class FakeAuthorizedSession:
        def __init__(self, credentials: object) -> None:
            captured["credentials"] = credentials

    monkeypatch.setattr(service_account.Credentials, "from_service_account_file", fake_from_file)
    monkeypatch.setattr(google_requests, "AuthorizedSession", FakeAuthorizedSession)
    key_path = tmp_path / "sa.json"

    inbox = GoogleDriveInbox.from_service_account(
        key_path, INBOX_ID, processed_folder_name="Fatti", timeout=5.0
    )

    assert captured["filename"] == str(key_path)
    assert captured["scopes"] == [DRIVE_SCOPE]
    assert isinstance(captured["credentials"], FakeCredentials)
    assert inbox.service_account_email == SA_EMAIL
    assert inbox.processed_folder_name == "Fatti"
    assert inbox.rejected_folder_name == "Non_importati"
    assert inbox.folder_id == INBOX_ID


def test_from_service_account_missing_or_invalid_file(tmp_path: Path) -> None:
    with pytest.raises(DriveInboxError, match="non trovato"):
        GoogleDriveInbox.from_service_account(tmp_path / "manca.json", INBOX_ID)

    broken = tmp_path / "rotto.json"
    broken.write_text("{non json", encoding="utf-8")
    with pytest.raises(DriveInboxError, match="non valido"):
        GoogleDriveInbox.from_service_account(broken, INBOX_ID)


def test_constructor_validates_folder_names() -> None:
    with pytest.raises(DriveInboxError):
        GoogleDriveInbox(FakeSession(), INBOX_ID, processed_folder_name="X", rejected_folder_name="x")
    with pytest.raises(DriveInboxError):
        GoogleDriveInbox(FakeSession(), "  ")


def test_module_does_not_import_google_auth_at_import_time() -> None:
    source = Path(drive_inbox.__file__).read_text(encoding="utf-8")
    top_level_imports = [
        line for line in source.splitlines() if line.startswith(("import ", "from "))
    ]
    assert not any("google" in line for line in top_level_imports)

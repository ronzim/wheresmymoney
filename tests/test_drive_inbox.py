from __future__ import annotations

import json
import logging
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
    SHORTCUT_IGNORED_REASON,
    SHORTCUT_MIME,
    XLS_MIME,
    XLSX_MIME,
    DriveFile,
    DriveFileState,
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
        "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,md5Checksum,parents)",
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

    inbox = _inbox(session)
    files = inbox.list_statement_files()

    by_id = {item.id: item for item in files}
    assert set(by_id) == {"root-file", "lisa-file"}
    assert by_id["root-file"].folder_hint is None
    assert by_id["root-file"].parent_id == INBOX_ID
    assert by_id["lisa-file"].folder_hint == "Lisa"
    assert by_id["lisa-file"].parent_id == "sub-lisa"
    queried = [request.params["q"] for request in session.calls("GET", "/files")]
    assert not any(query.startswith("'nested'") for query in queried)
    # La cartella di secondo livello non viene letta, ma viene segnalata.
    assert [path for path, _reason in inbox.ignored_items] == ["Lisa/Archivio/"]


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
    # Le cartelle di servizio non sono "ignorate"; la scorciatoia si'.
    assert inbox.ignored_items == [("scorciatoia", SHORTCUT_IGNORED_REASON)]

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


def test_list_statement_files_reports_shortcuts_and_nested_folders(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # C6/C17: una scorciatoia nell'inbox e un file in inbox/Fineco/2026/ davano [] in silenzio.
    session = FakeSession(
        routes={
            ("GET", "/files"): _children_handler(
                {
                    INBOX_ID: [
                        [
                            _item("short-root", "estratto_lisa.xlsx", SHORTCUT_MIME),
                            _item("sub-fineco", "Fineco", FOLDER_MIME),
                        ]
                    ],
                    "sub-fineco": [
                        [
                            _item("nested-2026", "2026", FOLDER_MIME),
                            _item("short-sub", "ottobre.xlsx", SHORTCUT_MIME),
                        ]
                    ],
                }
            )
        }
    )
    inbox = _inbox(session)

    with caplog.at_level(logging.WARNING, logger=drive_inbox.LOGGER.name):
        files = inbox.list_statement_files()

    assert files == []
    assert inbox.ignored_items == [
        ("estratto_lisa.xlsx", SHORTCUT_IGNORED_REASON),
        (
            "Fineco/2026/",
            "cartella di secondo livello non letta: sposta i file direttamente in "
            "'Fineco/' o nell'inbox",
        ),
        ("Fineco/ottobre.xlsx", SHORTCUT_IGNORED_REASON),
    ]
    assert "scorciatoia Drive" in SHORTCUT_IGNORED_REASON
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 3
    assert any("Fineco/2026/" in record.getMessage() for record in warnings)
    # Il secondo livello non viene comunque letto.
    queried = [request.params["q"] for request in session.calls("GET", "/files")]
    assert not any(query.startswith("'nested-2026'") for query in queried)


def test_ignored_items_are_reset_at_each_listing() -> None:
    listings = [
        [_item("short", "collegamento", SHORTCUT_MIME)],
        [_item("ok", "comune_bpm.xlsx")],
    ]
    session = FakeSession(
        routes={("GET", "/files"): lambda _request: FakeResponse(payload={"files": listings.pop(0)})}
    )
    inbox = _inbox(session)
    assert inbox.ignored_items == []

    inbox.list_statement_files()
    assert [path for path, _reason in inbox.ignored_items] == ["collegamento"]

    files = inbox.list_statement_files()
    assert [item.id for item in files] == ["ok"]
    assert inbox.ignored_items == []


def test_list_statement_files_reads_md5_checksum() -> None:
    # C7/C16: il checksum serve per accorgersi di un file sostituito dopo il piano.
    item = _item("a", "mattia.xlsx")
    item["md5Checksum"] = "0123456789abcdef"
    session = FakeSession(
        routes={
            ("GET", "/files"): _children_handler(
                {INBOX_ID: [[item, _item("sheet", "Lisa", GOOGLE_SHEET_MIME)]]}
            )
        }
    )

    files = {drive_file.id: drive_file for drive_file in _inbox(session).list_statement_files()}

    assert files["a"].md5_checksum == "0123456789abcdef"
    assert files["sheet"].md5_checksum is None
    assert "md5Checksum" in session.requests[0].params["fields"]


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
    ("name", "mime_type", "expected_local_name"),
    [
        # C9: export validi senza estensione o con un punto nel nome.
        ("Estratto conto novembre", XLSX_MIME, "Estratto conto novembre.xlsx"),
        ("Movimenti 30.11.2026", XLS_MIME, "Movimenti 30.11.2026.xls"),
        # Nomi gia' con estensione Excel: invariati, anche se non coincide col MIME.
        ("mattia.XLSX", XLSX_MIME, "mattia.XLSX"),
        ("export.xls", XLSX_MIME, "export.xls"),
        # MIME generici o sconosciuti: invariati.
        ("movimenti", "application/octet-stream", "movimenti"),
        ("estratto.pdf", "application/pdf", "estratto.pdf"),
    ],
)
def test_download_binary_file_takes_extension_from_mime_type(
    tmp_path: Path, name: str, mime_type: str, expected_local_name: str
) -> None:
    session = FakeSession(routes={("GET", "/files/f1"): FakeResponse(content=b"data")})

    path = _inbox(session).download(_file("f1", name, mime_type), tmp_path)

    assert path == tmp_path / "f1" / expected_local_name
    assert path.read_bytes() == b"data"


def test_download_xlsx_without_extension_is_parseable(tmp_path: Path) -> None:
    from wheresmymoney.parsers import detect_parser

    session = FakeSession(routes={("GET", "/files/f1"): FakeResponse(content=b"PK")})

    path = _inbox(session).download(_file("f1", "Estratto conto novembre", XLSX_MIME), tmp_path)

    assert path.suffix == ".xlsx"
    # Prima della correzione detect_parser falliva con "Unsupported file extension".
    try:
        detect_parser(path)
    except Exception as exc:  # contenuto finto: conta solo che non sia l'errore di estensione
        assert "Unsupported file extension" not in str(exc)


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


def _service_folder_search_handler(existing: dict[str, str]) -> Handler:
    """Risponde alla ricerca per nome delle cartelle di servizio (``name = '<nome>' ...``)."""

    def handler(request: RecordedRequest) -> FakeResponse:
        query = request.params["q"]
        for folder_name, folder_id in existing.items():
            if query.startswith(f"name = '{folder_name}' "):
                return FakeResponse(payload={"files": [{"id": folder_id, "name": folder_name}]})
        return FakeResponse(payload={"files": []})

    return handler


def test_ensure_service_folders_finds_or_creates_both_and_caches() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): _service_folder_search_handler({"Importati": "done-id"}),
            ("POST", "/files"): FakeResponse(payload={"id": "rejected-id", "name": "Non_importati"}),
        }
    )
    inbox = _inbox(session)

    folders = inbox.ensure_service_folders()

    assert folders == {"Importati": "done-id", "Non_importati": "rejected-id"}
    (create,) = session.calls("POST", "/files")
    assert create.json == {"name": "Non_importati", "mimeType": FOLDER_MIME, "parents": [INBOX_ID]}
    request_count = len(session.requests)

    assert inbox.ensure_service_folders() == folders
    assert len(session.requests) == request_count


def test_ensure_service_folders_reuses_ids_seen_in_listing() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): _children_handler(
                {
                    INBOX_ID: [
                        [
                            _item("done", "Importati", FOLDER_MIME),
                            _item("bad", "Non_importati", FOLDER_MIME),
                        ]
                    ]
                }
            )
        }
    )
    inbox = _inbox(session)
    inbox.list_statement_files()

    assert inbox.ensure_service_folders() == {"Importati": "done", "Non_importati": "bad"}
    assert len(session.requests) == 1


def _storage_quota_403() -> FakeResponse:
    return FakeResponse(
        status_code=403,
        payload={
            "error": {
                "code": 403,
                "message": "Service Accounts do not have storage quota.",
                "errors": [{"reason": "storageQuotaExceeded"}],
            }
        },
    )


def test_ensure_service_folders_creation_refused_asks_to_create_them_by_hand() -> None:
    # C4: i service account recenti non possono possedere file: la creazione fallisce con 403.
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(payload={"files": []}),
            ("POST", "/files"): _storage_quota_403(),
        }
    )

    with pytest.raises(DriveInboxError) as excinfo:
        _inbox(session).ensure_service_folders()

    message = str(excinfo.value)
    assert "Creazione della cartella 'Importati'" in message
    assert "HTTP 403" in message
    assert "storage quota" in message
    assert "Crea a mano le sottocartelle 'Importati' e 'Non_importati'" in message
    assert "service account recenti non possono possedere file su Drive" in message
    # Il suggerimento generico di condivisione sarebbe fuorviante: l'Editor c'e' gia'.
    assert "come Editor" not in message
    assert len(session.calls("POST", "/files")) == 1


def test_move_when_service_folder_cannot_be_created_asks_to_create_it_by_hand() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(payload={"files": []}),
            ("POST", "/files"): _storage_quota_403(),
        }
    )

    with pytest.raises(DriveInboxError, match="Crea a mano le sottocartelle") as excinfo:
        _inbox(session, rejected_folder_name="Scartati").move_to_rejected(_file("f1"))

    assert "'Importati' e 'Scartati'" in str(excinfo.value)
    assert session.calls("PATCH", "/files/f1") == []


def test_service_folder_creation_network_error_also_hints_manual_creation() -> None:
    class Session(FakeSession):
        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            if method == "POST":
                raise requests.ConnectionError("connessione interrotta")
            return super().request(method, url, **kwargs)

    session = Session(routes={("GET", "/files"): FakeResponse(payload={"files": []})})

    with pytest.raises(DriveInboxError) as excinfo:
        _inbox(session).move_to_processed(_file("f1"))

    message = str(excinfo.value)
    assert "errore di rete" in message
    assert "Crea a mano le sottocartelle" in message


def test_service_folder_creation_without_id_hints_manual_creation() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(payload={"files": []}),
            ("POST", "/files"): FakeResponse(payload={"name": "Importati"}),
        }
    )

    with pytest.raises(DriveInboxError, match="senza id.*Crea a mano"):
        _inbox(session).ensure_service_folders()


# --------------------------------------------------------------------------- stato del file


def test_get_file_state_reads_current_metadata() -> None:
    # C7/C16: apply deve poter verificare che il file sia ancora quello visto dal piano.
    session = FakeSession(
        routes={
            ("GET", "/files/f1"): FakeResponse(
                payload={
                    "id": "f1",
                    "parents": [INBOX_ID],
                    "modifiedTime": "2026-11-01T10:00:00.000Z",
                    "md5Checksum": "abc123",
                    "trashed": False,
                }
            )
        }
    )

    state = _inbox(session).get_file_state(_file("f1"))

    assert state == DriveFileState(
        parents=(INBOX_ID,),
        modified_time="2026-11-01T10:00:00.000Z",
        md5_checksum="abc123",
        trashed=False,
    )
    (request,) = session.requests
    assert request.params == {
        "fields": "id,parents,modifiedTime,md5Checksum,trashed",
        "supportsAllDrives": "true",
    }


def test_get_file_state_detects_trashed_moved_file_without_checksum() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files/sheet"): FakeResponse(
                payload={"id": "sheet", "parents": ["sub-lisa"], "trashed": True}
            )
        }
    )

    state = _inbox(session).get_file_state(_file("sheet", "Lisa", GOOGLE_SHEET_MIME))

    assert state.parents == ("sub-lisa",)
    assert INBOX_ID not in state.parents
    assert state.trashed is True
    assert state.modified_time is None
    assert state.md5_checksum is None


def test_get_file_state_missing_file_raises_clear_error() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files/gone"): FakeResponse(
                status_code=404,
                payload={"error": {"code": 404, "message": "File not found: gone."}},
            )
        }
    )

    with pytest.raises(DriveInboxError, match="file non piu' presente su Drive") as excinfo:
        _inbox(session).get_file_state(_file("gone", "mattia.xlsx"))

    assert "'mattia.xlsx'" in str(excinfo.value)
    assert len(session.requests) == 1


def test_get_file_state_other_errors_keep_status() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files/f1"): FakeResponse(
                status_code=403, payload={"error": {"message": "The user does not have access"}}
            )
        }
    )

    with pytest.raises(DriveInboxError, match="HTTP 403"):
        _inbox(session).get_file_state(_file("f1"))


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
    # Capability di spostamento assente: si assume True; nessun driveId: "Il mio Drive".
    assert info.can_move_children is True
    assert info.in_shared_drive is False
    assert session.requests[0].params == {
        "fields": "id,name,mimeType,driveId,capabilities(canAddChildren,canMoveChildrenWithinDrive)",
        "supportsAllDrives": "true",
    }


def test_check_access_reports_shared_drive_contributor_that_cannot_move() -> None:
    # C5: un "Collaboratore" di un Drive condiviso puo' aggiungere file ma non spostarli.
    session = FakeSession(
        routes={
            ("GET", f"/files/{INBOX_ID}"): FakeResponse(
                payload={
                    "id": INBOX_ID,
                    "name": "Estratti conto",
                    "mimeType": FOLDER_MIME,
                    "driveId": "0ASharedDrive",
                    "capabilities": {
                        "canAddChildren": True,
                        "canMoveChildrenWithinDrive": False,
                    },
                }
            )
        }
    )

    info = _inbox(session).check_access()

    assert info.can_add_children is True
    assert info.can_move_children is False
    assert info.in_shared_drive is True


def test_check_access_my_drive_editor_can_move() -> None:
    session = FakeSession(
        routes={
            ("GET", f"/files/{INBOX_ID}"): FakeResponse(
                payload={
                    "id": INBOX_ID,
                    "name": "Estratti conto",
                    "mimeType": FOLDER_MIME,
                    "capabilities": {
                        "canAddChildren": True,
                        "canMoveChildrenWithinDrive": True,
                    },
                }
            )
        }
    )

    info = _inbox(session).check_access()

    assert (info.can_add_children, info.can_move_children, info.in_shared_drive) == (
        True,
        True,
        False,
    )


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


def _rate_limit_403(reason: str = "userRateLimitExceeded", *, in_details: bool = False) -> FakeResponse:
    error: dict[str, Any] = {"code": 403, "message": "User Rate Limit Exceeded"}
    if in_details:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    else:
        error["errors"] = [{"domain": "usageLimits", "reason": reason}]
    return FakeResponse(status_code=403, payload={"error": error})


@pytest.mark.parametrize(
    "throttled",
    [
        _rate_limit_403("userRateLimitExceeded"),
        _rate_limit_403("rateLimitExceeded"),
        _rate_limit_403("RATE_LIMIT_EXCEEDED", in_details=True),
    ],
)
def test_get_requests_are_retried_on_403_rate_limit(throttled: FakeResponse) -> None:
    # C8: Drive segnala il throttling anche come 403: va ritentato come un 429.
    sleeps: list[float] = []
    session = FakeSession(
        routes={("GET", "/files"): [throttled, FakeResponse(payload={"files": [_item("a", "a.xlsx")]})]}
    )

    files = _inbox(session, sleep_func=sleeps.append, retry_backoff_seconds=0.5).list_statement_files()

    assert [item.id for item in files] == ["a"]
    assert sleeps == [0.5]


def test_persistent_403_rate_limit_is_not_reported_as_sharing_problem() -> None:
    session = FakeSession(routes={("GET", "/files"): _rate_limit_403()})

    with pytest.raises(DriveInboxError) as excinfo:
        _inbox(session, max_retries=2).list_statement_files()

    message = str(excinfo.value)
    assert len(session.requests) == 3
    assert "HTTP 403" in message
    assert "User Rate Limit Exceeded" in message
    assert "Riprova tra qualche minuto" in message
    assert "come Editor" not in message
    assert SA_EMAIL not in message


def test_check_access_retries_403_rate_limit_without_sharing_hint() -> None:
    folder = FakeResponse(
        payload={"id": INBOX_ID, "name": "Inbox", "mimeType": FOLDER_MIME, "capabilities": {}}
    )
    session = FakeSession(routes={("GET", f"/files/{INBOX_ID}"): [_rate_limit_403(), folder]})
    assert _inbox(session).check_access().name == "Inbox"

    session = FakeSession(routes={("GET", f"/files/{INBOX_ID}"): _rate_limit_403()})
    with pytest.raises(DriveInboxError) as excinfo:
        _inbox(session, max_retries=1).check_access()
    assert len(session.requests) == 2
    assert "non accessibile" not in str(excinfo.value)
    assert "come Editor" not in str(excinfo.value)


def test_403_permission_errors_are_not_retried() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(
                status_code=403,
                payload={
                    "error": {
                        "message": "Insufficient permissions",
                        "errors": [{"reason": "insufficientFilePermissions"}],
                    }
                },
            )
        }
    )

    with pytest.raises(DriveInboxError, match="come Editor"):
        _inbox(session, max_retries=2).list_statement_files()

    assert len(session.requests) == 1


def test_rate_limited_writes_are_not_retried_and_not_misdiagnosed() -> None:
    session = FakeSession(
        routes={
            ("GET", "/files"): FakeResponse(payload={"files": []}),
            ("POST", "/files"): _rate_limit_403(),
        }
    )

    with pytest.raises(DriveInboxError, match="Riprova tra qualche minuto") as excinfo:
        _inbox(session).ensure_service_folders()

    assert len(session.calls("POST", "/files")) == 1
    assert "Crea a mano" not in str(excinfo.value)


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

"""Client minimale della Google Drive REST API v3 per la cartella "inbox" degli estratti conto.

L'utente carica gli export delle banche (.xlsx / .xls / Google Sheet) in UNA cartella Drive
condivisa con il service account come Editor. Questo modulo:

- elenca i file in attesa (figli diretti della cartella e, un livello sotto, delle
  sottocartelle il cui nome viene usato come suggerimento del conto),
- li scarica in locale (i Google Sheet vengono esportati in .xlsx),
- a import concluso li sposta nelle sottocartelle di servizio ``Importati`` /
  ``Non_importati`` (create al primo utilizzo direttamente sotto la cartella inbox).

Nessuna dipendenza oltre a google-auth + requests: la sessione e' una
``google.auth.transport.requests.AuthorizedSession`` (cioe' una ``requests.Session``),
iniettabile per i test.
"""

from __future__ import annotations

import functools
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import requests


LOGGER = logging.getLogger(__name__)

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
DRIVE_API = "https://www.googleapis.com/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
GOOGLE_SHEET_MIME = "application/vnd.google-apps.spreadsheet"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

GOOGLE_APPS_MIME_PREFIX = "application/vnd.google-apps."
LIST_FIELDS = "nextPageToken,files(id,name,mimeType,modifiedTime,parents)"
LIST_PAGE_SIZE = 1000
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_MAX_ERROR_BODY_CHARS = 300
_MAX_FILE_NAME_CHARS = 150
_FORBIDDEN_FILE_NAME_CHARS = re.compile(r'[<>:"|?*\x00-\x1f\x7f]')


class DriveInboxError(RuntimeError):
    pass


@dataclass(frozen=True)
class DriveFile:
    id: str
    name: str
    mime_type: str
    parent_id: str
    folder_hint: str | None = None
    modified_time: str | None = None

    @property
    def is_google_sheet(self) -> bool:
        return self.mime_type == GOOGLE_SHEET_MIME


@dataclass(frozen=True)
class DriveFolderInfo:
    id: str
    name: str
    can_add_children: bool
    service_account_email: str | None


class DriveInbox(Protocol):
    def list_statement_files(self) -> list[DriveFile]:
        ...

    def download(self, file: DriveFile, destination_dir: Path) -> Path:
        ...

    def move_to_processed(self, file: DriveFile) -> None:
        ...

    def move_to_rejected(self, file: DriveFile) -> None:
        ...


class ResponseLike(Protocol):
    status_code: int
    content: bytes
    text: str

    def json(self) -> Any:
        ...


class SessionLike(Protocol):
    def request(self, method: str, url: str, **kwargs: Any) -> ResponseLike:
        ...


class GoogleDriveInbox:
    """Implementazione di :class:`DriveInbox` sulla Drive REST API v3.

    Tutte le chiamate usano ``supportsAllDrives`` dove previsto, quindi la cartella
    puo' stare sia in "Il mio Drive" sia in un Drive condiviso. Le GET fallite per
    errori transitori (429/5xx o rete) vengono ritentate ``max_retries`` volte con
    backoff esponenziale; le scritture (creazione cartella, spostamento) no, per
    non duplicare effetti.
    """

    def __init__(
        self,
        session: SessionLike,
        folder_id: str,
        *,
        processed_folder_name: str = "Importati",
        rejected_folder_name: str = "Non_importati",
        service_account_email: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 1.0,
        sleep_func: Callable[[float], None] = time.sleep,
    ) -> None:
        if not folder_id or not folder_id.strip():
            raise DriveInboxError("ID della cartella Drive mancante")
        if processed_folder_name.casefold() == rejected_folder_name.casefold():
            raise DriveInboxError(
                "Le cartelle per i file importati e non importati devono avere nomi diversi"
            )
        self._session = session
        self.folder_id = folder_id.strip()
        self.processed_folder_name = processed_folder_name
        self.rejected_folder_name = rejected_folder_name
        self.service_account_email = service_account_email
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._retry_backoff_seconds = retry_backoff_seconds
        self._sleep = sleep_func
        self._service_folder_ids: dict[str, str] = {}

    @classmethod
    def from_service_account(
        cls,
        service_account_json: Path,
        folder_id: str,
        **kwargs: Any,
    ) -> "GoogleDriveInbox":
        """Crea il client autenticato con il JSON del service account (scope Drive completo)."""
        # Import locali: i test e i moduli che non toccano Drive non richiedono credenziali.
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        path = Path(service_account_json)
        try:
            credentials = service_account.Credentials.from_service_account_file(
                str(path),
                scopes=[DRIVE_SCOPE],
            )
        except FileNotFoundError as exc:
            raise DriveInboxError(f"File JSON del service account non trovato: {path}") from exc
        except ValueError as exc:
            raise DriveInboxError(
                f"File JSON del service account non valido ({path}): {exc}"
            ) from exc

        kwargs.setdefault("service_account_email", credentials.service_account_email)
        return cls(AuthorizedSession(credentials), folder_id, **kwargs)

    # ------------------------------------------------------------------ API pubblica

    def check_access(self) -> DriveFolderInfo:
        """Verifica che la cartella inbox esista, sia una cartella e sia raggiungibile.

        ``can_add_children`` e' False se il service account ha solo accesso in lettura:
        in quel caso gli spostamenti in ``Importati`` / ``Non_importati`` falliranno.
        """
        response = self._send(
            "GET",
            f"/files/{self.folder_id}",
            params={
                "fields": "id,name,mimeType,capabilities(canAddChildren)",
                "supportsAllDrives": "true",
            },
            action="Lettura della cartella Drive",
            raise_for_status=False,
        )
        if response.status_code in (401, 403, 404):
            raise DriveInboxError(
                f"Cartella Drive {self.folder_id} non accessibile "
                f"(HTTP {response.status_code}: {_short_error_body(response)}). "
                f"{self._access_hint()}"
            )
        self._raise_for_status(response, "Lettura della cartella Drive")

        payload = self._json(response, "Lettura della cartella Drive")
        mime_type = str(payload.get("mimeType") or "")
        name = str(payload.get("name") or self.folder_id)
        if mime_type != FOLDER_MIME:
            raise DriveInboxError(
                f"L'ID configurato ({self.folder_id}) corrisponde a '{name}', che non e' una "
                f"cartella (tipo {mime_type or 'sconosciuto'}): usa l'ID della cartella, cioe' la "
                "parte finale dell'URL https://drive.google.com/drive/folders/<ID>"
            )
        capabilities = payload.get("capabilities")
        can_add_children = bool(
            isinstance(capabilities, Mapping) and capabilities.get("canAddChildren")
        )
        return DriveFolderInfo(
            id=str(payload.get("id") or self.folder_id),
            name=name,
            can_add_children=can_add_children,
            service_account_email=self.service_account_email,
        )

    def list_statement_files(self) -> list[DriveFile]:
        """Elenca i file da importare, ordinati per (data di modifica, nome).

        - figli diretti della cartella inbox (``folder_hint=None``);
        - figli diretti di ogni sottocartella diversa da quelle di servizio
          (``folder_hint`` = nome della sottocartella), un solo livello;
        - cartelle e scorciatoie non sono mai restituite come file.
        """
        service_names = {
            self.processed_folder_name.casefold(),
            self.rejected_folder_name.casefold(),
        }
        files: list[DriveFile] = []
        for item in self._list_children(self.folder_id):
            mime_type = str(item.get("mimeType") or "")
            name = str(item.get("name") or "")
            if mime_type == FOLDER_MIME:
                folder_key = name.casefold()
                if folder_key in service_names:
                    # Riusa la cartella di servizio gia' trovata invece di cercarla di nuovo.
                    self._service_folder_ids.setdefault(folder_key, str(item["id"]))
                    continue
                files.extend(self._files_in_subfolder(str(item["id"]), name))
                continue
            drive_file = self._to_drive_file(item, parent_id=self.folder_id, folder_hint=None)
            if drive_file is not None:
                files.append(drive_file)

        files.sort(key=lambda drive_file: (drive_file.modified_time or "", drive_file.name))
        return files

    def download(self, file: DriveFile, destination_dir: Path) -> Path:
        """Scarica il file in ``destination_dir/<id>/<nome ripulito>`` e ne restituisce il path.

        I Google Sheet vengono esportati in .xlsx; gli altri file Google (Documenti,
        Presentazioni, ...) non contengono estratti conto e sollevano DriveInboxError.
        """
        action = f"Download di '{file.name}'"
        if file.is_google_sheet:
            response = self._send(
                "GET",
                f"/files/{file.id}/export",
                params={"mimeType": XLSX_MIME},
                action=action,
            )
            local_name = sanitize_file_name(file.name)
            if not local_name.casefold().endswith(".xlsx"):
                local_name = sanitize_file_name(f"{local_name}.xlsx")
        elif file.mime_type.startswith(GOOGLE_APPS_MIME_PREFIX):
            raise DriveInboxError(
                f"'{file.name}' e' un file Google di tipo {file.mime_type} che non puo' contenere "
                "un estratto conto: carica l'export della banca (.xlsx/.xls) o un Google Sheet "
                "e togli questo file dalla cartella"
            )
        else:
            response = self._send(
                "GET",
                f"/files/{file.id}",
                params={"alt": "media", "supportsAllDrives": "true"},
                action=action,
            )
            local_name = sanitize_file_name(file.name)

        target_dir = Path(destination_dir) / sanitize_file_name(file.id)
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / local_name
        target_path.write_bytes(response.content)
        LOGGER.info(
            "Drive file downloaded",
            extra={"drive_file_id": file.id, "local_path": str(target_path)},
        )
        return target_path

    def move_to_processed(self, file: DriveFile) -> None:
        self._move(file, self.processed_folder_name)

    def move_to_rejected(self, file: DriveFile) -> None:
        self._move(file, self.rejected_folder_name)

    # ------------------------------------------------------------------ dettagli

    def _files_in_subfolder(self, folder_id: str, folder_name: str) -> list[DriveFile]:
        files: list[DriveFile] = []
        for item in self._list_children(folder_id):
            if str(item.get("mimeType") or "") == FOLDER_MIME:
                continue
            drive_file = self._to_drive_file(item, parent_id=folder_id, folder_hint=folder_name)
            if drive_file is not None:
                files.append(drive_file)
        return files

    @staticmethod
    def _to_drive_file(
        item: Mapping[str, Any],
        *,
        parent_id: str,
        folder_hint: str | None,
    ) -> DriveFile | None:
        mime_type = str(item.get("mimeType") or "")
        if mime_type in (FOLDER_MIME, SHORTCUT_MIME):
            return None
        modified_time = item.get("modifiedTime")
        return DriveFile(
            id=str(item["id"]),
            name=str(item.get("name") or item["id"]),
            mime_type=mime_type,
            # Il genitore da rimuovere allo spostamento e' la cartella che abbiamo elencato.
            parent_id=parent_id,
            folder_hint=folder_hint,
            modified_time=str(modified_time) if modified_time else None,
        )

    def _list_children(self, folder_id: str) -> list[Mapping[str, Any]]:
        params: dict[str, str] = {
            "q": f"'{escape_query_value(folder_id)}' in parents and trashed = false",
            "fields": LIST_FIELDS,
            "pageSize": str(LIST_PAGE_SIZE),
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        items: list[Mapping[str, Any]] = []
        page_token: str | None = None
        while True:
            page_params = dict(params)
            if page_token:
                page_params["pageToken"] = page_token
            response = self._send(
                "GET",
                "/files",
                params=page_params,
                action="Elenco dei file nella cartella Drive",
            )
            payload = self._json(response, "Elenco dei file nella cartella Drive")
            page_files = payload.get("files") or []
            if not isinstance(page_files, list):
                raise DriveInboxError("Risposta inattesa da Drive: 'files' non e' una lista")
            items.extend(item for item in page_files if isinstance(item, Mapping) and item.get("id"))
            page_token = payload.get("nextPageToken") or None
            if not page_token:
                return items

    def _move(self, file: DriveFile, folder_name: str) -> None:
        target_id = self._ensure_service_folder(folder_name)
        if file.parent_id == target_id:
            return
        params = {
            "addParents": target_id,
            "supportsAllDrives": "true",
            "fields": "id,parents",
        }
        if file.parent_id:
            params["removeParents"] = file.parent_id
        self._send(
            "PATCH",
            f"/files/{file.id}",
            params=params,
            json={},
            action=f"Spostamento di '{file.name}' in '{folder_name}'",
        )
        LOGGER.info(
            "Drive file moved",
            extra={"drive_file_id": file.id, "target_folder": folder_name},
        )

    def _ensure_service_folder(self, folder_name: str) -> str:
        cache_key = folder_name.casefold()
        cached = self._service_folder_ids.get(cache_key)
        if cached:
            return cached

        query = (
            f"name = '{escape_query_value(folder_name)}' "
            f"and '{escape_query_value(self.folder_id)}' in parents "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        response = self._send(
            "GET",
            "/files",
            params={
                "q": query,
                "fields": "files(id,name)",
                "pageSize": "10",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
            action=f"Ricerca della cartella '{folder_name}'",
        )
        payload = self._json(response, f"Ricerca della cartella '{folder_name}'")
        found = [
            item
            for item in payload.get("files") or []
            if isinstance(item, Mapping) and item.get("id")
        ]
        if found:
            exact = [item for item in found if item.get("name") == folder_name]
            folder_id = str((exact or found)[0]["id"])
        else:
            response = self._send(
                "POST",
                "/files",
                params={"supportsAllDrives": "true", "fields": "id,name"},
                json={
                    "name": folder_name,
                    "mimeType": FOLDER_MIME,
                    "parents": [self.folder_id],
                },
                action=f"Creazione della cartella '{folder_name}'",
            )
            created = self._json(response, f"Creazione della cartella '{folder_name}'")
            if not created.get("id"):
                raise DriveInboxError(
                    f"Creazione della cartella '{folder_name}': risposta Drive senza id"
                )
            folder_id = str(created["id"])
            LOGGER.info("Drive service folder created", extra={"folder_name": folder_name})

        self._service_folder_ids[cache_key] = folder_id
        return folder_id

    def _send(
        self,
        method: str,
        path: str,
        *,
        action: str,
        params: Mapping[str, str] | None = None,
        json: object | None = None,
        raise_for_status: bool = True,
    ) -> ResponseLike:
        url = f"{DRIVE_API}{path}"
        attempts = 1 + (self._max_retries if method == "GET" else 0)
        for attempt in range(1, attempts + 1):
            is_last_attempt = attempt == attempts
            try:
                kwargs: dict[str, Any] = {"params": dict(params or {}), "timeout": self._timeout}
                if json is not None:
                    kwargs["json"] = json
                response = self._session.request(method, url, **kwargs)
            except (requests.RequestException, *_google_auth_errors().transport) as exc:
                if not is_last_attempt:
                    self._wait_before_retry(attempt, action, exc.__class__.__name__)
                    continue
                raise DriveInboxError(
                    f"{action}: errore di rete verso Google Drive ({exc.__class__.__name__}: {exc})"
                ) from exc
            except _google_auth_errors().auth as exc:
                raise DriveInboxError(
                    f"{action}: autenticazione Google fallita ({exc}). "
                    "Verifica il file JSON del service account e l'orologio di sistema."
                ) from exc

            if response.status_code in RETRYABLE_STATUS_CODES and not is_last_attempt:
                self._wait_before_retry(attempt, action, f"HTTP {response.status_code}")
                continue
            if raise_for_status:
                self._raise_for_status(response, action)
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    def _wait_before_retry(self, attempt: int, action: str, reason: str) -> None:
        delay = self._retry_backoff_seconds * (2 ** (attempt - 1))
        LOGGER.warning(
            "Transient Google Drive error, retrying",
            extra={"action": action, "reason": reason, "attempt": attempt, "delay_seconds": delay},
        )
        self._sleep(delay)

    def _raise_for_status(self, response: ResponseLike, action: str) -> None:
        status = response.status_code
        if 200 <= status < 300:
            return
        message = f"{action}: HTTP {status}: {_short_error_body(response)}"
        if status in (401, 403, 404):
            message = f"{message}. {self._access_hint()}"
        raise DriveInboxError(message)

    def _access_hint(self) -> str:
        account = self.service_account_email or (
            "l'e-mail del service account (campo client_email del file JSON)"
        )
        return (
            f"Controlla l'ID della cartella, condividi la cartella con {account} come Editor "
            "e verifica che la Google Drive API sia abilitata nel progetto Google Cloud del "
            "service account."
        )

    @staticmethod
    def _json(response: ResponseLike, action: str) -> Mapping[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise DriveInboxError(f"{action}: risposta Drive non in formato JSON") from exc
        if not isinstance(payload, Mapping):
            raise DriveInboxError(f"{action}: risposta Drive inattesa")
        return payload


def escape_query_value(value: str) -> str:
    """Escape per i letterali stringa nel parametro ``q`` di Drive (backslash e apice)."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def sanitize_file_name(name: str) -> str:
    """Rende un nome Drive sicuro come singolo nome file locale, mantenendo l'estensione.

    Separatori di percorso e componenti ``.``/``..`` vengono eliminati, i caratteri non
    ammessi su Windows sostituiti con ``_``; il risultato non puo' mai uscire dalla
    cartella di destinazione.
    """
    parts = [part.strip() for part in re.split(r"[\\/]+", name)]
    cleaned = "_".join(part for part in parts if part not in ("", ".", ".."))
    cleaned = _FORBIDDEN_FILE_NAME_CHARS.sub("_", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(". ")
    if not cleaned:
        return "file"
    if cleaned.startswith("."):
        cleaned = f"file{cleaned}"
    if len(cleaned) > _MAX_FILE_NAME_CHARS:
        stem, dot, suffix = cleaned.rpartition(".")
        if dot and stem and 0 < len(suffix) <= 10:
            keep = _MAX_FILE_NAME_CHARS - len(suffix) - 1
            cleaned = f"{stem[:keep].rstrip('. ')}.{suffix}"
        else:
            cleaned = cleaned[:_MAX_FILE_NAME_CHARS].rstrip(". ")
    return cleaned


def _short_error_body(response: ResponseLike) -> str:
    """Messaggio d'errore Drive (``error.message``) o corpo grezzo, compattato e troncato."""
    text = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, Mapping):
        error = payload.get("error")
        if isinstance(error, Mapping) and error.get("message"):
            text = str(error["message"])
        elif isinstance(error, str):
            text = error
    if not text:
        try:
            text = response.text or ""
        except (AttributeError, UnicodeDecodeError):
            text = ""
    text = " ".join(text.split())
    if not text:
        return "nessun dettaglio"
    if len(text) > _MAX_ERROR_BODY_CHARS:
        text = text[: _MAX_ERROR_BODY_CHARS - 3] + "..."
    return text


@dataclass(frozen=True)
class _GoogleAuthErrorTypes:
    transport: tuple[type[BaseException], ...] = ()
    auth: tuple[type[BaseException], ...] = ()


@functools.lru_cache(maxsize=1)
def _google_auth_errors() -> _GoogleAuthErrorTypes:
    """Eccezioni di google-auth (import locale): rete al refresh del token vs credenziali."""
    try:
        from google.auth.exceptions import GoogleAuthError, TransportError
    except ImportError:  # pragma: no cover - google-auth arriva con gspread
        return _GoogleAuthErrorTypes()
    return _GoogleAuthErrorTypes(transport=(TransportError,), auth=(GoogleAuthError,))

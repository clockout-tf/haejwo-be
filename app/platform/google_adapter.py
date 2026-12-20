"""구글 인증, Drive 및 Gmail 외부 연결 구현."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from datetime import datetime
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote

from app.core.deadlines import http_timeout, remaining
from app.core.exceptions import AppError, rate_limit_error, require

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from app.core.config import Config

JsonObject = dict[str, object]


class HttpResponse(Protocol):
    status_code: int
    content: bytes

    def json(self) -> JsonObject: ...


class GoogleAdapter:
    def __init__(self, config: Config, engine: Engine | None = None) -> None:
        self.config = config
        self.engine = engine

    def credentials(self, integration: JsonObject) -> JsonObject:
        if self.config.local_integration_key:
            from app.core.local_credentials import decrypt

            return decrypt(self.config, integration["encrypted_credentials"])
        import boto3

        value = integration["encrypted_credentials"]["ciphertext"]
        response = boto3.client("kms", region_name=self.config.aws_region).decrypt(
            CiphertextBlob=base64.b64decode(value), KeyId=self.config.kms_key_id
        )
        return json.loads(response["Plaintext"])

    def protect_credentials(self, values: JsonObject) -> JsonObject:
        if self.config.local_integration_key:
            from app.core.local_credentials import encrypt

            return encrypt(self.config, values)
        import boto3

        result = boto3.client("kms", region_name=self.config.aws_region).encrypt(
            KeyId=self.config.kms_key_id, Plaintext=json.dumps(values).encode()
        )
        return {"ciphertext": base64.b64encode(result["CiphertextBlob"]).decode()}

    def revoke(self, protected: dict) -> str:
        import httpx2

        credentials = self.credentials({"encrypted_credentials": protected})
        token = credentials.get("refresh_token") or credentials.get("access_token")
        require(bool(token), "OAUTH_SCOPE_REQUIRED", 403)
        try:
            response = httpx2.post(
                "https://oauth2.googleapis.com/revoke",
                data={"token": token},
                timeout=10,
            )
        except Exception:
            raise AppError("INTEGRATION_UNAVAILABLE", 503, retryable=True) from None
        if response.status_code == 200:
            return "revoked"
        if response.status_code == 429:
            raise rate_limit_error(response.headers)
        if response.status_code >= 500:
            raise AppError("INTEGRATION_UNAVAILABLE", 503, retryable=True)
        # Do not equate an arbitrary 400 with confirmed revocation.
        if (
            response.status_code == 400
            and response.json().get("error") == "invalid_token"
        ):
            return "revoked"
        raise AppError("OAUTH_SCOPE_REQUIRED", 403)

    def access_token(self, integration: JsonObject) -> str:
        from datetime import timedelta

        import httpx2

        from app.modules.auth import (
            credential_guard,
            current_google,
            finish_refresh,
            principal,
            same_credential,
        )
        from app.platform.database.store import UnitOfWork, now

        require(self.engine is not None, "INTEGRATION_UNAVAILABLE", 503)
        key = principal("google", integration["account_ref"])
        with credential_guard(self.engine, key) as conn:
            with conn.begin():
                u = UnitOfWork(conn)
                snapshot = current_google(u, integration)
                require(snapshot, "OAUTH_SCOPE_REQUIRED", 403)
            # KMS and provider requests occur with no open DB transaction.
            credentials = self.credentials(snapshot)
            if (
                snapshot["expires_at"]
                and snapshot["expires_at"] > now() + timedelta(seconds=60)
                and credentials.get("access_token")
            ):
                with conn.begin():
                    require(
                        same_credential(
                            current_google(UnitOfWork(conn), integration), snapshot
                        ),
                        "OAUTH_SCOPE_REQUIRED",
                        403,
                    )
                return credentials["access_token"]

            error = None
            token = None
            protected = None
            expiry = None
            scopes = snapshot["granted_scopes"]
            if not credentials.get("refresh_token"):
                error = AppError(
                    "OAUTH_SCOPE_REQUIRED", 403, "연동 권한을 다시 승인하세요."
                )
            else:
                # A disconnect that occurred during decryption must not start a refresh.
                with conn.begin():
                    require(
                        same_credential(
                            current_google(UnitOfWork(conn), integration), snapshot
                        ),
                        "OAUTH_SCOPE_REQUIRED",
                        403,
                    )
                timeout = remaining(10)
                try:
                    response = httpx2.post(
                        "https://oauth2.googleapis.com/token",
                        data={
                            "grant_type": "refresh_token",
                            "refresh_token": credentials["refresh_token"],
                            "client_id": self.config.google_client_id,
                            "client_secret": self.config.google_client_secret,
                        },
                        timeout=timeout,
                    )
                except httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout:
                    raise AppError(
                        "INTEGRATION_UNAVAILABLE",
                        503,
                        retryable=True,
                        external_result="not_started",
                        origin="network",
                    ) from None
                except Exception:
                    error = AppError(
                        "RESULT_UNKNOWN",
                        409,
                        external_result="unknown",
                        origin="network",
                    )
                if error is None and response.status_code == 429:
                    raise rate_limit_error(response.headers)
                if error is None and response.status_code >= 500:
                    error = AppError(
                        "RESULT_UNKNOWN",
                        409,
                        external_result="unknown",
                        origin="external_service",
                    )
                if error is None and response.status_code != 200:
                    error = AppError(
                        "OAUTH_SCOPE_REQUIRED", 403, "연동 권한을 다시 승인하세요."
                    )
                if error is None:
                    try:
                        values = response.json()
                    except ValueError:
                        values = {}
                    if not isinstance(values, dict):
                        values = {}
                    token = values.get("access_token")
                    seconds = values.get("expires_in")
                    scope = values.get("scope")
                    refresh = values.get("refresh_token")
                    if (
                        not isinstance(token, str)
                        or not token
                        or type(seconds) is not int
                        or seconds <= 0
                        or (scope is not None and not isinstance(scope, str))
                        or (
                            refresh is not None
                            and (not isinstance(refresh, str) or not refresh)
                        )
                    ):
                        error = AppError(
                            "RESULT_UNKNOWN",
                            409,
                            external_result="unknown",
                            origin="external_service",
                        )
                    else:
                        try:
                            expiry = now() + timedelta(seconds=seconds)
                        except OverflowError, ValueError:
                            error = AppError(
                                "RESULT_UNKNOWN",
                                409,
                                external_result="unknown",
                                origin="external_service",
                            )
                        if error is None:
                            scopes = (scope.split() if scope else []) or snapshot[
                                "granted_scopes"
                            ]
                            try:
                                protected = self.protect_credentials(
                                    {
                                        "access_token": token,
                                        "refresh_token": refresh
                                        or credentials["refresh_token"],
                                    }
                                )
                            except Exception:
                                error = AppError(
                                    "RESULT_UNKNOWN",
                                    409,
                                    external_result="unknown",
                                    origin="external_service",
                                )
                        if error is None and not set(
                            integration["granted_scopes"]
                        ) <= set(scopes):
                            error = AppError(
                                "OAUTH_SCOPE_REQUIRED",
                                403,
                                "권한 범위를 다시 승인하세요.",
                            )
            with conn.begin():
                retained = finish_refresh(
                    UnitOfWork(conn),
                    integration,
                    snapshot,
                    protected=protected,
                    expires_at=expiry,
                    scopes=scopes,
                    reauth=error is not None,
                )
            require(retained, "OAUTH_SCOPE_REQUIRED", 403)
            if error:
                raise error
            return token

    def _request(
        self,
        integration: JsonObject,
        method: str,
        url: str,
        *,
        allow_not_found: bool = False,
        **kwargs: object,
    ) -> HttpResponse | None:
        import httpx2

        try:
            token = self.access_token(integration)
        except AppError as error:
            if error.info["external_result"] == "unknown":
                # The token refresh was uncertain; the requested Google action
                # has not been sent. The credential now requires reauthorization.
                raise AppError(
                    "OAUTH_SCOPE_REQUIRED",
                    403,
                    "Google 연동을 다시 승인하세요. 요청한 작업은 실행되지 않았습니다.",
                    external_result="not_started",
                    origin="external_service",
                ) from None
            raise
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {token}"}
        timeout = http_timeout(httpx2, 30)
        try:
            r = httpx2.request(method, url, headers=headers, timeout=timeout, **kwargs)
        except Exception:
            raise AppError(
                "RESULT_UNKNOWN", 409, external_result="unknown", origin="network"
            ) from None
        if r.status_code == 404 and allow_not_found:
            return None
        if r.status_code in {401, 403}:
            raise AppError(
                "OAUTH_SCOPE_REQUIRED",
                403,
                external_result="confirmed_failure",
                origin="external_service",
            )
        if r.status_code == 429:
            raise rate_limit_error(r.headers)
        if r.status_code >= 500:
            raise AppError(
                "RESULT_UNKNOWN",
                409,
                external_result="unknown",
                origin="external_service",
            )
        require(200 <= r.status_code < 300, "SOURCE_ACCESS_FAILED", 422)
        return r

    def verify_folder(self, integration: JsonObject, folder: str, purpose: str) -> None:
        info = self._request(
            integration,
            "GET",
            f"https://www.googleapis.com/drive/v3/files/{quote(folder, safe='')}",
            params={"fields": "mimeType,trashed,capabilities(canAddChildren)"},
        ).json()
        require(
            info["mimeType"] == "application/vnd.google-apps.folder"
            and not info.get("trashed")
            and (
                purpose == "input" or info.get("capabilities", {}).get("canAddChildren")
            ),
            "SOURCE_ACCESS_FAILED",
            422,
        )

    @staticmethod
    def query_literal(value: str) -> str:
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"

    def list_children(
        self, integration: JsonObject, folder: str, extra: str = ""
    ) -> Iterator[JsonObject]:
        query = f"{self.query_literal(folder)} in parents and trashed = false" + extra
        params = {
            "q": query,
            "fields": (
                "nextPageToken,files(id,name,mimeType,modifiedTime,"
                "capabilities(canDownload))"
            ),
            "pageSize": 100,
            "supportsAllDrives": True,
            "includeItemsFromAllDrives": True,
        }
        seen = set()
        while True:
            body = self._request(
                integration,
                "GET",
                "https://www.googleapis.com/drive/v3/files",
                params=params,
            ).json()
            yield from body.get("files", [])
            token = body.get("nextPageToken")
            if not token:
                break
            require(token not in seen, "SOURCE_COLLECTION_FAILED", 422)
            seen.add(token)
            params["pageToken"] = token

    def discover(
        self,
        integration: JsonObject,
        folder: str,
        start: datetime,
        end: datetime,
        title_query: str = "",
    ) -> list[JsonObject]:
        self.verify_folder(integration, folder, "input")
        todo = [(folder, 0)]
        seen = set()
        matches = []
        inspected = 0
        while todo:
            parent, depth = todo.pop(0)
            if parent in seen:
                continue
            seen.add(parent)
            for item in self.list_children(integration, parent):
                inspected += 1
                require(
                    inspected <= 10000,
                    "SOURCE_COLLECTION_FAILED",
                    422,
                    "자동 탐색 한도를 초과했습니다. 폴더 범위를 줄이세요.",
                )
                if (
                    item["name"].startswith(".")
                    or item["mimeType"] == "application/vnd.google-apps.shortcut"
                ):
                    continue
                if item["mimeType"] == "application/vnd.google-apps.folder":
                    if depth < 5:
                        todo.append((item["id"], depth + 1))
                    continue
                if item["mimeType"] not in {
                    "application/vnd.google-apps.document",
                    "application/pdf",
                    "text/plain",
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document",
                }:
                    from app.modules.document.input_formats import input_format

                    try:
                        input_format(item["name"], item["mimeType"])
                    except AppError:
                        continue
                if (
                    title_query.strip().casefold() in item["name"].casefold()
                    and start
                    <= datetime.fromisoformat(
                        item["modifiedTime"].replace("Z", "+00:00")
                    )
                    < end
                ):
                    matches.append(
                        {
                            "id": item["id"],
                            "name": item["name"],
                            "mime_type": item["mimeType"],
                        }
                    )
        return matches

    def read_backup_file(
        self, integration: JsonObject, folder: str, name: str
    ) -> tuple[str, bytes] | None:
        items = list(
            self.list_children(
                integration, folder, " and name = " + self.query_literal(name)
            )
        )
        if not items:
            return None
        require(
            len(items) == 1 and items[0].get("capabilities", {}).get("canDownload"),
            "BACKUP_CONFLICT",
            409,
        )
        fid = items[0]["id"]
        data = self._request(
            integration,
            "GET",
            "https://www.googleapis.com/drive/v3/files/" + quote(fid, safe=""),
            params={"alt": "media", "supportsAllDrives": True},
        ).content
        require(len(data) <= 50_000_000, "FILE_SIZE_LIMIT", 413)
        return fid, data

    def allocate_backup_id(
        self,
        integration: JsonObject,
        folder: str,
        name: str,
        media: str,
        data: bytes,
    ) -> str:
        from hashlib import sha256

        self.verify_folder(integration, folder, "output")
        old = self.read_backup_file(integration, folder, name)
        if old:
            require(
                sha256(old[1]).digest() == sha256(data).digest(), "BACKUP_CONFLICT", 409
            )
            return old[0]
        result = self._request(
            integration,
            "GET",
            "https://www.googleapis.com/drive/v3/files/generateIds",
            params={"count": 1, "space": "drive", "type": "files"},
        ).json()
        require(
            len(result.get("ids", [])) == 1 and bool(result["ids"][0]),
            "SOURCE_COLLECTION_FAILED",
            422,
        )
        return result["ids"][0]

    def read_backup_id(
        self, integration: JsonObject, folder: str, name: str, target_id: str
    ) -> tuple[str, bytes] | None:
        url = "https://www.googleapis.com/drive/v3/files/" + quote(target_id, safe="")
        response = self._request(
            integration,
            "GET",
            url,
            allow_not_found=True,
            params={
                "fields": "id,name,parents,trashed,capabilities(canDownload)",
                "supportsAllDrives": True,
            },
        )
        if response is None:
            return None
        meta = response.json()
        require(
            meta["id"] == target_id
            and meta["name"] == name
            and folder in meta.get("parents", [])
            and not meta.get("trashed")
            and meta.get("capabilities", {}).get("canDownload"),
            "BACKUP_CONFLICT",
            409,
        )
        data = self._request(
            integration, "GET", url, params={"alt": "media", "supportsAllDrives": True}
        ).content
        require(len(data) <= 50_000_000, "FILE_SIZE_LIMIT", 413)
        return target_id, data

    def write_backup_file(
        self,
        integration: JsonObject,
        folder: str,
        name: str,
        media: str,
        data: bytes,
        target_id: str | None = None,
    ) -> str:
        from hashlib import sha256
        from uuid import uuid4

        self.verify_folder(integration, folder, "output")
        target_id = target_id or self.allocate_backup_id(
            integration, folder, name, media, data
        )
        old = self.read_backup_id(integration, folder, name, target_id)
        if old:
            require(
                sha256(old[1]).digest() == sha256(data).digest(), "BACKUP_CONFLICT", 409
            )
            return target_id
        boundary = "haejwo-" + uuid4().hex
        meta = json.dumps(
            {"id": target_id, "name": name, "parents": [folder]}, ensure_ascii=False
        ).encode()
        json_part_header = f"--{boundary}\r\n"
        json_part_header += "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        payload = (
            json_part_header.encode()
            + meta
            + f"\r\n--{boundary}\r\nContent-Type: {media}\r\n\r\n".encode()
            + data
            + f"\r\n--{boundary}--\r\n".encode()
        )
        result = self._request(
            integration,
            "POST",
            "https://www.googleapis.com/upload/drive/v3/files",
            params={
                "uploadType": "multipart",
                "fields": "id",
                "supportsAllDrives": True,
            },
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            content=payload,
        ).json()
        actual = self.read_backup_id(integration, folder, name, target_id)
        if (
            not actual
            or actual[0] != result.get("id")
            or sha256(actual[1]).digest() != sha256(data).digest()
        ):
            raise AppError(
                "RESULT_UNKNOWN",
                409,
                external_result="unknown",
                origin="external_service",
            )
        return target_id

    def collect(
        self, integration: JsonObject, folder: str, file_id: str
    ) -> tuple[bytes, str, str, datetime | None]:
        base = "https://www.googleapis.com/drive/v3/files/"
        current = file_id
        selected = None
        for depth in range(7):
            if current == folder and depth > 0:
                break
            fields = ",".join(
                (
                    "id",
                    "name",
                    "mimeType",
                    "parents",
                    "trashed",
                    "capabilities(canDownload)",
                    "modifiedTime",
                )
            )
            item = self._request(
                integration,
                "GET",
                base + quote(current, safe=""),
                params={"fields": fields},
            ).json()
            require(
                not item.get("trashed")
                and not item["name"].startswith(".")
                and item["mimeType"] != "application/vnd.google-apps.shortcut",
                "SOURCE_ACCESS_FAILED",
                422,
            )
            if selected is None:
                selected = item
            require(len(item.get("parents", [])) == 1, "SOURCE_ACCESS_FAILED", 422)
            current = item["parents"][0]
        else:
            raise AppError("SOURCE_ACCESS_FAILED", 422)
        media = selected["mimeType"]
        name = selected["name"]
        require(
            selected.get("capabilities", {}).get("canDownload"),
            "SOURCE_ACCESS_FAILED",
            422,
        )
        modified_time = selected.get("modifiedTime")
        modified_at = (
            datetime.fromisoformat(modified_time.replace("Z", "+00:00"))
            if isinstance(modified_time, str)
            else None
        )
        if media == "application/vnd.google-apps.document":
            media = (
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            )
            name += ".docx"
            r = self._request(
                integration,
                "GET",
                base + quote(file_id, safe="") + "/export",
                params={"mimeType": media},
            )
        else:
            r = self._request(
                integration,
                "GET",
                base + quote(file_id, safe=""),
                params={"alt": "media"},
            )
        require(len(r.content) <= 50_000_000, "FILE_SIZE_LIMIT", 413)
        return r.content, name, media, modified_at

    def send(self, integration: JsonObject, message_id: str, mime: bytes) -> str:
        r = self._request(
            integration,
            "POST",
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            json={"raw": base64.urlsafe_b64encode(mime).decode()},
        )
        return r.json()["id"]

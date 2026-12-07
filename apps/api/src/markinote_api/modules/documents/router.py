"""Versioned document API backed by the shared DocumentService."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from markinote_api.modules.documents.errors import (
    DocumentCapacityExceeded,
    DocumentConflict,
    DocumentNotFound,
    DocumentPreconditionFailed,
    DocumentPreconditionRequired,
    DocumentValidationError,
)
from markinote_api.modules.documents.service import DocumentService
from markinote_api.modules.documents.validators import (
    matches_entity_tag,
    normalize_content_version,
    parse_entity_tags,
)
from markinote_api.platform.errors import ProblemDetails
from markinote_api.platform.io import content_version, resource_lock
from markinote_api.platform.metrics import DOCUMENT_CONFLICTS

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])


def get_service(request: Request) -> DocumentService:
    return request.app.state.document_service


class DocumentItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    type: str
    path: str
    size: int | None = None
    modified: str | None = None


class DocumentList(BaseModel):
    items: list[DocumentItem]
    current_path: str


class DocumentSearchResponse(BaseModel):
    items: list[DocumentItem]
    query: str
    total: int = Field(ge=0)
    truncated: bool


class DocumentContent(BaseModel):
    model_config = ConfigDict(extra="allow")
    path: str
    filename: str
    content: str
    size: int
    modified: str | None = None
    version: str


class SaveDocument(BaseModel):
    content: str
    expected_version: str | None = Field(default=None, alias="expectedVersion")


class CreateFolder(BaseModel):
    path: str = ""
    name: str = Field(min_length=1, max_length=232)


class CreateFile(BaseModel):
    path: str = ""
    name: str = Field(min_length=1, max_length=232)
    content: str | None = None


class MoveDocument(BaseModel):
    source: str = Field(min_length=1)
    target: str = ""
    expected_state: str | None = Field(default=None, alias="expectedState")
    expected_target_state: str | None = Field(default=None, alias="expectedTargetState")


class RenameDocument(BaseModel):
    old_path: str = Field(min_length=1, alias="oldPath")
    new_name: str = Field(min_length=1, max_length=232, alias="newName")
    expected_state: str | None = Field(default=None, alias="expectedState")


class RestoreTrash(BaseModel):
    trash_id: str = Field(min_length=1, alias="trashId")


class SuccessResponse(BaseModel):
    success: Literal[True] = True


class StoredDocumentResponse(SuccessResponse):
    path: str
    filename: str
    size: int
    version: str


class CreatedFileResponse(SuccessResponse):
    file_name: str
    path: str
    size: int
    version: str


class CreatedFolderResponse(SuccessResponse):
    folder_name: str
    path: str


class MovedDocumentResponse(SuccessResponse):
    source_path: str
    new_path: str
    filename: str


class RenamedDocumentResponse(SuccessResponse):
    old_path: str
    new_path: str
    new_name: str


class TrashItem(BaseModel):
    id: str
    original_path: str
    item_type: Literal["file", "folder"]
    size: int
    deleted_at: str


class DeletedDocumentResponse(SuccessResponse, TrashItem):
    pass


class TrashListResponse(BaseModel):
    items: list[TrashItem]


class RestoredDocumentResponse(SuccessResponse):
    id: str
    path: str
    item_type: Literal["file", "folder"]


class FolderItem(BaseModel):
    path: str
    name: str
    level: int


class FolderListResponse(BaseModel):
    folders: list[FolderItem]


class DocumentChangesResponse(BaseModel):
    dir_mtime: float
    file_mtime: float
    version: str | None = None


class ResourceStateResponse(BaseModel):
    path: str
    state: str


_PRECONDITION_RESPONSES: dict[int | str, dict[str, Any]] = {
    412: {"model": ProblemDetails, "description": "Entity tag precondition failed"},
    428: {"model": ProblemDetails, "description": "A specific write precondition is required"},
}
_ETAG_HEADER = {"ETag": {"schema": {"type": "string"}, "description": "Strong tag of the JSON representation"}}


def document_representation(result: dict[str, Any]) -> tuple[bytes, str]:
    payload = DocumentContent.model_validate(result).model_dump_json().encode("utf-8")
    return payload, f'"{content_version(payload)}"'


def require_state(state: str | None) -> str:
    if state is None:
        raise DocumentPreconditionRequired("Review the resource before modifying it")
    if not state or len(state) != 64 or any(char not in "0123456789abcdef" for char in state):
        raise DocumentValidationError("Invalid resource state")
    return state


@router.get("", response_model=DocumentList)
def list_documents(path: str = "", service: DocumentService = Depends(get_service)) -> DocumentList:
    result = service.list(path)
    return DocumentList(
        items=[DocumentItem.model_validate(item) for item in result["items"]],
        current_path=result["current_path"],
    )


@router.get("/search", response_model=DocumentSearchResponse)
def search_documents(
    q: str = Query(min_length=1, max_length=120),
    limit: int = Query(default=80, ge=1, le=200),
    scope: Literal["names", "content"] = "names",
    service: DocumentService = Depends(get_service),
) -> DocumentSearchResponse:
    result = service.search(q, limit=limit, scope=scope)
    return DocumentSearchResponse(
        items=[DocumentItem.model_validate(item) for item in result["items"]],
        query=result["query"],
        total=result["total"],
        truncated=result["truncated"],
    )


@router.get(
    "/content", response_model=DocumentContent,
    responses={
        200: {"headers": _ETAG_HEADER},
        304: {"description": "Not modified", "headers": _ETAG_HEADER},
        412: _PRECONDITION_RESPONSES[412],
    },
)
def read_document(
    path: str,
    if_none_match: list[str] | None = Header(default=None),
    if_match: list[str] | None = Header(default=None),
    service: DocumentService = Depends(get_service),
) -> Response:
    payload, tag = document_representation(service.read(path))
    headers = {"ETag": tag, "Cache-Control": "no-store, no-transform"}
    if if_match is not None and not matches_entity_tag(parse_entity_tags(",".join(if_match)), tag):
        raise DocumentPreconditionFailed("Representation changed")
    if if_none_match is not None and matches_entity_tag(
        parse_entity_tags(",".join(if_none_match)), tag, weak=True,
    ):
        return Response(status_code=304, headers=headers)
    return Response(payload, media_type="application/json", headers=headers)


@router.put("/content", response_model=StoredDocumentResponse, responses=_PRECONDITION_RESPONSES)
def save_document(
    path: str,
    body: SaveDocument,
    if_match: list[str] | None = Header(default=None),
    if_none_match: list[str] | None = Header(default=None),
    service: DocumentService = Depends(get_service),
) -> dict[str, Any]:
    tags = parse_entity_tags(",".join(if_match)) if if_match is not None else None
    excluded = parse_entity_tags(",".join(if_none_match)) if if_none_match is not None else None
    if tags is None and body.expected_version is None:
        raise DocumentPreconditionRequired("Provide expectedVersion or a strong If-Match tag")
    if tags == ("*",) and body.expected_version is None:
        raise DocumentValidationError("A specific version is required to overwrite a document")
    try:
        with resource_lock(service.storage.root):
            expected = body.expected_version
            if tags is not None or excluded is not None:
                try:
                    current = service.read(path)
                except DocumentNotFound as exc:
                    raise DocumentPreconditionFailed("Representation is missing") from exc
                _, tag = document_representation(current)
                if tags is not None and not matches_entity_tag(tags, tag):
                    raise DocumentPreconditionFailed("Representation changed")
                if excluded is not None and matches_entity_tag(excluded, tag, weak=True):
                    raise DocumentPreconditionFailed("Representation matches an excluded entity tag")
                if tags is not None and expected is None:
                    expected = current["version"]
                elif tags is not None and normalize_content_version(expected) != current["version"]:
                    if tags != ("*",):
                        raise DocumentValidationError("If-Match and expectedVersion disagree")
                    raise DocumentConflict("Document version changed")
            result = service.save(path, body.content, expected_version=expected)
    except DocumentConflict:
        DOCUMENT_CONFLICTS.labels("v1").inc()
        raise
    return {"success": True, **result}


@router.post("/folders", response_model=CreatedFolderResponse)
def create_folder(
    body: CreateFolder,
    service: DocumentService = Depends(get_service),
) -> dict[str, Any]:
    return {"success": True, **service.create_folder(body.path, body.name)}


@router.post("/files", response_model=CreatedFileResponse)
def create_file(
    body: CreateFile,
    service: DocumentService = Depends(get_service),
) -> dict[str, Any]:
    return {"success": True, **service.create_file(body.path, body.name, body.content)}


@router.post("/upload", response_model=StoredDocumentResponse)
async def upload_document(
    request: Request,
    path: str = Form(default=""),
    file: UploadFile = File(...),
    service: DocumentService = Depends(get_service),
) -> dict[str, Any]:
    limit = request.app.state.settings.max_document_bytes
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise DocumentCapacityExceeded("The uploaded document exceeds the configured size limit.")
    return {"success": True, **service.upload(path, file.filename or "", content)}


@router.get("/state", response_model=ResourceStateResponse)
def read_resource_state(
    path: str,
    mode: Literal["tree", "identity"] = "tree",
    service: DocumentService = Depends(get_service),
) -> ResourceStateResponse:
    state = service.resource_state(path, mode=mode)
    if state is None:
        raise DocumentNotFound("Resource does not exist")
    return ResourceStateResponse(path=path, state=state)


@router.post("/move", response_model=MovedDocumentResponse, responses={428: _PRECONDITION_RESPONSES[428]})
def move_document(
    body: MoveDocument,
    service: DocumentService = Depends(get_service),
) -> dict[str, Any]:
    return {"success": True, **service.move(
        body.source, body.target,
        expected_state=require_state(body.expected_state),
        expected_target_state=require_state(body.expected_target_state),
    )}


@router.post("/rename", response_model=RenamedDocumentResponse, responses={428: _PRECONDITION_RESPONSES[428]})
def rename_document(
    body: RenameDocument,
    service: DocumentService = Depends(get_service),
) -> dict[str, Any]:
    return {"success": True, **service.rename(body.old_path, body.new_name, expected_state=require_state(body.expected_state))}


@router.delete("", response_model=DeletedDocumentResponse, responses={428: _PRECONDITION_RESPONSES[428]})
def delete_document(
    path: str,
    expected_state: str | None = Query(default=None, alias="expectedState"),
    service: DocumentService = Depends(get_service),
) -> dict[str, Any]:
    return {"success": True, **service.delete(path, expected_state=require_state(expected_state))}


@router.get("/folders", response_model=FolderListResponse)
def list_folders(service: DocumentService = Depends(get_service)) -> dict[str, Any]:
    return service.folders()


@router.get("/changes", response_model=DocumentChangesResponse)
def check_changes(
    path: str = "",
    file: str = "",
    service: DocumentService = Depends(get_service),
) -> dict[str, Any]:
    return service.check_updates(path, file)


@router.get("/trash", response_model=TrashListResponse)
def list_trash(service: DocumentService = Depends(get_service)) -> dict[str, Any]:
    return service.list_trash()


@router.post("/trash/restore", response_model=RestoredDocumentResponse)
def restore_trash(
    body: RestoreTrash,
    service: DocumentService = Depends(get_service),
) -> dict[str, Any]:
    return {"success": True, **service.restore(body.trash_id)}

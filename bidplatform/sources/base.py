# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""What every lead source hands to the ingester, whatever it reads from."""
from dataclasses import dataclass, field
from datetime import datetime
from typing import BinaryIO, Iterable, Iterator, Protocol


@dataclass
class FileRecord:
    source_file_id: str
    name: str
    size: int | None = None
    folder: str = ""
    modified_at: datetime | None = None
    download_ref: str | None = None   # source-specific: URL, path, id


@dataclass
class InviteRecord:
    source_id: str                    # unique within the source (e.g. BuildingConnected opportunity id)
    invite_name: str                  # project name as the GC wrote it
    trade: str
    gc_name: str | None = None
    due_at: datetime | None = None    # timezone-aware, UTC
    city: str | None = None
    state: str | None = None
    size_sf: int | None = None
    request_type: str = "PROPOSAL"
    nda_required: bool = False
    closed_by_gc: bool = False
    url: str | None = None
    raw: dict | None = None
    files: list[FileRecord] | None = None   # None = source did not report files this run
    contact_name: str | None = None   # the GC person who sent the invite, when the source says
    contact_email: str | None = None
    contact_phone: str | None = None
    contact_title: str | None = None


class Source(Protocol):
    name: str

    def fetch_invites(self) -> Iterable[InviteRecord]: ...

    def download(self, file: FileRecord) -> BinaryIO | Iterator[bytes]: ...

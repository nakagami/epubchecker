from dataclasses import dataclass
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import posixpath
import unicodedata
import zipfile

from .diagnostic import Location, Report


def normalize_name(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


@dataclass
class SourceEntry:
    name: str
    data: bytes
    compressed_size: int = 0
    compression: str = "Stored"
    checksum: int = 0
    encrypted: bool = False


class EpubSource:
    def __init__(
        self,
        path: str,
        report: Report,
        expanded: bool = False,
        stream: BytesIO | None = None,
    ) -> None:
        self.path = path
        self.report = report
        self.expanded = expanded
        self.stream = stream
        self.entries: dict[str, SourceEntry] = {}
        self._normalized_entries: dict[str, SourceEntry] = {}
        self._path_entries: dict[str, SourceEntry] = {}
        self.names: list[str] = []
        self.zip_infos: list[zipfile.ZipInfo] = []
        self._archive: zipfile.ZipFile | None = None

    def open(self) -> bool:
        if self.stream is not None:
            return self._open_stream()
        path = Path(self.path)
        if not path.exists():
            self.report.metadata["processError"] = (
                f'Directory not found: "{self.path}"'
                if self.expanded
                else f'File not found: "{self.path}"'
            )
            return False
        if self.expanded:
            if not path.is_dir():
                self.report.metadata["processError"] = f'Directory not found: "{self.path}"'
                return False
            self._open_directory(path)
            return True
        try:
            with path.open("rb") as stream:
                header = stream.read(58)
            bad_header = False
            if len(header) < 58:
                self.report.add("PKG-003", Location(self.path))
            elif not header.startswith(b"PK"):
                self.report.add("PKG-004", Location(self.path))
                bad_header = True
            self._archive = zipfile.ZipFile(path)
            if bad_header:
                self.close()
                return False
            try:
                self._load_archive()
            except UnicodeError:
                self.report.add("PKG-027", Location(self.path))
                self.close()
                return False
            return True
        except UnicodeError:
            self.report.add("PKG-027", Location(self.path))
            return False
        except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
            error_text = (
                "zip file is empty"
                if path.stat().st_size == 0
                else "zip END header not found"
                if isinstance(exc, zipfile.BadZipFile)
                else str(exc)
            )
            self.report.add("PKG-008", Location(self.path), error_text)
            self.report.metadata["archive_error"] = str(exc)
            return False

    def _open_stream(self) -> bool:
        assert self.stream is not None
        try:
            self.stream.seek(0)
            header = self.stream.read(58)
            self.stream.seek(0)
            bad_header = False
            if len(header) < 58:
                self.report.add("PKG-003", Location(self.path))
            elif not header.startswith(b"PK"):
                self.report.add("PKG-004", Location(self.path))
                bad_header = True
            self._archive = zipfile.ZipFile(self.stream)
            if bad_header:
                self.close()
                return False
            try:
                self._load_archive()
            except UnicodeError:
                self.report.add("PKG-027", Location(self.path))
                self.close()
                return False
            return True
        except UnicodeError:
            self.report.add("PKG-027", Location(self.path))
            return False
        except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
            error_text = (
                "zip file is empty"
                if not self.stream.getvalue()
                else "zip END header not found"
                if isinstance(exc, zipfile.BadZipFile)
                else str(exc)
            )
            self.report.add("PKG-008", Location(self.path), error_text)
            self.report.metadata["archive_error"] = str(exc)
            return False

    def _load_archive(self) -> None:
        assert self._archive is not None
        self.zip_infos = self._archive.infolist()
        self.names = [info.filename for info in self.zip_infos]
        for info in self.zip_infos:
            if info.is_dir():
                self._add_entry(
                    info.filename,
                    SourceEntry(info.filename, b"", info.compress_size),
                )
                continue
            encrypted = bool(info.flag_bits & 1)
            try:
                data = b"" if encrypted else self._archive.read(info)
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                self.report.add("PKG-008", Location(info.filename), str(exc))
                data = b""
            self._add_entry(
                info.filename,
                SourceEntry(
                    info.filename,
                    data,
                    info.compress_size,
                    "Deflated" if info.compress_type == zipfile.ZIP_DEFLATED else "Stored",
                    info.CRC,
                    encrypted,
                ),
            )

    def close(self) -> None:
        if self._archive is not None:
            self._archive.close()

    def exists(self, name: str) -> bool:
        entry = self._entry(name)
        return entry is not None and not entry.name.endswith("/")

    def read(self, name: str) -> bytes | None:
        entry = self._entry(name)
        return entry.data if entry is not None else None

    def entry(self, name: str) -> SourceEntry | None:
        return self._entry(name)

    def _entry(self, name: str) -> SourceEntry | None:
        entry = self.entries.get(name)
        if entry is not None:
            return entry
        if name.endswith("/"):
            return None
        return self._path_entries.get(posixpath.normpath(name))

    def _add_entry(self, name: str, entry: SourceEntry) -> None:
        self.entries[name] = entry
        self._normalized_entries[normalize_name(name)] = entry
        self._path_entries[posixpath.normpath(name)] = entry

    def _open_directory(self, root: Path) -> None:
        for current, directories, files in os.walk(root):
            current_path = Path(current)
            for directory in directories:
                relative = (current_path / directory).relative_to(root).as_posix() + "/"
                self.names.append(relative)
                self._add_entry(relative, SourceEntry(relative, b""))
            for filename in files:
                item = current_path / filename
                relative = item.relative_to(root).as_posix()
                try:
                    data = item.read_bytes()
                except OSError:
                    self.report.add("PKG-008", relative, relative)
                    continue
                entry = SourceEntry(relative, data, len(data))
                self._add_entry(relative, entry)
                self.names.append(relative)


def resolve_path(base: str, reference: str) -> str:
    base_path = PurePosixPath(base).parent
    normalized = str(base_path / reference)
    parts: list[str] = []
    for part in PurePosixPath(normalized).parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                raise ValueError("URL leaks outside the container")
            parts.pop()
        else:
            parts.append(part)
    result = "/".join(parts)
    if reference.endswith("/") and result:
        result += "/"
    return result

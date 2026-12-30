from io import BytesIO
from pathlib import Path
import time

from .diagnostic import Report
from .source import EpubSource
from .validator import Validator

VALID_MODES = {"exp", "opf", "xhtml", "svg", "nav", "mo"}
VALID_VERSIONS = {"2.0", "3.0"}


def _validate_options(mode: str | None, version: str) -> None:
    if mode is not None and mode not in VALID_MODES:
        raise ValueError(f"Unsupported mode: {mode}")
    if version not in VALID_VERSIONS:
        raise ValueError(f"Unsupported EPUB version: {version}")
    if version == "2.0" and mode in {"nav", "mo"}:
        raise ValueError(f"Mode {mode!r} requires EPUB version 3.0")


def check(
    source: str | Path | BytesIO,
    *,
    mode: str | None = None,
    version: str = "3.0",
    profile: str = "default",
) -> Report:
    """Validate an EPUB publication or a single EPUB resource.

    Parameters
    ----------
    source : str, pathlib.Path, or io.BytesIO
        EPUB archive, expanded EPUB directory, or single resource to validate.
        A ``BytesIO`` instance is read from the beginning and restored to its
        original position before this function returns.
    mode : str or None, default None
        Validation mode. Use ``None`` for an EPUB archive, ``"exp"`` for an
        expanded EPUB directory, or one of ``"opf"``, ``"xhtml"``, ``"svg"``,
        ``"nav"``, and ``"mo"`` for a single Package Document, content
        document, Navigation Document, or Media Overlay. ``"exp"`` cannot be
        combined with a ``BytesIO`` source.
    version : str, default "3.0"
        EPUB rules for single-resource validation. Accepted values are ``"2.0"``
        and ``"3.0"``. EPUB archives and expanded EPUBs detect their version
        from the Package Document.

    Returns
    -------
    Report
        Validation report containing ``diagnostics``, ``usage``, ``metadata``,
        and ``items``.

    Raises
    ------
    ValueError
        If ``mode="exp"`` is used with a ``BytesIO`` source, or if ``mode``
        or ``version`` is unsupported.
    """
    _validate_options(mode, version)
    if profile not in {"default", "dict", "edupub", "idx", "preview"}:
        raise ValueError(f"Unsupported profile: {profile}")
    stream = source if isinstance(source, BytesIO) else None
    if stream is not None and mode == "exp":
        raise ValueError("mode='exp' requires a directory path, not BytesIO")
    path_string = "<BytesIO>" if stream is not None else str(source)
    report = Report(path_string)
    report.metadata["singleFile"] = mode in {"opf", "xhtml", "svg", "nav", "mo"}
    report.metadata["mode"] = mode
    started = time.monotonic()
    position = stream.tell() if stream is not None else None
    try:
        source = EpubSource(path_string, report, mode == "exp", stream)
        validator = Validator(source, report, version, profile)
        if mode in {"opf", "xhtml", "svg", "nav", "mo"}:
            if stream is None and not Path(path_string).exists():
                report.metadata["processError"] = f'File not found: "{path_string}"'
                return report
            validator.check_single(mode)
        else:
            validator.check()
    finally:
        if stream is not None:
            stream.seek(position)
    report.metadata["elapsedTime"] = int((time.monotonic() - started) * 1000)
    if (
        "epubVersion" not in report.metadata
        and "processError" not in report.metadata
        and not report.metadata.get("archive_error")
    ):
        report.metadata["epubVersion"] = version
    report.metadata["nSpines"] = sum(
        1 for item in report.items if item["isSpineItem"]
    )
    if mode == "opf" and report.metadata.get("nSpines") == 0:
        report.metadata["nSpines"] = len(validator.spine_ids)
    report.items.sort(
        key=lambda item: item.get("id", "")
    )
    return report


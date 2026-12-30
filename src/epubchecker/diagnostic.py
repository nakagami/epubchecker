from dataclasses import dataclass, field
from typing import Any


@dataclass
class Location:
    path: str
    line: int = -1
    column: int = -1
    context: str | None = None

    def public_path(self, root: str) -> str:
        if self.path == root or not self.path:
            return root
        return f"{root}/{self.path}"


@dataclass
class Diagnostic:
    message_id: str
    severity: str
    text: str
    location: Location
    suggestion: str | None = None
    arguments: tuple[Any, ...] = field(default_factory=tuple)

    @property
    def key(self) -> tuple[str, str]:
        return self.message_id, self.text


class Report:
    def __init__(self, path: str) -> None:
        self.path = path
        self.diagnostics: list[Diagnostic] = []
        self.usage: list[Diagnostic] = []
        self.suppressed: list[Diagnostic] = []
        self._diagnostic_order: list[Diagnostic] = []
        self.metadata: dict[str, Any] = {}
        self.items: list[dict[str, Any]] = []

    def add(
        self,
        message_id: str,
        location: Location | str | None = None,
        *arguments: Any,
        severity: str | None = None,
        suggestion: str | None = None,
    ) -> None:
        from .messages import messages

        if isinstance(location, str) or location is None:
            location = Location(location or "")
        effective_severity = severity or messages.severity(message_id)
        text = messages.format(message_id, *arguments)
        if message_id.replace("_", "-") == "RSC-028" and arguments == ("",):
            text = text.replace("but  was", "but was")
        if message_id.replace("_", "-") == "PKG-003":
            text = text.replace(".  This", ". This")
        public_id = message_id.replace("_", "-")
        if public_id == "PKG-027":
            text = text.rstrip() + " "
        if public_id in {
            "HTM-054", "HTM-055", "HTM-057", "HTM-058", "HTM-060a", "HTM-060b", "HTM-061",
            "HTM-056", "HTM-059", "HTM-062", "HTM-063",
            "MED-007", "MED-010", "MED-011", "MED-012", "MED-013", "MED-014",
            "MED-015", "MED-016", "MED-017", "MED-018",
        }:
            public_id = public_id.replace("-", "_")
        if public_id == "OPF-067":
            text = text.replace("as  a", "as a")
        diagnostic = Diagnostic(
            public_id,
            effective_severity,
            text,
            location,
            suggestion,
            arguments,
        )
        if effective_severity == "SUPPRESSED":
            self.suppressed.append(diagnostic)
            return
        (self.usage if diagnostic.severity == "USAGE" else self.diagnostics).append(
            diagnostic
        )
        self._diagnostic_order.append(diagnostic)

    def count(self, severity: str) -> int:
        return sum(item.severity == severity for item in self.all_diagnostics)

    def reclassify(
        self, diagnostic: Diagnostic, severity: str
    ) -> None:
        for container in (
            self.suppressed,
            self.usage,
            self.diagnostics,
        ):
            if diagnostic in container:
                container.remove(diagnostic)
        diagnostic.severity = severity
        if severity == "SUPPRESSED":
            self.suppressed.append(diagnostic)
            return
        (
            self.usage if severity == "USAGE" else self.diagnostics
        ).append(diagnostic)
        if diagnostic not in self._diagnostic_order:
            self._diagnostic_order.append(diagnostic)

    @property
    def all_diagnostics(self) -> list[Diagnostic]:
        return [
            item
            for item in self._diagnostic_order
            if item.severity != "SUPPRESSED"
        ]

    @property
    def has_errors(self) -> bool:
        return bool(self.count("FATAL") or self.count("ERROR"))


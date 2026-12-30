from importlib.resources import files
import re

_JAVA_FORMAT = re.compile(r"%(\d+)\$s")
_SEVERITY = re.compile(
    r"severities\.put\(MessageId\.([A-Za-z0-9_]+),\s*Severity\.([A-Z]+)\)"
)


def _properties(name: str) -> dict[str, str]:
    text = files("epubchecker").joinpath("data", name).read_text("utf-8")
    result: dict[str, str] = {}
    current = ""
    for raw in text.splitlines():
        line = raw.lstrip()
        if line.startswith(("#", "!")) and not current:
            continue
        if current and raw.endswith("\\"):
            current += line[:-1]
            continue
        if current:
            line = current + line
            current = ""
        elif raw.endswith("\\"):
            current = line[:-1]
            continue
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.lstrip().replace(r"\n", "\n").replace(r"\ ", " ")
    return result


class MessageCatalog:
    def __init__(self) -> None:
        self.validation = _properties("MessageBundle.properties")
        self.cli = _properties("CliMessages.properties")
        severity_text = (
            files("epubchecker")
            .joinpath("data", "DefaultSeverities.txt")
            .read_text("utf-8")
        )
        self.severities = {
            code.replace("_", "-"): severity
            for code, severity in _SEVERITY.findall(severity_text)
        }

    def text(self, message_id: str) -> str:
        return self.validation.get(message_id.replace("-", "_"), message_id)

    def format(self, message_id: str, *args: object) -> str:
        value = self.text(message_id)
        value = _JAVA_FORMAT.sub(lambda match: "{" + str(int(match.group(1)) - 1) + "}", value)
        try:
            return value.format(*args)
        except (IndexError, KeyError, ValueError):
            return value

    def severity(self, message_id: str) -> str:
        return self.severities.get(message_id.replace("_", "-"), "ERROR")

    def parameter_count(self, message_id: str, *, suggestion: bool = False) -> int:
        key = message_id.replace("-", "_") + ("_SUG" if suggestion else "")
        template = self.validation.get(key, "")
        return max(
            (int(match.group(1)) for match in _JAVA_FORMAT.finditer(template)),
            default=0,
        )

    def cli_format(self, key: str, *args: object) -> str:
        value = _JAVA_FORMAT.sub(
            lambda match: "{" + str(int(match.group(1)) - 1) + "}",
            self.cli[key],
        )
        return value.format(*args)

    @staticmethod
    def custom_format(value: str, *args: object) -> str:
        value = _JAVA_FORMAT.sub(
            lambda match: "{" + str(int(match.group(1)) - 1) + "}",
            value,
        )
        try:
            return value.format(*args)
        except (IndexError, KeyError, ValueError):
            return value


messages = MessageCatalog()


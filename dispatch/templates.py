"""Plain-text template syntax shared by the API and delivery workers."""
import re

NAME = r"[a-z][a-z0-9_]{0,63}"
MAX_FIELDS = 64
MAX_OUTPUT = 16384
# Match complete tokens first. A leftover single brace means invalid syntax.
_TOKEN = re.compile(r"{{|}}|{(" + NAME + r")}|[{}]")


class TemplateError(ValueError):
    """A template or its supplied variables cannot be rendered."""


def placeholders(body: str) -> set[str]:
    fields = set()
    for token in _TOKEN.finditer(body):
        if token.group(1):
            fields.add(token.group(1))
        elif token.group() in ("{", "}"):
            raise TemplateError("Use {field_name} for a field or double braces for literal braces.")
    if len(fields) > MAX_FIELDS:
        raise TemplateError(f"Use at most {MAX_FIELDS} distinct fields.")
    return fields


def render(body: str, variables: dict[str, str]) -> str:
    """Insert each value as literal text exactly once, without interpreting its contents."""
    fields = placeholders(body)
    missing = fields.difference(variables)
    if missing:
        raise TemplateError("Missing variables: " + ", ".join(sorted(missing)))
    if variables.keys() - fields:
        raise TemplateError("Remove variables that are not used by this template.")

    def substitute(token):
        name = token.group(1)
        return variables[name] if name else token.group()[0]

    result = _TOKEN.sub(substitute, body)
    if len(result) > MAX_OUTPUT:
        raise TemplateError(f"Rendered text exceeds {MAX_OUTPUT} characters.")
    return result

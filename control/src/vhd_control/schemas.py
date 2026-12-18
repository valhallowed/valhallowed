"""Validation against the schemas a release ships, in schema/ and contracts/."""

import functools
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, cast

from jsonschema import Draft202012Validator, ValidationError, validators
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

# jsonschema's own type for a schema document.
_Schema = bool | Mapping[str, Any]


def _pattern(checker: Any, pattern: str, instance: object, schema: object) -> Iterator[ValidationError]:
    """JSON Schema's pattern, with $ meaning the end of the string, as ECMA-262 has it: Python's
    $ also matches before a final newline, which would let "name\\n" through."""
    if isinstance(instance, str) and not re.search(_ecma(pattern), instance):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


@functools.cache
def _ecma(pattern: str) -> str:
    """The pattern with each $ outside a class and not escaped written as Python's \\Z."""
    out: list[str] = []
    in_class = False
    at = 0
    while at < len(pattern):
        char = pattern[at]
        if char == "\\":
            out.append(pattern[at : at + 2])
            at += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
            # A ] first in a class, after any ^, is one of its characters, not its end, as Python
            # reads it; ECMA-262 reads [] as empty and [^] as any character, which no contract uses.
            for literal in "^]":
                if pattern[at + 1 : at + 2] == literal:
                    out.append(char)
                    at += 1
                    char = literal
            out.append(char)
            at += 1
            continue
        elif char == "$":
            char = r"\Z"
        out.append(char)
        at += 1
    return "".join(out)


# The schemas' validator: draft 2020-12, with the pattern above.
Validator = cast(type[Draft202012Validator], validators.extend(Draft202012Validator, {"pattern": _pattern}))


class Schemas:
    """The schemas under root, which holds schema/ and contracts/. A schema refers to
    another by relative path, so each gets its own file URI and the registry holds every
    schema it may name: validation never reads a file it was not given."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._validators: dict[str, Draft202012Validator] = {}
        self._registry: Registry[_Schema] = Registry()
        for path in [*(root / "schema").glob("*.schema.json"), *(root / "contracts").glob("*.schema.json")]:
            resource: Resource[_Schema] = Resource.from_contents(
                json.loads(path.read_text()), default_specification=DRAFT202012
            )
            self._registry = self._registry.with_resource(path.resolve().as_uri(), resource)

    def document(self, name: str) -> dict[str, Any]:
        """The schema at name, relative to root, such as schema/manifest.schema.json."""
        document: dict[str, Any] = json.loads((self._root / name).read_text())
        return document

    def problem(self, name: str, instance: object, *, secret: bool = False) -> str | None:
        """The first way instance breaks the schema at name, or None if it meets it. For a
        secret document it names where and which rule, never the value: jsonschema's own
        message quotes the instance, and this text reaches logs and status."""
        validator = self._validators.get(name)
        if validator is None:
            schema = self.document(name)
            schema["$id"] = (self._root / name).resolve().as_uri()
            validator = self._validators[name] = Validator(schema, registry=self._registry)
        errors = sorted(validator.iter_errors(instance), key=lambda e: list(e.absolute_path))
        if not errors:
            return None
        error = errors[0]
        where = "/".join(str(p) for p in error.absolute_path) or "(root)"
        return f"at {where}: {_rule(error) if secret else error.message}"


def _rule(error: ValidationError) -> str:
    """What a value breaks, without the value. The messages kept name keys, never values."""
    # jsonschema's stubs type the keyword as a validator; at run time it is the keyword's name.
    keyword = str(error.validator)
    if keyword in ("additionalProperties", "required"):
        return error.message
    return f"breaks {keyword} {json.dumps(error.validator_value)}"

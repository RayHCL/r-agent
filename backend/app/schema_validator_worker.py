"""Isolated JSON Schema argument validation. stdin/stdout never contain diagnostics."""

import json
import sys

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable


def main() -> int:
    # Wall time and process cleanup are enforced by the async parent. These
    # limits also stop a worker if its parent exits unexpectedly.
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
        if sys.platform == "linux":
            resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    except (ImportError, OSError, ValueError):
        pass
    try:
        schema, arguments = json.load(sys.stdin)
        Draft202012Validator(schema, registry=Registry()).validate(arguments)
    except (ValidationError, SchemaError, Unresolvable, ValueError, TypeError, RecursionError):
        return 1
    except Exception:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

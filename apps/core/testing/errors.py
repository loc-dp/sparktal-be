"""Read an API error body in a test by its messages, leaving the codes aside."""

from typing import Any


def plain_errors(body: Any) -> dict[str, Any]:
    """The messages by field for a validation error, else the one `detail`.

    It reads only the error contract, so it does not depend on the old top-level field keys.
    """
    if "fields" in body:
        return {name: [e["detail"] for e in errors] for name, errors in body["fields"].items()}
    return {"detail": body["detail"]}

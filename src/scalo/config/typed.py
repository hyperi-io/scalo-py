# Project:   scalo
# File:      config/typed.py
# Purpose:   Bind the config cascade to a typed model, as scalo-rs's load_typed does
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Read the config cascade into a typed model, such as a pydantic ``BaseModel``.

Mirrors ``scalo::config::load_typed`` in scalo-rs: the model's defaults sit beneath the
cascade, and a value that does not fit the model fails the load.
"""

import sys
from collections.abc import Mapping
from typing import Any, Protocol, Self

from scalo.config.config import get_config

__all__ = ["load_typed"]

# Dynaconf keeps the load_dotenv option the cascade is built with as a key, which no model has.
_OPTION_KEYS = frozenset({"LOAD_DOTENV"})


class _Validates(Protocol):
    """A model class with pydantic v2's ``model_validate``."""

    @classmethod
    def model_validate(cls, obj: Any, /) -> Self: ...


def load_typed[M: _Validates](model: type[M], **get_config_kwargs: Any) -> M:
    """Return ``model`` built from the cascade :func:`~scalo.config.get_config` reads with ``get_config_kwargs``.

    Keys match the model's field names in lowercase. An all-caps key, as an env var or
    Dynaconf's top level writes it, reads in lowercase. A key in any other case is kept,
    so a mapping field such as a header table keeps ``X-Trace``.

    Args:
        model: A class with ``model_validate``, such as a pydantic model.
        **get_config_kwargs: Passed to :func:`~scalo.config.get_config`, such as ``env_prefix``.

    Returns:
        The validated model.

    Raises:
        pydantic.ValidationError: The cascade does not fit ``model``, with pydantic models. It
            names each field and what is wrong with it, and leaves out the values.
    """
    config = get_config(**get_config_kwargs)
    tree = {key: value for key, value in config.as_dict().items() if key not in _OPTION_KEYS}
    try:
        return model.model_validate(_fold(tree))
    except ValueError as exc:
        error = _without_values(exc)
        if error is exc:
            raise
    # Raised out here, so the error that holds the values is not its __context__.
    raise error


def _without_values(error: ValueError) -> ValueError:
    """Return a pydantic error with no input values, and any other error as it is.

    A missing field's error holds the section around it, so a missing host would print the password.
    """
    core = sys.modules.get("pydantic_core")
    if core is None or not isinstance(error, core.ValidationError):
        return error
    details = [
        {
            "type": core.PydanticCustomError(line["type"], "{message}", {"message": _message(line)}),
            "loc": line["loc"],
            "input": None,
        }
        for line in error.errors(include_url=False, include_input=False)
    ]
    return core.ValidationError.from_exception_data(error.title, details, hide_input=True)


def _fold(node: Any) -> Any:
    """Return ``node`` with every all-caps mapping key, at any depth, in lowercase."""
    if isinstance(node, Mapping):
        return {
            (key.lower() if isinstance(key, str) and key.isupper() else key): _fold(value)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_fold(item) for item in node]
    return node


def _message(line: Mapping[str, Any]) -> str:
    """Return a pydantic error line's message, without the tag in ``union_tag_invalid``, the one that quotes the input."""
    if line["type"] != "union_tag_invalid":
        return line["msg"]
    context = line["ctx"]
    return f"Input tag at {context['discriminator']} is not one of the expected tags: {context['expected_tags']}"

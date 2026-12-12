#  Project:   scalo
#  File:      src/scalo/logger/scrub/types.py
#  Purpose:   Scrubber Protocol -- discrete-object contract per spec Section 2.3
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Protocol every scrubber satisfies.

The scrubber is an object, not a free function or global state. Implementations:

- :class:`LayeredScrubber` -- grippo configured from a ``ScrubConfig``
- :class:`NoOpScrubber` -- pass-through for testing
- Consumer code may implement its own for a special case, such as an audit
  log channel with relaxed rules
"""

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Scrubber(Protocol):
    """A scrubber redacts sensitive content from a log-record string.

    Implementations MUST satisfy these properties:

    - **Stateless from the caller's perspective.** Each call to
      :meth:`scrub` is independent.
    - **Thread-safe**. Loggers call from many threads, so the scrubber
      method must be safe to invoke concurrently.
    - **Idempotent on already-redacted input.** Calling :meth:`scrub`
      twice on the same input produces the same output as calling
      it once (no double-redaction labels, no progressive damage).
    - **Fails closed.** A scrubber that cannot scrub raises, and the logger
      writes a placeholder in place of the text it was given.
    """

    def scrub(self, text: str) -> str:
        """Return ``text`` with sensitive content redacted.

        Args:
            text: The log record content as a string. May span
                multiple lines, contain non-ASCII codepoints, and
                include arbitrary user data.

        Returns:
            The redacted string. If no redaction was needed, returns
            the input unchanged (may be the same object).
        """
        ...


@runtime_checkable
class ValueScrubber(Scrubber, Protocol):
    """A scrubber that also scrubs a record's fields, as :class:`LayeredScrubber` does.

    The logger hands one the fields whole. Any other :class:`Scrubber` gets
    each key and string through :meth:`scrub`, after scalo masks the values
    under credential names.
    """

    def scrub_value(self, value: object, *, names_only: bool = False, max_depth: int, max_strings: int) -> Any:
        """Return a JSON-native copy of ``value`` with its keys and strings scrubbed.

        Args:
            value: The record's fields, or any value.
            names_only: Mask the values under credential names and nothing else.
            max_depth: A container this deep reads ``<depth limit>``.
            max_strings: The keys and strings read inside containers.

        Returns:
            The scrubbed copy.
        """
        ...

#  Project:   scalo
#  File:      tests/unit/test_cli_output.py
#  Purpose:   The print helpers write a message as given, brackets included
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""scalo.cli.output: text in square brackets or between colons is text, not Rich markup."""

import pytest

from scalo.cli import output

# A section name, a pydantic error tail, a path Rich reads as a closing tag, a real tag, and an emoji code.
MESSAGES = [
    "missing [database] section",
    "Field required [type=missing, input_value={}, input_type=dict]",
    "failed, see [/var/log/svc]",
    "[bold]x[/bold]",
    "no field :id: in arn:aws:key:1",
]


@pytest.fixture(autouse=True)
def _wide(monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")


@pytest.mark.parametrize("message", MESSAGES)
@pytest.mark.parametrize("helper", ["print_success", "print_error", "print_warning", "print_info"])
def test_a_message_prints_as_written(capsys, helper, message):
    getattr(output, helper)(message)

    captured = capsys.readouterr()
    assert message in captured.out + captured.err


@pytest.mark.parametrize("message", MESSAGES)
def test_a_dict_and_a_table_print_their_text_as_written(capsys, message):
    output.print_dict({message: message}, title=message)
    output.print_table([{"detail": message}], title=message)
    output.print_table([[message]], headers=[message])

    assert capsys.readouterr().out.count(message) == 7

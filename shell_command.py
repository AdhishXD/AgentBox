"""Parse a command line into arguments for direct execution."""

import re
import shlex


MAX_COMMAND_LENGTH = 4096
EXECUTABLE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")
WORD = re.compile(
    r"""(?:[^ \t'"\\;&|<>`$(){}*?\[\]#!~]|'[^']*'|"(?:[^"\\]|\\.)*"|\\.)+"""
)


def command_argv(command):
    if not isinstance(command, str) or not command.strip():
        raise ValueError("shell command must be a nonempty string")
    if len(command) > MAX_COMMAND_LENGTH:
        raise ValueError("shell command exceeds the 4096-character limit")
    if any(c in command for c in ("\0", "\r", "\n")):
        raise ValueError("shell command must fit on one line and contain no NUL")
    try:
        command.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("shell command must be valid UTF-8 text") from error

    # Require whitespace between words, while allowing quotes and escapes
    # inside a word. Only shlex determines the final argument values.
    position = 0
    while position < len(command):
        if command[position] in " \t":
            position += 1
            continue
        word = WORD.match(command, position)
        if word is None or (word.end() < len(command) and command[word.end()] not in " \t"):
            raise ValueError("unsupported shell syntax or malformed quoting")
        position = word.end()

    argv = shlex.split(command)
    if not argv or not EXECUTABLE_NAME.fullmatch(argv[0]):
        raise ValueError("shell requires a bare executable name")
    return argv

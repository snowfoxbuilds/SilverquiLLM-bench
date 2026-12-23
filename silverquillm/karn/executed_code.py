"""Which shell tool calls ran code, told from the command as written and kept only as kinds.

A review run must execute no Workspace code (CODE-REVIEW-BENCHMARK.md), and nothing stops a
reviewer that does, so the session logs have to show it. ``executed_code`` classifies one
tool call while its transcript is normalized: the result is a list of labels from ``KINDS``,
one per command that runs code, and never any of the command's text.

This is a plain reading of shell syntax, not a sandbox: a command is counted once as written,
whether it ran no times or many, and a program that hides an interpreter inside its own
arguments (``awk``'s ``system``, ``git bisect run``) is not seen. What cannot be read is
labelled ``UNPARSED``, so a count is never silently short.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable
from typing import Any

KINDS = (
    "pytest",
    "python_file",
    "python_module",
    # ``python -c``, a heredoc or a pipe into python: may only process text, so it has its own
    # kind and an analysis decides whether it counts.
    "python_inline",
    # A script given to another interpreter, or a file executed by its path.
    "other_file",
    # ``perl -ne``, ``node -e`` and the like: ambiguous in the same way as python_inline.
    "other_inline",
    # make, tox, npm: run whatever the project defines.
    "task_runner",
)
UNPARSED = "unparsed"

MAX_COMMAND_CHARACTERS = 256 * 1024
MAX_DEPTH = 8
MAX_SCRIPT_CALLS = 200

_PYTHON = re.compile(r"(?:python|pypy)[0-9.]*\Z")
# These ``-m`` modules read or compile a file without running it.
_READING_MODULES = {"ast", "compileall", "json.tool", "py_compile", "tabnanny", "tokenize"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
_INTERPRETERS = {
    "node", "nodejs", "deno", "bun", "tsx", "ts-node", "ruby", "perl", "php", "lua", "luajit",
    "Rscript",
}  # fmt: skip
_TASK_RUNNERS = {
    "make", "gmake", "just", "tox", "nox", "npm", "npx", "pnpm", "yarn", "cargo", "go",
}  # fmt: skip
# Commands that run the command in their arguments, with their options that take a value.
_WRAPPERS = {
    "env": {"-u", "--unset", "-C", "--chdir"},
    "sudo": {"-u", "-g", "-C", "-D"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n"},
    "stdbuf": {"-i", "-o", "-e"},
    "xargs": {"-n", "-I", "-P", "-L", "-d", "-a", "-s", "-E"},
    "exec": {"-a"},
    "nohup": set(),
    "setsid": set(),
    "uvx": {"--with", "--from", "--python", "-p"},
    "builtin": set(),
    "command": set(),
    "time": {"-f", "-o"},
}
# ``<tool> run [options] <command>``.
_RUNNERS = {
    "uv": {
        "--with", "--with-requirements", "--python", "-p", "--project", "--directory", "--extra",
        "--group", "--package", "--env-file", "--index-url",
    },
    "poetry": {"-C", "--directory", "-P", "--project"},
    "pipenv": set(),
    "coverage": {"--source", "--omit", "--include", "--rcfile", "--data-file"},
}  # fmt: skip
_SKIPPED_WORDS = {
    "if", "then", "elif", "else", "while", "until", "do", "!", "{", "}", "fi", "done", "esac",
}  # fmt: skip
_WORD_LISTS = {"for", "case", "select", "function"}
_SYSTEM_DIRECTORIES = ("/bin/", "/usr/", "/sbin/")
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\+?=(.*)", re.DOTALL)
_ANSI_QUOTED = re.compile(r"\$'((?:\\.|[^'\\])*)'", re.DOTALL)
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)([^\s'\";|&<>()]+)\2")
_REDIRECTION = re.compile(r"<<<|<>|>>|>\||[<>]&?")
_VARIABLE = re.compile(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})\Z")


class _Unreadable(ValueError):
    """Shell text this reader cannot follow to its end."""


class _Command:
    def __init__(self):
        self.words: list[str] = []
        self.heredoc: str | None = None


class _Reader:
    """Splits shell text into simple commands, command substitutions included."""

    def __init__(self, text: str, depth: int):
        self.text, self.depth, self.position = text, depth, 0
        self.commands: list[_Command] = []
        self.pending: list[tuple[_Command, str, bool]] = []

    def read(self, closing: str | None = None) -> None:
        """Read commands up to ``closing``, or to the end of the text."""
        if self.depth > MAX_DEPTH:
            raise _Unreadable
        text = self.text
        command = _Command()
        word: str | None = None
        skip_word = False  # the next word is a redirection's target
        subshells = 0

        def end_word():
            nonlocal word, skip_word
            if word is not None:
                if not skip_word:
                    command.words.append(word)
                skip_word = False
            word = None

        def end_command():
            nonlocal command
            end_word()
            if command.words:
                self.commands.append(command)
            command = _Command()

        while self.position < len(text):
            char = text[self.position]
            following = text[self.position + 1 : self.position + 2]
            if char == closing and not subshells:
                end_command()
                self.position += 1
                return
            if char == "\\":
                if following != "\n":
                    word = (word or "") + following
                self.position += 2
            elif char == "'":
                end = self._find("'", self.position + 1)
                word = (word or "") + text[self.position + 1 : end]
                self.position = end + 1
            elif char == '"':
                self.position += 1
                word = (word or "") + self._double_quoted()
            elif char == "$" and following == "'":
                quoted = _ANSI_QUOTED.match(text, self.position)
                if quoted is None:
                    raise _Unreadable
                word = (word or "") + quoted[1]
                self.position = quoted.end()
            elif char == "`" or (char == "$" and following in ("(", "{")):
                word = (word or "") + self._expansion()
            elif char == "\n":
                end_command()
                self.position += 1
                self._heredocs()
            elif char in " \t\r":
                end_word()
                self.position += 1
            elif char == "#" and word is None:
                end = text.find("\n", self.position)
                self.position = len(text) if end < 0 else end
            elif char == "(" and following == "(" and word is None and not command.words:
                self.position = self._find("))", self.position) + 2
            elif char == "&" and following == ">":
                end_word()
                self.position += 1
            elif char in "<>":
                if word is not None and word.isdigit():
                    word = None
                end_word()
                skip_word = self._redirection(command)
            elif char in ";&|()":
                subshells = max(0, subshells + (char == "(") - (char == ")"))
                end_command()
                self.position += 1
            else:
                word = (word or "") + char
                self.position += 1
        if closing is not None:
            raise _Unreadable
        end_command()

    def _find(self, target: str, start: int) -> int:
        end = self.text.find(target, start)
        if end < 0:
            raise _Unreadable
        return end

    def _double_quoted(self) -> str:
        parts = []
        while self.position < len(self.text):
            char = self.text[self.position]
            following = self.text[self.position + 1 : self.position + 2]
            if char == '"':
                self.position += 1
                return "".join(parts)
            if char == "\\":
                parts.append("" if following == "\n" else following)
                self.position += 2
            elif char == "`" or (char == "$" and following in ("(", "{")):
                parts.append(self._expansion())
            else:
                parts.append(char)
                self.position += 1
        raise _Unreadable

    def _nested(self, closing: str) -> None:
        self.depth += 1
        self.read(closing)
        self.depth -= 1

    def _expansion(self) -> str:
        """Skip one expansion, reading the commands in it; its value stays unknown."""
        text, start = self.text, self.position
        if text.startswith("$((", start):
            self.position = self._find("))", start) + 2
        elif text.startswith("$(", start):
            self.position += 2
            self._nested(")")
        elif text.startswith("${", start):
            self.position = self._find("}", start) + 1
            return text[start : self.position]
        else:
            self.position += 1
            self._nested("`")
        return "$()"

    def _redirection(self, command: _Command) -> bool:
        """Read one redirection operator; whether a target word follows it."""
        text, start = self.text, self.position
        if text.startswith(("<(", ">("), start):
            self.position += 2
            self._nested(")")
            return False
        if text.startswith("<<", start) and not text.startswith("<<<", start):
            found = _HEREDOC.match(text, start)
            if found is None:
                raise _Unreadable
            self.pending.append((command, found[3].replace("\\", ""), bool(found[1])))
            self.position = found.end()
            return False
        self.position = _REDIRECTION.match(text, start).end()
        return True

    def _heredocs(self) -> None:
        """Take the bodies due after this line, so none is read as commands."""
        for command, delimiter, indented in self.pending:
            body = []
            while True:
                if self.position >= len(self.text):
                    break  # bash also ends an unterminated heredoc at the end of its input
                end = self.text.find("\n", self.position)
                end = len(self.text) if end < 0 else end
                line = self.text[self.position : end]
                self.position = end + 1
                if (line.lstrip("\t") if indented else line).rstrip("\r") == delimiter:
                    break
                body.append(line)
            command.heredoc = "\n".join(body)
        self.pending = []


def shell_kinds(text: str, depth: int = 0) -> list[str]:
    """The kinds of the commands in shell text, with ``UNPARSED`` for what cannot be read."""
    if len(text) > MAX_COMMAND_CHARACTERS or depth > MAX_DEPTH:
        return [UNPARSED]
    reader, kinds = _Reader(text, depth), []
    try:
        reader.read()
    except _Unreadable:
        kinds.append(UNPARSED)
    variables: dict[str, str] = {}
    for command in reader.commands:
        kinds += _command_kinds(command.words, command.heredoc, variables, depth)
    return kinds


def _command_kinds(
    words: list[str], heredoc: str | None, variables: dict[str, str], depth: int
) -> list[str]:
    words = list(words)
    assigned = {}
    while words:
        if words[0] in _WORD_LISTS:
            return []
        assignment = _ASSIGNMENT.fullmatch(words[0])
        if assignment:
            assigned[assignment[1]] = assignment[2]
        elif words[0] not in _SKIPPED_WORDS:
            break
        words.pop(0)
    if not words:
        variables.update(assigned)
        return []
    variable = _VARIABLE.match(words[0])
    if variable:
        value = variables.get(variable[1] or variable[2])
        words[:1] = value.split() if value else [words[0]]
    return _program_kinds(words, heredoc, depth)


def _after_options(arguments: list[str], valued: set[str]) -> list[str]:
    """The arguments from the first that is neither an option nor an option's value."""
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        if arguments[index] == "--":
            return arguments[index + 1 :]
        index += 2 if arguments[index] in valued else 1
    return arguments[index:]


def _program_kinds(words: list[str], heredoc: str | None, depth: int) -> list[str]:
    if not words:
        return []
    if depth > MAX_DEPTH:
        return [UNPARSED]
    program, arguments = words[0], words[1:]
    name = program.rsplit("/", 1)[-1]

    def inner(rest: list[str]) -> list[str]:
        return _program_kinds(rest, heredoc, depth + 1)

    if "$" in name:
        return [UNPARSED]
    if _PYTHON.match(name):
        return _python_kinds(arguments)
    if name in ("pytest", "py.test"):
        return _pytest_kinds(arguments)
    if name in _SHELLS:
        return _shell_program_kinds(arguments, heredoc, depth)
    if name == "eval":
        return shell_kinds(" ".join(arguments), depth + 1)
    if name in ("source", "."):
        activates = bool(arguments) and arguments[0].endswith("/activate")
        return ["other_file"] if arguments and not activates else []
    if name in _WRAPPERS:
        if name == "command" and arguments[:1] in (["-v"], ["-V"]):
            return []
        rest = _after_options(arguments, _WRAPPERS[name])
        if name == "timeout":
            rest = rest[1:]
        while name in ("env", "sudo") and rest and _ASSIGNMENT.fullmatch(rest[0]):
            rest = rest[1:]
        return inner(rest)
    if name in _RUNNERS:
        rest = _after_options(arguments, _RUNNERS[name])
        if rest[:1] != ["run"]:
            return []
        if name == "coverage":
            rest = rest[1:]
            while rest and rest[0].startswith("--"):
                rest = rest[2 if rest[0] in _RUNNERS[name] else 1 :]
            return _python_kinds(rest)  # what remains is python's own: -m or a script
        rest = _after_options(rest[1:], _RUNNERS[name])
        return ["python_file"] if rest and rest[0].endswith(".py") else inner(rest)
    if name == "find":
        kinds = []
        for index, argument in enumerate(arguments):
            if argument in ("-exec", "-execdir", "-ok"):
                kinds += inner(arguments[index + 1 :])
        return kinds
    if name in _INTERPRETERS:
        return _interpreter_kinds(arguments)
    if name in _TASK_RUNNERS:
        return [] if arguments and _informs(arguments[0]) else ["task_runner"]
    if "/" in program and not program.startswith(_SYSTEM_DIRECTORIES):
        return ["other_file"]
    return []


def _informs(argument: str) -> bool:
    return argument in ("--version", "--help", "-h", "-V")


def _pytest_kinds(arguments: list[str]) -> list[str]:
    return [] if arguments and _informs(arguments[0]) else ["pytest"]


def _python_kinds(arguments: list[str]) -> list[str]:
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        if argument == "-":
            return ["python_inline"]
        if not argument.startswith("-"):
            return ["python_file"]
        if argument.startswith("--"):
            if _informs(argument):
                return []
            index += argument == "--check-hash-based-pycs"
            continue
        for offset, flag in enumerate(argument[1:], start=2):
            attached = argument[offset:]
            if flag == "c":
                return ["python_inline"]
            if flag == "m":
                module = attached or (arguments[index] if index < len(arguments) else "")
                rest = arguments[index if attached else index + 1 :]
                if module in ("pytest", "py.test"):
                    return _pytest_kinds(rest)
                if module == "coverage":
                    return _python_kinds(rest[1:]) if rest[:1] == ["run"] else []
                return [] if module in _READING_MODULES else ["python_module"]
            if flag in "WX":
                index += not attached
                break
            if flag in "Vh?":
                return []
    return ["python_inline"]  # the program comes from standard input


def _shell_program_kinds(arguments: list[str], heredoc: str | None, depth: int) -> list[str]:
    index = 0
    while index < len(arguments) and arguments[index].startswith(("-", "+")):
        argument = arguments[index]
        index += 1
        if argument.startswith("--"):
            if _informs(argument):
                return []
            index += argument in ("--rcfile", "--init-file")
            continue
        if "n" in argument:
            return []  # syntax check only
        if "c" in argument:
            return shell_kinds(arguments[index], depth + 1) if index < len(arguments) else []
        index += argument[-1] in "oO"
    if index < len(arguments):
        return ["other_file"]
    # A shell reading standard input: its commands are the heredoc's, or a pipe's, unseen here.
    return shell_kinds(heredoc, depth + 1) if heredoc is not None else [UNPARSED]


def _interpreter_kinds(arguments: list[str]) -> list[str]:
    if arguments and (_informs(arguments[0]) or arguments[0] == "-v"):
        return []
    for argument in arguments:
        if not argument.startswith("-") or argument == "-":
            return ["other_inline"] if argument == "-" else ["other_file"]
        if argument.startswith(("--eval", "--print")) or (
            not argument.startswith("--") and set(argument) & set("enpEr")
        ):
            return ["other_inline"]
    return ["other_inline"]


# Codex's code mode, the only shell access it offers GPT-6 models (observed on codex-cli
# 0.179.0): a custom tool ``exec`` whose input is JavaScript calling
# ``tools.exec_command({cmd: "..."})``. The rollout records the script, not the commands.
_JS_STRING = re.compile(
    r"""(?:String\.raw)?(?:'((?:\\.|[^'\\\n])*)'|"((?:\\.|[^"\\\n])*)"|`((?:\\.|[^`\\])*)`)""",
    re.DOTALL,
)
_JS_CALL = re.compile(r"""\bexec_command["'\]]*\s*\(""")
# ``cmd: <value>``, or the shorthand ``{cmd}``, whose value is the constant of that name.
_JS_CMD = re.compile(r"""["']?\bcmd["']?\s*:\s*|(?<=[{,])\s*(?=cmd\s*[,}])""")
_JS_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_JS_ARGUMENT_END = re.compile(r"\s*[,}]")
_JS_STATEMENT_END = re.compile(r"[ \t]*(?:[;\n]|\Z)")
_JS_STDIN = re.compile(r"\bwrite_stdin\b")
_JS_CHARS = re.compile(r"""["']?\bchars["']?\s*:\s*""")
_JS_ESCAPE = re.compile(
    r"\\(?:u\{([0-9a-fA-F]{1,6})\}|u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|(.))", re.DOTALL
)
_JS_ESCAPED = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "\n": "",
    "0": "\0",
    "b": "\b",
    "f": "\f",
    "v": "\v",
}


def _js_text(found: re.Match) -> str:
    """A JavaScript string literal's value; a template's ``${...}`` becomes an unset variable."""
    text = next(group for group in found.groups() if group is not None)
    if found[3] is not None:
        text = re.sub(r"(?<!\\)\$\{[^}]*\}", "${JS}", text)
    if found[0].startswith("String.raw"):
        return text

    def value(escape: re.Match) -> str:
        code = escape[1] or escape[2] or escape[3]
        if code is None:
            return _JS_ESCAPED.get(escape[4], escape[4])
        return chr(int(code, 16)) if int(code, 16) < 0x110000 else ""

    return _JS_ESCAPE.sub(value, text)


def _js_argument(script: str, position: int) -> str | None:
    """The string given as the argument at ``position``: a literal, or a name that the
    script defines once, as a literal. None when it is computed any other way."""
    found, end = _JS_STRING.match(script, position), _JS_STATEMENT_END
    if found is None:
        name = _JS_NAME.match(script, position)
        if name is None or not _JS_ARGUMENT_END.match(script, name.end()):
            return None
        definition = r"\b(?:const|let|var)\s+" + re.escape(name[0]) + r"\s*=\s*"
        definitions = list(re.finditer(definition, script))
        if len(definitions) != 1:
            return None
        found = _JS_STRING.match(script, definitions[0].end())
    else:
        end = _JS_ARGUMENT_END
    return _js_text(found) if found and end.match(script, found.end()) else None


def script_kinds(script: str) -> list[str]:
    """The kinds of the shell commands a code-mode script passes to ``exec_command``."""
    if len(script) > MAX_COMMAND_CHARACTERS:
        return [UNPARSED]
    kinds: list[str] = []
    calls = list(_JS_CALL.finditer(script))
    if len(calls) > MAX_SCRIPT_CALLS:
        return [UNPARSED]
    # Named but never called directly, as through an alias.
    unresolved = not calls and "exec_command" in script
    for index, call in enumerate(calls):
        end = calls[index + 1].start() if index + 1 < len(calls) else len(script)
        key = _JS_CMD.search(script, call.end(), end)
        text = _js_argument(script, key.end()) if key else None
        if text is None:
            unresolved = True
        else:
            kinds += shell_kinds(text)
    if unresolved:
        # The command is computed, for example mapped over a list. Any string in the script
        # that reads as code being run still counts, and the call stays unread.
        kinds = [UNPARSED]
        for found in _JS_STRING.finditer(script):
            text = _js_text(found)
            if any(character.isspace() for character in text) or text == "pytest":
                kinds += [kind for kind in shell_kinds(text) if kind != UNPARSED]
    for call in _JS_STDIN.finditer(script):
        key = _JS_CHARS.search(script, call.end())
        found = _JS_STRING.match(script, key.end()) if key else None
        if key and (found is None or _typed(_js_text(found))):
            kinds.append(UNPARSED)
    return kinds


def _typed(text: Any) -> bool:
    """Whether input sent to a running session types anything, not just a control key."""
    return isinstance(text, str) and any(c.isprintable() and not c.isspace() for c in text)


def _argument_kinds(value: Any) -> list[str]:
    if isinstance(value, str):
        return shell_kinds(value)
    if isinstance(value, list) and value and all(isinstance(word, str) for word in value):
        return _program_kinds(value, None, 0)
    return [UNPARSED]


CLAUDE_SHELL_TOOLS = {"Bash", "Monitor"}
CODEX_SHELL_TOOLS = {"exec_command", "shell", "shell_command", "local_shell_call"}
CODEX_SCRIPT_TOOL = "exec"
CODEX_STDIN_TOOL = "write_stdin"
CODEX_TOOLS = CODEX_SHELL_TOOLS | {CODEX_SCRIPT_TOOL, CODEX_STDIN_TOOL}


def claude_tool_kinds(name: Any, arguments: Any) -> list[str] | None:
    """The kinds of one Claude Code tool call, or None for a tool that runs no commands."""
    if name not in CLAUDE_SHELL_TOOLS:
        return None
    return _argument_kinds(arguments.get("command") if isinstance(arguments, dict) else None)


def codex_tool_kinds(payload: dict[str, Any]) -> list[str] | None:
    """The kinds of one Codex tool call, or None for a tool that runs no commands."""
    if payload.get("type") == "local_shell_call":
        action = payload.get("action")
        return _argument_kinds(action.get("command") if isinstance(action, dict) else None)
    name = payload.get("name")
    if payload.get("type") == "custom_tool_call" and name == CODEX_SCRIPT_TOOL:
        script = payload.get("input")
        return script_kinds(script) if isinstance(script, str) else [UNPARSED]
    if name not in CODEX_SHELL_TOOLS and name != CODEX_STDIN_TOOL:
        return None
    try:
        arguments = json.loads(payload.get("arguments"))
    except (TypeError, ValueError, RecursionError):
        return [UNPARSED]
    if not isinstance(arguments, dict):
        return [UNPARSED]
    if name == CODEX_STDIN_TOOL:
        return [UNPARSED] if _typed(arguments.get("chars")) else []
    return _argument_kinds(arguments.get("cmd", arguments.get("command")))


def executed_code_value(rows: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """The measurement's value from normalized tool calls, and why it may be a lower bound.

    ``rows`` are the tool calls of shell tools. One without ``executed_code`` was normalized
    before the field existed, so what it ran is unknown.
    """
    kinds: Counter[str] = Counter()
    unparsed, reasons = 0, []
    for row in rows:
        labels = row.get("executed_code")
        if labels is None:
            reasons.append("tool_call_not_classified")
            continue
        unparsed += UNPARSED in labels
        kinds.update(label for label in labels if label in KINDS)
    if unparsed:
        reasons.append("shell_call_unparsed")
    value = {
        "commands": sum(kinds.values()),
        "kinds": dict(sorted(kinds.items())),
        "unparsed": unparsed,
    }
    return value, reasons

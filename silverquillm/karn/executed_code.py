"""Which shell tool calls ran code, told from the command as written and kept only as kinds.

A review run must execute no Workspace code (CODE-REVIEW-BENCHMARK.md), and nothing stops a
reviewer that does, so the session logs have to show it. ``executed_code`` classifies one
tool call while its transcript is normalized: the result is a list of labels from ``KINDS``,
one per command that runs code, and never any of the command's text.

This is a plain reading of shell syntax, not a sandbox: a command is counted once as written,
whether it ran no times or many, and a program that hides an interpreter inside its own
arguments (``awk``'s ``system``, ``git bisect run``) is not seen. It never guesses: what is not
plainly readable is labelled ``UNPARSED``, beside the kinds that are known.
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
        "--with", "-w", "--with-editable", "--with-requirements", "--python", "-p", "--project",
        "--directory", "--extra", "--group", "--package", "--env-file", "--index-url", "--index",
    },
    "poetry": {"-C", "--directory", "-P", "--project"},
    "pipenv": set(),
    "coverage": {"--source", "--omit", "--include", "--rcfile", "--data-file"},
}  # fmt: skip
# Their options that take no value. Any other might take the next word, which would then pass
# for the program, so a command with one is unparsed.
_FLAGS = {
    "-0", "-E", "-H", "-a", "-c", "-f", "-i", "-l", "-n", "-p", "-q", "-r", "-t", "-v", "-w", "-x",
    "--active", "--all-extras", "--all-groups", "--all-packages", "--branch", "--dev", "--exact",
    "--foreground", "--frozen", "--ignore-environment", "--isolated", "--locked", "--no-cache",
    "--no-dev", "--no-project", "--no-run-if-empty", "--no-sync", "--null", "--offline",
    "--preserve-env", "--preserve-status", "--quiet", "--verbose",
}  # fmt: skip
# What ``<tool> run`` takes in the program's place, as python does.
_RUN_MODES = {"-", "-m", "--module", "-s", "--script", "--gui-script"}
_SKIPPED_WORDS = {
    "if", "then", "elif", "else", "while", "until", "do", "!", "{", "}", "fi", "done", "esac",
}  # fmt: skip
_WORD_LISTS = {"for", "case", "select", "function"}
_SYSTEM_DIRECTORIES = ("/bin/", "/usr/", "/sbin/")
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)", re.DOTALL)
_ANSI_QUOTED = re.compile(r"\$'((?:\\.|[^'\\])*)'", re.DOTALL)
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)([^\s'\";|&<>()]+)\2(?=[\s;|&<>()]|\Z)")
_ARITHMETIC = re.compile(r"\$?\(\((?:[^;`'\"\\\n$]|\$(?!\())*?\)\)")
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
        self.pending: list[tuple[_Command, str, bool, bool]] = []
        self.unread = False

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
                word = (word or "") + self._expanded('"')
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
                self._arithmetic()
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

    def _expanded(self, closing: str | None = None) -> str:
        """Read text in which only expansions are special, up to ``closing`` or to the end:
        double quotes, and the body of an unquoted heredoc. An expansion's value is unknown."""
        parts = []
        while self.position < len(self.text):
            char = self.text[self.position]
            following = self.text[self.position + 1 : self.position + 2]
            if char == closing:
                self.position += 1
                return "".join(parts)
            if char == "\\" and following and following in ("$", "`", "\\", "\n", closing):
                parts.append("" if following == "\n" else following)
                self.position += 2
            elif char == "`" or (char == "$" and following in ("(", "{")):
                parts.append(self._expansion())
            else:
                parts.append(char)
                self.position += 1
        if closing is not None:
            raise _Unreadable
        return "".join(parts)

    def _nested(self, closing: str) -> None:
        self.depth += 1
        self.read(closing)
        self.depth -= 1

    def _arithmetic(self) -> None:
        found = _ARITHMETIC.match(self.text, self.position)
        if found is None:
            raise _Unreadable
        self.position = found.end()

    def _parameter(self) -> str:
        """Skip one ``${...}``, reading the commands in its default or pattern."""
        text, start = self.text, self.position
        self.position += 2
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise _Unreadable
        while self.position < len(text):
            char = text[self.position]
            if char == "}":
                self.position += 1
                self.depth -= 1
                return text[start : self.position]
            if char in "'\"":
                raise _Unreadable
            if char == "`" or text.startswith(("$(", "${"), self.position):
                self._expansion()
            else:
                self.position += 2 if char == "\\" else 1
        raise _Unreadable

    def _expansion(self) -> str:
        """Skip one expansion, reading the commands in it; its value stays unknown."""
        text, start = self.text, self.position
        if text.startswith("$((", start):
            self._arithmetic()
        elif text.startswith("$(", start):
            self.position += 2
            self._nested(")")
        elif text.startswith("${", start):
            return self._parameter()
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
            quoted = bool(found[2]) or "\\" in found[3]
            self.pending.append((command, found[3].replace("\\", ""), bool(found[1]), quoted))
            self.position = found.end()
            return False
        self.position = _REDIRECTION.match(text, start).end()
        return True

    def _heredocs(self) -> None:
        """Take the bodies due after this line, so none is read as commands. The shell still
        runs the command substitutions of a body whose delimiter is not quoted."""
        for command, delimiter, indented, quoted in self.pending:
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
            if not quoted:
                expander = _Reader(command.heredoc, self.depth)
                try:
                    command.heredoc = expander._expanded()
                except _Unreadable:
                    self.unread = True
                self.unread |= expander.unread
                self.commands += expander.commands
        self.pending = []


def shell_kinds(text: str, depth: int = 0) -> list[str]:
    """The kinds of the commands in shell text, with ``UNPARSED`` for what cannot be read."""
    if len(text) > MAX_COMMAND_CHARACTERS or depth > MAX_DEPTH:
        return [UNPARSED]
    reader, kinds = _Reader(text, depth), []
    try:
        reader.read()
    except _Unreadable:
        reader.unread = True
    if reader.unread:
        kinds.append(UNPARSED)
    variables: dict[str, str | None] = {}
    for command in reader.commands:
        kinds += _command_kinds(command.words, command.heredoc, variables, depth)
    return kinds


def _command_kinds(
    words: list[str], heredoc: str | None, variables: dict[str, str | None], depth: int
) -> list[str]:
    words = list(words)
    assigned = {}
    while words:
        if words[0] in _WORD_LISTS:
            return []
        assignment = _ASSIGNMENT.fullmatch(words[0])
        if assignment:
            assigned[assignment[1]] = None if assignment[2] else assignment[3]
        elif words[0] not in _SKIPPED_WORDS:
            break
        words.pop(0)
    if not words:
        for name, value in assigned.items():
            # Assigned twice, which value holds depends on what ran.
            variables[name] = None if name in variables else value
        return []
    variable = _VARIABLE.match(words[0])
    if variable:
        value = variables.get(variable[1] or variable[2])
        words[:1] = value.split() if value else [words[0]]
    return _program_kinds(words, heredoc, depth)


def _after_options(arguments: list[str], valued: set[str]) -> list[str] | None:
    """The arguments from the first that is neither an option nor an option's value, or None
    after an option that might take the next word."""
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        argument = arguments[index]
        if argument == "--":
            return arguments[index + 1 :]
        if argument in valued:
            index += 1
        elif argument in _RUN_MODES or argument.startswith("--module="):
            break
        elif _informs(argument):
            return []
        elif not (
            argument in _FLAGS
            or argument[:2] in valued
            or re.fullmatch(r"--[a-z-]+=.*|-[0-9]+", argument, re.DOTALL)
        ):
            return None
        index += 1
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

    if "$" in name or name.startswith("-") or any(c.isspace() for c in name):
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
        if rest is None:
            return [UNPARSED]
        if name == "timeout":
            rest = rest[1:]
        while name in ("env", "sudo") and rest and _ASSIGNMENT.fullmatch(rest[0]):
            rest = rest[1:]
        return inner(rest)
    if name in _RUNNERS:
        rest = _after_options(arguments, _RUNNERS[name])
        if rest is None:
            return [UNPARSED]
        rest = _after_options(rest[1:], _RUNNERS[name]) if rest[:1] == ["run"] else []
        if rest is None:
            return [UNPARSED]
        if rest and (rest[0] in _RUN_MODES or rest[0].startswith("--module=")):
            return _mode_kinds(rest[0], rest[1:])
        if rest and (name == "coverage" or (name == "uv" and rest[0].endswith(".py"))):
            return ["python_file"]
        return inner(rest)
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


def _mode_kinds(mode: str, arguments: list[str]) -> list[str]:
    if mode == "-":
        return ["python_inline"]
    if mode.startswith("--module="):
        return _module_kinds([mode.partition("=")[2], *arguments])
    return _module_kinds(arguments) if mode in ("-m", "--module") else ["python_file"]


def _module_kinds(arguments: list[str]) -> list[str]:
    """The kinds of ``python -m <arguments>``."""
    if not arguments or "$" in arguments[0]:
        return [UNPARSED]
    module, rest = arguments[0], arguments[1:]
    if module in ("pytest", "py.test"):
        return _pytest_kinds(rest)
    if module == "coverage":
        return _program_kinds(arguments, None, 0)
    return [] if module in _READING_MODULES else ["python_module"]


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
                return _module_kinds([attached] * bool(attached) + arguments[index:])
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
_JS_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_JS_QUOTED = re.compile(r"""'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*\"""", re.DOTALL)
_JS_TEMPLATE = re.compile(r"`(?:\\.|[^`\\])*`", re.DOTALL)
# Bounded, so that a line of unclosed brackets is not scanned to its end from every slash.
_JS_REGEX = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\n]){0,500}\]|[^/\\\[\n]){1,1000}/[a-z]*")
_JS_ESCAPE = re.compile(
    r"\\(?:u\{([0-9a-fA-F]{1,6})\}|u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|(.))", re.DOTALL
)
_JS_ESCAPED = {"n": "\n", "t": "\t", "r": "\r", "\n": "", "b": "\b", "f": "\f", "v": "\v"}
# Every way to the nested tools: the ``tools`` object, or something that could reach it unseen.
_JS_TOOLS = re.compile(r"(?<![\w$.])(?:tools|globalThis|eval|Function)(?![\w$])")
_JS_TOOL_CALL = re.compile(r"tools\s*\.\s*([A-Za-z_$][\w$]*)\s*(\()?")
_JS_BRACKET = re.compile(r"[()\[\]{},]")
_JS_LITERAL_END = re.compile(r"[ \t]*(?:[;,]|\Z|\n\s*(?:[A-Za-z_$}]|\Z))")


def _js_value(body: str) -> str | None:
    """The value of a string literal's body, None with an escape this does not know."""
    unknown = False

    def value(escape: re.Match) -> str:
        nonlocal unknown
        code = escape[1] or escape[2] or escape[3]
        if code is None:
            unknown |= escape[4] in "0123456789ux"
            return _JS_ESCAPED.get(escape[4], escape[4])
        unknown |= int(code, 16) > 0x10FFFF
        return "" if unknown else chr(int(code, 16))

    text = _JS_ESCAPE.sub(value, body)
    return None if unknown else text


class _Script:
    """A script's code with its comments and the contents of its strings blanked.

    A light scan, not a parser: it only has to tell code from text, and gives up where that
    is in doubt. ``strings`` maps where each literal starts to its end and value.
    """

    def __init__(self, text: str):
        self.text = text
        self.strings: dict[int, tuple[int, str | None]] = {}
        self.constants: dict[str, str | None] = {}
        self.unread = False
        code, position = [], 0
        while position < len(text) and not self.unread:
            char, end = text[position], position + 1
            shown = char
            if text.startswith(("//", "/*"), position):
                closing = "\n" if text[end] == "/" else "*/"
                end = text.find(closing, position + 2)
                end = len(text) if end < 0 else end + len(closing.strip())
                shown = ""
            elif char in "'\"`":
                found = (_JS_TEMPLATE if char == "`" else _JS_QUOTED).match(text, position)
                if found is None:
                    self.unread = True
                    break
                end = found.end()
                shown = char + " " * (end - position - 2) + char
                self.strings[position] = end, self._value(found[0])
            elif char == "/" and (found := _JS_REGEX.match(text, position)):
                # Between two slashes: a regular expression, or code between two divisions.
                if re.search(r"['\"`]", found[0]):
                    self.unread = True
                elif "\\" in found[0]:
                    end, shown = found.end(), "0"
            elif char == "\\":
                self.unread = True  # an escaped name
            code.append(shown.ljust(end - position))
            position = end
        self.code = "".join(code)

    def _value(self, literal: str) -> str | None:
        """A literal's value; None for a computed template, whose expressions are not read."""
        body = literal[1:-1]
        computed = re.search(r"(?<!\\)(?:\\\\)*\$\{", body) if literal[0] == "`" else None
        if computed is None:
            return _js_value(body)
        expressions = body[computed.start() :]
        # Another template inside an expression would have ended this one early.
        cut_short = expressions.rfind("${") > expressions.rfind("}") or (
            expressions.count("{") > expressions.count("}")
        )
        if cut_short or _JS_TOOLS.search(expressions):
            self.unread = True
        return None

    def _space(self, position: int) -> int:
        while position < len(self.code) and self.code[position].isspace():
            position += 1
        return position

    def fields(self, position: int) -> dict[str, tuple[int, int]] | None:
        """Where each value lies in the plain object that is a call's one argument, whose
        parenthesis opened before ``position``; None for an argument of any other form."""
        code, found = self.code, {}
        position = self._space(position)
        if not code.startswith("{", position):
            return None
        position = self._space(position + 1)
        while not code.startswith("}", position):
            start, named = position, _JS_NAME.match(code, position)
            if named:
                end, name = named.end(), named[0]
            else:
                end, name = self.strings.get(position, (position, None))
            position = self._space(end)
            if code.startswith(":", position):
                start = self._space(position + 1)
                end = self._value_end(start)
            elif not named or not code.startswith((",", "}"), position):
                return None
            if name is None or name in found or end is None:
                return None
            found[name] = start, start + len(code[start:end].rstrip())
            position = self._space(end)
            if code.startswith(",", position):
                position = self._space(position + 1)
        position = self._space(position + 1)
        if code.startswith(",", position):
            position = self._space(position + 1)
        return found if code.startswith(")", position) else None

    def _value_end(self, start: int) -> int | None:
        depth = 0
        for bracket in _JS_BRACKET.finditer(self.code, start):
            if bracket[0] in "([{":
                depth += 1
            elif depth == 0:
                return bracket.start() if bracket[0] in ",}" else None
            elif bracket[0] != ",":
                depth -= 1
        return None

    def string(self, start: int, end: int, arguments: set[int]) -> str | None:
        """The string between ``start`` and ``end``: a literal, or a constant bound once to
        one. ``arguments`` are the places where shell calls take their values."""
        code = self.code
        if code.startswith("String.raw`", start):
            opening = start + len("String.raw")
            stop, value = self.strings.get(opening, (0, None))
            raw = value is not None or "${" not in self.text[opening:stop]
            return self.text[opening + 1 : stop - 1] if stop == end and raw else None
        if start in self.strings:
            stop, value = self.strings[start]
            return value if stop == end else None
        if not _JS_NAME.fullmatch(code, start, end):
            return None
        if code[start:end] not in self.constants:
            self.constants[code[start:end]] = self._constant(code[start:end], arguments)
        return self.constants[code[start:end]]

    def _constant(self, name: str, arguments: set[int]) -> str | None:
        code, name = self.code, re.escape(name)
        bindings = list(re.finditer(rf"(?<![\w$])const\s+({name})\s*=\s*", code))
        # Its other uses, but for keys and properties of that name: any might bind it again.
        uses = re.finditer(rf"(?<![\w$])(?<!(?<!\.\.)\.){name}(?![\w$]|\s*:)", code)
        uses = {use.start() for use in uses} - arguments
        if len(bindings) != 1 or uses != {bindings[0].start(1)}:
            return None
        stop, value = self.strings.get(bindings[0].end(), (0, None))
        return value if _JS_LITERAL_END.match(code, stop) else None


def script_kinds(text: str) -> tuple[list[str], bool]:
    """The kinds of the shell commands a code-mode script runs, and whether it makes any
    shell call, read or not.

    A command counts only from an argument tied to its call. Any other form, such as a
    computed command or an alias of the tool, leaves that call unparsed."""
    if len(text) > MAX_COMMAND_CHARACTERS:
        return [UNPARSED], True
    script = _Script(text)
    kinds, calls, unread = [], [], script.unread
    for mention in _JS_TOOLS.finditer(script.code):
        call = _JS_TOOL_CALL.match(script.code, mention.start())
        if call and call[1] not in CODEX_SHELL_TOOLS and call[1] != CODEX_STDIN_TOOL:
            continue
        if call is None or call[2] is None or len(calls) >= MAX_SCRIPT_CALLS:
            unread = True
        else:
            calls.append((call[1], script.fields(call.end())))
    arguments = {start for _, fields in calls for start, _ in (fields or {}).values()}
    for tool, fields in calls:
        if fields is None:
            unread = True
            continue
        values = {
            name: script.string(*fields[name], arguments)
            for name in ("cmd", "command", "shell", "chars")
            if name in fields
        }
        if None in values.values():
            unread = True
        elif tool == CODEX_STDIN_TOOL:
            unread |= _typed(values.get("chars"))
        else:
            kinds += _shell_call_kinds(values)
    return kinds + [UNPARSED] * unread, bool(calls) or unread


def _typed(text: Any) -> bool:
    """Whether input sent to a running session types anything, not just a control key."""
    return isinstance(text, str) and any(c.isprintable() and not c.isspace() for c in text)


def _argument_kinds(value: Any) -> list[str]:
    try:
        if isinstance(value, str):
            return shell_kinds(value)
        if isinstance(value, list) and value and all(isinstance(word, str) for word in value):
            return _program_kinds(value, None, 0)
    except RecursionError:
        pass  # programs nested in programs without end; harvesting must go on
    return [UNPARSED]


def _shell_call_kinds(arguments: dict[str, Any]) -> list[str]:
    """The kinds of a Codex shell call, whose ``shell`` may name another program to run it."""
    shell = arguments.get("shell")
    if shell is not None and (
        not isinstance(shell, str) or shell.rsplit("/", 1)[-1] not in _SHELLS
    ):
        return [UNPARSED]
    return _argument_kinds(arguments.get("cmd", arguments.get("command")))


CLAUDE_SHELL_TOOLS = {"Bash", "Monitor"}
CODEX_SHELL_TOOLS = {"exec_command", "shell", "shell_command", "local_shell_call"}
CODEX_SCRIPT_TOOL = "exec"
CODEX_STDIN_TOOL = "write_stdin"
CODEX_TOOLS = CODEX_SHELL_TOOLS | {CODEX_SCRIPT_TOOL, CODEX_STDIN_TOOL}


def claude_tool_fields(name: Any, arguments: Any) -> dict[str, Any]:
    """What one Claude Code tool call's event says of the code it ran: nothing for a tool
    that runs no commands. A call without a usable name could be any tool, so it is unread."""
    if not isinstance(name, str):
        return {"executed_code": [UNPARSED]}
    if name not in CLAUDE_SHELL_TOOLS:
        return {}
    command = arguments.get("command") if isinstance(arguments, dict) else None
    return {"executed_code": _argument_kinds(command)}


def codex_tool_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """What one Codex tool call's event says of the code it ran, as for Claude Code; a script
    also says whether it makes any shell call (``nested_shell``)."""
    kind, name = payload.get("type"), payload.get("name")
    if kind == "local_shell_call":
        action = payload.get("action")
        command = action.get("command") if isinstance(action, dict) else None
        return {"executed_code": _argument_kinds(command)}
    if kind not in ("function_call", "custom_tool_call"):
        return {}
    if not isinstance(name, str):
        return {"executed_code": [UNPARSED]}
    if kind == "custom_tool_call" and name == CODEX_SCRIPT_TOOL:
        script = payload.get("input")
        kinds, calls = script_kinds(script) if isinstance(script, str) else ([UNPARSED], True)
        return {"executed_code": kinds, "nested_shell": calls}
    if name not in CODEX_SHELL_TOOLS and name != CODEX_STDIN_TOOL:
        return {}
    try:
        arguments = json.loads(payload.get("arguments"))
    except (TypeError, ValueError, RecursionError):
        arguments = None
    if not isinstance(arguments, dict):
        return {"executed_code": [UNPARSED]}
    if name == CODEX_STDIN_TOOL:
        return {"executed_code": [UNPARSED] if _typed(arguments.get("chars")) else []}
    return {"executed_code": _shell_call_kinds(arguments)}


def executed_code_value(rows: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """The measurement's value from normalized tool calls, and why it may be a lower bound.

    ``rows`` are the tool calls that ran, or might have run, commands. One without ``executed_code`` was normalized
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

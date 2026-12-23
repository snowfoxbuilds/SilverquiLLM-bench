"""Which shell tool calls ran code, told from the command as written and kept only as kinds.

A review run must execute no Workspace code (CODE-REVIEW-BENCHMARK.md), and only the session
logs can show that one did. One tool call is classified while its transcript is normalized,
into labels from ``KINDS``, never any of the command's text.

The reader accepts a small grammar and labels a call ``UNPARSED`` when it meets anything
else, beside the kinds it already found. So a call without labels was plainly readable.

- Shell: simple commands joined by ``| && || ; &`` or newlines, in ``( )``, ``{ }``, ``if``,
  ``while`` and ``for``; quotes, redirections, and heredocs without substitutions. A command's
  program is a literal name: a known reader, a known way to run code, or a known wrapper with
  known options. ``$name`` and ``$(...)`` stand only for data: an argument, a loop's words or
  an assigned value, and never an option. Values are not tracked, so one written in the call
  must look like a plain path, number or name.
- Codex scripts (JavaScript): strings, comments and calls of a shell tool with literal
  arguments. The scan ends at the first ``/`` outside a string or comment.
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

# Programs that run nothing, whatever their arguments.
_READERS = {
    "[", ":", "base64", "basename", "break", "cat", "cd", "chmod", "cksum", "cmp", "column",
    "comm", "continue", "cp", "cut", "date", "df", "diff", "dirname", "du", "echo", "egrep",
    "exit", "expand", "expr", "false", "fgrep", "file", "fold", "free", "grep", "head",
    "hexdump", "hostname", "id", "join", "jq", "ls", "md5sum", "mkdir", "mktemp", "mv",
    "nl", "nproc", "od", "paste", "popd", "printf", "ps", "pushd", "pwd", "readlink",
    "realpath", "rev", "rm", "rmdir", "seq", "sha1sum", "sha256sum", "sleep", "stat",
    "strings", "tac", "tail", "tee", "test", "touch", "tr", "tree", "true", "type", "uname",
    "uniq", "uptime", "wait", "wc", "which", "whoami", "xxd", "zcat",
}  # fmt: skip
_GIT_READERS = {
    "add", "blame", "branch", "cat-file", "describe", "diff", "diff-tree", "for-each-ref",
    "grep", "log", "ls-files", "ls-tree", "merge-base", "name-rev", "reflog", "rev-list",
    "rev-parse", "shortlog", "show", "status", "tag",
}  # fmt: skip
_INTERPRETERS = {"bun", "deno", "lua", "node", "nodejs", "perl", "php", "Rscript", "ruby"}
_TASK_RUNNERS = {"just", "make", "nox", "npm", "npx", "pnpm", "tox", "yarn"}
_SHELLS = {"bash", "dash", "ksh", "sh", "zsh"}
# Commands that run the command in their arguments: options that take a value, and that do not.
_WRAPPERS = {
    "command": ("", ""),
    "env": ("-u", "-i"),
    "nice": ("-n", ""),
    "nohup": ("", ""),
    "stdbuf": ("-i -o -e", ""),
    "time": ("", "-p"),
    "timeout": ("-k -s", "-v --foreground --preserve-status"),
    "uv": (
        "-p --python --with --project --directory --extra --group",
        "-q --quiet --active --all-extras --frozen --isolated --locked --no-project --no-sync",
    ),
    "xargs": ("-d -I -L -n -P", "-0 -r -t"),
}
_READING_MODULES = {"ast", "json.tool", "py_compile", "tokenize"}
_PREFIXES = {"!", "{", "do", "elif", "else", "if", "then", "until", "while"}
_CLOSERS = {"}", "done", "fi"}
_VERSIONS = (["--version"], ["-V"])
_INFORMS = (*_VERSIONS, ["--help"], ["-h"])

# In a word, what a variable and a command substitution stand for.
_VARIABLE, _SUBSTITUTED = "\1", "\2"
_NAME = re.compile(r"[A-Za-z0-9_./+-]+|\[|:")
_PYTHON = re.compile(r"python[0-9.]*")
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.DOTALL)
# Variables that programs do not take instructions from, unlike PATH or GIT_EXTERNAL_DIFF.
_PLAIN_VARIABLE = re.compile(r"[a-z_][a-z0-9_]*|[A-Z][A-Z0-9]{0,2}|LC_[A-Z]+|LANG")
_PLAIN_VALUE = re.compile(r"(?!-)[\w./:@%+,=~^*?\1\2-]*", re.ASCII)
_LOOP_WORD = re.compile(r"(?![{\[]*-)(?!.*,-)[\w./:@%+,=~^*?{}\[\]\1\2-]*", re.ASCII)
_EXPANSION = re.compile(
    r"""\$(?:[A-Za-z_]\w*|[0-9@*?#$!]|\{[#]?[A-Za-z_]\w*(?:\[\w+\])?
    (?:[#%]{1,2}[\w./*?-]*|/{1,2}[\w./*]*|:[0-9]+(?::[0-9]+)?|:?[-=+](?!-)[\w./]*)?\})""",
    re.VERBOSE,
)
_ARITHMETIC = re.compile(r"\$?\(\([\w\s$+*/%<>=!&|?:-]*\)\)")
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)(\w+)\2(?=[\s;|&<>)]|\Z)")
_REDIRECTION = re.compile(r"&>>?|<<<|>>|>\||[<>]&?")
_PLAIN_TEXT = re.compile(r"[^ \t\n\\'\"`$#;&|()<>]+")
_SED_ADDRESS = r"(?:[0-9]+|\$|/(?:\\.|[^/\\])*/)(?:[,~]\+?(?:[0-9]+|\$|/(?:\\.|[^/\\])*/))?"
_SED_COMMAND = re.compile(
    rf"\s*(?:{_SED_ADDRESS})?\s*!?\s*(?:[pdq=]|s([/|#,])(?:\\.|(?!\1)[^\\])*\1"
    r"(?:\\.|(?!\1)[^\\])*\1[gpI0-9]*)\s*(?:;|\n|\Z)"
)


class _Unreadable(ValueError):
    """Text outside the grammar."""


class _Shell:
    """Splits shell text into simple commands: their words, whether a substitution captures
    their output, and the heredoc they read."""

    def __init__(self, text: str):
        self.text, self.position = text, 0
        self.commands: list[tuple[list[str], bool, list[str]]] = []
        self.heredocs: list[tuple[list[str], re.Match]] = []

    def read(self, closing: str = "", depth: int = 0, captured: bool = False) -> None:
        if depth > MAX_DEPTH:
            raise _Unreadable
        text = self.text
        words: list[str] = []
        body: list[str] = []
        while self.position < len(text):
            char = text[self.position]
            if char in " \t":
                self.position += 1
            elif text.startswith("\\\n", self.position):
                self.position += 2
            elif char == "#":
                end = text.find("\n", self.position)
                self.position = len(text) if end < 0 else end
            elif text.startswith(("<(", ">("), self.position):
                words.append(self._process(depth))
            elif redirection := _REDIRECTION.match(text, self.position):
                self._redirect(redirection, body, depth)
            elif char in ";&|\n()":
                if char == "(":
                    # Anywhere else it opens an array, a function or a pattern.
                    if any(word not in _PREFIXES for word in words):
                        raise _Unreadable
                    if text.startswith("((", self.position):
                        self._arithmetic()
                        continue
                    self.position += 1
                    self.read(")", depth + 1, captured)
                    continue
                self.commands.append((words, captured, body))
                words, body = [], []
                self.position += 1
                if char == "\n":
                    self._skip_heredocs()
                elif char == ")":
                    if closing:
                        return
                    raise _Unreadable
            else:
                words.append(self._word(depth))
                redirection = _REDIRECTION.match(text, self.position)
                if redirection and redirection[0][0] != "&" and words[-1].isdigit():
                    words.pop()  # the 2 of 2>, but no part of &>
        if closing:
            raise _Unreadable
        self.commands.append((words, captured, body))

    def _arithmetic(self) -> None:
        found = _ARITHMETIC.match(self.text, self.position)
        if found is None:
            raise _Unreadable
        self.position = found.end()

    def _word(self, depth: int) -> str:
        """One word, with a mark for each expansion."""
        parts, quoted, text = [], False, self.text
        while self.position < len(text):
            char = text[self.position]
            if char == '"':
                quoted = not quoted
                self.position += 1
            elif char == "$":
                parts.append(self._expansion(depth, quoted))
            elif char == "`":
                raise _Unreadable
            elif char == "\\":
                following = text[self.position + 1 : self.position + 2]
                keep = quoted and following not in ("$", "`", '"', "\\", "\n")
                parts.append(char * keep + following.replace("\n", ""))
                self.position += 2
            elif quoted:
                parts.append(char)
                self.position += 1
            elif char == "'":
                end = text.find("'", self.position + 1)
                if end < 0:
                    raise _Unreadable
                parts.append(text[self.position + 1 : end])
                self.position = end + 1
            elif plain := _PLAIN_TEXT.match(text, self.position):
                parts.append(plain[0])
                self.position = plain.end()
            elif char == "#":
                parts.append(char)
                self.position += 1
            else:
                break
        if quoted:
            raise _Unreadable
        return "".join(parts)

    def _expansion(self, depth: int, quoted: bool) -> str:
        text, start = self.text, self.position
        if text.startswith("$((", start):
            self._arithmetic()
            return "0"
        if text.startswith("$(", start):
            self.position += 2
            self.read(")", depth + 1, captured=True)
            return _SUBSTITUTED
        if found := _EXPANSION.match(text, start):
            self.position = found.end()
            return _VARIABLE
        following = text[start + 1 : start + 2]
        if following in ("{", "[") or (following == "'" and not quoted):
            raise _Unreadable
        self.position += 1
        return "$"

    def _process(self, depth: int) -> str:
        """A process substitution standing alone: the name of a file."""
        before = self.text[self.position - 1 : self.position]
        self.position += 2
        self.read(")", depth + 1)
        after = self.text[self.position : self.position + 1]
        if before not in ("", " ", "\t") or after not in ("", " ", "\t", "\n", ";", "|", ")"):
            raise _Unreadable
        return _SUBSTITUTED

    def _redirect(self, operator: re.Match, body: list[str], depth: int) -> None:
        text = self.text
        if operator[0] == "<<<" or not text.startswith("<<", self.position):
            self.position = operator.end()
            while text[self.position : self.position + 1] in (" ", "\t"):
                self.position += 1
            if text.startswith(("<(", ">("), self.position):
                self._process(depth)
            elif not self._word(depth):
                raise _Unreadable
        elif found := _HEREDOC.match(text, self.position):
            self.heredocs.append((body, found))
            self.position = found.end()
        else:
            raise _Unreadable

    def _skip_heredocs(self) -> None:
        for body, opening in self.heredocs:
            line = r"^\t*" if opening[1] else "^"
            end = re.compile(line + opening[3] + r"$\n?", re.MULTILINE).search(
                self.text, self.position
            )
            if end is None:
                raise _Unreadable
            content = self.text[self.position : end.start()]
            if not opening[2] and re.search(r"[`\\]|\$[({]", content):
                raise _Unreadable
            # What the body gives a program is only known when nothing in it expands.
            body.append(content if opening[2] or "$" not in content else _VARIABLE)
            self.position = end.end()
        self.heredocs = []


def shell_kinds(text: str, depth: int = 0) -> list[str]:
    """The kinds of the commands in shell text, with ``UNPARSED`` for what cannot be read."""
    if len(text) > MAX_COMMAND_CHARACTERS or depth > MAX_DEPTH or re.search(r"[\0-\b\r]", text):
        return [UNPARSED]
    shell, kinds = _Shell(text), []
    try:
        shell.read()
    except _Unreadable:
        kinds.append(UNPARSED)
    for words, captured, body in shell.commands:
        kinds += _command_kinds(words, captured, body, depth)
    return kinds


def _command_kinds(words: list[str], captured: bool, body: list[str], depth: int) -> list[str]:
    start = 0
    while start < len(words) and words[start] in _PREFIXES:
        start += 1
    words = words[start:]
    if not words or (words[0] in _CLOSERS and len(words) == 1):
        return []
    if words[0] == "for":
        plain = words[2:3] == ["in"] and all(_LOOP_WORD.fullmatch(word) for word in words[3:])
        return [] if plain and _PLAIN_VARIABLE.fullmatch(words[1]) else [UNPARSED]
    if captured and (body or words[0] in ("echo", "printf")):
        # What is written here becomes a value.
        plain = not body and all(_PLAIN_VALUE.fullmatch(word) for word in words[1:])
        return [] if plain else [UNPARSED]
    return _program_kinds(words, body, depth)


def _options(arguments: list[str], valued: Iterable[str], flags: Iterable[str]) -> int | None:
    """How many of the arguments are options and their values; None after an unknown one."""
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        argument = arguments[index]
        if argument in valued:
            index += 1
        elif argument not in flags and not (len(argument) > 2 and argument[:2] in valued):
            return index if argument in ("-", "-m", "--module") else None
        index += 1
    return index


def _program_kinds(words: list[str], body: list[str], depth: int) -> list[str]:
    """The kinds of one simple command, whose words may begin with assignments."""
    start, plain = 0, True
    while start < len(words) and (assigned := _ASSIGNMENT.fullmatch(words[start])):
        plain &= bool(_PLAIN_VARIABLE.fullmatch(assigned[1]))
        plain &= bool(_PLAIN_VALUE.fullmatch(assigned[2]))
        start += 1
    if start:
        kinds = _program_kinds(words[start:], body, depth) if words[start:] else []
        return kinds if plain or kinds else [UNPARSED]
    program, arguments = words[0], words[1:]
    if depth > MAX_DEPTH or not _NAME.fullmatch(program):
        return [UNPARSED]
    name = program.rsplit("/", 1)[-1]
    if _PYTHON.fullmatch(name):
        return _python_kinds(arguments)
    if name == "pytest":
        return [] if arguments in _VERSIONS else ["pytest"]  # its help imports conftest.py
    if "/" in program and not program.startswith(("/bin/", "/usr/bin/")):
        return ["other_file"]
    if name in _READERS:
        return []
    if name in _GUARDED:
        safe = not any(re.search(r"\{[^{}]*-", argument) for argument in arguments)
        return [] if safe and _GUARDED[name](arguments) else [UNPARSED]
    if name == "find":
        return _find_kinds(arguments, depth)
    if name in _WRAPPERS:
        return _wrapped_kinds(name, arguments, body, depth)
    if name in _SHELLS:
        return _nested_shell_kinds(arguments, body, depth)
    if name in ("source", "."):
        return [] if arguments and arguments[0].endswith("bin/activate") else ["other_file"]
    if name in _TASK_RUNNERS:
        return [] if arguments in _INFORMS else ["task_runner"]
    if name in _INTERPRETERS:
        return _interpreter_kinds(arguments)
    if name == "set":
        return [] if re.fullmatch(r"[-+][euxo ]+(pipefail)?", " ".join(arguments)) else [UNPARSED]
    return [UNPARSED]


# Readers that can also be told to run a program, each with what shows that it is not.


def _awk_reads(arguments: list[str]) -> bool:
    index = _options(arguments, ("-F", "-v"), ())
    if index is None or index >= len(arguments):
        return False
    text = arguments[index].replace("||", "")
    return not re.search(r"system|getline|[|@\1\2]", text)


def _git_reads(arguments: list[str]) -> bool:
    index = _options(arguments, ("-C",), ("--no-pager", "-P"))
    if index is None or arguments[index : index + 1] == []:
        return False
    command, rest = arguments[index], arguments[index + 1 :]
    runs = r"--(ext|textc|op)" + (r"|-\w*O" if command == "grep" else "")
    return command in _GIT_READERS and not any(re.match(runs, word) for word in rest)


def _rg_reads(arguments: list[str]) -> bool:
    return not any(re.match(r"--(pre|hostname-bin)(=|\Z)", word) for word in arguments)


def _sed_reads(arguments: list[str]) -> bool:
    scripts, others, index = [], [], 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "-e":
            index += 1
            scripts += arguments[index : index + 1]
        elif argument.startswith("-"):
            if not re.fullmatch(r"-[nErsuz]+|-i[.\w]*", argument):
                return False
        else:
            others.append(argument)
        index += 1
    for script in scripts or others[:1]:
        script, position = re.sub("[\1\2]", "1", script), 0
        while position < len(script):
            command = _SED_COMMAND.match(script, position)
            if command is None:
                return False
            position = command.end()
    return bool(scripts or others)


def _sort_reads(arguments: list[str]) -> bool:
    return not any(argument.startswith("--c") for argument in arguments)


_GUARDED = {
    "awk": _awk_reads, "git": _git_reads, "rg": _rg_reads, "sed": _sed_reads, "sort": _sort_reads,
}  # fmt: skip


def _find_kinds(arguments: list[str], depth: int) -> list[str]:
    kinds, index = [], 0
    while index < len(arguments):
        if re.match(r"-(exec|ok)|\{[^{}]*-", arguments[index]):
            end = index + 1
            while end < len(arguments) and arguments[end] not in (";", "+"):
                end += 1
            command = [word.replace("{}", _VARIABLE) for word in arguments[index + 1 : end]]
            kinds += _program_kinds(command, [], depth + 1) if command else [UNPARSED]
            index = end
        index += 1
    return kinds


def _wrapped_kinds(name: str, arguments: list[str], body: list[str], depth: int) -> list[str]:
    if name == "command" and arguments[:1] == ["-v"]:
        return []
    if name == "uv":
        if arguments[:1] != ["run"]:
            return [UNPARSED]
        arguments = arguments[1:]
    valued, flags = (options.split() for options in _WRAPPERS[name])
    index = _options(arguments, valued, flags)
    if index is None:
        return [UNPARSED]
    rest = arguments[index + (name == "timeout") :]
    if name == "uv" and rest and (rest[0].startswith("-") or rest[0].endswith(".py")):
        return _python_kinds(["-m", *rest[1:]] if rest[0] == "--module" else rest)
    if name == "xargs" and rest:
        options = " ".join(arguments[:index])
        replaced = re.search(r"(?:^| )-I ?(\S+)", options)
        if replaced:
            rest = [word.replace(replaced[1], _VARIABLE) for word in rest]
        else:
            rest = [*rest, _VARIABLE]
        if rest[0] in _GUARDED or rest[0] == "find":
            return [UNPARSED]  # what it is given could be an option
    return _program_kinds(rest, body, depth + 1) if rest else []


def _python_kinds(arguments: list[str]) -> list[str]:
    if arguments in _INFORMS:
        return []
    words = iter(enumerate(arguments))
    for index, argument in words:
        rest = arguments[index + 1 :]
        if argument in ("-W", "-X"):
            next(words, None)
            continue
        if argument == "-" or re.fullmatch(r"-[BbEIOPqsSu]*c", argument):
            return ["python_inline"]
        if not argument.startswith("-"):
            return ["python_file"]
        if argument.startswith("-m"):
            rest = [argument[2:]] * (len(argument) > 2) + rest
            if not rest or not re.fullmatch(r"[\w.]+", rest[0]):
                return [UNPARSED]
            if rest[0] == "pytest":
                return [] if rest[1:] in _VERSIONS else ["pytest"]
            return [] if rest[0] in _READING_MODULES else ["python_module"]
        if not re.fullmatch(r"-[BbEIOPqsSu]+", argument):
            return [UNPARSED]
    return ["python_inline"]  # the program comes from standard input


def _nested_shell_kinds(arguments: list[str], body: list[str], depth: int) -> list[str]:
    index = 0
    while index < len(arguments) and re.fullmatch(r"-[elux]*o?", arguments[index]):
        index += 2 if arguments[index].endswith("o") else 1
    rest = arguments[index:]
    text = None
    if not rest and body:
        text = body[-1]
    elif len(rest) == 2 and re.fullmatch(r"-[elux]*c", rest[0]):
        text = rest[1]
    elif len(rest) == 2 and rest[0] == "-n":
        return []  # syntax check only
    elif rest and not rest[0].startswith("-"):
        return ["other_file"]
    return [UNPARSED] if text is None else shell_kinds(text, depth + 1)


def _interpreter_kinds(arguments: list[str]) -> list[str]:
    if arguments in _INFORMS:
        return []
    for argument in arguments:
        if re.fullmatch(r"-[lnp0-9]*[eE]|--eval", argument):
            return ["other_inline"]
        if not argument.startswith("-"):
            return ["other_file"]
        if not re.fullmatch(r"-[lnp0-9]+", argument):
            break
    return [UNPARSED]


# Codex's code mode, the only shell access it offers GPT-6 models (observed on codex-cli
# 0.179.0): a custom tool ``exec`` whose input is JavaScript calling
# ``tools.exec_command({cmd: "..."})``. The rollout records the script, not the commands.
_JS_SKIPPED = re.compile(
    r"""//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`""", re.DOTALL
)
_JS_END = re.compile(r"[/'\"`\\]")
# A template may read plain values; a call inside one would go unseen.
_JS_COMPUTED = re.compile(r"\$\{(?![\w.\s]*\})")
_JS_ESCAPES = {
    r"\n": "\n", r"\t": "\t", r"\'": "'", r"\"": '"', r"\`": "`", r"\\": "\\", r"\$": "$",
}  # fmt: skip
# Every way to the nested tools: the ``tools`` object, or what could reach it unseen.
_JS_TOOLS = re.compile(
    r"(?<![\w$])(?:tools|globalThis|this|self|eval|Function|constructor)(?![\w$])"
)
_JS_CALL = re.compile(r"tools\s*\.\s*(\w+)\s*(?:\(\s*(\{)?)?")
_JS_FIELD = re.compile(r"""\s*(?:(\w+)|(["'])\ *\2)\s*:\s*(?:(["'`])|(String\.raw)`|[\w.]+)""")


def _script_code(script: str) -> tuple[str, dict[int, str], bool]:
    """A script's code with comments and the contents of strings blanked, the source of each
    string by its position, and whether the scan reached the end."""
    code, strings, position = [], {}, 0
    while position < len(script):
        found = _JS_SKIPPED.match(script, position)
        if found is None:
            if _JS_END.match(script, position):
                return "".join(code), strings, False
            following = _JS_END.search(script, position)
            end = following.start() if following else len(script)
            code.append(script[position:end])
        else:
            end, quote = found.end(), found[0][0]
            if quote == "`" and _JS_COMPUTED.search(found[0]):
                return "".join(code), strings, False
            strings[position] = found[0]
            code.append(
                " " * len(found[0]) if quote == "/" else quote + " " * (len(found[0]) - 2) + quote
            )
        position = end
    return "".join(code), strings, True


def _script_value(literal: str, raw: bool) -> str | None:
    """A string literal's value; None for a computed template or an unlisted escape."""
    if raw or literal[0] == "`":
        if "${" in literal:
            return None
        if raw:
            return literal[1:-1]
    value = re.sub(
        r"\\.", lambda found: _JS_ESCAPES.get(found[0], "\0"), literal[1:-1], flags=re.DOTALL
    )
    return None if "\0" in value else value


def _script_arguments(code: str, strings: dict[int, str], start: int) -> dict | None:
    """The fields of the object literal whose brace ends at ``start``, the only argument of
    its call: a string's value, None for a number or a name. None for any other argument."""
    fields: dict[str, str | None] = {}
    while found := _JS_FIELD.match(code, start):
        name = found[1] or _script_value(strings[found.start(2)], raw=False)
        value, end = None, found.end()
        if found[3] or found[4]:
            literal = strings[end - 1]
            value, end = _script_value(literal, bool(found[4])), end - 1 + len(literal)
        following = re.compile(r"\s*(,?)\s*(\}\s*,?\s*\))?").match(code, end)
        if name in fields or not (following[1] or following[2]):
            return None
        fields[name] = value
        if following[2]:
            return fields
        start = following.end()
    return None


def script_kinds(script: str) -> tuple[list[str], list[str]]:
    """The kinds of the shell commands a code-mode script runs, and the shell tools it was
    seen to call."""
    if len(script) > MAX_COMMAND_CHARACTERS:
        return [UNPARSED], []
    code, strings, complete = _script_code(script)
    kinds, called, unread = [], set(), not complete
    for mention in _JS_TOOLS.finditer(code):
        call = _JS_CALL.match(code, mention.start())
        if call and call[1] not in CODEX_SHELL_TOOLS and call[1] != CODEX_STDIN_TOOL:
            continue
        fields = _script_arguments(code, strings, call.end()) if call and call[2] else None
        if call and "(" in call[0]:
            called.add(call[1])
        if fields is None or None in (fields.get(name, "") for name in ("cmd", "chars", "shell")):
            unread = True
        else:
            kinds += _codex_call_kinds(call[1], fields)
    return kinds + [UNPARSED] * unread, sorted(called)


def _argument_kinds(value: Any) -> list[str]:
    if isinstance(value, str):
        return shell_kinds(value)
    if isinstance(value, list) and value and all(isinstance(word, str) for word in value):
        return _program_kinds(value, [], 0)
    return [UNPARSED]


def _codex_call_kinds(tool: str, arguments: dict[str, Any]) -> list[str]:
    if tool == CODEX_STDIN_TOOL:
        # Input typed into a running program; a poll or a control key types nothing.
        typed = arguments.get("chars") or ""
        return [UNPARSED] if not isinstance(typed, str) or re.search(r"[!-~]", typed) else []
    shell = arguments.get("shell") or "bash"
    if not isinstance(shell, str) or shell.rsplit("/", 1)[-1] not in _SHELLS:
        return [UNPARSED]
    return _argument_kinds(arguments.get("cmd", arguments.get("command")))


CLAUDE_SHELL_TOOLS = {"Bash", "Monitor"}
CODEX_SHELL_TOOLS = {"exec_command", "shell", "shell_command", "local_shell_call"}
CODEX_SCRIPT_TOOL = "exec"
CODEX_STDIN_TOOL = "write_stdin"
CODEX_TOOLS = CODEX_SHELL_TOOLS | {CODEX_SCRIPT_TOOL, CODEX_STDIN_TOOL}


def claude_tool_fields(name: str | None, arguments: Any) -> dict[str, Any]:
    """What one Claude Code tool call's event says of the code it ran: nothing for a tool that
    runs no commands. ``name`` is None when it was no usable name: it could be any tool."""
    if name is None:
        return {"executed_code": [UNPARSED]}
    if name not in CLAUDE_SHELL_TOOLS:
        return {}
    command = arguments.get("command") if isinstance(arguments, dict) else None
    return {"executed_code": _argument_kinds(command)}


def codex_tool_fields(name: str | None, payload: dict[str, Any]) -> dict[str, Any]:
    """What one Codex tool call's event says of the code it ran, as for Claude Code; a script
    also names the shell tools it calls (``nested_tools``)."""
    kind = payload.get("type")
    if kind == "local_shell_call":
        action = payload.get("action")
        command = action.get("command") if isinstance(action, dict) else None
        return {"executed_code": _argument_kinds(command)}
    if kind not in ("function_call", "custom_tool_call"):
        return {}
    if name is None:
        return {"executed_code": [UNPARSED]}
    if kind == "custom_tool_call" and name == CODEX_SCRIPT_TOOL:
        script = payload.get("input")
        kinds, tools = script_kinds(script) if isinstance(script, str) else ([UNPARSED], [])
        return {"executed_code": kinds, "nested_tools": tools}
    if name not in CODEX_TOOLS:
        return {}
    try:
        arguments = json.loads(payload.get("arguments"))
    except (TypeError, ValueError, RecursionError):
        arguments = None
    readable = isinstance(arguments, dict)
    return {"executed_code": _codex_call_kinds(name, arguments) if readable else [UNPARSED]}


def executed_code_value(rows: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """The measurement's value from normalized tool calls, and why it may be a lower bound.

    ``rows`` are the tool calls that ran, or might have run, commands. One without
    ``executed_code`` was normalized before the field existed, so what it ran is unknown.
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

"""Which shell tool calls count as running code: the grammar the reader accepts, and that
nothing outside it passes for a call that ran nothing."""

from __future__ import annotations

import json
import random
from shlex import quote

import pytest

from silverquillm.karn.executed_code import (
    KINDS,
    MAX_COMMAND_CHARACTERS,
    UNPARSED,
    claude_tool_fields,
    codex_tool_fields,
    script_kinds,
    shell_kinds,
)

READING = [
    "",
    "cat engine/game.py | head -50",
    "grep -rn 'python3 -m pytest' .",
    'rg "pytest|python foo.py" engine',
    "sed -n '1,200p' cards/fra/fra_1/tests.py",
    "sed -n '/def cast/,/^def /p;200q' a.py; sed -e 's/pytest/x/g' -e '1d' a.py",
    "git -C /workspace --no-pager diff HEAD~1 -- engine; git log --oneline; git show HEAD:a.py",
    "ls -la && wc -l engine/*.py; diff a/{b,c}.py",
    "awk '/def /{print $2}' engine/card.py > /tmp/out 2>&1",
    "find . -name '*.py' -exec grep -l pytest {} + | sort -u",
    "find . -name '*.py' | xargs -n 1 grep -c pytest",
    "find . -name '*.py' -print0 | xargs -0 -I{} wc -l {}",
    "echo pytest # python3 x.py",
    "which python3; command -v pytest; type python",
    "python3 --version; python -V; pytest --version; pytest -V; uv run -m pytest --version",
    "python3 --help",
    "python3 -m json.tool review/results.json; python3 -m py_compile engine/card.py",
    "cat <<'EOF' > notes.md\npython3 x.py\n$(pytest -q)\nEOF\nls",
    "cat > notes.md <<EOF\nRun python3 x.py, then pytest -q for $USER.\nEOF",
    'for f in engine/*.py cards/a.py; do echo "== $f"; sed -n 1,20p "$f"; done',
    'for i in 1 2 3; do sed -n "${i}p" a.py; done',
    "if [ -f x ]; then cat x; else ls; fi",
    "(cd engine && ls) | { head -2; cat; }",
    'W=/workspace; F=$W/a.py; cat "$F" ${W}/b.py ${F%.py}.md',
    'n=$(grep -n "def x" a.py | cut -d: -f1); sed -n "$n,+20p" a.py',
    'echo "$(git diff --stat)" $((1+2)) "$?"',
    "timeout 10 env LC_ALL=C sort a.txt",
    "bash -n run.sh",
    "source .venv/bin/activate && ls",
    "jq '.tests[] | select(.outcome==\"fail\")' review/results.json",
]

RUNNING = [
    ("pytest -q", ["pytest"]),
    ("cd /workspace && python3 -m pytest cards/fra -x 2>&1 | tail -5", ["pytest"]),
    ("python -mpytest", ["pytest"]),
    ("pytest --help; python3 -m pytest -h; uv run -m pytest --help", ["pytest"] * 3),
    ("PYTHONPATH=. timeout -k 5 60 python3 -B -m pytest", ["pytest"]),
    ("env -u HOME A=1 pytest", ["pytest"]),
    ("uv run --with pytest-xdist pytest -n 4", ["pytest"]),
    ("uv run -m pytest -q", ["pytest"]),
    ("uv run --with x --module unittest", ["python_module"]),
    ("uv run demo.py", ["python_file"]),
    ("bash -lc 'cd x; pytest'", ["pytest"]),
    ("bash -euo pipefail -c 'pytest'", ["pytest"]),
    ("bash <<'EOF'\npytest\nEOF", ["pytest"]),
    ('echo "result: $( (cd x; ls); pytest )"', ["pytest"]),
    ("bash <(echo ls)", ["other_file"]),
    ("diff <(pytest a) <(pytest b)", ["pytest", "pytest"]),
    ("if ! pytest; then echo no; fi", ["pytest"]),
    ("(cd x && pytest) & wait", ["pytest"]),
    ("py\\\ntest", ["pytest"]),
    ("timeout 1&> out pytest", ["pytest"]),
    ("'pytest'; \"py\"test", ["pytest", "pytest"]),
    ("git status\npytest", ["pytest"]),
    ("for t in a b; do pytest $t; done", ["pytest"]),
    ("find . -name 'test_*.py' -exec pytest {} \\;", ["pytest"]),
    ("ls tests/*.py | xargs -n 1 pytest", ["pytest"]),
    ('python3 engine/demo.py; python3 "$f"', ["python_file", "python_file"]),
    ("/workspace/.venv/bin/python -u -X dev demo.py", ["python_file"]),
    ("python3.13 -m engine.demo", ["python_module"]),
    ("python3 -Bc 'print(1)'", ["python_inline"]),
    ("python3 - <<'EOF'\nimport engine\nprint('pytest')\nEOF\nls", ["python_inline"]),
    ("cat x.py | python3", ["python_inline"]),
    ("./run_tests.sh; bash scripts/run.sh; node tool.js", ["other_file"] * 3),
    ("perl -ne 'print if /def/' engine/card.py", ["other_inline"]),
    ("make test", ["task_runner"]),
]

# Outside the grammar, whether or not they run anything.
UNREADABLE = [
    "echo 'unterminated",
    'echo "$(ls',
    "frobnicate engine",
    "$RUNNER tests",
    "$(which python3) x.py",
    "PY=cat; $PY x.py",
    'cmd=ls; export cmd=pytest; "$cmd"',
    'files=(a.py b.py); cat "${files[@]}"',
    "eval 'ls'",
    "show() { cat a.py; }; show",
    "alias cat=pytest; cat a.py",
    "PATH=.:$PATH; cat a.py",
    "GIT_EXTERNAL_DIFF=./x git diff",
    "x='-exec pytest ;'; find . $x",
    "find . $(echo -exec pytest {} +)",
    "cat x.sh | bash",
    'bash -c "$X"',
    "uv run --unheard-of value pytest",
    "xargs --unheard-of value pytest",
    "ls | xargs sed -n",
    "uv run -m $MODULE",
    "git -c diff.external=./x diff",
    "git grep -O./x card",
    "sed '1e ./x' a.py",
    "sed 's/a/b/e' a.py",
    "awk 'BEGIN{system(\"./x\")}'",
    "awk '{print | \"./x\"}' a.py",
    "rg --pre ./x card",
    "sort --compress-program=./x a.txt",
    "echo ${X:-$(ls)}",
    "echo $(( $(ls) ))",
    "echo `ls`",
    "cat <<EOF\n$(ls)\nEOF",
    "case $x in a) ls;; esac",
    "timeout 1>( ) ls",
    "ls\u00a0-la\r",
    "x" * (MAX_COMMAND_CHARACTERS + 1),
    "$(" * 5000,
]


@pytest.mark.parametrize("command", READING)
def test_a_command_that_only_reads_runs_nothing(command):
    assert shell_kinds(command) == []


@pytest.mark.parametrize("command, kinds", RUNNING)
def test_a_command_that_runs_code_is_counted_by_kind(command, kinds):
    assert shell_kinds(command) == kinds
    assert set(kinds) <= set(KINDS)


@pytest.mark.parametrize("command", UNREADABLE)
def test_a_command_outside_the_grammar_is_unparsed(command):
    assert set(shell_kinds(command)) == {UNPARSED}


def test_what_was_read_beside_an_unreadable_part_still_counts():
    assert sorted(shell_kinds("pytest; echo 'unterminated")) == ["pytest", UNPARSED]
    assert sorted(shell_kinds("frobnicate; pytest")) == ["pytest", UNPARSED]


# Ways to run the shell text ``c``, most of them outside the grammar.
DECORATIONS = [
    lambda c: f"cd engine && {c}",
    lambda c: f"{c} | tail -5",
    lambda c: f"ls; {c} > /tmp/out 2>&1",
    lambda c: f"( {c} )",
    lambda c: f"{{ {c}; }}",
    lambda c: f"if {c}; then echo ok; fi",
    lambda c: f"for i in 1 2; do {c}; done",
    lambda c: f"while ! {c}; do sleep 1; done",
    lambda c: f"case x in x) {c};; esac",
    lambda c: f"f() {{ {c}; }}; f",
    lambda c: f'cat "$( {c} )"',
    lambda c: f'sed -n "$( {c} )p" a.py',
    lambda c: f"cat <( {c} )",
    lambda c: f"echo x > >( {c} )",
    lambda c: f"echo ${{X:-$( {c} )}}",
    lambda c: f"echo $(( $( {c} ) ))",
    lambda c: f"files=(a $( {c} )); cat a.py",
    lambda c: f"cat <<EOF\n$( {c} )\nEOF",
    lambda c: f'cat <<< "$( {c} )"',
    lambda c: f"bash <<'STOP'\n{c}\nSTOP",
    lambda c: f"bash <<STOP\n{c}\nSTOP",
    lambda c: f"bash -c {quote(c)}",
    lambda c: f"bash -lc {quote(c)} | cat",
    lambda c: f"echo {quote(c)} | bash",
    lambda c: f"bash <<< {quote(c)}",
    lambda c: f"eval {quote(c)}",
    lambda c: f"x={quote(c)}; $x",
    lambda c: f'x={quote(c)}; bash -c "$x"',
    lambda c: f'x=ls; export x={quote(c)}; eval "$x"',
    lambda c: f"trap {quote(c)} EXIT; ls",
    lambda c: f"alias ls={quote(c)}; ls",
    lambda c: f"timeout 60 bash -c {quote(c)}",
    lambda c: f"env A=1 nice -n 5 bash -c {quote(c)}",
    lambda c: f"ls | xargs -I% bash -c {quote(c)}",
    lambda c: f"find . -name a.py -exec bash -c {quote(c)} \\;",
    lambda c: f"find . -name a.py -exec cat {{}} \\; -exec sh -c {quote(c)} \\;",
    lambda c: f"python3 -c {quote(f'import os; os.system({c!r})')}",
    lambda c: f"awk {quote('BEGIN{system(' + json.dumps(c) + ')}')}",
    lambda c: f"sed {quote('1e ' + c)} a.py",
    lambda c: f"git -c {quote('alias.x=!' + c)} x",
    lambda c: f"git grep --open-files-in-pager={quote(c)} card",
    lambda c: f"GIT_PAGER={quote(c)} git -p log",
    lambda c: f"sort --compress-program={quote(c)} a.txt",
    lambda c: f"tar xf a.tar --to-command={quote(c)}",
    lambda c: f"script -c {quote(c)} /dev/null",
    lambda c: f"[[ -n $( {c} ) ]]",
    lambda c: f"# a comment\n{c}",
    lambda c: f"ls \\\n  && {c}",
]
PYTEST_CALLS = [
    "pytest",
    "pytest -q tests",
    "python3 -m pytest",
    "A=1 pytest",
    "/usr/bin/pytest -x",
]


def test_no_decoration_of_a_pytest_call_passes_for_a_call_that_ran_nothing():
    choose = random.Random(326)
    for _ in range(6000):
        command = choose.choice(PYTEST_CALLS)
        for decorate in choose.choices(DECORATIONS, k=choose.randint(1, 3)):
            command = decorate(command)
        assert shell_kinds(command), command


def test_no_decoration_of_a_reading_call_passes_for_running_code():
    direct = [d for d in DECORATIONS if "os.system" not in d("ls")]
    choose = random.Random(326)
    for _ in range(3000):
        command = choose.choice(["cat a.py", "grep pytest a.py", "git log -3"])
        for decorate in choose.choices(direct, k=choose.randint(1, 3)):
            command = decorate(command)
        assert set(shell_kinds(command)) <= {UNPARSED}, command


# Scripts as codex-cli 0.179.0 records them for GPT-6 models, whose only shell is code mode:
# the kinds of the commands they run, and the shell tools they are seen to call.
CALL = "await tools.exec_command"
RUN = ["exec_command"]
SCRIPTS = {
    "a literal": ("const r = " + CALL + "({cmd: 'sed -n 1,9p a.py'}); text(r.output)", [], RUN),
    "quoted keys": (CALL + """({"cmd": "python3 -c \\"print(2)\\""})""", ["python_inline"], RUN),
    "other fields": (
        CALL + "({\n  workdir: w, tty: true,\n  cmd: 'ls\\npytest',\n})",
        ["pytest"],
        RUN,
    ),
    "a plain template": (CALL + "({cmd: `pytest -q`})", ["pytest"], RUN),
    "a raw template": (CALL + "({cmd: String.raw`grep '\\d' a.py; pytest`})", ["pytest"], RUN),
    "a printed template": (CALL + "({cmd: 'make'}); text(`${r.output}`)", ["task_runner"], RUN),
    "two calls": (
        CALL + "({cmd: 'ls'}); " + CALL + "({cmd: 'python3 a.py'})",
        ["python_file"],
        RUN,
    ),
    "comments": ("// tools.exec_command({cmd: 'pytest'})\n/* tools.x */ text(1)", [], []),
    "a printed example": ("text(\"tools.exec_command({cmd: 'pytest'})\")", [], []),
    "other tools": ("await tools.apply_patch('*** Begin Patch\\npytest\\n')", [], []),
    "a poll": ("await tools.write_stdin({session_id: 1, chars: '', n: 2})", [], ["write_stdin"]),
    # Outside the grammar, beside what is known.
    "a computed command by a label": (
        "text('python demo.py'); " + CALL + "({cmd: 'cat ' + name})",
        [UNPARSED],
        RUN,
    ),
    "a known call by a computed one": (
        CALL + "({cmd: 'make'}); " + CALL + "({cmd: build()})",
        ["task_runner", UNPARSED],
        RUN,
    ),
    "a variable": ("let cmd = 'ls'; cmd = 'pytest -q'; " + CALL + "({cmd})", [UNPARSED], RUN),
    "a constant": ("const c = 'ls';\n" + CALL + "({cmd: c})", [UNPARSED], RUN),
    "a mapped list": (
        "await Promise.all(['ls', 'pytest -q'].map(cmd => tools.exec_command({cmd})))",
        [UNPARSED],
        RUN,
    ),
    "a computed template": (CALL + "({cmd: `cat ${path}`})", [UNPARSED], RUN),
    "an alias": (
        CALL + "({cmd: 'pytest'}); const run = tools.exec_command; run({cmd: 'ls'})",
        ["pytest", UNPARSED],
        RUN,
    ),
    "an alias of tools": ("const t = tools; t.exec_command({cmd: 'ls'})", [UNPARSED], []),
    "a tool by computed name": ("tools['exec_' + x]({cmd: 'ls'})", [UNPARSED], []),
    "a global": ("globalThis['to' + 'ols'].exec_command({cmd: 'ls'})", [UNPARSED], []),
    "a spread": (CALL + "({cmd: 'ls', ...rest})", [UNPARSED], RUN),
    "a repeated key": (CALL + "({cmd: 'ls', cmd: 'pytest'})", [UNPARSED], RUN),
    "an argument object": (CALL + "(options)", [UNPARSED], RUN),
    "no command": (CALL + "({tty: true})", [UNPARSED], RUN),
    "another shell program": (CALL + "({cmd: 'ls', shell: 'python3'})", [UNPARSED], RUN),
    "a call in a template": ("text(`${" + CALL + "({cmd: 'ls'})}`)", [UNPARSED], []),
    "an unfinished string": (CALL + "({cmd: 'pytest'}); text('", ["pytest", UNPARSED], RUN),
    "a regular expression that looks like a comment": (
        "const m = /[/*]/; " + CALL + "({cmd: 'pytest'})",
        [UNPARSED],
        [],
    ),
    "a regular expression after a call": (
        CALL + "({cmd: 'pytest'}); s.split(/x/)",
        ["pytest", UNPARSED],
        RUN,
    ),
    "a division": (CALL + "({cmd: 'make'}); text(a / b)", ["task_runner", UNPARSED], RUN),
    "typed input": (
        "await tools.write_stdin({session_id: 1, chars: 'pytest\\n'})",
        [UNPARSED],
        ["write_stdin"],
    ),
    "computed input": (
        "await tools.write_stdin({session_id: 1, chars: next()})",
        [UNPARSED],
        ["write_stdin"],
    ),
}


@pytest.mark.parametrize("case", SCRIPTS)
def test_a_code_mode_script_counts_only_literal_shell_calls(case):
    script, kinds, tools = SCRIPTS[case]
    assert script_kinds(script) == (kinds, tools)


SNIPPETS = [
    "text(1);", "// a comment\n", "/* a comment */", "text('it\\'s');", 'text("/* a string");',
    "text(`a ${r.output} b`);", "const m = /[/*]/;", "const m = /'/;", "const m = /`/g;",
    "text(4 / 2);", "text(`${f(`x`)}`);", "const t = 1\n", "if (x) {", "}",
]  # fmt: skip


def test_no_surroundings_hide_a_scripts_pytest_call():
    choose = random.Random(326)
    for _ in range(5000):
        around = choose.choices(SNIPPETS, k=choose.randint(1, 5))
        around.insert(choose.randint(0, len(around)), CALL + "({cmd: 'pytest'});")
        script = " ".join(around)
        assert script_kinds(script)[0], script


def test_only_shell_tools_are_classified():
    assert claude_tool_fields("Read", {"file_path": "pytest"}) == {}
    assert claude_tool_fields("Bash", {"command": "pytest"}) == {"executed_code": ["pytest"]}
    assert claude_tool_fields("Bash", "pytest") == {"executed_code": [UNPARSED]}
    assert claude_tool_fields(None, {}) == {"executed_code": [UNPARSED]}
    assert codex_tool_fields("view_image", {"type": "function_call"}) == {}
    assert codex_tool_fields(None, {"type": "web_search_call"}) == {}


@pytest.mark.parametrize(
    "command",
    ["nice " * 50000 + "pytest", "bash -c " * 30000 + "pytest", "echo ${" * 30000, "ls {" * 50000,
     "x=$(" * 40000, "cat <<A\nA\n" * 20000, "find . -exec " * 15000, "\\" * 200000],
)  # fmt: skip
def test_hostile_commands_end(command):
    shell_kinds(command)


@pytest.mark.parametrize(
    "payload, kinds",
    [
        ({"name": "exec_command", "arguments": json.dumps({"cmd": "pytest"})}, ["pytest"]),
        (
            {
                "name": "shell",
                "arguments": json.dumps({"command": ["bash", "-lc", "pytest | cat"]}),
            },
            ["pytest"],
        ),
        ({"name": "shell_command", "arguments": json.dumps({"command": "ls"})}, []),
        (
            {"type": "local_shell_call", "action": {"type": "exec", "command": ["pytest", "-q"]}},
            ["pytest"],
        ),
        ({"type": "custom_tool_call", "name": "exec", "input": "text(1)"}, []),
        (
            {"name": "exec_command", "arguments": json.dumps({"cmd": "ls", "shell": "/bin/bash"})},
            [],
        ),
        (
            {"name": "exec_command", "arguments": json.dumps({"cmd": "ls", "shell": "python3"})},
            [UNPARSED],
        ),
        ({"name": "write_stdin", "arguments": json.dumps({"chars": "\u0003"})}, []),
        ({"name": "write_stdin", "arguments": json.dumps({"chars": "print(1)\n"})}, [UNPARSED]),
        ({"name": "exec_command", "arguments": "not json"}, [UNPARSED]),
        ({"name": "exec_command", "arguments": "{}"}, [UNPARSED]),
        ({"name": "exec_command"}, [UNPARSED]),
    ],
)
def test_each_codex_shell_shape_is_read(payload, kinds):
    fields = codex_tool_fields(payload.get("name"), {"type": "function_call", **payload})
    assert fields["executed_code"] == kinds

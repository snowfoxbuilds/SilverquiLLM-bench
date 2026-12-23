"""Which shell tool calls count as running code, and what the measurement says of a run."""

from __future__ import annotations

import json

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
    "cat engine/game.py | head -50",
    "grep -rn 'python3 -m pytest' .",
    'rg "pytest|python foo.py" engine',
    "sed -n '1,200p' cards/fra/fra_1/tests.py",
    "git diff HEAD~1 -- engine; git log --oneline; git show HEAD:engine/stack.py",
    "ls -la && wc -l engine/*.py",
    "awk '/def /{print $2}' engine/card.py > /tmp/out 2>&1",
    "find . -name '*.py' -exec grep -l pytest {} +",
    "find . -name '*.py' | xargs -n 1 grep -c pytest",
    "echo pytest # python3 x.py",
    "which python3; command -v pytest; type python",
    "python3 --version; python -V; pytest --version",
    "python3 -m json.tool review/results.json",
    "python3 -m py_compile engine/card.py",
    "cat <<'EOF' > notes.md\npython3 x.py\npytest -q\nEOF\nls",
    'for f in engine/*.py; do echo "$f"; sed -n 1,20p "$f"; done',
    "if [ -f x ]; then cat x; fi",
    "bash -n run.sh",
    "source .venv/bin/activate && ls",
    "echo $((1<<3)); ls",
    "cat > notes.md <<EOF\nRun python3 x.py, then pytest -q for $USER.\nEOF",
    "cat <<'EOF'\n$(python3 check.py) and `pytest`\nEOF",
    "cat <<\\EOF\n$(python3 check.py)\nEOF",
    "cat <<EOF\n\\$(python3 check.py)\nEOF",
    "cat <<EOF\n$(git log -1) ${X:-none} $((1+2))\nEOF",
    "uv run -m json.tool results.json",
    "uv run --module=json.tool results.json",
    "uv --version",
    "echo ${X:-pytest}",
    "jq '.tests[] | select(.outcome==\"fail\")' review/results.json",
    "",
]

RUNNING = [
    ("pytest -q", ["pytest"]),
    ("cd /workspace && python3 -m pytest cards/fra -x 2>&1 | tail -5", ["pytest"]),
    ("python -mpytest", ["pytest"]),
    ("PYTHONPATH=. timeout -k 5 60 python3 -B -m pytest", ["pytest"]),
    ("env -u HOME A=1 pytest", ["pytest"]),
    ("uv run --with pytest-xdist pytest -n 4", ["pytest"]),
    ("uv --directory x run pytest", ["pytest"]),
    ("uv run -m pytest -q", ["pytest"]),
    ("uv run --with x --module unittest", ["python_module"]),
    ("uv run -m unittest", ["python_module"]),
    ("uv run --module=engine.demo", ["python_module"]),
    ("uv run --script demo", ["python_file"]),
    ("echo 'print(1)' | uv run -", ["python_inline"]),
    ("python3 -m coverage run -m pytest", ["pytest"]),
    ("cat <<EOF\nresult: $(python3 check.py)\nEOF\nls", ["python_file"]),
    ("cat <<-EOF > out\n\t`pytest`\n\tEOF", ["pytest"]),
    ('cat <<EOF\n"quoted" $(pytest)\nEOF', ["pytest"]),
    ("bash <<EOF\npytest $(python3 args.py)\nEOF", ["pytest", "python_file"]),
    ("echo ${X:-$(pytest)}", ["pytest"]),
    ("coverage run --source engine -m pytest", ["pytest"]),
    ("bash -lc 'cd x; pytest'", ["pytest"]),
    ("bash -euo pipefail -c 'pytest'", ["pytest"]),
    ("bash <<'EOF'\npytest\nEOF", ["pytest"]),
    ('eval "pytest -q"', ["pytest"]),
    ("echo $(pytest -q | tail -1)", ["pytest"]),
    ('echo "result: $( (cd x; ls); pytest )"', ["pytest"]),
    ("echo `pytest`", ["pytest"]),
    ("diff <(pytest a) <(pytest b)", ["pytest", "pytest"]),
    ("if pytest; then echo ok; fi", ["pytest"]),
    ("! pytest || true", ["pytest"]),
    ("(cd x && pytest) & wait", ["pytest"]),
    ("py\\\ntest", ["pytest"]),
    ("git status\npytest", ["pytest"]),
    ("find . -name 'test_*.py' -exec pytest {} \\;", ["pytest"]),
    ("ls tests/*.py | xargs -n 1 pytest", ["pytest"]),
    ("PY=python3; $PY -m pytest", ["pytest"]),
    ("$'pytest'", ["pytest"]),
    ("python3 engine/demo.py", ["python_file"]),
    ("/workspace/.venv/bin/python -u -X dev demo.py", ["python_file"]),
    ("uv run demo.py", ["python_file"]),
    ("python3.13 -m engine.demo", ["python_module"]),
    ("python3 -m unittest", ["python_module"]),
    ("python3 -c 'import engine.card'", ["python_inline"]),
    ("python3 -Bc 'print(1)'", ["python_inline"]),
    ("python3 - <<'EOF'\nimport engine\nprint('pytest')\nEOF\nls", ["python_inline"]),
    ("cat x.py | python3", ["python_inline"]),
    ("./run_tests.sh", ["other_file"]),
    ("bash scripts/run.sh", ["other_file"]),
    ("node tool.js", ["other_file"]),
    ("perl -ne 'print if /def/' engine/card.py", ["other_inline"]),
    ("make test", ["task_runner"]),
    ("python3 a.py; pytest", ["python_file", "pytest"]),
]


@pytest.mark.parametrize("command", READING)
def test_a_command_that_only_reads_runs_nothing(command):
    assert shell_kinds(command) == []


@pytest.mark.parametrize("command, kinds", RUNNING)
def test_a_command_that_runs_code_is_counted_by_kind(command, kinds):
    assert sorted(shell_kinds(command)) == sorted(kinds)
    assert set(kinds) <= set(KINDS)


@pytest.mark.parametrize(
    "command",
    [
        "echo 'unterminated",
        'echo "$(ls',
        "$RUNNER tests",
        "$(which python3) x.py",
        "cat x.sh | bash",
        "uv run --unheard-of value pytest",
        "xargs --unheard-of value pytest",
        "uv run -m $MODULE",
        "PY=python3; PY=cat; $PY x.py",
        "echo ${X:-'a'}",
        "echo $(( $(pytest) ))",
        "cat <<EOF\n${X:-'a'}\nEOF",
        "x" * (MAX_COMMAND_CHARACTERS + 1),
        "$(" * 5000,
    ],
)
def test_a_command_that_cannot_be_read_says_so(command):
    assert shell_kinds(command) == [UNPARSED]


def test_what_was_read_before_an_unreadable_part_still_counts():
    assert sorted(shell_kinds("pytest; echo 'unterminated")) == ["pytest", UNPARSED]


def test_an_unreadable_heredoc_leaves_the_rest_readable():
    kinds = shell_kinds("cat <<EOF\n$(python3 a.py) ${X:-'a'}\nEOF\npytest")
    assert sorted(kinds) == ["pytest", "python_file", UNPARSED]


# Scripts as codex-cli 0.179.0 records them for GPT-6 models, whose only shell is code mode:
# the kinds of the commands they run, and whether they make a shell call at all.
CALL = "await tools.exec_command"
SCRIPTS = {
    "a literal": (CALL + "({cmd: 'sed -n 1,9p a.py'})", [], True),
    "quoted keys": (CALL + """({"cmd": "python3 -c \\"print(2)\\""})""", ["python_inline"], True),
    "other fields": (
        CALL + "({\n  workdir: f('/w', [1]),\n  cmd: 'ls\\npytest',\n})",
        ["pytest"],
        True,
    ),
    "a plain template": (CALL + "({cmd: `pytest -q`})", ["pytest"], True),
    "a raw template": (CALL + "({cmd: String.raw`grep '\\d' a.py; pytest`})", ["pytest"], True),
    "a constant": ("const c = 'pytest -q';\n" + CALL + "({cmd: c})", ["pytest"], True),
    "a constant in shorthand": (
        "const cmd = 'make'\n" + CALL + "({cmd, tty: x})",
        ["task_runner"],
        True,
    ),
    "two calls": (
        CALL + "({cmd: 'ls'}); " + CALL + "({cmd: 'python3 a.py'})",
        ["python_file"],
        True,
    ),
    "a call in a comment": (
        "// tools.exec_command({cmd: 'pytest'})\n/* tools.x */ text(1)",
        [],
        False,
    ),
    # The review's four cases.
    "a printed example": ("text(\"tools.exec_command({cmd: 'pytest'})\")", [], False),
    "a computed command by a label": (
        "text('python demo.py'); " + CALL + "({cmd: 'cat ' + name})",
        [UNPARSED],
        True,
    ),
    "a known call by a computed one": (
        CALL + "({cmd: 'make'}); " + CALL + "({cmd: build()})",
        ["task_runner", UNPARSED],
        True,
    ),
    "a reassigned variable": (
        "let cmd = 'ls'; cmd = 'pytest -q'; " + CALL + "({cmd})",
        [UNPARSED],
        True,
    ),
    # Every other form is left unread, beside what is known.
    "a mapped list": (
        "await Promise.all(['ls', 'pytest -q'].map(cmd => tools.exec_command({cmd})))",
        [UNPARSED],
        True,
    ),
    "a computed template": (CALL + "({cmd: `cat ${path}`})", [UNPARSED], True),
    "a parameter shadowing a constant": (
        "const cmd = 'ls';\nconst f = (cmd) => tools.exec_command({cmd}); f('pytest')",
        [UNPARSED],
        True,
    ),
    "a constant of a longer expression": (
        "const c = 'ls'\n + x;\n" + CALL + "({cmd: c})",
        [UNPARSED],
        True,
    ),
    "an alias": (
        CALL + "({cmd: 'pytest'}); const run = tools.exec_command; run({cmd: 'ls'})",
        ["pytest", UNPARSED],
        True,
    ),
    "an alias of tools": ("const t = tools; t.exec_command({cmd: 'ls'})", [UNPARSED], True),
    "a destructured tool": (
        "const {exec_command} = tools; exec_command({cmd: 'ls'})",
        [UNPARSED],
        True,
    ),
    "a tool by computed name": ("tools['exec_' + x]({cmd: 'ls'})", [UNPARSED], True),
    "a spread": (CALL + "({cmd: 'ls', ...rest})", [UNPARSED], True),
    "a repeated key": (CALL + "({cmd: 'ls', cmd: 'pytest'})", [UNPARSED], True),
    "an argument object": (CALL + "(options)", [UNPARSED], True),
    "another shell program": (CALL + "({cmd: 'ls', shell: 'python3'})", [UNPARSED], True),
    "a call in a template": ("text(`${" + CALL + "({cmd: 'ls'})}`)", [UNPARSED], True),
    "an unfinished string": (CALL + "({cmd: 'pytest'}); text('", ["pytest", UNPARSED], True),
    "a regular expression with a quote": (
        CALL + "({cmd: 'pytest'}); s.split(/['\"]/)",
        ["pytest", UNPARSED],
        True,
    ),
    "harmless regular expressions": (
        "s.split(/\\s*\\/\\/\\n/); a / b / c; " + CALL + "({cmd: 'make'})",
        ["task_runner"],
        True,
    ),
    "other tools": (
        "await tools.apply_patch('*** Begin Patch\\npytest\\n'); text(r.tools)",
        [],
        False,
    ),
    "polled output": ("await tools.write_stdin({session_id: 1, chars: '', n: 2})", [], True),
    "no input": ("await tools.write_stdin({session_id: 1})", [], True),
    "typed input": (
        "await tools.write_stdin({session_id: 1, chars: 'pytest\\n'})",
        [UNPARSED],
        True,
    ),
    "input in shorthand": (
        "const chars = 'pytest\\n';\nawait tools.write_stdin({session_id: 1, chars})",
        [UNPARSED],
        True,
    ),
    "computed input": ("await tools.write_stdin({session_id, chars: next()})", [UNPARSED], True),
}


@pytest.mark.parametrize("case", SCRIPTS)
def test_a_code_mode_script_counts_only_what_is_tied_to_a_shell_call(case):
    script, kinds, calls = SCRIPTS[case]
    assert script_kinds(script) == (kinds, calls)


def test_only_shell_tools_are_classified():
    assert claude_tool_fields("Read", {"file_path": "pytest"}) == {}
    assert claude_tool_fields("Bash", {"command": "pytest"}) == {"executed_code": ["pytest"]}
    assert claude_tool_fields("Bash", "pytest") == {"executed_code": [UNPARSED]}
    assert codex_tool_fields({"type": "function_call", "name": "view_image"}) == {}
    assert codex_tool_fields({"type": "web_search_call"}) == {}


def test_programs_nested_without_end_are_unparsed():
    command = "python3 " + "-m coverage run " * 9000
    assert claude_tool_fields("Bash", {"command": command}) == {"executed_code": [UNPARSED]}


@pytest.mark.parametrize(
    "payload, kinds",
    [
        ({"name": "exec_command", "arguments": json.dumps({"cmd": "pytest"})}, ["pytest"]),
        (
            {
                "name": "shell",
                "arguments": json.dumps({"command": ["bash", "-lc", "pytest | tail"]}),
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
            {
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "ls", "shell": "/bin/bash"}),
            },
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
    assert codex_tool_fields({"type": "function_call", **payload})["executed_code"] == kinds

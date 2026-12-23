"""Which shell tool calls count as running code, and what the measurement says of a run."""

from __future__ import annotations

import json

import pytest

from silverquillm.karn.executed_code import (
    KINDS,
    MAX_COMMAND_CHARACTERS,
    UNPARSED,
    claude_tool_kinds,
    codex_tool_kinds,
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
        "x" * (MAX_COMMAND_CHARACTERS + 1),
        "$(" * 5000,
    ],
)
def test_a_command_that_cannot_be_read_says_so(command):
    assert shell_kinds(command) == [UNPARSED]


def test_what_was_read_before_an_unreadable_part_still_counts():
    assert sorted(shell_kinds("pytest; echo 'unterminated")) == ["pytest", UNPARSED]


# Scripts as codex-cli 0.179.0 records them for GPT-6 models, whose only shell is code mode.
SCRIPTS = [
    ("const r = await tools.exec_command({cmd: 'sed -n 1,9p a.py'}); text(r.output);", []),
    ("""await tools.exec_command({"cmd": "python3 -c \\"print(2)\\""});""", ["python_inline"]),
    ("tools.exec_command({cmd: `cd ${dir} && pytest -q`, workdir: '/workspace'})", ["pytest"]),
    ("tools.exec_command({\n  workdir: '/w',\n  cmd: 'ls\\npytest',\n})", ["pytest"]),
    ("const cmd = 'pytest -q';\nawait tools.exec_command({cmd, yield_time_ms: 9});", ["pytest"]),
    ("const c = `git diff`;\nawait tools.exec_command({cmd: c});", []),
    (
        "await tools.exec_command({cmd: 'ls'}); await tools.exec_command({cmd: 'python3 a.py'})",
        ["python_file"],
    ),
    ("tools.exec_command({cmd: String.raw`grep '\\d' a.py`})", []),
    ("await tools.apply_patch('*** Begin Patch\\npytest\\n')", []),
    ("text(ALL_TOOLS.length)", []),
    ("await tools.write_stdin({session_id: 1, chars: ''})", []),
    ("await tools.write_stdin({session_id: 1, chars: 'pytest\\n'})", [UNPARSED]),
    # Computed commands: what the strings show still counts, and the call stays unread.
    (
        "await Promise.all(['ls a', 'pytest -q'].map(cmd => tools.exec_command({cmd})))",
        [UNPARSED, "pytest"],
    ),
    ("tools.exec_command({cmd: 'ls ' + name})", [UNPARSED]),
    ("tools.exec_command({cmd: `${tool} x`})", [UNPARSED]),
    ("const run = tools.exec_command; run({cmd: 'pytest -q'})", [UNPARSED, "pytest"]),
]


@pytest.mark.parametrize("script, kinds", SCRIPTS)
def test_a_code_mode_script_is_read_for_the_commands_it_runs(script, kinds):
    assert script_kinds(script) == kinds


def test_only_shell_tools_are_classified():
    assert claude_tool_kinds("Read", {"file_path": "pytest"}) is None
    assert claude_tool_kinds("Bash", {"command": "pytest"}) == ["pytest"]
    assert claude_tool_kinds("Bash", "pytest") == [UNPARSED]
    assert codex_tool_kinds({"type": "function_call", "name": "view_image"}) is None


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
        ({"name": "write_stdin", "arguments": json.dumps({"chars": "\u0003"})}, []),
        ({"name": "write_stdin", "arguments": json.dumps({"chars": "print(1)\n"})}, [UNPARSED]),
        ({"name": "exec_command", "arguments": "not json"}, [UNPARSED]),
        ({"name": "exec_command", "arguments": "{}"}, [UNPARSED]),
        ({"name": "exec_command"}, [UNPARSED]),
    ],
)
def test_each_codex_shell_shape_is_read(payload, kinds):
    assert codex_tool_kinds({"type": "function_call", **payload}) == kinds

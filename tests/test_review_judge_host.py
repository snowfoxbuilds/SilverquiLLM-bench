"""Judges in containers: which build may judge, reading their answers, and logins.

No container or model runs here; the host is a stand-in that writes what a judge would.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from silverquillm.karn.definition import KarnError
from silverquillm.karn.login_pool import LoginPoolBusyError
from silverquillm.karn.records import KarnIdentity
from silverquillm.karn.unrecorded_usage import read_unrecorded
from silverquillm.review import judge_host
from silverquillm.review.judge_host import JudgeContainers, load_judges, read_answers
from silverquillm.review.judgments import Judge, Judges

from .test_karn_host import FakeDocker, make_candidate
from .test_karn_subscription_usage import codex_line, write_lines


def answers(directory: Path, *lines: object) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    text = "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines)
    (directory / "answers.jsonl").write_text(text + "\n")
    return directory


def ok(key: str, text: str = "yes") -> dict:
    return {"id": key, "ok": True, "text": text}


def test_one_bad_line_never_spoils_the_others(tmp_path):
    directory = answers(
        tmp_path / "out",
        ok("q2"),
        ok("q1"),
        {"id": "q3", "ok": False, "error": "timeout"},
        ok("q9"),
        {"id": "q4", "ok": True, "error": "x"},
        {"id": "q4", "ok": 1, "text": "x"},
        {"id": "q4", "ok": True, "text": 5},
        {"id": "q4", "ok": True, "text": "x", "note": "y"},
        ["q4"],
        ok("q5"),
        ok("q5", "no"),
        ok("q6"),
        {"id": "q6", "ok": False, "error": "timeout"},
        '{"id": "q4", "ok": true, "te',
    )
    replies, problems = read_answers(directory, {f"q{n}" for n in range(1, 7)}, quotes)
    assert replies == {"q1": "yes", "q2": "yes"}
    assert problems[-1] == "7 unusable lines and 3 repeated ids refused"


SECRET = b"sk-invented-secret"


def quotes(data: bytes) -> bool:
    return SECRET in data


def hidden(text: str) -> str:
    """*text* as JSON with its first letter behind an escape."""
    return json.dumps(text).replace("s", "\\u0073", 1)


def test_a_line_that_quotes_a_login_secret_gives_no_answer_and_is_not_repeated(tmp_path):
    secret = SECRET.decode()
    claim = json.dumps({"entries": ["d01"], "uncovered": [f"it prints {secret}"]})
    # Behind the escapes of the answer's own JSON, which the line's decoding leaves in place.
    twice = '{"entries": [], "uncovered": [' + hidden(secret) + "]}"
    directory = answers(
        tmp_path / "out",
        ok("q1"),
        ok("q2", claim),
        '{"id": "q3", "ok": true, "text": ' + hidden(secret) + "}",
        ok("q4", twice),
        ok("q5", f"```json\n{twice}\n```"),
        {"id": "q6", "ok": False, "error": f"rejected {secret}"},
        "no JSON " + secret,
        {"id": "q7", "ok": False, "error": "timeout"},
    )
    replies, problems = read_answers(directory, {f"q{n}" for n in range(1, 8)}, quotes)
    assert replies == {"q1": "yes"}
    assert "6 lines withheld: they quote a login secret" in problems
    assert "1 questions failed: 'timeout'" in problems and secret not in str(problems)


@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize(
    "other",
    [
        ok("q1", "it prints " + SECRET.decode()),
        {"id": "q1", "ok": False, "error": SECRET.decode()},
        {"id": "q1", "ok": True, "text": "yes", "note": SECRET.decode()},
        {"id": "q1", "ok": False, "error": "timeout"},
        {"id": "q1", "ok": True},
    ],
)
def test_a_second_line_for_a_question_refuses_both_whatever_it_holds(tmp_path, other, backwards):
    lines = [other, ok("q1")] if backwards else [ok("q1"), other]
    directory = answers(tmp_path / "out", *lines, ok("q2"))
    replies, problems = read_answers(directory, {"q1", "q2"}, quotes)
    assert replies == {"q2": "yes"}
    assert problems[-1].endswith("1 repeated ids refused") and SECRET.decode() not in str(problems)


def test_an_answers_file_that_is_no_plain_file_gives_no_answers(tmp_path, monkeypatch):
    real = answers(tmp_path / "real", ok("q1"))
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "answers.jsonl").symlink_to(real / "answers.jsonl")
    for directory in (linked, tmp_path / "absent"):
        assert read_answers(directory, {"q1"}, quotes) == ({}, ["no readable answers.jsonl"])
    monkeypatch.setattr(judge_host, "MAX_ANSWERS_BYTES", 10)
    assert read_answers(real, {"q1"}, quotes)[0] == {}


def test_only_the_judges_in_use_may_judge(tmp_path, monkeypatch):
    candidate = make_candidate(tmp_path)
    identity = KarnIdentity.from_dict({"scheme": candidate.scheme, **candidate.identity()})
    monkeypatch.setattr(judge_host, "load_candidate", lambda *a, **k: candidate)
    host = SimpleNamespace(docker=FakeDocker())
    builds = dict.fromkeys(("first", "second", "decider"), tmp_path)

    def judges(candidate_hash, model):
        return Judges(*(Judge("judge", candidate_hash, model, "claude") for _ in range(3)))

    model = candidate.model or "none"
    with pytest.raises(KarnError, match="judge_build_is_not_the_judge_in_use:first"):
        load_judges(judges("a" * 64, model), builds, host=host)
    with pytest.raises(KarnError, match="judge_model_mismatch:first"):
        load_judges(judges(identity.hash, "another"), builds, host=host)


class Host:
    """A host whose container writes *lines*, then ends as told."""

    def __init__(
        self,
        *lines,
        status="completed",
        document=None,
        during=None,
        knows=quotes,
        stopped=True,
        native=None,
    ):
        self.native = native
        self.knows, self.confirmed = knows, stopped
        self.lines, self.status, self.document = lines, status, document
        self.during, self.ran, self.stopped = during, [], []
        self.docker = SimpleNamespace(
            stop_and_confirm=lambda name, run_id: self.stopped.append((name, run_id))
        )

    def preflight(self, candidate, budget):
        pass

    def run(self, candidate, workspace, evidence, prompt, **options):
        self.ran.append((json.loads(prompt), options))
        output = answers(Path(evidence) / "mounts" / "output", *self.lines)
        if self.during:
            self.during(options["run_id"])
        if self.native is not None:
            options["after_stop"](None, self.native)
        return SimpleNamespace(
            status=self.status,
            exit_code=0 if self.status == "completed" else 1,
            error=None,
            output_path=str(output),
            result_document=self.document,
            quotes_secret=self.knows,
            workspace_stopped=self.confirmed,
        )


CANDIDATE = SimpleNamespace(plugins=(), model="m")


def containers(tmp_path, host, candidate=CANDIDATE):
    return JudgeContainers(
        dict.fromkeys(("first", "second", "decider"), candidate),
        state_root=tmp_path / "state",
        results_dir=tmp_path / "runs",
        results_repo=tmp_path / "repo",
        host=host,
        budget_seconds=60,
    )


def test_the_questions_follow_the_judge_constructs_protocol(tmp_path):
    host = Host(ok("q1", "one"), document={"contract_version": 0, "outcome": "completed"})
    asked = containers(tmp_path, host).ask("first", [("q1", "What?"), ("q2", "Why?")])
    document, options = host.ran[0]
    assert document == {
        "format_version": 1,
        "questions": [{"id": "q1", "prompt": "What?"}, {"id": "q2", "prompt": "Why?"}],
    }
    assert options["budget_seconds"] == 60
    # A completed run asked every question; one without an answer is simply absent.
    assert asked.replies == {"q1": "one"} and asked.stopped is None


@pytest.mark.parametrize("code", ["usage_limit", "authentication", "tools_available"])
def test_a_judge_that_stopped_early_keeps_its_good_answers(tmp_path, code):
    document = {"contract_version": 0, "outcome": "failed", "failure_code": code}
    lines = ok("q1"), {"id": "q2", "ok": False, "error": "stopped:" + code}
    asked = containers(tmp_path, Host(*lines, status="failed", document=document)).ask(
        "first", [("q1", "?"), ("q2", "?")]
    )
    assert asked.replies == {"q1": "yes"} and asked.stopped == repr(code)


def test_a_spent_budget_keeps_the_answers_and_a_crash_stops_the_judge(tmp_path):
    late = containers(tmp_path, Host(ok("q1"), status="deadline")).ask("first", [("q1", "?")])
    assert late.replies == {"q1": "yes"} and late.stopped is None
    assert "the container reached its budget" in late.problems
    crashed = containers(tmp_path, Host(status="failed")).ask("first", [("q1", "?")])
    assert crashed.stopped == "container failed, exit 1"


@pytest.mark.parametrize(
    ("facts", "why"),
    [
        ({"knows": None}, "the login's secrets are not all known"),
        ({"stopped": False}, "the container is not known to have stopped"),
    ],
)
def test_nothing_is_used_of_a_judge_whose_secrets_or_end_are_unknown(
    tmp_path, monkeypatch, facts, why
):
    class Pool:
        plugin_id = "karn-claude-login"

        def acquire(self, held, **options):
            return SimpleNamespace(directory=tmp_path, name="slot-1")

        def ref(self, profile):
            return "karn-claude-login/slot-1"

    monkeypatch.setattr(judge_host, "_login_pool", lambda root, candidate: Pool())
    monkeypatch.setattr(judge_host, "check_quietly", lambda *a, **k: None)
    candidate = SimpleNamespace(plugins=(SimpleNamespace(row={"artifact": "x"}),), model="m")
    document = {"failure_code": SECRET.decode()}
    host = Host(ok("q1"), status="failed", document=document, **facts)
    asked = containers(tmp_path, host, candidate).ask("first", [("q1", "?")])
    assert asked.replies == {} and asked.stopped == "answers withheld: " + why
    assert SECRET.decode() not in str(asked)


def test_a_failure_code_no_judge_gives_is_not_repeated(tmp_path):
    host = Host(ok("q1"), status="failed", document={"failure_code": SECRET.decode()})
    asked = containers(tmp_path, host).ask("first", [("q1", "?")])
    assert asked.stopped == "an unknown failure" and asked.replies == {"q1": "yes"}


def test_stopping_ends_the_running_container_and_keeps_its_answers(tmp_path):
    host = Host(ok("q1"), status="failed", during=lambda run_id: judging.stop())
    judging = containers(tmp_path, host)
    asked = judging.ask("first", [("q1", "?")])
    run_id = host.ran[0][1]["run_id"]
    assert host.stopped == [("sq-run-" + run_id, run_id)]
    assert asked.replies == {"q1": "yes"} and asked.stopped == "interrupted"
    assert judging.ask("first", [("q1", "?")]).stopped == "interrupted"
    assert len(host.ran) == 1


def test_a_judge_waits_for_a_login_and_stops_waiting_when_told(tmp_path, monkeypatch):
    waiting = threading.Event()

    class Busy:
        plugin_id = "karn-claude-login"

        def acquire(self, held, **options):
            assert options["wait"] is False and options["model"] == "m"
            waiting.set()
            raise LoginPoolBusyError("login_pool_busy:karn-claude-login")

    monkeypatch.setattr(judge_host, "_login_pool", lambda root, candidate: Busy())
    plugin = SimpleNamespace(row={"artifact": "x"})
    host = Host(ok("q1"))
    judging = containers(tmp_path, host, SimpleNamespace(plugins=(plugin,), model="m"))
    given = []
    worker = threading.Thread(target=lambda: given.append(judging.ask("first", [("q1", "?")])))
    worker.start()
    assert waiting.wait(5)
    judging.stop()
    worker.join(5)
    assert not worker.is_alive() and given[0].stopped == "interrupted" and not host.ran


def test_a_codex_judges_reading_reaches_the_usage_limit_check(tmp_path, monkeypatch):
    """Its sessions are read before the login harvest clears them, and no record holds it."""
    slot = tmp_path / "state/logins/karn-codex-login/slot-1"
    slot.mkdir(parents=True)

    class Pool:
        def acquire(self, held, **options):
            return SimpleNamespace(directory=slot, name="slot-1")

        def ref(self, profile):
            return "karn-codex-login/slot-1"

    checked = []

    def check(directory, login, provider, **options):
        checked.append((login, provider, read_unrecorded(directory).readings))

    monkeypatch.setattr(judge_host, "_login_pool", lambda root, candidate: Pool())
    monkeypatch.setattr(judge_host, "check_quietly", check)
    write_lines(tmp_path / "native/sessions/rollout-1.jsonl", [codex_line(93)])
    candidate = SimpleNamespace(plugins=(SimpleNamespace(row={"artifact": "x"}),), model="m")
    host = Host(ok("q1"), native=tmp_path / "native")
    assert containers(tmp_path, host, candidate).ask("first", [("q1", "?")]).stopped is None
    [(login, provider, [reading])] = checked
    assert (login, provider) == ("karn-codex-login/slot-1", "codex")
    assert reading.utilization_percent == 93

"""Ask judges in their own containers, on the same login slots as other runs.

A judge construct answers a file of questions, each in a fresh session with no tools. Its
answers file is untrusted, and good answers stand even when the container failed: a judge
stopped by a spent usage limit leaves those it had already given.
"""

from __future__ import annotations

import contextlib
import os
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path

from silverquillm.karn.definition import KarnError, canonical, load_candidate, strict_json
from silverquillm.karn.execution import _login_pool
from silverquillm.karn.host import DockerHost
from silverquillm.karn.login_pool import LoginPoolBusyError
from silverquillm.karn.records import KarnIdentity
from silverquillm.karn.subscription_usage import codex_usage, provider_for
from silverquillm.karn.unrecorded_usage import add_quietly
from silverquillm.karn.usage_limit import check_quietly
from silverquillm.safe_files import open_directory, read_regular_at

from .documents import ReviewFormatError
from .findings import strings_in
from .judging import Asked
from .judgments import ROLES, Judges
from .prompts import reply_value

ANSWERS_FILE = "answers.jsonl"
WITHHELD = "answers withheld: "
MAX_ANSWERS_BYTES = 64 * 1024 * 1024
LOGIN_POLL_SECONDS = 15
# Why a judge construct ends its run early.
FAILURE_CODES = ("authentication", "usage_limit", "tools_available")


def load_judges(judges: Judges, builds: dict[str, Path], *, host: DockerHost) -> dict:
    """Each judge's built candidate, refused unless it is the one ``judges.json`` names."""
    candidates = {}
    for role in ROLES:
        judge = getattr(judges, role)
        candidate = load_candidate(
            builds[role], judge.construct, image_inspector=host.docker.inspect_image
        )
        identity = KarnIdentity.from_dict({"scheme": candidate.scheme, **candidate.identity()})
        if identity.hash != judge.candidate_hash:
            raise KarnError("judge_build_is_not_the_judge_in_use:" + role)
        if candidate.model != judge.model:
            raise KarnError("judge_model_mismatch:" + role)
        candidates[role] = candidate
    return candidates


def read_answers(
    directory: Path, asked: set[str], quotes_secret: Callable[[bytes], bool]
) -> tuple[dict[str, str], list[str]]:
    """The answers in *directory* by question id, and what was wrong with the rest.

    A line cut short, an id not asked and a repeated id give no answer; they never spoil
    the others. Nor does a line that quotes a secret of the judge's login, which is neither
    kept nor repeated in a diagnostic. An id is counted whatever else its line holds, so an
    answer beside a refused line for the same question is refused too.
    """
    try:
        descriptor = open_directory(Path(directory))
        try:
            raw = read_regular_at(descriptor, ANSWERS_FILE, MAX_ANSWERS_BYTES)
        finally:
            os.close(descriptor)
    except OSError:
        return {}, ["no readable " + ANSWERS_FILE]
    replies: dict[str, str] = {}
    seen: Counter = Counter()
    unusable, withheld, errors = 0, 0, Counter()
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            row = strict_json(line)
        except (KarnError, RecursionError):
            row = None
        question = row.get("id") if isinstance(row, dict) else None
        if isinstance(question, str) and question in asked:
            seen[question] += 1
        if quotes_secret(line) or any(map(quotes_secret, _said(row))):
            withheld += 1
            continue
        given = isinstance(row, dict) and row.get("ok") is True
        if (
            not isinstance(row, dict)
            or set(row) != {"id", "ok", "text" if given else "error"}
            or row["ok"] is not given
            or not all(isinstance(row[key], str) for key in row if key != "ok")
            or row["id"] not in asked
        ):
            unusable += 1
            continue
        if given:
            replies[row["id"]] = row["text"]
        else:
            errors[ascii(row["error"][:80])] += 1
    repeated = {question for question, count in seen.items() if count > 1}
    problems = [f"{count} questions failed: {error}" for error, count in sorted(errors.items())]
    if withheld:
        problems.append(f"{withheld} lines withheld: they quote a login secret")
    if unusable or repeated:
        problems.append(f"{unusable} unusable lines and {len(repeated)} repeated ids refused")
    return {key: text for key, text in replies.items() if key not in repeated}, problems


def _said(row: object) -> Iterator[bytes]:
    """Every string of an answers line, and of the JSON its text holds behind escapes of its
    own."""
    yield from strings_in(row)
    if isinstance(row, dict) and isinstance(row.get("text"), str):
        with contextlib.suppress(ReviewFormatError):
            yield from strings_in(reply_value(row["text"]))


class JudgeContainers:
    """``Judging`` by judge constructs. ``ask`` may run in several threads at once, each on
    its own login slot; ``stop`` ends their containers, whose answers so far are kept."""

    def __init__(
        self,
        candidates: dict,
        *,
        state_root: Path,
        results_dir: Path,
        results_repo: Path,
        host: DockerHost,
        budget_seconds: int,
        report: Callable[[str], None] = lambda message: None,
    ):
        self.candidates, self.host = candidates, host
        self.state_root = Path(state_root).resolve()
        self.results_dir, self.results_repo = results_dir, results_repo
        self.budget, self.report = budget_seconds, report
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.live: set[str] = set()

    def ask(self, role: str, questions: Sequence[tuple[str, str]]) -> Asked:
        candidate = self.candidates[role]
        self.host.preflight(candidate, self.budget)
        run_id = "judge-" + uuid.uuid4().hex
        # Kept as evidence beside the bench's other state. It holds Defect List claims, so it
        # stays on this host.
        directory = self.state_root / "judging" / run_id
        with contextlib.ExitStack() as held:
            pool = _login_pool(self.state_root, candidate) if candidate.plugins else None
            profile = self.login(role, pool, candidate, held) if pool is not None else None
            if self.stopping.is_set():
                return Asked({}, stopped="interrupted")
            directory.mkdir(mode=0o700, parents=True)
            document = {
                "format_version": 1,
                "questions": [{"id": key, "prompt": prompt} for key, prompt in questions],
            }
            provider = provider_for(pool.ref(profile), None) if profile is not None else None
            sessions = {}

            def after_stop(result, native_state):
                # The login harvest after this hook clears the sessions.
                if provider == "codex" and native_state is not None:
                    sessions["codex"] = codex_usage(native_state)

            with self.lock:
                self.live.add(run_id)
            try:
                result = self.host.run(
                    candidate,
                    directory / "workspace",
                    directory / "host",
                    canonical(document).decode(),
                    run_id=run_id,
                    budget_seconds=self.budget,
                    login_profile=profile,
                    login_lock_held=profile is not None,
                    after_stop=after_stop,
                )
            finally:
                with self.lock:
                    self.live.discard(run_id)
            if profile is not None:
                # A judge leaves no Run Record to carry what it read and spent.
                add_quietly(
                    profile.directory,
                    provider,
                    codex=sessions.get("codex"),
                    stdout=directory / "host" / "stdout.log",
                    model=candidate.model,
                    now=datetime.now(UTC),
                )
                check_quietly(
                    profile.directory,
                    pool.ref(profile),
                    provider,
                    state_root=self.state_root,
                    runs_dir=self.results_dir,
                    results_repo=self.results_repo,
                )
        # A candidate with no login has no secret to quote.
        quotes = result.quotes_secret if profile is not None else lambda data: False
        return self.outcome(result, {key for key, _ in questions}, quotes)

    def login(self, role: str, pool, candidate, held: contextlib.ExitStack):
        """A free slot, waited for without missing a stop."""
        announced = False
        while not self.stopping.is_set():
            try:
                return pool.acquire(
                    held,
                    settle_artifact=candidate.plugins[0].row["artifact"],
                    on_wait=self.report,
                    wait=False,
                    model=candidate.model,
                )
            except LoginPoolBusyError:
                if not announced:
                    self.report(f"the {role} judge waits for a login slot of {pool.plugin_id}")
                    announced = True
                self.stopping.wait(LOGIN_POLL_SECONDS)
        return None

    def outcome(
        self, result, asked: set[str], quotes_secret: Callable[[bytes], bool] | None
    ) -> Asked:
        if not result.workspace_stopped:
            return Asked({}, stopped=WITHHELD + "the container is not known to have stopped")
        if quotes_secret is None:
            return Asked({}, stopped=WITHHELD + "the login's secrets are not all known")
        replies, problems = {}, []
        if result.output_path is not None:
            replies, problems = read_answers(Path(result.output_path), asked, quotes_secret)
        document = result.result_document if isinstance(result.result_document, dict) else {}
        code = document.get("failure_code")
        stopped = None
        if self.stopping.is_set():
            stopped = "interrupted"
        elif isinstance(code, str):
            stopped = ascii(code) if code in FAILURE_CODES else "an unknown failure"
        elif result.status not in ("completed", "deadline"):
            stopped = result.error or f"container {result.status}, exit {result.exit_code}"
        elif result.status == "deadline":
            problems.append("the container reached its budget")
        return Asked(replies, tuple(problems), stopped)

    def stop(self) -> None:
        self.stopping.set()
        with self.lock:
            live = list(self.live)
        for run_id in live:
            # The run's own loop sees its container stopped and settles its login.
            with contextlib.suppress(KarnError):
                self.host.docker.stop_and_confirm("sq-run-" + run_id, run_id)

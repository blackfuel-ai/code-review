"""The action approves a pull request only on a finished review of its head.

Runs the action's own scripts in the order ``action.yml`` runs them, with fake
``claude`` and ``gh`` executables on PATH. A cut review exits 0 and reports
``subtype: success``, so these streams mirror what the CLI really emits.
"""

import json
import os
import pathlib
import subprocess
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent

FAKE_CLAUDE = """#!{python}
import json, os, re, subprocess, sys, time
prompt = sys.stdin.read()
if "deciding whether a pull request is safe to merge" in prompt:
    open(os.environ["FAKE_DIR"] + "/triaged", "w").write(prompt)
    print(json.dumps({{"type": "result", "subtype": "success", "result": os.environ["FAKE_TRIAGE"]}}))
    sys.exit(0)
marker = re.search(r"===REVIEW-COMPLETE-[0-9a-f]+===", prompt).group(0)
print(open(os.environ["FAKE_DIR"] + "/stream").read().replace("@MARKER@", marker), flush=True)
if os.environ["FAKE_HANGS"]:
    # A tool process that inherits stdout keeps the pipe open after its parent dies.
    subprocess.Popen(
        ["sleep", "30"], stderr=subprocess.DEVNULL, start_new_session=os.environ["FAKE_HANGS"] == "detached"
    )
    time.sleep(30)
sys.exit(int(os.environ["FAKE_EXIT"]))
"""

FAKE_GH = """#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_DIR"] + "/gh.jsonl", "a") as f:
    fields = [a for a in args]
    for i, a in enumerate(fields):
        if a.startswith("body=@"):
            fields[i] = "body=" + open(a[6:]).read()
    f.write(json.dumps(fields) + "\\n")
posting = args[:2] == ["pr", "comment"]
if posting and os.environ.get("FAKE_POST_FAILS"):
    sys.exit(1)
if args[-2:] == ["--jq", ".head.sha"]:
    print(os.environ["FAKE_PR_HEAD"])
elif args[-1] == "--paginate":
    print("[]")
"""

FINDING = "- [ ] **[Major] app.py:3 Lost write** _(Correctness)_: the flush is skipped"
NO_FINDINGS = "- [x] No findings."


def persona(i, status="completed", prompt="Security lens. Run `/code-review-persona`."):
    """The messages one persona leaves in the stream; status None is still running."""
    tool_id = f"toolu_{i}"
    out = [
        {
            "type": "assistant",
            "parent_tool_use_id": None,
            "message": {"type": "message", "content": [
                {"type": "tool_use", "id": tool_id, "name": "Agent", "input": {"prompt": prompt}}
            ]},
        },
        {"type": "system", "subtype": "task_started", "task_id": f"t{i}", "tool_use_id": tool_id},
    ]
    if status:
        out.append({
            "type": "system", "subtype": "task_notification",
            "task_id": f"t{i}", "tool_use_id": tool_id, "status": status,
        })
    return out


def result(text, **extra):
    return [{"type": "result", "subtype": "success", "is_error": False, "result": text, **extra}]


THREE_DONE = persona(1) + persona(2) + persona(3)


class Outcome:
    def __init__(self, red, log, calls, triaged):
        self.red = red
        self.log = log
        self.triaged = triaged
        self.reviews = [
            dict(a.split("=", 1) for a in c if a.split("=", 1)[0] in ("event", "commit_id", "body") and "=" in a)
            for c in calls if any(a.endswith("/reviews") for a in c)
        ]
        self.posted = [c for c in calls if c[:2] == ["pr", "comment"]]


@pytest.fixture
def run_action(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("claude", FAKE_CLAUDE), ("gh", FAKE_GH)):
        exe = bin_dir / name
        exe.write_text(body.format(python=sys.executable))
        exe.chmod(0o755)

    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    def run(messages, *, exit_code=0, triage="Fine.\nVERDICT: APPROVED", pr_head=None,
            author="dev", post_fails=False, hangs=""):
        (tmp_path / "stream").write_text("\n".join(json.dumps(m) for m in messages))
        output = tmp_path / "output"
        output.write_text("")
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_DIR": str(tmp_path), "FAKE_EXIT": str(exit_code), "FAKE_TRIAGE": triage,
            "FAKE_PR_HEAD": pr_head or head, "FAKE_POST_FAILS": "1" if post_fails else "",
            "RUNNER_TEMP": str(tmp_path),
            "FAKE_HANGS": hangs,
            "BF_REVIEW_TIMEOUT_SECONDS": "2" if hangs else "60",
            "GITHUB_REPOSITORY": "o/r", "PR_NUMBER": "7", "PR_AUTHOR": author,
            "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": "",
        }
        log, red = "", False
        for script in ("run_review.py", "run_verdict.py", "submit_review.py"):
            if script == "submit_review.py":
                outputs = dict(
                    line.split("=", 1) for line in output.read_text().splitlines()
                    if line.startswith(("verdict=", "head_sha="))
                )
                env |= {"VERDICT": outputs["verdict"], "REVIEWED_SHA": outputs["head_sha"], "RATIONALE": "why"}
            step = subprocess.run(
                [sys.executable, str(ROOT / script)], cwd=repo, env=env, capture_output=True, text=True
            )
            log += step.stdout + step.stderr
            if step.returncode:
                red = True
                break
        gh_log = tmp_path / "gh.jsonl"
        calls = [json.loads(x) for x in gh_log.read_text().splitlines()] if gh_log.exists() else []
        triaged = tmp_path / "triaged"
        return Outcome(red, log, calls, triaged.read_text() if triaged.exists() else "")

    run.head = head
    return run


def assert_refused(outcome, reason):
    assert outcome.red
    assert outcome.reviews == []
    assert outcome.triaged == ""
    errors = [line for line in outcome.log.splitlines() if line.startswith("::error")]
    assert any(reason in line for line in errors), outcome.log


class TestUnfinishedReviewIsNotApproved:
    def test_progress_note_alone(self, run_action):
        out = run_action(THREE_DONE + result("Two personas reported. Waiting on the third."))
        assert_refused(out, "completion marker")
        assert out.posted == []

    def test_progress_note_that_lists_findings(self, run_action):
        out = run_action(THREE_DONE + result(f"First persona is back:\n\n{FINDING}"))
        assert_refused(out, "completion marker")

    @pytest.mark.parametrize("status", ["stopped", None])
    def test_cut_run(self, run_action, status):
        """The CLI ends a cut run with exit code 0 and a successful result."""
        out = run_action(
            persona(1) + persona(2) + persona(3, status) + result(f"{FINDING}\n\n@MARKER@")
        )
        assert_refused(out, "1 of 3 subagents")
        assert out.posted == []

    def test_failed_persona_that_was_not_replaced(self, run_action):
        out = run_action(
            persona(1) + persona(2) + persona(3, "failed") + result(f"{NO_FINDINGS}\n@MARKER@")
        )
        assert_refused(out, "2 personas finished")

    def test_no_persona_ran(self, run_action):
        assert_refused(run_action(result(f"{NO_FINDINGS}\n@MARKER@")), "0 personas finished")

    def test_helper_agent_does_not_count_as_a_persona(self, run_action):
        helper = persona(3, prompt="Look up the callers of f().")
        out = run_action(persona(1) + persona(2) + helper + result(f"{NO_FINDINGS}\n@MARKER@"))
        assert_refused(out, "2 personas finished")

    @pytest.mark.parametrize("hangs", ["in the group", "detached"])
    def test_review_over_the_time_limit(self, run_action, hangs):
        """Refused even when the report was already out: the run never ended.

        A detached tool process survives the kill and still holds stdout open.
        """
        started = time.monotonic()
        out = run_action(THREE_DONE + result(f"{NO_FINDINGS}\n@MARKER@"), hangs=hangs)
        assert time.monotonic() - started < 15
        assert_refused(out, "time limit")
        assert out.posted == []

    def test_cut_helper_agent_refuses_too(self, run_action):
        helper = persona(4, "stopped", prompt="Look up the callers of f().")
        out = run_action(THREE_DONE + helper + result(f"{NO_FINDINGS}\n@MARKER@"))
        assert_refused(out, "1 of 4 subagents")

    @pytest.mark.parametrize("author", ["renovate-fan", "mega-renovate[bot]", "renovate"])
    def test_only_renovate_itself_takes_the_dependency_path(self, run_action, author):
        """That path needs no persona, so a similar name must not reach it."""
        out = run_action(result("Compatible\n@MARKER@"), author=author)
        assert_refused(out, "0 personas finished")

    def test_persona_known_by_the_skill_it_runs(self, run_action):
        """The lead may paraphrase the instruction; the persona still runs the skill."""
        third = persona(3, prompt="You are the security expert.")
        third.insert(1, {
            "type": "assistant",
            "parent_tool_use_id": "toolu_3",
            "message": {"type": "message", "content": [
                {"type": "tool_use", "id": "toolu_n", "name": "Skill",
                 "input": {"skill": "code-review-persona"}}
            ]},
        })
        out = run_action(persona(1) + persona(2) + third + result(f"{NO_FINDINGS}\n@MARKER@"))
        assert [r["event"] for r in out.reviews] == ["APPROVE"]

    def test_quoted_checkbox_is_not_a_report(self, run_action):
        out = run_action(THREE_DONE + result("The format is:\n- [ ] example\n@MARKER@"))
        assert_refused(out, "neither a finding nor")

    def test_empty_report(self, run_action):
        assert_refused(run_action(THREE_DONE + result("@MARKER@")), "neither a finding nor")

    def test_missing_result(self, run_action):
        assert_refused(run_action(THREE_DONE), "no result")

    def test_error_result(self, run_action):
        out = run_action(THREE_DONE + result("API Error: 529\n@MARKER@", is_error=True))
        assert_refused(out, "API Error: 529")

    def test_nonzero_exit(self, run_action):
        out = run_action(THREE_DONE + result(f"{NO_FINDINGS}\n@MARKER@"), exit_code=3)
        assert_refused(out, "exited with code 3")

    def test_report_that_could_not_be_posted(self, run_action):
        out = run_action(THREE_DONE + result(f"{NO_FINDINGS}\n@MARKER@"), post_fails=True)
        assert_refused(out, "could not be posted")


class TestFinishedReview:
    def test_without_findings_is_approved_on_the_reviewed_commit(self, run_action):
        out = run_action(THREE_DONE + result(f"{NO_FINDINGS}\n\n@MARKER@"))
        assert not out.red, out.log
        assert [(r["event"], r["commit_id"]) for r in out.reviews] == [("APPROVE", run_action.head)]

    def test_with_blocking_findings_requests_changes(self, run_action):
        out = run_action(
            THREE_DONE + result(f"{FINDING}\n\n@MARKER@"),
            triage="Data loss.\nVERDICT: CHANGES_REQUESTED",
        )
        assert not out.red, out.log
        assert [r["event"] for r in out.reviews] == ["REQUEST_CHANGES"]
        assert FINDING in out.triaged

    def test_marker_is_not_published(self, run_action):
        out = run_action(THREE_DONE + result(f"{FINDING}\n\n@MARKER@"))
        assert len(out.posted) == 1
        assert FINDING in out.posted[0][-1]
        assert "REVIEW-COMPLETE" not in out.posted[0][-1]

    def test_failed_persona_that_was_replaced(self, run_action):
        out = run_action(
            persona(1) + persona(2) + persona(3, "failed") + persona(4)
            + result(f"{NO_FINDINGS}\n@MARKER@")
        )
        assert [r["event"] for r in out.reviews] == ["APPROVE"]

    def test_dependency_review_needs_no_personas(self, run_action):
        out = run_action(result("### Renovate\n\nCompatible\n\n@MARKER@"), author="renovate[bot]")
        assert [r["event"] for r in out.reviews] == ["APPROVE"]


class TestVerdictIsBoundToTheReview:
    def test_inconclusive_triage_is_red(self, run_action):
        out = run_action(THREE_DONE + result(f"{NO_FINDINGS}\n@MARKER@"), triage="Hard to say.")
        assert out.red
        assert out.reviews == []
        assert "::error" in out.log

    def test_report_stays_in_the_runner_directory_of_the_job(self, run_action, tmp_path):
        run_action(THREE_DONE + result(f"{FINDING}\n@MARKER@"))
        assert FINDING in (tmp_path / "bf-review-report.md").read_text()

    def test_no_approval_when_the_head_moved(self, run_action):
        out = run_action(THREE_DONE + result(f"{NO_FINDINGS}\n@MARKER@"), pr_head="f" * 40)
        assert out.red
        assert out.reviews == []
        assert "::error" in out.log

    def test_action_keeps_the_personas_in_the_foreground(self):
        """The CLI stops background subagents 600 s after the lead goes idle."""
        action = (ROOT / "action.yml").read_text()
        review_step = action.split("- name: Run Code Review")[1].split("- name:")[0]
        assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS: '1'" in review_step

    def test_action_lets_a_failed_triage_fail_the_job(self):
        action = (ROOT / "action.yml").read_text()
        verdict_step = action.split("- name: Triage findings into a verdict")[1].split("- name:")[0]
        assert "continue-on-error" not in verdict_step

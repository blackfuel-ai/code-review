#!/usr/bin/env python3
"""Submit the verdict as a formal PR review of the commit that was reviewed.

Required env:
    GH_TOKEN      Token that submits the review
    GITHUB_REPOSITORY  owner/repo
    PR_NUMBER     Pull request number
    VERDICT       "approved" or "changes_requested"
    REVIEWED_SHA  Commit run_review.py reviewed

Optional env:
    RATIONALE     Explanation shown in the review body
"""

import os
import subprocess
import sys
import tempfile

EVENTS = {
    "approved": ("APPROVE", "Code review passed."),
    "changes_requested": ("REQUEST_CHANGES", "Code review requested changes."),
}


def main() -> None:
    pull = f"repos/{os.environ['GITHUB_REPOSITORY']}/pulls/{os.environ['PR_NUMBER']}"
    reviewed_sha = os.environ["REVIEWED_SHA"]
    event, headline = EVENTS[os.environ["VERDICT"]]

    if event == "APPROVE":
        # An approval can count for a later head than the one it names, so it is
        # only submitted while the reviewed commit is still the head.
        head_sha = subprocess.run(
            ["gh", "api", pull, "--jq", ".head.sha"], capture_output=True, text=True, check=True
        ).stdout.strip()
        if head_sha != reviewed_sha:
            print(
                f"::error title=Not approved::The review covers {reviewed_sha[:10]}, "
                f"and the pull request is now at {head_sha[:10]}."
            )
            sys.exit(1)

    with tempfile.NamedTemporaryFile("w", suffix=".md") as body:
        body.write("\n\n".join(filter(None, [headline, os.environ.get("RATIONALE", "")])))
        body.flush()
        subprocess.run(
            [
                "gh", "api", f"{pull}/reviews",
                "-f", f"event={event}",
                "-f", f"commit_id={reviewed_sha}",
                "-F", f"body=@{body.name}",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )


if __name__ == "__main__":
    main()

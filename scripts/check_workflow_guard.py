#!/usr/bin/env python3
"""Assert the shape of the GitHub Actions workflows, and prove the check can fail.

The property defended here: **the workflows cannot report success while having
built nothing, or publish an image that did not pass the gate.** These breaks
leave every job green:

* CI that never fires on `main` (a trigger copied from a `master` repository,
  a path filter, a dropped branch list), so nothing is built or checked.
* A job or a critical step gated off with `if:` or made non-fatal with
  `continue-on-error:`, so it reports success without running.
* CI that logs in to a registry or pushes. Images are published only by the
  Release workflow, only from a `v*` tag.
* A release that publishes before the scans, or whose ancestry check says
  `master`. The default branch is `main`, so a `master` guard never matches.

Naming faults one at a time does not terminate, so the job headers and triggers
are pinned by value: the workflows may carry what they carry today and nothing
else, and anything new is a failure until a person has read it.

Edits whose effect is a red run are out of scope: a failing job is reported by
the CI status itself. Only silent breaks belong here.

Every run also breaks the workflows on purpose, one property at a time, and
requires each break to be rejected. A check that has never failed is a
hypothesis.

PyYAML follows YAML 1.1, so the bare key `on:` parses as the boolean `True`.
`document["on"]` raises KeyError and `document.get("on", {})` returns an empty
mapping and passes. Read the `True` key.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from typing import Any, Final

import yaml

REPO_ROOT: Final = Path(__file__).resolve().parent.parent
WORKFLOWS: Final = REPO_ROOT / ".github" / "workflows"
CI: Final = "ci.yml"
RELEASE: Final = "release.yml"
ADVISORIES: Final = "advisories.yml"

DEFAULT_BRANCH: Final = "main"

EXPECTED_TRIGGERS: Final[dict[str, Any]] = {
    CI: {
        "push": {"branches": ["**"], "tags-ignore": ["v*"]},
        "pull_request": None,
    },
    RELEASE: {"push": {"tags": ["v*"]}},
    ADVISORIES: {
        "schedule": [{"cron": "37 1 * * *"}],
        "workflow_dispatch": None,
    },
}

EXPECTED_PERMISSIONS: Final = {"contents": "read"}

# Everything outside `steps:` decides whether a job is scheduled, how many
# instances run, and whether its failure counts.
EXPECTED_JOB_HEADERS: Final[dict[str, dict[str, Any]]] = {
    CI: {
        "python": {"runs-on": "ubuntu-24.04"},
        "container": {"runs-on": "ubuntu-24.04", "needs": "python"},
    },
    RELEASE: {
        "release": {
            "runs-on": "ubuntu-24.04",
            "permissions": {
                "contents": "write",
                "id-token": "write",
                "packages": "write",
            },
        },
    },
    ADVISORIES: {"advisories": {"runs-on": "ubuntu-24.04"}},
}

# Steps that must exist. A rename is a failure here rather than a silent drop.
REQUIRED_STEPS: Final[dict[str, dict[str, tuple[str, ...]]]] = {
    CI: {
        "python": (
            "Sync dependencies",
            "Audit locked dependencies",
            "ruff",
            "mypy",
            "pytest",
            "workflow guard",
        ),
        "container": (
            "Build image",
            "Scan container",
            "Image gate",
            "Scan configuration",
        ),
    },
    RELEASE: {
        "release": (
            "Verify tag matches pyproject version",
            "Refuse a tag that is not an ancestor of main",
            "Scan built image before publishing",
            "Bind the scan to the built image",
            "Publish the scanned image",
        ),
    },
    ADVISORIES: {"advisories": ("Audit locked dependencies",)},
}

# In release.yml, every gate must run before the first publishing step.
RELEASE_GATES: Final = (
    "Verify tag matches pyproject version",
    "Refuse a tag that is not an ancestor of main",
    "Scan built image before publishing",
    "Bind the scan to the built image",
)
RELEASE_FIRST_PUBLISH: Final = "Publish the scanned image"

# Strings that mean "this workflow writes to a registry". Only release.yml may
# carry them.
PUBLISHING_MARKERS: Final = (
    "docker/login-action",
    "regctl image copy",
    "push: true",
    "cache-to",
    "--export-cache",
    "cosign sign",
    "gh release",
    "pypi",
)


def load(path: Path) -> dict[Any, Any]:
    document = yaml.safe_load(path.read_text())
    if not isinstance(document, dict):
        raise ValueError(f"{path.name}: not a mapping")
    return document


def triggers(document: dict[Any, Any]) -> object:
    return document.get(True, document.get("on"))


def check(workflows: Path = WORKFLOWS) -> list[str]:
    """Return every violation. Empty means the workflows have the shape required."""
    failures: list[str] = []
    for name in (CI, RELEASE, ADVISORIES):
        path = workflows / name
        if not path.is_file():
            failures.append(f"{name}: missing")
            continue
        text = path.read_text()
        document = load(path)

        if triggers(document) != EXPECTED_TRIGGERS[name]:
            failures.append(
                f"{name}: triggers are {triggers(document)!r}, expected "
                f"{EXPECTED_TRIGGERS[name]!r}. Trigger filters decide whether the "
                "workflow runs at all; read a new one, then widen this or write "
                "the check."
            )
        if document.get("permissions") != EXPECTED_PERMISSIONS:
            failures.append(
                f"{name}: workflow permissions are {document.get('permissions')!r}, "
                f"expected {EXPECTED_PERMISSIONS!r}. Write access is job-scoped, "
                "and only in release.yml."
            )
        if "refs/heads/master" in text or "origin/master" in text:
            failures.append(
                f"{name}: refers to `master`. This repository's default branch is "
                f"{DEFAULT_BRANCH}, so that guard never matches."
            )
        if name != RELEASE:
            for marker in PUBLISHING_MARKERS:
                if marker in text:
                    failures.append(
                        f"{name}: carries {marker!r}. Only release.yml publishes, "
                        "and only from a `v*` tag."
                    )

        jobs = document.get("jobs")
        if not isinstance(jobs, dict):
            failures.append(f"{name}: no jobs")
            continue
        if set(jobs) != set(EXPECTED_JOB_HEADERS[name]):
            failures.append(
                f"{name}: jobs are {sorted(jobs)!r}, expected "
                f"{sorted(EXPECTED_JOB_HEADERS[name])!r}"
            )
        for job_name, expected in EXPECTED_JOB_HEADERS[name].items():
            job = jobs.get(job_name)
            if not isinstance(job, dict):
                continue
            header = {key: value for key, value in job.items() if key != "steps"}
            if header != expected:
                failures.append(
                    f"{name}: job `{job_name}` header is {header!r}, expected "
                    f"{expected!r}. A job-level `if:`, `strategy:`, "
                    "`continue-on-error:` or unknown `needs:`/`runs-on:` makes a "
                    "job report success without running."
                )
            steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
            for step in steps:
                for key in ("if", "continue-on-error"):
                    if key in step:
                        failures.append(
                            f"{name}: step {step.get('name') or step.get('uses')!r} "
                            f"in `{job_name}` carries `{key}: {step[key]!r}`. No step "
                            "in these workflows may be skipped or made non-fatal."
                        )
            names = [s.get("name") for s in steps]
            for required in REQUIRED_STEPS[name].get(job_name, ()):
                if required not in names:
                    failures.append(
                        f"{name}: job `{job_name}` has no step named {required!r}. "
                        "If it was renamed, rename it here too rather than "
                        "deleting this check."
                    )
            if name == CI and job_name == "container":
                build = next((s for s in steps if s.get("name") == "Build image"), {})
                if (build.get("with") or {}).get("load") is not True:
                    failures.append(
                        f"{name}: `Build image` does not `load: true`, so the scans "
                        "have no local image to read."
                    )
            if name == RELEASE and job_name == "release":
                if RELEASE_FIRST_PUBLISH in names:
                    publish_at = names.index(RELEASE_FIRST_PUBLISH)
                    for gate in RELEASE_GATES:
                        if gate in names and names.index(gate) > publish_at:
                            failures.append(
                                f"{name}: {gate!r} runs after "
                                f"{RELEASE_FIRST_PUBLISH!r}, so an image that "
                                "fails it is already public."
                            )
                if "origin/main" not in text:
                    failures.append(
                        f"{name}: no ancestry check against origin/main."
                    )
    return failures


# Deliberately broken workflows: (file, description, anchor, replacement).
# Each leaves the YAML valid and must be rejected.
BROKEN: Final[tuple[tuple[str, str, str, str], ...]] = (
    (CI, "push trigger narrowed to a `master` that does not exist",
     'branches: ["**"]', "branches: [master]"),
    (CI, "path filter suppressing every push",
     '    tags-ignore: ["v*"]\n', '    tags-ignore: ["v*"]\n    paths-ignore: ["**"]\n'),
    (CI, "container job gated off",
     "  container:\n    runs-on:", "  container:\n    if: false\n    runs-on:"),
    (CI, "container job waiting on a job that does not exist",
     "    needs: python\n", "    needs: nonexistent\n"),
    (CI, "container job pinned to a runner label nobody has",
     "  container:\n    runs-on: ubuntu-24.04\n",
     "  container:\n    runs-on: ubuntu-24.04-nonexistent\n"),
    (CI, "image gate made non-fatal",
     "      - name: Image gate\n",
     "      - name: Image gate\n        continue-on-error: true\n"),
    (CI, "the guard step itself gated off",
     "      - name: workflow guard\n", "      - name: workflow guard\n        if: false\n"),
    (CI, "CI pushing the image",
     "          load: true\n", "          load: true\n          push: true\n"),
    (CI, "CI writing a registry layer cache",
     "          load: true\n",
     "          load: true\n          cache-to: type=registry,ref=example.invalid/cache\n"),
    (CI, "workflow-wide write permission",
     "permissions:\n  contents: read\n", "permissions:\n  contents: write\n"),
    (RELEASE, "release triggered by branch pushes",
     '    tags: ["v*"]\n', '    tags: ["v*"]\n    branches: [main]\n'),
    (RELEASE, "ancestry check against `master`",
     "+refs/heads/main:refs/remotes/origin/main",
     "+refs/heads/master:refs/remotes/origin/master"),
    (RELEASE, "image gate skipped",
     "      - name: Bind the scan to the built image\n",
     "      - name: Bind the scan to the built image\n        if: false\n"),
    (RELEASE, "Trivy gate removed by rename",
     "      - name: Scan built image before publishing\n",
     "      - name: Scan built image\n"),
    (ADVISORIES, "advisory workflow logging in to a registry",
     "      - name: Audit locked dependencies\n",
     "      - uses: docker/login-action@0000000000000000000000000000000000000000\n"
     "      - name: Audit locked dependencies\n"),
)


def self_test(workflows: Path, tmp: Path) -> list[str]:
    failures: list[str] = []
    for index, (name, description, old, new) in enumerate(BROKEN):
        text = (workflows / name).read_text()
        if old not in text:
            failures.append(
                f"self-test {description!r}: anchor {old!r} not found in {name}. "
                "The workflow changed shape; update this harness rather than "
                "deleting the case."
            )
            continue
        broken = tmp / f"broken-{index}"
        broken.mkdir()
        for other in (CI, RELEASE, ADVISORIES):
            (broken / other).write_text((workflows / other).read_text())
        (broken / name).write_text(text.replace(old, new, 1))
        caught = check(broken)
        if not caught:
            failures.append(
                f"self-test {description!r}: accepted a workflow it must reject."
            )
        else:
            print(f"  self-test rejected: {description}")
            print(f"      {caught[0].splitlines()[0]}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workflows", type=Path, default=WORKFLOWS, help="workflow directory"
    )
    parser.add_argument(
        "--no-self-test",
        action="store_true",
        help="skip the deliberately broken variants (not for CI)",
    )
    args = parser.parse_args()

    print(f"workflow guard: {args.workflows}")
    failures = check(args.workflows)
    if not args.no_self_test:
        print("self-test (breaking the workflows on purpose):")
        with tempfile.TemporaryDirectory() as raw_tmp:
            failures += self_test(args.workflows, Path(raw_tmp))

    if failures:
        sys.stdout.flush()
        print("\nFAIL", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1

    print("\nOK: CI never publishes; release gates run before publishing; main")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

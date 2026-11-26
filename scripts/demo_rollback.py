#!/usr/bin/env python3
"""End-to-end release-rollback demonstration.

This script is intentionally standard-library-only.  It drives the real HTTP
API, reports simulated CI success, then uses local ``git branch -f release``
to model cutting/moving the release branch.  Run it either:

* inside Docker Compose (recommended; git writes happen in the container):

    docker compose up --build -d
    docker compose exec merge-queue \\
      python /app/scripts/demo_rollback.py \\
      --base-url http://127.0.0.1:8000 --repo /data/repo

* or directly from the host against a local uvicorn:

    python3 scripts/demo_rollback.py --base-url http://127.0.0.1:8000 \\
      --repo ./sample-repo

For a repeatable clean Docker run:

    docker compose down -v
    scripts/create_sample_repo.sh ./sample-repo
    docker compose up --build -d
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def http_call(base_url: str, method: str, path: str, body: dict | None = None):
    url = base_url.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    curl = f"curl -sS -X {method} {url}"
    if body is not None:
        curl += f" -H 'Content-Type: application/json' -d '{json.dumps(body)}'"
    print(f"\n$ {curl}")

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        status = exc.code
        payload = json.loads(exc.read().decode("utf-8"))

    print(f"<- HTTP {status}\n{json.dumps(payload, indent=2, ensure_ascii=False)}")
    return status, payload


def wait_for_health(base_url: str, timeout_s: float = 30.0) -> dict[str, Any]:
    deadline = time.time() + timeout_s
    last: Any = None
    while time.time() < deadline:
        try:
            status, payload = http_call(base_url, "GET", "/health")
            if status == 200 and payload.get("repo_ready"):
                return payload
            last = payload
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(0.5)
    raise SystemExit(f"service at {base_url} is not ready: {last}")


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise SystemExit(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def git_sha(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()


def exists_at(repo: Path, rev: str, path: str) -> bool:
    return git(repo, "cat-file", "-e", f"{rev}:{path}", check=False).returncode == 0


def set_release(repo: Path, sha: str) -> str:
    # Models the release cut / moving the disposable sample release branch.
    git(repo, "branch", "-f", "release", sha)
    current = git_sha(repo, "refs/heads/release")
    print(f"\n>> sample release branch now points at {current}")
    return current


def land_via_queue(base_url: str, repo: Path, shas: list[str]) -> dict[str, str]:
    for sha in shas:
        status, payload = http_call(base_url, "POST", "/enqueue", {"sha": sha})
        if status not in (200, 201):
            raise SystemExit(f"enqueue failed for {sha}: {payload}")

    _, tasks_payload = http_call(base_url, "GET", "/ci/tasks?pending=true")
    tasks = {task["position"]: task for task in tasks_payload["tasks"]}
    if 1 not in tasks:
        raise SystemExit("no head CI task was created")

    # Independent demo changes: report the speculative follower first, then head.
    if 2 in tasks:
        http_call(
            base_url,
            "POST",
            "/ci/report",
            {
                "test_id": tasks[2]["test_id"],
                "candidate_sha": tasks[2]["candidate_sha"],
                "result": "success",
                "note": "rollback demo follower green",
            },
        )
    http_call(
        base_url,
        "POST",
        "/ci/report",
        {
            "test_id": tasks[1]["test_id"],
            "candidate_sha": tasks[1]["candidate_sha"],
            "result": "success",
            "note": "rollback demo head green",
        },
    )

    _, queue = http_call(base_url, "GET", "/queue")
    by_submitted_sha = {
        entry["submitted_sha"]: entry["entry_id"] for entry in queue["history"]
    }
    result = {sha: by_submitted_sha.get(sha, "?") for sha in shas}
    main_sha = queue["main_sha"]
    print(f"\n>> queue landed {result}; main={main_sha}")
    return result


def scenario_selective(base_url: str, repo: Path) -> None:
    print("\n########## ROLLBACK DEMO 1: remove one, retain the other ##########")
    sha_one = git_sha(repo, "feature-rollback-one")
    sha_two = git_sha(repo, "feature-rollback-two")
    entry_ids = land_via_queue(base_url, repo, [sha_one, sha_two])

    main_sha = git_sha(repo, "refs/heads/main")
    seen_sha = set_release(repo, main_sha)
    entry_one = entry_ids[sha_one]

    status, payload = http_call(
        base_url,
        "POST",
        "/rollback",
        {"release_sha": seen_sha, "entry_ids": [entry_one]},
    )
    assert status == 200, payload
    new_sha = payload["new_release_sha"]

    assert git_sha(repo, "refs/heads/release") == new_sha
    assert git_sha(repo, "refs/heads/main") == main_sha
    assert not exists_at(repo, new_sha, "src/rollback_one.js"), "selected file must vanish"
    assert exists_at(repo, new_sha, "src/rollback_two.js"), "unselected file must remain"
    assert exists_at(repo, main_sha, "src/rollback_one.js"), "main must be unchanged"
    print(">> OK: release removes rollback-one only; rollback-two and main remain.")


def scenario_conflict(base_url: str, repo: Path) -> None:
    print("\n########## ROLLBACK DEMO 2: conflict does not advance release ##########")
    sha_bad = git_sha(repo, "feature-rollback-bad")
    sha_follow = git_sha(repo, "feature-rollback-followup")
    entry_ids = land_via_queue(base_url, repo, [sha_bad, sha_follow])

    main_sha = git_sha(repo, "refs/heads/main")
    seen_sha = set_release(repo, main_sha)
    bad_id = entry_ids[sha_bad]
    follow_id = entry_ids[sha_follow]

    status, payload = http_call(
        base_url,
        "POST",
        "/rollback",
        {"release_sha": seen_sha, "entry_ids": [bad_id]},
    )
    assert status == 409, payload
    detail = payload["detail"]
    assert detail["code"] == "rollback_conflict"
    assert "src/rollback_conflict.txt" in detail["conflict_files"]
    assert git_sha(repo, "refs/heads/release") == seen_sha
    print(">> OK: conflict returned src/rollback_conflict.txt; release stayed put.")

    # Undoing both in reverse landing order is clean and creates one commit.
    status, payload = http_call(
        base_url,
        "POST",
        "/rollback",
        {
            "release_sha": seen_sha,
            "entry_ids": [bad_id, follow_id],
        },
    )
    assert status == 200, payload
    new_sha = payload["new_release_sha"]
    assert git_sha(repo, "refs/heads/release") == new_sha
    assert not exists_at(repo, new_sha, "src/rollback_conflict.txt")
    print(">> OK: reverse-order batch succeeded and advanced release once.")

    # Replaying the old seen SHA now hits the optimistic concurrency guard.
    status, payload = http_call(
        base_url,
        "POST",
        "/rollback",
        {"release_sha": seen_sha, "entry_ids": [bad_id]},
    )
    assert status == 409, payload
    assert payload["detail"]["code"] == "release_changed"
    assert payload["detail"]["current_release_sha"] == new_sha
    print(">> OK: stale release SHA asks caller to retry on the new version.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--repo", type=Path, default=Path("./sample-repo"))
    parser.add_argument(
        "--scenario", choices=["selective", "conflict", "all"], default="all"
    )
    args = parser.parse_args()
    repo = args.repo.resolve()

    health = wait_for_health(args.base_url)
    print(f">> health: {json.dumps(health, ensure_ascii=False)}")
    if args.scenario in ("selective", "all"):
        scenario_selective(args.base_url, repo)
    if args.scenario in ("conflict", "all"):
        scenario_conflict(args.base_url, repo)
    print("\nROLLBACK DEMO COMPLETED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

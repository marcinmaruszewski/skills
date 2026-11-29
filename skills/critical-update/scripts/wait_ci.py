#!/usr/bin/env python3
"""Wait for a GitLab pipeline or a GitHub Actions run, or for named jobs in it, to reach a final state.

Usage:
  wait_ci.py gitlab <group/project> <pipeline-id> [JOB ...] [--play JOB]
  wait_ci.py gitlab <group/project> --sha <commit> [--ref REF] [JOB ...] [--play JOB]
  wait_ci.py github <owner/repo> <run-id> [JOB ...]
  wait_ci.py github <owner/repo> --sha <commit> [--ref BRANCH] [--workflow NAME] [JOB ...]

JOB is a job name or id. Without JOBs it waits for the whole pipeline or run. A pipeline that stops at
a manual job (GitLab) or an environment approval (GitHub) counts as finished, with exit status 3.
--sha waits for the pipeline or run of that commit to appear, e.g. right after a merge or a tag push.
A branch and a tag on one commit each get a pipeline: --ref (branch or tag) picks one.
--play JOB (GitLab only) plays that manual job first, then waits. It changes state: run it only
after the user approved that job.

Options: --hostname H (self-hosted host, passed to glab/gh), --interval S (poll, default 20),
--heartbeat S (progress line while nothing changes, default 30), --timeout S (default 3600),
--max-errors N (consecutive failed API calls before giving up, default 10).

Output: one line per status change and a heartbeat with done/total, elapsed time, the typical duration
of each running job (from the last successful run) and an estimated finish time; then a summary.
Exit status: 0 success, 1 failed/canceled/skipped, 2 error or timeout, 3 waiting for a manual action.
Uses the glab or gh CLI and its login; stdlib only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
import time
import urllib.parse
from typing import Any, ClassVar

FINAL = {"success", "failed", "canceled", "skipped", "manual"}
EXIT = {"success": 0, "failed": 1, "canceled": 1, "skipped": 1, "manual": 3}
WORST = ["success", "manual", "skipped", "canceled", "failed"]  # the summary state of several jobs is the worst one


class ApiError(Exception):
    pass


class Usage(Exception):
    """A mistake in the request that retrying cannot fix."""


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_time(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    seconds = int(max(seconds, 0))
    return f"{seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def clock(moment: dt.datetime) -> str:
    return moment.astimezone().strftime("%H:%M:%S")


class Job:
    """One job; `state` is normalised for the logic, `raw` is the host's own status for display."""

    def __init__(self, ident: int, name: str, state: str, raw: str, started: dt.datetime | None,
                 finished: dt.datetime | None):
        self.id, self.name, self.state, self.raw = ident, name, state, raw
        self.started, self.finished = started, finished

    def elapsed(self) -> float | None:
        if not self.started:
            return None
        return ((self.finished or now()) - self.started).total_seconds()


class Ci:
    """Common shape of a CI host: the CLI it calls and how it maps states."""

    cli = ""

    def __init__(self, repo: str, hostname: str | None):
        self.repo, self.hostname = repo, hostname

    def api(self, path: str, method: str = "GET") -> Any:
        cmd = [self.cli, "api"]
        if self.hostname:
            cmd += ["--hostname", self.hostname]
        if method != "GET":
            cmd += ["-X", method]
        cmd.append(path)
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ApiError(f"{self.cli}: {exc}") from exc
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            if "401" in detail or "No token found" in detail:
                login = f"{self.cli} auth login" + (f" --hostname {self.hostname}" if self.hostname else "")
                raise Usage(f"{self.cli} is not logged in to this host: run `{login}`")
            raise ApiError(f"{self.cli} api {path}: {detail[:200]}")
        try:
            return json.loads(res.stdout or "null")
        except json.JSONDecodeError as exc:
            raise ApiError(f"{self.cli} api {path}: invalid JSON") from exc

    def find(self, sha: str, ref: str | None, workflow: str | None) -> int | None:
        raise NotImplementedError

    def top(self, ident: int) -> tuple[str, str]:
        raise NotImplementedError

    def jobs(self, ident: int) -> list[Job]:
        raise NotImplementedError

    def typical(self, ident: int) -> dict[str, float]:
        raise NotImplementedError

    def play(self, job: Job) -> None:
        raise NotImplementedError


class GitLab(Ci):
    cli = "glab"
    STATES: ClassVar[dict[str, str]] = {
        "success": "success", "failed": "failed", "canceled": "canceled", "canceling": "running",
        "skipped": "skipped", "manual": "manual",
    }

    def __init__(self, repo: str, hostname: str | None):
        super().__init__(repo, hostname)
        self.base = f"projects/{urllib.parse.quote(repo, safe='')}"

    def state(self, raw: str) -> str:
        return self.STATES.get(raw, "running")

    def find(self, sha: str, ref: str | None, workflow: str | None) -> int | None:
        query = f"sha={sha}" + (f"&ref={urllib.parse.quote(ref, safe='')}" if ref else "")
        data = self.api(f"{self.base}/pipelines?{query}&per_page=20&order_by=id&sort=desc")
        if not data:
            return None
        refs = sorted({p["ref"] for p in data})
        if len(refs) > 1:
            raise Usage(f"pipelines on several refs for {sha[:12]}: {', '.join(refs)}; pick one with --ref")
        return int(data[0]["id"])

    def top(self, ident: int) -> tuple[str, str]:
        data = self.api(f"{self.base}/pipelines/{ident}")
        return self.state(data["status"]), data.get("web_url", "")

    def jobs(self, ident: int) -> list[Job]:
        found = []
        for kind in ("jobs", "bridges"):
            for j in self.api(f"{self.base}/pipelines/{ident}/{kind}?per_page=100"):
                found.append(Job(j["id"], j["name"], self.state(j["status"]), j["status"],
                                 parse_time(j.get("started_at")), parse_time(j.get("finished_at"))))
        return found

    def typical(self, ident: int) -> dict[str, float]:
        out: dict[str, float] = {}
        for j in self.api(f"{self.base}/jobs?scope[]=success&per_page=100"):
            if j.get("duration") and j["name"] not in out:
                out[j["name"]] = float(j["duration"])
        return out

    def play(self, job: Job) -> None:
        self.api(f"{self.base}/jobs/{job.id}/play", method="POST")


class GitHub(Ci):
    cli = "gh"

    def state(self, status: str, conclusion: str | None) -> str:
        if status == "waiting":
            return "manual"
        if status != "completed":
            return "running"
        return {
            "success": "success", "neutral": "success", "skipped": "skipped", "cancelled": "canceled",
            "action_required": "manual",
        }.get(conclusion or "", "failed")

    def find(self, sha: str, ref: str | None, workflow: str | None) -> int | None:
        runs = self.api(f"repos/{self.repo}/actions/runs?head_sha={sha}&per_page=50")["workflow_runs"]
        if ref:
            runs = [r for r in runs if r.get("head_branch") == ref]
        if workflow:
            runs = [r for r in runs if workflow in (r.get("name"), r.get("path", "").rsplit("/", 1)[-1])]
        names = sorted({r.get("name") for r in runs})
        if len(names) > 1:
            raise Usage(f"several workflows ran for {sha[:12]}: {', '.join(names)}; pick one with --workflow")
        return max((r["id"] for r in runs), default=None)

    def top(self, ident: int) -> tuple[str, str]:
        data = self.api(f"repos/{self.repo}/actions/runs/{ident}")
        return self.state(data["status"], data.get("conclusion")), data.get("html_url", "")

    def jobs(self, ident: int) -> list[Job]:
        data = self.api(f"repos/{self.repo}/actions/runs/{ident}/jobs?per_page=100")
        return [Job(j["id"], j["name"], self.state(j["status"], j.get("conclusion")), j.get("conclusion") or j["status"],
                    parse_time(j.get("started_at")), parse_time(j.get("completed_at"))) for j in data["jobs"]]

    def typical(self, ident: int) -> dict[str, float]:
        run = self.api(f"repos/{self.repo}/actions/runs/{ident}")
        prev = self.api(f"repos/{self.repo}/actions/workflows/{run['workflow_id']}/runs?status=success&per_page=1")
        if not prev["workflow_runs"]:
            return {}
        return {j.name: e for j in self.jobs(prev["workflow_runs"][0]["id"]) if (e := j.elapsed())}

    def play(self, job: Job) -> None:
        raise Usage("--play is GitLab only; on GitHub use `gh workflow run` or approve the environment")


def pick(jobs: list[Job], wanted: list[str]) -> list[Job]:
    """The newest job per wanted name or id; an unknown name is an error."""
    picked = []
    for want in wanted:
        match = [j for j in jobs if str(j.id) == want or j.name == want]
        if not match:
            raise Usage(f"no job named {want!r}; jobs: {', '.join(sorted({j.name for j in jobs}))}")
        picked.append(max(match, key=lambda j: j.id))
    return picked


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("host", nargs="?")
    ap.add_argument("repo", nargs="?")
    ap.add_argument("target", nargs="*")
    ap.add_argument("--sha")
    ap.add_argument("--ref")
    ap.add_argument("--workflow")
    ap.add_argument("--play")
    ap.add_argument("--hostname")
    ap.add_argument("--interval", type=float, default=20)
    ap.add_argument("--heartbeat", type=float, default=30)
    ap.add_argument("--timeout", type=float, default=3600)
    ap.add_argument("--max-errors", type=int, default=10)
    ap.add_argument("-h", "--help", action="store_true")
    args = ap.parse_args(argv)
    if args.help or args.host not in ("gitlab", "github") or not args.repo:
        print(__doc__.strip())
        return 0 if args.help else 2
    ci: Ci = (GitLab if args.host == "gitlab" else GitHub)(args.repo, args.hostname)
    target = list(args.target)
    ident: int | None = None
    if not args.sha:
        if not target or not target[0].isdigit():
            print("error: give a pipeline/run id or --sha")
            return 2
        ident = int(target.pop(0))
    wanted = target

    start = now()
    deadline = time.monotonic() + args.timeout
    errors = 0
    last_beat = 0.0
    seen: dict[int, str] = {}
    typical: dict[str, float] | None = None
    played = False
    url = ""

    def log(msg: str) -> None:
        print(f"[{clock(now())} +{fmt_duration((now() - start).total_seconds())}] {msg}", flush=True)

    while True:
        if time.monotonic() > deadline:
            log(f"timeout after {fmt_duration(args.timeout)}; last states: "
                + ", ".join(f"{n}={s}" for n, s in seen.items()))
            return 2
        try:
            if ident is None:
                ident = ci.find(args.sha, args.ref, args.workflow)
                if ident is None:
                    if time.monotonic() - last_beat >= args.heartbeat:
                        log(f"waiting for a pipeline/run of {args.sha[:12]} to appear")
                        last_beat = time.monotonic()
                    time.sleep(args.interval)
                    continue
                log(f"found pipeline/run {ident}")
            top, url = ci.top(ident)
            jobs = ci.jobs(ident)
            if typical is None:
                try:
                    typical = ci.typical(ident)
                except (ApiError, KeyError, TypeError):
                    typical = {}
            if args.play and not played:
                (job,) = pick(jobs, [args.play])
                if job.state != "manual":
                    raise Usage(f"{job.name} ({job.id}) is {job.state}, not a manual job waiting to be played")
                ci.play(job)
                played = True
                log(f"played {job.name} ({job.id})")
                time.sleep(args.interval)
                continue
            watched = pick(jobs, wanted) if wanted else jobs
            errors = 0
        except Usage as exc:
            log(f"error: {exc}")
            return 2
        except ApiError as exc:
            if not seen and ident is not None and not url:
                # Failing before the first good answer means a wrong project, id or access, not a blip.
                log(f"error: {exc}; check the project path, the id and `{ci.cli} auth status`")
                return 2
            errors += 1
            log(f"API error {errors}/{args.max_errors}: {exc}")
            if errors >= args.max_errors:
                return 2
            time.sleep(args.interval)
            continue
        except (KeyError, TypeError) as exc:
            errors += 1
            log(f"unexpected API response {errors}/{args.max_errors}: {exc!r}")
            if errors >= args.max_errors:
                return 2
            time.sleep(args.interval)
            continue

        for j in watched:
            if seen.get(j.id) != j.raw:
                was = seen.get(j.id)
                log(f"{j.name} ({j.id}): {was + ' -> ' if was else ''}{j.raw}")
                seen[j.id] = j.raw
                last_beat = time.monotonic()

        if wanted:
            # Once the pipeline is final, a job still waiting behind a manual or failed job never starts.
            stuck = "manual" if top == "manual" else "failed"
            done = all(j.state in FINAL for j in watched) or top in FINAL
            final = max((j.state if j.state in FINAL else stuck for j in watched), key=WORST.index)
        else:
            done = top in FINAL
            final = top

        if done:
            log(f"finished: {final} {url}")
            for j in watched:
                print(f"  {j.id}  {j.name:<40} {j.raw:<9} {fmt_duration(j.elapsed()) if j.started else '-'}")
            if final == "manual":
                waiting = [j.name for j in jobs if j.state == "manual"]
                print(f"  waiting for a manual action: {', '.join(waiting) or 'environment approval'}")
            return EXIT[final]

        if time.monotonic() - last_beat >= args.heartbeat:
            active = [j for j in watched if j.state not in FINAL]
            parts = []
            remaining = 0.0
            for j in active:
                typ = (typical or {}).get(j.name)
                if j.started:
                    parts.append(f"{j.name} {j.raw} {fmt_duration(j.elapsed())}"
                                 + (f" (~{fmt_duration(typ)} typical)" if typ else ""))
                if typ:
                    remaining += max(typ - (j.elapsed() or 0), 0)
            eta = f"; est. finish ~{clock(now() + dt.timedelta(seconds=remaining))}" if remaining else ""
            log(f"{len(watched) - len(active)}/{len(watched)} done; " + ("; ".join(parts) or "queued") + eta)
            last_beat = time.monotonic()
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

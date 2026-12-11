#!/usr/bin/env python3
"""Check installed systemd units against infra/systemd (issues #117 / #130, ADR-0065).

For every unit listed in ``infra/systemd/managed-units.json`` it verifies that

- ``systemd-analyze cat-config`` of the installed unit equals the repo's unit
  file plus its repo drop-ins (no extra /etc drop-ins, no edits in /etc),
- WorkingDirectory and the ExecStart programs resolve under
  ``<release_root>/current`` (or an explicit per-unit allowance; an allowed
  interim drop-in is reported as WARN, not FAIL),
- every EnvironmentFile lives under /etc/discord-bot/credentials/,
- a running main process works in the generation ``current`` points at (a
  process left on an older generation keeps it alive and must be restarted
  before that generation can be pruned),

and, host-wide, that no unit file or drop-in still references the retired
working tree (``/home/ubuntu/discord-bot``) and no retired unit is loaded.

With ``--compare-tree DIR`` it also compares the release generation's source
manifest with a checkout (e.g. the kanae-prod fast-lane tree), which answers
"does the release run the same code as kanae-prod HEAD" without git.

Read-only. Standard library only, so it runs with ``python3 -I`` from the
release generation (deploy/cron/unit-drift-check.cron, as root so it can read
/proc/<pid>/cwd of every service). Exit 0 = no FAIL, 1 = drift, 2 = cannot run.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable, Iterable, NamedTuple

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

DEFAULT_MANIFEST = Path(__file__).resolve().parent.parent / "infra" / "systemd" / "managed-units.json"
UNIT_SUFFIXES = (".service", ".timer", ".socket", ".path", ".mount", ".conf")
# Backups kept by the runbook are not loaded by systemd and are ignored here.
BACKUP_MARKERS = (".bak", ".pre-130", ".orig", "~")
NOTIFY_COOLDOWN_S = 24 * 3600


class Finding(NamedTuple):
    level: str  # OK | WARN | FAIL
    subject: str
    message: str

    def line(self) -> str:
        return f"[unit-drift] {self.level} {self.subject}: {self.message}"


def _run(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=60)


def _allowed(value: str, allow: Iterable[str]) -> bool:
    for entry in allow:
        if entry.endswith("/"):
            if value.startswith(entry):
                return True
        elif value == entry:
            return True
    return False


def forbidden_pattern(path: str) -> re.Pattern[str]:
    """Match the path itself or anything below it, but not sibling names.

    ``/home/ubuntu/discord-bot`` must match ``.../discord-bot/.env`` and a bare
    ``.../discord-bot`` but not ``/home/ubuntu/discord-bot-kanae-prod``.
    """
    return re.compile(re.escape(path.rstrip("/")) + r"(?![\w.-])")


def expected_cat_config(unit: str, repo_unit_dir: Path, unit_dir: str) -> str:
    """The cat-config text the repo files would produce once installed."""
    parts = [f"# {unit_dir}/{unit}\n" + (repo_unit_dir / unit).read_text(encoding="utf-8")]
    dropin_dir = repo_unit_dir / f"{unit}.d"
    if dropin_dir.is_dir():
        for conf in sorted(dropin_dir.glob("*.conf")):
            parts.append(f"# {unit_dir}/{unit}.d/{conf.name}\n" + conf.read_text(encoding="utf-8"))
    return "\n".join(parts)


def parse_show(text: str) -> dict[str, str]:
    """``systemctl show`` output; repeated keys (one line per EnvironmentFile
    or ExecStart command) are joined with a space instead of overwritten."""
    props: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key] = f"{props[key]} {value}" if key in props else value
    return props


_EXEC_PATH = re.compile(r"\bpath=([^ ;]+)")
_ENV_FILE = re.compile(r"^(\S+)")


def exec_paths(value: str) -> list[str]:
    """Program paths from a ``systemctl show -p ExecStart`` value."""
    return _EXEC_PATH.findall(value)


def environment_files(value: str) -> list[str]:
    """Paths from ``EnvironmentFiles=/a (ignore_errors=no) /b (...)``."""
    files = []
    for chunk in re.split(r"\)\s*", value):
        match = _ENV_FILE.match(chunk.strip())
        if match:
            files.append(match.group(1))
    return files


def _generation_of(path: str, generations: str) -> str | None:
    if not path.startswith(generations + "/"):
        return None
    return path[len(generations) + 1:].split("/", 1)[0]


class Checker:
    def __init__(self, manifest: dict, *, repo_unit_dir: Path, runner: Runner = _run,
                 release_root: str | None = None, unit_dir: str | None = None,
                 proc_root: str = "/proc"):
        self.manifest = manifest
        self.repo_unit_dir = repo_unit_dir
        self.run = runner
        self.release_root = (release_root or manifest["release_root"]).rstrip("/")
        self.unit_dir = (unit_dir or manifest.get("unit_dir", "/etc/systemd/system")).rstrip("/")
        self.current = f"{self.release_root}/current"
        self.proc_root = proc_root
        self.forbidden_path = manifest.get("forbidden_path", "/home/ubuntu/discord-bot")
        self.forbidden = forbidden_pattern(self.forbidden_path)
        self.credentials_dir = manifest.get("credentials_dir", "/etc/discord-bot/credentials/")
        self.findings: list[Finding] = []

    def add(self, level: str, subject: str, message: str) -> None:
        self.findings.append(Finding(level, subject, message))

    # -- release ---------------------------------------------------------
    def check_release(self) -> str | None:
        link = Path(self.current)
        try:
            target = os.readlink(link)
        except OSError as exc:
            self.add("FAIL", "release", f"{link} is not a symlink ({exc.strerror})")
            return None
        generation = Path(target).name
        info = ""
        try:
            meta = json.loads((link / "release.json").read_text(encoding="utf-8"))
            info = f" created_at={meta.get('created_at', '?')}"
        except (OSError, ValueError):
            info = " (release.json unreadable)"
        self.add("OK", "release", f"current -> {generation[:12]}{info}")
        if not (link / "src" / "infra" / "systemd" / "managed-units.json").is_file():
            self.add("FAIL", "release",
                     "current generation predates ADR-0065 (no infra/systemd/managed-units.json); "
                     "publish a release that contains it before installing these units")
        return generation

    # -- units -----------------------------------------------------------
    def check_unit(self, unit: str, spec: dict, generation: str | None) -> None:
        if not (self.repo_unit_dir / unit).is_file():
            self.add("FAIL", unit, f"listed in the manifest but {self.repo_unit_dir / unit} is missing")
            return
        props = parse_show(self.run([
            "systemctl", "show", unit, "--no-pager", "-p", "LoadState",
            "-p", "WorkingDirectory", "-p", "ExecStart",
            "-p", "EnvironmentFiles", "-p", "MainPID", "-p", "DropInPaths",
        ]).stdout)
        if props.get("LoadState", "not-found") != "loaded":
            self.add("FAIL", unit, f"not installed (LoadState={props.get('LoadState', 'unknown')})")
            return
        result = self.run(["systemd-analyze", "cat-config", f"systemd/system/{unit}"])
        if result.returncode != 0:
            self.add("FAIL", unit, "systemd-analyze cat-config failed")
            return
        expected = expected_cat_config(unit, self.repo_unit_dir, self.unit_dir)
        if result.stdout.rstrip("\n") != expected.rstrip("\n"):
            diff = list(difflib.unified_diff(
                expected.rstrip("\n").splitlines(), result.stdout.rstrip("\n").splitlines(),
                "repo", "installed", n=0, lineterm=""))
            shown = "; ".join(line for line in diff[2:8])
            self.add("FAIL", unit, f"installed config differs from infra/systemd ({len(diff) - 2} diff lines): {shown}")
        else:
            self.add("OK", unit, "matches infra/systemd")
        if unit.endswith(".timer"):
            return

        allow = spec.get("allow", {})
        work_allow = [f"{self.current}/"] + list(allow.get("working_directory", []))
        exec_allow = [f"{self.current}/"] + list(allow.get("exec", []))
        interim_level = None
        dropins = props.get("DropInPaths", "").split()
        for name, interim in spec.get("interim", {}).items():
            if f"{self.unit_dir}/{unit}.d/{name}" in dropins:
                interim_level = f"interim drop-in {name}: {interim.get('reason', '')}".rstrip(": ")
                work_allow += interim.get("allow", {}).get("working_directory", [])
                exec_allow += interim.get("allow", {}).get("exec", [])
        if interim_level:
            self.add("WARN", unit, interim_level)

        workdir = props.get("WorkingDirectory", "").lstrip("!~-")
        if not workdir or not _allowed(workdir, work_allow):
            self.add("FAIL", unit, f"WorkingDirectory={workdir or '(unset)'} is not under {self.current}/")
        for program in exec_paths(props.get("ExecStart", "")):
            if not _allowed(program, exec_allow):
                self.add("FAIL", unit, f"ExecStart program {program} is not under {self.current}/")
        for env_file in environment_files(props.get("EnvironmentFiles", "")):
            if not env_file.startswith(self.credentials_dir):
                self.add("FAIL", unit, f"EnvironmentFile {env_file} is outside {self.credentials_dir}")
        self.check_process(unit, props.get("MainPID", "0"), generation, interim_level is not None)

    def check_process(self, unit: str, main_pid: str, generation: str | None, interim: bool) -> None:
        if interim or not generation or not main_pid.isdigit() or main_pid == "0":
            return
        try:
            cwd = os.readlink(f"{self.proc_root}/{main_pid}/cwd")
        except OSError:
            return  # not root, or the process just exited
        generations = f"{self.release_root}/generations"
        running = _generation_of(cwd, generations)
        if running is None:
            # Working directory outside the release (e.g. inshi-vault) but the
            # interpreter comes from a release venv: its mapped files say which.
            running = self._mapped_generation(main_pid, generations)
        if running is None:
            if not self.forbidden.search(cwd):
                return
            self.add("FAIL", unit, f"running process (pid {main_pid}) still works in {cwd}; restart it")
        elif running != generation:
            self.add("FAIL", unit,
                     f"running process (pid {main_pid}) is on generation {running[:12]}, current is "
                     f"{generation[:12]}; restart it (an old generation cannot be pruned while in use)")

    def _mapped_generation(self, pid: str, generations: str) -> str | None:
        try:
            with open(f"{self.proc_root}/{pid}/maps", encoding="utf-8", errors="replace") as maps:
                for line in maps:
                    parts = line.rstrip("\n").split(maxsplit=5)
                    found = _generation_of(parts[5], generations) if len(parts) == 6 else None
                    if found:
                        return found
        except OSError:
            pass
        return None

    # -- host-wide -------------------------------------------------------
    def check_forbidden_references(self) -> None:
        root = Path(self.unit_dir)
        hits = []
        for current, _dirs, files in os.walk(root, followlinks=False):
            for name in files:
                if not name.endswith(UNIT_SUFFIXES) or any(m in name for m in BACKUP_MARKERS):
                    continue
                path = Path(current) / name
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if self.forbidden.search(text):
                    hits.append(str(path))
        if hits:
            self.add("FAIL", "host", f"{len(hits)} unit file(s) still reference {self.forbidden_path}: "
                     + ", ".join(sorted(hits)[:20]))
        else:
            self.add("OK", "host", "no unit file references the retired working tree")

    def check_retired(self) -> None:
        for unit in self.manifest.get("retired", []):
            props = parse_show(self.run(["systemctl", "show", unit, "--no-pager", "-p", "LoadState"]).stdout)
            if props.get("LoadState", "not-found") not in ("not-found", "masked"):
                self.add("FAIL", unit, f"retired by ADR-0065 but still loaded (LoadState={props.get('LoadState')})")

    def run_all(self) -> list[Finding]:
        generation = self.check_release()
        for unit, spec in self.manifest["units"].items():
            self.check_unit(unit, spec or {}, generation)
        self.check_retired()
        self.check_forbidden_references()
        return self.findings


def compare_tree(release_dir: Path, tree: Path, limit: int = 10) -> tuple[int, list[str]]:
    """Compare src/ entries of release-content.jsonl with files in ``tree``."""
    mismatched: list[str] = []
    total = 0
    with (release_dir / "release-content.jsonl").open(encoding="utf-8") as stream:
        for raw in stream:
            entry = json.loads(raw)
            path = entry.get("path", "")
            if not path.startswith("src/"):
                continue
            rel = path[len("src/"):]
            if rel == ".release-source-sha":
                continue
            total += 1
            candidate = tree / rel
            try:
                digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
            except OSError:
                digest = None
            if digest != entry.get("sha256"):
                mismatched.append(rel)
    return total, mismatched[:limit] + ([f"... {len(mismatched) - limit} more"] if len(mismatched) > limit else [])


def _signature(findings: list[Finding]) -> str:
    fails = sorted(f.line() for f in findings if f.level == "FAIL")
    return hashlib.sha256("\n".join(fails).encode()).hexdigest()


def read_webhook(env_file: Path) -> str:
    """First non-comment ``*WEBHOOK_URL=`` value (same convention as #127's disk alert)."""
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip().endswith("WEBHOOK_URL") and not key.lstrip().startswith("#"):
            return value.strip().strip("\"'")
    return ""


def maybe_notify(findings: list[Finding], *, state_file: Path, webhook: str, now: float) -> bool:
    """Post once per new FAIL set, and at most daily while it persists."""
    fails = [f for f in findings if f.level == "FAIL"]
    signature = _signature(findings)
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not fails:
        if state.get("signature") and state.get("failing"):
            state = {"signature": signature, "failing": False, "sent_at": now}
            if webhook and _post(webhook, "✅ unit drift resolved: managed units match infra/systemd"):
                _write_state(state_file, state)
                return True
        return False
    if state.get("signature") == signature and now - float(state.get("sent_at", 0)) < NOTIFY_COOLDOWN_S:
        return False
    body = "\n".join(f.line() for f in fails[:12])
    if len(fails) > 12:
        body += f"\n... {len(fails) - 12} more"
    text = f"⚠️ unit drift ({len(fails)} FAIL, ADR-0065)\n```\n{body[:1700]}\n```"
    if webhook and _post(webhook, text):
        _write_state(state_file, {"signature": signature, "failing": True, "sent_at": now})
        return True
    return False


def _post(webhook: str, content: str) -> bool:
    request = urllib.request.Request(
        webhook, data=json.dumps({"content": content}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "kanae-unit-drift-check/1.0"})
    try:
        urllib.request.urlopen(request, timeout=10).read()
        return True
    except Exception as exc:  # noqa: BLE001 - a failed alert must not hide the report
        print(f"[unit-drift] WARN notify: post failed ({type(exc).__name__})", file=sys.stderr)
        return False


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None, runner: Runner = _run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--release-root", help="override manifest release_root")
    parser.add_argument("--unit-dir", help="override manifest unit_dir")
    parser.add_argument("--compare-tree", type=Path,
                        help="also compare the release source with this checkout (e.g. the kanae-prod tree)")
    parser.add_argument("--notify-env-file", type=Path,
                        help="post FAIL changes to the first *WEBHOOK_URL in this file")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[unit-drift] cannot read manifest {args.manifest}: {exc}", file=sys.stderr)
        return 2
    checker = Checker(manifest, repo_unit_dir=args.manifest.parent, runner=runner,
                      release_root=args.release_root, unit_dir=args.unit_dir)
    findings = checker.run_all()

    if args.compare_tree:
        try:
            total, mismatched = compare_tree(Path(checker.current), args.compare_tree)
        except (OSError, ValueError) as exc:
            findings.append(Finding("FAIL", "tree", f"cannot compare with {args.compare_tree}: {exc}"))
        else:
            if mismatched:
                findings.append(Finding("WARN", "tree", f"release differs from {args.compare_tree} in "
                                        f"{len(mismatched)} shown file(s) of {total}: {', '.join(mismatched)}"))
            else:
                findings.append(Finding("OK", "tree", f"release source equals {args.compare_tree} ({total} files)"))

    if args.json:
        print(json.dumps([f._asdict() for f in findings], ensure_ascii=False, indent=1))
    else:
        for finding in findings:
            print(finding.line())
    counts = {level: sum(f.level == level for f in findings) for level in ("OK", "WARN", "FAIL")}
    print(f"[unit-drift] summary ok={counts['OK']} warn={counts['WARN']} fail={counts['FAIL']}",
          file=sys.stderr if args.json else sys.stdout)

    if args.notify_env_file:
        state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        maybe_notify(findings, state_file=Path(state_home) / "discord-bot" / "unit-drift.json",
                     webhook=read_webhook(args.notify_env_file), now=time.time())
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())

"""scripts/unit_drift_check.py logic, against a fake host (ADR-0065)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("unit_drift_check", ROOT / "scripts" / "unit_drift_check.py")
assert _spec and _spec.loader
udc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(udc)

GEN = "a" * 40
OLD_GEN = "b" * 40

SERVICE = """[Unit]
Description=demo

[Service]
User=ubuntu
WorkingDirectory={root}/current/src
EnvironmentFile=/etc/discord-bot/credentials/demo.env
ExecStart={root}/current/venv/bin/python {root}/current/src/demo.py
"""


class FakeHost:
    """Answers systemd-analyze / systemctl like an installed host would."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "releases" / "prod"
        (self.root / "generations" / GEN / "src" / "infra" / "systemd").mkdir(parents=True)
        (self.root / "generations" / GEN / "src" / "infra" / "systemd" / "managed-units.json").write_text("{}")
        (self.root / "generations" / GEN / "release.json").write_text(json.dumps({"created_at": "now"}))
        (self.root / "current").symlink_to(f"generations/{GEN}")
        self.unit_dir = tmp_path / "etc-systemd"
        self.unit_dir.mkdir()
        self.repo = tmp_path / "repo-systemd"
        self.repo.mkdir()
        self.proc = tmp_path / "proc"
        self.proc.mkdir()
        self.props: dict[str, dict[str, str]] = {}

    def repo_unit(self, name: str, text: str, dropins: dict[str, str] | None = None) -> None:
        (self.repo / name).write_text(text)
        for conf, body in (dropins or {}).items():
            (self.repo / f"{name}.d").mkdir(exist_ok=True)
            (self.repo / f"{name}.d" / conf).write_text(body)

    def install(self, name: str, text: str, dropins: dict[str, str] | None = None, **props: str) -> None:
        (self.unit_dir / name).write_text(text)
        paths = []
        for conf, body in (dropins or {}).items():
            (self.unit_dir / f"{name}.d").mkdir(exist_ok=True)
            (self.unit_dir / f"{name}.d" / conf).write_text(body)
            paths.append(str(self.unit_dir / f"{name}.d" / conf))
        base = {
            "LoadState": "loaded",
            "WorkingDirectory": f"{self.root}/current/src",
            "ExecStart": f"{{ path={self.root}/current/venv/bin/python ; argv[]=python x ; }}",
            "EnvironmentFiles": "/etc/discord-bot/credentials/demo.env (ignore_errors=no)",
            "MainPID": "0",
            "DropInPaths": " ".join(paths),
        }
        base.update(props)
        self.props[name] = base

    def run(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "systemd-analyze":
            name = argv[-1].split("/")[-1]
            if name not in self.props:
                return subprocess.CompletedProcess(argv, 0, f"# Main configuration file {argv[-1]} not found\n", "")
            parts = [f"# {self.unit_dir}/{name}\n" + (self.unit_dir / name).read_text()]
            dropin_dir = self.unit_dir / f"{name}.d"
            if dropin_dir.is_dir():
                parts += [f"# {dropin_dir}/{c.name}\n" + c.read_text() for c in sorted(dropin_dir.glob("*.conf"))]
            return subprocess.CompletedProcess(argv, 0, "\n".join(parts), "")
        name = argv[2]
        props = self.props.get(name, {"LoadState": "not-found"})
        wanted = [argv[i + 1] for i, a in enumerate(argv) if a == "-p"]
        out = "".join(f"{k}={props[k]}\n" for k in wanted if k in props)
        return subprocess.CompletedProcess(argv, 0, out, "")

    def checker(self, units: dict, retired: list[str] | None = None):
        manifest = {"release_root": str(self.root), "unit_dir": str(self.unit_dir),
                    "units": units, "retired": retired or []}
        return udc.Checker(manifest, repo_unit_dir=self.repo, runner=self.run, proc_root=str(self.proc))


def levels(findings, subject):
    return [(f.level, f.message) for f in findings if f.subject == subject]


@pytest.fixture
def host(tmp_path):
    return FakeHost(tmp_path)


def test_matching_unit_is_ok(host):
    text = SERVICE.format(root=host.root)
    host.repo_unit("demo.service", text)
    host.install("demo.service", text)
    findings = host.checker({"demo.service": {}}).run_all()
    assert [lvl for lvl, _m in levels(findings, "demo.service")] == ["OK"]
    assert not [f for f in findings if f.level == "FAIL"]


def test_extra_etc_dropin_is_drift(host):
    text = SERVICE.format(root=host.root)
    host.repo_unit("demo.service", text)
    host.install("demo.service", text, {"zz-hotfix.conf": "[Service]\nEnvironment=X=1\n"})
    findings = host.checker({"demo.service": {}}).run_all()
    fails = [m for lvl, m in levels(findings, "demo.service") if lvl == "FAIL"]
    assert any("differs from infra/systemd" in m and "zz-hotfix.conf" in m for m in fails)


def test_missing_unit_fails(host):
    host.repo_unit("demo.service", SERVICE.format(root=host.root))
    findings = host.checker({"demo.service": {}}).run_all()
    assert levels(findings, "demo.service") == [("FAIL", "not installed (LoadState=not-found)")]


def test_paths_outside_the_release_fail(host):
    text = SERVICE.format(root=host.root)
    host.repo_unit("demo.service", text)
    host.install("demo.service", text, WorkingDirectory="/home/ubuntu/discord-bot",
                 ExecStart="{ path=/home/ubuntu/discord-bot/.venv/bin/python ; argv[]=x ; }",
                 EnvironmentFiles="/home/ubuntu/discord-bot/.env (ignore_errors=no)")
    messages = [m for lvl, m in levels(host.checker({"demo.service": {}}).run_all(), "demo.service") if lvl == "FAIL"]
    assert any(m.startswith("WorkingDirectory=/home/ubuntu/discord-bot ") for m in messages)
    assert any("ExecStart program /home/ubuntu/discord-bot/.venv/bin/python" in m for m in messages)
    assert any("EnvironmentFile /home/ubuntu/discord-bot/.env" in m for m in messages)


def test_declared_interim_dropin_warns_instead_of_failing(host):
    text = SERVICE.format(root=host.root)
    conf = "[Service]\nWorkingDirectory=/srv/fast\nExecStart=\nExecStart=/srv/fast/py main.py\n"
    host.repo_unit("demo.service", text, {"50-fast.conf": conf})
    host.install("demo.service", text, {"50-fast.conf": conf}, WorkingDirectory="/srv/fast",
                 ExecStart="{ path=/srv/fast/py ; argv[]=/srv/fast/py main.py ; }")
    spec = {"interim": {"50-fast.conf": {"reason": "fast lane",
                                          "allow": {"working_directory": ["/srv/fast"], "exec": ["/srv/fast/"]}}}}
    result = levels(host.checker({"demo.service": spec}).run_all(), "demo.service")
    assert ("WARN", "interim drop-in 50-fast.conf: fast lane") in result
    assert not [m for lvl, m in result if lvl == "FAIL"]


def test_undeclared_paths_still_fail_with_an_interim_spec(host):
    text = SERVICE.format(root=host.root)
    host.repo_unit("demo.service", text)
    host.install("demo.service", text, WorkingDirectory="/srv/fast")
    spec = {"interim": {"50-fast.conf": {"allow": {"working_directory": ["/srv/fast"]}}}}
    result = levels(host.checker({"demo.service": spec}).run_all(), "demo.service")
    assert any(lvl == "FAIL" and "WorkingDirectory=/srv/fast" in m for lvl, m in result)


def test_process_on_an_old_generation_fails(host):
    text = SERVICE.format(root=host.root)
    host.repo_unit("demo.service", text)
    host.install("demo.service", text, MainPID="4242")
    (host.proc / "4242").mkdir()
    (host.proc / "4242" / "cwd").symlink_to(host.root / "generations" / OLD_GEN / "src")
    result = levels(host.checker({"demo.service": {}}).run_all(), "demo.service")
    assert any(lvl == "FAIL" and "generation bbbbbbbbbbbb" in m and "restart" in m for lvl, m in result)


def test_stale_venv_is_found_through_maps_when_cwd_is_elsewhere(host):
    text = SERVICE.format(root=host.root)
    host.repo_unit("demo.service", text)
    host.install("demo.service", text, MainPID="77")
    (host.proc / "77").mkdir()
    (host.proc / "77" / "cwd").symlink_to(host.proc)  # e.g. /home/ubuntu/inshi-vault
    (host.proc / "77" / "maps").write_text(
        "7f00-7f01 r--p 00000000 fd:01 1 /usr/lib/x86_64-linux-gnu/libc.so.6\n"
        f"7f02-7f03 r-xp 00000000 fd:01 2 {host.root}/generations/{OLD_GEN}/venv/lib/python3.13/"
        "site-packages/pydantic_core/_pydantic_core.so\n"
        "7ffd-7ffe rw-p 00000000 00:00 0 [stack]\n"
    )
    result = levels(host.checker({"demo.service": {}}).run_all(), "demo.service")
    assert any(lvl == "FAIL" and "generation bbbbbbbbbbbb" in m for lvl, m in result)


def test_process_on_the_current_generation_is_fine(host):
    text = SERVICE.format(root=host.root)
    host.repo_unit("demo.service", text)
    host.install("demo.service", text, MainPID="4242")
    (host.proc / "4242").mkdir()
    (host.proc / "4242" / "cwd").symlink_to(host.root / "generations" / GEN / "src")
    assert not [f for f in host.checker({"demo.service": {}}).run_all() if f.level == "FAIL"]


def test_timer_is_checked_for_content_only(host):
    timer = "[Timer]\nOnCalendar=hourly\nUnit=demo.service\n"
    host.repo_unit("demo.timer", timer)
    host.install("demo.timer", timer, WorkingDirectory="")
    assert levels(host.checker({"demo.timer": {}}).run_all(), "demo.timer") == [("OK", "matches infra/systemd")]


def test_forbidden_reference_scan_ignores_backups_and_siblings(host):
    (host.unit_dir / "old.service").write_text("[Service]\nExecStart=/home/ubuntu/discord-bot/.venv/bin/python\n")
    (host.unit_dir / "old.service.pre-130").write_text("WorkingDirectory=/home/ubuntu/discord-bot\n")
    (host.unit_dir / "x.service.bak.2026-05-16").write_text("WorkingDirectory=/home/ubuntu/discord-bot\n")
    (host.unit_dir / "dev.service").write_text("WorkingDirectory=/home/ubuntu/discord-bot-dev\n")
    (host.unit_dir / "rw.service.d").mkdir()
    (host.unit_dir / "rw.service.d" / "a.conf").write_text("ReadWritePaths=/home/ubuntu/discord-bot /tmp\n")
    findings = host.checker({}).run_all()
    [host_finding] = levels(findings, "host")
    assert host_finding[0] == "FAIL"
    assert "old.service" in host_finding[1] and "rw.service.d/a.conf" in host_finding[1]
    assert "pre-130" not in host_finding[1] and "bak" not in host_finding[1] and "dev.service" not in host_finding[1]


def test_retired_unit_still_loaded_fails(host):
    host.install("vi-signal-scheduler.service", "[Service]\nExecStart=/bin/true\n")
    findings = host.checker({}, retired=["vi-signal-scheduler.service", "gone.service"]).run_all()
    assert levels(findings, "vi-signal-scheduler.service")[0][0] == "FAIL"
    assert levels(findings, "gone.service") == []


def test_release_without_the_manifest_is_flagged(host):
    (host.root / "generations" / GEN / "src" / "infra" / "systemd" / "managed-units.json").unlink()
    findings = host.checker({}).run_all()
    assert any(lvl == "FAIL" and "predates ADR-0065" in m for lvl, m in levels(findings, "release"))


def test_expected_cat_config_matches_systemd_layout(tmp_path):
    (tmp_path / "a.service").write_text("[Service]\nExecStart=/x\n")
    (tmp_path / "a.service.d").mkdir()
    (tmp_path / "a.service.d" / "10-z.conf").write_text("[Service]\nZ=1\n")
    (tmp_path / "a.service.d" / "05-y.conf").write_text("[Service]\nY=1\n")
    assert udc.expected_cat_config("a.service", tmp_path, "/etc/systemd/system") == (
        "# /etc/systemd/system/a.service\n[Service]\nExecStart=/x\n\n"
        "# /etc/systemd/system/a.service.d/05-y.conf\n[Service]\nY=1\n\n"
        "# /etc/systemd/system/a.service.d/10-z.conf\n[Service]\nZ=1\n"
    )


def test_parse_show_keeps_every_environment_file():
    props = udc.parse_show(
        "EnvironmentFiles=/home/ubuntu/discord-bot/.env (ignore_errors=no)\n"
        "EnvironmentFiles=/etc/discord-bot/credentials/x.env (ignore_errors=no)\n"
        "MainPID=0\n"
    )
    assert udc.environment_files(props["EnvironmentFiles"]) == [
        "/home/ubuntu/discord-bot/.env", "/etc/discord-bot/credentials/x.env"]


def test_property_parsers():
    assert udc.exec_paths("{ path=/a/b ; argv[]=/a/b x ; } { path=/c ; argv[]=/c ; }") == ["/a/b", "/c"]
    assert udc.environment_files("/e/one.env (ignore_errors=no) /e/two.env (ignore_errors=yes)") == [
        "/e/one.env", "/e/two.env"]
    pattern = udc.forbidden_pattern("/home/ubuntu/discord-bot")
    assert pattern.search("x=/home/ubuntu/discord-bot")
    assert pattern.search("/home/ubuntu/discord-bot/.env")
    assert not pattern.search("/home/ubuntu/discord-bot-kanae-prod")
    assert not pattern.search("/home/ubuntu/discord-bot.old")


def test_compare_tree(tmp_path):
    release = tmp_path / "rel"
    release.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "same.py").write_text("x")
    (tree / "changed.py").write_text("new")
    import hashlib
    rows = [
        {"path": "src/same.py", "sha256": hashlib.sha256(b"x").hexdigest()},
        {"path": "src/changed.py", "sha256": hashlib.sha256(b"old").hexdigest()},
        {"path": "src/missing.py", "sha256": "0" * 64},
        {"path": "src/.release-source-sha", "sha256": "0" * 64},
        {"path": "venv/bin/python", "sha256": "0" * 64},
    ]
    (release / "release-content.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    total, mismatched = udc.compare_tree(release, tree)
    assert total == 3
    assert mismatched == ["changed.py", "missing.py"]


def test_notify_only_on_new_failures_and_on_recovery(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(udc, "_post", lambda url, text: sent.append(text) or True)
    state = tmp_path / "state.json"
    fail = [udc.Finding("FAIL", "a.service", "drift")]
    assert udc.maybe_notify(fail, state_file=state, webhook="https://hook", now=1000)
    assert not udc.maybe_notify(fail, state_file=state, webhook="https://hook", now=2000)
    assert udc.maybe_notify(fail, state_file=state, webhook="https://hook", now=1000 + udc.NOTIFY_COOLDOWN_S)
    other = [udc.Finding("FAIL", "b.service", "drift")]
    assert udc.maybe_notify(other, state_file=state, webhook="https://hook", now=1000 + udc.NOTIFY_COOLDOWN_S + 1)
    ok = [udc.Finding("OK", "a.service", "fine")]
    assert udc.maybe_notify(ok, state_file=state, webhook="https://hook", now=10 ** 7)
    assert not udc.maybe_notify(ok, state_file=state, webhook="https://hook", now=10 ** 7 + 1)
    assert len(sent) == 4 and "resolved" in sent[-1]


def test_failed_post_does_not_advance_state(tmp_path, monkeypatch):
    monkeypatch.setattr(udc, "_post", lambda url, text: False)
    state = tmp_path / "state.json"
    fail = [udc.Finding("FAIL", "a.service", "drift")]
    assert not udc.maybe_notify(fail, state_file=state, webhook="https://hook", now=1)
    assert not state.exists()


def test_read_webhook(tmp_path):
    env = tmp_path / "deploy.env"
    env.write_text("# DEPLOY_NOTIFY_WEBHOOK_URL=commented\nOTHER=1\nDEPLOY_NOTIFY_WEBHOOK_URL='https://x/y'\n")
    assert udc.read_webhook(env) == "https://x/y"
    assert udc.read_webhook(tmp_path / "missing.env") == ""


def test_main_exit_codes(host, tmp_path, capsys):
    text = SERVICE.format(root=host.root)
    host.repo_unit("demo.service", text)
    host.install("demo.service", text)
    manifest = host.repo / "managed-units.json"
    manifest.write_text(json.dumps({"release_root": str(host.root), "unit_dir": str(host.unit_dir),
                                    "units": {"demo.service": {}}, "retired": []}))
    assert udc.main(["--manifest", str(manifest)], runner=host.run) == 0
    assert "summary ok=" in capsys.readouterr().out
    (host.unit_dir / "demo.service").write_text(text + "# edited in /etc\n")
    assert udc.main(["--manifest", str(manifest)], runner=host.run) == 1
    assert udc.main(["--manifest", str(tmp_path / "nope.json")], runner=host.run) == 2


def test_repo_manifest_lists_real_files():
    manifest = json.loads((ROOT / "infra" / "systemd" / "managed-units.json").read_text(encoding="utf-8"))
    for unit, spec in manifest["units"].items():
        assert (ROOT / "infra" / "systemd" / unit).is_file(), unit
        for conf in (spec or {}).get("interim", {}):
            assert (ROOT / "infra" / "systemd" / f"{unit}.d" / conf).is_file(), conf

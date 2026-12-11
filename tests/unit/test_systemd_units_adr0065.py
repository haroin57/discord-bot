"""Repo-side contract for the units in infra/systemd (issues #117 / #130, ADR-0065).

These run in CI without systemd: they parse the unit files and the manifest
that scripts/unit_drift_check.py uses on the host.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
UNIT_DIR = ROOT / "infra" / "systemd"
MANIFEST = json.loads((UNIT_DIR / "managed-units.json").read_text(encoding="utf-8"))
RELEASE = "/var/lib/discord-bot-releases/prod/current/"
FORBIDDEN = re.compile(r"/home/ubuntu/discord-bot(?![\w.-])")
SECTIONS = {"Unit", "Service", "Timer", "Install", "Socket", "Path"}
MANAGED = sorted(MANIFEST["units"])


def parse_unit(text: str) -> dict[str, list[tuple[str, str]]]:
    """Minimal systemd unit parser: sections of ordered (key, value) pairs.

    Raises AssertionError on anything systemd would reject or silently ignore:
    keys outside a section, unknown sections, lines that are not key=value,
    and backslash continuations (none of our units use them).
    """
    sections: dict[str, list[tuple[str, str]]] = {}
    current = None
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        assert not stripped.endswith("\\"), f"line {number}: continuation"
        if stripped.startswith("["):
            assert stripped.endswith("]"), f"line {number}: {line!r}"
            current = stripped[1:-1]
            assert current in SECTIONS, f"line {number}: unknown section {current}"
            sections.setdefault(current, [])
            continue
        assert current is not None, f"line {number}: key outside a section"
        key, sep, value = stripped.partition("=")
        assert sep and re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", key.strip()), f"line {number}: {line!r}"
        sections[current].append((key.strip(), value.strip()))
    return sections


def values(unit: dict, section: str, key: str) -> list[str]:
    return [v for k, v in unit.get(section, []) if k == key]


def _unit(name: str) -> dict:
    return parse_unit((UNIT_DIR / name).read_text(encoding="utf-8"))


def test_manifest_and_directory_list_the_same_units():
    on_disk = {
        p.name for p in UNIT_DIR.iterdir()
        if p.suffix in {".service", ".timer"} and "autodeploy" not in p.name
    }
    assert on_disk == set(MANIFEST["units"])
    for retired in MANIFEST["retired"]:
        assert not (UNIT_DIR / retired).exists()
        assert not (ROOT / "deploy" / "systemd" / retired).exists() or retired == "hermes-discord-codex.service"


@pytest.mark.parametrize("name", sorted(p.name for p in UNIT_DIR.iterdir() if p.suffix in {".service", ".timer"}))
def test_unit_files_parse(name):
    unit = _unit(name)
    if name.endswith(".timer"):
        assert values(unit, "Timer", "OnCalendar") or values(unit, "Timer", "OnUnitInactiveSec")
        return
    assert values(unit, "Service", "ExecStart"), name


def test_dropins_parse_and_are_limited_to_one_declared_interim():
    for dropin_dir in UNIT_DIR.glob("*.d"):
        unit = dropin_dir.name[:-2]
        confs = sorted(dropin_dir.glob("*.conf"))
        assert len(confs) <= 1, f"{unit}: at most one drop-in (ADR-0065)"
        for conf in confs:
            parse_unit(conf.read_text(encoding="utf-8"))
            assert conf.name in MANIFEST["units"][unit].get("interim", {}), conf


@pytest.mark.parametrize("name", MANAGED)
def test_no_unit_references_the_retired_tree(name):
    texts = [(UNIT_DIR / name).read_text(encoding="utf-8")]
    texts += [p.read_text(encoding="utf-8") for p in (UNIT_DIR / f"{name}.d").glob("*.conf")]
    for text in texts:
        assert not FORBIDDEN.search(text), name


@pytest.mark.parametrize("name", [n for n in MANAGED if n.endswith(".service")])
def test_services_run_from_the_release_or_a_declared_exception(name):
    unit = _unit(name)
    allow = MANIFEST["units"][name].get("allow", {})
    workdir = values(unit, "Service", "WorkingDirectory")
    assert len(workdir) == 1
    assert workdir[0].startswith(RELEASE) or workdir[0] in allow.get("working_directory", []), name
    for line in values(unit, "Service", "ExecStart"):
        program = line.lstrip("-@!+:").split()[0]
        assert program.startswith(RELEASE) or any(
            program == a or (a.endswith("/") and program.startswith(a)) for a in allow.get("exec", [])
        ), (name, program)
    for env_file in values(unit, "Service", "EnvironmentFile"):
        assert env_file.lstrip("-").startswith("/etc/discord-bot/credentials/"), (name, env_file)
    assert not any("/generations/" in v for _k, v in unit["Service"]), f"{name} pins a generation"


def test_kanae_interim_dropin_only_redirects_code():
    conf = parse_unit(
        (UNIT_DIR / "discord-bot-kanae-claude.service.d" / "50-kanae-prod-fastlane.conf").read_text(encoding="utf-8")
    )
    assert {k for k, _v in conf["Service"]} == {"WorkingDirectory", "ExecStart"}
    assert values(conf, "Service", "ExecStart")[0] == ""  # resets the base ExecStart


def test_kanae_unit_drops_values_equal_to_code_defaults():
    unit = _unit("discord-bot-kanae-claude.service")
    keys = {v.split("=", 1)[0] for v in values(unit, "Service", "Environment")}
    # Equal to the code default, dead, or only there to cancel an old overlay.
    for removed in ("PYTHONPATH", "OAUTH_PRIMARY_CREDENTIALS_PATH", "OAUTH_FAILOVER_ENABLED",
                    "WEB_API_HOST", "DEFAULT_LLM_PROVIDER", "MEM0_HEBBIAN_ENABLED",
                    "KANAE_BOT_USER_ID", "MEM0_QUERY_SINGLEFLIGHT_ENABLED", "DELIB_JUDGE_LITE_ENABLED"):
        assert removed not in keys, removed
    adr = (ROOT / ".claude" / "adr" / "0065-shared-services-on-release-generation.md").read_text(encoding="utf-8")
    for key in keys - {"HOME", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "PYTHON_DOTENV_DISABLED"}:
        assert f"`{key}" in adr, f"override {key} is not documented in ADR-0065"
    files = values(unit, "Service", "EnvironmentFile")
    assert files == [
        "/etc/discord-bot/credentials/kanae-claude.env",
        "/etc/discord-bot/credentials/discord-routing-policy.env",
    ]


@pytest.mark.parametrize("name", MANAGED)
def test_units_carry_no_secret_values(name):
    text = (UNIT_DIR / name).read_text(encoding="utf-8")
    for match in re.finditer(r"^Environment=([A-Z0-9_]+)=(.*)$", text, re.MULTILINE):
        key, value = match.groups()
        if re.search(r"(TOKEN|SECRET|PASSWORD|WEBHOOK|API_KEY)", key):
            assert value == "", f"{name}: {key} must come from an EnvironmentFile"
    assert not re.search(r"https://(discord(app)?\.com|[\w.-]+\.workers\.dev)/\S*/\S{20,}", text)


def test_shared_mem0_writers_share_one_state_dir():
    state = {
        name: values(_unit(name), "Service", "Environment")
        for name in ("mcp-mem0-shared.service", "mem0-hook-daemon.service", "kanae-mem0-maintenance.service")
    }
    for name, env in state.items():
        assert "BOT_STATE_DIR=/var/lib/kanae-mem0/state" in env, name
    assert "MEM0_RETRIEVAL_MODE=v1" in state["mcp-mem0-shared.service"]
    assert "MEM0_RETRIEVAL_MODE=v1" in state["mem0-hook-daemon.service"]


def test_oneshot_timers_point_at_their_services():
    for timer in (n for n in MANAGED if n.endswith(".timer")):
        target = values(_unit(timer), "Timer", "Unit")
        assert target == [timer.replace(".timer", ".service")]
        assert values(_unit(target[0]), "Service", "Type") == ["oneshot"]


def test_release_consumer_profile_matches_long_running_release_units():
    script = (ROOT / "scripts" / "auto_deploy.sh").read_text(encoding="utf-8")
    consumers = set(re.search(r'expected_consumers="(chromadb-server[^"]*)"', script).group(1).split())
    long_running = {
        n[: -len(".service")] for n in MANAGED
        if n.endswith(".service")
        and values(_unit(n), "Service", "Type") != ["oneshot"]
        and values(_unit(n), "Service", "ExecStart")[0].lstrip("-@!+").startswith(RELEASE)
        and not MANIFEST["units"][n].get("interim")
    }
    # discord-bot (yui) is installed from deploy/systemd and consumes the same release.
    assert consumers == long_running | {"discord-bot"}


@pytest.mark.parametrize("path", [
    "mcp_mem0_server.py",
    "mem0_hook_daemon.py",
    "second_opinion_mcp_server.py",
    "services/intervention_scheduler.py",
    "scripts/intervention_alert.py",
    "scripts/journal_forward.py",
    "scripts/mcp_log_forward.py",
    "scripts/systemd_forward.py",
    "scripts/mem_pressure_alert.sh",
    "scripts/mem0_maintenance.py",
    "scripts/mem0_backfill_taxonomy.py",
    "scripts/mem0_consolidate.py",
    "scripts/weekly_mem0_compact.py",
    "scripts/reap_mcp_orphans.sh",
    "scripts/oracle_supergateway_launch.sh",
    "scripts/oracle_mcp_launch.sh",
    "scripts/supergateway_apply_patches.sh",
])
def test_release_entry_points_do_not_hard_code_the_retired_tree(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert not FORBIDDEN.search(code), path


def test_intervention_dependencies_ship_in_the_release_lock():
    pins = {
        line.split("==")[0].lower()
        for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines()
        if "==" in line
    }
    assert {"yfinance", "jpholiday", "curl_cffi"} <= pins


def test_cron_entries_run_from_the_release():
    for name in ("unit-drift-check.cron", "ubuntu-ops.crontab"):
        for line in (ROOT / "deploy" / "cron" / name).read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                assert RELEASE in line
                assert not FORBIDDEN.search(line)

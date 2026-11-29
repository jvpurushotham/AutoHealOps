import time

import pytest

from conftest import HOST, ev, make_env
from incident_engine import metrics, models
from incident_engine.config import Settings
from incident_engine.executor import AnsibleExecutor
from incident_engine.policies import ALLOWED_PLAYBOOKS, POLICIES, Policy
from incident_engine.store import Store


# --------------------------------------------------------------------------- policies
def test_every_policy_uses_an_allowlisted_playbook():
    assert POLICIES and all(p.playbook in ALLOWED_PLAYBOOKS for p in POLICIES.values())


def test_policy_rejects_non_allowlisted_playbook():
    with pytest.raises(ValueError):
        Policy("x", "g", "recover", "rm_everything.yml", ("CRITICAL",))


def test_disk_policy_is_diagnose_only():
    assert POLICIES["AutoHeal Disk Root"].kind == "diagnose"


# --------------------------------------------------------------------------- executor command building
@pytest.fixture
def ansible(tmp_path):
    return AnsibleExecutor(Settings(ansible_dir=str(tmp_path / "a"), state_dir=str(tmp_path), hosts={HOST: "10.0.0.2"}))


def test_command_is_an_argv_list_without_a_shell(ansible):
    cmd = ansible.build_command("recover_nginx.yml", HOST)
    assert cmd[0] == "ansible-playbook" and isinstance(cmd, list)
    assert cmd[cmd.index("--limit") + 1] == HOST
    assert cmd[3].endswith("playbooks/recover_nginx.yml")


@pytest.mark.parametrize("playbook,host,extra", [
    ("evil.yml", HOST, None),
    ("../../etc/passwd", HOST, None),
    ("recover_nginx.yml", "other-host", None),
    ("inject_fault.yml", HOST, {"scenario": "rm -rf /"}),
    ("inject_fault.yml", HOST, {"scenario": "nginx_stop; id"}),
    ("inject_fault.yml", HOST, {"cmd": "id"}),
    ("inject_fault.yml", HOST, {"fill_mb": "1; id"}),
])
def test_executor_rejects_anything_not_allowlisted(ansible, playbook, host, extra):
    with pytest.raises(ValueError):
        ansible.build_command(playbook, host, extra)


def test_executor_accepts_valid_extra_vars(ansible):
    cmd = ansible.build_command("inject_fault.yml", HOST, {"scenario": "disk_fill", "fill_mb": "1024"})
    assert "scenario=disk_fill" in cmd and "fill_mb=1024" in cmd


# --------------------------------------------------------------------------- event validation
@pytest.mark.parametrize("bad", ['x; rm -rf /', '$(id)', 'a' * 81, '', 'a/b', 'a`b`'])
def test_event_fields_reject_metacharacters(bad):
    with pytest.raises(Exception):
        models.EventIn(host=bad, service="AutoHeal HTTP Health", state="CRITICAL", state_type="HARD")
    with pytest.raises(Exception):
        models.EventIn(host=HOST, service=bad, state="CRITICAL", state_type="HARD")


def test_event_output_control_characters_are_stripped():
    e = models.EventIn(host=HOST, service="AutoHeal HTTP Health", state="OK", state_type="HARD", output="a\nb\x00c")
    assert "\n" not in e.output and "\x00" not in e.output


# --------------------------------------------------------------------------- settings
def test_settings_refuse_to_start_without_secrets():
    with pytest.raises(RuntimeError):
        Settings().validate()
    Settings(event_token="x" * 20, dashboard_password="y" * 10).validate()
    Settings(insecure_dev=True).validate()


# --------------------------------------------------------------------------- metrics
def test_metrics_are_null_without_data(tmp_path):
    out = metrics.compute(Store(str(tmp_path / "m.db")))
    assert out["incidents"]["total"] == 0
    assert out["recovery"]["success_rate_percent"] is None
    assert out["mttr_from_detection"]["mean_s"] is None
    assert out["availability"]["percent"] is None


def test_metrics_reflect_recorded_outcomes(tmp_path):
    e = make_env(tmp_path)
    try:
        for _ in range(2):                       # two recovered
            e.cluster.stop_nginx()
            e.engine.handle_event(ev())
            e.engine.wait_idle(10)
        e.cluster.break_config()                 # one escalated (config error), one failed attempt
        e.engine.handle_event(ev())
        e.engine.wait_idle(10)
        e.cluster.restore()                      # a human fixes it; Nagios reports OK -> incident closes
        e.engine.handle_event(ev(state="OK"))
        e.engine.handle_event(ev())              # one false alarm (service is healthy when the engine looks)
        e.engine.wait_idle(10)
        now = time.time()
        e.store.add_health_sample(now - 2, HOST, True, 3.0)
        e.store.add_health_sample(now - 1, HOST, False, None)

        out = metrics.compute(e.store)
        assert out["incidents"]["total"] == 4
        assert out["recovery"] == {"success_rate_percent": 66.7, "recovered": 2, "failed_or_escalated": 1, "decided": 3}
        assert out["false_alarms"] == 1 and out["escalations"] == 1
        assert out["attempts"] == {"total": 3, "failed": 1}
        assert out["mttr_from_detection"]["n"] == 2 and out["mttr_from_detection"]["mean_s"] >= 0
        assert out["availability"]["percent"] == 50.0 and out["availability"]["samples"] == 2
        assert metrics.compute(e.store, include_test=False)["incidents"]["total"] == 4  # none were labelled test
    finally:
        e.engine.shutdown()


def test_metrics_can_exclude_simulated_incidents(tmp_path):
    e = make_env(tmp_path)
    try:
        e.cluster.stop_nginx()
        e.engine.handle_event(ev(source="simulation"))
        e.engine.wait_idle(10)
        assert metrics.compute(e.store)["incidents"]["total"] == 1
        assert metrics.compute(e.store, include_test=False)["incidents"]["total"] == 0
    finally:
        e.engine.shutdown()


# --------------------------------------------------------------------------- store safety
def test_store_rejects_unknown_columns(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    iid = s.create_incident(host=HOST, service="x", grp="g", kind="recover", status="detected", detected_at=1.0)
    with pytest.raises(ValueError):
        s.update_incident(iid, **{"status='x' WHERE 1=1; --": "y"})

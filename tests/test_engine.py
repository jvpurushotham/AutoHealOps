import pytest

from conftest import HOST, ev, make_env


def run(env, event):
    res = env.engine.handle_event(event)
    assert env.engine.wait_idle(15), "remediation did not finish"
    return res


def actions(env, iid):
    return [a["action"] for a in env.store.list_audit(limit=200, incident_id=iid)]


# --------------------------------------------------------------------------- happy path
def test_nginx_stop_is_recovered_and_verified(env):
    env.cluster.stop_nginx()
    res = run(env, ev())
    inc = env.store.get_incident(res["incident_id"])
    assert inc["status"] == "recovered"
    assert inc["attempts"] == 1
    assert inc["recovered_at"] >= inc["detected_at"]
    assert env.cluster.http_ok()
    assert actions(env, inc["id"]) == ["detected", "remediation_started", "attempt_succeeded", "recovered"]
    att = env.store.list_attempts(inc["id"])
    assert len(att) == 1 and att[0]["outcome"] == "success" and att[0]["verified"] == 1
    assert [c[0] for c in env.calls] == ["recover_nginx.yml"]


# --------------------------------------------------------------------------- event filtering
@pytest.mark.parametrize("event", [
    ev(state_type="SOFT"),
    ev(service="AutoHeal Nginx Process", state="WARNING"),
    ev(service="Some Unrelated Service"),
])
def test_non_actionable_events_do_nothing(env, event):
    env.cluster.stop_nginx()
    res = env.engine.handle_event(event)
    assert res["decision"] == "ignored"
    assert env.store.list_incidents() == [] and env.calls == []


def test_unknown_host_is_rejected_and_audited(env):
    res = env.engine.handle_event(ev(host="rogue-host"))
    assert res["decision"] == "ignored"
    assert env.calls == []
    assert env.store.count_audit("rejected") == 1


# --------------------------------------------------------------------------- duplicates
def test_duplicate_events_for_one_outage_run_one_recovery(env):
    env.cluster.stop_nginx()
    first = env.engine.handle_event(ev("AutoHeal Nginx Process"))
    dup = env.engine.handle_event(ev("AutoHeal HTTP Health"))
    dup2 = env.engine.handle_event(ev("AutoHeal HTTP Health"))
    assert env.engine.wait_idle(15)
    assert dup["decision"] == dup2["decision"] == "duplicate_suppressed"
    assert dup["incident_id"] == first["incident_id"]
    inc = env.store.get_incident(first["incident_id"])
    assert inc["suppressed_count"] == 2 and inc["events_count"] == 3
    assert len(env.calls) == 1


# --------------------------------------------------------------------------- retries and limits
def test_transient_failures_are_retried_then_succeed(env):
    env.cluster.stop_nginx()
    env.cluster.fail_next_recoveries = 2
    inc = env.store.get_incident(run(env, ev())["incident_id"])
    assert inc["status"] == "recovered" and inc["attempts"] == 3
    outcomes = [a["outcome"] for a in env.store.list_attempts(inc["id"])]
    assert outcomes == ["playbook_failed", "playbook_failed", "success"]


def test_retry_limit_stops_and_escalates(env):
    env.cluster.stop_nginx()
    env.cluster.fail_next_recoveries = 99
    inc = env.store.get_incident(run(env, ev())["incident_id"])
    assert inc["status"] == "escalated" and inc["cause"] == "service_failure"
    assert len(env.calls) == 3, "must not exceed max_attempts"
    assert [n["kind"] for n in env.notifier.sent] == ["ESCALATION"]
    # further alerts for the open, escalated incident are suppressed (no endless retrying)
    again = env.engine.handle_event(ev())
    assert again["decision"] == "duplicate_suppressed" and len(env.calls) == 3


def test_invalid_config_is_not_retried_and_nginx_is_not_restarted(env):
    env.cluster.break_config()
    inc = env.store.get_incident(run(env, ev())["incident_id"])
    assert inc["status"] == "escalated" and inc["cause"] == "config_error"
    assert len(env.calls) == 1, "a restart cannot fix a bad config, so no retries"
    assert not env.cluster.http_ok()
    assert "retry_skipped" in actions(env, inc["id"])


# --------------------------------------------------------------------------- false alarm, flapping
def test_false_alarm_takes_no_action(env):
    res = run(env, ev())          # service is actually healthy
    inc = env.store.get_incident(res["incident_id"])
    assert inc["status"] == "false_alarm" and env.calls == []


def test_flapping_is_escalated_instead_of_looping_forever(tmp_path):
    e = make_env(tmp_path, flap_max_recoveries=3)
    try:
        for _ in range(3):
            e.cluster.stop_nginx()
            assert env_status(e, run(e, ev())) == "recovered"
        e.cluster.stop_nginx()
        res = run(e, ev())
        inc = e.store.get_incident(res["incident_id"])
        assert res["decision"] == "escalated" and inc["cause"] == "flapping"
        assert len(e.calls) == 3, "no 4th automatic run"
    finally:
        e.engine.shutdown()


def env_status(e, res):
    return e.store.get_incident(res["incident_id"])["status"]


# --------------------------------------------------------------------------- disk: diagnostics only
def test_disk_pressure_runs_readonly_diagnostics_and_closes_on_ok(env):
    env.cluster.fill_disk(92)
    res = run(env, ev("AutoHeal Disk Root", state="WARNING"))
    inc = env.store.get_incident(res["incident_id"])
    assert inc["status"] == "diagnosed" and inc["cause"] == "disk_pressure"
    assert [c[0] for c in env.calls] == ["diagnose_disk.yml"]
    assert env.store.list_attempts(inc["id"])[0]["outcome"] == "diagnosed"
    env.cluster.restore()
    env.engine.handle_event(ev("AutoHeal Disk Root", state="OK"))
    assert env.store.get_incident(inc["id"])["status"] == "resolved"


# --------------------------------------------------------------------------- escalation closes when a human fixes it
def test_escalated_incident_closes_only_when_service_is_really_healthy(env):
    env.cluster.break_config()
    inc = env.store.get_incident(run(env, ev())["incident_id"])
    env.engine.handle_event(ev(state="OK"))            # Nagios says OK but HTTP still fails
    assert env.store.get_incident(inc["id"])["status"] == "escalated"
    env.cluster.restore()                              # human fixes it
    env.engine.handle_event(ev(state="OK"))
    assert env.store.get_incident(inc["id"])["status"] == "resolved_manually"


# --------------------------------------------------------------------------- manual approval
def test_manual_approval_gates_remediation(tmp_path):
    e = make_env(tmp_path, manual_approval_groups=frozenset({"nginx"}))
    try:
        e.cluster.stop_nginx()
        res = e.engine.handle_event(ev())
        assert res["decision"] == "awaiting_approval" and e.calls == []
        assert e.notifier.sent[-1]["kind"] == "APPROVAL_NEEDED"
        e.engine.approve(res["incident_id"], "alice")
        assert e.engine.wait_idle(15)
        assert e.store.get_incident(res["incident_id"])["status"] == "recovered"
        assert "approved" in actions(e, res["incident_id"])

        e.cluster.stop_nginx()
        res2 = e.engine.handle_event(ev())
        e.engine.reject(res2["incident_id"], "alice")
        assert e.store.get_incident(res2["incident_id"])["status"] == "rejected"
        assert len(e.calls) == 1
        with pytest.raises(ValueError):
            e.engine.approve(res2["incident_id"], "alice")
    finally:
        e.engine.shutdown()


# --------------------------------------------------------------------------- test mode
def test_injection_labels_the_next_incident_as_a_test(env):
    env.engine.record_injection(HOST, "nginx_stop")
    env.cluster.stop_nginx()
    inc = env.store.get_incident(run(env, ev())["incident_id"])
    assert inc["is_test"] == 1 and inc["injected_at"] is not None
    # consumed: a later, unrelated incident is not a test
    env.cluster.stop_nginx()
    inc2 = env.store.get_incident(run(env, ev())["incident_id"])
    assert inc2["is_test"] == 0


def test_test_mode_off_blocks_injection(tmp_path):
    e = make_env(tmp_path, test_mode=False)
    try:
        with pytest.raises(PermissionError):
            e.engine.inject(HOST, "nginx_stop")
    finally:
        e.engine.shutdown()


def test_inject_uses_only_the_allowlisted_playbook(env):
    env.engine.inject(HOST, "nginx_stop")
    assert env.engine.wait_idle(10)
    assert env.calls == [("inject_fault.yml", HOST, {"scenario": "nginx_stop"})]
    assert not env.cluster.http_ok()
    with pytest.raises(ValueError):
        env.engine.inject(HOST, "rm -rf /")  # not in SCENARIOS


# --------------------------------------------------------------------------- engine restart
def test_orphaned_incident_is_escalated_on_startup(env):
    iid = env.store.create_incident(host=HOST, service="AutoHeal HTTP Health", grp="nginx", kind="recover",
                                    status="remediating", detected_at=1.0)
    env.engine.start()
    inc = env.store.get_incident(iid)
    assert inc["status"] == "escalated" and inc["cause"] == "engine_restart"

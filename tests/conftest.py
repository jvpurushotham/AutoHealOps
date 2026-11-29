import os
import sys
from dataclasses import dataclass, replace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from incident_engine.config import Settings  # noqa: E402
from incident_engine.engine import Engine  # noqa: E402
from incident_engine.models import EventIn  # noqa: E402
from incident_engine.notifier import Notifier  # noqa: E402
from incident_engine.simulation import SimulatedCluster, SimulatedExecutor, SimulatedHealth  # noqa: E402
from incident_engine.store import Store  # noqa: E402

HOST = "autoheal-workload"


@dataclass
class Env:
    engine: Engine
    store: Store
    cluster: SimulatedCluster
    settings: Settings
    notifier: Notifier
    calls: list  # every (playbook, host, extra) the executor was asked to run


def make_env(tmp_path, **overrides) -> Env:
    base = Settings(
        db_path=str(tmp_path / "t.db"), state_dir=str(tmp_path), notify_log=str(tmp_path / "notify.log"),
        hosts={HOST: "127.0.0.1"}, executor="simulated", cooldown_s=0.05, max_attempts=3,
        verify_retries=4, verify_delay_s=0.01, verify_successes=2, poll_interval_s=0,
        test_mode=True, event_token="t" * 24, dashboard_password="pw-12345678", dashboard_user="admin",
    )
    settings = replace(base, **overrides)
    store = Store(settings.db_path)
    cluster = SimulatedCluster()
    executor = SimulatedExecutor(cluster, playbook_seconds=0.02)
    calls: list = []
    real_run = executor.run

    def spy(playbook, host, extra=None):
        calls.append((playbook, host, extra))
        return real_run(playbook, host, extra)

    executor.run = spy  # type: ignore[method-assign]
    notifier = Notifier(settings)
    engine = Engine(settings, store, executor, SimulatedHealth(cluster), notifier)
    return Env(engine, store, cluster, settings, notifier, calls)


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    yield e
    e.engine.shutdown()


def ev(service="AutoHeal HTTP Health", state="CRITICAL", state_type="HARD", host=HOST, **kw):
    return EventIn(host=host, service=service, state=state, state_type=state_type, attempt=3, **kw)

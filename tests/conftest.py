"""Keep unit-test libraries independent of the installed pack's starter files, and
arm the check that the event loop thread never takes the project write lock."""

import os
import sys

import pytest

# Rollback Phase 3: a route that reaches storage on the aiohttp loop raises in its test
# (`project_manager._assert_lock_off_loop`). Set before any test module imports.
_LOCK_OFF_LOOP_ENV = "SONDER_ASSERT_LOCK_OFF_LOOP"
os.environ[_LOCK_OFF_LOOP_ENV] = "1"
# Run cutoff Part 2.3: the run pin worker is a process-wide thread. Tests drive it
# themselves (`run_pin_fakes.py`, or `run_cutoff.pin_work_once`), so none outlives its
# test or takes a real pin behind another test's fakes.
os.environ["SONDER_RUN_PIN_WORKER"] = "off"


def pytest_sessionfinish(session, exitstatus):
    # A test that cleared the variable for good would have disarmed the check for
    # every test after it; say so rather than pass on a silent suite.
    if os.environ.get(_LOCK_OFF_LOOP_ENV) != "1":
        session.exitstatus = 1
        print(f"\n{_LOCK_OFF_LOOP_ENV} was unset during the session: the loop-lock check was off.")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    # Checked as the test body ends, before fixture teardown: a test-scoped
    # `monkeypatch.setenv`/`delenv` is undone by then, so the session-end check never
    # sees it, yet the check was off for that whole test (implementation audit).
    result = yield
    if os.environ.get(_LOCK_OFF_LOOP_ENV) != "1":
        os.environ[_LOCK_OFF_LOOP_ENV] = "1"
        pytest.fail(f"{item.nodeid} turned {_LOCK_OFF_LOOP_ENV} off, which disarms the "
                    "loop-lock check", pytrace=False)
    return result


@pytest.fixture(autouse=True)
def isolate_bundled_starters(monkeypatch, tmp_path_factory):
    # SDK tests use synthetic class registries and workflow libraries. Tests
    # of starter sources select their own fixture pack after this isolation.
    templates = sys.modules.get("server.sdk_templates")
    if templates is not None:
        monkeypatch.setattr(templates, "STARTERS_DIR", str(tmp_path_factory.getbasetemp() / "no-pack-starters"))

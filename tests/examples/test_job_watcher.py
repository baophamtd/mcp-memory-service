"""examples/job-watcher/watcher.py: what it refuses, and what it does to a job (#2269).

The hub is an in-memory fake with the same contract as the server: store-scoped
tokens, 403 on a cross-store read, 401 for anonymous writes, 409 on a failed
``if_metadata``.
"""

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "examples" / "job-watcher" / "watcher.py"
_spec = importlib.util.spec_from_file_location("job_watcher_example", _PATH)
watcher = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = watcher
_spec.loader.exec_module(watcher)


class FakeHub:
    def __init__(self, scope="read:jobs write:jobs", cross_store=403, anonymous_write=401):
        self.scope, self.cross_store, self.anonymous_write = scope, cross_store, anonymous_write
        self.jobs = {}
        self.logins = 0
        self.expire_next = False
        self.before_update = None

    def add(self, content_hash, action="say-hello", status="pending", created_at=1.0):
        self.jobs[content_hash] = {
            "content_hash": content_hash, "created_at": created_at,
            "metadata": {"job_status": status, "job_action": action},
        }

    def meta(self, content_hash):
        return self.jobs[content_hash]["metadata"]

    def __call__(self, method, url, headers, body):
        payload = json.loads(body) if body and headers.get("Content-Type") == "application/json" else None
        if url.endswith("/oauth/token"):
            self.logins += 1
            return 200, {"access_token": f"t{self.logins}", "scope": self.scope}
        if "Authorization" not in headers:
            return self.anonymous_write, None
        if self.expire_next:
            self.expire_next = False
            return 401, None
        if url.endswith("/api/search/by-tag"):
            if payload["store"] == "all":
                return self.cross_store, {"results": []}
            return 200, {"results": [{"memory": json.loads(json.dumps(j))} for j in self.jobs.values()]}
        content_hash = url.rsplit("/", 1)[1].split("?")[0]
        if self.before_update:
            self.before_update(content_hash, payload)
        job = self.jobs.get(content_hash)
        if job is None:
            return 404, None
        if any(job["metadata"].get(k) != v for k, v in payload["if_metadata"].items()):
            return 409, {"detail": {"applied": False}}
        job["metadata"].update(payload["metadata"])
        return 200, {"success": True}


@pytest.fixture
def actions_file(tmp_path):
    path = tmp_path / "actions.json"
    path.write_text(json.dumps({"actions": {"say-hello": {"argv": ["/bin/echo", "hi"], "timeout_seconds": 5}}}))
    path.chmod(0o600)
    return path


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv(watcher.ENV_ID, "client")
    monkeypatch.setenv(watcher.ENV_SECRET, "s3cret")


def _args(actions_file, **over):
    base = dict(hub="https://hub.example", store="jobs", actions=str(actions_file),
                name="builder-1", interval=1.0, once=True, record_output=0)
    return argparse.Namespace(**{**base, **over})


def _watcher(fake, actions_file, runner=None, **over):
    built = watcher.build(_args(actions_file, **over), transport=fake)
    if runner:
        built._runner = runner
    return built


# --- refusing to start -------------------------------------------------------

@pytest.mark.parametrize("scope", [
    "read write",                       # global
    "read:jobs write:jobs write",       # the store, plus global write
    "read:jobs write:jobs read:notes",  # a second store
    "read:jobs",                        # cannot claim
    "write:other read:other",
    "",
])
def test_refuses_a_token_that_is_not_exactly_the_store(actions_file, creds, scope):
    with pytest.raises(watcher.Refusal, match="token scope"):
        _watcher(FakeHub(scope=scope), actions_file)


@pytest.mark.parametrize("store", ["default", "all", "docs", "", "Jobs", "a b", "../x"])
def test_refuses_a_shared_or_malformed_store(actions_file, creds, store):
    with pytest.raises(watcher.Refusal, match="store"):
        _watcher(FakeHub(), actions_file, store=store)


def test_refuses_a_hub_that_does_not_enforce_store_scopes(actions_file, creds):
    with pytest.raises(watcher.Refusal, match="cross-store"):
        _watcher(FakeHub(cross_store=200), actions_file)


@pytest.mark.parametrize("status", [404, 200])
def test_refuses_a_hub_that_lets_anonymous_callers_write(actions_file, creds, status):
    with pytest.raises(watcher.Refusal, match="anonymous"):
        _watcher(FakeHub(anonymous_write=status), actions_file)


@pytest.mark.parametrize("hub", ["http://hub.example", "ftp://x", "hub.example"])
def test_refuses_plain_http_to_another_machine(actions_file, creds, hub):
    with pytest.raises(watcher.Refusal, match="hub"):
        _watcher(FakeHub(), actions_file, hub=hub)


def test_allows_plain_http_on_this_machine(actions_file, creds):
    assert _watcher(FakeHub(), actions_file, hub="http://127.0.0.1:8000")


def test_refuses_without_credentials(actions_file, monkeypatch):
    monkeypatch.delenv(watcher.ENV_ID, raising=False)
    monkeypatch.delenv(watcher.ENV_SECRET, raising=False)
    with pytest.raises(watcher.Refusal, match=watcher.ENV_ID):
        _watcher(FakeHub(), actions_file)


@pytest.mark.skipif(os.name != "posix", reason="file modes")
def test_refuses_an_actions_file_others_can_rewrite(actions_file, creds):
    actions_file.chmod(0o666)
    with pytest.raises(watcher.Refusal, match="writable"):
        _watcher(FakeHub(), actions_file)


@pytest.mark.parametrize("content", [
    {},
    {"actions": {}},
    {"actions": {"x": {"argv": "echo hi"}}},          # a string would need a shell
    {"actions": {"x": {"argv": []}}},
    {"actions": {"x": {"argv": ["echo"], "shell": True}}},
    {"actions": {"x": {"argv": ["echo"], "timeout_seconds": 0}}},
    {"actions": {"Bad Name": {"argv": ["echo"]}}},
])
def test_refuses_a_malformed_actions_file(actions_file, creds, content):
    actions_file.write_text(json.dumps(content))
    with pytest.raises(watcher.Refusal):
        _watcher(FakeHub(), actions_file)


# --- handling jobs -----------------------------------------------------------

def test_claims_runs_and_records_a_job(actions_file, creds):
    hub = FakeHub()
    hub.add("a" * 64)
    seen = []

    def runner(action):
        seen.append((action.argv, dict(hub.meta("a" * 64))))
        return True, "exit 0 in 0.1s", "secret-looking output"

    assert _watcher(hub, actions_file, runner).run_once() == 1

    argv, during = seen[0]
    assert argv == ("/bin/echo", "hi")
    assert during["job_status"] == "running" and during["job_claimed_by"] == "builder-1"
    after = hub.meta("a" * 64)
    assert after["job_status"] == "done"
    assert after["job_result"] == "exit 0 in 0.1s"  # output is not stored by default


def test_failed_command_marks_the_job_failed(actions_file, creds):
    hub = FakeHub()
    hub.add("a" * 64)

    _watcher(hub, actions_file, lambda a: (False, "exit 3 in 0.1s", "")).run_once()

    assert hub.meta("a" * 64)["job_status"] == "failed"


def test_output_tail_is_stored_only_when_asked(actions_file, creds):
    hub = FakeHub()
    hub.add("a" * 64)

    _watcher(hub, actions_file, lambda a: (True, "exit 0 in 0.1s", "x" * 50 + "TAIL"), record_output=4).run_once()

    assert hub.meta("a" * 64)["job_result"] == "exit 0 in 0.1s\nTAIL"


@pytest.mark.parametrize("action", ["rm -rf /", "unknown", None, ["say-hello"], {"argv": ["/bin/sh"]}])
def test_a_job_never_supplies_the_command(actions_file, creds, action):
    hub = FakeHub()
    hub.add("a" * 64, action=action)
    ran = []

    assert _watcher(hub, actions_file, lambda a: ran.append(a) or (True, "", "")).run_once() == 0

    assert ran == []
    assert hub.meta("a" * 64)["job_status"] == "pending"  # left for a watcher that knows it


def test_a_lost_claim_runs_nothing(actions_file, creds):
    hub = FakeHub()
    hub.add("a" * 64)
    ran = []

    def other_worker_first(content_hash, payload):
        if payload["metadata"].get("job_status") == "running":
            hub.meta(content_hash).update(job_status="running", job_claimed_by="builder-2")

    hub.before_update = other_worker_first
    assert _watcher(hub, actions_file, lambda a: ran.append(a) or (True, "", "")).run_once() == 0

    assert ran == []
    assert hub.meta("a" * 64)["job_claimed_by"] == "builder-2"


def test_a_job_reset_while_running_is_not_overwritten(actions_file, creds):
    hub = FakeHub()
    hub.add("a" * 64)

    def runner(action):
        hub.meta("a" * 64).update(job_status="running", job_claimed_by="builder-2")
        return True, "exit 0 in 9.0s", ""

    _watcher(hub, actions_file, runner).run_once()

    after = hub.meta("a" * 64)
    assert after["job_status"] == "running" and after["job_claimed_by"] == "builder-2"
    assert "job_result" not in after


def test_only_pending_jobs_are_taken_oldest_first(actions_file, creds):
    hub = FakeHub()
    hub.add("c" * 64, created_at=3.0)
    hub.add("a" * 64, created_at=1.0)
    hub.add("d" * 64, status="done")
    hub.add("e" * 64, status="running")
    order = []
    built = _watcher(hub, actions_file)
    built._runner = lambda a: order.append([h[0] for h, j in hub.jobs.items()
                                            if j["metadata"]["job_status"] == "running"
                                            and j["metadata"].get("job_claimed_by") == "builder-1"]) or (True, "ok", "")

    assert built.run_once() == 2

    assert order == [["a"], ["c"]]
    assert hub.meta("d" * 64)["job_status"] == "done"
    assert hub.meta("e" * 64)["job_status"] == "running"


def test_an_expired_token_is_renewed_with_the_same_scope_check(actions_file, creds):
    hub = FakeHub()
    built = _watcher(hub, actions_file)
    hub.add("a" * 64)
    hub.expire_next = True

    assert built.run_once() == 1 and hub.logins == 2

    hub.expire_next, hub.scope = True, "read write"
    with pytest.raises(watcher.Refusal, match="token scope"):
        built.run_once()


# --- running the command -----------------------------------------------------

@pytest.mark.skipif(os.name != "posix", reason="uses /bin/sh")
def test_the_command_does_not_inherit_the_watcher_credentials(creds):
    ok, summary, output = watcher.run_action(
        watcher.Action(("/bin/sh", "-c", f"echo [${watcher.ENV_SECRET}] [${watcher.ENV_ID}]"), 5)
    )

    assert ok and summary.startswith("exit 0")
    assert output.strip() == "[] []"


@pytest.mark.skipif(os.name != "posix", reason="uses /bin/sh")
def test_a_command_that_runs_too_long_is_stopped():
    ok, summary, _ = watcher.run_action(watcher.Action(("/bin/sh", "-c", "sleep 5"), 1))

    assert not ok and summary == "timed out after 1s"


def test_a_command_that_cannot_start_is_a_failure():
    ok, summary, _ = watcher.run_action(watcher.Action(("/nonexistent/binary",), 5))

    assert not ok and summary.startswith("could not start")

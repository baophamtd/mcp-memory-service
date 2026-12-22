#!/usr/bin/env python3
# Copyright 2026 The mcp-memory-service authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Reference job watcher for the pattern in docs/agents/jobs.md.

Polls one store for memories tagged ``job``, claims a pending one with a
conditional update, runs the local command its ``job_action`` names, and
writes the outcome back.

What it will not do:

* run anything that is not in the local actions file. A job names an action;
  it never supplies a command, arguments or environment.
* start with a credential that reaches more than the one store, or against a
  hub that does not enforce store scopes or accepts anonymous writes.

Standard library only. Credentials come from the environment
(JOB_WATCHER_CLIENT_ID, JOB_WATCHER_CLIENT_SECRET), never from arguments.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("job-watcher")

STORE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
ACTION_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
SHARED_STORES = {"default", "all", "docs"}
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
MISSING_HASH = "0" * 64
ENV_ID = "JOB_WATCHER_CLIENT_ID"
ENV_SECRET = "JOB_WATCHER_CLIENT_SECRET"

# (method, url, headers, body) -> (status, parsed JSON or None)
Transport = Callable[[str, str, Dict[str, str], Optional[bytes]], Tuple[int, Any]]


class Refusal(Exception):
    """The watcher will not start, or will not go on, in this configuration."""


@dataclass(frozen=True)
class Action:
    argv: Tuple[str, ...]
    timeout_seconds: int = 600
    cwd: Optional[str] = None


def http_transport(method: str, url: str, headers: Dict[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def check_hub_url(hub: str) -> str:
    parts = urllib.parse.urlsplit(hub)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Refusal(f"hub must be an http(s) URL, got {hub!r}")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK:
        raise Refusal("hub must use https unless it is on this machine")
    return hub.rstrip("/")


def check_store(store: str) -> str:
    if not STORE_NAME.fullmatch(store or ""):
        raise Refusal("store must be a lowercase name such as 'jobs'")
    if store in SHARED_STORES:
        raise Refusal(f"store {store!r} is shared; jobs need a store of their own")
    return store


def load_actions(path: str) -> Dict[str, Action]:
    """Read the actions file. It decides what this machine will run, so a file
    that other users can rewrite is refused."""
    if os.name == "posix":
        mode = os.stat(path).st_mode
        if mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise Refusal(f"{path} is writable by group or others; chmod go-w it")
    with open(path, encoding="utf-8") as handle:
        raw = json.load(handle)
    entries = raw.get("actions") if isinstance(raw, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise Refusal(f"{path} must contain a non-empty 'actions' object")
    actions: Dict[str, Action] = {}
    for name, spec in entries.items():
        if not ACTION_NAME.fullmatch(name):
            raise Refusal(f"action name {name!r} is not allowed")
        argv = spec.get("argv") if isinstance(spec, dict) else None
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            raise Refusal(f"action {name!r} needs 'argv': a non-empty list of strings")
        timeout = spec.get("timeout_seconds", 600)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 86400:
            raise Refusal(f"action {name!r}: timeout_seconds must be 1..86400")
        cwd = spec.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            raise Refusal(f"action {name!r}: cwd must be a string")
        unknown = set(spec) - {"argv", "timeout_seconds", "cwd"}
        if unknown:
            raise Refusal(f"action {name!r}: unknown keys {sorted(unknown)}")
        actions[name] = Action(tuple(argv), timeout, cwd)
    return actions


class Hub:
    """The four calls the watcher makes, with a store-scoped token."""

    def __init__(self, base: str, store: str, client_id: str, client_secret: str,
                 transport: Transport = http_transport):
        self.base, self.store = base, store
        self._id, self._secret = client_id, client_secret
        self._transport = transport
        self._token: Optional[str] = None

    def login(self) -> None:
        """Fetch a token and refuse it unless it covers exactly this store."""
        basic = base64.b64encode(f"{self._id}:{self._secret}".encode()).decode()
        status, body = self._transport(
            "POST", f"{self.base}/oauth/token",
            {"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
            b"grant_type=client_credentials",
        )
        if status != 200 or not isinstance(body, dict) or not body.get("access_token"):
            raise Refusal(f"could not get a token from the hub (HTTP {status})")
        granted = set(str(body.get("scope") or "").split())
        wanted = {f"read:{self.store}", f"write:{self.store}"}
        if granted != wanted:
            # The scope names are not secret; the token is never logged.
            raise Refusal(
                f"token scope is {sorted(granted)}, need exactly {sorted(wanted)}. "
                "Register a client for this watcher with only those two scopes."
            )
        self._token = body["access_token"]

    def _call(self, method: str, path: str, payload: Any = None, *, auth: bool = True) -> Tuple[int, Any]:
        def send() -> Tuple[int, Any]:
            headers = {"Content-Type": "application/json"}
            if auth:
                headers["Authorization"] = f"Bearer {self._token}"
            body = None if payload is None else json.dumps(payload).encode()
            return self._transport(method, f"{self.base}{path}", headers, body)

        status, body = send()
        if status == 401 and auth:  # expired token: log in again, same checks
            self.login()
            status, body = send()
        return status, body

    def check_enforcement(self) -> None:
        """Refuse a hub on which the store means nothing.

        Both probes are harmless: a cross-store read, and an update of a hash
        that cannot exist. They catch a hub without store scopes and a hub that
        lets anonymous callers write. They cannot see who else holds a global
        'write' (the API key, clients registered without a scope, sync peers);
        that part is on the operator. See docs/agents/jobs.md, "Trust".
        """
        status, _ = self._call("POST", "/api/search/by-tag", {"tags": ["job"], "store": "all"})
        if status != 403:
            raise Refusal(f"hub answered a cross-store search with HTTP {status}, expected 403")
        status, _ = self._call(
            "PUT", f"/api/memories/{MISSING_HASH}?store={self.store}",
            {"metadata": {"job_watcher_probe": True}}, auth=False,
        )
        if status not in (401, 403):
            raise Refusal(f"hub let an anonymous caller attempt a write (HTTP {status}), expected 401 or 403")

    def pending_jobs(self) -> List[dict]:
        status, body = self._call("POST", "/api/search/by-tag", {"tags": ["job"], "store": self.store})
        if status != 200 or not isinstance(body, dict):
            raise RuntimeError(f"job search failed (HTTP {status})")
        jobs = [hit.get("memory") or {} for hit in body.get("results") or []]
        jobs = [j for j in jobs if (j.get("metadata") or {}).get("job_status") == "pending"]
        return sorted(jobs, key=lambda j: j.get("created_at") or 0)

    def update_if(self, content_hash: str, metadata: dict, expected: dict) -> bool:
        """Conditional update. True if applied, False if the job has moved on."""
        status, body = self._call(
            "PUT", f"/api/memories/{content_hash}?store={self.store}",
            {"metadata": metadata, "if_metadata": expected},
        )
        if status == 200:
            return True
        if status == 409:
            return False
        if status == 501:
            raise Refusal("this hub's storage backend does not support conditional updates")
        raise RuntimeError(f"update failed (HTTP {status})")


def run_action(action: Action) -> Tuple[bool, str, str]:
    """Run the command. Returns (succeeded, summary, output)."""
    env = {k: v for k, v in os.environ.items() if k not in (ENV_ID, ENV_SECRET)}
    started = time.monotonic()
    try:
        done = subprocess.run(
            list(action.argv), cwd=action.cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=action.timeout_seconds, check=False,
        )
    except subprocess.TimeoutExpired as expired:
        output = (expired.output or b"").decode(errors="replace")
        return False, f"timed out after {action.timeout_seconds}s", output
    except OSError as error:
        return False, f"could not start: {error.__class__.__name__}", ""
    elapsed = time.monotonic() - started
    return done.returncode == 0, f"exit {done.returncode} in {elapsed:.1f}s", done.stdout.decode(errors="replace")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Watcher:
    def __init__(self, hub: Hub, actions: Dict[str, Action], name: str, record_output: int = 0,
                 runner: Callable[[Action], Tuple[bool, str, str]] = run_action):
        self.hub, self.actions, self.name = hub, actions, name
        self.record_output = record_output
        self._runner = runner
        self._skipped: set = set()

    def run_once(self) -> int:
        """Handle every pending job this watcher knows how to do. Returns how many it ran."""
        ran = 0
        for job in self.hub.pending_jobs():
            content_hash = job.get("content_hash")
            action_name = (job.get("metadata") or {}).get("job_action")
            action = self.actions.get(action_name) if isinstance(action_name, str) else None
            if not isinstance(content_hash, str) or action is None:
                # Left pending: another watcher on this queue may know the action.
                if content_hash not in self._skipped:
                    self._skipped.add(content_hash)
                    log.warning("skipping job %s: no local action for it", str(content_hash)[:12])
                continue
            if not self.hub.update_if(
                content_hash,
                {"job_status": "running", "job_claimed_by": self.name, "job_claimed_at": _now()},
                {"job_status": "pending"},
            ):
                log.info("job %s was claimed by another worker", content_hash[:12])
                continue
            log.info("claimed job %s, running action %s", content_hash[:12], action_name)
            succeeded, summary, output = self._runner(action)
            result = summary
            if self.record_output > 0 and output:
                result += "\n" + output[-self.record_output:]
            applied = self.hub.update_if(
                content_hash,
                {"job_status": "done" if succeeded else "failed", "job_result": result, "job_finished_at": _now()},
                {"job_status": "running", "job_claimed_by": self.name},
            )
            if applied:
                log.info("job %s %s: %s", content_hash[:12], "done" if succeeded else "failed", summary)
            else:
                log.warning("job %s was taken away while it ran; result not recorded (%s)", content_hash[:12], summary)
            ran += 1
        return ran


def build(args: argparse.Namespace, transport: Transport = http_transport) -> Watcher:
    """Every start-up check. Raises Refusal before anything is polled or run."""
    base = check_hub_url(args.hub)
    store = check_store(args.store)
    actions = load_actions(args.actions)
    client_id, client_secret = os.environ.get(ENV_ID), os.environ.get(ENV_SECRET)
    if not client_id or not client_secret:
        raise Refusal(f"set {ENV_ID} and {ENV_SECRET} in the environment")
    if not 0 <= args.record_output <= 4000:
        raise Refusal("--record-output must be 0..4000")
    hub = Hub(base, store, client_id, client_secret, transport)
    hub.login()
    hub.check_enforcement()
    return Watcher(hub, actions, args.name, args.record_output)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--hub", required=True, help="base URL of the one node that takes claims for this queue")
    parser.add_argument("--store", required=True, help="the dedicated jobs store to watch")
    parser.add_argument("--actions", required=True, help="JSON file mapping action names to local commands")
    parser.add_argument("--name", default=socket.gethostname(), help="worker name written to job_claimed_by")
    parser.add_argument("--interval", type=float, default=30.0, help="seconds between polls (default 30)")
    parser.add_argument("--once", action="store_true", help="handle what is pending now, then exit")
    parser.add_argument("--record-output", type=int, default=0, metavar="CHARS",
                        help="also store the last CHARS of command output in job_result. Off by default: "
                             "everyone who can read the store can read it")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        watcher = build(args)
        log.info("watching store %s on %s as %s; actions: %s",
                 args.store, args.hub, args.name, ", ".join(sorted(watcher.actions)))
        while True:
            try:
                watcher.run_once()
            except RuntimeError as error:  # hub unreachable or erroring: try again later
                log.error("%s", error)
            except urllib.error.URLError as error:
                log.error("hub unreachable: %s", error.reason)
            if args.once:
                return 0
            time.sleep(max(1.0, args.interval))
    except Refusal as refusal:
        log.error("refusing to run: %s", refusal)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())

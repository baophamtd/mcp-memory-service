# Job watcher (reference)

A small worker for the pattern in [docs/agents/jobs.md](../../docs/agents/jobs.md):
it watches one store for memories tagged `job`, claims a pending one with a conditional
`memory_update`, runs a local command, and writes the outcome back.

It is a reference, not a product. One file, standard library only, one job at a time,
no leases and no retries. Read the "Trust" section of the guide before running it: this
program runs commands on your machine because of what is written in a memory store.

## What a job can and cannot do

A job names an action. The action is looked up in a file on the worker's machine:

```json
{
  "actions": {
    "build-docs": {"argv": ["/usr/bin/make", "docs"], "cwd": "/srv/site", "timeout_seconds": 900}
  }
}
```

```bash
curl -X POST $HUB/api/memories \
  -H "Authorization: Bearer $POSTER" -H "Content-Type: application/json" \
  -d '{"content": "Rebuild the docs after the release.", "tags": ["job"], "store": "jobs",
       "metadata": {"job_status": "pending", "job_action": "build-docs"}}'
```

- The job supplies the **name** only. It cannot supply a command, arguments, a working
  directory or environment variables. The memory's `content` is a note for people and is
  never executed or parsed.
- Commands run without a shell, with no stdin, under the timeout from the file.
- A job whose action is not in the file is left `pending` and logged once, so another
  watcher on the same queue can take it.

## What it refuses

The watcher exits with status 2 before polling anything if:

| Check | Why |
|---|---|
| The store is `default`, `all`, `docs` or not a plain lowercase name | Jobs need a store nothing else writes to |
| The token's scope is not exactly `read:<store> write:<store>` | A wider token can be handed jobs from elsewhere, and is worth more if stolen |
| The hub answers a cross-store search with anything but 403 | The hub does not enforce store scopes |
| The hub answers an anonymous update with anything but 401/403 | Anonymous callers can write, so anyone can post a job |
| The hub is plain `http` on another machine | The token and the jobs would cross the network unprotected |
| The actions file is writable by group or others | Whoever can edit it decides what runs |
| The hub's backend does not support `if_metadata` | Without the conditional update a job can run twice |

The scope check is repeated whenever the token is renewed.

**What it cannot check.** Anyone holding a global `write` can post a job, and the
watcher cannot see who that is: the API key, any client registered without a scope, and
every node that syncs into the hub. Keeping those to parties you would let run the
listed commands is the operator's job.

## Running it

Register a client for the watcher with only the two scopes (this needs
`MCP_DCR_REGISTRATION_KEY` on the hub; see the guide), then:

```bash
chmod 600 actions.json
export JOB_WATCHER_CLIENT_ID=...       # from the registration response
export JOB_WATCHER_CLIENT_SECRET=...
python watcher.py --hub https://hub.example --store jobs --actions actions.json --name builder-1
```

| Option | Meaning |
|---|---|
| `--hub` | The one node that takes claims for this queue. Not a local replica. |
| `--store` | The jobs store. |
| `--actions` | The actions file. |
| `--name` | Written to `job_claimed_by`. Defaults to the host name; give each watcher its own. |
| `--interval` | Seconds between polls (default 30). |
| `--once` | Handle what is pending now and exit. For cron or a test. |
| `--record-output CHARS` | Also store the last CHARS of the command's output in `job_result`. Off by default: everyone who can read the store can read it, and build output often contains things that should not be shared. |

The credentials are read from the environment and removed from the environment of the
commands it runs.

## What ends up on the job

```json
{"job_status": "done", "job_action": "build-docs", "job_claimed_by": "builder-1",
 "job_claimed_at": "2026-12-22T13:56:22Z", "job_finished_at": "2026-12-22T13:56:24Z",
 "job_result": "exit 0 in 2.0s"}
```

`failed` instead of `done` for a non-zero exit, a timeout or a command that could not
start.

## Limits

- If the watcher dies mid-job, the job stays `running` until someone resets it (see
  "When a worker dies" in the guide). If a job is reset while the command is still
  running, the watcher finishes the command and then does not record a result, because
  it no longer holds the job. The command itself has to be safe to run twice.
- Each poll reads every memory tagged `job` in the store, finished ones included. Clear
  out old jobs in a long-lived queue.
- Jobs are taken oldest first, one at a time.

Tests: `pytest tests/examples/test_job_watcher.py`.

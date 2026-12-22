# Jobs: handing work to another agent

One agent writes a memory that describes a piece of work. Another agent, usually on a
different machine, finds it, claims it, does it and writes the result back. This page
describes how to do that with what the server already has: a store, a tag, a metadata
field and the conditional `memory_update` (`if_metadata`). There are no job tools.

The pattern has two halves, and the second matters more than the first:

1. **The claim.** Two workers that see the same pending job must not both run it.
2. **Trust.** A worker that acts on a memory is executing instructions from whoever
   could write that memory. Read [Trust](#trust) before running any worker.

Requirements: the sqlite-vec or hybrid backend (the other backends refuse
`if_metadata`), and OAuth enabled with `MCP_DCR_REGISTRATION_KEY` set.

## The shape of a job

| Part | Value | Used for |
|---|---|---|
| store | a dedicated store, `jobs` in the examples | who may post and claim (see [Trust](#trust)) |
| tag | `job` | how a worker finds jobs (tag search) |
| `metadata.job_status` | `pending`, `running`, `done`, `failed` | the state a worker claims on |
| `metadata.job_claimed_by` | worker name | who holds it |
| `metadata.job_result` | short text | outcome, written by the worker |

Tags are for finding, the metadata field is for claiming. `if_metadata` compares
metadata only.

```
pending ──claim──▶ running ──▶ done
                      │
                      └──────▶ failed
```

Every arrow is a conditional update that names the state it expects to leave.

## The flow

The examples use REST. `$POSTER` and `$WORKER` are access tokens from
[Setting up the credentials](#setting-up-the-credentials).

**Post.** The store is part of the request; a memory cannot be moved into a store
afterwards.

```bash
curl -X POST $HUB/api/memories \
  -H "Authorization: Bearer $POSTER" -H "Content-Type: application/json" \
  -d '{"content": "Rebuild the docs site from main and publish it.",
       "tags": ["job"], "store": "jobs",
       "metadata": {"job_status": "pending"}}'
```

**Find.** Tag search inside the store, then keep the rows whose `job_status` is
`pending`. The search does not filter on metadata.

```bash
curl -X POST $HUB/api/search/by-tag \
  -H "Authorization: Bearer $WORKER" -H "Content-Type: application/json" \
  -d '{"tags": ["job"], "store": "jobs"}'
```

**Claim.** Apply only if the job is still pending.

```bash
curl -X PUT "$HUB/api/memories/$HASH?store=jobs" \
  -H "Authorization: Bearer $WORKER" -H "Content-Type: application/json" \
  -d '{"metadata": {"job_status": "running", "job_claimed_by": "builder-1"},
       "if_metadata": {"job_status": "pending"}}'
```

- `200`: the claim is yours. Do the work.
- `409`: someone else got there first. The body names what is there now, and nothing
  was written. Move on to the next job; this is the normal outcome for the loser of a
  race, not an error.

```json
{"detail": {"applied": false, "reason": "precondition_failed",
            "current": {"job_status": "running"}}}
```

**Finish.** Name both the state and the holder, so a worker whose job was reset and
re-claimed in the meantime cannot overwrite the new holder's result.

```bash
curl -X PUT "$HUB/api/memories/$HASH?store=jobs" \
  -H "Authorization: Bearer $WORKER" -H "Content-Type: application/json" \
  -d '{"metadata": {"job_status": "done", "job_result": "published, 214 pages"},
       "if_metadata": {"job_status": "running", "job_claimed_by": "builder-1"}}'
```

Over MCP the same claim is one `memory_update` call. The last line of the tool result
is JSON, `{"applied": true}` or `{"applied": false, "reason": "precondition_failed",
"current": {...}}`; a lost race is not reported as a tool error.
A store-scoped token has to pass `store`; without it the call needs the global `write`
scope and is refused with 403.

```json
{
  "content_hash": "<hash>",
  "store": "jobs",
  "updates": {"metadata": {"job_status": "running", "job_claimed_by": "builder-1"}},
  "if_metadata": {"job_status": "pending"}
}
```

### What `if_metadata` compares

- Every key must equal the stored value. Up to 20 keys; values are strings, numbers,
  booleans or `null`.
- `null` means the key is absent (or stored as JSON null).
- Types are strict: `1` does not match `"1"` or `true`.
- It cannot be combined with a content change or with `versioned=true`.
- A failed check writes nothing and appends no sync event.
- With the default `preserve_timestamps`, a claim leaves `updated_at` unchanged. Do not
  use `updated_at` to detect that a job changed hands; read `job_status`.

## One node takes all claims

The check and the write are one SQL statement, so they are atomic **on one server**.
They are not atomic across servers that sync with each other.

If two nodes each accept a claim for the same job, both claims succeed locally, both
workers run the job, and sync later keeps one of the two records. Nothing reports this.

So: posters and workers all talk to the same node (the hub) for a given queue. A worker
must not claim against a local replica that syncs to the hub. Other nodes only receive
the outcome; they never re-evaluate the check.

## Trust

A worker should run a job **because of the store it is in**, and for no other reason.
The store is the only part of a job the server vouches for. Everything inside the
memory, including the `agent:<id>` tag that `X-Agent-ID` produces, is whatever the
writer chose to send.

That makes the rule: *only clients that are allowed to instruct the worker can write to
the jobs store.* The server enforces per-store scopes (`read:<store>`,
`write:<store>`), and it confines updates addressed by hash to the store the caller
named, so a client holding `write:notes` can neither post into `jobs` nor change a job
it knows the hash of.

The rule only holds if nothing else can write to the store. These can, and each needs a
decision:

| Who | Why it reaches the jobs store | What to do |
|---|---|---|
| The API key | `MCP_API_KEY` carries `read write admin` for every store | Treat it as root. Do not give it to agents. |
| Anonymous access | `MCP_ANONYMOUS_SCOPE` defaults to `read write` | Keep `MCP_ALLOW_ANONYMOUS_ACCESS=false`, or set a scope without `write`. |
| A client registered without a scope | No scope at registration means no ceiling, and its tokens default to the global `read write` | Register every agent client with an explicit scope. A chat connector approved without one can post jobs. |
| Open client registration | Without `MCP_DCR_REGISTRATION_KEY`, anyone who can reach `/oauth/register` picks their own ceiling | Set the registration key. Machine clients (`client_credentials`) cannot be registered without it anyway. |
| Sync peers | `POST /api/sync/events` requires the global `write` scope and can deliver rows for any store | Every node that syncs into the hub is inside the trust boundary. A store-scoped token cannot push sync events. |

What the store rule does not give you:

- **It says which store, not which client.** Two posters that share `write:jobs` are
  indistinguishable to the worker. The server does not record the authenticated client
  on a memory.
- **A worker can post jobs too.** Claiming needs `write:jobs`, and that scope also
  allows posting. A compromised worker can instruct the other workers on the queue. Use
  separate stores for queues that must not influence each other.
- **It does not make the job text safe.** A trusted poster can still relay text it got
  from somewhere else. A worker should map jobs onto a fixed set of actions it knows
  how to perform rather than execute free text.

A worker should refuse to start unless it is pointed at one named store and its token
holds only `read:<store> write:<store>`. A worker with a global token can be handed a
job from any store by a bug or a misconfiguration.

[`examples/job-watcher`](../../examples/job-watcher/README.md) is a reference worker
built this way: it makes those checks at start-up, and a job can only name one of the
commands listed in a file on the worker's machine.

## Setting up the credentials

On the hub:

```bash
MCP_OAUTH_ENABLED=true
MCP_ALLOW_ANONYMOUS_ACCESS=false
MCP_API_KEY=<long random value; root>
MCP_DCR_REGISTRATION_KEY=<long random value; needed to register clients>
```

Register one client per poster and per worker, each with the narrowest scope. The scope
given here is that client's permanent ceiling.

```bash
# A worker: may read and update jobs, nothing else.
curl -X POST $HUB/oauth/register \
  -H "Authorization: Bearer $MCP_DCR_REGISTRATION_KEY" -H "Content-Type: application/json" \
  -d '{"client_name": "builder-1", "grant_types": ["client_credentials"],
       "scope": "read:jobs write:jobs"}'
# -> client_id, client_secret

curl -X POST $HUB/oauth/token -u "$CLIENT_ID:$CLIENT_SECRET" -d grant_type=client_credentials
# -> access_token, scope "read:jobs write:jobs"
```

A poster that should see results needs the same two scopes. An agent that must not
instruct workers gets scopes for its own store only, for example
`read:notes write:notes`.

With this setup, checked against a local server:

| Call | Token scope | Result |
|---|---|---|
| post a job into `jobs` | `read:notes write:notes` | 403 |
| update a job by hash, `store=jobs` | `read:notes write:notes` | 403 |
| update a job by hash, `store=notes` | `read:notes write:notes` | 404 |
| claim a pending job | `read:jobs write:jobs` | 200, then 409 for the second caller |
| search with `store: "all"` | `read:jobs write:jobs` | 403 |
| push sync events | `read:jobs write:jobs` | 403 |
| register a client without the key | none | 401 |

## When a worker dies

There is no lease or timeout. A job claimed by a worker that then crashed stays
`running`. Putting it back is a deliberate, conditional update by someone who has
checked that the worker is gone:

```bash
curl -X PUT "$HUB/api/memories/$HASH?store=jobs" \
  -H "Authorization: Bearer $OPERATOR" -H "Content-Type: application/json" \
  -d '{"metadata": {"job_status": "pending", "job_claimed_by": ""},
       "if_metadata": {"job_status": "running", "job_claimed_by": "builder-1"}}'
```

If the worker was only slow, its finish call now fails with 409 because it no longer
holds the job. That is why the finish names the holder.

Work that must not happen twice needs more than this: the worker has to make its own
action idempotent, because a job can be reset while the first attempt is still running.

## Acknowledging messages

The same update gives the [inbox](README.md#the-inbox-reading-it-without-a-manual-poll)
a read state that lives on the server instead of in a local marker file.

- **One reader should handle a message.** Claim it like a job:
  `if_metadata: {"ack_by": null}` with `metadata: {"ack_by": "<agent>"}`. Exactly one
  agent gets `applied: true`.
- **Every reader should see it once.** Each reader sets its own key,
  `metadata: {"read_by_<agent>": true}` with `if_metadata: {"read_by_<agent>": null}`,
  and skips messages that already carry it.

The inbox in `claude-hooks` and the OpenCode plugin does not do this yet; it still
tracks what it delivered locally. Acknowledging needs `write` on the store the messages
are in, and peer messages remain untrusted data either way.

## Not covered

- Leases, timeouts and retries.
- Claims across more than one node.
- Recording which client posted a job.
- `if_metadata` on the cloudflare, milvus and remote-http backends.
- How consolidation (decay, archiving) treats finished jobs in a long-lived store. This
  has not been checked; clear out old jobs yourself until it has.

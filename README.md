# rulego-resource-origin

`resourceOrigin` publishes complete producer outputs as bounded, expiring HTTP
resources. It owns filesystem lifecycle and publication state; RuleGo's native
`resource_mapping` serves committed bytes and byte ranges.

The plugin is source- and transformation-neutral. It does not run a producer,
serve HTTP, interpret media, or download upstream resources.

## Install

Use the `.so` whose architecture and ABI sidecar match the plugin-enabled
RuleGo runtime. Place it in the runtime's `data/plugins` directory and restart
RuleGo. Release artifacts are built and smoke-loaded with the immutable SDK and
runtime in [`plugin-abi-release.json`](plugin-abi-release.json); ad-hoc Go
plugin builds are not deployment-compatible evidence.

For current host publication records, CI selects `runtime.plugin` and verifies
the binary sidecar's `abi_manifest_digest` against the record and the runtime's
actual embedded ABI manifest. The record's `lock_digest` identifies release
provenance separately. Legacy records retain their scalar runtime and matching
sidecar `lock_digest` checks. The same repository-owned contract verifier runs
before the real HTTP lifecycle test on both native architectures.

Expose only the ready directory through RuleGo server configuration:

```ini
resource_mapping = /resources/=./data/resource-origin/ready/
node_pool_file = ./node_pool.json
```

An owner entry in `node_pool.json` is an ordinary RuleGo chain containing one
shared node:

```json
{
  "ruleChain": {"id": "resource-origin-pool", "name": "Resource origin pool"},
  "metadata": {
    "nodes": [{
      "id": "resource-origin",
      "type": "resourceOrigin",
      "configuration": {
        "root": "./data/resource-origin",
        "staticUrlPrefix": "/resources",
        "maxRetainedBytes": 1073741824,
        "maxResourceBytes": 268435456,
        "maxTtlMs": 86400000,
        "maxProductionMs": 600000
      }
    }]
  }
}
```

Rule-chain instances borrow that manager with only:

```json
{"root": "ref://resource-origin"}
```

One process and one local filesystem root form the coordination boundary. Do
not configure multiple owners for the same root or place it on a network
filesystem. RuleGo Server serves `HEAD` for static mappings from `v1.0.0`
onward, alongside `GET`, conditional `GET` through `Last-Modified`, and valid
or invalid byte ranges; `v0.37.x` registered only `GET` there, so `HEAD` got
`405` and clients that require it needed a newer host.

## Operations

Every input is strict JSON and includes `operation`.

Acquire reserves one deterministic resource identity for `key` plus
`fingerprint`. The first caller receives `state: pending`, an opaque
`generation`, and `stagingDir` on the `Produce` relation. Equivalent concurrent
callers wait for the same generation and receive its terminal result.

The winning acquire's context owns that production generation. Canceling it
retires the pending generation with `failureKind: producer_canceled`, wakes
equivalent waiters, and lets a subsequent acquire start a fresh generation.
Canceling a waiter does not cancel the producer. Commit and cancellation are
serialized: a successful commit survives later cancellation; a canceled
generation rejects a later commit as `stale_generation`.

Keep `acquire → Produce → producer → commit/fail` within one active execution.
For synchronous HTTP routes this means production finishes before the response;
returning a pending lease and committing from a later request is not a supported
handoff, since HTTP completion cancels the owning context. Context-free callers
remain bounded by `productionTimeoutMs`. Producers must still honor cancellation;
the manager retires publication rights and does not stop or join producer code.

```json
{
  "operation": "acquire",
  "key": "caller-owned-logical-key",
  "fingerprint": "caller-owned-transformation-fingerprint",
  "ttlMs": 300000,
  "maxBytes": 104857600,
  "productionTimeoutMs": 60000,
  "parentResourceId": ""
}
```

The producer writes only beneath `stagingDir`, closes every file, and then
submits the entrypoint. `commit` discovers all members itself; callers never
supply a member list.

After a valid current generation is identified, terminal commit errors retire
that generation immediately. Equivalent waiters receive the failed descriptor
with the sanitized failure kind. The direct caller keeps its original error;
`storage_limit` remains a capacity error, while ready-path inspection, rename,
and catalog persistence failures map to `publication_failed` for the failed
descriptor. After collection, the next acquire creates a fresh generation.

```json
{
  "operation": "commit",
  "resourceId": "<resourceId from acquire>",
  "generation": "<generation from acquire>",
  "entrypoint": "artifact.bin"
}
```

On producer failure, terminate the current generation without exposing its
staging files:

```json
{
  "operation": "fail",
  "resourceId": "<resourceId>",
  "generation": "<generation>",
  "kind": "producer_failed"
}
```

`resolve` is a pure read. Omit `member` to resolve the entrypoint, or provide a
committed relative member path:

```json
{"operation": "resolve", "resourceId": "<resourceId>", "member": "artifact.bin"}
```

Ready descriptors include `resourceId`, entrypoint, members, aggregate size,
publication time, absolute expiry, and static URL. The manager rejects stale
generations, traversal, symlinks, non-regular members, missing entrypoints, and
configured byte/time-limit violations. Child expiry never exceeds its ready
parent's expiry.

## REST projection

Use `resourceOriginResponse` as the endpoint output processor. It maps the
node result without serving bytes:

| Result | HTTP |
| --- | --- |
| ready | `307` with `Location` pointing at native static mapping |
| pending | `202` |
| failed | `502` |
| expired | `410` |
| not found | `404` |
| invalid input/publication/conflict | `400` or `409` |
| capacity exceeded | `507` |
| wait/production timeout | `504` |

[`examples/resource-origin/chain.json`](examples/resource-origin/chain.json)
shows the generic `acquire → Produce → producer → commit` contract. Its comment
node marks the only integration point a real producer must replace; it is not a
working file producer by itself.

## Cleanup and capacity

Expiry retires the resource and releases its counted ready bytes once. The manager
hides ready/<resourceId> in generation-specific trash, then removes retired trash
and staging outside the publication lock. Cleanup failures remain queued even with
no requests or live resources. Failed operations retry with exponential backoff
from 1 second up to 60 seconds, in batches of at most 32 retired entries.
Filesystem calls and other due work can delay an attempt beyond that interval.

Once hiding succeeds, deletion continues even if catalog persistence fails, so
catalog writes do not prevent trash from freeing space. Catalog retries cannot
overwrite a newer generation. A failed hide reserves that identity against a new
acquire (conflict); resolve returns expired without a URL. The host's static
mapping can still read the old path until the filesystem permits hiding it.

Sanitized cleanup failure/recovery samples go to the host logger, limited to one
event per second per manager. The pending count covers queued generations, including
catalog-only repairs; it is not a byte measurement. Startup reconciliation keeps
catalog v1 compatibility and fails initialization if required cleanup fails.
Close cancels scheduled retries and joins the worker; an in-flight filesystem
call must return first.

maxRetainedBytes limits committed ready payloads. Pending staging, residual trash,
catalog records and filesystem overhead are outside that counter. There is no
trash byte/count/age quota or hard total-disk guarantee. Once terminal payload
cleanup, persistence and waiter delivery complete, catalog and memory records are
collected at the next cleanup opportunity, without a retention period. Resolve
then returns not_found (HTTP 404), including IDs previously expired (HTTP 410).
Old generation tokens remain stale when the same identity is acquired again.
On Linux, open readers can retain allocated blocks after successful
unlink until they close. Producers must stop writing after their lease ends; a
late writer can recreate expired staging after successful cleanup.

The worker periodically scans catalog, ready, staging and trash in bounded
batches even without requests. Abandoned entries, including catalog .record-*
temporaries and unknown names inside these exclusive directories, are isolated
in uniquely named trash directories before recursive deletion outside the
publication mutex. Current pending staging and valid ready publications are
protected. Managed directory symlinks or abnormal ancestors stop cleanup; leaf
links are removed without following their targets. Diagnostics include pending
work, oldest queue age and error class, with manager-wide rate limiting.

Run only one manager per root; the ownership marker is not a process lock. Stop
old requests and producers before restarting. Close joins the worker but does
not join callers. Recovery abandons pending leases, preserves valid ready
publications, and collects completed terminal records. Catalog v1 is unchanged.
Rollback uses the old binary's cleanup rules; it may retain .record-* files
until a newer binary runs again. Eventual cleanup assumes finite input, healthy
filesystem access and producers eventually stopping late writes.

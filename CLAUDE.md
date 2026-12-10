# Claude Code Context for inspect-proxmox-sandbox

See [README.md](README.md) for project overview, configuration, and usage.
See [CONTRIBUTING.md](CONTRIBUTING.md) for dev setup, testing, linting, and design notes.

## Key Concepts

1. **Sandbox Environment**: Isolated execution environment for a single sample/task
2. **Instance Pool**: Group of Proxmox servers sharing the same VM images, managed as a queue
3. **Sample**: Single evaluation case that runs in isolation (one sample per instance at a time)
4. **Task**: Collection of samples (one eval run)
5. **SDN (Software Defined Networking)**: Virtual networks connecting VMs within a sample

## Design Patterns

### Infrastructure vs Eval Config Separation
- **Infrastructure**: Where to run (Proxmox instances, credentials)
  - Loaded from `PROXMOX_CONFIG_FILE` or single-instance env vars
  - Managed by `_proxmox_pool.py` (`QueueBasedProxmoxPool`)
- **Eval Config**: What to run (VMs, networks, which pool)
  - Defined in `sandbox.py` per challenge/eval
  - References infrastructure by `instance_pool_id`

### Pool-Based Instance Allocation
Pool logic lives in `_proxmox_pool.py`. The abstract base class `ProxmoxPoolABC`
allows alternative implementations (e.g. remote pool server).

```
task_init:       Initialize pools from PROXMOX_CONFIG_FILE / env vars
sample_init:     Acquire instance from pool (blocks if none available)
                 Create API client, ensure templates, create VMs
sample_cleanup:  Destroy VMs, release instance back to pool
task_cleanup:    Sweep orphaned resources across all instances
```

Queues provide automatic blocking when instances are exhausted. Only instances
that were successfully cleaned up are returned to the pool — dirty instances
are withheld to prevent cascading failures. The exception is a failed
`sample_init`: it tears nothing down (only `task_cleanup` knows whether the
user asked for cleanup, and `--no-sandbox-cleanup` should hold a half-built
range up), releases the instance, and relies on the next `sample_init`'s
pre-clean to sweep the leftovers. A pre-clean that cannot finish fails that
sample too, rather than building a second sample next to the leftovers.

### Inspect AI Lifecycle Integration
Inspect calls these methods in order:
1. `config_deserialize(dict)` -> `ProxmoxSandboxEnvironmentConfig`
2. `task_init(task_name, config)` -> Setup pools
3. `sample_init(task_name, config, metadata)` -> Acquire instance, create VMs
4. [Sample runs...]
5. `sample_cleanup(task_name, config, environments, interrupted)` -> Destroy VMs, release instance
6. `task_cleanup(task_name, config, cleanup)` -> Final cleanup

## Gotchas

### QEMU Guest Agent Required
VMs with `is_sandbox=True` **must** have `qemu-guest-agent` installed and running. Without it, command execution fails silently or with opaque errors.

### VM ID Collisions
Proxmox assigns VM IDs (integers). The code finds available ranges via `find_proxmox_ids_start()`, but rapid creation/deletion can cause races.

### Pydantic Frozen Models
All config models use `frozen=True` — immutable after creation. You can't modify configs in place; create new instances instead.

### Instance Release on Exceptions
`sample_init` and `sample_cleanup` use try/finally to release instances back to pools. If you add new failure paths, ensure they don't leak instances.

### Windows QGA Reliability
The QEMU guest agent channel on Windows drops ~5-7% of calls. `agent_commands.py` retries transient QGA errors (`_QGA_MAX_RETRIES=25`, 2s delay doubling to a 20s cap). Healthchecks (`_impl/healthcheck.py`) likewise don't count transport errors toward `retries`.

## Comment Policy

**Write comments that explain the current state of the code, not the conversation that led to it.**

### What NOT to Comment

- References to implementation conversations or PRs
- Descriptions of changes you just made ("Added logging here")
- Who calls this, or what it calls ("`InfraCommands.create_sdn_and_vms` drives it"); grep answers that
- Vague TODOs ("Refactor this later")
- Obvious code narration ("Loop through all instances")

### What TO Comment

- **Why**, not what: explain the reason behind non-obvious choices
- **Footguns**: warn about things that will break if changed carelessly
- **Specific TODOs**: with enough context to act on without archaeology

## Changelog (`CHANGELOG.md`)

New work goes under the `## Unreleased` heading. An entry is read by a **user of the
provider**: someone running `inspect eval` against Proxmox, writing a sandbox config or
building a host. Write for them, not for a reviewer of the diff.

- **Describe what the user experiences, not how it is implemented.** The mechanism
  (event loops, guest-agent round trips, process IDs, retry classification) belongs in
  the PR description.
- **Keep what is actionable**: the symptom a fix removes (with its error text), new
  config names, breaking-change migration steps, version requirements, host contract
  bumps and whether hosts need rebuilding, public exception types.
- **Cut the rest.** If a clause explains why the change is good or how it works, cut it.
- **Don't churn existing entries.** Edit one only for accuracy or completeness.

```
# Mechanism the user can't act on:
- Fix: run large storage uploads off the asyncio event loop again (in a worker thread,
  while staying cancellable), so concurrent VM provisioning no longer starves the loop
  and times out other Proxmox API calls with `ConnectTimeout`
# The effect:
- Fix `ConnectTimeout` on Proxmox API calls while several VMs are being provisioned
```

Length is earned when the user has to do something:

```
- **Breaking:** guest VMs no longer get nested virtualisation by default. Evals that
  need it must set `VmConfig(nested_virt=True)`. Requires Proxmox VE 9.1 or later.
```

## Performance Considerations

- **VM Template Caching**: Templates are cached per Proxmox instance after first download — first run is slow
- **Connection Pooling**: `AsyncProxmoxAPI` creates a new `httpx` client per request (room for optimization)
- **Concurrency**: Set `max_sandboxes` to number of available instances for optimal throughput; the pool's `default_concurrency()` does this automatically

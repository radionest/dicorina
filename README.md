# dicorina

Pure-Python DICOM + DICOMweb pass-through proxy for a C-MOVE-only PACS, built as a thin application layer over the [`dimsechord`](https://pypi.org/project/dimsechord/) core library. To develop, install dependencies and run tests: `uv sync && uv run pytest`.

## Run / Deploy

### Development

```bash
DICORINA_CONFIG=deploy/config.example.toml uv run dicorina
```

### Production (systemd)

The server needs only Python 3.12 with the `venv` module (e.g. `python3.12-venv` on Debian/Ubuntu) — `uv` is **not** required. `install.sh` creates a `.venv` under the install dir and `pip install`s the package and its dependencies (including `dimsechord`) from PyPI. Internet access to PyPI is required during install. `httptools` and `uvloop` arrive as binary wheels on Linux and macOS; `uvloop` has no Windows port, so dicorina does not install there.

Production deps are **intentionally not pinned**: `pip install .` resolves the version ranges in `pyproject.toml` fresh from PyPI, so two installs at different times may pull different patch/minor versions. `uv.lock` pins dev and E2E (`uv sync`) but is not used in production. If you need a reproducible production build, pin versions in `pyproject.toml` or install from an exported lock (`uv export > requirements.txt` then `pip install -r requirements.txt`).

1. Copy and edit the example config: `cp deploy/config.example.toml /etc/dicorina/config.toml`
2. Run `sudo deploy/install.sh` from the project root — this provisions the `dicorina` system user, creates `/var/cache/dicorina`, and sets ownership on the install dir.
3. Enable and start the service: `systemctl enable --now dicorina`

**Upgrading:** this release bumps `dimsechord` to 0.8.1 and tightens the config surface, so
`/etc/dicorina/config.toml` must be edited **before** upgrading — `Restart=on-failure` /
`RestartSec=5` in `deploy/dicorina.service` otherwise turns a stale config into a restart loop.

- An out-of-range `[timeouts]` value or a pool cap below 1 now refuses to start; previously any
  value loaded unvalidated.
- `timeouts.cmove` is **removed**. dimsechord 0.8.0 makes retrieve cancellation abort-based, so
  the knob bounded nothing; `[timeouts]` now rejects unknown keys, and a leftover `cmove` line is
  a startup failure rather than a number that looks effective. Delete it.
- `timeouts.move_lease` (default 5.0) replaces it as the retrieve-path bound: it caps the wait for
  a free move slot and for a same-series retrieve already in flight. The two waits are sequential,
  so a retrieve crosses at most twice this value.
- `[scp] max_associations` (25) and `[scp] session_queue_maxsize` (64) make the pool's storage
  listeners' ceilings explicit. Before this release they sat on pynetdicom's implicit 10 and an
  unbounded queue.
- `[dimse]` now rejects unknown keys, like `[timeouts]`: a stray or misspelled line (e.g.
  `storage_image_class`) is a startup failure rather than silently ignored. Remove any key other
  than `aet`, `listen_ip`, `listen_port`, `allowlist`, `storage_image_classes`,
  `storage_other_classes`.

**Behavior change from dimsechord 0.8.0:** retrieves now fail fast. A request that would have
queued behind a slow fetch is refused immediately (HTTP 503, DIMSE `0xA702`) instead of blocking
for minutes, and an abandoned retrieve aborts its upstream C-MOVE association.

**From dimsechord 0.8.1:** `timeouts.cfind` now reaches every upstream association it is passed
to. The series-level C-FIND behind C-MOVE planning and study metadata used to run on pynetdicom's
defaults (30 s ACSE/DIMSE, 60 s network) whatever the setting; only the streamed C-FIND honored
it. At the default `cfind = 30.0` only the network timeout changes, 60 s to 30 s; the ACSE and
DIMSE waits were already 30 s. A raised value now takes effect there too: a slow C-FIND gets the
extra time, and a PACS that never answers A-ASSOCIATE holds planning's worker
thread for up to `cfind` instead of 30 s.

The unit runs the `dicorina` console script, which reads `DICORINA_CONFIG` and binds uvicorn to
`http.bind_host`/`http.bind_port` from the config. One process, two listeners: uvicorn serves
HTTP on the configured port; the pynetdicom DIMSE AE (C-FIND/C-MOVE/C-STORE/C-ECHO) binds
`dimse.listen_ip`/`dimse.listen_port` inside the lifespan; eviction and the healthcheck run as
in-process asyncio tasks. uvicorn runs on `httptools` and `uvloop`, both hard dependencies: the
entrypoint names them explicitly, so a missing wheel fails at startup rather than quietly falling
back to the pure-Python `h11`/`asyncio` pair.

**DIMSE port firewall:** the HTTP listener binds `http.bind_host` (default `127.0.0.1`). The
DIMSE face binds `dimse.listen_ip` (default `0.0.0.0`) and must be reachable from the PACS.
Restrict access with a host-level IP-allowlist, for example:

```bash
ufw allow from <PACS_IP> to any port <dimse.listen_port>
```

**C-STORE relay:** clients can C-STORE to the DIMSE face; each instance is
forwarded 1:1 to the PACS and the PACS's status is returned verbatim (no queue —
if the PACS is down, the client's store fails and the client retries). The PACS
must accept C-STORE associations from `pacs.store_aet` (default: `dimse.aet`) —
register that AET on the PACS before enabling clients.

**Storage SOP classes:** the face forwards (C-MOVE) and relays (C-STORE) only the
classes in `dimse.storage_image_classes` / `dimse.storage_other_classes`. For any other
class, a C-MOVE sub-operation fails with `No presentation context for '<class>'` in the
journal. A C-STORE relay of that class is refused during association negotiation, so its
error shows on the client, not in dicorina's journal. To add a class, list it there (see
`deploy/config.example.toml` for the 128-context budget). The default adds X-Ray
Angiographic Image Storage to dimsechord's curated set.

## Logs

dicorina installs its own root logging handler at startup. This matters because
uvicorn's logging config attaches handlers to the `uvicorn*` loggers only and
leaves the root logger without one — everything below WARNING from `dicorina`,
`dimsechord` and `pynetdicom` would otherwise be discarded by
`logging.lastResort` before reaching journald. Levels are set in `[logging]`
(see `deploy/config.example.toml`) or overridden with `DICORINA_LOG_LEVEL` /
`DICORINA_PYNETDICOM_LOG_LEVEL`.

Leave `pynetdicom_level` at `WARNING` on a busy proxy. pynetdicom's default
`LOG_HANDLER_LEVEL="standard"` binds per-DIMSE-message handlers, so INFO costs
about three lines per relayed instance — thousands per study, written
synchronously to the journal by every association thread. Refused associations
do not need it: dicorina logs those itself at WARNING with the decoded reason.

**Reading a load incident.** The DIMSE face logs one line when an association
is accepted, rejected or ends, and one per finished C-FIND/C-MOVE — at WARNING
once it exceeds `slow_operation_seconds`, because a slow operation holds both
its SCP worker thread and its association slot for its whole duration. On top
of that a snapshot line lands every `snapshot_interval_seconds`:

    load: dimse_assoc=7/10 store_sessions=3
    ops[find=2(peak 5, oldest 12s) store=1(peak 8, oldest 0s)]
    threads=48 executor=0/32 loop_lag_ms=4

- `dimse_assoc=live/max` — inbound associations against pynetdicom's
  `maximum_associations` (default 10). At the cap, pynetdicom refuses every
  further request with an A-ASSOCIATE-RJ *above* dicorina's handlers; clients
  see a rejected or timed-out connect. The snapshot escalates to WARNING here,
  and each refusal is logged with its decoded reason.
- `ops[...]` — DIMSE handlers in flight, with the peak since start and how
  long the oldest one has been running. That age is the difference between
  "busy" and "wedged": an operation past `slow_operation_seconds` has held its
  association slot for that whole time and marks the snapshot as stuck.
  Compare
  against the pool's **totals**, which the startup line spells out: the caps
  are per AET, so capacity is `per_aet_cap x len(pool.members)` concurrent
  C-MOVEs and `per_aet_find_cap x len(pool.members)` concurrent C-FINDs.
  Handlers queued behind an exhausted pool keep their association slots for
  the whole wait. Note this counter covers the DIMSE face only, while QIDO and
  WADO lease the same pool — a C-FIND can be queued behind HTTP traffic that
  `ops[...]` does not show.
- `executor=queued/workers` — asyncio's default thread executor, which every
  streaming QIDO/WADO response occupies for its whole lifetime. A non-zero
  queue means further `to_thread` calls are waiting, and HTTP requests hang
  without raising. The lifespan installs the executor itself: uvloop keeps its
  own lazily built one out of reach, which would leave this field at `none`.
- `loop_lag_ms` — how late the event loop resumed a timer. Sustained lag means
  synchronous work is blocking the loop, which stalls HTTP and C-MOVE planning
  together.

## Auth

The HTTP API (`/dicom-web/*`) ships open by default (`auth_token = ""`). The HTTP face binds `127.0.0.1` and sits behind Clarinet's nginx reverse proxy (same-origin OHIF). To enforce token authentication, set `DICORINA_AUTH_TOKEN` environment variable or configure `[http] auth_token` in config. When enabled, requests must include either `Authorization: Bearer <token>` or `X-Internal-Token: <token>` header; both use constant-time comparison. Browsers cannot add custom headers, so when authentication is enforced, nginx must inject `X-Internal-Token` on proxied `/dicom-web/` requests (or upgrade to nginx `auth_request` + Clarinet `/api/auth/me`). The DIMSE face (C-MOVE/C-FIND/C-STORE) is always protected independently by the host firewall IP-allowlist and the called-AET check, regardless of HTTP token setting; the `[dimse.allowlist]` table additionally restricts C-MOVE *destinations* only — inbound callers (including C-STORE writers) are not authorized by AET, so size the DIMSE-port firewall for every storage client, not just the PACS.

## E2E (multi-VM)

`staging/vm-net/` runs the proxy across 4 QEMU/KVM nodes (Orthanc PACS, dicorina via
install.sh+systemd, two clients). Build goldens once, then run:

    bash staging/vm-net/build-golden.sh   # cached; FORCE_REBUILD=pacs|client|all
    bash staging/vm-net/run.sh            # boots all 4, asserts S0-S8 on the host

Env: `WORK=<disk dir>` (default /tmp/dicorina-vm-net), `INSTANCES_PER_STUDY` (default 50),
`TIMEOUT`. Needs /dev/kvm + uv. Pure-module units run in the normal suite (`uv run pytest`).

A latency bench (dicorina overhead vs a direct client→PACS path) reuses the same
stand — see the "Latency bench" section in `staging/vm-net/README.md`.

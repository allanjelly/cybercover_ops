# cybercover_ops

Tools to install, run and upgrade the Cybercover scanning platform: Artemis (the scanner by
CERT-Polska), its extra modules, and the Cybercover add-ons.

**This repository is public. Never put passwords, tokens, the `.env` file or server addresses in it.**

All commands are typed in a terminal on the machine concerned, in the `cybercover_ops` directory (for
example `cd ~/Artemis/cybercover_ops`), unless stated otherwise.

## How the platform changes

### Four programs, two sources of change

| Program | What it is | Made by |
|---|---|---|
| Artemis | the scanner | CERT-Polska |
| Artemis-modules-extra | additional scanning modules | CERT-Polska |
| cybercover_incremental | daily scans with only the newest vulnerability checks | Cybercover developers |
| cybercover_reports | scan results for the Cybercover portal | Cybercover developers |

These tools (`cybercover_ops`, also made by Cybercover developers) run the four programs and a few
supporting services (database, task queue, HTTPS access).

Changes come from two sources, independently of each other:

- **CERT-Polska** publishes new versions of Artemis several times a week.
- **Cybercover developers** publish new versions of the add-ons and of these tools when they are
  ready for testing.

### The version set

The file `cybercover.lock.json` lists the exact version of each program and supporting service. A
machine always runs exactly its version set: restarts and reboots never upgrade anything. Only the
vulnerability check definitions (Nuclei templates) update daily, on purpose: they are data.

### Three kinds of machines

| Role | Purpose | Its versions |
|---|---|---|
| **test** (the test server) | every change is tested here before production gets it | `./ops update` finds new versions, tests them and switches to them |
| **production** | serves customers | only an **approved state**: the versions (and tools) that ran on the test server |
| **laptop** (a developer machine) | developing and trying things | the approved state, or whatever the developer chooses |

The role is set once per machine, in `local.conf` (`role = test`, `production` or `laptop`). The tools
refuse commands that do not fit the role, e.g. `approve` anywhere but on the test server.

### Rules

1. **Every change is tested on the test server**, every time, whatever was tested elsewhere. Tests on
   a laptop are only feedback for the developer.
2. **Production installs only what ran on the test server**, and runs no tests itself, to keep its
   downtime short.
3. **Code travels, machine states do not.** Developers publish program code. Which versions a machine
   runs is decided only on that machine.
4. **Artemis keeps moving.** The test server takes CERT-Polska's new versions regularly; our
   development never freezes it.

### Lifecycle of a change

```
CERT-Polska publishes          Cybercover developers publish
a new Artemis                  new add-ons or tools ("ready for testing")
        \                              /
         v                            v
   TEST SERVER:  ./ops update  -- checks and tests the new versions;
                                  if they fail, nothing changes
                 the new versions run; a scan is checked
                 ./ops approve -- publishes the test server's state as "approved"
                        |
                        v
   PRODUCTION:   ./ops apply   -- installs the approved state
                        |
                        v
   LAPTOPS:      ./ops apply --dev, whenever the developer chooses
```

If a new Artemis fails the tests, a developer adapts the add-ons (D5 below); the test server then
tests the new Artemis together with the adapted add-ons.

## For administrators

### A1. Installing a new machine

Requirements: Linux on an x86_64 processor, Docker with Docker Compose 2.24.4 or newer, git and Python
3.8 or newer. For a server the portal reaches over HTTPS: a DNS name pointing at it, and ports 80 and
443 open at the hosting provider.

1. **Download the programs:**

   ```sh
   git clone https://github.com/CERT-Polska/Artemis
   cd Artemis
   git clone https://github.com/allanjelly/cybercover_ops
   ```

   On **production**, download the approved state instead of the newest tools:
   `git clone --branch approved https://github.com/allanjelly/cybercover_ops`.
2. **Create the configuration** `Artemis/.env` from the example and fill it in (passwords, API token,
   scan speed; see "Deployment" in the cybercover_incremental README):

   ```sh
   cp env.example .env
   ```

   Do not set `ARTEMIS_BUILD_IMAGE` in it: the tools choose the versions.
3. **Set the machine's role and HTTPS access:**

   ```sh
   cp cybercover_ops/local.conf.example cybercover_ops/local.conf
   ```

   In `local.conf` set `role`, and for a server `domain` (its DNS name) and `tls = acme-staging` for the
   first start (see A8, "HTTPS access").
4. **Install and start:**

   ```sh
   cd cybercover_ops
   ./ops install        # downloads the four programs at the versions of the version set
   ./ops build-extra    # prepares the extra modules for this machine (several minutes)
   ./ops start          # starts everything and checks it after 3 minutes
   ```

   "OK" on the last line of the report means everything runs.
5. **On a server:** once a test certificate was issued, set `tls = acme` and run `./ops start` again.
6. **On the test server only:** it needs write access to this repository on GitHub, for approvals
   (A4): a deploy key with write access, set up by the developer.

### A2. Upgrading Artemis on the test server

Takes CERT-Polska's newest Artemis, keeps the Cybercover add-ons as they are. Run it when no scan is
running; how often is your choice (e.g. weekly).

**Run `update` and `apply` on a server inside `tmux`** (`tmux new -s ops`; after a dropped connection
`tmux attach -t ops`). Then a dropped SSH session does not stop them. Without `tmux` a dropped session
stops the command safely: what was prepared is cleaned up, and the switch itself (a few seconds) is always
finished first. If it stopped **before** "Switching", run the same command again; **after** it, run
`./ops start` (the log in `logs/` says which; never `rollback` twice, that would go forward again).

1. **Get the newest tools:** `git pull`
2. **Upgrade:**

   ```sh
   ./ops update --artemis-only
   ```

   This takes 10–20 minutes; nothing changes on the running server until you confirm. The tools:

   - refuse if scans are running (try again later);
   - find the newest Artemis CERT-Polska has published as a ready-made package;
   - check our configuration against it (e.g. modules that must stay switched off);
   - download it and prepare the extra modules, next to the running version;
   - run the tests of both Cybercover add-ons against it, including a real scan of a deliberately
     vulnerable test target;
   - show a summary: old and new versions, the list of changes, and **changes to Artemis' example
     configuration (`env.example`)**. Read that part: if Artemis introduced a new setting, decide
     whether to add it to `.env` (tests cannot check your settings);
   - ask "Apply this update?". Answer `y` to switch.

   **If a check or a test fails,** nothing changes; the server keeps running the old versions. Send
   the output (also saved in `logs/`) to a developer: the add-ons must be adapted first (D5).
3. **Check the result:** "OK" on the last line of the status report. Then run a full scan and an
   incremental scan of a known target and look at the results.
4. **Approve** (A4).

### A3. Releasing new Cybercover versions on the test server

When the developers report that new add-ons or tools are ready for testing. Artemis stays as it is.
Run it when no scan is running.

1. **Get the newest tools:** `git pull`
2. **Upgrade the add-ons:**

   ```sh
   ./ops update --cybercover-only
   ```

   The same process as in A2, faster (Artemis is not downloaded again). If the add-ons did not change but
   the tools did, `update` tests the current versions again with the new tools: every change is tested,
   the tools' too. "Already at the newest commits, tested with these tools; nothing to do" means there
   is nothing new to test or approve.

   For a **bug fix the developers published separately** (not yet in the normal release line), they
   tell you its name, e.g.: `./ops update --cybercover-only --incremental origin/fix-port-scan`.
3. **Check the result** and **approve** (A4), as in A2.

### A4. Approving the test server's state

When the test server runs well with the new versions:

```sh
./ops approve
```

The tools check that the server runs exactly its versions, that they were tested by `update` on this
server **with the current tools**, and that the tools are the newest; then they publish the test
server's versions and tools as the new **approved state**. Production installs it with `./ops apply`.

The order is always the same, whatever changed (Artemis, the add-ons or the tools): `git pull`,
`./ops update`, check a scan, `./ops approve`. `approve` refuses anything else.

`approve` refuses while the status report shows a problem (e.g. a module restarted minutes ago: wait a
few minutes and run it again). Restart **warnings** do not block it: `approve` lists them, asks whether
to approve despite them and writes them into the approval ("Accepted warnings"), so they stay visible
in the history of the approved states. Repeated restarts deserve a look at `docker logs` first.

### A5. Installing the approved state on production

After an approval. Run it when no scan is running.

```sh
./ops apply
```

The tools:

- download the newest approved state (tools and versions);
- refuse if scans are running (`./ops apply --force` overrides; scans in progress may then fail);
- check this machine's configuration (`.env`) against the new versions;
- **prepare everything first** (downloads, extra modules) while the platform keeps running;
- then switch, restarting only what changed, and print the status report: "OK" on its last line
  means the new versions run.

If the configuration check fails, nothing changes: fix `.env` as the message says and run it again.

### A6. Going back to the previous versions

- **Test server, right after an upgrade:** `./ops rollback`. It shows what it will restore and asks.
  Running it again undoes the rollback.
- **Production:** `./ops apply --previous` installs the approved state before the current one. The
  machine stays at it until the next `./ops apply`. Tell the developers.

### A7. Changing the configuration

Settings in `.env` and `local.conf` are not part of the version set: they may differ per machine.
Change them on the test server first, run `./ops start` and `./ops status`, check a scan, then do the
same on production.

### A8. Daily operation

**Starting, stopping, checking**

| Command | What it does |
|---|---|
| `./ops start` | Starts everything at the machine's versions, waits 3 minutes (a countdown; Ctrl+C skips it) and prints the status report. |
| `./ops status` | Checks that every component runs at its version, that nothing restarted in the last hour (`--since 24h` looks further back), that the containers reach the internet, that both APIs answer and that the Cybercover modules are registered. "OK" on the last line means all is well; problems are marked `<-- problem`, minor notes `<-- warning`. |
| `./ops stop` | Stops everything. Scan results and settings are kept. |
| `./ops stop --emergency` | For a server that barely responds: stops everything forcibly. |

A reboot restarts everything automatically, at the same versions.

**One command at a time.** Only one `./ops` command that changes something runs on a machine at a time;
another one (e.g. a developer's `./ops start` during your `./ops update`) is refused with who runs what
since when. `./ops status` and `./ops stop --emergency` always work. The lock ends with the command,
however it ends (also a dropped SSH session or a reboot): there is never anything to unlock by hand.

**The Artemis web interface** is not reachable from the internet. From your computer, open a secure
tunnel to the server (it asks for the server password, then shows nothing and keeps running):

```sh
ssh -N -L 15000:127.0.0.1:5000 -p <ssh port> <user>@<server>
```

Open `http://localhost:15000` and log in with `FRONTEND_USERNAME` and `FRONTEND_PASSWORD` from the
server's `.env`. Close the tunnel with Ctrl+C.

**HTTPS access for the portal.** The portal reaches `https://<domain>/api/...` (Artemis) and
`https://<domain>/cybercover/...` (reports); every other address answers "not found". Settings in
`local.conf`:

| Setting | Meaning |
|---|---|
| `role` | `test`, `production` or `laptop` |
| `domain` | the server's DNS name |
| `tls` | `acme`: a free, trusted Let's Encrypt certificate (normal use); `acme-staging`: a test certificate for the first start of a new server; `internal`: a self-made certificate for a laptop |
| `allow` | optional: the only IP addresses or ranges allowed to connect (e.g. the portal's). Empty: everyone; both APIs still require the API token. |
| `http_port`, `https_port` | 80 and 443 on a server |

After a change, run `./ops start`. First start of a new server: with `tls = acme-staging`, after a
minute `docker logs artemis-cybercover-proxy-1 2>&1 | grep -i 'certificate obtained'` prints a line;
then set `tls = acme` and run `./ops start` again. From another computer, `https://<domain>/` must
answer "not found" (404) without a certificate warning, and `http://<domain>:5000/` must not connect.

**Freeing disk space.** Every Artemis upgrade adds about 7 GB. Once the new version runs well:
`./ops prune`. It lists the files of older versions and asks first; it keeps the current version, the
one before the last upgrade and the previously approved Artemis, so going back stays quick. Other
software on the machine is not touched.

**Emergency stop**, when the server barely responds:

1. `./ops stop --emergency`
2. If it hangs: `sudo systemctl restart docker`, then `./ops stop` again.
3. Last resort: reboot. Start again with `./ops start`.

**Never** run `docker compose down -v` or `docker system prune --volumes`: they delete the scan results,
the vulnerability check definitions and the HTTPS certificates.

## For developers

Three Cybercover repositories (`cybercover_incremental`, `cybercover_reports`, `cybercover_ops`) follow
one rule: **`main` means "ready for the test server".** Work in progress lives on other branches.
Never commit `cybercover.lock.json`: it changes only through `./ops approve` on the test server.

### D1. Setting up a laptop

As A1, with `role = laptop` and, for HTTPS on the laptop, `domain = artemis.localhost`,
`tls = internal`, `http_port = 8080`, `https_port = 8443` (names ending in `.localhost` need no DNS
entry). Laptops use `--dev` with `start`, `status` and `apply`: the add-on code on disk may then differ
from the version set.

### D2. Syncing the laptop with the approved state

Whenever you choose:

```sh
git pull               # in cybercover_ops: the newest tools and approved state
./ops apply --dev      # Artemis and the images as approved; your add-on code stays as it is
```

### D3. Developing a feature

1. Sync the laptop (D2) and create a branch in the add-on.
2. Develop; the add-on code is used directly from disk. After a change, restart the module, e.g.
   `docker compose -p artemis restart karton-cybercover-nuclei`.
3. Resync (D2) whenever you like; Artemis keeps moving on the test server meanwhile, and small steps
   are easier to follow.
4. When ready: bring the branch up to date with `main`, run the tests (`tests/run_in_docker.sh` in the
   add-on, against the approved Artemis: `ARTEMIS_BUILD_IMAGE=certpl/artemis:<approved commit>`), merge
   into `main`, push. Tell the administrator to release it (A3).

### D4. Fixing a bug

1. Sync the laptop (D2): it then runs what production runs.
2. If `main` holds no unreleased work: fix on `main`, test, push; the administrator releases it (A3).
3. Otherwise: fix on a branch started from the **approved** add-on version (its commit is in
   `cybercover.lock.json`), test, push the branch, and give its name to the administrator
   (A3, `--incremental origin/<branch>` or `--reports origin/<branch>`). After the approval, merge the
   fix into `main`.

### D5. Adapting the add-ons to a new Artemis

When `update` on the test server fails because of an Artemis change:

1. Switch the laptop to that Artemis, untested (allowed only on a laptop):

   ```sh
   ./ops update --artemis-only --artemis <the version from the failed update> --skip-tests --yes
   ```

2. Fix the add-on on a branch; run its tests against that Artemis
   (`ARTEMIS_BUILD_IMAGE=certpl/artemis:<that version> tests/run_in_docker.sh`).
3. Merge into `main` and push. The administrator then runs a full `./ops update` on the test server
   (the new Artemis together with the adapted add-on); everything is tested again there.
4. Return the laptop to the approved state with D2 when you like.

The add-ons should keep working with both the old and the new Artemis where possible, as they did for
Artemis `2fee327d` (removed nuclei workflows); then the order of the upgrades does not matter.

### D6. Changing the tools

Develop on a branch, run `python3 -m unittest discover -s tests`, try the change on the laptop, merge
into `main`. On the test server, `git pull` and `./ops update` (A3): the versions are then tested
again with the new tools, which `approve` requires. Production gets the tools with the next approval.

## Troubleshooting

| What you see | What it means and what to do |
|---|---|
| `status`: a module `restarted ..., last N min ago ... <-- problem` | It restarted less than 5 minutes ago. Run `./ops status` again in a few minutes: once it has run 5 minutes without another restart, it becomes a warning. Right after `start` this is common: modules that download data at start sometimes need a second try. |
| `status`: a module `keeps restarting ... <-- problem` | A crash loop (3 or more restarts about 5 minutes apart or less). `docker logs --tail=40 <name>` shows why; send it to a developer. |
| `status`: `restarted ..., running without restarts since ... <-- warning` | The module failed (e.g. a moment without the database or Redis) and has run fine since. Warnings never block; `approve` records them. "repeated restarts" means more than one: look at `docker logs --tail=40 <name>`, a module crashing every half hour also looks like this. By design and not reported: the autoarchiver (once per `AUTOARCHIVER_INTERVAL_SECONDS`) and every scanning module (Artemis restarts it after 24 hours of running). |
| `./ops ...`: `... is still running on this machine` | Another ops command runs. Wait for it; if it was started in `tmux`, `tmux attach` shows it. |
| `status`: containers `cannot reach the internet` | Scans reach nothing. Usually Docker's setting `"iptables": false` in `/etc/docker/daemon.json`: remove it, then `./ops stop`, `sudo systemctl restart docker`, `./ops start`. |
| `update` or `apply`: `tasks are pending` | Scans are running. Try again when they have finished. |
| `update`: `Tests failed` or `Configuration checks failed` | The new versions do not work with our add-ons or settings. Nothing was changed. Send the output (also in `logs/`) to a developer. |
| `update`: `not published on Docker Hub` | CERT-Polska has not published that Artemis version as a ready-made package. Run `./ops update` without a version, or choose another. |
| A command refuses with "not allowed on a ... machine" | The machine's role does not allow it (see "Three kinds of machines"). |
| The HTTPS certificate is not issued | `docker logs artemis-cybercover-proxy-1`. Check that the DNS name points at the server and port 80 is open at the hosting provider. Use `tls = acme-staging` while trying: Let's Encrypt limits real certificates to a few per week. |
| `does not look like the Artemis directory` | `cybercover_ops` must be inside the `Artemis` directory, and `Artemis/docker-compose.yaml` must exist. The message says which file is missing and how to restore it. |
| A command waits for a long time | Long downloads are normal. If an internal command hangs, the tools give up after 2 minutes (an hour for downloads) and name it. |

## Reference

For developers and administrators who need the details. `-v` before a command (e.g. `./ops -v start`)
prints every command it runs. Every `update`, `rollback`, `approve` and `apply` writes
`logs/<command>-<time>.log`.

### Commands

| Command | Roles | Details |
|---|---|---|
| `install` | all | Clones the missing repositories, then `checkout`. |
| `checkout` | all | Checks out the lock's commits (detached HEAD); refuses, changing nothing, on local changes. `--dev`: leaves the add-ons alone. |
| `build-extra` | all | Builds the Artemis-modules-extra images FROM the pinned Artemis image, verifies the base layers, tags them `cybercover-extra/<service>:a<artemis 12>-e<extra 12>`. `--no-cache`. |
| `start` | all | Writes the proxy configuration, pulls missing pinned images by digest, `compose up -d --remove-orphans --no-build --pull never`, waits (`--wait`, default 180 s), `status`. `--dev`. |
| `status` | all | Checkouts and container images against the lock; restarts (Docker's RestartCount never resets): at the end of `start`, `update`, `apply` and `rollback` those since the command began; otherwise those since the last such command (its starting counts are kept in `.state/restarts.json`) of containers that (re)started within `--since` (default 1 h). Not reported: restarts by design (autoarchiver once per `AUTOARCHIVER_INTERVAL_SECONDS`; scanning modules once per `MAX_MODULE_TASK_PROCESSING_TIME__SECONDS`, 24 h). A problem: not running, the last restart less than 5 minutes ago, or 3+ restarts 5 minutes apart or less on average; every other restart is a warning (collected by `approve`). Outbound TLS to github.com from `web`; `/api/analyses`, `/cybercover/posture`, registration of both Cybercover modules. Exit status 1 on a problem. `--dev`. |
| `stop` | all | `compose down --remove-orphans` with all profiles, then removes leftover project containers; never `-v`. `--emergency`: `docker update --restart=no` and `docker kill` first. |
| `update` | test, laptop | See below. `--artemis-only`, `--cybercover-only`, `--artemis/--extra/--incremental/--reports <commit or branch>`, `--refresh` (re-pull third-party images), `--no-cache`, `--skip-tests` (laptop: an untested Artemis to work with; test: exceptional, the result cannot be approved), `--yes`, `--wait`. |
| `rollback` | test, laptop | Prepares the previous lock in temporary worktrees (configuration checks only warn; extra images built), then swaps `cybercover.lock.json` with `cybercover.lock.previous.json`, checks out, starts. |
| `approve` | test | Requires: the lock has a passing test record from `update` on this machine, matching its versions and the current tools (a fingerprint of `ops`, `opslib/`, `compose/`); HEAD equals `origin/main`; no other changed tracked file; `status` passes. Commits the lock (an empty commit if unchanged, e.g. approving tools alone) with a message starting `Approved:`, pushes it to `main` and `approved`. Restart warnings of the status report are listed, confirmed and recorded in the commit message ("Accepted warnings"). `--yes`. |
| `apply` | production, test; laptop with `--dev` | Production: fast-forwards to `origin/approved` and continues with the downloaded tools; refuses an approved commit without a test record; pending-task check (`--force`); configuration checks (R4.5) and extra-image builds in temporary worktrees; then checkout, restart of changed add-ons, `start`. `--previous`: the approved commit before the current one. `--dev`: from `main`, Artemis and the images only (configuration checks only warn), no pending-task check. |
| `prune` | all | Removes `certpl/artemis:<commit>` and `cybercover-extra/*` images of none of: the current lock, `cybercover.lock.previous.json`, the newest earlier lock in this repository's history with other images. `--yes`. |
| `pin` | laptop | Writes the lock from the current checkouts (local experiments only; never committed). |

`update` in detail:

1. refuses while Artemis has pending tasks (`/api/num-queued-tasks`) or the checkouts differ from the
   lock;
2. fetches the four repositories; Artemis: the newest commit of `main` with a published
   `certpl/artemis:<commit>` image (searching back up to 30 commits); the others: newest `main`, or the
   given commit or branch;
3. creates the candidate as git worktrees under `.candidate/` and runs the configuration checks:
   `MODULES_DISABLED_BY_DEFAULT` in `.env` against Artemis' new default plus both Cybercover modules;
   no restored `artemis/modules/api_scanner.py`; `AUTOARCHIVER_MIN_AGE_SECONDS_NOT_INTERESTING` covers
   `CYBERCOVER_FULL_SCAN_HOSTS_MAX_AGE_DAYS`; the reporter mounts of cybercover_reports match
   Artemis-modules-extra's; no WPScan service;
4. pulls the candidate image by digest and builds the extra images in the compose project
   `artemis-candidate`;
5. runs `tests/run_in_docker.sh` of both add-ons on the candidate's code and image (compatibility tests,
   the known-positive scan against a Grafana with its default login); a failure prints the problems,
   the candidate commits and the Artemis commits touching the internals the add-ons use, changes
   nothing and exits 1;
6. prints the summary (commit logs, image digests, `env.example` diff) and asks;
7. checks the pending tasks again; checks out, restarts the containers of add-ons whose commit changed
   (their code is mounted and loaded at start), then writes the lock with its test record and saves
   `cybercover.lock.previous.json` (not when only the test record changed, e.g. after a tools change:
   rollback still goes back to the versions before); runs `start`.

Every command that changes something takes the lock `.state/ops.lock` (flock, released with the process).
SIGHUP and SIGTERM are handled like Ctrl+C, so the clean-up runs (candidate worktrees, the `latest` tag
of the running Artemis image). The switch (checkouts, add-on restarts, lock files), production's move to
the approved commit and publishing an approval are not interrupted: signals wait until they are done, and
their commands run in their own session.

### Branches of this repository

| Branch | Receives | Used by |
|---|---|---|
| `main` | developers' tool changes and every approval | laptops and the test server |
| `approved` | approvals only; only the test server may push (GitHub branch protection, deploy key) | production |

### What is pinned

| Component | Pinned by |
|---|---|
| Artemis, Artemis-modules-extra, both add-ons | git commit in the lock |
| Artemis image (Python packages, Nuclei engine, tools) | `certpl/artemis:<commit>` and its registry digest |
| Third-party images (postgres, redis, karton-system, karton-dashboard, s3mock, Caddy) | registry digest |
| Artemis-modules-extra images | built once per machine and lock; their Dockerfiles fetch unpinned content, so two machines may get slightly different builds |
| Nuclei templates, endoflife.date data | not pinned on purpose (data) |

### Layout

```
Artemis/                      Artemis checkout (docker-compose.yaml, .env)
├── Artemis-modules-extra/
├── cybercover_incremental/
├── cybercover_reports/
└── cybercover_ops/           this repository
    ├── ops                   the command
    ├── cybercover.lock.json  the version set
    ├── compose/proxy.yaml    added to every compose command: the HTTPS proxy, ports 5000/5001 on 127.0.0.1
    ├── local.conf            per machine, not tracked (local.conf.example): role, HTTPS access
    ├── cybercover.lock.previous.json, logs/, .candidate/, .generated/, .state/   per machine, not tracked
```

This repository must never contain a `docker-compose.yml` in its root: Artemis' scripts include every
`*/docker-compose.yml` (a test checks this).

### HTTPS proxy details

Caddy (`compose/proxy.yaml`, profile `cybercover-proxy`) routes `/api/*` to `web:5000` and
`/cybercover/*` to `cybercover-reports:5000`, answers 404 otherwise, redirects HTTP to HTTPS and serves
the ACME challenge. `start` generates `.generated/proxy/Caddyfile` from `local.conf`; a change
recreates the container. Certificates live in the volume `artemis_cybercover-proxy-data`. With Docker
Desktop the proxy sees local requests as coming from the Docker network's gateway, which matters when
testing `allow` locally. On a laptop with `tls = internal`, the CA certificate for `curl --cacert` is
`docker exec artemis-cybercover-proxy-1 cat /data/caddy/pki/authorities/local/root.crt`.

### Tests

```sh
python3 -m unittest discover -s tests
```

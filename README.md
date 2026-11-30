# cybercover_ops

Tools to install, run and upgrade the Cybercover scanning platform: Artemis (the scanner by
CERT-Polska), its extra modules, and the two Cybercover add-ons (incremental scanning and reports).

**This repository is public. Never put passwords, tokens, the `.env` file or server addresses in it.**

## Key ideas

- **Four programs make up the platform:**

  | Program | What it is | Who makes it |
  |---|---|---|
  | Artemis | the scanner | CERT-Polska |
  | Artemis-modules-extra | additional scanning modules | CERT-Polska |
  | cybercover_incremental | daily scans with only the newest vulnerability checks | Cybercover |
  | cybercover_reports | results for the Cybercover portal | Cybercover |

  These tools (`cybercover_ops`) run and upgrade the four. They also run a few supporting services
  (database, queue, HTTPS proxy).
- **The version set.** The file `cybercover.lock.json` lists the exact version of each of the four
  programs and of every supporting service. A machine always runs exactly this set. Nothing is
  upgraded by accident: restarts and reboots keep the same versions.
- **Upgrades are tested on the test server first.** There, `./ops update` looks for newer versions,
  tests them against our add-ons, and only then switches the server to them. When the test server
  works well, the new version set is **approved**, i.e. published in this repository. Production only
  ever installs an approved version set (`./ops apply`); it never looks for newer versions itself.
- **Vulnerability check definitions (Nuclei templates) are not part of the version set.** They are
  data, updated daily by design.
- **Never use Artemis' own `./scripts/start`.** It would upgrade Artemis to whatever CERT-Polska
  published last (or, in development mode, run an untested local build). Use `./ops start`.

All commands below are typed in a terminal on the machine, in the `cybercover_ops` directory (for
example `cd ~/Artemis/cybercover_ops`), unless stated otherwise.

## a) Installing on a new machine

Requirements: Linux on an x86_64 processor, Docker with Docker Compose 2.24.4 or newer, git and Python
3.8 or newer. For a server that the portal reaches over HTTPS: a DNS name pointing at the server, and
ports 80 and 443 open at the hosting provider.

1. **Download the programs.**

   ```sh
   git clone https://github.com/CERT-Polska/Artemis
   cd Artemis
   git clone https://github.com/allanjelly/cybercover_ops
   ```

   This creates the directory `Artemis` with the tools inside it (`Artemis/cybercover_ops`).
2. **Create the configuration file** `Artemis/.env` from the example and fill it in (passwords, API
   token, scan speed; see the "Deployment" section of the cybercover_incremental README):

   ```sh
   cp env.example .env
   ```

   Do not set `ARTEMIS_BUILD_IMAGE` in it: the tools set the version themselves.
3. **Configure HTTPS access** (skip on a developer laptop that needs none):

   ```sh
   cp cybercover_ops/local.conf.example cybercover_ops/local.conf
   ```

   Edit `local.conf`: `domain` = the server's DNS name, `tls = acme-staging` for the first start. See
   "HTTPS access" under f).
4. **Install the approved versions:**

   ```sh
   cd cybercover_ops
   ./ops install        # downloads the four programs at the versions of the version set
   ./ops build-extra    # prepares the extra modules for this machine (takes several minutes)
   ./ops start          # starts everything and checks it after 3 minutes
   ```

   `start` ends with a status report; "OK" on its last line means everything runs at the approved
   versions.
5. **On a server:** once a test certificate was issued (see "HTTPS access"), set `tls = acme` in
   `local.conf` and run `./ops start` again.

## b) Upgrading Artemis on the test server

Upgrades Artemis and its extra modules to the newest versions CERT-Polska published, and leaves the
Cybercover add-ons as they are. Run it when no scan is running.

1. **Get the newest tools and the approved version set** (see "Downloading the newest tools" under f).
2. **Upgrade:**

   ```sh
   ./ops update --artemis-only
   ```

   This takes 10–20 minutes. Nothing changes on the running server until you confirm. The tools:

   - refuse if scans are running (try again later);
   - find the newest Artemis version that CERT-Polska has published as a ready-made package;
   - check our configuration against it (e.g. modules that must stay switched off);
   - download it and prepare the extra modules, next to the running version;
   - run the tests of both Cybercover add-ons against it, including checks that the parts of Artemis
     they rely on still exist;
   - show a summary: old and new versions, the list of changes, and **changes to Artemis' example
     configuration (`env.example`)**. Read that part: if Artemis introduced a new setting, decide
     whether to add it to `.env`; tests cannot check your settings.
   - ask "Apply this update?". Answer `y` to switch the server to the new versions.

   If a check or test fails, the tools say what failed and change nothing. The server keeps running
   the old versions. Send the output to the developer (it is also saved in `logs/`).
3. **Check the result.** After switching, the tools wait 3 minutes and print a status report. "OK" on
   the last line means the new versions run. If not, see "If an upgrade goes wrong".
4. **Run a full scan and an incremental scan** of a known target and look at their results.
5. **Approve the new version set for production** (see "Approving a version set" under f).

## c) Upgrading the Cybercover tools on the test server

Upgrades the two Cybercover add-ons (incremental scanning and reports) to their newest published
versions, and the tools themselves. Artemis stays as it is. Run it when no scan is running.

1. **Get the newest tools and the approved version set** (see "Downloading the newest tools" under f).
   This also updates `cybercover_ops` itself.
2. **Upgrade the add-ons:**

   ```sh
   ./ops update --cybercover-only
   ```

   The same process as in b): checks, tests of both add-ons, a summary, a question. It is faster,
   because Artemis is not downloaded again. "Already at the newest commits; nothing to do" means the
   version set already contains the newest add-ons.
3. **Check the result** and **approve the version set**, as in b).

`./ops update` without an option upgrades Artemis and the add-ons together.

## d) Upgrading Artemis on production

## e) Upgrading the Cybercover tools on production

Both are the same procedure: production installs the whole approved version set, whatever changed in
it. First make sure the version set was approved after testing (b or c). Run it when no scan is
running.

1. **Get the newest tools and the approved version set:**

   ```sh
   git pull
   ```

   (Downloads the newest `cybercover_ops`, including the approved `cybercover.lock.json`. If it
   reports local changes, someone edited files here; ask the developer before going on.)
2. **Install it:**

   ```sh
   ./ops apply
   ```

   The tools:

   - refuse if scans are running (`./ops apply --force` overrides this; scans in progress may then
     fail);
   - check this machine's configuration (`.env`) against the new versions, because it may differ
     from the test server's. A problem changes nothing and is printed;
   - switch the programs on this machine to the versions of the version set, prepare the extra modules
     if this machine does not have them yet, and restart what changed;
   - print a status report after 3 minutes; "OK" on its last line means the new versions run.
3. **If something is wrong:** go back to the previously approved version set:

   ```sh
   git checkout HEAD~1 -- cybercover.lock.json
   ./ops apply
   ```

   Tell the developer; afterwards, `git checkout cybercover.lock.json` restores the file before the
   next `git pull`.

## f) Other tasks

### Starting, stopping, checking

| Command | What it does |
|---|---|
| `./ops start` | Starts everything at the approved versions, waits 3 minutes (a countdown; Ctrl+C skips it) and prints the status report. |
| `./ops status` | Checks that every component runs at the approved version, that nothing keeps restarting, that the containers can reach the internet, that both APIs answer and that the Cybercover modules are registered. "OK" on the last line means all is well; problems are marked `<-- problem`, minor notes `<-- warning`. |
| `./ops stop` | Stops everything. Scan results and settings are kept. |
| `./ops stop --emergency` | For a server that barely responds: stops everything forcibly. |

A reboot of the machine restarts everything automatically at the same versions.

### Downloading the newest tools

On the test server, before an upgrade:

```sh
git pull             # downloads the newest cybercover_ops and the approved version set
./ops status
```

If `git pull` reports local changes to `cybercover.lock.json`, the last upgrade of this server has not
been approved yet: approve it first (below). If `status` reports that a program differs from the
version set (the approved set changed meanwhile), run `./ops apply` before `./ops update`.

### Approving a version set

After a successful upgrade on the test server, its `cybercover.lock.json` contains the new versions.
Approving means publishing this file in the `cybercover_ops` repository on GitHub, so production can
download it.

- **If the test server may publish to GitHub:**

  ```sh
  git diff cybercover.lock.json          # shows what changed
  git commit -m "Approved versions: <short description>" cybercover.lock.json
  git push
  ```

- **Otherwise** send the developer the output of `cat cybercover.lock.json`; the developer publishes
  it. Then, on the test server, `git checkout cybercover.lock.json && git pull` makes its copy match
  the published one.

### If an upgrade goes wrong

On the test server, right after an upgrade:

```sh
./ops rollback
```

It shows what it will restore, asks, then switches back to the versions that ran before the last
upgrade. Running it again undoes the rollback. On production, see step 3 of d) and e).

### Accessing the Artemis web interface

The interface is not reachable from the internet. From your computer, open a secure tunnel to the
server (it asks for the server password; afterwards it shows nothing and keeps running):

```sh
ssh -N -L 15000:127.0.0.1:5000 -p <ssh port> <user>@<server>
```

Then open `http://localhost:15000` in your browser and log in with `FRONTEND_USERNAME` and
`FRONTEND_PASSWORD` from the server's `.env`. Close the tunnel with Ctrl+C.

### HTTPS access for the portal

The portal reaches two addresses: `https://<domain>/api/...` (Artemis) and `https://<domain>/cybercover/...`
(reports). Every other address returns "not found". Settings in `local.conf` (never published):

| Setting | Meaning |
|---|---|
| `domain` | the server's DNS name |
| `tls` | `acme`: a free, trusted Let's Encrypt certificate (normal use); `acme-staging`: a test certificate, for the first start of a new server; `internal`: a self-made certificate, for a developer laptop |
| `allow` | optional: the only IP addresses or ranges allowed to connect, e.g. the portal's. Empty: everyone (both APIs still require the API token). |
| `http_port`, `https_port` | 80 and 443 on a server |

After changing `local.conf`, run `./ops start`. Without `local.conf` the platform runs without HTTPS
access (e.g. on a laptop).

**First start of a new server:** with `tls = acme-staging`, run `./ops start`; after a minute,
`docker logs artemis-cybercover-proxy-1 2>&1 | grep -i 'certificate obtained'` should print a line.
Then set `tls = acme` and run `./ops start` again. From another computer, check:
`https://<domain>/` returns "not found" (404) without a certificate warning, and
`http://<domain>:5000/` does not connect.

### Freeing disk space

Every Artemis upgrade adds about 7 GB of program files. Once the new version runs well:

```sh
./ops prune
```

It lists the files of older versions and asks before removing them. It keeps the current version,
the one before the last upgrade, and the previously approved Artemis version, so going back still
works without a long download. Other software on the machine is not touched.

### Emergency stop

If the server barely responds and `./ops stop` hangs:

1. `./ops stop --emergency`
2. If that hangs too: `sudo systemctl restart docker`, then `./ops stop` again.
3. Last resort: reboot the machine.
4. Start again with `./ops start`.

**Never** run `docker compose down -v` or `docker system prune --volumes`: they delete the scan
results, the vulnerability check definitions and the HTTPS certificates.

### Developer machine

- Work on the add-ons without any special mode: their code on disk is used directly. After a change,
  restart the module, e.g. `docker compose -p artemis restart karton-cybercover-nuclei`.
- `./ops start --dev`, `./ops status --dev` and `./ops checkout --dev` allow the add-ons to differ from
  the version set (work in progress); Artemis and everything else must still match.
- For HTTPS on a laptop: `domain = artemis.localhost`, `tls = internal`, `http_port = 8080`,
  `https_port = 8443` in `local.conf`. Names ending in `.localhost` need no DNS entry.
- Database console: `docker compose -p artemis exec postgres psql -U postgres artemis`.
- To approve versions chosen by hand (e.g. add-on versions just published): `./ops pin` writes the
  version set from the programs currently on disk; then `./ops build-extra` and `./ops start`, test,
  and publish the file.

## Troubleshooting

| What you see | What it means and what to do |
|---|---|
| `status`: a module `restarted Nx ... <-- problem` | It keeps crashing. `docker logs --tail=40 <name>` shows why; send it to the developer. Right after `start`, run `./ops status` again in a few minutes: modules that download data at start sometimes need a second try. |
| `status`: `... during start-up ... <-- warning` | A module needed a second try while everything started, and has run fine since. Nothing to do. |
| `status`: containers `cannot reach the internet` | Scans reach nothing. Usually Docker's network setting `"iptables": false` in `/etc/docker/daemon.json`: remove it, then `./ops stop`, `sudo systemctl restart docker`, `./ops start`. |
| `update` or `apply`: `tasks are pending` | Scans are running. Try again when they have finished. |
| `update`: `Tests failed` or `Configuration checks failed` | The new versions do not work with our add-ons or settings. Nothing was changed. Send the output (also in `logs/`) to the developer. |
| `update`: `not published on Docker Hub` | CERT-Polska has not published that Artemis version as a ready-made package. Run `./ops update` without a version, or choose another one. |
| The HTTPS certificate is not issued | `docker logs artemis-cybercover-proxy-1`. Check that the DNS name points at the server and port 80 is open at the hosting provider. Use `tls = acme-staging` while trying: Let's Encrypt limits real certificates to a few per week. |
| `does not look like the Artemis directory` | `cybercover_ops` must be inside the `Artemis` directory, and `Artemis/docker-compose.yaml` must exist. The message says which file is missing and how to restore it. |
| A command waits for a long time | Long downloads are normal. If an internal command hangs, the tools give up after 2 minutes (or an hour for downloads) and name it. |

## Reference

For developers and administrators who need the details.

### Commands

`-v` before a command (e.g. `./ops -v start`) prints every command it runs.

| Command | Details |
|---|---|
| `install` | Clones the missing repositories, then `checkout`. |
| `checkout` | Checks out the lock's commits (detached HEAD). Refuses, changing nothing, if a checkout has local changes. |
| `build-extra` | Builds the Artemis-modules-extra images FROM the pinned Artemis image, verifies the base layers and tags them `cybercover-extra/<service>:a<artemis 12>-e<extra 12>`. `--no-cache`. |
| `start` | Writes the proxy configuration, pulls missing pinned images by digest, retags the extra images, `compose up -d --remove-orphans --no-build --pull never`, waits (`--wait`, default 180 s) and runs `status`. |
| `status` | Checkouts and container images against the lock; restarts (autoarchiver restarts once per `AUTOARCHIVER_INTERVAL_SECONDS` by design; restarts within 10 minutes of creation are a warning after 5 stable minutes); outbound TLS to github.com from `web`; `/api/analyses`, `/cybercover/posture`, registration of `cybercover_nuclei` and `cybercover_port_scanner`. Exit status 1 on a problem. |
| `stop` | `compose down --remove-orphans` with all profiles, then removes leftover project containers. Never `-v`. `--emergency`: `docker update --restart=no` and `docker kill` first. |
| `pin` | Writes the lock from the current checkouts; third-party digests are kept unless `--refresh`. |
| `update` | See below. Options: `--artemis-only`, `--cybercover-only`, `--artemis/--extra/--incremental/--reports <commit>`, `--refresh` (re-pull third-party images), `--no-cache`, `--skip-tests` (exceptional, logged), `--yes`, `--wait`. |
| `rollback` | Swaps `cybercover.lock.json` with `cybercover.lock.previous.json`, checks out and starts. `--yes`. |
| `apply` | Runs a committed lock: configuration checks against this machine's `.env` in temporary worktrees, checkout, missing extra images, `start`. `--force` skips only the pending-task check. |
| `prune` | Removes `certpl/artemis:<commit>` and `cybercover-extra/*` images that belong to none of: the current lock, `cybercover.lock.previous.json`, the newest earlier lock in this repository's history with other images. `--yes`. |

`update` in detail:

1. refuses while Artemis has pending tasks (`/api/num-queued-tasks`) or the checkouts differ from the
   lock;
2. fetches the four repositories; Artemis: the newest commit of `main` with a published
   `certpl/artemis:<commit>` image (searching back up to 30 commits); the others: newest `main`;
3. creates the candidate as git worktrees under `.candidate/` and runs the configuration checks:
   `MODULES_DISABLED_BY_DEFAULT` in `.env` against Artemis' new default plus both Cybercover modules;
   no restored `artemis/modules/api_scanner.py`; `AUTOARCHIVER_MIN_AGE_SECONDS_NOT_INTERESTING` covers
   `CYBERCOVER_FULL_SCAN_HOSTS_MAX_AGE_DAYS`; the reporter mounts of cybercover_reports match
   Artemis-modules-extra's; no WPScan service;
4. pulls the candidate image by digest and builds the extra images in the compose project
   `artemis-candidate`;
5. runs `tests/run_in_docker.sh` of both add-ons on the candidate's code and image (including
   `test_compat.py` and the known-positive scan); a failure prints the problems, the candidate commits
   and the Artemis commits touching the internals the add-ons use, changes nothing and exits 1;
6. prints the summary (commit logs, image digests, `env.example` diff) and asks;
7. checks the pending tasks again, saves `cybercover.lock.previous.json`, writes the lock, checks out,
   restarts the containers of add-ons whose commit changed (their code is mounted and loaded at
   start), and runs `start`.

Every `update`, `rollback` and `apply` writes `logs/<command>-<time>.log` with the output, the commands
and the Docker versions.

### What is pinned

| Component | Pinned by |
|---|---|
| Artemis, Artemis-modules-extra, both add-ons | git commit in the lock |
| Artemis image (Python packages, Nuclei engine, tools) | `certpl/artemis:<commit>` and its registry digest |
| Third-party images (postgres, redis, karton-system, karton-dashboard, s3mock, Caddy) | registry digest |
| Artemis-modules-extra images | built once per machine and lock by `build-extra`/`update`; their Dockerfiles fetch unpinned content, so two machines may get slightly different builds |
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
    ├── local.conf            per machine, not tracked (local.conf.example)
    ├── cybercover.lock.previous.json, logs/, .candidate/, .generated/   per machine, not tracked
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

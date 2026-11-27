# cybercover_ops

Runs Artemis, Artemis-modules-extra and the Cybercover add-ons (`cybercover_incremental`,
`cybercover_reports`) at versions pinned together in [`cybercover.lock.json`](cybercover.lock.json).
Upgrades are not part of this stage yet; see "Changing versions" for the manual procedure.

**This repository is public. Never commit `.env`, tokens, passwords or server addresses.**

## Why not `./scripts/start`

Do not run Artemis' `./scripts/start`, in either mode, on any machine that uses this tooling:

- `--mode=production` pulls `certpl/artemis:latest`, an uncontrolled upgrade to whatever CERT-Polska
  built last (it builds on every push to `main`);
- `--mode=development` builds an unpinned image locally, mounts the whole Artemis checkout over `/opt`
  in every Artemis-based container and publishes PostgreSQL on port 5432 on all interfaces;
- both rebuild the Artemis-modules-extra images, whose Dockerfiles fetch unpinned content.

Developing the add-ons needs no special mode: their code is mounted read-only from their checkouts,
so a change takes effect after `docker compose -p artemis restart <service>`.

## What is pinned

| Component | Pinned by |
|---|---|
| Artemis, Artemis-modules-extra, both add-ons | git commit in the lock file |
| Artemis image (Python packages, Nuclei engine, tools) | `certpl/artemis:<commit>` and its registry digest |
| Third-party images (postgres, redis, karton-system, karton-dashboard, s3mock, the Caddy proxy) | registry digest |
| Artemis-modules-extra images | built once by `./ops build-extra` from the pinned Artemis image and tagged `cybercover-extra/<service>:a<artemis>-e<extra>`; `start` never builds |
| Nuclei templates | **not pinned on purpose**: they are data and update daily |

The extra images are built locally, so two machines may get slightly different builds of the same
lock (their Dockerfiles fetch unpinned content). Each machine keeps its build until the lock changes.

## Layout

Clone this repository inside the Artemis directory, next to the other add-ons:

```
Artemis/                      Artemis checkout (docker-compose.yaml, .env)
├── Artemis-modules-extra/
├── cybercover_incremental/
├── cybercover_reports/
└── cybercover_ops/           this repository: ./ops, cybercover.lock.json
    ├── compose/proxy.yaml    added by ./ops to every compose command (proxy, port overrides)
    ├── local.conf            per machine, not tracked (see local.conf.example)
    └── .generated/           written by ./ops start, not tracked
```

This repository must never contain a `docker-compose.yml` in its root: Artemis includes every
`*/docker-compose.yml` (a test checks this). `ops` adds `compose/proxy.yaml` itself.

## Commands

Run from the `cybercover_ops` directory. They need Python 3.8+ (standard library only), git and Docker
with the compose plugin, on an x86_64 host.

| Command | What it does |
|---|---|
| `./ops install` | Clones missing checkouts, then `checkout`. |
| `./ops checkout` | Checks out the lock's commits (detached). Refuses, changing nothing, if any checkout has local changes. |
| `./ops build-extra` | Builds the Artemis-modules-extra images from the pinned Artemis image, verifies they are based on it, and tags them for the lock. Once per machine and lock. `--no-cache` to rebuild from scratch. |
| `./ops start` | Writes the proxy configuration, pulls missing pinned images by digest, then `compose up -d --remove-orphans --no-build --pull never`, waits (`--wait`, default 180 s) and runs `status`. Refuses if the checkouts differ from the lock or the extra images are missing. |
| `./ops status` | Compares the checkouts and every container's image with the lock; reports containers that are not running, have restarted, are missing, or do not belong to the compose files. Exit status 1 on any problem. |
| `./ops stop` | `compose down --remove-orphans`, then removes any remaining container of the project (inactive profiles, one-off `run` containers). Never removes volumes. |
| `./ops stop --emergency` | First disables restart loops (`docker update --restart=no`) and kills all containers, then as `stop`. For a server that barely responds. |
| `./ops pin` | Writes the lock file from the current checkouts and images (see below). |

`-v` before the command prints every executed command.

`start`, `status` and `checkout` take `--dev` on a developer machine: the add-on checkouts may then
differ from the lock (work in progress) and `checkout` leaves them alone. Artemis,
Artemis-modules-extra and all images must still match.

## First installation

```sh
git clone https://github.com/CERT-Polska/Artemis
cd Artemis
git clone https://github.com/allanjelly/cybercover_ops
cp env.example .env        # configure it: see the cybercover_incremental README, "Deployment"
cp cybercover_ops/local.conf.example cybercover_ops/local.conf   # HTTPS proxy: see below
cybercover_ops/ops install
cybercover_ops/ops build-extra
cybercover_ops/ops start
```

Review `.env` against the pinned commit's `env.example`; e.g. since SQLAlchemy 2.1
(Artemis `911150e1`) `POSTGRES_CONN_STR` must start with `postgresql+psycopg2://`. Do not set
`ARTEMIS_BUILD_IMAGE` in `.env`: `ops` sets it to the pinned image.

### Migrating an existing installation

1. `docker compose -p artemis down --remove-orphans` (or `./ops stop` once this repository is cloned).
2. Clone this repository into the Artemis directory and run `./ops checkout`. If it refuses because of
   local changes, inspect them (`git diff`), keep what is needed elsewhere (never in stock Artemis
   files) and discard them.
3. Remove the generated `docker-compose.dev.yaml` and `*/docker-compose.dev.yml` of development mode.
4. `./ops build-extra`, `./ops start`.
5. Optional: `docker image prune` removes the old, untagged local builds.

## HTTPS proxy and ports

Stock Artemis publishes its UI and API on `0.0.0.0:5000` over plain HTTP. With this repository:

- `web` (5000) and `cybercover-reports` (5001) are published on `127.0.0.1` only, on every machine;
- a Caddy proxy, when configured in `local.conf`, serves `https://<domain>/api/*` (Artemis API) and
  `https://<domain>/cybercover/*` (reports). Every other path, including the Artemis UI, gets 404.
  Port 80 redirects to HTTPS and answers the Let's Encrypt challenge;
- `allow` in `local.conf` optionally limits the proxy to some IP addresses or CIDR ranges (403 for
  others). Empty: any address. Both APIs require `API_TOKEN` either way.

`./ops start` generates `.generated/proxy/Caddyfile` from `local.conf`; a changed configuration
recreates the proxy container. Certificates, the ACME account and the internal CA are kept in the
volume `artemis_cybercover-proxy-data`. Do not delete it: Let's Encrypt limits how many certificates
it issues for a domain per week. Without `local.conf` (or with an empty `domain`) no proxy runs.

Docker Compose 2.24.4 or newer is required (`!override` in `compose/proxy.yaml`); `ops` checks it.

### Artemis UI from a laptop

The UI is reachable only on the server itself. Use an SSH tunnel; nothing graphical is needed on the
server:

```sh
ssh -N -L 5000:127.0.0.1:5000 -L 5001:127.0.0.1:5001 <user>@<server>
```

then open `http://localhost:5000` in the laptop's browser.

### A new server

1. An A record for the server's name; inbound 80 and 443 open.
2. `local.conf`: `domain = <name>`, `tls = acme-staging`; `./ops start`. Check that a (staging,
   untrusted) certificate is issued:
   `curl -sk -o /dev/null -w '%{http_code}\n' https://<name>/` gives 404, and
   `docker logs artemis-cybercover-proxy-1 2>&1 | grep -i 'certificate obtained'`.
3. `tls = acme`; `./ops start`. Then from another host:
   - `curl -s -o /dev/null -w '%{http_code}\n' -H "X-API-Token: ..." https://<name>/api/analyses` gives 200
     (a trusted certificate, no `-k`);
   - `https://<name>/` gives 404;
   - `curl -m 5 http://<name>:5000/` and `:5001` fail to connect.
4. Optionally `allow = ...`; `./ops start`; check 403 from an address not on the list.

### A developer machine

Let's Encrypt cannot reach a laptop, so use Caddy's internal CA. In `local.conf`:

```ini
domain = artemis.localhost
tls = internal
http_port = 8080
https_port = 8443
```

`*.localhost` resolves to the local machine without any DNS entry. After `./ops start`:

```sh
docker exec artemis-cybercover-proxy-1 cat /data/caddy/pki/authorities/local/root.crt > caddy-root.crt
H=https://artemis.localhost:8443
curl -s --cacert caddy-root.crt -o /dev/null -w '%{http_code}\n' -H "X-API-Token: $TOKEN" $H/api/analyses   # 200
curl -s --cacert caddy-root.crt -o /dev/null -w '%{http_code}\n' $H/                                         # 404
curl -s -o /dev/null -w '%{redirect_url}\n' http://artemis.localhost:8080/api/analyses                     # https://...:8443/...
```

With Docker Desktop, the proxy sees local requests as coming from the Docker network's gateway
(e.g. `172.19.0.1`), not from `127.0.0.1`: keep that in mind when testing `allow` locally.

## Changing versions (manual, until `update` exists)

On a developer machine, with the candidate commits checked out and tested
(`tests/run_in_docker.sh` in both add-ons, with `ARTEMIS_BUILD_IMAGE=certpl/artemis:<commit>`):

```sh
./ops pin              # writes cybercover.lock.json; keeps third-party digests unless --refresh
git diff cybercover.lock.json
./ops build-extra && ./ops start
```

Commit and push the lock file. On the server:

```sh
./ops stop
git pull               # in cybercover_ops
./ops checkout && ./ops build-extra && ./ops start
```

The previous lock file is in git history: to go back, check it out (`git checkout <old> --
cybercover.lock.json`) and repeat `checkout`, `start`. The extra images of earlier locks stay tagged,
so `build-extra` is not needed again for them.

## If something goes wrong

- `start` or `status` reports a restarting container: `docker logs --tail=40 <container>`.
- `autoarchiver` exits after every run (once per `AUTOARCHIVER_INTERVAL_SECONDS`, default an hour)
  and is restarted by Docker; `status` reports it only when it restarts more often than that.
- The proxy does not get a certificate: `docker logs artemis-cybercover-proxy-1`; check the A record
  (`getent hosts <name>`) and that port 80 is reachable from the internet. Go back to
  `tls = acme-staging` while debugging, to stay within Let's Encrypt's limits.
- `docker` commands hang even with `stop --emergency`: `sudo systemctl restart docker`, then
  `./ops stop` again; last resort: reboot.
- Never run `docker compose down -v` or `docker system prune --volumes`: the volumes hold the
  database, the Nuclei templates and the proxy's certificates.

## Tests

```sh
python3 -m unittest discover -s tests
```

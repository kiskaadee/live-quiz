# Host Deployment & Operator Runbook

This guide covers building, provisioning, operating, and recovering a hardened `lmsd` deployment on Linux and NixOS using the systemd templates in [`systemd/`](systemd/) and the out-of-band `lmsd-admin` CLI.

For system boundaries and acceptance criteria, see [Architecture Specification](../docs/architecture.md), [Acceptance Criteria Framework](../docs/acceptance-framework.md), and [CLI Contract (`learningctl`)](../docs/learningctl.md).

## 1. Architecture & Isolation Model

`lmsd` separates learner/agent IPC access from direct SQLite file ownership using dedicated POSIX accounts and strict filesystem permissions:

- **Service account (`lmsd:lmsd`):** Dedicated unprivileged system user and group that own the daemon process, database, and backups. Never run `lmsd` or `lmsd-admin` with root privileges.
- **IPC client group (`live-quiz`):** Learner OS users (and any agent harnesses running under those users) join `live-quiz` to connect to the private AF_UNIX socket. They cannot read or modify the SQLite database or backups directly.
- **Loopback-only HTTP:** `lmsd` serves the bundled offline SPA strictly on loopback (`127.0.0.1` or `::1`) and rejects non-loopback `--http-host` values at startup. HTTP routes never expose `rubric.json`, grading logic, or cross-assessment data.
- **CLI boundary:** `learningctl` communicates exclusively over AF_UNIX IPC (except offline `validate`) and never invokes `sqlite3`, `lmsd-admin`, or database provisioning/migrations.

Enforced filesystem paths and modes:

| Path | Owner:Group | Mode | Purpose |
| :--- | :--- | :--- | :--- |
| `/var/lib/live-quiz` | `lmsd:lmsd` | `0700` | Private state directory (`StateDirectory=live-quiz`, `StateDirectoryMode=0700`) |
| `/var/lib/live-quiz/lms.sqlite3` | `lmsd:lmsd` | `0600` | Unified SQLite database (WAL mode, `PRAGMA foreign_keys = ON`; `-wal`/`-shm` sidecars also `0600`) |
| `/var/lib/live-quiz/backups/` | `lmsd:lmsd` | `0700` | Local daily backup directory created on demand by `lmsd-admin` |
| `/var/lib/live-quiz/backups/*.sqlite3` | `lmsd:lmsd` | `0600` | Verified single-file SQLite backups (`journal_mode = DELETE`) |
| `/var/lib/live-quiz/backups/pre-change/` | `lmsd:lmsd` | `0700` | Pre-migration, pre-restore safety, and forensic copies isolated from daily `--keep 14` pruning |
| `/run/live-quiz` | `root:root` / systemd | `0755` | Runtime directory (`RuntimeDirectory=live-quiz`, `RuntimeDirectoryMode=0755`) |
| `/run/live-quiz/lmsd.sock` | `lmsd:live-quiz` | `0660` | Private AF_UNIX IPC socket (`SocketUser=lmsd`, `SocketGroup=live-quiz`, `SocketMode=0660`) |

## 2. Wheel Build & Installation

Build the offline Vite SPA first so Hatchling bundles `src/live_quiz/web/dist` into the wheel (`pyproject.toml` maps it to `live_quiz/web/dist`):

```bash
npm --prefix web ci && npm --prefix web run build && uv build --wheel
```

Verify the built wheel contains the SPA entrypoint and check the installed console scripts:

```bash
python3 -m zipfile -l dist/live_quiz-*.whl | grep 'live_quiz/web/dist/index.html'
```

Install into a dedicated virtual environment (for example `/opt/live-quiz/.venv`) or package it in a Nix profile/derivation:

```bash
sudo install -d -m 0755 /opt/live-quiz
sudo python3 -m venv /opt/live-quiz/.venv
# Install with resolved runtime dependencies (fastapi, pydantic, uvicorn):
sudo /opt/live-quiz/.venv/bin/pip install dist/live_quiz-*.whl
# Secondary option: use --no-deps only when runtime dependencies are already installed:
# sudo /opt/live-quiz/.venv/bin/pip install --no-deps dist/live_quiz-*.whl
```

Confirm all three console scripts exist in the environment:

```bash
ls -l /opt/live-quiz/.venv/bin/lmsd \
      /opt/live-quiz/.venv/bin/lmsd-admin \
      /opt/live-quiz/.venv/bin/learningctl
```

Make `learningctl` available on the learner's `PATH` (for example by symlinking `/opt/live-quiz/.venv/bin/learningctl` into `/usr/local/bin/learningctl` or installing via Nix).

## 3. Host Provisioning & Health Checks (`lmsd-admin`)

Create the dedicated service user/group and client group (imperative Linux example):

```bash
sudo groupadd --system lmsd
sudo useradd --system --gid lmsd --home-dir /var/lib/live-quiz --shell /usr/sbin/nologin lmsd
sudo groupadd --system live-quiz
sudo install -d -o lmsd -g lmsd -m 0700 /var/lib/live-quiz
```

Provision the SQLite database as `lmsd`. `provision` is idempotent: when `/var/lib/live-quiz/lms.sqlite3` does not exist it creates missing parent directories with mode `0700`, creates the database file with mode `0600`, and applies initial migrations. On an existing healthy database it enforces `0600`; on an existing `MIGRATION_REQUIRED` database it enforces `0600` **and applies pending migrations in place without creating a pre-migration backup** (for upgrading existing deployments, use `lmsd-admin migrate --backup-dir` instead). It fails closed on `CORRUPT`, `UNSUPPORTED_SCHEMA`, or `MISSING_OR_LOCKED`:

```bash
sudo -u lmsd /opt/live-quiz/.venv/bin/lmsd-admin provision \
  --db-path /var/lib/live-quiz/lms.sqlite3
```

Verify database health without mutating state:

```bash
sudo -u lmsd /opt/live-quiz/.venv/bin/lmsd-admin health \
  --db-path /var/lib/live-quiz/lms.sqlite3 \
  --json
```

### Fail-Closed Exit Codes

`lmsd-admin` and `lmsd` share the deterministic exit codes defined in `src/live_quiz/schemas/cli_contracts.py`:

| Exit Code | Error Code | Meaning |
| :---: | :--- | :--- |
| `0` | — | Command succeeded |
| `2` | `VALIDATION_ERROR` | Invalid CLI arguments or values (for example `--keep < 1` or non-loopback `--http-host`) |
| `10` | `NOT_PROVISIONED` | Database file does not exist at `--db-path` |
| `11` | `MISSING_OR_LOCKED` | Database path is inaccessible, permission denied, a directory, locked, or busy |
| `12` | `CORRUPT` | `PRAGMA quick_check` failed, backup verification failed, or SQLite reported a database error |
| `13` | `MIGRATION_REQUIRED` | Database `PRAGMA user_version` is older than the supported schema version |
| `14` | `UNSUPPORTED_SCHEMA` | Database `PRAGMA user_version` is newer than the supported schema version |

> **Note:** On a WAL-mode database in a read-only directory without `-shm`/`-wal` sidecars, SQLite cannot open the sidecars even with `?mode=ro`, so `health` fails closed with `MISSING_OR_LOCKED` (`11`).

## 4. Systemd Unit Installation (Linux)

Four hardened unit templates live under [`systemd/`](systemd/):

- [`lmsd.socket`](systemd/lmsd.socket): Creates `/run/live-quiz/lmsd.sock` (`Accept=no`, `ListenStream=/run/live-quiz/lmsd.sock`, `RuntimeDirectoryMode=0755`, `SocketMode=0660`, `SocketUser=lmsd`, `SocketGroup=live-quiz`, `RemoveOnStop=true`, `WantedBy=sockets.target`).
- [`lmsd.service`](systemd/lmsd.service): Runs `lmsd` as `User=lmsd` / `Group=lmsd` with `UMask=0077`, `NoNewPrivileges=true`, `ProtectSystem=strict`, `ProtectHome=true`, `PrivateTmp=true`, `PrivateDevices=true`, `StateDirectory=live-quiz`, `StateDirectoryMode=0700`, `ReadWritePaths=/var/lib/live-quiz /run/live-quiz`, and:
  - `--db-path /var/lib/live-quiz/lms.sqlite3`
  - `--socket-path /run/live-quiz/lmsd.sock`
  - `--http-host 127.0.0.1`
  - `--http-port 8765`
  - `--idle-timeout-s 300`
- [`lmsd-backup.service`](systemd/lmsd-backup.service): `Type=oneshot` unit running as `User=lmsd` / `Group=lmsd` with `UMask=0077` and strict sandboxing, invoking `lmsd-admin backup` with `--keep 14`.
- [`lmsd-backup.timer`](systemd/lmsd-backup.timer): Runs `lmsd-backup.service` on `OnCalendar=daily` with `Persistent=true`, `RandomizedDelaySec=15m`, and `WantedBy=timers.target`.

Copy the templates into `/etc/systemd/system/`:

```bash
sudo install -m 0640 packaging/systemd/lmsd.socket \
                       packaging/systemd/lmsd.service \
                       packaging/systemd/lmsd-backup.service \
                       packaging/systemd/lmsd-backup.timer \
                       /etc/systemd/system/
```

For virtualenv or Nix store installations, override `ExecStart=` with absolute binary paths using systemd drop-ins. Always clear `ExecStart=` on its own blank assignment line before specifying the replacement command:

```bash
sudo systemctl edit lmsd.service
```

```ini
[Service]
ExecStart=
ExecStart=/opt/live-quiz/.venv/bin/lmsd --db-path /var/lib/live-quiz/lms.sqlite3 --socket-path /run/live-quiz/lmsd.sock --http-host 127.0.0.1 --http-port 8765 --idle-timeout-s 300
```

```bash
sudo systemctl edit lmsd-backup.service
```

```ini
[Service]
ExecStart=
ExecStart=/bin/sh -c '/opt/live-quiz/.venv/bin/lmsd-admin backup --db-path /var/lib/live-quiz/lms.sqlite3 --dest /var/lib/live-quiz/backups/lms-$(date -u +%%Y%%m%%dT%%H%%M%%SZ).sqlite3 --keep 14'
```

*(Systemd interprets `%` specifiers in unit files, so `%%` is required inside `date -u +%%Y%%m%%dT%%H%%M%%SZ`.)*

Validate, reload, and enable the socket and backup timer:

```bash
sudo systemd-analyze verify \
  /etc/systemd/system/lmsd.socket \
  /etc/systemd/system/lmsd.service \
  /etc/systemd/system/lmsd-backup.service \
  /etc/systemd/system/lmsd-backup.timer
sudo systemctl daemon-reload
sudo systemctl enable --now lmsd.socket lmsd-backup.timer
```

### Runtime Behavior Notes

- **Active-session idle-exit guard (`AC-SVC-02`):** With `--idle-timeout-s 300`, `lmsd` exits cleanly after 300 seconds with no IPC activity *and* no `ACTIVE` attempt. While any attempt is `ACTIVE`, `lmsd` refreshes its idle timer and stays alive so monotonic timing and browser sessions are uninterrupted. When stopped while idle, the next connection to `/run/live-quiz/lmsd.sock` reactivates `lmsd.service` automatically via systemd `LISTEN_FDS` socket activation.
- **Loopback HTTP binding:** `--http-host 127.0.0.1 --http-port 8765` binds the quiz SPA strictly to IPv4 loopback. Use `::1` only if IPv6 loopback is explicitly desired; ensure port `8765` is free on the host (or override `--http-port`).

## 5. NixOS Deployment Guidance

On NixOS, declare the system user, client group, and systemd units declaratively using your packaged `live-quiz` derivation (shown below as `liveQuizPkg`). Keep `StateDirectory = "live-quiz"` and `StateDirectoryMode = "0700"`, and point `ExecStart=` directly at the Nix store binaries:

```nix
{ pkgs, liveQuizPkg, ... }:
{
  users.groups.lmsd = {};
  users.groups.live-quiz = {
    members = [ "<learner>" ];
  };
  users.users.lmsd = {
    isSystemUser = true;
    group = "lmsd";
    home = "/var/lib/live-quiz";
    createHome = true;
    homeMode = "700";
  };

  systemd.sockets.lmsd = {
    description = "live-quiz lmsd private AF_UNIX IPC socket";
    wantedBy = [ "sockets.target" ];
    socketConfig = {
      Accept = "no";
      ListenStream = "/run/live-quiz/lmsd.sock";
      RuntimeDirectory = "live-quiz";
      RuntimeDirectoryMode = "0755";
      SocketMode = "0660";
      SocketUser = "lmsd";
      SocketGroup = "live-quiz";
      RemoveOnStop = true;
    };
  };

  systemd.services.lmsd = {
    description = "live-quiz local LMS daemon (lmsd)";
    requires = [ "lmsd.socket" ];
    after = [ "lmsd.socket" ];
    serviceConfig = {
      Type = "simple";
      User = "lmsd";
      Group = "lmsd";
      UMask = "0077";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      StateDirectory = "live-quiz";
      StateDirectoryMode = "0700";
      ReadWritePaths = [ "/var/lib/live-quiz" "/run/live-quiz" ];
      ExecStart = "${liveQuizPkg}/bin/lmsd --db-path /var/lib/live-quiz/lms.sqlite3 --socket-path /run/live-quiz/lmsd.sock --http-host 127.0.0.1 --http-port 8765 --idle-timeout-s 300";
      Restart = "on-failure";
      RestartSec = 2;
    };
  };

  systemd.services.lmsd-backup = {
    description = "Scheduled verified SQLite backup for live-quiz lmsd";
    serviceConfig = {
      Type = "oneshot";
      User = "lmsd";
      Group = "lmsd";
      UMask = "0077";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      StateDirectory = "live-quiz";
      StateDirectoryMode = "0700";
      ReadWritePaths = [ "/var/lib/live-quiz" ];
      ExecStart = "${pkgs.runtimeShell} -c '${liveQuizPkg}/bin/lmsd-admin backup --db-path /var/lib/live-quiz/lms.sqlite3 --dest /var/lib/live-quiz/backups/lms-$(date -u +%%Y%%m%%dT%%H%%M%%SZ).sqlite3 --keep 14'";
    };
  };

  systemd.timers.lmsd-backup = {
    description = "Daily scheduled SQLite backup timer for live-quiz lmsd";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "daily";
      Persistent = true;
      RandomizedDelaySec = "15m";
      Unit = "lmsd-backup.service";
    };
  };
}
```

If you prefer not to set `createHome = true;` and `homeMode = "700";`, declare `systemd.tmpfiles.rules = [ "d /var/lib/live-quiz 0700 lmsd lmsd -" ];` instead so `/var/lib/live-quiz` exists before first-boot `lmsd-admin provision` or `lmsd-backup.timer` runs. Setting `StateDirectory = "live-quiz";` and `StateDirectoryMode = "0700";` on `systemd.services.lmsd-backup` also prevents `226/NAMESPACE` failures if `lmsd-backup.service` starts before `lmsd.service`.

If you reuse the raw unit files from `packaging/systemd/` instead of translating them to NixOS module options, apply `ExecStart=` overrides via drop-ins using `${liveQuizPkg}/bin/lmsd` and `${liveQuizPkg}/bin/lmsd-admin`. Because raw `packaging/systemd/lmsd-backup.service` omits `StateDirectory=live-quiz` and `StateDirectoryMode=0700`, either pre-create `/var/lib/live-quiz` (see Section 3) or add those directives in the `lmsd-backup.service` drop-in to avoid `226/NAMESPACE` failures if `lmsd-backup.service` runs first. Remember to run `lmsd-admin provision --db-path /var/lib/live-quiz/lms.sqlite3` as `lmsd` on first boot (or via a guarded activation/pre-start step).

## 6. Client Setup (`learningctl`)

Add the learner OS user to the `live-quiz` group (skip on NixOS if already listed in `users.groups.live-quiz.members`), then start a new login session so the supplemental group takes effect:

```bash
sudo usermod -aG live-quiz <learner>
```

By default, `learningctl` connects to `~/.local/state/live-quiz/lmsd.sock`, which is intended for single-user local development runs. Against the hardened system daemon, configure `LIVE_QUIZ_SOCKET_PATH` in the learner's shell environment (or pass `--socket-path` per invocation, before or after the subcommand):

```bash
export LIVE_QUIZ_SOCKET_PATH=/run/live-quiz/lmsd.sock
# Or per-command override:
learningctl --socket-path /run/live-quiz/lmsd.sock status --json --all
```

Run the isolation smoke check as the learner user:

```bash
# 1. IPC succeeds (and socket-activates lmsd if idle-stopped)
learningctl status --json --all

# 2. Direct filesystem access to the database is denied (EACCES)
test ! -r /var/lib/live-quiz/lms.sqlite3 && echo "OK: direct DB read denied"
```

## 7. Routine Operations & Recovery (`lmsd-admin`)

### Manual & Scheduled Backups

The `lmsd-backup.timer` unit triggers `lmsd-backup.service` daily. To run an ad-hoc verified online backup and prune older files (retaining the newest 14):

```bash
sudo -u lmsd /opt/live-quiz/.venv/bin/lmsd-admin backup \
  --db-path /var/lib/live-quiz/lms.sqlite3 \
  --dest /var/lib/live-quiz/backups/lms-$(date -u +%Y%m%dT%H%M%SZ).sqlite3 \
  --keep 14 \
  --json
```

Notes:

- `backup` opens the live database read-only, copies it via SQLite's online `backup()` API, runs `PRAGMA quick_check`, converts the staged artifact to `DELETE` journal mode (single self-contained file), fsyncs, atomically promotes it, and enforces mode `0600`.
- `backup` allows `MIGRATION_REQUIRED` databases so pre-upgrade backups succeed; it rejects `NOT_PROVISIONED`, `MISSING_OR_LOCKED`, `CORRUPT`, and `UNSUPPORTED_SCHEMA`.
- `--keep` must be `>= 1`. `prune_backups()` explicitly excludes the live `--db-path`, skips dotfiles and symlinks, and only considers regular files matching the destination suffix (`.sqlite3` by default) directly inside the destination directory.

> **Warning:** `prune_backups()` counts every `*.sqlite3` file directly inside `/var/lib/live-quiz/backups/`. Storing pre-migration (`*-pre-v*.sqlite3`), pre-restore safety (`*-pre-restore-*.sqlite3`), or corrupt forensic (`*-pre-restore-corrupt-*.sqlite3`) artifacts directly in `/var/lib/live-quiz/backups/` causes daily `--keep 14` retention to evict them. Always write those artifacts to a separate subdirectory such as `/var/lib/live-quiz/backups/pre-change`.

### Schema Migrations

Pause socket activation and the backup timer during maintenance so client requests or scheduled backups do not run mid-migration. Because `lmsd-backup.service` is `Type=oneshot`, an in-flight backup reports `activating` (and a prior failed run reports `failed`); wait until it is no longer `activating` before proceeding:

```bash
sudo systemctl stop lmsd.socket lmsd.service lmsd-backup.timer
# Wait if a Type=oneshot backup run is currently activating:
while [ "$(systemctl is-active lmsd-backup.service || true)" = "activating" ]; do sleep 1; done

sudo -u lmsd /opt/live-quiz/.venv/bin/lmsd-admin migrate \
  --db-path /var/lib/live-quiz/lms.sqlite3 \
  --backup-dir /var/lib/live-quiz/backups/pre-change \
  --json

sudo -u lmsd /opt/live-quiz/.venv/bin/lmsd-admin health \
  --db-path /var/lib/live-quiz/lms.sqlite3 \
  --json

sudo systemctl start lmsd.socket lmsd-backup.timer
```

When a migration is needed and `--backup-dir` is supplied, `migrate` creates a verified pre-migration backup named `<stem>-pre-v<target-version>-<timestamp>.sqlite3` (where `<target-version>` is `CURRENT_SCHEMA_VERSION`, e.g., `lms-pre-v1-<timestamp>.sqlite3` when migrating from v0 to v1) before applying schema updates. If the schema is already current, `migrate` skips creating a redundant backup while still enforcing `0600` on the database and WAL sidecars.

### Verified Atomic Restore

Stop `lmsd.socket`, `lmsd.service`, and `lmsd-backup.timer` (waiting if an in-flight `Type=oneshot` `lmsd-backup.service` run reports `activating`; a prior failed run reports `failed`), then restore from a known-good backup with `--pre-restore-backup-dir` pointing to `/var/lib/live-quiz/backups/pre-change`:

```bash
sudo systemctl stop lmsd.socket lmsd.service lmsd-backup.timer
# Wait if a Type=oneshot backup run is currently activating:
while [ "$(systemctl is-active lmsd-backup.service || true)" = "activating" ]; do sleep 1; done

sudo -u lmsd /opt/live-quiz/.venv/bin/lmsd-admin restore \
  --backup-path /var/lib/live-quiz/backups/<file>.sqlite3 \
  --db-path /var/lib/live-quiz/lms.sqlite3 \
  --pre-restore-backup-dir /var/lib/live-quiz/backups/pre-change \
  --json

sudo -u lmsd /opt/live-quiz/.venv/bin/lmsd-admin health \
  --db-path /var/lib/live-quiz/lms.sqlite3 \
  --json

sudo systemctl start lmsd.socket lmsd-backup.timer
```

Fail-closed and forensic guarantees of `restore`:

- Validates `--backup-path` before creating directories or modifying `--db-path`. Invalid backups fail closed with zero side effects.
- Stages the restored file inside `db_path.parent` (same filesystem for atomic `os.replace`), checks `PRAGMA quick_check`, converts to `DELETE` journal mode, fsyncs, removes stale `-wal`/`-shm` sidecars, sets mode `0600`, and fsyncs the parent directory.
- If the live database is locked, busy, or inaccessible during the pre-restore safety backup, `restore` fails closed with `MISSING_OR_LOCKED` (exit `11`) without capturing a raw copy or overwriting the live database.
- When `--pre-restore-backup-dir` is set and the live database already exists, `restore` saves a `0600` verified pre-restore safety backup named `<stem>-pre-restore-<timestamp>.sqlite3` for a healthy/accessible live database. If the live database is corrupt, `restore` instead preserves a `0600` raw forensic copy (`<stem>-pre-restore-corrupt-<timestamp>.sqlite3` plus any `-wal`/`-shm` sidecars) inside `--pre-restore-backup-dir` before promoting the verified backup.

## 8. Optional Off-Host Encrypted Backup Sync (`age` / `restic`)

Local backups under `/var/lib/live-quiz/backups/` are **plaintext** single-file SQLite databases (`journal_mode = DELETE`) protected at rest solely by `0600` `lmsd:lmsd` ownership and host full-disk encryption (for example LUKS). Encrypt backups externally before transferring them off-host.

### Encrypt a single backup with `age`

```bash
# Encrypt using a recipient public key before uploading off-host
sudo -u lmsd sh -c 'umask 077 && age -r age1<recipient-public-key> \
  -o /var/lib/live-quiz/backups/<file>.sqlite3.age \
  /var/lib/live-quiz/backups/<file>.sqlite3'
```

### Snapshot the backup directory with `restic`

```bash
# Run as lmsd (or root) with RESTIC_REPOSITORY and RESTIC_PASSWORD_FILE set (readable by lmsd, e.g. 0400/0600 owned by lmsd); never grant unprivileged users direct read access to /var/lib/live-quiz/backups.
sudo -H --preserve-env=RESTIC_REPOSITORY,RESTIC_PASSWORD_FILE -u lmsd restic backup /var/lib/live-quiz/backups
```

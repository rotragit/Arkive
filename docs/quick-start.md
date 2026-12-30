# Quick start on Unraid

This page gets Arkive running on an Unraid server and producing its first good backup. It takes about fifteen minutes plus the time of the first upload.

## 1. Install the container

Install Arkive from Community Applications if it is listed there. Otherwise add the template by hand from the Unraid terminal:

```bash
wget -O /boot/config/plugins/dockerMan/templates-user/my-Arkive.xml \
  https://raw.githubusercontent.com/islamdiaa/Arkive/main/unraid-template.xml
```

Then open the **Docker** tab, choose **Add Container** and pick **Arkive** from the template list.

The template sets up these mappings:

| Setting | Container path | Default host path | Mode | Why |
|---------|----------------|-------------------|------|-----|
| Web UI Port | `8200` | `8200` | tcp | The web interface and API |
| Config Directory | `/config` | `/mnt/user/appdata/arkive` | read-write | Arkive's database, keyfile, logs, dumps and restores |
| Docker Socket | `/var/run/docker.sock` | `/var/run/docker.sock` | read-only | Container discovery and database dumps |
| App Data | `/mnt/user/appdata` | `/mnt/user/appdata` | read-only | The app data to back up |
| Flash Drive | `/boot-config` | `/boot/config` | read-only | Unraid flash configuration backup |
| Local Backups | `/mnt/user/backups` | `/mnt/user/backups` | read-write | Destination for a local storage target |
| Restic Cache | `/cache` | `/mnt/user/appdata/arkive/cache` | read-write | restic metadata cache (safe to delete) |
| Timezone | `TZ` | `America/New_York` | variable | Time zone used by the schedules |

Before you click **Apply**:

- **Keep `--user 0:0` in Extra Parameters.** The template runs Arkive as root because the flash configuration and some app-owned SQLite files are only readable by root. Without it Arkive logs a warning at startup, and flash backups and some SQLite dumps fail, which makes runs `partial`.
- **Set `TZ` to your time zone.** Job schedules fire in the container's time zone.
- **Map every other share you want backed up.** The template only maps `/mnt/user/appdata`. To protect another share, such as `/mnt/user/documents`, add a path mapping with the same path on both sides and access mode read-only. Arkive can only back up paths it can see inside the container.
- **Leave the Local Backups mapping in place if you plan to use a local target.** A local target must be a host path mapped into the container. Arkive refuses a path inside the container's own filesystem, because those files disappear when the container is re-created (for example on every update).

Arkive refuses to start without the Docker socket. The container log then says `Docker socket required. Mount with -v /var/run/docker.sock:/var/run/docker.sock:ro`.

Keep port 8200 on your LAN. Arkive controls Docker on the host, so treat it like an admin console: see [Security and deployment model](security.md).

## 2. Run the setup wizard

Open `http://<your-server>:8200`. A fresh install opens the setup wizard, which asks for an encryption password, scans your containers, sets up a storage target and the schedules, and lets you choose directories. [Setup wizard](setup-wizard.md) explains each step.

Finish the wizard right after installing. Until it has run, anyone who can reach port 8200 could complete it and take over the instance.

At the end, the wizard shows your **API key** once. Save it in your password manager. You need it to sign in from another browser and for the API and CLI. A copy is also written to `/config/.api_key` (on the host: `/mnt/user/appdata/arkive/.api_key`).

## 3. After setup

The dashboard opens with a **Finish protecting this server** checklist. Work through it before you rely on Arkive. Each step ticks itself off once Arkive has seen it done, and [Finish protecting this server](setup-checklist.md) explains exactly what completes each one.

![Arkive dashboard after setup: the "Finish protecting this server" checklist with four of five steps done, above the system, last backup, storage and trust score cards](images/dashboard-dark.png)

1. **Run the first backup.** **Run first backup now** in the checklist, or **Run Backup** at the top of the dashboard, starts the Full Backup job. You can also choose any job under **Backups → Backup Now**. Watch the run on the **Backups** page. It should end as `success`; a `partial` run doesn't complete the step. If it ends as `partial`, the run lists what was missed. See [Troubleshooting](troubleshooting.md).
2. **Prove a restore works.** Once the first backup has completed, **Run restore test now** runs a restore drill, which loads recent database dumps into throwaway containers. See [Restore drills](restore-drills.md).
3. **Keep a copy off this server.** A local target on the same array protects against mistakes and corruption, not against losing the server. Add a cloud or SFTP target. See [Storage providers](storage-providers.md).
4. **Add a notification channel** (Settings → Notifications) so failures and overdue backups reach you. See [Notifications](notifications.md).
5. **Save the recovery kit** (Settings → Recovery Kit). It holds the encryption password and the location of every repository. Without the password no snapshot can be opened, and the copy inside Arkive is lost with the server. See [Recovery kit](recovery-kit.md).

One more thing the checklist doesn't track: **set a heartbeat URL** (Settings → Monitoring) so an outside monitor alerts you when Arkive itself stops. See [Overdue backups and heartbeat](monitoring.md).

## Exclude files from watched directories

Open **Settings → Directories** to add or edit exclude patterns (one per line).
These filters apply to future file backups and are scoped to the watched path
as seen inside the Arkive container. They do not change existing snapshots.

For a watched path `/data/app-a`:

| Pattern | Effect |
|---------|--------|
| `*.log` | Files or directories with names ending in `.log`, at any depth |
| `cache/` | Entries named `cache` at any depth, including their contents |
| `./data/` | The `data` entry directly below `/data/app-a`, including its contents |
| `db/tmp` | The `db/tmp` entry relative to `/data/app-a` |
| `logs/**/old?.txt` | Matching names below `logs`, including directly inside it |

A bare name or wildcard matches at any depth. A leading `./` or a path with
multiple components anchors it to the watched root. A trailing slash does not
restrict a match to directories (restic matches names regardless of type).
Use `*` and `?` within a path component; `**` must be a whole component. Absolute paths, `..` components,
negation, bracket classes and backslash escapes are not accepted in these
scoped filters. If an existing saved list contains an invalid pattern, Arkive
ignores the entire list for that directory, backs it up without those filters,
and reports a warning (a successful upload is marked **partial**). The saved
list is left unchanged so you can edit it. New or edited lists must be valid.
Other directories' filters, job-level filters and internal storage exclusions
still apply.

On upgrade, Arkive clears saved lists matching exactly the old automatic
suggestions (`*.log`, `*.log` with `cache/`, or `*.log` with `cache/` and
`thumbs/`), regardless of order. These lists used to be stored without being
applied. Other saved lists are kept. Review them before your next backup:
they now actually exclude files. `*.log` is no longer suggested automatically
because it can match database write-ahead logs (for example LevelDB and RocksDB).
Only use it explicitly when you know those files are safe to omit.

Job-level filters retain their existing global restic syntax. Directory filters
are appended after job filters, followed by Arkive's internal storage exclusions.
An exclusion still applies when another enabled source includes the same path or
a parent/child of it: explicitly named sources that match a directory filter
are removed from the restic source list, because restic otherwise bypasses
filters on those targets. It does not apply to a disabled watched-directory entry,
or to another bind mount exposing the same files at a different path. Configure
all such aliases separately. Directory filters do not disable database discovery,
logical database dumps or other independent backup steps; use their own settings.
Avoid watching Arkive's own configuration directory or its ancestors with
filters that could exclude files under the dump directory. If a watched-directory
filter would exclude the entire dump directory, Arkive ignores that directory's
exclusion list and reports a warning instead of preventing the backup.
After changing filters, inspect the next snapshot and verify a restore.

## Other Docker hosts

Arkive is built for Unraid but runs on any Docker host. The [README](https://github.com/islamdiaa/Arkive#quick-start) has a Docker Compose file and a `docker run` command with the same mappings. On a host without an Unraid flash drive, Arkive skips the flash backup instead of failing it.

### Docker mount inventory

Under **Settings → Directories → Scan Docker mounts**, inspect the bind mounts
and volumes attached to running and stopped containers. Shared sources list
all consumers. This is a read-only scan, not a backup policy: watched directories
and jobs are unchanged. Unattached volumes are not included.

Arkive identifies its own container using Linux mountinfo and translates host
sources through its Docker mounts. Paths without a verified mapping, or paths
hidden by another mount, are reported as unavailable. Mount application data
read-only into Arkive to make it accessible; no additional mounts are created
by discovery. An accessible result checks only the root, not every descendant,
application consistency or actual snapshot coverage. On Unraid, the same
pool-to-user-share path rewriting as database discovery is used when no direct
host mount matches.
The rewritten source must still map through an actual Arkive mount; an existing
path alone is not enough. The host source shown remains the original Docker path.

Mounts used only by Arkive, system paths, sockets, tmpfs, Arkive config/cache,
conventional `/backups`, local
repositories and directories bearing `.arkive-exclude` are excluded from candidate
status. Existing arbitrary rclone remotes may point at local storage that cannot
be inferred from their name; review these and all other mounts before enabling
any future automatic backup policy. The inventory never enables backup itself.


Choose **Mosaic**, **Table** or **List**; the browser remembers your choice. The
mosaic uses three columns on desktop and adapts to screen size. Search by host
path, volume, container or policy and combine access, mount-type and policy filters.
The counters describe discovery and direct saved policies; they do not prove that
individual files are protected or reflect inherited filters. Policies are active
only with Automatic Docker Backup enabled.

Select a full/custom job and choose **Preview backup selection** to inspect the
current planner's selected roots, additional automatic roots, explicit exclusion
patterns (including internal storage filters) and warnings. Preview is authenticated,
read-only and uses the same source-selection logic as the real backup. It does not
run a dump, create or remove exclusion markers, upload data, or validate target
connectivity. Restic still applies cache tags and exclusion markers during traversal;
changes to files, settings or mount mappings can affect the real run. Refresh the
preview after changes and verify a restore before relying on backup coverage.


### Experimental automatic Docker file backups

Enable **Settings → General → Automatic Docker Backup** only after reviewing the
Docker mount inventory and storage targets. The setting is off by default and
persists in the existing settings database. Full and custom jobs scan Docker
again immediately before file upload, adding accessible application mounts to
the existing job and watched-directory paths. Database-only and flash jobs
retain their previous source selection. A shared source is selected once; an
already covered path is not added as a new explicit restic source. Single files
and named volumes are supported. No watched-directory rows are created.

An unavailable application mount or failed Docker discovery makes the job
partial even if the remaining data is uploaded successfully to every target.
Check the job's error message and activity log. A path is not proven protected
until a successful backup and restore have been checked. New mounts can appear
without restarting Arkive if they are visible through existing read-only mounts.

Existing watched-directory filters and positive job filters are retained. The
explicit-root check understands literal path components, `*`, `?` and `**`;
unsupported job filter syntax fails the automatic run rather than risking a
bypass. Ambiguous aliases, cache markers and overlaps with disabled watched
paths or excluded internal storage are handled conservatively. Watched-directory rows are not rewritten; disabling a watched entry is not a
recursive opt-out for an already monitored parent. Coverage history is recorded for new runs in the execution report.

For repository safety, all configured targets (even disabled ones) are checked.
Direct local paths and simple rclone aliases pointing to absolute local paths
are recognized; direct network backends such as pCloud are supported. Unknown
rclone wrappers, missing configurations or unverifiable overrides fail the run
before upload. A manual source overlapping a known local repository also fails
rather than ingesting the repository. Network endpoints must not expose the
repository through a separate application mount. This is a conservative safety
check, not a proof against arbitrary filesystem or Docker changes during a run.

Do not enable on production until a representative restore is verified. Generic
file backups are not database-consistency guarantees. Changing the set of source
paths may create additional restic retention groups; retention rules are unchanged.


### Persistent Docker mount exclusions

In **Settings → Directories**, scan Docker mounts and select **Edit mount policy**
for an application mount. Choose **Exclude entire mount** or enter relative
exclusion patterns (one per line, using the watched-directory syntax). Whole-mount
exclusion takes precedence. Saving an empty rule or removing the policy allows
inclusion again. Saved rules remain editable even when a container disappears.
The discovery status remains an accessibility assessment, not a coverage claim.

Policies apply only to full/custom file backups when Automatic Docker Backup is
on. They also filter explicitly configured manual sources and traversal through
parent directories, using all verified Docker host-to-Arkive mappings. A mount
excluded intentionally does not itself make the job partial. A separate source
that remains unavailable still makes the job partial. Rules do not disable native
database dumps, and do not retroactively erase data from older snapshots.

Bind rules identify the normalized Docker host path; volume rules identify the
Docker volume name, with the last saved host source as fallback when that volume
is absent from the container inventory. An anonymous replacement volume has a
new identity. Rules affect shared sources across all their consumers. Multiple
applicable exclusion rules are combined, never used to re-include files.

The rules are stored in the existing settings database and included in config
export/import. An invalid imported rule is rejected before settings are changed.
Concurrent edits in the mount editor require a reload rather than overwriting
another administrator's changes. With rules configured, unavailable discovery or
unverified own mappings fail the automatic job before upload. A policy cannot
exclude Arkive's dump directory. Do not edit Docker mappings during a backup;
review rules after host migration, and validate restores before production use.
Only aliases visible through Docker's inspected mappings are translated; arbitrary
host-side filesystem aliases are not a supported way to bypass or relocate a rule.


### Historical execution reports and live jobs

Open **Settings → Backup Jobs** to see the last start, completion, duration,
next scheduled run and status. Times are displayed in the browser's local time
zone. The page refreshes on backup events and periodically as a fallback.
Use **View execution report** or the backup history to open a run's details.

The report stores the exact file selection used by the run before the first
upload: manual and automatic roots, omitted roots, Docker decisions and their
reasons, consumers, saved mount policies, explicit filters and warnings. It does
not include repository configurations, credentials or Docker environments.
Database and flash refresh choices and recorded dump outcomes are separate.
Changes to later settings, names or policies do not rewrite the frozen plan.
Older runs and executions that stopped before planning have no recorded plan.

Each target shows the outcome returned by Restic, elapsed target operation time
(including initialization and upload preparation, but not retention), logical
bytes processed, files processed, and packed/unpacked new repository data when
reported. The legacy `upload_bytes` and `total_size_bytes` fields retain their
original logical-byte meanings; the latter sums across targets, not unique
protected bytes. Packed data added excludes protocol overhead and is not a
measurement of network traffic. Legacy zero target durations are unknown.

The existing snapshot refresh captures roots, explicit exclusions and tree ID
when the snapshot ID and both run/job tags match uniquely. A metadata match is
not a guarantee that every file under a root was readable. A successful sample
restore and hash is associated only with the exact full snapshot ID; it is not
full restore verification. If a listing fails or a snapshot has no captured
sample, the report says so rather than reconstructing evidence from live
settings. Independent restore tests remain necessary.

New report tables are created idempotently at startup; existing history is not
backfilled. Reports and snapshot evidence are deleted with their job history.
As with the existing run results, the self-backup of Arkive's database taken
before upload cannot contain results of that same upload; later self-backups
capture earlier completed reports.

# MenSo Memory

MenSo is a local memory service for AI assistants. SQLite stores session and observation data, and FTS5 indexes observations for text search.

## Run the local MCP server

From the MenSo directory, install the pinned Python dependencies into `.venv`:

```sh
.venv/bin/python -m pip install -r requirements.txt
```

### stdio (default)

```sh
.venv/bin/python mcp_server.py \
  --transport stdio \
  --project-dir /path/to/client-project \
  --database /path/to/memory.sqlite3
```

You can omit `--transport stdio`. In this mode, stdout is reserved for MCP.

### Streamable HTTP (local testing only)

```sh
.venv/bin/python mcp_server.py \
  --transport streamable-http \
  --port 8000 \
  --project-dir /path/to/client-project \
  --database /path/to/memory.sqlite3
```

Connect to `http://127.0.0.1:8000/mcp`, replacing `8000` if you choose a different port. The server binds only to `127.0.0.1`. HTTP is unauthenticated by default.

#### Opt in to a local Bearer token

Add `--http-auth-verifier /path/to/private/http-verifier` once to the HTTP command above. The option takes a file path, **never the token**, and is not available in stdio mode. Generate one high-entropy token (for example, URL-safe encoding of 32 cryptographically random bytes). Keep the token in the client's private secret store and configure the client to send `Authorization: Bearer <token>` on every `/mcp` request. Do not put the token in Git, command arguments, or logs.

The server file must be a regular, non-symlink file owned by the account running MenSo, with permissions exactly `0600`. Store only the SHA-256 digest of the token text (without the `Bearer ` prefix or a newline), as 64 hexadecimal characters with an optional final newline. An invalid file prevents startup. Authenticated mode suppresses runtime logging to avoid recording credentials, request bodies, or transport session IDs.

To rotate, prepare a new private verifier file for a new token, atomically replace the old file, and restart MenSo. The running process continues to accept the old token until it stops; there is no hot revocation.

**Keep this on loopback. Do not expose any HTTP mode through a proxy or tunnel.** The token itself does not separate client conversations or projects.

#### Opt in to OpenCode chat-bound writes

With `--transport streamable-http` and `--http-auth-verifier FILE`, add `--http-bind-opencode-chat`. MenSo uses the OpenCode chat ID in `ai.opencode/sessionID` request metadata for `mem_save` and `mem_session_summary`. If the metadata is missing or invalid, the write fails. A chat's internal ID is derived from the fixed project and the native chat ID, remains stable across restarts, and is separate from stdio session IDs. MenSo does not store or log the original ID from this metadata.

This separates writes and summaries for chats of one operator, **not access between users**. `mem_search` and `mem_context` still read the shared project. The chat ID does not authenticate requests, grant permissions, or select a project. HTTP still does not expose session closure, editing, or history.

#### Linux pilot: require the data volume

[`deploy/linux/menso.service`](deploy/linux/menso.service) is an example, not installed or enabled by the application. It assumes a dedicated `menso` user and group, a root-managed release at `/opt/menso/current`, and a project configured under `/etc/menso/project`. Use the private verifier described above, owned by `menso`.

Configure `/var/lib/menso` as the mount point of the intended data filesystem and set `MENSO_DATA_UUID=<filesystem-uuid>` in root-managed `/etc/menso/pilot.env`. Use the **filesystem UUID**, not the disk, partition, or cloud volume ID. The unit runs the preflight as `menso`; Linux util-linux `/usr/bin/findmnt` must be available and able to report the live volume's UUID to that user. Missing, unverifiable, and mismatched mounts block startup. `memory.sqlite3` must be directly under the mount, not a symlink.

Keep the underlying `/var/lib/menso` directory on the **root filesystem unwritable by `menso`**. Grant the service write access only on the mounted data filesystem. Keep paths and mount settings under administrator control, and stop MenSo before intentionally changing the mount. If changing the data path, update the mount unit dependency and both service commands together.

Before using this example, check it on a disposable Linux host with systemd. With a matching temporary volume and a synthetic Bearer, verify startup on `127.0.0.1:8000`. Repeat with the volume missing, a different UUID, or an escaping database symlink; startup must fail with no listener and no database creation. A syntax check alone does not establish this behavior. The loopback-only and no-tunnel warning still applies.

#### Linux pilot: create a verified local backup

Run the deployment command with an existing SQLite source and a new destination file:

```sh
.venv/bin/python -B deploy/linux/backup_sqlite.py \
  --source /var/lib/menso/memory.sqlite3 \
  --destination /path/to/private/backups/menso-copy.sqlite3
```

Specify each path option exactly once. Use an existing, canonical destination directory without symlinks, writable only by trusted users and on a filesystem that supports hard links. The command opens the source read-only and uses SQLite's backup API, including committed transactions still in the WAL. SQLite may use its normal WAL coordination files; the command does not write database records or checkpoint the source.

The command stages a private standalone database, checks `PRAGMA integrity_check`, calculates SHA-256, then publishes it with mode `0600` without replacing any existing path, including a symlink. Success prints JSON with `path` and `sha256`; errors exit nonzero without printing database contents. **The copy includes the entire database, not just the active project, and is not encrypted by the command.** Keep it in private, encrypted storage. This command does not upload, schedule, or restore backups.

#### Linux pilot: upload a verified backup

On the future pilot EC2, use the SHA-256 from the successful local backup command. Supply the configured bucket and a new object key under the configured backup prefix:

```sh
.venv/bin/python -B deploy/linux/upload_backup.py \
  --source /path/to/private/backups/menso-copy.sqlite3 \
  --sha256 "$BACKUP_SHA256" --bucket "$BACKUP_BUCKET" --key "$BACKUP_KEY"
```

The command stages a private copy beside the original so that AWS CLI receives exactly the bytes that were hashed. Keep the directory private, encrypted, and writable by the upload process, with room for one extra copy. A digest mismatch stops before AWS CLI runs. The original is never changed or deleted.

The command uses one `aws s3api put-object` in `eu-west-1` with `If-None-Match: *` and the Base64-encoded binary SHA-256 required by [AWS CLI `put-object`](https://docs.aws.amazon.com/cli/latest/reference/s3api/put-object.html). It does not list or read the bucket, use multipart upload, or retry a rejection. A key conflict returns an error, not success. The pilot uses the EC2 instance profile, not ambient credentials or profiles; it relies on the bucket's SSE-S3 default. [AWS CLI v2.17.34](https://github.com/aws/aws-cli/blob/2.17.34/CHANGELOG.rst#21734) is the minimum for the conditional option. Installing a supported AWS CLI v2 build in the ARM64 image and verifying the real upload and overwrite rejection are still pending.

#### Linux pilot: run a backup job every four hours (example)

[`deploy/linux/menso-backup.service`](deploy/linux/menso-backup.service) runs [`backup_job.py`](deploy/linux/backup_job.py) as `menso`. The [example timer](deploy/linux/menso-backup.timer) is scheduled for 00:00, 04:00, 08:00, 12:00, 16:00, and 20:00 UTC. There are no automatic retries or catch-up runs. Neither unit is installed or enabled by the application.

Use the same `/var/lib/menso` data mount and database as `menso.service`, and create `/var/lib/menso/.menso-backups` **on the mounted encrypted volume only**, owned by `menso` with mode `0700`. Do not create it on the underlying root filesystem. Keep the underlying mount directory unwritable by `menso`; do not force or lazy-unmount the volume during jobs. Set `MENSO_DATA_UUID`, `MENSO_BACKUP_BUCKET`, and `MENSO_BACKUP_PREFIX` in root-managed `/etc/menso/pilot.env`. Use the bucket and prefix configured in CloudFormation, with no leading or trailing slash on the prefix.

The job checks the volume and UUID before staging, creates a verified local copy, and passes its digest to a single upload under a new timestamped key. A failed stage exits nonzero and is logged as a service failure; it is not retried. The job cleans up only its own staging directory on success or handled failure. If the job is forcibly killed, inspect any leftover run directory before removing it. The job never deletes the live database. Real systemd and AWS integration must be tested separately before enabling the timer.

### Project and session settings

- `--project-dir` is the client's working directory, not the directory containing the server code. MenSo looks for `.menso/config.json` with a `project` field first, then falls back to the Git root name.
- `--database` selects the SQLite file. Its parent directory must already exist. MenSo creates the file on the first successful save if it does not exist.
- By default one server process uses one MenSo session, even across MCP connections. The OpenCode chat binding above and the stdio conversation binding below are explicit opt-ins.

The server exposes `mem_save(title, content)` (returns `id`), `mem_search(query)` (returns `observations`), and `mem_context()` (returns `sessions` and `observations`). The project, session ID, and database path are not tool arguments.

### Save a session summary

Call `mem_session_summary(content)` when the agent has written a checkpoint to help resume work later. MenSo stores the supplied text as the active session's latest summary and returns the `id` of a searchable observation. Use `mem_context()` to read the latest summary and `mem_search(query)` to find earlier ones.

Saving a summary does not end the session: `mem_save` can still add observations to it. MenSo does not generate summaries or decide automatically when to save them.

### Correct a memory by ID

On stdio with `--bind-opencode-session`, use the `id` returned by `mem_search`
and call `mem_update(id, title=..., content=...)`. Provide a nonblank title,
content, or both. The result contains `id` and `updated`; `updated: false`
means the supplied values matched what was already saved.

The editor must be in an open conversation in the same project. Correcting a
memory keeps its original ID and session and does not reopen that session.
Session summaries and old rows with an ambiguous summary title remain
readable but cannot be edited.

MenSo keeps the previous title and content in the local database with the
editing session and timestamp. `mem_search` searches only the current version,
not the history. An unchanged correction creates no history entry or session.

### Read a memory's history by ID

Start the **stdio** server with `--allow-memory-history`, then call
`mem_history(id)` with a memory ID from the active project. The tool returns
up to five prior versions, newest first. To continue, pass the returned
`next_before_version_id` as `before_version_id`, using the same memory ID.
No cursor is returned on the last page.

History can contain text that is no longer present in the current memory.
Reading it does **not** restore a version or change what `mem_search` finds.
An unknown memory, a memory from another project, and a memory without history
all return an empty list. This permission is off by default, is separate from
capture and prompt search, and is not available over HTTP.

History reads use local POSIX SQLite locks (macOS and Linux). If SQLite
cannot read the database without recovering WAL sidecar files, the tool
returns a read error instead of creating them.

## Configure the agent's memory protocol

The [memory protocol](AGENTS.md#memory-protocol) tells the agent when to recover context, search, save a durable fact, or leave a handoff. If your client does not read `AGENTS.md`, load that section into the client's project instructions. Connecting to MenSo over MCP makes the tools available; it does not save memories automatically.

### User message capture is not connected

MenSo has internal storage for user messages, but no client messages are captured by the server yet. Capture is off by default and can only be enabled by code when it creates a session context for the selected project. Project files and message arguments cannot enable it. There is no startup flag or MCP tool for capture, and stored messages are not returned by `mem_search` or `mem_context`.

A session created solely to store messages does not appear in recent memory context unless an observation or session summary is saved to it.

### Opt in to searching saved user messages (stdio only)

To let the agent see previews of messages already saved for the selected project, add `--allow-prompt-search` when launching the server in stdio mode. The server rejects this flag in Streamable HTTP mode. Project configuration and tool arguments cannot grant the permission. Without the flag, MenSo does not advertise `mem_search_prompts`.

The opt-in adds `mem_search_prompts(query)`. It returns up to 10 results, each with `id`, `session_id`, `created_at`, and a `preview` of up to 200 characters. Empty queries and queries containing NUL are rejected. Reading saved messages works even when capture is off and never enables capture. If the prompt index is missing, a normal MenSo write must initialize it; a search does not update the database.

### Optional local OpenCode v2 capture

The MenSo plugin is off by default and was tested with OpenCode v2.4.5.
From a trusted MenSo checkout with `.venv/bin/python`, add the plugin to your
**user** OpenCode configuration, not to the project configuration:

```json
{
  "plugins": ["file:///absolute/path/to/MENSO_MEMORY/plugin/opencode"]
}
```

Separately, create `~/.config/menso/opencode-capture.json` as a regular file
owned by your user with permissions `0600`. Only this file grants capture.
Use canonical absolute paths (for example, `pwd -P` for a project root),
with no symlinks. Keep both the authorization file and the database outside
the projects they authorize. The database's parent must already exist.

```json
{
  "/absolute/path/to/project": {
    "database": "/absolute/path/to/private/memory.sqlite3",
    "project": "my-menso-project"
  }
}
```

Use the corresponding MenSo project key if you want to search these records
later using a separately authorized stdio server. The plugin checks for an
exact runtime location and verifies each session through OpenCode before saving.
Open the authorized root directly; sibling locations and subdirectories are
not implicitly authorized. Reload the plugin after adding authorization.
Removing a mapping is checked before the next write.

Only newly enqueued user text is saved, once per native session and inbox item.
The plugin does not read history, store attachments or responses, or recover
messages missed while it was not listening. Capture does not enable search or
change the MCP session used by `mem_save` and `mem_session_summary`.

### Optional OpenCode conversation binding (stdio only)

For a **trusted local OpenCode client**, append `--bind-opencode-session` to the
MenSo stdio server command. The flag is off by default and is rejected with
`--transport streamable-http`. Without it, writes still use the server
process's session.

With the flag, `mem_save` and `mem_session_summary` use OpenCode's native
`ai.opencode/sessionID` request metadata, not a tool argument. Missing or
invalid metadata makes the write fail. The ID correlates conversations; it
**does not authenticate anyone** or authorize a different project, database,
or permission. Reads still use the project fixed at startup.

Capture is not required for binding. To have captured messages, observations,
and summaries share a session, configure capture separately for the same
MenSo project key and SQLite database. Existing sessions are not moved.

### Explicitly end an OpenCode session

1. If you want a handoff, ask the agent to save a summary first.
2. When you're ready to finish, run `/menso-close` in that conversation. It
   takes no arguments and posts a confirmation with the saved UTC timestamp
   without starting a model turn. Running it again reports the original time.

The local OpenCode plugin requires a separate private authorization file:
`~/.config/menso/opencode-close.json`. Use the same format as the capture
configuration above: a canonical project directory mapped to its `database`
and MenSo `project` key. Keep the file and database outside the authorized
project, use canonical absolute paths without symlinks, and set the file
permissions to `0600`. Use the same project key and database as the saved
session. Capture permission does not grant closure, and closure permission
does not enable capture.

The existing MCP alternative is `mem_session_end()` with no arguments over
bound stdio (`--bind-opencode-session`). It returns `session_id` and `ended_at`.
Neither path creates a session, generates a summary, or changes the existing
summary.

Existing sessions remain open when upgraded. Once closed, a session still
supports authorized reads, but no new observations, summaries or captured
messages can be saved to it. Deleting a chat, closing a window, reloading,
disconnecting MCP, or unloading the plugin does not end a MenSo session.

## Browse recent memories in the terminal

Use `~/.config/menso/tui-projects.json` to list the projects enabled for
reading in the TUI. Map each MenSo project key to an absolute SQLite
database path:

```json
{
  "notes": "/home/alex/.local/share/menso/notes.sqlite3",
  "work": "/home/alex/.local/share/menso/work.sqlite3"
}
```

The file must be a regular file owned by your user, not a symbolic link,
with permissions exactly `0600`. Empty or duplicate keys and relative
paths are rejected. A missing or invalid file is reported as an error;
MenSo does not create it or use the OpenCode capture or close files instead.

From the starting directory, MenSo looks for `.menso/config.json` first,
then uses the Git root name if there is no local config. It selects the
detected project only if that key is enabled; otherwise it returns the
list without selecting a project.

In an interactive terminal with MenSo available on your Python path, run
this from the project directory or a subdirectory:

```sh
python -m menso.tui
```

If running from a source checkout, set `PYTHONPATH` to the MenSo checkout
path before launching from another project's directory.

The TUI shows recent titles for the detected project, or opens the project
selector without opening a database if no enabled project was detected.

| View | Keys |
| --- | --- |
| Recent memories | Up/Down selects a title, `Enter` opens its detail, `/` opens search, and `p` opens the project selector. |
| Search input | Type a query and press `Enter` to search the current project. Blank queries are not submitted. `Esc` cancels; `p` and `q` are ordinary text here. |
| Search results | Up/Down selects a result, `Enter` opens its detail, `Esc` returns to recents, and `p` opens the project selector. |
| Memory detail | Up/Down scrolls the title, creation date, and wrapped content. `Esc` returns to the same selection and position in recents or search results. |
| Project selector | Up/Down moves, `Enter` switches projects, and `Esc` cancels without switching. |

Press `q` to quit outside search input. Cancelling the project selector
preserves the current search. Switching projects clears the query, results,
and selection, and returns to the new project's recent list. The TUI never
creates a database or session and does not edit memories.

## Exchange memories manually

Use `python -m menso.exchange` to transfer one project's memories between
two existing local MenSo databases. This is **manual exchange**, not
automatic synchronization. Every command requires an explicit database,
and export and import also require an explicit project.

**The JSON contains unencrypted memory text.** Treat it as private, keep it
outside shared directories and version control, and review it before sharing.

For example, to transfer the fictional `garden-demo` project's notes:

```sh
python -m menso.exchange migrate --database /example/menso/source.sqlite3
python -m menso.exchange export --database /example/menso/source.sqlite3 \
  --project garden-demo --output /example/private/garden-demo.json

python -m menso.exchange migrate --database /example/menso/destination.sqlite3
python -m menso.exchange import --database /example/menso/destination.sqlite3 \
  --project garden-demo --input /example/private/garden-demo.json
```

`migrate` prepares UUIDs for **all projects** in the selected database;
neither `export` nor `import` migrates automatically. Export creates a new
UTF-8 JSON file with permissions `0600`, without changing the source or
overwriting an existing file. Import reports inserted and skipped counts:
reimporting identical memories skips them, and a UUID conflict rejects the
entire import without overwriting existing memories.

## Verify

The integration tests launch real MCP clients and servers over stdio and loopback HTTP. They use temporary projects and databases outside the MenSo directory.

```sh
.venv/bin/python -B -m unittest discover -s tests -v
```

No cloud infrastructure, authentication, web interface, or database synchronization is included.

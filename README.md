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

#### AWS pilot network template (not deployed)

[`deploy/aws/pilot-network.json`](deploy/aws/pilot-network.json) defines only the private IPv4 network for `eu-west-1`. It does not create an instance, AMI, disk, bucket, IAM role, or tunnel document.

| Required parameter | What to confirm before deployment |
|---|---|
| `VpcCidr`, `SubnetCidr` | Approved IPv4 ranges; the subnet must fit inside the VPC range. |
| `AvailabilityZone` | Availability Zone name in `eu-west-1` for the target account. |
| `S3PrefixListId` | ID of the AWS-managed `com.amazonaws.eu-west-1.s3` prefix list, not a custom list. |
| `BackupBucketName`, `BackupPrefix` | Approved private backup bucket in `eu-west-1` and its object key prefix, without leading or trailing slash. |

Use the outputs `VpcId`, `PrivateSubnetId`, `PilotInstanceSecurityGroupId`, and `AvailabilityZone` when preparing the separate EC2 template. Use the private subnet and the pilot security group without adding a public address or extra security groups. The route table has only the VPC-local route and the S3 route supplied by the gateway endpoint. Systems Manager uses the `ssm` and `ssmmessages` interface endpoints with private DNS.

The EC2 security group allows outbound HTTPS only to the interface endpoint group and the supplied S3 prefix list. The separate endpoint ingress rule avoids a circular dependency. The endpoint group's explicit loopback-only egress rule suppresses AWS's default allow-all egress; responses to allowed connections are stateful. The S3 endpoint policy allows only `PutObject` over HTTPS beneath the approved backup prefix. It does not grant IAM permissions, provide restore access, or replace the future bucket policy for encryption and conditional writes. The AMI is prepared outside this network.

Run local checks with `.venv/bin/python -B -m unittest discover -s tests -p test_pilot_network.py -v` and, when installed, `cfn-lint -r eu-west-1 -t deploy/aws/pilot-network.json`. These checks do not verify account-specific parameters, endpoint connectivity, or effective permissions in AWS.

#### AWS pilot backup bucket template (not deployed)

[`deploy/aws/pilot-backups.json`](deploy/aws/pilot-backups.json) defines the backup bucket and bucket policy for `eu-west-1`. It blocks public access, requires HTTPS, and defaults to SSE-S3 (`AES256`). It creates no KMS key; the future writer should use the bucket default and have no KMS permissions for uploads. Both the bucket and its policy are retained on stack deletion or replacement. The 14-day lifecycle rule stays active on a retained bucket and expires objects only under `BackupPrefix/`; this pilot does not enable versioning or Object Lock. Lifecycle expiration is not an exact deletion deadline.

Use the same `BackupBucketName` and `BackupPrefix` as the network template. Supply `S3EndpointId` from the physical ID of the network stack's `S3Endpoint` resource. `BackupWriterRoleArn` is the future EC2 profile's IAM role ARN, and `BackupRestoreRoleArn` is the distinct IAM role used from the restore environment. Both roles must exist before creating the bucket policy; do not supply STS session ARNs. Keep each role's identity policy scoped to its job.

The writer can send a single HTTPS `PutObject` under `BackupPrefix/`, through the supplied endpoint, with `If-None-Match: *`. The bucket policy rejects missing or different conditional headers; S3 rejects a conditional write if the key already has a current object. Use new keys for new copies; the conditional check does not reserve expired keys. The writer cannot read, list, or delete backups. The restore role reads a selected key under the prefix without write, list, or delete access. Pass known keys to the restore environment and do not use the EC2's write-only endpoint for recovery.

The local checks are `.venv/bin/python -B -m unittest discover -s tests -p 'test_pilot_backup*.py' -v` and, when available, `cfn-lint -r eu-west-1 -t deploy/aws/pilot-backups.json`. Effective permissions, a rejected overwrite, and a restore from a separate environment still need testing in AWS. This template does not run or schedule backups.

#### AWS pilot compute template (not deployed)

[`deploy/aws/pilot-compute.json`](deploy/aws/pilot-compute.json) defines one EC2 instance and its separate encrypted `gp3` data volume for `eu-west-1`. It does not create the network, AMI, instance profile, or tunnel configuration.

| Required parameter | Source |
|---|---|
| `PilotAmiId` | Future approved EBS-backed Ubuntu 24.04 ARM64 image in `eu-west-1`, with MenSo and its backup timer disabled. Confirm the image architecture, root device, and that its block mapping leaves `/dev/sdf` free. |
| `ArmInstanceType` | Approved ARM64 size: `t4g.micro`, `t4g.small`, or `t4g.medium`. Confirm availability and AMI compatibility before launch. |
| `InstanceProfileName` | Existing approved EC2 instance profile name, not a role ARN. |
| `PrivateSubnetId`, `PilotInstanceSecurityGroupId`, `AvailabilityZone` | Matching outputs from the same pilot network stack. Use its IPv4-only subnet and do not attach extra security groups. |
| `DataVolumeSizeGiB` | Approved data volume capacity in whole GiB. |

The launch template requires IMDSv2 and requests no SSH key, public IPv4 address, IPv6 address, or user data. The instance uses the AMI's root mapping. The data volume is attached separately in the instance's actual Availability Zone; CloudFormation retains the data volume on stack deletion or volume replacement. Retention does not guarantee that the disk will be reattached automatically during instance replacement or reused by a new stack.

Record the `PilotInstanceId`, `PilotDataVolumeId`, and `AvailabilityZone` outputs. In a separate provisioning step, identify the attached disk by its EBS volume ID rather than assuming Linux exposes it as `/dev/sdf`. Inspect it before deciding whether it needs formatting, mount the expected filesystem at `/var/lib/menso`, and configure and check its filesystem UUID before enabling MenSo. Stop the service and unmount the data filesystem before any planned detach or replacement. The template does not format or mount disks or start MenSo.

Run local checks with `.venv/bin/python -B -m unittest discover -s tests -p test_pilot_compute.py -v` and, when available, `cfn-lint -r eu-west-1 -t deploy/aws/pilot-compute.json`. AWS-side AMI compatibility, Availability Zone offerings, attachment, and runtime verification remain separate checks.

#### AWS pilot instance role template (not deployed)

[`deploy/aws/pilot-instance-role.json`](deploy/aws/pilot-instance-role.json) defines one role trusted by EC2 and one instance profile containing only that role. The shared permissions are approved only for the synthetic-data pilot: SSM Agent and the backup job use the same credentials, not isolated identities. The template creates no operator, administrator, or restore role.

Use the stack in `eu-west-1` with SSM Agent 3.3.40.0 or later. The policy grants `ssm:UpdateInstanceInformation` for the node heartbeat and the four `ssmmessages` channel operations. The heartbeat is scoped to EC2 instance ARNs in the stack's account and Region (the instance ID does not exist when wiring the profile). `OpenDataChannel` is scoped to account and Region session ARNs; the session ID is assigned at runtime. The other three channel operations require `Resource: "*"` because the [Amazon Message Gateway Service authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonmessagegatewayservice.html) lists no resource type for them. All agent operations require the stack's Region and the matching private VPC endpoint: `SsmEndpointId` for the heartbeat and `SsmMessagesEndpointId` for the channels. This is not the hybrid registration or State Manager policy; it grants no legacy `ec2messages`, session initiation, Run Command submission, or document modification permissions. See [SSM Agent messaging and heartbeat](https://docs.aws.amazon.com/systems-manager/latest/userguide/systems-manager-setting-up-messageAPIs.html).

The only S3 grant is HTTPS `PutObject` to `BackupBucketName/BackupPrefix/` through `S3EndpointId`, with `If-None-Match: *`. It grants no read, list, delete, artifact access, or permission to assume another role. Keep profile assignment restricted to the pilot instance and do not attach broader policies.

**Stack wiring:** Start with the network template using the approved bucket name and prefix; the bucket need not exist yet. Pass those same values to the role stack. From the network stack's resource list, pass the physical IDs of `SsmEndpoint`, `SsmMessagesEndpoint`, and `S3Endpoint` as `SsmEndpointId`, `SsmMessagesEndpointId`, and `S3EndpointId`, respectively. Pass the role stack's `BackupWriterRoleArn` output to the backup bucket stack, which also needs an independently approved restore-role ARN. Pass `InstanceProfileName` to the compute stack along with the network outputs once the AMI and required resources are ready.

Run local checks with `.venv/bin/python -B -m unittest discover -s tests -p test_pilot_instance_role.py -v` and, when available, `cfn-lint -r eu-west-1 -t deploy/aws/pilot-instance-role.json`. Still verify in AWS that the intended EC2 registers and opens agent channels with only these grants, and that only a conditional write through the specified endpoint succeeds; exercise denied read, list, delete, operator, and role-assumption requests separately.

#### AWS pilot tunnel template (not deployed)

[`deploy/aws/pilot-tunnel.json`](deploy/aws/pilot-tunnel.json) defines a Session Manager `Port` document and a separate, least-privilege operator role for `eu-west-1`. Use `PilotInstanceId` from the compute stack and the exact `OperatorPrincipalArn` of one approved IAM user or dedicated IAM role; do not use a shared principal. The instance keeps its separate EC2 profile. The template outputs `TunnelDocumentName` and `TunnelOperatorRoleArn`.

The document fixes the destination to port `8000` on the same instance and exposes only `localPortNumber` (default `8000`). The operator must explicitly select `TunnelDocumentName`. The instance grant requires `ssm:SessionDocumentAccessCheck` to be true and the role grants `StartSession` on only this document, not the [default shell document](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-sessiondocumentaccesscheck.html) selected when the name is omitted. No shell, SSH, remote-host forwarding, Run Command, document editing, resume, or EC2 administration is granted. Opening the data channel and terminating a session require [the AWS-supplied owner and target tags](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-examples.html#restrict-access-example-user-sessions) to match the caller's `aws:userid` and the pilot instance. For assumed roles, ownership is based on role ID and role session name; do not share that identity or reuse its session names across operators.

The tunnel does not replace MenSo authentication: the pilot still requires Bearer on `/mcp`, with the secret provisioned separately. No account access or tunnel has been enabled by this template in the repository.

Run local checks with `.venv/bin/python -B -m unittest discover -s tests -p test_pilot_tunnel.py -v` and, when available, `cfn-lint -r eu-west-1 -t deploy/aws/pilot-tunnel.json`. These are static checks, not effective AWS authorization. Before enabling pilot access, verify that the approved role can start and terminate its own tunnel, and that omitting the document, targeting another node, selecting a different document, supplying `portNumber` or `host`, or accessing someone else's session fails. Confirm the tunnel reaches only MenSo's loopback listener and that `/mcp` still rejects requests without a valid Bearer token.

#### Linux pilot image recipe (blocked on inputs)

The [input manifest](deploy/linux/pilot-image-inputs.json) records the current deployment files by step and SHA-256. It is intentionally incomplete and cannot drive an install. **Do not overwrite or use the step 29.10 `rc1` as the complete candidate:** it lacks the newer backup commands and units.

| Input | What must be approved before building |
|---|---|
| MenSo release | A new release ID and SHA-256 for each listed source file, including the schema and requirements, from the approved release. |
| Offline Python dependencies | A complete set of CPython 3.12 Linux ARM64-compatible wheels, including transitive dependencies. In `wheels`, map each versioned wheel filename to its SHA-256; put the files in the input directory's `wheels/` subdirectory. Do not copy a macOS virtual environment. |
| AWS CLI and SSM Agent | For each tool, set `mode`, exact `version`, and `sha256`. In `base` mode, add `path` for the approved preinstalled executable and hash its resolved file. In `local` mode, supply the approved `awscli-arm64.zip` or `amazon-ssm-agent-arm64.deb` in the input root and hash that installer instead. The minimum versions are AWS CLI 2.17.34 and SSM Agent 3.3.40.0; those floors are not approvals. Do not mix Snap and Debian installs of SSM Agent. |

Use an independently reviewed manifest and local inputs from trusted sources; hashes verify the bytes against that manifest, not the publisher's identity. Keep source and deployment paths as listed. The recipe is for a **fresh, disposable, network-disconnected Ubuntu 24.04 ARM64 builder**, as root, with CPython 3.12 and `venv` support, systemd, util-linux, and any package prerequisites already present. Do not put credentials, data, or mounted data disks on the builder.

Once all inputs are approved, run **only on that builder**, not on the Mac:

```sh
/usr/bin/python3.12 -I -B deploy/linux/install_pilot_image.py \
  --manifest /path/to/approved-manifest.json --inputs /path/to/local-inputs
```

The installer verifies and stages the local inputs before installing anything. It installs only the listed wheels, without an index or dependency resolution, checks the installed packages, and records the manifest under the root-owned `/opt/menso/releases/<release>/`. It publishes `/opt/menso/current` only after a successful install. The `menso` system user cannot write the release. All three units are masked; the installer does not start or enable them, configure a project or a volume, or create a database or verifier. A failed build may leave partial files or packages: discard that builder instead of capturing it or retrying the recipe on it.

**After boot:**

1. Confirm all three MenSo units are masked. Identify and mount the intended encrypted data volume, verify its filesystem UUID, and keep the underlying root mount path unwritable by `menso`.
2. Configure the project and privately provision the Bearer verifier. Set `MENSO_DATA_UUID`, `MENSO_BACKUP_BUCKET`, and `MENSO_BACKUP_PREFIX` in `/etc/menso/pilot.env`; create `.menso-backups` only on the mounted volume. Confirm the instance profile and SSM Agent registration separately.
3. Unmask and start only `menso.service`. Verify its authenticated loopback listener. Only then unmask the backup service and timer, verify the backup path, and enable the timer. Follow the earlier mount and permission requirements.

The local Python tests use synthetic files and mocked commands. A real install and boot check on an authorized Ubuntu ARM64 builder, including package compatibility, ownership and effective systemd masks, are still required before capturing an AMI.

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

## Explore MenSo in the terminal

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

MenSo opens a dashboard for the detected project, with counts for visible
sessions, memories, and captured prompts. Prompt text is not shown. If no
enabled project is detected, the project selector opens without reading a
database. The dashboard never opens the other projects in the background,
even when multiple project keys share one database.

| View | Keys |
| --- | --- |
| Dashboard | `j`/`k` or Up/Down moves through the menu, `Enter` opens a view, `/` or `s` searches, and `v` opens sessions. |
| Recent memories | Preview observations, with active sessions first. `Enter` opens the detail, `t` opens the timeline around the selection, and `c` requests a clipboard copy. |
| Search input | Type a query and press `Enter` to search the current project. Blank queries are not submitted. `Esc` cancels; `p` and `q` are ordinary text here. |
| Search results | Browse ranked results. `Enter`, `t`, and `c` work as in recents; `Esc` returns to the previous view. |
| Memory detail | `j`/`k` or Up/Down scrolls wrapped content. Use `c` to copy, `t` for the timeline, or `Esc` to go back. |
| Timeline | Browse up to ten memories before and after the selected memory, within the active project. |
| Sessions and session detail | Active sessions are marked and listed first. `Enter` shows a selected session's memories in chronological order. |
| Project selector | `p` opens the selector. `Enter` switches projects; `Esc` cancels without opening the highlighted database. |

Use `h` to return to the dashboard and `q` to quit outside search input.
Confirming a different project clears the previous view stack. Copy sends
the selected memory to the terminal's clipboard handler only when you
press `c`; the terminal must allow OSC 52. The TUI does not create a
database or session, modify memories, or require a running server.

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

No cloud resources are deployed by MenSo. No web interface or database synchronization is included.

# RPC-3 Web UI

A small multi-device BayTech RPC-3 dashboard built with FastAPI, plain HTML/CSS/JavaScript, and a Pexpect Telnet adapter developed after inspecting the Python 3 `rpc3control` fork. No database, JavaScript build pipeline, or persistent application storage is required.

## Quick start

```sh
cp .env.example .env
chmod 600 .env
# Edit .env with your devices and a strong web password.
docker compose up --build -d
```

Open http://127.0.0.1:8080 on the Docker host (or use an SSH tunnel). Sign in with `WEB_USERNAME` and `WEB_PASSWORD`. The supplied Compose configuration publishes the port only on loopback. Start in read-only mode, verify each PDU's outlet numbering, names and states, then test an unused outlet before enabling control of real equipment.

## Configuration

All configuration is read from environment variables; Compose loads `.env` via `env_file`. No credentials are sent to browser JavaScript. For example:

```dotenv
WEB_USERNAME=admin
WEB_PASSWORD=replace-with-a-long-unique-password
UVICORN_LOG_LEVEL=info
PDU_ENABLE_CONTROL=false
PDU_IDS=rack1,rack2,rack3

PDU_RACK1_NAME=Rack 1
PDU_RACK1_HOST=192.168.0.10
PDU_RACK1_USERNAME=admin
PDU_RACK1_PASSWORD=
PDU_RACK1_PROTECTED=1,2

PDU_RACK2_NAME=Rack 2
PDU_RACK2_HOST=192.168.0.11
PDU_RACK2_USERNAME=admin
PDU_RACK2_PASSWORD=
PDU_RACK2_PROTECTED=1

PDU_RACK3_NAME=Rack 3
PDU_RACK3_HOST=192.168.0.12
PDU_RACK3_USERNAME=
PDU_RACK3_PASSWORD=
PDU_RACK3_PROTECTED=
```

The IP addresses are documentation placeholders. Substitute real DNS names or IPv4 addresses. Each lowercase identifier in `PDU_IDS` maps to an uppercase environment prefix; identifiers may contain letters, digits, and underscores, and must start with a letter. Device names are display labels. Empty PDU credentials are permitted when the device requires no login. Quote passwords appropriately for Compose's env-file parsing (single quotes preserve literal dollar signs). Protected outlets cannot be switched on, off, or rebooted through this application. Change `PDU_ENABLE_CONTROL` to `true` only when ready; recreate the service after editing configuration:

```sh
docker compose up -d --force-recreate
```

## Deployment and safety

- Run one replica and one Uvicorn worker. Per-device locks are process-local, and do not coordinate with other management applications or manual Telnet connections. Avoid configuring aliases for the same physical PDU.
- For Swarm, build and publish the image to a registry available to your nodes, replace the Compose `build` stanza with that image, and use one replica. The supplied Compose file is for local development, not a drop-in Swarm stack.
- Put the service on a private management network behind Traefik with HTTPS and suitable access restrictions. Do not expose the HTTP interface or the PDU's plaintext Telnet service to the Internet. HTTP Basic authentication is not encryption; the example HTTP URL is intended for localhost or a secure tunnel only.
- Environment variables may be visible to Docker administrators and through service inspection. Protect the `.env` file, never commit it, and restrict Docker access. This MVP does not implement Swarm secret-file support or per-user roles.
- No automatic polling or command retry. Each device is read once on page load, then on demand or after a command. Requests for the same device are serialized; different devices can be queried concurrently. Unknown or changed states block commands. A returned acknowledgement is not proof that a relay physically switched or that a reboot completed.
- The web service must reach TCP port 23. The adapter recognizes direct RPC-3 and administrator menu prompts, parses names with spaces, and reports missing outlets as unknown. Commands require matching selection and physical outlet numbers, including a fresh check in the command session. Unrecognized command responses are not retried. Confirm actual behavior with unused outlets before relying on power control.
- This is a convenience management interface, not a safety interlock. Protected outlet settings do not prevent commands issued outside this application.

### Container health check

The image checks `GET /healthz` on loopback every 30 seconds, with a
10-second start period, a five-second probe timeout, and three consecutive
failures required to mark the container unhealthy. The endpoint returns
only `ok` with HTTP 200 when the web application responds. It is deliberately
unauthenticated and does not contact PDUs, obtain device locks, or disclose
device information. All existing management endpoints require authentication.

A healthy container does not imply that any PDU is reachable. Use the
authenticated dashboard to monitor individual PDU status.

## Upstream and implementation

The original adapter used the Python 3 `rpc3control` fork. This revision replaces the incompatible session and parsing logic with a small direct Pexpect adapter based on the supplied F4.20A transcript and BayTech command documentation. The upstream module is no longer downloaded during the image build. Existing configuration and management endpoints are unchanged. Status reads do not issue power commands. Normal logs contain protocol stages rather than raw Telnet transcripts. Debug logging can expose bounded post-login power-command responses for troubleshooting.

## Tests

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

The tests inject a fake PDU adapter; they cover inventory isolation, authentication, CSRF, read-only mode, protected outlets, input validation, stale and unknown states, failures, and per-device concurrency. Additional protocol tests exercise a simulated Telnet dialogue using the supplied F4.20A format. No test contacts actual PDUs. The Docker build and live hardware behavior remain unverified.

### Login timeout diagnostics

Timeouts identify whether the initial prompt, response to the username, or response to the password was missing. Authentication traffic is not logged.

### Initial Telnet prompt troubleshooting

The adapter waits five seconds for the first prompt, then sends one carriage
return if none appears. If this wake-up is treated as an empty username, one
initial `Invalid username` response is tolerated before credentials are sent.
After a wake-up username prompt, the adapter waits up to one second for a
queued empty-login rejection. If it arrives, a fresh username prompt is
required before transmitting the real username.
Actual credential rejection is not retried. If the initial prompt still times
out, compare interactive Telnet from inside the same container with the host
client. Leave power control disabled until status retrieval is verified.

### Power-command diagnostics

Set `UVICORN_LOG_LEVEL=debug` in the container environment and recreate the
service to enable detailed power-command logging. The default is `info`.
For example, with local Compose:

```sh
docker compose up -d --build --force-recreate
docker compose logs -f rpc3-webui
```

Debug messages include the device identifier, escaped transmitted commands,
expected response types, matched response type (or EOF/timeout), elapsed
times, and received text from Pexpect, including unmatched text on timeout.
They begin only after the outlet session is ready and a power command is
about to be issued. Authentication traffic and status-only exchanges are not
logged. Configured PDU username and password literals are redacted before
each diagnostic text is truncated to 2,048 characters (plus a truncation
marker). This is not a packet capture; Telnet negotiation bytes may be
consumed by the client.

Debug logs can contain outlet names, device responses, and other sensitive
operational information. Review and redact them before sharing, and restore
`UVICORN_LOG_LEVEL=info` after troubleshooting. Test only an outlet that is safe
to interrupt. A timeout does not prove that a command failed; inspect the
actual outlet state before attempting any further command. Diagnostics do
not change the command sequence, confirmation, timeout, or retry behavior.

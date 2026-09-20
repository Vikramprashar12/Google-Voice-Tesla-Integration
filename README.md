# Tesla Voice Command

Say a command to your phone, and the car does it.

Tasker sends one HTTPS request to a small Flask service on a GCP VM. The
service wakes the car if it is asleep, sends the command through Tesla's local
signing proxy, and returns the car's real answer.

One owner, one car. The Tesla-account side (OAuth, partner registration,
virtual key pairing, the proxy container) is in [SETUP.md](SETUP.md).

## How a command travels

```
Tasker ──HTTPS──▶ nginx :443 ──▶ gunicorn :8000 ──┬─▶ Fleet API   (state check, wake_up)
                                                  └─▶ proxy :4443 ─▶ Fleet API ─▶ car
                                                      (signs the command)
```

Reads and wake go straight to the Fleet API. Actual commands must be
cryptographically signed, which is the only reason the local proxy exists — a
2021 Model 3 will not accept an unsigned command.

The endpoint is private and authenticated. Requests that do not carry valid
credentials are refused, and the service accepts only a fixed set of known
commands.

## Layout

| File | What it does |
|---|---|
| [app.py](app.py) | The HTTP endpoint: request handling, validation, logging |
| [tesla_client.py](tesla_client.py) | Wake-and-poll, signed command sends |
| [registry.py](registry.py) | The command list and composite definitions |
| [auth.py](auth.py) | Tesla token persistence and renewal |
| [config.py](config.py) | Settings from `.env` |
| [refresh_token.py](refresh_token.py) | Manual one-shot token refresh |
| [systemd/tesla-voice.service](systemd/tesla-voice.service) | Keeps the app running and restarts it |
| [nginx/tesla-voice.conf](nginx/tesla-voice.conf) | Public TLS edge |

## Commands

| Command | Extra fields |
|---|---|
| `door_lock`, `door_unlock` | — |
| `flash_lights`, `honk_horn` | — |
| `auto_conditioning_start`, `auto_conditioning_stop` | — |
| `set_temps` | `driver_temp`, `passenger_temp` (15–28 °C) |
| `actuate_trunk` | `which_trunk`: `front` or `rear` |
| `heat_car` | `temp` (15–28 °C, applied to both zones, then starts climate) |
| `cool_car` | `temp` (15–28 °C, applied to both zones, then starts climate) |
| `vent_windows` | — (cracks all four windows) |
| `close_windows` | — (closes all four windows) |

`heat_car` and `cool_car` set an absolute target, taken from the caller's
`temp` field and applied to both zones. They drive the cabin to that setpoint;
they do not guarantee heating or cooling if it is already there. `temp` is
required — omitting it is an error, not a default.

Anything not on this list is refused.

## Request and response

```
POST https://tesla.vikramprashar.ca/command
Content-Type: application/json
(plus the required credential header)

{ "command": "heat_car", "temp": 22.0 }
```

```json
{
  "ok": true,
  "command": "heat_car",
  "steps": ["set_temps", "auto_conditioning_start"],
  "elapsed_seconds": 12.4,
  "result": { "response": { "result": true, "reason": "" } }
}
```

Failures return `{"ok": false, "error": "...", "detail": ...}` with an HTTP
status describing what went wrong — a bad request, a refused request, a car
that would not wake, or an upstream failure. Branch on the `ok` field.

**The response is synchronous.** A sleeping car adds up to ~40s before the
command lands, so set Tasker's HTTP timeout to **50 seconds** — anything less
will abandon a wake that was about to succeed.

## Configuration

All credentials and environment-specific values live in `.env`, which is
gitignored and never committed. Copy [.env.example](.env.example) and fill it
in.

`token.json` holds Tesla's rotating refresh token and is written atomically on
every renewal. It is the file that lets the service survive a restart, so
**back it up and never commit it**. Tesla invalidates the old refresh token the
instant it issues a new one; losing the current one means redoing the browser
authorisation by hand.

## Running it locally

```bash
pip install -r requirements-dev.txt
pytest                # 77 tests, no car or network required
python app.py         # dev server on 127.0.0.1:8000
```

The test suite covers the wake-poll loop, every error path, and token rotation
against stand-ins, so the logic can be changed without a car in the driveway.

## Deploying to the VM

Runs at `https://tesla.vikramprashar.ca` on a GCP e2-micro in us-east1 (app
under `/opt/tesla-voice`). The host, login user and IP are deliberately not
recorded here — this repo is public.

Deploying is two commands, both idempotent — run them again for any update:

```bash
deploy/push.sh <user>@tesla.vikramprashar.ca                 # from your laptop
ssh <user>@tesla.vikramprashar.ca 'cd ~/tesla-voice && sudo deploy/bootstrap.sh tesla.vikramprashar.ca you@example.com'
```

[push.sh](deploy/push.sh) ships the tree as a ~40K tarball over ssh, including
the files that are deliberately not in git and excluding the venv and bytecode.
[bootstrap.sh](deploy/bootstrap.sh) does the privileged half: packages, the
service user, the venv, the signing proxy container, nginx, the certificate,
and the systemd unit.

Pass `--no-tls` instead of a domain and email to set everything up without
nginx or certificates — useful for proving the app works on a box whose DNS is
not ready yet.

Check it came up:

```bash
curl -s https://tesla.vikramprashar.ca/health | python3 -m json.tool
ssh <user>@tesla.vikramprashar.ca 'journalctl -u tesla-voice -f'
```

The service runs with a single worker. That is a correctness requirement rather
than a tuning choice — some of its per-request state is held in process memory.

### Things that bit during the first deploy

- **Docker package conflict.** The VM had Docker from Docker's own repo, whose
  `containerd.io` conflicts with the `containerd` that Ubuntu's `docker.io`
  needs. Installing `docker.io` fails the whole apt transaction, so the
  bootstrap installs Docker only when none is present.
- **The proxy runs as a non-root uid.** The image is distroless, so the files
  it reads must be owned by that uid — otherwise it crash-loops at startup.
- **CRLF in `.env`.** Python strips carriage returns, so the app never noticed,
  but shell extraction of a value yields a trailing `\r` that silently breaks
  things downstream. `push.sh` now normalises it.
- **`http2 on;` needs nginx 1.25.1+.** Ubuntu 24.04 ships 1.24, where that
  directive fails `nginx -t` outright. The config uses `listen 443 ssl http2;`,
  which works on both.

## The partner public key

Tesla fetches your public key over HTTPS to verify domain ownership, and the
pairing link (`tesla.com/_ak/<domain>`) is built from the same host. It is
served from the VM at:

```
https://tesla.vikramprashar.ca/.well-known/appspecific/com.tesla.3p.public-key.pem
```

Serving it here rather than from GitHub Pages means the partner domain and the
command endpoint are one host with one certificate — no apex-versus-www DNS to
keep in sync across two providers, and nothing that breaks when a tunnel
restarts.

Note that the `*.pem` rule in [.gitignore](.gitignore), which exists to keep
private keys out of a public repo, also swallowed this file — the one `.pem`
that is *meant* to be published. There is now an explicit exception for it.

## The phone side

One Tasker HTTP Request action per command, all pointing at the same URL — only
the body changes:

- **Method:** POST
- **URL:** `https://tesla.vikramprashar.ca/command`
- **Headers:** the credential header, value taken from `.env`
- **Body:** `{"command": "door_lock"}`
- **Timeout:** 50

AutoVoice supplies the trigger phrase; the response's `ok` field is what to
show in the notification.

## Known unknowns

Tesla's own Fleet API rate limits are not yet confirmed. Watch for 429s coming
back from Tesla under repeated testing.

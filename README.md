# Tesla Voice Command

**TLDR: Say a command. The car does it.**

You talk to AutoVoice. Tasker sends 1 HTTPS request. The car executes.

## Stats

Asleep car, lights flashed: 16.8 seconds.

Awake car, lights flashed: 2.6 seconds.

Cabin set to 21°C, climate started: 2.5 seconds.

## Baseline Assumptions

You assume the car listens all day. It sleeps within 15m-30m (with sentry mode turned off). A sleeping car drops your first command.

Every request runs Wake-Then-Send.

## Wake-Then-Send

The car sleeps like a laptop lid. You open it before you type.

1. Read the car's state from Tesla.
2. Send a wake pulse when it sleeps.
3. Check for an awake car every 3 seconds, 10 times maximum.
4. Stamp the command with your private key.
5. Send the stamped command.
6. Return the car's own answer.

An awake car skips steps 2 and 3.

The car drops unstamped commands. A signature proves the command came from you. The local proxy is the rubber stamp. It holds your
key and signs every send.

The endpoint is private. Every request carries a credential. Values stay in `.env` and are never shared.

## Commands

**TLDR: Send 1 JSON body. Change 1 word per command.**

| Command                                             | Extra fields                              |
| --------------------------------------------------- | ----------------------------------------- |
| `door_lock`, `door_unlock`                          | none                                      |
| `flash_lights`, `honk_horn`                         | none                                      |
| `auto_conditioning_start`, `auto_conditioning_stop` | none                                      |
| `vent_windows`, `close_windows`                     | none                                      |
| `actuate_trunk`                                     | `which_trunk`: `front` or `rear`          |
| `set_temps`                                         | `driver_temp`, `passenger_temp` (15–28°C) |
| `heat_car`                                          | `temp` (15–28°C)                          |
| `cool_car`                                          | `temp` (15–28°C)                          |

`heat_car` and `cool_car` set both zones, then start climate. Send `temp` every time. A missing `temp` fails the request.

Both drive the cabin to your number.

Unlisted commands are refused.

## Send a command

**TLDR: POST JSON. Read the `ok` field.**

```
POST https://<your-domain>/command
Content-Type: application/json
(plus the credential header)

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

Failures return `"ok": false` and an `error` string. Branch on `ok`.

The response is synchronous. A sleeping car holds the line for 40 seconds.

## Set up the phone

**TLDR: 1 Tasker action per command. Only the body changes.**

1. Open Tasker.
2. Add an HTTP Request action.
3. Set the method to POST.
4. Paste the URL above.
5. Add the credential header from `.env`.
6. Paste the JSON body.
7. Set the timeout to 50 seconds.
8. Show the `ok` field in a notification.

Set 50 seconds. A 30-second timeout kills a wake that was 5 seconds from working.

AutoVoice supplies the trigger phrase.

## Run it locally

**TLDR: 3 commands. No car needed.**

```bash
pip install -r requirements-dev.txt
pytest                # 77 tests, no car or network
python app.py         # dev server on 127.0.0.1:8000
```

The tests cover the poll loop and every error path. Token rotation too.

Change the logic without a car in the driveway.

## Deploy

**TLDR: 2 commands ship the whole thing. Run them again to update.**

```bash
deploy/push.sh <user>@<your-domain>
ssh <user>@<your-domain> 'cd ~/tesla-voice && sudo deploy/bootstrap.sh <your-domain> <your-email>'
```

1. Run `push.sh` from your laptop.
2. Watch it ship a 40KB tarball of 26 files.
3. SSH into the box.
4. Run `bootstrap.sh` with your domain and email.
5. Watch it install packages, the venv, the proxy, nginx, and the certificate.
6. Curl `/health` to confirm.

```bash
curl -s https://<your-domain>/health | python3 -m json.tool
ssh <user>@<your-domain> 'journalctl -u tesla-voice -f'
```

Pass `--no-tls` to skip nginx and certificates. Use it when DNS is still propagating.

Both scripts are idempotent. Run them 10 times safely.

The service runs 1 worker. That is correctness, because per-request state lives in process memory.

## Known issues

**Docker package conflict.** The box already had Docker from Docker's repo. Installing Ubuntu's `docker.io` killed the whole apt transaction.
Bootstrap now installs Docker only when none exists.

**The proxy runs as a non-root uid.** The image is distroless. Files it reads must be owned by that uid. Wrong ownership crash-loops it at startup.

**CRLF in `.env`.** Python strips carriage returns silently. Shell extraction keeps a trailing `\r` and corrupts the value. `push.sh` normalises it
now.

**`http2 on;` needs nginx 1.25.1.** Ubuntu 24.04 ships 1.24. That directive fails `nginx -t` outright. The config uses `listen 443 ssl http2;`, which
runs on both.

## The partner public key

Tesla fetches your public key to verify domain ownership. The pairing link uses the same host.

```
https://<your-domain>/.well-known/appspecific/com.tesla.3p.public-key.pem
```

Serve it from the same host as the endpoint. 1 host, 1 certificate.

The `*.pem` rule in `.gitignore` swallowed this file. It is the 1 `.pem` meant to be published. There is an explicit exception now.

## Files

| File                                       | What it does                    |
| ------------------------------------------ | ------------------------------- |
| [app.py](app.py)                           | The HTTP endpoint               |
| [tesla_client.py](tesla_client.py)         | Wake, poll, and signed sends    |
| [registry.py](registry.py)                 | The command list                |
| [auth.py](auth.py)                         | Tesla token storage and renewal |
| [config.py](config.py)                     | Settings from `.env`            |
| [refresh_token.py](refresh_token.py)       | Manual one-shot token refresh   |
| [deploy/push.sh](deploy/push.sh)           | Ships the tree over ssh         |
| [deploy/bootstrap.sh](deploy/bootstrap.sh) | Builds the box                  |

## Credentials

`token.json` holds Tesla's rotating refresh token. Back it up. Never commit it.

Tesla kills the old refresh token on every renewal. Run the service in 1 place. Two copies fight and lock you out.

## Rate limits

Tesla's own rate limits are unconfirmed. Watch for 429 responses under repeated testing.

---

**Next: copy `.env.example` to `.env`, fill it in, then run `pytest`.**

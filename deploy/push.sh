#!/usr/bin/env bash
# Ship this project to the VM over ssh. Run from anywhere:
#
#     deploy/push.sh <user>@<vm-host>
#
# Lands everything in ~/tesla-voice on the VM, which needs no sudo. The
# privileged half (/opt, systemd, nginx, certs) is bootstrap.sh's job, and
# keeping them separate is what avoids the chicken-and-egg of needing the
# bootstrap script on a box you have not copied anything to yet.
#
# Uses tar over ssh rather than rsync, which is not installed on the Windows
# dev box, and an explicit include list rather than exclusions -- so a 200MB
# .venv or a stray __pycache__ can never ride along by accident.

set -euo pipefail

TARGET="${1:-}"
REMOTE_DIR="${2:-tesla-voice}"

if [[ -z "$TARGET" ]]; then
    echo "usage: deploy/push.sh user@host [remote_dir]" >&2
    exit 1
fi

cd "$(dirname "$0")/.."

# Code, config and docs. All of this is (or could be) in git.
FILES=(
    app.py auth.py config.py registry.py tesla_client.py refresh_token.py
    requirements.txt requirements-dev.txt
    systemd nginx deploy tests
    README.md SETUP.md
    .well-known
)

# Never in git, so ssh is the only way these reach the VM. token.json is the
# live rotating refresh token -- see the warning bootstrap.sh prints.
SECRETS=(
    .env
    token.json
    tesla-proxy/config
)

for path in "${FILES[@]}" "${SECRETS[@]}"; do
    if [[ ! -e "$path" ]]; then
        echo "missing, refusing to push a partial tree: $path" >&2
        exit 1
    fi
done

echo "Shipping $(( ${#FILES[@]} + ${#SECRETS[@]} )) paths to ${TARGET}:~/${REMOTE_DIR}"

# Windows-built .pyc files are useless on the VM and would shadow nothing, but
# they bloat the transfer and confuse a later "what is actually deployed here".
tar czf - \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.pytest_cache' \
    "${FILES[@]}" "${SECRETS[@]}" | ssh "$TARGET" "
    set -e
    mkdir -p '$REMOTE_DIR'
    tar xzf - -C '$REMOTE_DIR'
    cd '$REMOTE_DIR'

    # Strip carriage returns from .env. Python's dotenv and our own config
    # strip them, but shell does not: \$(grep ... | cut -d= -f2) on a CRLF file
    # yields a token with a trailing CR, which silently corrupts an
    # Authorization header and makes curl fail with an empty response.
    sed -i 's/\r\$//' .env

    # Credentials must not be readable by other users on the box.
    chmod 600 .env token.json
    chmod 700 tesla-proxy/config
    chmod 600 tesla-proxy/config/*.pem
    # This one is meant to be world-readable; nginx serves it to Tesla.
    chmod 644 .well-known/appspecific/com.tesla.3p.public-key.pem
    chmod +x deploy/*.sh
"

echo
echo "Done. Next, on the VM:"
echo "    cd ~/${REMOTE_DIR} && sudo deploy/bootstrap.sh tesla.vikramprashar.ca you@example.com"

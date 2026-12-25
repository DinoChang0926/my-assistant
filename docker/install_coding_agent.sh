#!/bin/sh
# Installs the command line program behind CODING_AGENT or CHAT_AGENT (see .env.example).
set -eu

install_claude() {
    # The steps and the fingerprint are from https://code.claude.com/docs/en/setup
    fingerprint=31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE
    key=/etc/apt/keyrings/claude-code.asc
    apt-get update
    apt-get install -y --no-install-recommends ca-certificates curl gnupg
    install -d -m 0755 /etc/apt/keyrings
    curl -fsSL https://downloads.claude.ai/keys/claude-code.asc -o "$key"
    if [ "$(gpg --show-keys --with-colons "$key" | grep '^fpr' | cut -d: -f10)" != "$fingerprint" ]; then
        echo "The signing key of Claude Code is not the expected one" >&2
        exit 1
    fi
    echo "deb [signed-by=$key] https://downloads.claude.ai/claude-code/apt/stable stable main" > /etc/apt/sources.list.d/claude-code.list
    apt-get update
    apt-get install -y --no-install-recommends claude-code
    rm -rf /var/lib/apt/lists/*
}

case "$1" in
    "") ;;
    claude) install_claude ;;
    *) echo "Unknown CODING_AGENT: $1" >&2; exit 1 ;;
esac

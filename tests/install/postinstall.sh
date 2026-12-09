#!/bin/sh
set -ex

ROOT="$1"

# Add SSH CI keys
mkdir -p "$ROOT/root/.ssh"
echo "{TEST_SSH_PUBKEY}" >> "$ROOT/root/.ssh/authorized_keys"

#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$project_dir"

if ! python3 -m venv .venv; then
    sudo apt-get update
    sudo apt-get install -y python3 python3-venv
    python3 -m venv .venv
fi
.venv/bin/python3 -m pip install --disable-pip-version-check -r requirements.txt
docker build --tag agentbox-read-file:local .

#!/bin/sh
set -eu
cd "$(dirname "$0")"
uv venv --allow-existing .venv
uv pip install --python .venv/bin/python bleak==3.1.0 bleak-retry-connector==4.7.1 cryptography==50.0.2

#!/usr/bin/env bash
# Dictado moved to the Macify OS organization. This runs the new installer.
set -euo pipefail
curl -fsSL --proto '=https' https://macifyos.github.io/dictado/install.sh | bash

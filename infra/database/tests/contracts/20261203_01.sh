#!/bin/bash
set -euo pipefail
bash infra/database/tests/contracts/verify-teamdev-intake.sh "$1" "$2" v2.3

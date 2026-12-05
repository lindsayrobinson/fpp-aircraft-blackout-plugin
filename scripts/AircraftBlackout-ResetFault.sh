#!/bin/bash
# Select Run Script -> AircraftBlackout-ResetFault.sh in an FPP schedule/playlist.
set -euo pipefail
exec /usr/bin/python3 /home/fpp/media/plugins/fpp-aircraft-blackout/reset_fault.py

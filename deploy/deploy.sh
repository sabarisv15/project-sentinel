#!/usr/bin/env bash
# Alias for deploy/cloudrun.sh (CONTRACT name)
exec "$(dirname "$0")/cloudrun.sh" "$@"

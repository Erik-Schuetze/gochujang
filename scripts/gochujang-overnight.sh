#!/bin/sh
exec "$(dirname -- "$0")/../bin/gochujang" overnight "$@"

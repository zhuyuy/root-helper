#!/bin/sh
set -eu
home=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
if [ -x "$home/.runtime/bin/python" ]; then
    exec "$home/.runtime/bin/python" -I -m root_helper --home "$home" serve --background --open
fi
exec root-helper --home "$home" serve --background --open

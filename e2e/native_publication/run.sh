#!/usr/bin/env bash
set -euo pipefail
console_root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
native_root=${1:?Supply the matching Sub2API checkout}
image=${2:?Supply its locally built gateway image}
case ${3:-candidate} in
    candidate) mode=publisher ;;
    incompatible) mode=publisher-baseline ;;
    *) echo "Use candidate or incompatible as the optional third argument." >&2; exit 2 ;;
esac
A6_CONSOLE_CHECKOUT="$console_root" exec "$native_root/tools/a6-protocols/run.sh" "$mode" "$image"

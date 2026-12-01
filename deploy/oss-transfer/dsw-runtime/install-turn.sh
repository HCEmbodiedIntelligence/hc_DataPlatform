#!/usr/bin/env bash
# Extract the distribution binary without installing a second, system-managed daemon.
set -euo pipefail
umask 022
bin=/mnt/workspace/hc-platform/runtime/bin
runnable(){
  local libs
  [[ -x "$1" ]] && libs=$(LC_ALL=C ldd "$1") && [[ "$libs" != *"not found"* ]]
}
if runnable /usr/bin/turnserver; then
  ln -sfn /usr/bin/turnserver "$bin/turnserver"
  exit 0
fi
if runnable "$bin/turnserver"; then exit 0; fi
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
cd "$stage"
apt-get -qq download coturn
debs=(coturn_*.deb)
[[ ${#debs[@]} == 1 && -f ${debs[0]} ]]
dpkg-deb -x "${debs[0]}" unpacked
binary=unpacked/usr/bin/turnserver
if ! runnable "$binary"; then
  depends=$(dpkg-deb -f "${debs[0]}" Depends)
  DEBIAN_FRONTEND=noninteractive apt-get -y --no-install-recommends satisfy "$depends"
fi
runnable "$binary" || { echo "Missing coturn runtime libraries." >&2; exit 1; }
install -m 0755 "$binary" "$bin/turnserver.new"
mv -Tf "$bin/turnserver.new" "$bin/turnserver"

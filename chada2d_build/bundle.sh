#!/bin/sh
# bundle.sh: put chada2d, at the release this package pins, in ./chada2d, with your own git credentials (the
# repo is private, and Bun cannot send a token). Run it on the host before installing this package from its
# folder (README, Install); the install step refuses any other commit.
set -e
cd "$(dirname "$0")"
TAG=shortcraft-chada2d--v0.2.1 COMMIT=f3f815ca3cc5698d27eb3ad05fd05fbfd507f9d0
rm -rf chada2d
git clone -q --depth 1 --branch "$TAG" "${CHADA2D_REPO:-https://github.com/Kriflow/chada2d.git}" chada2d
[ "$(git -C chada2d rev-parse HEAD)" = "$COMMIT" ] || { echo "$TAG is not $COMMIT: was the tag moved?"; exit 1; }
rm -rf chada2d/.git chada2d/node_modules
echo "$COMMIT" > chada2d/.release
echo "chada2d $TAG ($COMMIT) in ./chada2d"

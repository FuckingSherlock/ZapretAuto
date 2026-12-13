#!/usr/bin/env bash
# Build the x64 engine in the isolated, hash-checked tree made by build_engine.py.
set -euo pipefail

root=$PWD
command -v make >/dev/null
command -v zig >/dev/null
test -d "$root/deps/x86_64/src/luajit2-2.1-20250826"
test -d "$root/deps/x86_64/src/zlib-1.3.2"
# Keep the upstream build from resolving versions in the parent checkout.
export GIT_CEILING_DIRECTORIES="$root"
export WN_DEPS="$root/deps" WN_TOOLCHAIN="$root/tools" WN_ENGINE=winws2
export WN_OPTIMIZE=-O2 WN_LJ_OPTIMIZE=-Os
mkdir -p tools/{bin,include}
# The case-insensitive Windows filesystem would make KnownFolders.h include itself.
cat > tools/include/KnownFolders.h <<'HEADER'
#pragma once
#include <windows.h>
#ifndef FOLDERID_LocalAppDataLow
static const GUID FOLDERID_LocalAppDataLow = { 0xa520a1a4, 0x1780, 0x4ff6, { 0xbd, 0x18, 0x16, 0x73, 0x43, 0xc5, 0xaf, 0x16 } };
#endif
HEADER
wrapper() {
    printf '%s\n' '#!/bin/sh' "exec zig $2 \"\$@\"" > "tools/bin/$1"
}
for cc in clang gcc; do
    wrapper "x86_64-w64-mingw32-$cc" "cc -target x86_64-windows-gnu -I\"$root/tools/include\""
done
wrapper x86_64-w64-mingw32-ar ar
wrapper x86_64-w64-mingw32-ranlib ranlib
wrapper gcc cc
wrapper g++ c++
chmod +x tools/bin/*
cd engine
git apply --no-index --check ../flow.patch
git apply --no-index ../flow.patch
test -s nfq2/flow_pid.c
bash nfq2/winnative/build.sh x86_64

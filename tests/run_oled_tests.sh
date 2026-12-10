#!/usr/bin/env bash
# Generate SH1106 fixtures from real U8g2 and check the live Python decoder.
#
# Environment overrides:
#   U8G2_DIR  Path to the U8g2 library root (default: ~/Documents/Arduino/libraries/U8g2)
#   CXX       C++20 compiler command (default: g++, clang++, or Zig in EMU_TOOLS_PYTHON)
#   EMU_TOOLS_PYTHON  Python with ziglang (default: ~/venv-emu-tools/bin/python, then python)
#   CC        C compiler command (derived from CXX when unset)
#   PYTHON    Python interpreter for the decoder tests (default: python or python3)
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo_root="$(cd "$here/.." && pwd)"
build="$repo_root/build"
u8g2="${U8G2_DIR:-$HOME/Documents/Arduino/libraries/U8g2}"

if [ ! -f "$u8g2/src/clib/u8g2.h" ] || [ ! -f "$u8g2/src/clib/u8g2_fonts.c" ]; then
    echo "ERROR: U8g2 library not found at $u8g2 (set U8G2_DIR to the U8g2 library root)" >&2
    exit 2
fi

version="$(sed -n 's/^version=//p' "$u8g2/library.properties" | tr -d '\r')"
if [ "$version" != "2.36.18" ]; then
    echo "ERROR: OLED oracle fixtures require U8g2 2.36.18" >&2
    exit 2
fi

# Zig's C/C++ driver from the tools environment described in the README.
find_zig_python() {
    local py
    for py in "${EMU_TOOLS_PYTHON:-$HOME/venv-emu-tools/bin/python}" python python3; do
        if "$py" -m ziglang version >/dev/null 2>&1; then
            printf '%s\n' "$py"
            return 0
        fi
    done
    return 1
}

if [ -n "${CXX:-}" ]; then
    cxx=($CXX)
elif command -v g++ >/dev/null 2>&1; then
    cxx=(g++)
elif command -v clang++ >/dev/null 2>&1; then
    cxx=(clang++)
elif zig_py="$(find_zig_python)"; then
    cxx=("$zig_py" -m ziglang c++)
else
    echo "ERROR: No C++ compiler found: set CXX, install g++/clang++, or install ziglang in EMU_TOOLS_PYTHON (see README)" >&2
    exit 2
fi

if [ -n "${CC:-}" ]; then
    cc=($CC)
elif [ "${cxx[${#cxx[@]}-1]}" = "c++" ]; then
    cc=("${cxx[@]:0:${#cxx[@]}-1}" cc)
elif [ "${cxx[0]}" = "g++" ]; then
    cc=(gcc "${cxx[@]:1}")
elif [ "${cxx[0]}" = "clang++" ]; then
    cc=(clang "${cxx[@]:1}")
elif command -v gcc >/dev/null 2>&1; then
    cc=(gcc)
elif command -v clang >/dev/null 2>&1; then
    cc=(clang)
elif zig_py="$(find_zig_python)"; then
    cc=("$zig_py" -m ziglang cc)
else
    echo "ERROR: No C compiler found: set CC alongside CXX" >&2
    exit 2
fi

u8g2_obj_dir="$build/u8g2_clib"
mkdir -p "$u8g2_obj_dir"

# Invalidate cached U8g2 objects if the compiler or U8g2 location changes.
stamp_file="$u8g2_obj_dir/.stamp"
stamp_value="${cc[*]}|$u8g2"
if [ ! -f "$stamp_file" ] || [ "$(cat "$stamp_file")" != "$stamp_value" ]; then
    rm -f "$u8g2_obj_dir/"*.o
    printf '%s\n' "$stamp_value" > "$stamp_file"
fi

echo "== Compiling real U8g2 C core ($u8g2/src/clib/*.c)"
u8g2_objs=()
pids=()
compiled=0
for src in "$u8g2/src/clib/"*.c; do
    base="$(basename "$src" .c)"
    obj="$u8g2_obj_dir/$base.o"
    u8g2_objs+=("$obj")
    if [ ! -f "$obj" ] || [ "$src" -nt "$obj" ]; then
        "${cc[@]}" -w -O1 -ffunction-sections -fdata-sections \
            -I"$u8g2/src/clib" -c "$src" -o "$obj" &
        pids+=($!)
        compiled=$((compiled + 1))
        if [ "${#pids[@]}" -ge 8 ]; then
            for pid in "${pids[@]}"; do wait "$pid"; done
            pids=()
        fi
    fi
done
for pid in "${pids[@]}"; do wait "$pid"; done
echo "   U8g2 objects: ${#u8g2_objs[@]} total ($compiled compiled)"

echo "== Building test_sh1106_panel"
test_bin="$build/test_sh1106_panel.exe"
"${cxx[@]}" -std=c++20 -O1 -Wall -Wextra -Werror -UNDEBUG \
    -ffunction-sections -fdata-sections -Wl,--gc-sections \
    -I"$repo_root" -isystem "$u8g2/src/clib" \
    "$here/test_sh1106_panel.cpp" "${u8g2_objs[@]}" -o "$test_bin"

echo "== Generating U8g2 oracle fixtures"
"$test_bin" "$here/fixtures/oled"
py="${PYTHON:-python}"
if [ -z "${PYTHON:-}" ] && ! "$py" -c 'import unittest' >/dev/null 2>&1; then
    py=python3
fi
"$py" "$here/test_oled.py" -v

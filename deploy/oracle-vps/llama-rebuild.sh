#!/usr/bin/env bash
# llama-rebuild.sh - Idempotently rebuild /opt/llama.cpp with ARM64 tuning flags.
#
# Usage: sudo bash deploy/oracle-vps/llama-rebuild.sh [OPTIONS]
#   --repack      Build with GGML_CPU_REPACK=ON, GGML_CPU_KLEIDIAI=OFF (default)
#   --kleidiai    Build with GGML_CPU_REPACK=ON, GGML_CPU_KLEIDIAI=ON
#   --pull        Run git pull --ff-only before configuring
#   --clean       Remove <dir>/build before running cmake -B build
#   --restart     Restart bielik.service after a successful build
#   --dir <path>  Override llama.cpp directory (default: /opt/llama.cpp)
#   -h, --help    Show this help text

set -euo pipefail

LLAMA_DIR="/opt/llama.cpp"
KLEIDIAI_FLAG="OFF"
DO_PULL=false
DO_CLEAN=false
DO_RESTART=false

usage() {
    sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --repack)
            KLEIDIAI_FLAG="OFF"
            shift
            ;;
        --kleidiai)
            KLEIDIAI_FLAG="ON"
            shift
            ;;
        --pull)
            DO_PULL=true
            shift
            ;;
        --clean)
            DO_CLEAN=true
            shift
            ;;
        --restart)
            DO_RESTART=true
            shift
            ;;
        --dir)
            if [ "$#" -lt 2 ]; then
                echo "[ERROR] --dir requires a path argument" >&2
                exit 2
            fi
            LLAMA_DIR="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "[ERROR] Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [ ! -d "$LLAMA_DIR" ]; then
    echo "[ERROR] llama.cpp directory not found: $LLAMA_DIR" >&2
    exit 1
fi

if [ "$DO_PULL" = true ]; then
    echo "[INFO] Pulling latest commits in $LLAMA_DIR (--ff-only)..."
    git -C "$LLAMA_DIR" pull --ff-only
fi

if [ "$DO_CLEAN" = true ] && [ -d "$LLAMA_DIR/build" ]; then
    echo "[INFO] Removing existing build directory $LLAMA_DIR/build..."
    rm -rf "$LLAMA_DIR/build"
fi

echo "[INFO] Configuring llama.cpp (GGML_NATIVE=ON, GGML_CPU_REPACK=ON, GGML_CPU_KLEIDIAI=$KLEIDIAI_FLAG)..."
cmake -S "$LLAMA_DIR" -B "$LLAMA_DIR/build" \
    -DCMAKE_BUILD_TYPE=Release \
    -DGGML_NATIVE=ON \
    -DGGML_CPU_REPACK=ON \
    -DGGML_CPU_KLEIDIAI="$KLEIDIAI_FLAG"

echo "[INFO] Building llama-server and llama-bench with -j$(nproc)..."
cmake --build "$LLAMA_DIR/build" --config Release --target llama-server llama-bench -j"$(nproc)"

if [ "$(id -u)" -eq 0 ] && id "botex" &>/dev/null; then
    chown -R botex:botex "$LLAMA_DIR"
fi

if [ "$DO_RESTART" = true ]; then
    echo "[INFO] Restarting bielik.service..."
    systemctl restart bielik.service
fi

echo "[OK] Build complete:"
echo "  llama-server: $LLAMA_DIR/build/bin/llama-server"
echo "  llama-bench:  $LLAMA_DIR/build/bin/llama-bench"
echo "Next: verify with:"
echo "  bash deploy/oracle-vps/bielik-bench.sh http://127.0.0.1:8080 5 Qwen3.5-9B-OBLITERATED.i1-Q4_K_M"

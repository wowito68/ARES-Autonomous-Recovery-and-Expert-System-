#!/bin/sh
# Construye la imagen USB booteable de ARES (Debian 13 live, offline).
#
#   sudo scripts/build-usb.sh [--out DIR] [--model qwen3:4b] [--config FILE]
#
# La personalización (idioma, teclado, zona horaria, persistencia,
# paquetes extra) va en live-usb/personalizar.conf o en --config FILE.
#
# Requiere (Debian/Ubuntu): live-build, debootstrap, squashfs-tools,
# xorriso, grub-pc-bin, grub-efi-amd64-bin, isolinux, syslinux-common,
# mtools, dosfstools y root (live-build usa chroot).
#
# Variables opcionales:
#   ARES_OLLAMA_TARBALL  tarball oficial de Ollama ya descargado
#   ARES_OLLAMA_DIR      instalación de Ollama existente (bin/ + lib/)
#   ARES_MODELS_DIR      modelos Ollama ya descargados (blobs/ + manifests/)
#   ARES_KEEP_WORK=1     conserva el directorio de build
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
OUT="$ROOT/dist"
MODEL=""
CONFIG="$ROOT/live-usb/personalizar.conf"
while [ $# -gt 0 ]; do
    case "$1" in
        --out) OUT=$2; shift 2 ;;
        --model) MODEL=$2; shift 2 ;;
        --config) CONFIG=$2; shift 2 ;;
        *) echo "Uso: $0 [--out DIR] [--model qwen3:4b] [--config FILE]" >&2; exit 2 ;;
    esac
done

# Lee CLAVE=valor sin ejecutar el archivo y valida cada valor.
conf_get() {
    [ -f "$CONFIG" ] || return 0
    sed -n "s/^[[:space:]]*$1=//p" "$CONFIG" | tail -n 1 | sed 's/[[:space:]]*$//'
}
conf_check() {  # nombre valor patrón-de-caracteres-prohibidos
    case "$2" in
        *[$3]*) echo "personalizar: valor inválido para $1: '$2'" >&2; exit 2 ;;
    esac
}
if [ -f "$CONFIG" ]; then
    echo "Personalización: $CONFIG"
fi
for key in ARES_HOSTNAME ARES_LOCALE ARES_KEYBOARD ARES_TIMEZONE \
    ARES_PERSISTENCE ARES_QUIET; do
    val=$(conf_get "$key")
    if [ -n "$val" ]; then
        conf_check "$key" "$val" '!A-Za-z0-9._@/+-'
        export "$key=$val"
    fi
done
case "${ARES_PERSISTENCE:-no}" in si|no) ;; *) echo "ARES_PERSISTENCE debe ser si o no" >&2; exit 2 ;; esac
case "${ARES_QUIET:-si}" in si|no) ;; *) echo "ARES_QUIET debe ser si o no" >&2; exit 2 ;; esac
if [ -z "$MODEL" ]; then
    MODEL=$(conf_get ARES_MODEL)
    MODEL=${MODEL:-qwen3:4b}
fi
conf_check ARES_MODEL "$MODEL" '!A-Za-z0-9._:/-'
EXTRA_PACKAGES=$(conf_get ARES_EXTRA_PACKAGES)
conf_check ARES_EXTRA_PACKAGES "$EXTRA_PACKAGES" '!A-Za-z0-9.+: -'

if [ "$(id -u)" -ne 0 ]; then
    echo "live-build necesita root: corre con sudo." >&2
    exit 1
fi
for tool in lb debootstrap mksquashfs xorriso; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "Falta $tool. En Debian/Ubuntu:" >&2
        echo "  sudo apt install live-build debootstrap squashfs-tools xorriso \\" >&2
        echo "    grub-pc-bin grub-efi-amd64-bin isolinux syslinux-common mtools dosfstools debian-archive-keyring" >&2
        exit 1
    fi
done

WORK="$ROOT/live-usb/.build"
if [ -n "${ARES_RESUME:-}" ] && [ -d "$WORK/config" ]; then
    echo "Reanudando build anterior en $WORK (ARES_RESUME=1)"
    mkdir -p "$OUT"
else
    rm -rf "$WORK"
    mkdir -p "$WORK" "$OUT"
    cp -R "$ROOT/live-usb/auto" "$ROOT/live-usb/config" "$WORK/"
    chmod +x "$WORK"/auto/* "$WORK"/config/hooks/live/*.hook.chroot \
        "$WORK"/config/includes.chroot/usr/lib/ares/*
fi
if [ -n "$EXTRA_PACKAGES" ]; then
    printf '%s\n' $EXTRA_PACKAGES > "$WORK/config/package-lists/extra.list.chroot"
    echo "Paquetes extra: $EXTRA_PACKAGES"
fi
INC="$WORK/config/includes.chroot"
mkdir -p "$INC/opt/ares" "$INC/usr/local/bin" "$INC/usr/local/lib" \
    "$INC/usr/share/ares/ollama-models"

echo "==> 1/5 .deb interno de ARES"
bash "$ROOT/scripts/build-deb.sh" --out "$WORK/deb" >/dev/null
cp "$WORK"/deb/ares_*_all.deb "$INC/opt/ares/ares.deb"

echo "==> 2/5 Ollama (binario + libs CPU; sin libs GPU para adelgazar)"
OLLAMA_STAGE="$WORK/ollama-stage"
mkdir -p "$OLLAMA_STAGE"
if [ -n "${ARES_OLLAMA_DIR:-}" ]; then
    cp -R "$ARES_OLLAMA_DIR/bin" "$ARES_OLLAMA_DIR/lib" "$OLLAMA_STAGE/"
elif [ -n "${ARES_OLLAMA_TARBALL:-}" ]; then
    tar --zstd -xf "$ARES_OLLAMA_TARBALL" -C "$OLLAMA_STAGE"
else
    echo "    Descargando Ollama oficial…"
    curl -fSL https://ollama.com/download/ollama-linux-amd64.tar.zst \
        -o "$WORK/ollama.tar.zst"
    tar --zstd -xf "$WORK/ollama.tar.zst" -C "$OLLAMA_STAGE"
fi
# Poda: runners CUDA/ROCm pesan GBs; la USB base es CPU (GPU = descarga
# opcional posterior). Se conserva el runner CPU/vulkan si existe.
find "$OLLAMA_STAGE/lib" -maxdepth 3 -type d \
    \( -iname '*cuda*' -o -iname '*rocm*' \) -prune -exec rm -rf {} + 2>/dev/null || true
cp "$OLLAMA_STAGE/bin/ollama" "$INC/usr/local/bin/ollama"
chmod 0755 "$INC/usr/local/bin/ollama"
cp -R "$OLLAMA_STAGE/lib/ollama" "$INC/usr/local/lib/" 2>/dev/null || true
du -sh "$INC/usr/local/bin/ollama" "$INC/usr/local/lib" 2>/dev/null || true

echo "==> 3/5 Modelo $MODEL precargado (offline al arrancar)"
if [ -d "$INC/usr/share/ares/ollama-models/blobs" ]; then
    echo "    Modelo ya staged, se conserva."
elif [ -n "${ARES_MODELS_DIR:-}" ]; then
    cp -R "$ARES_MODELS_DIR/blobs" "$ARES_MODELS_DIR/manifests" \
        "$INC/usr/share/ares/ollama-models/"
else
    OLLAMA_MODELS="$INC/usr/share/ares/ollama-models" \
        "$OLLAMA_STAGE/bin/ollama" pull "$MODEL" || {
        echo "ollama pull necesita el servidor; arrancando uno temporal…" >&2
        OLLAMA_MODELS="$INC/usr/share/ares/ollama-models" \
            OLLAMA_HOST=127.0.0.1:11499 "$OLLAMA_STAGE/bin/ollama" serve &
        OLLAMA_PID=$!
        trap 'kill $OLLAMA_PID 2>/dev/null || true' EXIT INT TERM
        sleep 3
        OLLAMA_HOST=127.0.0.1:11499 "$OLLAMA_STAGE/bin/ollama" pull "$MODEL"
        kill "$OLLAMA_PID" 2>/dev/null || true
        trap - EXIT INT TERM
    }
fi
chmod -R a+rX "$INC"
du -sh "$INC/usr/share/ares/ollama-models"

echo "==> 4/5 live-build (Debian 13, iso-hybrid UEFI+BIOS)"
cd "$WORK"
lb config
lb build

echo "==> 5/5 Resultado"
ISO=$(ls "$WORK"/*.iso | head -n 1)
cp "$ISO" "$OUT/ares-usb-amd64.iso"
(cd "$OUT" && sha256sum ares-usb-amd64.iso > ares-usb-amd64.iso.sha256)
ls -lh "$OUT/ares-usb-amd64.iso"
cat "$OUT/ares-usb-amd64.iso.sha256"
if [ -z "${ARES_KEEP_WORK:-}" ]; then
    echo "(directorio de build conservado en $WORK para inspección;"
    echo " bórralo con: sudo rm -rf $WORK)"
fi

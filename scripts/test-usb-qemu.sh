#!/bin/sh
# Arranca la ISO de ARES en QEMU y comprueba que funciona, sin red.
#
#   scripts/test-usb-qemu.sh ares-usb-amd64.iso [--uefi] [--secure-boot] [--out DIR]
#
# Modo por defecto (BIOS, kernel directo): extrae vmlinuz/initrd de la ISO
# y arranca con «ares.smoketest=poweroff» y consola serie. Dentro corre
# ares-smoketest (Ollama, modelo precargado, servicios, API, tool call y
# ares doctor) y la VM se apaga sola. Sale 0 si ve «ARES-SMOKE-RESULT: PASS».
#
# --uefi / --secure-boot: arranca la ISO entera con OVMF (Secure Boot con
# las llaves de Microsoft si se pide), como una laptop real. No se puede
# pasar la línea de arranque, así que guarda capturas de pantalla
# (uefi-*.ppm) y sale 0 si la VM sigue viva tras el arranque.
#
# Requiere qemu-system-x86_64 y xorriso; para UEFI, el paquete ovmf.
# Con /dev/kvm es rápido; sin KVM funciona pero puede tardar mucho.
set -eu

ISO=""
MODE=bios
SECURE=no
OUT=$(pwd)/qemu-test
MEM=${ARES_QEMU_MEM:-8192}
CPUS=${ARES_QEMU_CPUS:-4}
TIMEOUT=${ARES_QEMU_TIMEOUT:-1800}
while [ $# -gt 0 ]; do
    case "$1" in
        --uefi) MODE=uefi; shift ;;
        --secure-boot) MODE=uefi; SECURE=si; shift ;;
        --out) OUT=$2; shift 2 ;;
        -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
        *) ISO=$1; shift ;;
    esac
done
if [ -z "$ISO" ] || [ ! -f "$ISO" ]; then
    echo "Uso: $0 ares-usb-amd64.iso [--uefi|--secure-boot]" >&2; exit 2
fi
command -v qemu-system-x86_64 >/dev/null || { echo "Falta qemu-system-x86_64" >&2; exit 2; }
mkdir -p "$OUT"

ACCEL="-accel tcg"
CPU="-cpu max"
if [ -w /dev/kvm ]; then
    ACCEL="-accel kvm"
    CPU="-cpu host"
else
    echo "Aviso: sin /dev/kvm; la VM será muy lenta (sobre todo el modelo)." >&2
fi

if [ -f "$ISO.sha256" ]; then
    echo "==> SHA256"
    (cd "$(dirname "$ISO")" && sha256sum -c "$(basename "$ISO").sha256")
fi

if [ "$MODE" = bios ]; then
    command -v xorriso >/dev/null || { echo "Falta xorriso" >&2; exit 2; }
    echo "==> Extrayendo kernel e initrd de la ISO"
    kernel=$(xorriso -indev "$ISO" -find /live -name 'vmlinuz*' 2>/dev/null | tr -d "'" | sort | tail -n 1)
    initrd=$(xorriso -indev "$ISO" -find /live -name 'initrd*' 2>/dev/null | tr -d "'" | sort | tail -n 1)
    [ -n "$kernel" ] && [ -n "$initrd" ] || { echo "No encontré /live/vmlinuz* o /live/initrd* en la ISO" >&2; exit 1; }
    xorriso -osirrox on -indev "$ISO" -extract "$kernel" "$OUT/vmlinuz" \
        -extract "$initrd" "$OUT/initrd.img" >/dev/null 2>&1
    APPEND="boot=live components username=ares hostname=ares locales=es_MX.UTF-8"
    APPEND="$APPEND keyboard-layouts=latam timezone=America/Mexico_City noeject"
    APPEND="$APPEND console=tty0 console=ttyS0,115200 systemd.unit=multi-user.target ares.smoketest=poweroff"
    echo "==> Arrancando (BIOS, sin red, ${MEM} MB, ${CPUS} CPU); log: $OUT/serial.log"
    start=$(date +%s)
    # shellcheck disable=SC2086
    timeout "$TIMEOUT" qemu-system-x86_64 $ACCEL $CPU -m "$MEM" -smp "$CPUS" \
        -cdrom "$ISO" -kernel "$OUT/vmlinuz" -initrd "$OUT/initrd.img" \
        -append "$APPEND" -nic none -display none -no-reboot \
        -serial "file:$OUT/serial.log" || true
    echo "Tiempo total: $(( $(date +%s) - start ))s"
    grep 'ARES-SMOKE' "$OUT/serial.log" | sed 's/\r$//' || true
    if grep -q 'ARES-SMOKE-RESULT: PASS' "$OUT/serial.log"; then
        echo "RESULTADO: PASS"
        exit 0
    fi
    echo "RESULTADO: FAIL (revisa $OUT/serial.log)"
    exit 1
fi

# UEFI: la ISO tal cual, como en una laptop.
code=/usr/share/OVMF/OVMF_CODE_4M.fd
vars=/usr/share/OVMF/OVMF_VARS_4M.fd
if [ "$SECURE" = si ]; then
    code=/usr/share/OVMF/OVMF_CODE_4M.secboot.fd
    vars=/usr/share/OVMF/OVMF_VARS_4M.ms.fd
fi
[ -f "$code" ] && [ -f "$vars" ] || { echo "Falta OVMF ($code); instala el paquete ovmf" >&2; exit 2; }
cp "$vars" "$OUT/vars.fd"
MON="$OUT/monitor.sock"
rm -f "$MON"
echo "==> Arrancando (UEFI$( [ "$SECURE" = si ] && echo ', Secure Boot'), sin red)"
# shellcheck disable=SC2086
qemu-system-x86_64 $ACCEL $CPU -m "$MEM" -smp "$CPUS" -machine q35,smm=on \
    -global driver=cfi.pflash01,property=secure,value=on \
    -drive if=pflash,format=raw,unit=0,readonly=on,file="$code" \
    -drive if=pflash,format=raw,unit=1,file="$OUT/vars.fd" \
    -drive file="$ISO",media=cdrom,readonly=on -boot d \
    -nic none -display none -vga std -monitor "unix:$MON,server,nowait" &
pid=$!
shot() {
    if command -v socat >/dev/null; then
        echo "screendump $OUT/uefi-$1.ppm" | socat - "UNIX-CONNECT:$MON" >/dev/null 2>&1 || true
    elif command -v python3 >/dev/null; then
        python3 - "$MON" "$OUT/uefi-$1.ppm" <<'PY' || true
import socket, sys, time
s = socket.socket(socket.AF_UNIX)
s.settimeout(5)
s.connect(sys.argv[1])
s.recv(4096)  # banner del monitor: hay que leerlo antes de mandar comandos
s.sendall(f"screendump {sys.argv[2]}\n".encode())
time.sleep(2)
s.close()
PY
    fi
}
alive=1
for t in 30 90 240 480; do
    sleep_for=$t
    [ -n "${prev:-}" ] && sleep_for=$((t - prev))
    sleep "$sleep_for"
    prev=$t
    if ! kill -0 "$pid" 2>/dev/null; then alive=0; break; fi
    shot "${t}s"
    echo "  captura uefi-${t}s.ppm"
done
kill "$pid" 2>/dev/null || true
wait "$pid" 2>/dev/null || true
if [ "$alive" -eq 1 ]; then
    echo "RESULTADO: la VM arrancó y siguió viva 8 min; revisa las capturas en $OUT"
    exit 0
fi
echo "RESULTADO: FAIL (QEMU terminó antes de tiempo)"
exit 1

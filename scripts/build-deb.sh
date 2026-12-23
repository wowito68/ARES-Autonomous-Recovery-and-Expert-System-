#!/bin/sh
# Construye el .deb de ARES sin necesitar debhelper (solo dpkg-deb).
#
#   scripts/build-deb.sh [--out DIR]     -> DIR/ares_<version>_all.deb
#   scripts/build-deb.sh --stage DIR     -> deja el árbol instalado en DIR
#                                           (lo usa debian/rules)
#
# El árbol es el mismo en ambos caminos: /usr/lib/ares/python (backend),
# /usr/bin/ares + ares-agent, broker systemd y /etc/ares/*.env.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
VERSION=$(sed -n '1s/^ares (\([^)]*\)).*/\1/p' "$ROOT/debian/changelog")
if [ -z "$VERSION" ]; then
    echo "No se pudo leer la versión de debian/changelog" >&2
    exit 1
fi

stage() {
    dest=$1
    mkdir -p "$dest/usr/lib/ares/python" "$dest/usr/bin" \
        "$dest/etc/ares" "$dest/lib/systemd/system" \
        "$dest/usr/share/doc/ares"

    # Backend Python (sin cachés ni tests).
    cp -R "$ROOT/backend/src/ares" "$dest/usr/lib/ares/python/"
    find "$dest/usr/lib/ares/python" -name '__pycache__' -type d -prune \
        -exec rm -rf {} +
    find "$dest/usr/lib/ares/python" -name '*.pyc' -delete

    install -m 0755 "$ROOT/packaging/ares" "$dest/usr/bin/ares"
    install -m 0755 "$ROOT/packaging/ares-agent" "$dest/usr/bin/ares-agent"
    install -m 0755 "$ROOT/packaging/ares-broker-start" \
        "$dest/usr/lib/ares/ares-broker-start"
    install -m 0644 "$ROOT/packaging/ares-broker.service" \
        "$dest/lib/systemd/system/ares-broker.service"
    install -m 0644 "$ROOT/packaging/ares.env" "$dest/etc/ares/ares.env"
    install -m 0644 "$ROOT/packaging/broker.env" "$dest/etc/ares/broker.env"

    install -m 0644 "$ROOT/README.md" "$dest/usr/share/doc/ares/README.md"
    install -m 0644 "$ROOT/docs/agent-loop-mvp.md" \
        "$dest/usr/share/doc/ares/agent-loop-mvp.md"
    install -m 0644 "$ROOT/docs/installation.md" \
        "$dest/usr/share/doc/ares/installation.md" 2>/dev/null || true
    install -m 0644 "$ROOT/debian/copyright" \
        "$dest/usr/share/doc/ares/copyright"
    # Permisos normales de paquete (el umask del entorno puede ser 007).
    find "$dest" -type d -exec chmod 0755 {} +
    find "$dest/usr/lib/ares/python" -type f -exec chmod 0644 {} +
    gzip -9n -c "$ROOT/debian/changelog" \
        > "$dest/usr/share/doc/ares/changelog.gz"
    chmod 0644 "$dest/usr/share/doc/ares/changelog.gz"
}

case "${1:-}" in
    --stage)
        stage "$2"
        echo "Árbol instalado en $2"
        exit 0
        ;;
    --out)
        OUT=$2
        ;;
    "")
        OUT="$ROOT/dist"
        ;;
    *)
        echo "Uso: $0 [--out DIR | --stage DIR]" >&2
        exit 2
        ;;
esac

mkdir -p "$OUT"
WORK=$(mktemp -d "${TMPDIR:-/tmp}/ares-deb.XXXXXX")
trap 'rm -rf "$WORK"' EXIT INT TERM
PKG="$WORK/ares"
stage "$PKG"

mkdir -p "$PKG/DEBIAN"
chmod 0755 "$PKG/DEBIAN"
chmod g-s "$PKG" "$PKG/DEBIAN" 2>/dev/null || true
find "$PKG" -type d -exec chmod g-s {} + 2>/dev/null || true
INSTALLED_SIZE=$(du -sk "$PKG" | cut -f1)
cat > "$PKG/DEBIAN/control" <<EOF
Package: ares
Version: $VERSION
Section: admin
Priority: optional
Architecture: all
Maintainer: Guillermo Alvarez <memohalo12@hotmail.com>
Installed-Size: $INSTALLED_SIZE
Depends: python3 (>= 3.12), python3-pydantic (>= 2.10), python3-httpx, systemd
Recommends: python3-fastapi, python3-uvicorn, python3-sqlalchemy, python3-aiosqlite, python3-pydantic-settings, network-manager, pipewire
Suggests: ollama
Homepage: https://github.com/wowito68/ARES-Autonomous-Recovery-and-Expert-System-
Description: Agente local que repara y configura el sistema chateando
 ARES pone un modelo local (Ollama + Qwen3) a decidir de verdad:
 describes el problema en lenguaje natural («no tengo internet»,
 «instálame VLC», «libera espacio») y el agente observa, decide con
 herramientas tipadas, actúa según el nivel de riesgo y verifica el
 resultado. Sin shell genérica: cada capacidad es una herramienta
 validada, y lo destructivo siempre pide confirmación.
 .
 Incluye la CLI ares/ares-agent, el broker privilegiado ares-broker
 (socket Unix, allowlist, grants de un solo uso) y «ares setup», que
 detecta el hardware, elige el modelo adecuado (qwen3:8b o qwen3:4b),
 verifica Ollama y deja todo listo. Para Debian 13 y Ubuntu LTS.
EOF

cat > "$PKG/DEBIAN/conffiles" <<'EOF'
/etc/ares/ares.env
/etc/ares/broker.env
EOF

install -m 0755 "$ROOT/debian/ares.postinst" "$PKG/DEBIAN/postinst"
# Sin debhelper no hay sustitución de #DEBHELPER#: quita el marcador.
sed -i '/^#DEBHELPER#$/d' "$PKG/DEBIAN/postinst"

cat > "$PKG/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    if [ -d /run/systemd/system ]; then
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
fi
exit 0
EOF
chmod 0755 "$PKG/DEBIAN/postrm"

# md5sums de todo lo instalado (fuera de DEBIAN/).
(cd "$PKG" && find . -type f ! -path './DEBIAN/*' -print0 \
    | sort -z | xargs -0 md5sum | sed 's| \./|  |' > DEBIAN/md5sums)
chmod 0644 "$PKG/DEBIAN/control" "$PKG/DEBIAN/conffiles" "$PKG/DEBIAN/md5sums"

DEB="$OUT/ares_${VERSION}_all.deb"
dpkg-deb --root-owner-group --build "$PKG" "$DEB" >/dev/null
echo "$DEB"

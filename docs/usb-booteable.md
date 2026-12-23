# ARES USB — booteable, listo para usar, sin descargar nada

Una USB con Debian 13 que arranca en casi cualquier laptop y trae
**ARES + Ollama + el modelo `qwen3:4b` ya incluidos**. No necesitas
instalar nada ni tener internet: enchufas, arrancas desde la USB y
caes directo en el chat con el agente, en español.

## Requisitos

- **USB de 16 GB o más** (recomendado; la imagen ocupa varios GB por
  el modelo precargado).
- **Laptop x86-64 con 8 GB de RAM o más** (con 16 GB+ podrás descargar
  el modelo grande `qwen3:8b` si quieres; el incluido funciona igual).
- Arranque UEFI o BIOS heredado: la imagen es híbrida y sirve para ambos.
  Si tu equipo tiene Secure Boot y no arranca, desactívalo en el BIOS
  (la imagen aún no va firmada).

## Grabar la USB

> ⚠️ Grabar la imagen **borra todo** lo que haya en la USB.

- **Windows / macOS / Linux (fácil):** [balenaEtcher](https://etcher.balena.io/)
  → «Flash from file» → elige `ares-usb-amd64.iso` → elige la USB → Flash.
- **Windows:** [Rufus](https://rufus.ie/) → selecciona la ISO → modo
  «DD» si te lo pregunta → Empezar.
- **Linux (terminal):**

  ```bash
  lsblk                      # identifica tu USB, p. ej. /dev/sdX
  sudo dd if=ares-usb-amd64.iso of=/dev/sdX bs=4M status=progress oflag=sync
  ```

Verifica la descarga antes de grabar:

```bash
sha256sum -c ares-usb-amd64.iso.sha256
```

## Arrancar

1. Enchufa la USB y enciende la laptop pulsando la tecla de menú de
   arranque (suele ser `F12`, `F8`, `Esc` o `F2`, según la marca).
2. Elige la USB (si aparecen dos entradas, la que dice **UEFI**).
3. Espera: Debian arranca, inicia sesión solo y abre una terminal de
   bienvenida. En uno o dos minutos el modelo local está listo y
   quedas en el chat:

   ```
   Tú: No tengo internet
   Tú: Instálame VLC
   Tú: Libera espacio en el disco
   ```

4. También tienes la UI web local en
   `http://127.0.0.1:8000/api/v1/agent-loop/ui` (Firefox viene incluido)
   y el diagnóstico con `ares doctor`.

Todo corre **en la laptop, sin nube**: el modelo es local y las
acciones pasan por herramientas tipadas con confirmación según el
riesgo. Lo que necesita root va por el broker `ares-broker`, que solo
acepta operaciones de su lista permitida.

## Persistencia (opcional)

Por defecto la sesión es efímera: al apagar, no queda nada. Si quieres
conservar configuración, archivos y modelos descargados entre
arranques, crea en la USB una partición extra con etiqueta
**`persistence`** y un archivo `persistence.conf` con `/ union`, y
añade `persistence` a la línea de arranque. La imagen ya trae el
soporte de live-boot; el detalle está en la documentación de
Debian Live.

## Si algo no va

- **No arranca:** prueba la otra entrada del menú (UEFI/BIOS), desactiva
  Secure Boot y Fast Boot, o regraba la USB con Etcher.
- **Sin wifi:** el firmware más común viene incluido; conecta por cable
  o pide en el chat «revisa mi red» para diagnosticar.
- **Va lento:** el modelo corre en CPU; en equipos modestos cada paso
  puede tardar. Con 16 GB+ de RAM y red, `ollama pull qwen3:8b` da
  mejores decisiones (la config se ajusta con `ares setup`).
- **Diagnóstico:** `ares doctor` revisa distro, RAM, Ollama, modelo,
  broker y configuración sin cambiar nada.

## Construir la imagen tú mismo

```bash
sudo apt install live-build debootstrap squashfs-tools xorriso \
  grub-pc-bin grub-efi-amd64-bin isolinux syslinux-common mtools dosfstools debian-archive-keyring
sudo bash scripts/build-usb.sh --out dist
```

El script construye el `.deb` interno de ARES, descarga Ollama
(podando las libs GPU para adelgazar), precarga `qwen3:4b` y corre
live-build sobre la config de `live-usb/`. Si ya tienes Ollama y el
modelo descargados, reutilízalos con `ARES_OLLAMA_DIR` y
`ARES_MODELS_DIR`. También hay un workflow manual de GitHub Actions
(`Build ARES USB image`).

¿Prefieres instalar ARES en tu Debian/Ubuntu ya instalado en vez de
usar la USB? Mira la [guía del agente](agent-loop-mvp.md): el mismo
código va en el paquete `.deb` (`scripts/build-deb.sh`) con
`ares setup` guiado según tu hardware.

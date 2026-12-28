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
- Secure Boot: la imagen usa el shim y GRUB firmados por Debian
  (`--uefi-secure-boot enable`), así que debería arrancar con Secure Boot
  activado. Aún no se ha probado en hardware real: si tu equipo la
  rechaza, desactívalo solo para usar la USB.

¿Usas Windows? La guía [ARES USB desde Windows](windows.md) explica cómo
verificar y grabar la USB desde Windows y cómo rescatar archivos de un
Windows que no inicia.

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
   `http://127.0.0.1:8000/api/v1/agent-loop/ui` (es la página de inicio
   de Firefox, en español) y el diagnóstico con `ares doctor`. En el menú
   de aplicaciones están **ARES: chat**, **ARES: interfaz web**,
   **ARES: diagnóstico** y **ARES: rescatar Windows**.

Mientras sube el escritorio, `ares-warmup` carga el modelo en memoria,
para que la primera respuesta no espere la lectura desde la USB.

Todo corre **en la laptop, sin nube**: el modelo es local y las
acciones pasan por herramientas tipadas con confirmación según el
riesgo. Lo que necesita root va por el broker `ares-broker`, que solo
acepta operaciones de su lista permitida.

## Persistencia (opcional)

Sin nada más, la sesión es efímera: al apagar, no queda nada. La imagen
ya arranca con `persistence`, así que si la USB tiene una partición con
etiqueta **`persistence`** y un archivo `persistence.conf` con `/ union`,
guarda tu configuración, archivos y modelos descargados entre arranques.
Desde Windows, Rufus en modo ISO la crea con su control de
«persistencia». Desde Linux, en el espacio libre de la USB:

```bash
sudo parted /dev/sdX mkpart primary ext4 4GiB 100%   # tras la imagen
lsblk /dev/sdX                                        # el número de la nueva partición puede variar
sudo mkfs.ext4 -L persistence /dev/sdX3
sudo mount /dev/sdX3 /mnt && echo '/ union' | sudo tee /mnt/persistence.conf && sudo umount /mnt
```

Para una imagen siempre efímera, pon `ARES_PERSISTENCE=no` en
`live-usb/personalizar.conf`.

## Si algo no va

- **No arranca:** prueba la otra entrada del menú (UEFI/BIOS), desactiva
  Secure Boot y Fast Boot, o regraba la USB con Etcher.
- **Sin wifi:** el firmware más común viene incluido; conecta por cable
  o pide en el chat «revisa mi red» para diagnosticar.
- **Va lento:** el modelo corre en CPU; en equipos modestos cada paso
  puede tardar. La primera respuesta tarda más si el modelo aún se está
  cargando desde la USB (una USB 3.0 ayuda mucho). Si tienes 16 GB+ de
  RAM, añade `toram` a la línea de arranque (tecla `e` en GRUB) para
  copiar todo a RAM: arranca más lento, pero después todo va más rápido. Con 16 GB+ de RAM y red, `ollama pull qwen3:8b` da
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
`ARES_MODELS_DIR`. El build necesita red hacia `deb.debian.org`,
`ollama.com` y `registry.ollama.ai`.

### Personalizar la imagen

Edita `live-usb/personalizar.conf` (o pasa otro con `--config FILE`):
nombre del equipo, idioma, teclado, zona horaria, modelo precargado,
persistencia, arranque silencioso y paquetes extra de Debian. El archivo
no se ejecuta: cada valor se valida antes de usarse.

```bash
sudo bash scripts/build-usb.sh --out dist --config mi-usb.conf
```

La imagen se adelgaza sola (hook `9000-ares-slim`): quita manuales,
documentación y traducciones que no sean español o inglés, conserva las
licencias y precompila ARES para que arranque más rápido.

### Probar la ISO antes de grabarla

`scripts/test-usb-qemu.sh` arranca la ISO en QEMU, sin red:

```bash
sudo apt install qemu-system-x86 ovmf xorriso
sh scripts/test-usb-qemu.sh dist/ares-usb-amd64.iso                 # BIOS + prueba de humo
sh scripts/test-usb-qemu.sh dist/ares-usb-amd64.iso --secure-boot   # UEFI con Secure Boot
```

En modo BIOS arranca con `ares.smoketest=poweroff`: dentro de la imagen,
`ares-smoketest` revisa Ollama, el modelo precargado, los servicios, la
API, una llamada real a herramientas del modelo y `ares doctor`, imprime
`ARES-SMOKE-RESULT: PASS` o `FAIL` en la consola serie y apaga la VM. En
un arranque normal esa prueba no corre. En modo UEFI arranca la ISO como
una laptop (con las llaves de Microsoft si pides `--secure-boot`) y
guarda capturas de pantalla. Con `/dev/kvm` tarda minutos; sin KVM,
mucho más.

El workflow manual `.github/workflows/usb-image.yml` hace todo en GitHub
Actions: construye la ISO en Debian 13, la arranca en ambos modos y deja
la ISO, su SHA256, el log serie y las capturas como artefactos.

Para publicar la ISO como Release: GitHub acepta archivos de hasta 2 GiB,
así que hay que partirla (`split -b 1900M ares-usb-amd64.iso
ares-usb-amd64.iso.part-`) y unirla al descargar (`cat
ares-usb-amd64.iso.part-* > ares-usb-amd64.iso`, o `copy /b` en Windows),
verificando el SHA256 de la ISO completa.

Las pruebas de `ares-windows` corren sin dependencias:

```bash
python3 -m unittest discover -s live-usb/tests
```

¿Prefieres instalar ARES en tu Debian/Ubuntu ya instalado en vez de
usar la USB? Mira la [guía del agente](agent-loop-mvp.md): el mismo
código va en el paquete `.deb` (`scripts/build-deb.sh`) con
`ares setup` guiado según tu hardware.

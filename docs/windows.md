# ARES USB desde Windows

Esta guía es para quien usa Windows: grabar la USB, arrancar la laptop
con ella y, si Windows ya no inicia, rescatar tus archivos.

## 1. Verificar y grabar la USB

1. Descarga `ares-usb-amd64.iso` y `ares-usb-amd64.iso.sha256` en la misma
   carpeta. Si la ISO viene partida en `ares-usb-amd64.iso.part-aa`,
   `-ab`… (GitHub no acepta archivos de más de 2 GiB), únela en una
   terminal con
   `copy /b ares-usb-amd64.iso.part-aa + ares-usb-amd64.iso.part-ab ares-usb-amd64.iso`.
2. Verifica la descarga: copia `scripts\windows\verificar-iso.ps1` a esa
   carpeta, clic derecho → **Ejecutar con PowerShell**. Te dice si el
   SHA256 coincide, qué USB tienes conectadas y si tu Windows tiene
   BitLocker o Inicio rápido (ver abajo). No graba ni toca discos.
   Sin el script: `Get-FileHash .\ares-usb-amd64.iso -Algorithm SHA256`.
3. Graba con **Rufus** (rufus.ie): elige la USB y la ISO → Empezar.
   Cuando pregunte, elige **Escribir en modo Imagen DD**. Es el modo más
   seguro con esta imagen (UEFI y BIOS).
   - *Modo ISO de Rufus (opcional):* permite crear una partición de
     **persistencia** con el control deslizante, para que tus cambios se
     queden entre arranques. La imagen ya trae `persistence` en el
     arranque, así que la usa sola si existe. Si con modo ISO no
     arranca, regraba en modo DD.
   - **balenaEtcher** también sirve: «Flash from file» → ISO → USB.

> ⚠️ Grabar borra todo lo que tenga la USB. Revisa el número de disco.

## 2. Antes de arrancar desde la USB

- **BitLocker:** muchas laptops con Windows 11 vienen cifradas. Si cambias
  Secure Boot u otras opciones del BIOS, Windows te pedirá la clave de
  recuperación de 48 dígitos al volver. Búscala antes en
  aka.ms/myrecoverykey (con tu cuenta Microsoft) y anótala.
- **Inicio rápido:** con Inicio rápido activado, Windows no se apaga del
  todo y su disco queda «a medias». ARES lo detecta y solo lo lee, nunca
  escribe. Para copiar archivos no necesitas desactivarlo.
- **Secure Boot:** la imagen arranca con el shim y GRUB firmados por
  Debian, que la mayoría de las laptops aceptan con Secure Boot activado.
  Si tu equipo la rechaza, desactívalo solo para esta prueba y vuelve a
  activarlo después.

## 3. Arrancar

Con la laptop apagada, enciéndela pulsando la tecla del menú de arranque y
elige la USB (la entrada que dice **UEFI** si hay dos):

| Marca | Menú de arranque | BIOS/UEFI |
|---|---|---|
| HP | `Esc` y luego `F9` | `F10` |
| Dell | `F12` | `F2` |
| Lenovo | `F12` (o el botón Novo) | `F1`/`F2` |
| Asus | `Esc` o `F8` | `F2`/`Supr` |
| Acer | `F12` | `F2` |
| MSI | `F11` | `Supr` |

Desde Windows también puedes: **Configuración → Sistema → Recuperación →
Inicio avanzado → Reiniciar ahora → Usar un dispositivo → USB**.

## 4. Rescatar archivos de un Windows que no inicia

En el menú de aplicaciones de la USB abre **ARES: rescatar Windows**, o en
una terminal:

```bash
sudo ares-windows detectar                  # discos, Windows, BitLocker, salud SMART
sudo ares-windows montar /dev/nvme0n1p3     # monta Windows en SOLO LECTURA
sudo ares-windows bitlocker /dev/nvme0n1p3  # si está cifrado: pide la clave
sudo ares-windows respaldar /mnt/windows/nvme0n1p3/Users/Ana /media/ares/MIUSB
sudo ares-windows desmontar
```

- El disco de Windows siempre se monta en solo lectura.
- `respaldar` revisa que el destino exista, que quepa y que no esté en la
  RAM de la sesión (se perdería al apagar), y pregunta antes de copiar.
- Si SMART marca el disco como fallando, copia primero lo más importante:
  cada lectura extra puede empeorarlo. Para discos muy dañados vienen
  `ddrescue` y `photorec`/`testdisk`.

## 5. Volver a Windows

Apaga, quita la USB y enciende. Si cambiaste Secure Boot, vuelve a
activarlo; si Windows pide la clave de BitLocker, es la que anotaste.

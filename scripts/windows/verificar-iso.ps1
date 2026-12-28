# Verifica la ISO de ARES antes de grabarla (Windows 10/11, PowerShell 5.1+).
#
#   Clic derecho > "Ejecutar con PowerShell", o en una terminal:
#   powershell -ExecutionPolicy Bypass -File .\verificar-iso.ps1 [ruta\ares-usb-amd64.iso]
#
# Solo lee archivos: no graba nada ni toca discos. Para grabar usa Rufus
# o balenaEtcher (ver docs/windows.md).
param(
    [string]$Iso = (Join-Path $PSScriptRoot 'ares-usb-amd64.iso')
)
$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $Iso)) {
    $Iso = Join-Path (Get-Location) 'ares-usb-amd64.iso'
}
if (-not (Test-Path -LiteralPath $Iso)) {
    Write-Host "No encuentro ares-usb-amd64.iso. Pasa la ruta: .\verificar-iso.ps1 C:\ruta\ares-usb-amd64.iso" -ForegroundColor Yellow
    exit 1
}
$shaFile = "$Iso.sha256"
$size = [math]::Round((Get-Item -LiteralPath $Iso).Length / 1GB, 2)
Write-Host "ISO: $Iso ($size GB)"
Write-Host "Calculando SHA256 (tarda un poco)..."
$actual = (Get-FileHash -LiteralPath $Iso -Algorithm SHA256).Hash.ToLower()
Write-Host "SHA256: $actual"

if (Test-Path -LiteralPath $shaFile) {
    $expected = ((Get-Content -LiteralPath $shaFile -Raw).Trim() -split '\s+')[0].ToLower()
    if ($actual -eq $expected) {
        Write-Host "OK: la ISO coincide con $([IO.Path]::GetFileName($shaFile))." -ForegroundColor Green
    } else {
        Write-Host "NO COINCIDE: la descarga esta danada o no es la original. Vuelve a descargarla." -ForegroundColor Red
        Write-Host "Esperado: $expected"
        exit 2
    }
} else {
    Write-Host "No hay $([IO.Path]::GetFileName($shaFile)) junto a la ISO: compara el SHA256 a mano." -ForegroundColor Yellow
}

# Ayuda para elegir la USB correcta en Rufus/Etcher (solo lectura).
$usb = @(Get-Disk -ErrorAction SilentlyContinue | Where-Object { $_.BusType -eq 'USB' })
if ($usb.Count -gt 0) {
    Write-Host "`nUSB conectadas (se BORRA todo lo que tenga la que elijas):"
    $usb | ForEach-Object {
        $gb = [math]::Round($_.Size / 1GB, 1)
        Write-Host ("  Disco {0}: {1} - {2} GB" -f $_.Number, $_.FriendlyName, $gb)
    }
    $small = @($usb | Where-Object { $_.Size -lt 15GB })
    if ($small.Count -gt 0) {
        Write-Host "  Nota: la ISO ocupa unos $size GB; con una USB de 16 GB o mas queda espacio para persistencia." -ForegroundColor Yellow
    }
}

# Avisos que evitan problemas al arrancar desde la USB.
try {
    $bl = Get-BitLockerVolume -MountPoint $env:SystemDrive -ErrorAction Stop
    if ($bl.ProtectionStatus -eq 'On') {
        Write-Host "`nBitLocker esta activo en $($env:SystemDrive). Anota tu clave de recuperacion" -ForegroundColor Yellow
        Write-Host "(aka.ms/myrecoverykey) antes de cambiar Secure Boot o el orden de arranque."
    }
} catch { }
try {
    $hb = Get-ItemPropertyValue 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power' HiberbootEnabled -ErrorAction Stop
    if ($hb -eq 1) {
        Write-Host "`nInicio rapido de Windows esta activado: ARES abrira tu disco solo en lectura." -ForegroundColor Yellow
        Write-Host "Si quieres desactivarlo: Panel de control > Opciones de energia > Elegir el comportamiento de los botones."
    }
} catch { }
Write-Host "`nSiguiente paso: abre Rufus, elige la ISO y la USB, y en el aviso escoge 'Modo DD'."

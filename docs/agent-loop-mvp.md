# ARES Agent Loop (MVP) — el modelo decide y actúa

Este es el rediseño que pone al modelo local en el centro: chateas en
lenguaje natural («no tengo internet», «instálame VLC», «libera espacio»)
y ARES **observa → decide → actúa → verifica** con herramientas tipadas.
No hay shell genérica ni decisiones por palabras clave.

## Formato principal: USB booteable

Imagen Debian 13 con ARES + Ollama + `qwen3:4b` precargados, sin
descargar nada al arrancar: [usb-booteable.md](usb-booteable.md).

## Instalar en Debian/Ubuntu ya instalado (.deb + setup)

```bash
scripts/build-deb.sh --out dist
sudo apt install ./dist/ares_0.1.0_all.deb
ares setup        # detecta hardware, elige modelo, verifica Ollama
ares doctor       # diagnóstico sin cambios
ares chat "No tengo internet"
```

## Probarlo en 1 minuto (sin modelo, sistema simulado)

```bash
cd backend
python -m venv .venv && .venv/bin/pip install -e .
PYTHONPATH=src .venv/bin/python -m ares.agentloop demo
```

La demo corre los 5 casos del MVP (sin internet, instalar programa,
liberar espacio, servicio caído, audio) contra una máquina simulada con
fallos inducidos, usando el loop, la política y las herramientas reales.

## Usarlo de verdad (Debian 13 / Ubuntu LTS instalado)

1. Instala Ollama y el modelo según tu hardware:
   - ≥16 GB RAM o GPU ≥8 GB: `ollama pull qwen3:8b` (por defecto)
   - 8–15 GB RAM: `ollama pull qwen3:4b` (fallback automático si el 8b no está)
2. Chatea desde la CLI (ves cada acción en vivo y confirmas lo riesgoso):

   ```bash
   ares-agent chat "No tengo internet"
   ares-agent chat --mode observe "¿Cómo está mi equipo?"
   ares-agent chat --mode autonomous "Reinicia el servicio de impresión"
   ```

3. O levanta la API y abre la UI mínima:

   ```bash
   uvicorn ares.main:create_app --factory --host 127.0.0.1 --port 8000
   # http://127.0.0.1:8000/api/v1/agent-loop/ui
   ```

   API: `POST /api/v1/agent-loop/runs`, `GET .../runs/{id}`,
   `GET .../runs/{id}/events` (SSE), `POST .../runs/{id}/confirm`,
   `POST .../runs/{id}/cancel`, `GET /api/v1/agent-loop/tools`.

Configuración por entorno: `ARES_AI_MODEL` (def. `qwen3:8b`),
`ARES_AI_FALLBACK_MODEL` (def. `qwen3:4b`), `ARES_AI_BASE_URL`
(def. `http://127.0.0.1:11434`), `ARES_BROKER_SOCKET`
(def. `/run/ares/broker.sock`).

## Autonomía y riesgo

| Nivel | Ejemplos | Regla |
|---|---|---|
| R0 lectura | estado de red, logs, info del sistema | Automático |
| R1 reversible | reiniciar servicio, volumen, config con backup | Asistido: confirma 1 vez por run · Autónomo: automático |
| R2 impactante | instalar paquete, cambiar wifi | Confirmación con simulación/vista previa |
| R3 destructivo | desinstalar, borrar caché/papelera | Confirmación por acción, nunca automático |

Modos: `observe` (solo lectura), `assisted` (defecto), `autonomous`.
El borrado solo acepta la lista segura (`~/.cache`, papelera); la
configuración solo rutas allowlist con checkpoint y `config.restore`.

## Broker privilegiado

Las operaciones que necesitan root (systemctl, apt, nmcli) van por
`ares-broker`: un servicio root mínimo en un socket Unix que revalida
allowlist de binarios y grants de un solo uso ligados a herramienta +
argumentos. Sin shell, nunca.

```bash
sudo install -m 644 packaging/ares-broker.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now ares-broker
```

Ajusta `--allow-uid` en la unidad a tu UID. Si el broker no corre y ARES
no es root, las herramientas privilegiadas devuelven un error estructurado
`broker_unavailable` en vez de escalar en silencio.

## Qué falta para el MVP completo en VM

- Validar los 5 casos en VM Debian 13 y Ubuntu LTS con `qwen3:8b` real
  (y 1/4/5 con `qwen3:4b`), con fallos inducidos y comprobación externa.
- Persistencia de runs/auditoría en SQLite (hoy la API guarda runs en memoria).
- Frontend completo (hoy UI mínima + CLI).

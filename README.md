# DSoundPro — Discord Music Bot (Standalone VPS Edition)

Bot independiente de música para canales de voz de Discord basado en el motor de **DSoundPro** (`MusicEngine` + `RadioEngine` + controles interactivos en el chat del canal de voz + cifrado DAVE E2EE).

## Comandos en Discord

- `/play <canción o URL>` — busca y reproduce (envía tarjeta con botones interactivos al chat del canal de voz)
- `/pause` / `/resume` — pausar o reanudar
- `/skip` — saltar a la siguiente canción
- `/queue` — ver la cola
- `/radio` — activar/desactivar la radio automática
- `/volume <5-150>` — ajustar volumen
- `/nowplaying` — volver a mostrar los botones de control
- `/stop` / `/leave` — detener o salir de la llamada

---

## Despliegue en VPS Linux (Ubuntu / Debian / Oracle Cloud)

```bash
# 1. Instalar dependencias del sistema
sudo apt update && sudo apt install -y python3 python3-venv python3-pip ffmpeg libopus0 libsodium23 git

# 2. Clonar tu repo
git clone <URL_DE_TU_REPO>
cd DSoundPro-DiscordBot

# 3. Crear entorno virtual e instalar paquetes
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 4. Probar
export DISCORD_BOT_TOKEN="TU_TOKEN_AQUI"
python run_discord_bot.py
```

### Dejarlo corriendo 24/7 con `systemd`

Crea `/etc/systemd/system/dsoundpro-bot.service`:

```ini
[Unit]
Description=DSoundPro Discord Music Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/ubuntu/DSoundPro-DiscordBot
Environment="DISCORD_BOT_TOKEN=TU_TOKEN_AQUI"
# Opcional si YouTube pide sesión desde la IP del VPS:
# Environment="YTDLP_COOKIES_FILE=/home/ubuntu/DSoundPro-DiscordBot/data/cookies.txt"
ExecStart=/home/ubuntu/DSoundPro-DiscordBot/.venv/bin/python run_discord_bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Actívalo con:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now dsoundpro-bot
sudo systemctl status dsoundpro-bot
```

---

## Despliegue con Docker (opcional)

```bash
docker build -t dsoundpro-bot .
docker run -d --name dsoundpro-bot --restart unless-stopped \
  -e DISCORD_BOT_TOKEN="TU_TOKEN_AQUI" \
  -v $(pwd)/data:/app/data \
  dsoundpro-bot
```

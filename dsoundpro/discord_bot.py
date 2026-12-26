"""Optional Hybrid Discord Music Bot add-on for DSoundPro.

Runs inside FastAPI's asyncio event loop only when enabled by the user.
If `discord.py[voice]` is not installed (e.g. basic DSoundPro build), this module
degrades gracefully with `DISCORD_AVAILABLE = False` and zero runtime overhead.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import DATA_DIR, get_ffmpeg_path

logger = logging.getLogger("dsoundpro.discord_bot")

try:
    import discord
    from discord import app_commands

    DISCORD_AVAILABLE = True
    DISCORD_IMPORT_ERROR = ""
except Exception as _exc:  # pragma: no cover - basic build without discord.py
    discord = None  # type: ignore[assignment]
    app_commands = None  # type: ignore[assignment]
    DISCORD_AVAILABLE = False
    DISCORD_IMPORT_ERROR = str(_exc)


_DAVEY_PATCH_APPLIED = False


def _ensure_davey_02_compat_patch() -> None:
    """Bridge discord.py 2.7.1 with davey >= 0.2.0 transition lifecycle.

    In davey 0.2.x, process_welcome()/process_commit() no longer auto-activate encryption
    keys until prepare_transition() and execute_transition() are explicitly called.
    Without this shim, dave_session.ready stays False (can_encrypt=False) and Discord
    silently drops all outgoing audio frames while showing the green speaking ring.
    """
    global _DAVEY_PATCH_APPLIED
    if _DAVEY_PATCH_APPLIED or not DISCORD_AVAILABLE:
        return
    try:
        import struct
        import davey
        from discord.gateway import DiscordVoiceWebSocket
        from discord.voice_state import VoiceConnectionState
    except Exception:
        return

    if not (hasattr(davey.DaveSession, "prepare_transition") and hasattr(davey.DaveSession, "execute_transition")):
        _DAVEY_PATCH_APPLIED = True
        return

    orig_execute = VoiceConnectionState._execute_transition
    orig_recv_msg = DiscordVoiceWebSocket.received_message
    orig_recv_bin = DiscordVoiceWebSocket.received_binary_message

    async def _patched_execute_transition(self: Any, transition_id: int) -> None:
        await orig_execute(self, transition_id)
        sess = getattr(self, "dave_session", None)
        if sess is not None and hasattr(sess, "execute_transition"):
            try:
                sess.execute_transition(transition_id)
            except Exception as exc:
                logger.debug("davey execute_transition(%s) ignored: %s", transition_id, exc)

    async def _patched_received_message(self: Any, msg: dict[str, Any]) -> None:
        if msg.get("op") == self.DAVE_PREPARE_TRANSITION:
            state = getattr(self, "_connection", None)
            sess = getattr(state, "dave_session", None) if state else None
            data = msg.get("d") or {}
            if sess is not None and hasattr(sess, "prepare_transition"):
                try:
                    sess.prepare_transition(int(data.get("transition_id", 0)), int(data.get("protocol_version", 0)))
                except Exception as exc:
                    logger.debug("davey prepare_transition ignored: %s", exc)
        await orig_recv_msg(self, msg)

    async def _patched_received_binary(self: Any, msg: bytes) -> None:
        op = msg[2] if len(msg) > 2 else -1
        state = getattr(self, "_connection", None)
        sess = getattr(state, "dave_session", None) if state else None
        if sess is not None and op in (self.MLS_ANNOUNCE_COMMIT_TRANSITION, self.MLS_WELCOME) and len(msg) > 5:
            self.seq_ack = struct.unpack_from(">H", msg, 0)[0]
            transition_id = struct.unpack_from(">H", msg, 3)[0]
            try:
                if op == self.MLS_ANNOUNCE_COMMIT_TRANSITION:
                    sess.process_commit(msg[5:])
                else:
                    sess.process_welcome(msg[5:])
                sess.prepare_transition(transition_id, state.dave_protocol_version)
                if transition_id == 0:
                    sess.execute_transition(0)
                else:
                    state.dave_pending_transitions[transition_id] = state.dave_protocol_version
                    await self.send_transition_ready(transition_id)
                logger.info(
                    "DAVE MLS op=%s transition=%s -> ready=%s can_encrypt=%s",
                    op,
                    transition_id,
                    getattr(sess, "ready", "?"),
                    getattr(state, "can_encrypt", "?"),
                )
            except Exception as exc:
                logger.warning("DAVE MLS op=%s transition=%s error: %s", op, transition_id, exc)
                await state._recover_from_invalid_commit(transition_id)
            return
        await orig_recv_bin(self, msg)

    VoiceConnectionState._execute_transition = _patched_execute_transition
    DiscordVoiceWebSocket.received_message = _patched_received_message
    DiscordVoiceWebSocket.received_binary_message = _patched_received_binary
    _DAVEY_PATCH_APPLIED = True
    logger.info("Aplicado puente de compatibilidad DAVE E2EE (discord.py 2.7 + davey 0.2.x).")


def _fmt_duration(seconds: int | float | None) -> str:
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return "—"
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _mask_token(token: str) -> str:
    t = (token or "").strip()
    if len(t) < 8:
        return ""
    return f"••••{t[-4:]}"


def _sanitize_track_summary(track: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(track, dict):
        return None
    return {
        "id": str(track.get("id") or ""),
        "title": str(track.get("title") or "Sin título"),
        "artist": str(track.get("artist") or "Artista desconocido"),
        "album": str(track.get("album") or ""),
        "duration": int(track.get("duration") or 0),
        "cover_url": str(track.get("cover_url") or ""),
        "source": str(track.get("source") or "online"),
    }


@dataclass
class GuildPlayerState:
    guild_id: int
    queue: deque[dict[str, Any]] = field(default_factory=deque)
    current_track: dict[str, Any] | None = None
    last_track: dict[str, Any] | None = None
    volume: float = 0.65
    autoplay_radio: bool = True
    is_paused: bool = False
    history_ids: deque[str] = field(default_factory=lambda: deque(maxlen=60))
    control_message: Any = None
    control_channel: Any = None
    idle_task: asyncio.Task[Any] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


if DISCORD_AVAILABLE:

    def _build_now_playing_embed(player: GuildPlayerState, guild_name: str = "") -> discord.Embed:
        track = player.current_track
        if not track:
            embed = discord.Embed(
                title="⏹️ Reproducción detenida",
                description="Usa `/play <canción>` o envía música desde **DSoundPro** para empezar.",
                color=discord.Color.from_rgb(100, 116, 139),
            )
            embed.set_footer(text=f"DSoundPro • Modo Discord{f' • {guild_name}' if guild_name else ''}")
            return embed

        status_title = "⏸️ En pausa" if player.is_paused else "🎵 Reproduciendo ahora"
        color = discord.Color.from_rgb(234, 179, 8) if player.is_paused else discord.Color.from_rgb(139, 92, 246)
        title = str(track.get("title") or "Sin título")
        artist = str(track.get("artist") or "Artista desconocido")
        embed = discord.Embed(
            title=status_title,
            description=f"**{title}**\n{artist}",
            color=color,
        )
        cover = str(track.get("cover_url") or "")
        if cover.startswith(("http://", "https://")):
            embed.set_thumbnail(url=cover)
        embed.add_field(name="Duración", value=_fmt_duration(track.get("duration")), inline=True)
        embed.add_field(name="Volumen", value=f"{int(round(player.volume * 100))}%", inline=True)
        embed.add_field(name="Radio", value="ON" if player.autoplay_radio else "OFF", inline=True)
        if player.queue:
            nxt = player.queue[0]
            nxt_text = f"{nxt.get('title', '—')} — {nxt.get('artist', '')}"
            embed.add_field(
                name=f"A continuación ({len(player.queue)} en cola)",
                value=nxt_text[:1000],
                inline=False,
            )
        embed.set_footer(text="DSoundPro • Controles interactivos en vivo")
        return embed

    def _build_queue_embed(player: GuildPlayerState) -> discord.Embed:
        lines: list[str] = []
        if player.current_track:
            ct = player.current_track
            lines.append(
                f"**Ahora:** {ct.get('title', '—')} — *{ct.get('artist', '')}* (`{_fmt_duration(ct.get('duration'))}`)"
            )
        if player.queue:
            lines.append("")
            for idx, tr in enumerate(list(player.queue)[:10], start=1):
                lines.append(
                    f"`{idx}.` {tr.get('title', '—')} — *{tr.get('artist', '')}* (`{_fmt_duration(tr.get('duration'))}`)"
                )
            if len(player.queue) > 10:
                lines.append(f"... y **{len(player.queue) - 10}** más.")
        else:
            lines.append("\n*La cola está vacía.*" + (" (Radio automática activa)" if player.autoplay_radio else ""))
        return discord.Embed(
            title="📋 Cola de reproducción",
            description="\n".join(lines)[:4000],
            color=discord.Color.from_rgb(99, 102, 241),
        )

    class DiscordPlayerControlsView(discord.ui.View):
        """Interactive buttons attached to the Now Playing message in the voice channel text chat."""

        def __init__(self, manager: "DiscordBotManager", guild_id: int) -> None:
            super().__init__(timeout=None)
            self.manager = manager
            self.guild_id = guild_id
            self._sync_button_states()

        def _sync_button_states(self) -> None:
            player = self.manager.get_player(self.guild_id)
            self.btn_pause_resume.label = "Reanudar" if player.is_paused else "Pausar"
            self.btn_pause_resume.emoji = "▶️" if player.is_paused else "⏸️"
            self.btn_pause_resume.style = (
                discord.ButtonStyle.success if player.is_paused else discord.ButtonStyle.primary
            )
            self.btn_radio.label = f"Radio: {'ON' if player.autoplay_radio else 'OFF'}"
            self.btn_radio.style = (
                discord.ButtonStyle.success if player.autoplay_radio else discord.ButtonStyle.secondary
            )

        async def _check_same_voice(self, interaction: discord.Interaction) -> bool:
            guild = interaction.guild
            vc = guild.voice_client if guild else None
            user_voice = getattr(interaction.user, "voice", None)
            if vc and vc.channel and (not user_voice or user_voice.channel != vc.channel):
                await interaction.response.send_message(
                    "Debes estar en el mismo canal de voz que el bot para usar los controles.",
                    ephemeral=True,
                )
                return False
            return True

        @discord.ui.button(label="Pausar", emoji="⏸️", style=discord.ButtonStyle.primary, row=0)
        async def btn_pause_resume(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
            if not await self._check_same_voice(interaction):
                return
            await self.manager.control(self.guild_id, "toggle_pause")
            self._sync_button_states()
            player = self.manager.get_player(self.guild_id)
            embed = _build_now_playing_embed(player, interaction.guild.name if interaction.guild else "")
            await interaction.response.edit_message(embed=embed, view=self)

        @discord.ui.button(label="Siguiente", emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
        async def btn_skip(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
            if not await self._check_same_voice(interaction):
                return
            await interaction.response.defer()
            await self.manager.control(self.guild_id, "skip")

        @discord.ui.button(label="Detener", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
        async def btn_stop(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
            if not await self._check_same_voice(interaction):
                return
            await self.manager.control(self.guild_id, "stop")
            self._sync_button_states()
            player = self.manager.get_player(self.guild_id)
            embed = _build_now_playing_embed(player, interaction.guild.name if interaction.guild else "")
            await interaction.response.edit_message(embed=embed, view=self)

        @discord.ui.button(label="Radio: ON", emoji="📻", style=discord.ButtonStyle.success, row=0)
        async def btn_radio(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
            if not await self._check_same_voice(interaction):
                return
            player = self.manager.get_player(self.guild_id)
            await self.manager.control(self.guild_id, "radio", not player.autoplay_radio)
            self._sync_button_states()
            embed = _build_now_playing_embed(player, interaction.guild.name if interaction.guild else "")
            await interaction.response.edit_message(embed=embed, view=self)

        @discord.ui.button(label="-15%", emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
        async def btn_vol_down(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
            if not await self._check_same_voice(interaction):
                return
            player = self.manager.get_player(self.guild_id)
            await self.manager.control(self.guild_id, "volume", max(0.05, round(player.volume - 0.15, 2)))
            self._sync_button_states()
            embed = _build_now_playing_embed(player, interaction.guild.name if interaction.guild else "")
            await interaction.response.edit_message(embed=embed, view=self)

        @discord.ui.button(label="+15%", emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
        async def btn_vol_up(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
            if not await self._check_same_voice(interaction):
                return
            player = self.manager.get_player(self.guild_id)
            await self.manager.control(self.guild_id, "volume", min(1.5, round(player.volume + 0.15, 2)))
            self._sync_button_states()
            embed = _build_now_playing_embed(player, interaction.guild.name if interaction.guild else "")
            await interaction.response.edit_message(embed=embed, view=self)

        @discord.ui.button(label="Cola", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
        async def btn_queue(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
            player = self.manager.get_player(self.guild_id)
            await interaction.response.send_message(embed=_build_queue_embed(player), ephemeral=True)

        @discord.ui.button(label="Salir", emoji="👋", style=discord.ButtonStyle.secondary, row=1)
        async def btn_leave(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
            if not await self._check_same_voice(interaction):
                return
            await interaction.response.defer()
            await self.manager.leave_guild(self.guild_id)


class DiscordBotManager:
    """Manages the optional Discord Music Bot lifecycle, voice playback, and UI/Slash commands."""

    IDLE_TIMEOUT_SEC = 300

    def __init__(self, engine: Any, radio: Any, db: Any, config_path: Path | None = None) -> None:
        self.engine = engine
        self.radio = radio
        self.db = db
        self.config_path = config_path or (DATA_DIR / "discord_bot.json")
        self._config: dict[str, Any] = self._load_config()
        self._players: dict[int, GuildPlayerState] = {}
        self._client: Any = None
        self._tree: Any = None
        self._runner_task: asyncio.Task[Any] | None = None
        self._state: str = "offline"  # offline | connecting | online | error
        self._last_error: str = ""
        self._loop: asyncio.AbstractEventLoop | None = None

    # ------------------------------------------------------------------
    # Private local config (stored ONLY in data/discord_bot.json)
    # ------------------------------------------------------------------

    def _default_config(self) -> dict[str, Any]:
        return {
            "token": "",
            "enabled": False,
            "auto_start": False,
            "default_volume": 0.65,
            "autoplay_radio": True,
        }

    def _load_config(self) -> dict[str, Any]:
        cfg = self._default_config()
        try:
            if self.config_path.is_file():
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cfg.update({k: raw[k] for k in cfg if k in raw})
        except Exception:
            pass
        cfg["default_volume"] = max(0.05, min(1.5, float(cfg.get("default_volume") or 0.65)))
        cfg["enabled"] = bool(cfg.get("enabled", False))
        cfg["auto_start"] = bool(cfg.get("auto_start", False))
        cfg["autoplay_radio"] = bool(cfg.get("autoplay_radio", True))
        cfg["token"] = str(cfg.get("token") or "").strip()
        return cfg

    def _save_config(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(self._config, indent=2, ensure_ascii=False), encoding="utf-8")

    def update_config(
        self,
        *,
        token: str | None = None,
        clear_token: bool = False,
        enabled: bool | None = None,
        auto_start: bool | None = None,
        default_volume: float | None = None,
        autoplay_radio: bool | None = None,
    ) -> dict[str, Any]:
        if clear_token:
            self._config["token"] = ""
            self._config["auto_start"] = False
        elif token is not None:
            cleaned = token.strip()
            if cleaned:
                self._config["token"] = cleaned
        if enabled is not None:
            self._config["enabled"] = bool(enabled)
        if auto_start is not None:
            self._config["auto_start"] = bool(auto_start)
        if default_volume is not None:
            self._config["default_volume"] = max(0.05, min(1.5, float(default_volume)))
        if autoplay_radio is not None:
            self._config["autoplay_radio"] = bool(autoplay_radio)
            for p in self._players.values():
                p.autoplay_radio = self._config["autoplay_radio"]
        self._save_config()
        return self.get_status()

    def get_player(self, guild_id: int) -> GuildPlayerState:
        gid = int(guild_id)
        player = self._players.get(gid)
        if player is None:
            player = GuildPlayerState(
                guild_id=gid,
                volume=float(self._config.get("default_volume", 0.65)),
                autoplay_radio=bool(self._config.get("autoplay_radio", True)),
            )
            self._players[gid] = player
        return player

    # ------------------------------------------------------------------
    # Status & Introspection for DSoundPro UI
    # ------------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        guilds_out: list[dict[str, Any]] = []
        bot_name = ""
        bot_avatar = ""
        if DISCORD_AVAILABLE and self._client and self._client.is_ready() and self._client.user:
            bot_name = str(self._client.user.display_name or self._client.user.name)
            try:
                bot_avatar = str(self._client.user.display_avatar.url)
            except Exception:
                bot_avatar = ""
            for g in self._client.guilds:
                vc = g.voice_client
                connected_ch_id = str(vc.channel.id) if vc and vc.is_connected() and vc.channel else ""
                player = self.get_player(g.id)
                vcs = []
                for ch in g.voice_channels:
                    vcs.append(
                        {
                            "id": str(ch.id),
                            "name": ch.name,
                            "members": len([m for m in ch.members if not m.bot]),
                        }
                    )
                guilds_out.append(
                    {
                        "id": str(g.id),
                        "name": g.name,
                        "voice_channels": vcs,
                        "connected_channel_id": connected_ch_id,
                        "connected_channel_name": vc.channel.name if vc and vc.is_connected() and vc.channel else "",
                        "current_track": _sanitize_track_summary(player.current_track),
                        "is_paused": bool(player.is_paused),
                        "volume": round(float(player.volume), 2),
                        "autoplay_radio": bool(player.autoplay_radio),
                        "queue_count": len(player.queue),
                        "queue_preview": [_sanitize_track_summary(t) for t in list(player.queue)[:8]],
                    }
                )

        return {
            "available": DISCORD_AVAILABLE,
            "import_error": DISCORD_IMPORT_ERROR,
            "state": self._state,
            "error": self._last_error,
            "bot_name": bot_name,
            "bot_avatar": bot_avatar,
            "has_token": bool(self._config.get("token")),
            "token_hint": _mask_token(self._config.get("token") or ""),
            "enabled": bool(self._config.get("enabled", False)),
            "auto_start": bool(self._config.get("auto_start", False)),
            "default_volume": round(float(self._config.get("default_volume", 0.65)), 2),
            "autoplay_radio": bool(self._config.get("autoplay_radio", True)),
            "guilds": guilds_out,
        }

    # ------------------------------------------------------------------
    # Bot Lifecycle
    # ------------------------------------------------------------------

    async def maybe_auto_start(self) -> None:
        if DISCORD_AVAILABLE and self._config.get("enabled") and self._config.get("auto_start") and self._config.get("token"):
            try:
                await self.start()
            except Exception as exc:
                self._state = "error"
                self._last_error = str(exc)

    async def start(self, token_override: str | None = None) -> dict[str, Any]:
        if not DISCORD_AVAILABLE:
            raise RuntimeError(
                "El complemento de Discord no está instalado en esta compilación. "
                "Instala requirements-discord.txt o usa la compilación con --with-discord."
            )
        token = (token_override or self._config.get("token") or "").strip()
        if not token:
            raise ValueError("Primero guarda tu Bot Token de Discord.")
        if token_override:
            self._config["token"] = token
            self._config["enabled"] = True
            self._save_config()

        if self._runner_task and not self._runner_task.done() and self._state in ("connecting", "online"):
            return self.get_status()

        await self.stop()

        self._loop = asyncio.get_running_loop()
        self._state = "connecting"
        self._last_error = ""
        _ensure_davey_02_compat_patch()

        intents = discord.Intents.default()
        intents.guilds = True
        intents.voice_states = True

        client = discord.Client(intents=intents)
        tree = app_commands.CommandTree(client)
        self._client = client
        self._tree = tree
        self._register_events_and_commands(client, tree)

        ready_event = asyncio.Event()

        @client.event
        async def on_ready() -> None:
            self._state = "online"
            self._last_error = ""
            try:
                # Clear any previously duplicated per-guild copies so each command appears only once
                for g in client.guilds:
                    try:
                        tree.clear_commands(guild=g)
                        await tree.sync(guild=g)
                    except Exception as g_exc:
                        logger.warning("No se pudieron limpiar comandos locales en %s: %s", g.name, g_exc)
                await tree.sync()
            except Exception as exc:
                logger.warning("No se pudieron sincronizar comandos slash: %s", exc)
            ready_event.set()

        async def _run_client() -> None:
            try:
                await client.start(token)
            except discord.LoginFailure:
                self._state = "error"
                self._last_error = "Token de Discord inválido. Revisa tu Bot Token en el Developer Portal."
                ready_event.set()
            except asyncio.CancelledError:
                self._state = "offline"
            except Exception as exc:
                self._state = "error"
                self._last_error = f"Error del bot de Discord: {exc}"
                ready_event.set()
            finally:
                if self._state != "error":
                    self._state = "offline"

        self._runner_task = asyncio.create_task(_run_client(), name="dsoundpro-discord-bot")
        try:
            await asyncio.wait_for(ready_event.wait(), timeout=15.0)
        except asyncio.TimeoutError:
            pass

        if self._state == "error":
            raise RuntimeError(self._last_error or "No se pudo conectar el bot de Discord.")
        return self.get_status()

    async def stop(self) -> dict[str, Any]:
        for player in list(self._players.values()):
            if player.idle_task and not player.idle_task.done():
                player.idle_task.cancel()
            player.queue.clear()
            player.current_track = None
            player.is_paused = False

        if self._client is not None:
            try:
                for vc in list(getattr(self._client, "voice_clients", []) or []):
                    try:
                        vc.stop()
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
                await self._client.close()
            except Exception:
                pass
            self._client = None
            self._tree = None

        if self._runner_task and not self._runner_task.done():
            self._runner_task.cancel()
            try:
                await self._runner_task
            except Exception:
                pass
        self._runner_task = None
        self._state = "offline"
        return self.get_status()

    # ------------------------------------------------------------------
    # Discord Events & Slash Commands
    # ------------------------------------------------------------------

    def _register_events_and_commands(self, client: Any, tree: Any) -> None:
        @client.event
        async def on_voice_state_update(member: Any, _before: Any, _after: Any) -> None:
            guild = member.guild
            vc = guild.voice_client if guild else None
            if not vc or not vc.is_connected() or not vc.channel:
                return
            humans = [m for m in vc.channel.members if not m.bot]
            if not humans:
                self._schedule_idle_disconnect(guild.id, delay=120)

        @tree.command(name="play", description="Reproduce o añade a la cola una canción o URL usando DSoundPro")
        @app_commands.describe(busqueda="Nombre de la canción, artista o enlace de YouTube")
        async def cmd_play(interaction: discord.Interaction, busqueda: str) -> None:
            if not interaction.guild:
                await interaction.response.send_message("Este comando solo funciona en un servidor.", ephemeral=True)
                return
            user_voice = getattr(interaction.user, "voice", None)
            if not user_voice or not user_voice.channel:
                await interaction.response.send_message(
                    "Únete primero a un canal de voz para que DSoundPro pueda entrar.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(thinking=True)
            try:
                await self.join_channel(interaction.guild.id, user_voice.channel.id)
                is_url = bool(re.match(r"^https?://", busqueda.strip(), flags=re.IGNORECASE))
                res = await self.engine.search(busqueda.strip(), mode="youtube" if is_url else "all", limit=5)
                tracks = res.get("tracks") or []
                if not tracks:
                    await interaction.followup.send(f"No encontré resultados para **{busqueda}**.")
                    return
                track = tracks[0]
                player = self.get_player(interaction.guild.id)
                was_playing = bool(player.current_track)
                await self.enqueue_track(
                    interaction.guild.id,
                    track,
                    play_now=False,
                    fallback_text_channel=interaction.channel,
                )
                if was_playing:
                    await interaction.followup.send(
                        f"➕ Añadida a la cola: **{track.get('title')}** — *{track.get('artist')}*"
                    )
                else:
                    await interaction.followup.send(
                        f"🎵 Reproduciendo en **{user_voice.channel.name}**: **{track.get('title')}** — *{track.get('artist')}*\n"
                        f"*(Controles interactivos enviados al chat del canal de voz)*",
                        ephemeral=True,
                    )
            except Exception as exc:
                await interaction.followup.send(f"No se pudo reproducir: {exc}")

        @tree.command(name="pause", description="Pausa la reproducción actual")
        async def cmd_pause(interaction: discord.Interaction) -> None:
            if not interaction.guild:
                return
            await self.control(interaction.guild.id, "pause")
            await interaction.response.send_message("⏸️ Reproducción pausada.", ephemeral=True)

        @tree.command(name="resume", description="Reanuda la reproducción pausada")
        async def cmd_resume(interaction: discord.Interaction) -> None:
            if not interaction.guild:
                return
            await self.control(interaction.guild.id, "resume")
            await interaction.response.send_message("▶️ Reproducción reanudada.", ephemeral=True)

        @tree.command(name="skip", description="Salta a la siguiente canción")
        async def cmd_skip(interaction: discord.Interaction) -> None:
            if not interaction.guild:
                return
            await interaction.response.defer(ephemeral=True)
            await self.control(interaction.guild.id, "skip")
            await interaction.followup.send("⏭️ Saltando a la siguiente canción.", ephemeral=True)

        @tree.command(name="queue", description="Muestra la cola de canciones actual")
        async def cmd_queue(interaction: discord.Interaction) -> None:
            if not interaction.guild:
                return
            player = self.get_player(interaction.guild.id)
            await interaction.response.send_message(embed=_build_queue_embed(player))

        @tree.command(name="radio", description="Activa o desactiva la radio automática de DSoundPro")
        async def cmd_radio(interaction: discord.Interaction) -> None:
            if not interaction.guild:
                return
            player = self.get_player(interaction.guild.id)
            next_val = not player.autoplay_radio
            await self.control(interaction.guild.id, "radio", next_val)
            await interaction.response.send_message(
                f"📻 Radio automática **{'activada' if next_val else 'desactivada'}**."
            )

        @tree.command(name="volume", description="Ajusta el volumen del bot (5% - 150%)")
        @app_commands.describe(porcentaje="Volumen de 5 a 150")
        async def cmd_volume(interaction: discord.Interaction, porcentaje: app_commands.Range[int, 5, 150]) -> None:
            if not interaction.guild:
                return
            await self.control(interaction.guild.id, "volume", porcentaje / 100.0)
            await interaction.response.send_message(f"🔊 Volumen ajustado a **{porcentaje}%**.", ephemeral=True)

        @tree.command(name="nowplaying", description="Muestra el reproductor interactivo con botones en el canal de voz")
        async def cmd_nowplaying(interaction: discord.Interaction) -> None:
            if not interaction.guild:
                return
            await interaction.response.defer(ephemeral=True)
            await self._post_or_refresh_controls(interaction.guild.id, force_new=True, fallback_channel=interaction.channel)
            await interaction.followup.send("🎛️ Panel de controles actualizado.", ephemeral=True)

        @tree.command(name="stop", description="Detiene la música y vacía la cola")
        async def cmd_stop(interaction: discord.Interaction) -> None:
            if not interaction.guild:
                return
            await self.control(interaction.guild.id, "stop")
            await interaction.response.send_message("⏹️ Música detenida y cola vaciada.")

        @tree.command(name="leave", description="Desconecta el bot del canal de voz")
        async def cmd_leave(interaction: discord.Interaction) -> None:
            if not interaction.guild:
                return
            await self.leave_guild(interaction.guild.id)
            await interaction.response.send_message("👋 Desconectado del canal de voz.")

    # ------------------------------------------------------------------
    # Voice Playback, Controls & Radio Refill
    # ------------------------------------------------------------------

    def _get_guild_and_vc(self, guild_id: int) -> tuple[Any, Any]:
        if not self._client or not self._client.is_ready():
            raise RuntimeError("El bot de Discord no está en línea.")
        guild = self._client.get_guild(int(guild_id))
        if not guild:
            raise ValueError("Servidor de Discord no encontrado.")
        return guild, guild.voice_client

    async def join_channel(self, guild_id: int, channel_id: int) -> dict[str, Any]:
        guild, vc = self._get_guild_and_vc(guild_id)
        channel = guild.get_channel(int(channel_id))
        if not channel or not hasattr(channel, "connect"):
            raise ValueError("Canal de voz inválido.")
        if vc and vc.is_connected():
            if vc.channel.id != channel.id:
                await vc.move_to(channel)
        else:
            await channel.connect(self_deaf=True)
        return self.get_status()

    async def leave_guild(self, guild_id: int) -> dict[str, Any]:
        player = self.get_player(guild_id)
        if player.idle_task and not player.idle_task.done():
            player.idle_task.cancel()
        player.queue.clear()
        player.current_track = None
        player.is_paused = False
        if self._client and self._client.is_ready():
            guild = self._client.get_guild(int(guild_id))
            vc = guild.voice_client if guild else None
            if vc:
                try:
                    vc.stop()
                    await vc.disconnect(force=True)
                except Exception:
                    pass
        await self._post_or_refresh_controls(guild_id, force_new=False)
        return self.get_status()

    async def enqueue_track(
        self,
        guild_id: int,
        track: dict[str, Any],
        *,
        play_now: bool = False,
        fallback_text_channel: Any = None,
    ) -> dict[str, Any]:
        gid = int(guild_id)
        player = self.get_player(gid)
        if fallback_text_channel is not None:
            player.control_channel = fallback_text_channel

        clean = dict(track)
        if play_now:
            player.queue.appendleft(clean)
            if self._client and self._client.is_ready():
                guild = self._client.get_guild(gid)
                vc = guild.voice_client if guild else None
                if vc and (vc.is_playing() or vc.is_paused()):
                    vc.stop()
                    return self.get_status()
        else:
            player.queue.append(clean)

        if self._client and self._client.is_ready():
            guild = self._client.get_guild(gid)
            vc = guild.voice_client if guild else None
            if vc and vc.is_connected() and not vc.is_playing() and not vc.is_paused():
                await self._play_next_in_guild(gid)
            else:
                await self._post_or_refresh_controls(gid, force_new=False, fallback_channel=fallback_text_channel)
        return self.get_status()

    async def control(self, guild_id: int, action: str, value: Any = None) -> dict[str, Any]:
        gid = int(guild_id)
        player = self.get_player(gid)
        guild = self._client.get_guild(gid) if (self._client and self._client.is_ready()) else None
        vc = guild.voice_client if guild else None

        act = (action or "").strip().lower()
        if act == "pause":
            if vc and vc.is_playing():
                vc.pause()
            player.is_paused = True
        elif act == "resume":
            if vc and vc.is_paused():
                vc.resume()
            player.is_paused = False
        elif act == "toggle_pause":
            if vc and vc.is_paused():
                vc.resume()
                player.is_paused = False
            elif vc and vc.is_playing():
                vc.pause()
                player.is_paused = True
        elif act == "skip":
            player.is_paused = False
            if vc and (vc.is_playing() or vc.is_paused()):
                vc.stop()  # Triggers _on_track_finished -> _play_next_in_guild
            else:
                await self._play_next_in_guild(gid)
        elif act == "stop":
            player.queue.clear()
            player.current_track = None
            player.is_paused = False
            if vc and (vc.is_playing() or vc.is_paused()):
                vc.stop()
        elif act == "volume":
            vol = max(0.05, min(1.5, float(value if value is not None else player.volume)))
            player.volume = vol
            if vc and getattr(vc, "source", None) and hasattr(vc.source, "volume"):
                vc.source.volume = vol
        elif act == "radio":
            player.autoplay_radio = bool(value) if value is not None else (not player.autoplay_radio)
        elif act == "leave":
            return await self.leave_guild(gid)

        await self._post_or_refresh_controls(gid, force_new=False)
        return self.get_status()

    def _schedule_idle_disconnect(self, guild_id: int, delay: int | None = None) -> None:
        player = self.get_player(guild_id)
        if player.idle_task and not player.idle_task.done():
            player.idle_task.cancel()
        wait_sec = int(delay if delay is not None else self.IDLE_TIMEOUT_SEC)

        async def _idle_wait() -> None:
            await asyncio.sleep(wait_sec)
            if not self._client or not self._client.is_ready():
                return
            guild = self._client.get_guild(guild_id)
            vc = guild.voice_client if guild else None
            if not vc or not vc.is_connected():
                return
            humans = [m for m in vc.channel.members if not m.bot] if vc.channel else []
            if not humans or (not vc.is_playing() and not vc.is_paused() and not player.queue):
                await self.leave_guild(guild_id)

        player.idle_task = asyncio.create_task(_idle_wait())

    async def _refill_radio_for_guild(self, player: GuildPlayerState) -> bool:
        seed = player.last_track or player.current_track
        if not seed or not player.autoplay_radio or self.radio is None:
            return False
        try:
            res = await self.radio.generate_up_next(
                seed,
                exclude_ids=list(player.history_ids),
                mode="mix",
                limit=6,
            )
            tracks = res.get("tracks") or []
            added = 0
            for tr in tracks:
                tid = str(tr.get("id") or "")
                if tid and tid not in player.history_ids:
                    player.queue.append(tr)
                    added += 1
            return added > 0
        except Exception as exc:
            logger.warning("Radio refill failed for Discord guild %s: %s", player.guild_id, exc)
            return False

    async def _post_or_refresh_controls(
        self,
        guild_id: int,
        *,
        force_new: bool = False,
        fallback_channel: Any = None,
    ) -> None:
        if not DISCORD_AVAILABLE or not self._client or not self._client.is_ready():
            return
        guild = self._client.get_guild(int(guild_id))
        if not guild:
            return
        vc = guild.voice_client
        player = self.get_player(guild_id)
        embed = _build_now_playing_embed(player, guild.name)
        view = DiscordPlayerControlsView(self, guild.id)

        # Prefer the voice channel's built-in text chat so controls live right inside the call!
        target_channel = (vc.channel if vc and vc.is_connected() and vc.channel else None) or fallback_channel or player.control_channel
        if target_channel is None:
            return

        if not force_new and player.control_message is not None:
            try:
                await player.control_message.edit(embed=embed, view=view)
                return
            except Exception:
                player.control_message = None

        # Delete previous control message to keep voice chat tidy when posting a fresh Now Playing card
        if force_new and player.control_message is not None:
            try:
                await player.control_message.delete()
            except Exception:
                pass
            player.control_message = None

        # Try voice channel text chat first, fall back to command text channel if permissions forbid it
        for ch in (target_channel, fallback_channel, player.control_channel):
            if ch is None or not hasattr(ch, "send"):
                continue
            try:
                msg = await ch.send(embed=embed, view=view)
                player.control_message = msg
                player.control_channel = ch
                return
            except Exception:
                continue

    async def _play_next_in_guild(self, guild_id: int) -> None:
        if not DISCORD_AVAILABLE or not self._client or not self._client.is_ready():
            return
        player = self.get_player(guild_id)
        async with player.lock:
            guild = self._client.get_guild(int(guild_id))
            vc = guild.voice_client if guild else None
            if not vc or not vc.is_connected():
                player.current_track = None
                return
            if vc.is_playing() or vc.is_paused():
                return

            if not player.queue and player.autoplay_radio:
                await self._refill_radio_for_guild(player)

            if not player.queue:
                player.current_track = None
                player.is_paused = False
                await self._post_or_refresh_controls(guild_id, force_new=False)
                self._schedule_idle_disconnect(guild_id)
                return

            if player.idle_task and not player.idle_task.done():
                player.idle_task.cancel()

            track = player.queue.popleft()
            player.current_track = track
            player.last_track = track
            player.is_paused = False
            tid = str(track.get("id") or "")
            if tid:
                player.history_ids.append(tid)

            # Resolve local file or remote stream URL via DSoundPro's MusicEngine
            source_path = ""
            before_opts = ""
            is_local_src = False
            local_path = str(track.get("local_path") or "")
            if local_path and Path(local_path).is_file():
                source_path = local_path
                is_local_src = True
            else:
                try:
                    resolved = await self.engine.resolve_stream(track)
                    source_path = str((resolved or {}).get("url") or "")
                    before_opts = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
                except Exception as exc:
                    logger.warning("Discord resolve_stream failed for %s: %s", track.get("title"), exc)
                    player.current_track = None
                    asyncio.create_task(self._play_next_in_guild(guild_id))
                    return

            if not source_path:
                player.current_track = None
                asyncio.create_task(self._play_next_in_guild(guild_id))
                return

            # Wait briefly for Discord DAVE E2EE handshake to complete before sending audio frames
            conn = getattr(vc, "_connection", None)
            if conn is not None and getattr(conn, "dave_protocol_version", 0) > 0:
                for _ in range(25):
                    if getattr(conn, "can_encrypt", False):
                        break
                    await asyncio.sleep(0.1)

            ffmpeg_exe = get_ffmpeg_path()
            pcm = discord.FFmpegPCMAudio(
                source_path,
                executable=ffmpeg_exe,
                before_options=before_opts,
                options="-vn",
            )
            audio_source = discord.PCMVolumeTransformer(pcm, volume=player.volume)

            logger.info(
                "Discord play '%s' | mode=%s | dave_v=%s | can_encrypt=%s | opus=%s | vol=%.2f | src=%s",
                track.get("title"),
                getattr(conn, "mode", "?"),
                getattr(conn, "dave_protocol_version", "?"),
                getattr(conn, "can_encrypt", "?"),
                discord.opus.is_loaded(),
                player.volume,
                "local" if is_local_src else "stream",
            )

            loop = self._loop or asyncio.get_running_loop()

            def _after_play(err: Exception | None) -> None:
                if err:
                    logger.warning("Discord FFmpeg playback error: %s", err)
                try:
                    asyncio.run_coroutine_threadsafe(self._play_next_in_guild(guild_id), loop)
                except Exception:
                    pass

            vc.play(audio_source, after=_after_play)
            await self._post_or_refresh_controls(guild_id, force_new=True)

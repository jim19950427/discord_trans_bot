import os
import io
import time
import json
import re
import threading
import asyncio
from dataclasses import dataclass
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
from translator import (
    TranslationOutcome,
    translate_text,
    translate_text_with_status,
    translate_many_with_status,
    get_translation_status,
    normalize_lang,
    has_translatable_content,
    log_event,
    set_error_hook,
)
from config import (
    CONFIG_FILE, atomic_write_json, cleanup_stale_tmp,
    load_channel_config, save_channel_config,
)
from glossary import (
    load_glossary, save_glossary, get_guild_glossary,
    load_substitutions, save_substitutions, get_guild_substitutions,
    load_user_langs, save_user_langs,
    save_clusters, load_clusters, serialize_clusters, write_clusters,
    save_thread_clusters, load_thread_clusters,
    serialize_thread_clusters, write_thread_clusters,
    save_channel_pins, load_channel_pins,
    serialize_channel_pins, write_channel_pins,
    save_pending_retries, load_pending_retries,
)

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

# Remove temp files from atomic writes interrupted by a crash / hot-reload.
# Must run at import, before the persist loop or log threads can write.
import glossary as _glossary_module
import translator as _translator_module
cleanup_stale_tmp([
    CONFIG_FILE, _translator_module.LOG_FILE,
    os.environ.get("STATUS_FILE", "/data/status.json"),
    _glossary_module.GLOSSARY_FILE, _glossary_module.SUBSTITUTIONS_FILE,
    _glossary_module.USER_LANGS_FILE, _glossary_module.CLUSTERS_FILE,
    _glossary_module.THREAD_CLUSTERS_FILE, _glossary_module.CHANNEL_PINS_FILE,
    _glossary_module.PENDING_RETRIES_FILE,
])

# ── Hot-reload file watcher ────────────────────────────────────────────────
# Polls the mtime of all source files every 10 s; calls os._exit(0) on any
# change so Docker's restart policy brings the container back on new code.
# Must use os._exit (not sys.exit) — sys.exit only unwinds the calling thread
# and leaves the main process alive, silently preventing the reload.
def _watch_source_files():
    _root = os.path.dirname(os.path.abspath(__file__))
    _watched = [
        os.path.join(_root, f)
        for f in ("bot.py", "translator.py", "translation_providers.py", "config.py", "glossary.py")
    ]
    _mtimes = {f: os.path.getmtime(f) for f in _watched if os.path.exists(f)}
    while True:
        time.sleep(10)
        for f in _watched:
            try:
                if os.path.getmtime(f) != _mtimes.get(f):
                    log_event(f"[hot-reload] {os.path.basename(f)} changed — restarting")
                    os._exit(0)
            except OSError:
                pass

threading.Thread(target=_watch_source_files, daemon=True).start()
# ──────────────────────────────────────────────────────────────────────────

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

# guild_id -> {channel_id: {"lang": str, "webhook_url": str}}
channel_configs: dict[int, dict[int, dict]] = {}

# {str(guild_id): {source_term: {target_lang: translation}}}
_glossary_data: dict = {}

# {str(guild_id): {source_term: replacement}}
_substitutions_data: dict = {}

# {str(user_id): [lang_code, ...]}
_user_langs_data: dict = {}

WEBHOOK_NAME = "TranslationBot"
NO_TRANSLATE_PREFIX = "//"
RAW_FORWARD_PREFIX = "\\"
FEEDBACK_EMOJI = "🔄"
AUTO_SOURCE_LANGUAGE = "auto"


@dataclass(frozen=True)
class _ForwardResult:
    message_id: int
    text: str
    translation_succeeded: bool
    # Ids of continuation messages when the content had to be split to fit
    # Discord's 2000-character limit (message_id is always the first part).
    extra_ids: tuple[int, ...] = ()

    def __iter__(self):
        yield self.message_id
        yield self.text

DISCORD_MESSAGE_LIMIT = 2000
_FENCE = "```"


def _discord_len(text: str) -> int:
    """Length as Discord appears to count it: characters outside the BMP (most
    emoji) take two units, so budget for them to stay safely under the limit."""
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def _split_message(content: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Split content into parts that each fit in one Discord message.

    Prefers breaking at a newline, then a space, then anywhere. A part that
    ends inside a ``` code block is closed and the next part reopens it, so the
    rest of the message is not rendered as code."""
    if _discord_len(content) <= limit:
        return [content]
    chunks: list[str] = []
    reopen = ""
    rest = content
    while True:
        text = reopen + rest
        if _discord_len(text) <= limit:
            chunks.append(text)
            break
        budget = limit - len(_FENCE) - 1  # room to close an open code fence
        cut = text.rfind("\n", 0, budget)
        skip = 1
        if cut <= len(reopen):
            cut = text.rfind(" ", 0, budget)
        if cut <= len(reopen):
            cut, skip = budget, 0
        while cut > len(reopen) + 1 and _discord_len(text[:cut]) > budget:
            cut -= 1
            skip = 0  # no longer on a separator: don't drop a real character
        head, rest = text[:cut], text[cut + skip:]
        if head.count(_FENCE) % 2:
            head += "\n" + _FENCE
            reopen = _FENCE + "\n"
        else:
            reopen = ""
        chunks.append(head)
    return chunks


def _thread_of(cluster: dict, ch_id: int) -> int | None:
    """Thread a channel's copy lives in, if the cluster was posted in threads."""
    return cluster.get("thread_channels", {}).get(ch_id)


def _thread_kwargs(thread_id: int | None) -> dict:
    # Webhook edits/deletes of a message inside a thread must name the thread,
    # otherwise Discord looks for it in the parent channel and returns 404.
    return {"thread": discord.Object(id=thread_id)} if thread_id else {}


def _cluster_messages(cluster: dict) -> list[tuple[int, int]]:
    """Every (channel_id, message_id) of a cluster, including the continuation
    messages of split long posts."""
    pairs = list(cluster["channels"].items())
    for ch_id, ids in cluster.get("extra_parts", {}).items():
        pairs.extend((ch_id, mid) for mid in ids)
    return pairs


def _unpack_forward(result) -> tuple[int, str, tuple[int, ...]]:
    message_id, text = result
    return message_id, text, tuple(getattr(result, "extra_ids", ()))


def _record_forward(cluster: dict, ch_id: int, result) -> str:
    """Store a send result in the cluster; returns the delivered text."""
    message_id, text, extras = _unpack_forward(result)
    cluster["channels"][ch_id] = message_id
    extra_parts = cluster.setdefault("extra_parts", {})
    if extras:
        extra_parts[ch_id] = list(extras)
    else:
        extra_parts.pop(ch_id, None)
    if not extra_parts:
        del cluster["extra_parts"]
    return text or ""


# msg_id -> cluster dict shared by all messages in a translation group
# cluster keys:
#   channels       {channel_id: msg_id}
#   contents       {channel_id: translated_text}
#   extra_parts    {channel_id: [msg_id, ...]}  continuation messages of a post split to fit 2000 chars
#                  (channels[ch] is always the first part; use _cluster_messages() for every id)
#   author         display name of the original sender
#   avatar_url     avatar URL (needed for delete+resend on attachment edit)
#   source_ch      channel_id of the original message
#   source_lang    translation source mode (always "auto" for new clusters)
#   prefixes       {channel_id: blockquote_prefix_string}  (reply messages only)
#   att_names      {channel_id: [filename, ...]}  for detecting attachment changes
#   embed_count    number of embeds seen so far (for link-preview forwarding)
_msg_clusters: dict[int, dict] = {}
_MAX_CLUSTER_ENTRIES = int(os.getenv("MAX_CLUSTER_ENTRIES", "2000"))

# Cached pinned message ID sets per channel for change detection
_channel_pins: dict[int, set[int]] = {}

# thread_id -> {parent_ch_id: thread_id, ...} mapping across all language channels
_thread_clusters: dict[int, dict[int, int]] = {}

# Set once on_ready has finished its first full initialisation.
_startup_done = False

# asyncio only keeps a weak reference to running tasks, so a fire-and-forget
# create_task() can be garbage-collected mid-sleep. Hold strong references.
_background_tasks: set[asyncio.Task] = set()


def _on_background_done(task: asyncio.Task) -> None:
    _background_tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log_event(f"[background] task failed: {task.exception()!r}", type="error")


# One shared HTTP session for every webhook call and attachment download.
# A session per call meant a fresh TCP+TLS handshake for each of the (up to 8)
# channels of a fan-out. Bound to the loop that created it; re-created if that
# loop is gone (tests run each case in its own loop).
_http_session: aiohttp.ClientSession | None = None
_http_session_loop: asyncio.AbstractEventLoop | None = None


def _get_http_session() -> aiohttp.ClientSession:
    global _http_session, _http_session_loop
    loop = asyncio.get_running_loop()
    if (
        _http_session is None
        or getattr(_http_session, "closed", False)
        or _http_session_loop is not loop
    ):
        _http_session = aiohttp.ClientSession()
        _http_session_loop = loop
    return _http_session


# ---------------------------------------------------------------------------
# Alerts: type="error" log events -> an optional Discord channel
# ---------------------------------------------------------------------------
# Off unless ALERT_CHANNEL_ID is set in .env. The heartbeat/healthcheck only
# shows state in Container Manager; this tells the operator without them
# having to look.
def _env_channel_id(name: str) -> int:
    """A typo in .env must not crash-loop the container; treat it as unset."""
    try:
        return int(os.getenv(name, "0") or 0)
    except ValueError:
        print(f"[config] {name} is not a number — alerts disabled")
        return 0


ALERT_CHANNEL_ID = _env_channel_id("ALERT_CHANNEL_ID")
ALERT_MIN_INTERVAL_SECONDS = float(os.getenv("ALERT_MIN_INTERVAL_SECONDS", "600"))
ALERT_MAX_PER_HOUR = int(os.getenv("ALERT_MAX_PER_HOUR", "6"))
RESTART_REASON_FILE = os.getenv("RESTART_REASON_FILE", "/data/last_restart_reason")
_WEBHOOK_URL_RE = re.compile(r"https?://\S*/api/webhooks/\S+", re.IGNORECASE)


class _AlertLimiter:
    """Same alert key at most once per `min_interval`, and at most `max_per_hour`
    alerts overall, so one failing loop can't flood the channel. Suppressed
    alerts are counted and reported with the next one that gets through."""

    def __init__(self, min_interval: float, max_per_hour: int):
        self.min_interval = min_interval
        self.max_per_hour = max_per_hour
        self._last: dict[str, float] = {}
        self._sent: list[float] = []
        self._suppressed = 0
        self._lock = threading.Lock()

    def allow(self, key: str, now: float) -> tuple[bool, int]:
        with self._lock:
            return self._allow(key, now)

    def _allow(self, key: str, now: float) -> tuple[bool, int]:
        self._sent = [t for t in self._sent if now - t < 3600]
        last = self._last.get(key)
        if (last is not None and now - last < self.min_interval) or len(self._sent) >= self.max_per_hour:
            self._suppressed += 1
            return False, 0
        self._last[key] = now
        self._sent.append(now)
        suppressed, self._suppressed = self._suppressed, 0
        return True, suppressed


_alert_limiter = _AlertLimiter(ALERT_MIN_INTERVAL_SECONDS, ALERT_MAX_PER_HOUR)
_alert_loop: asyncio.AbstractEventLoop | None = None


def _alert_text(message: str, suppressed: int = 0) -> str:
    text = _WEBHOOK_URL_RE.sub("<webhook>", message)
    if len(text) > 300:
        text = text[:297] + "..."
    note = f"\n（另有 {suppressed} 則同類告警被略過）" if suppressed else ""
    return f"⚠️ 翻譯機器人錯誤：{text}{note}"


async def _send_alert(text: str) -> None:
    if not ALERT_CHANNEL_ID:
        return
    try:
        channel = bot.get_channel(ALERT_CHANNEL_ID) or await bot.fetch_channel(ALERT_CHANNEL_ID)
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        # type="info" on purpose: an error here would re-enter the alert hook.
        log_event(f"Alert delivery failed: {type(e).__name__}")


def _error_alert_hook(message: str, fields: dict) -> None:
    """Called from log_event (any thread) for every type="error" event."""
    loop = _alert_loop
    if not ALERT_CHANNEL_ID or loop is None or loop.is_closed():
        return
    if fields.get("type") == "translate_provider":
        provider = fields.get("provider", "?")
        key = f"provider-circuit-open:{provider}"
        message = f"翻譯服務 {provider} 的斷路器已開啟（暫停呼叫，改用備援或回傳原文）"
    else:
        key = message.split(":", 1)[0][:60]
    allowed, suppressed = _alert_limiter.allow(key, time.monotonic())
    if not allowed:
        return
    text = _alert_text(message, suppressed)
    loop.call_soon_threadsafe(lambda: _spawn(_send_alert(text)))


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_on_background_done)
    return task


# Delayed translation retries not yet run, keyed "channel_id:message_id".
# Persisted on every change so a restart/deploy inside the 60s window keeps them.
RETRY_DELAY_SECONDS = 60
_RETRY_MAX_AGE_SECONDS = 3600
_pending_retries: dict[str, dict] = {}


def _store_cluster(cluster: dict) -> None:
    for _, msg_id in _cluster_messages(cluster):
        _msg_clusters[msg_id] = cluster
    if len(_msg_clusters) > _MAX_CLUSTER_ENTRIES:
        _evict_clusters(_MAX_CLUSTER_ENTRIES * 9 // 10, keep=cluster)


def _evict_clusters(target: int, keep: dict | None = None) -> None:
    """Drop whole clusters, oldest first, until at most `target` ids remain.

    Evicting a cluster removes every id that points at it, so a message is
    either fully editable or fully forgotten — never half-tracked. Stopping at
    90% of the cap (rather than the cap itself) avoids re-running this on
    every new message once the store is full."""
    for key in list(_msg_clusters):
        if len(_msg_clusters) <= target:
            break
        cluster = _msg_clusters.get(key)
        if cluster is None or cluster is keep:
            continue
        for k in [key, *(mid for _, mid in _cluster_messages(cluster))]:
            if _msg_clusters.get(k) is cluster:
                del _msg_clusters[k]


def _group_channels(guild_channels: dict, channel_id: int) -> dict:
    """Return only the channels in the same group as channel_id."""
    my_group = guild_channels[channel_id].get("group", "default")
    return {cid: info for cid, info in guild_channels.items()
            if info.get("group", "default") == my_group}


def _ref_msg_link(ref_cluster: dict, channel_id: int, guild_id: int) -> str | None:
    """Return a Discord jump URL for the given channel's copy of a ref_cluster message."""
    msg_id = ref_cluster["channels"].get(channel_id)
    if not msg_id:
        return None
    thread_id = ref_cluster.get("thread_channels", {}).get(channel_id)
    link_ch = thread_id or channel_id
    return f"https://discord.com/channels/{guild_id}/{link_ch}/{msg_id}"


def _quoted_text(ref_cluster: dict, channel_id: int) -> str:
    """Return the best available quoted text for a reply, falling back to attachment links."""
    text = ref_cluster["contents"].get(channel_id, "")
    if text:
        return text
    names = ref_cluster.get("att_names", {}).get(channel_id, [])
    if not names:
        return ""
    source_ch = ref_cluster["source_ch"]
    urls = (ref_cluster.get("att_urls", {}).get(channel_id)
            or ref_cluster.get("att_urls", {}).get(source_ch, []))
    parts = []
    for i, name in enumerate(names):
        url = urls[i] if i < len(urls) else None
        parts.append(f"[{name}]({url})" if url else name)
    return "📎 " + ", ".join(parts)


def _guild_channels_for(channel_id: int) -> dict:
    """Return group-filtered channels for channel_id (supports thread channel IDs)."""
    for guild in bot.guilds:
        gc = channel_configs.get(guild.id, {})
        if channel_id in gc:
            return _group_channels(gc, channel_id)
    # channel_id might be a thread — try its parent
    ch = bot.get_channel(channel_id)
    if isinstance(ch, discord.Thread) and ch.parent_id is not None:
        for guild in bot.guilds:
            gc = channel_configs.get(guild.id, {})
            if ch.parent_id in gc:
                return _group_channels(gc, ch.parent_id)
    return {}


# ---------------------------------------------------------------------------
# Cluster persistence
# ---------------------------------------------------------------------------

async def _persist_one(name: str, snapshot, write) -> None:
    try:
        await asyncio.to_thread(write, snapshot())
    except Exception as e:
        log_event(f"Failed to persist {name}: {type(e).__name__}: {e}", type="error")


@tasks.loop(seconds=60)
async def _persist_clusters():
    # Snapshot on the event loop (no handler can mutate the shared cluster
    # dicts mid-serialization); only the disk write runs in a thread. Each file
    # is isolated: an unhandled exception here would stop this loop for good
    # and silently lose every cluster until the next restart.
    await _persist_one("msg clusters", lambda: serialize_clusters(_msg_clusters), write_clusters)
    await _persist_one(
        "thread clusters", lambda: serialize_thread_clusters(_thread_clusters), write_thread_clusters
    )
    await _persist_one(
        "channel pins", lambda: serialize_channel_pins(_channel_pins), write_channel_pins
    )


@bot.event
async def on_close():
    save_clusters(_msg_clusters)
    save_thread_clusters(_thread_clusters)
    save_channel_pins(_channel_pins)
    if _http_session is not None and not _http_session.closed:
        await _http_session.close()


# ---------------------------------------------------------------------------
# Liveness: heartbeat file + watchdog
# ---------------------------------------------------------------------------
# `restart: unless-stopped` only helps when the process exits. A hung event
# loop or a gateway connection that never comes back leaves a "running" but
# dead container, so the bot restarts itself. The heartbeat file's mtime also
# feeds the compose healthcheck (visible in Container Manager).

HEARTBEAT_FILE = os.environ.get("HEARTBEAT_FILE", "/data/heartbeat")
WATCHDOG_LOOP_STALL_SECONDS = 300
WATCHDOG_NOT_READY_SECONDS = 900
_last_loop_beat = time.monotonic()


def _touch_heartbeat(path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a"):
        os.utime(path, None)


@tasks.loop(seconds=30)
async def _heartbeat():
    global _last_loop_beat
    _last_loop_beat = time.monotonic()
    if bot.is_ready():
        try:
            await asyncio.to_thread(_touch_heartbeat, HEARTBEAT_FILE)
        except OSError as e:
            print(f"[heartbeat write failed] {e}")


def _watchdog_verdict(
    now: float, last_beat: float, not_ready_since: float | None,
    *, loop_stall: float = WATCHDOG_LOOP_STALL_SECONDS,
    not_ready_limit: float = WATCHDOG_NOT_READY_SECONDS,
) -> str | None:
    """Reason to restart the process, or None if it looks healthy."""
    if now - last_beat > loop_stall:
        return f"event loop silent for over {int(loop_stall)}s"
    if not_ready_since is not None and now - not_ready_since > not_ready_limit:
        return f"gateway not ready for over {int(not_ready_limit)}s"
    return None


def _watchdog():
    not_ready_since: float | None = None
    while True:
        time.sleep(30)
        now = time.monotonic()
        if bot.is_ready():
            not_ready_since = None
        elif not_ready_since is None:
            not_ready_since = now
        reason = _watchdog_verdict(now, _last_loop_beat, not_ready_since)
        if reason:
            log_event(f"[watchdog] {reason} — restarting")
            try:
                with open(RESTART_REASON_FILE, "w", encoding="utf-8") as f:
                    f.write(reason)
            except OSError:
                pass
            os._exit(1)


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    global channel_configs, _glossary_data, _substitutions_data, _user_langs_data
    global _startup_done, _alert_loop
    if _startup_done:
        # on_ready fires again after a gateway reconnect. Re-running the
        # restore below would overwrite live in-memory clusters (and break
        # their shared identity) with the last on-disk snapshot.
        log_event("Gateway reconnected (on_ready fired again) — state kept")
        return
    _alert_loop = asyncio.get_running_loop()
    set_error_hook(_error_alert_hook)
    channel_configs = load_channel_config()
    _glossary_data = load_glossary()
    _substitutions_data = load_substitutions()
    _user_langs_data = load_user_langs()

    # Pre-populate pin cache so the first pin event doesn't treat all existing
    # pins as newly added (which would cause spurious sync attempts).
    for gc in channel_configs.values():
        for ch_id in gc:
            ch = bot.get_channel(ch_id)
            if isinstance(ch, discord.TextChannel):
                try:
                    _channel_pins[ch_id] = {m.id async for m in ch.pins()}
                except discord.HTTPException:
                    _channel_pins[ch_id] = set()

    _msg_clusters.update(load_clusters())
    if len(_msg_clusters) > _MAX_CLUSTER_ENTRIES:
        _evict_clusters(_MAX_CLUSTER_ENTRIES * 9 // 10)
    _thread_clusters.update(load_thread_clusters())
    saved_pins = load_channel_pins()
    for ch_id, pin_set in saved_pins.items():
        _channel_pins.setdefault(ch_id, set()).update(pin_set)

    if not _persist_clusters.is_running():
        _persist_clusters.start()
    await _restore_pending_retries()
    if not _heartbeat.is_running():
        _heartbeat.start()
    threading.Thread(target=_watchdog, daemon=True).start()

    log_event(f"Logged in as {bot.user} (ID: {bot.user.id})")
    log_event(f"Loaded channel configs for {len(channel_configs)} guild(s)")
    log_event(f"Restored {len(_msg_clusters)} msg clusters, {len(_thread_clusters)} thread clusters")
    try:
        synced = await bot.tree.sync()
        log_event(f"Synced {len(synced)} slash command(s)")
    except Exception as e:
        log_event(f"Failed to sync slash commands: {e}")

    # Write a startup marker so deploy verification can confirm restart via SSH.
    _status_file = os.environ.get("STATUS_FILE", "/data/status.json")
    try:
        atomic_write_json(_status_file, {"last_start": time.strftime("%Y-%m-%d %H:%M:%S")})
    except Exception as _e:
        print(f"[status write failed] {_e}")
    _startup_done = True
    await _announce_watchdog_restart()


async def _announce_watchdog_restart() -> None:
    """The watchdog leaves its reason in RESTART_REASON_FILE just before
    exiting; report it once, then clear it. Ordinary restarts (deploys) leave
    no file and stay silent."""
    try:
        with open(RESTART_REASON_FILE, "r", encoding="utf-8") as f:
            reason = f.read().strip()
        os.remove(RESTART_REASON_FILE)
    except OSError:
        return
    if reason:
        await _send_alert(f"🔄 翻譯機器人已由看門狗自動重啟：{reason}")


# ---------------------------------------------------------------------------
# Message events
# ---------------------------------------------------------------------------

# message id -> Event set once on_message has finished forwarding it (cluster
# stored). An edit or delete that lands while the forward is still translating
# or sending would otherwise find no cluster and be dropped for good.
_inflight_forwards: dict[int, asyncio.Event] = {}
_INFLIGHT_WAIT_SECONDS = 60.0


async def _wait_for_forward(message_id: int) -> None:
    done = _inflight_forwards.get(message_id)
    if done is None:
        return
    try:
        await asyncio.wait_for(done.wait(), _INFLIGHT_WAIT_SECONDS)
    except asyncio.TimeoutError:
        log_event(f"[forward] gave up waiting for message {message_id} to finish forwarding")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    done = asyncio.Event()
    _inflight_forwards[message.id] = done
    try:
        await _forward_message(message)
    finally:
        _inflight_forwards.pop(message.id, None)
        done.set()


async def _forward_message(message: discord.Message) -> None:
    await bot.process_commands(message)

    all_gc = channel_configs.get(message.guild.id, {})

    # Resolve thread vs normal channel
    thread_map: dict[int, int] | None = None
    if isinstance(message.channel, discord.Thread):
        thread_map = _thread_clusters.get(message.channel.id)
        if thread_map is None:
            return  # untracked thread
        parent_ch_id = message.channel.parent_id
        if parent_ch_id not in all_gc:
            return
        guild_channels = _group_channels(all_gc, parent_ch_id)
        source_ch_id = parent_ch_id
    else:
        if message.channel.id not in all_gc:
            return
        guild_channels = _group_channels(all_gc, message.channel.id)
        source_ch_id = message.channel.id

    content = message.content.strip()

    # // prefix: skip translation, message stays only in source channel
    if content.startswith(NO_TRANSLATE_PREFIX):
        return

    attachments = list(message.attachments)
    stickers = [s for s in message.stickers if s.format != discord.StickerFormatType.lottie]

    # \ prefix: forward original text as-is to all channels, no translation
    raw_forward = content.startswith(RAW_FORWARD_PREFIX)
    if raw_forward:
        content = content[len(RAW_FORWARD_PREFIX):].lstrip()

    if not content and not attachments and not stickers:
        return

    # A channel's configured language describes its output, not what users
    # are allowed to type there. Providers always detect message language.
    source_lang = AUTO_SOURCE_LANGUAGE
    username = message.author.display_name
    avatar_url = str(message.author.display_avatar.url)
    guild_glossary = get_guild_glossary(message.guild.id, _glossary_data)
    guild_substitutions = get_guild_substitutions(message.guild.id, _substitutions_data)

    ref_cluster = None
    if message.reference and message.reference.message_id:
        ref_cluster = _msg_clusters.get(message.reference.message_id)

    deliveries = []
    for channel_id, info in guild_channels.items():
        if channel_id == source_ch_id:
            continue
        webhook_url = info.get("webhook_url")
        if not webhook_url:
            continue
        # For thread messages, route to the matching thread in each target channel
        target_thread_id: int | None = None
        if thread_map is not None:
            target_thread_id = thread_map.get(channel_id)
            if target_thread_id is None:
                continue  # no corresponding thread in this channel
        target_lang = normalize_lang(info["lang"])
        quoted = _quoted_text(ref_cluster, channel_id) if ref_cluster else None
        quoted_author = ref_cluster.get("author") if ref_cluster else None
        msg_link = _ref_msg_link(ref_cluster, channel_id, message.guild.id) if ref_cluster else None
        deliveries.append((
            channel_id, target_lang, webhook_url, quoted, quoted_author,
            target_thread_id, msg_link,
        ))

    if not deliveries:
        return

    if raw_forward:
        tasks = [
            _raw_forward_send(
                content, webhook_url, username, avatar_url, attachments, stickers,
                quoted, quoted_author, target_thread_id, msg_link,
            )
            for _, _, webhook_url, quoted, quoted_author, target_thread_id, msg_link in deliveries
        ]
    else:
        # Attachments and stickers are forwarded without asking a provider to
        # translate an empty body.  Otherwise translate once before fan-out;
        # outcomes are looked up by canonical target key below.
        outcomes = (
            await asyncio.to_thread(
                translate_many_with_status,
                content,
                [target_lang for _, target_lang, *_ in deliveries],
                guild_glossary,
                guild_substitutions,
            )
            if content else {}
        )
        tasks = [
            _send_pretranslated(
                outcomes.get(target_lang, TranslationOutcome(None, False)),
                target_lang, webhook_url, username, avatar_url,
                attachments, stickers, quoted, quoted_author,
                target_thread_id, msg_link,
            )
            for _, target_lang, webhook_url, quoted, quoted_author, target_thread_id, msg_link in deliveries
        ]

    target_channel_ids = [channel_id for channel_id, *_ in deliveries]
    target_thread_ids = [target_thread_id for *_, target_thread_id, _ in deliveries]

    # return_exceptions=True: one channel's send failing (e.g. an unhandled
    # discord.HTTPException) must not abort the cluster build below — that
    # would silently drop every OTHER channel's already-sent message from
    # tracking too, breaking edit/delete/pin sync for them as well.
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for ch_id, result in zip(target_channel_ids, results):
        if isinstance(result, BaseException):
            log_event(f"[forward] task failed for channel {ch_id}: {result}")
    results = [None if isinstance(r, BaseException) else r for r in results]

    cluster: dict = {
        "channels": {source_ch_id: message.id},
        "thread_channels": ({source_ch_id: message.channel.id} if thread_map else {}),
        "contents": {source_ch_id: content},
        "author": username,
        "avatar_url": avatar_url,
        "source_ch": source_ch_id,
        "source_lang": source_lang,
        "raw_forward": raw_forward,
        "prefixes": {},
        "att_names": {source_ch_id: [a.filename for a in attachments]},
        "att_urls":  {source_ch_id: [a.url for a in attachments]},
        "embed_count": len(message.embeds),
    }
    for ch_id, tid, result in zip(target_channel_ids, target_thread_ids, results):
        if result is not None:
            cluster["contents"][ch_id] = _record_forward(cluster, ch_id, result)
            cluster["att_names"][ch_id] = [a.filename for a in attachments]
            cluster["att_urls"][ch_id] = [a.url for a in attachments]
            if tid is not None:
                cluster["thread_channels"][ch_id] = tid

    if ref_cluster:
        ref_author = ref_cluster.get("author", "")
        for ch_id in target_channel_ids:
            quoted = _quoted_text(ref_cluster, ch_id)
            if quoted:
                link = _ref_msg_link(ref_cluster, ch_id, message.guild.id)
                lines = quoted.splitlines()
                pl: list[str] = []
                if ref_author and lines:
                    first = f"**{ref_author}**: {lines[0]}"
                    pl.append(f"> {first} [↗]({link})" if link else f"> {first}")
                    pl.extend(f"> {l}" for l in lines[1:])
                else:
                    pl.extend(f"> {l}" for l in lines)
                cluster["prefixes"][ch_id] = "\n".join(pl)

    _store_cluster(cluster)

    # Schedule a delayed retry only when the explicit provider status says
    # translation failed. Equal text can be a valid auto-detected success.
    # Skip messages with nothing translatable (pure mention/custom-emoji/Unicode
    # emoji) — those intentionally come back unchanged, that's not a failure.
    if not raw_forward and content and has_translatable_content(content):
        for ch_id, result in zip(target_channel_ids, results):
            if result is None:
                continue
            sent_id, sent_text = result
            translation_succeeded = getattr(
                result,
                "translation_succeeded",
                sent_text.strip() != content.strip(),
            )
            if not translation_succeeded:
                await _schedule_retry(
                    content, source_lang,
                    normalize_lang(guild_channels[ch_id]["lang"]),
                    message.guild.id, ch_id, sent_id,
                    prefix=cluster.get("prefixes", {}).get(ch_id, ""),
                    extra_ids=cluster.get("extra_parts", {}).get(ch_id, ()),
                )


@bot.event
async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent):
    channel = bot.get_channel(payload.channel_id)
    if not channel or not hasattr(channel, "guild"):
        return

    all_gc = channel_configs.get(channel.guild.id, {})
    # Resolve thread vs TextChannel for the source
    source_ch_id = payload.channel_id
    if isinstance(channel, discord.Thread):
        source_ch_id = channel.parent_id
    if source_ch_id not in all_gc:
        return
    guild_channels = _group_channels(all_gc, source_ch_id)

    # Updates to our own mirrors (Discord sends one when it unfurls a link,
    # usually before their cluster is stored) never need syncing. Unfurl updates
    # are partial payloads that may lack webhook_id/author, so recognise the
    # message by id (recorded when we sent it) and fall back to the payload.
    data = getattr(payload, "data", None) or {}
    if (
        _is_recent_own_message(payload.message_id)
        or data.get("webhook_id")
        or (data.get("author") or {}).get("bot")
    ):
        return

    if payload.message_id not in _msg_clusters:
        await _wait_for_forward(payload.message_id)
    cluster = _msg_clusters.get(payload.message_id)
    if not cluster:
        log_event(
            f"Edit ignored: message {payload.message_id} in channel "
            f"{payload.channel_id} has no cluster (too old, evicted or never forwarded)"
        )
        return

    try:
        message = await channel.fetch_message(payload.message_id)
    except (discord.NotFound, discord.HTTPException) as e:
        log_event(f"Edit ignored: cannot fetch message {payload.message_id}: {type(e).__name__}")
        return

    if message.author.bot:
        return

    new_content = message.content.strip()
    raw_forward = new_content.startswith(RAW_FORWARD_PREFIX)
    if raw_forward:
        new_content = new_content[len(RAW_FORWARD_PREFIX):].lstrip()
    current_attachments = list(message.attachments)
    current_stickers = [s for s in message.stickers if s.format != discord.StickerFormatType.lottie]
    current_embeds = message.embeds

    guild_glossary = get_guild_glossary(channel.guild.id, _glossary_data)
    guild_substitutions = get_guild_substitutions(channel.guild.id, _substitutions_data)

    edit_targets = [
        (
            ch_id, msg_id, normalize_lang(guild_channels[ch_id]["lang"]),
            guild_channels[ch_id]["webhook_url"],
        )
        for ch_id, msg_id in cluster["channels"].items()
        if ch_id != source_ch_id
        and ch_id in guild_channels
        and guild_channels[ch_id].get("webhook_url")
    ]

    # --- Embed forwarding (Discord adds link previews asynchronously) ---
    stored_embed_count = cluster.get("embed_count", 0)
    if len(current_embeds) > stored_embed_count:
        cluster["embed_count"] = len(current_embeds)
        for ch_id, msg_id, _, wh_url in edit_targets:
            try:
                webhook = discord.Webhook.from_url(wh_url, session=_get_http_session())
                await webhook.edit_message(
                    msg_id, embeds=current_embeds, **_thread_kwargs(_thread_of(cluster, ch_id))
                )
            except Exception as e:
                log_event(f"Failed to forward embeds to channel {ch_id}: {e}")

    # --- Text / attachment edit ---
    if not new_content and not current_attachments and not current_stickers:
        return

    prev_att_names = cluster.get("att_names", {}).get(payload.channel_id, [])
    curr_att_names = [a.filename for a in current_attachments]
    attachments_changed = prev_att_names != curr_att_names

    if attachments_changed:
        old_extras = {
            ch_id: list(cluster.get("extra_parts", {}).get(ch_id, []))
            for ch_id, *_ in edit_targets
        }
        await asyncio.gather(*[
            _delete_webhook_message(wh_url, mid, ch_id, _thread_of(cluster, ch_id))
            for ch_id, msg_id, _, wh_url in edit_targets
            for mid in [msg_id, *old_extras[ch_id]]
        ])

        outcomes = (
            await asyncio.to_thread(
                translate_many_with_status,
                new_content,
                [lang for _, _, lang, _ in edit_targets],
                guild_glossary,
                guild_substitutions,
            )
            if new_content and not raw_forward else {}
        )
        send_results = await asyncio.gather(*[
            (
                _raw_forward_send(
                    new_content, wh_url, cluster["author"], cluster["avatar_url"],
                    current_attachments, current_stickers,
                    cluster.get("prefixes", {}).get(ch_id), None,
                    thread_id=_thread_of(cluster, ch_id),
                )
                if raw_forward else
                _send_pretranslated(
                    outcomes.get(lang, TranslationOutcome(None, False)), lang,
                    wh_url, cluster["author"], cluster["avatar_url"],
                    current_attachments, current_stickers,
                    cluster.get("prefixes", {}).get(ch_id), None,
                    thread_id=_thread_of(cluster, ch_id),
                )
            )
            for ch_id, _, lang, wh_url in edit_targets
        ])

        cluster["contents"][source_ch_id] = new_content
        cluster["raw_forward"] = raw_forward
        cluster["att_names"][source_ch_id] = curr_att_names
        for (ch_id, old_msg_id, _, _), result in zip(edit_targets, send_results):
            for old_id in [old_msg_id, *old_extras[ch_id]]:
                _msg_clusters.pop(old_id, None)
            if result is None:
                # The old continuation messages were deleted above; don't keep
                # their ids around to 404 on later edits/deletes.
                extra_parts = cluster.get("extra_parts", {})
                extra_parts.pop(ch_id, None)
                if not extra_parts:
                    cluster.pop("extra_parts", None)
            else:
                cluster["contents"][ch_id] = _record_forward(cluster, ch_id, result)
                cluster["att_names"][ch_id] = curr_att_names
                for _, new_id in _cluster_messages({
                    "channels": {ch_id: cluster["channels"][ch_id]},
                    "extra_parts": {ch_id: cluster.get("extra_parts", {}).get(ch_id, [])},
                }):
                    _msg_clusters[new_id] = cluster
    elif new_content:
        outcomes = (
            await asyncio.to_thread(
                translate_many_with_status,
                new_content,
                [lang for _, _, lang, _ in edit_targets],
                guild_glossary,
                guild_substitutions,
            )
            if not raw_forward else {}
        )
        edit_results = await asyncio.gather(*[
            _edit_pretranslated(
                (
                    TranslationOutcome(new_content, True)
                    if raw_forward else outcomes.get(lang, TranslationOutcome(None, False))
                ),
                wh_url, msg_id, ch_id, cluster,
            )
            for ch_id, msg_id, lang, wh_url in edit_targets
        ])
        cluster["contents"][source_ch_id] = new_content
        cluster["raw_forward"] = raw_forward
        for (ch_id, _, _, _), translated in zip(edit_targets, edit_results):
            if translated:
                cluster["contents"][ch_id] = translated


@bot.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent):
    if payload.message_id not in _msg_clusters:
        # Deleted while still being forwarded: wait, so the mirrors it is
        # about to create get deleted too instead of being left behind.
        await _wait_for_forward(payload.message_id)
    cluster = _msg_clusters.pop(payload.message_id, None)
    if not cluster:
        return

    # Clear every sibling key for this cluster BEFORE awaiting the deletes
    # below. The bot's own deletion of each mirror message also fires this
    # same event, and without clearing synchronously first, those cascading
    # events can each still find the cluster (since the delete gather below
    # yields control) and redundantly re-run this whole handler for the same
    # cluster — observed in production as the same message getting repeated
    # "already deleted" 404s.
    for _, msg_id in _cluster_messages(cluster):
        _msg_clusters.pop(msg_id, None)

    guild_channels = _guild_channels_for(payload.channel_id)

    await asyncio.gather(*[
        _delete_webhook_message(
            guild_channels[ch_id]["webhook_url"], msg_id, ch_id, _thread_of(cluster, ch_id)
        )
        for ch_id, msg_id in _cluster_messages(cluster)
        if msg_id != payload.message_id
        and ch_id in guild_channels
        and guild_channels[ch_id].get("webhook_url")
    ])


@bot.event
async def on_raw_bulk_message_delete(payload: discord.RawBulkMessageDeleteEvent):
    guild_channels = _guild_channels_for(payload.channel_id)
    tasks: list = []
    seen_clusters: set[int] = set()

    for msg_id in payload.message_ids:
        cluster = _msg_clusters.pop(msg_id, None)
        if not cluster:
            continue
        cluster_key = id(cluster)
        if cluster_key in seen_clusters:
            continue
        seen_clusters.add(cluster_key)

        for ch_id, cluster_msg_id in _cluster_messages(cluster):
            if cluster_msg_id in payload.message_ids:
                continue
            info = guild_channels.get(ch_id)
            if not info or not info.get("webhook_url"):
                continue
            tasks.append(_delete_webhook_message(
                info["webhook_url"], cluster_msg_id, ch_id, _thread_of(cluster, ch_id)
            ))

        for _, mid in _cluster_messages(cluster):
            _msg_clusters.pop(mid, None)

    if tasks:
        await asyncio.gather(*tasks)


# ---------------------------------------------------------------------------
# Reaction events
# ---------------------------------------------------------------------------

@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    if payload.user_id == bot.user.id:
        return
    cluster = _msg_clusters.get(payload.message_id)
    if not cluster:
        return

    # Translation feedback: re-translate and edit the message
    if str(payload.emoji) == FEEDBACK_EMOJI:
        await _handle_feedback(payload, cluster)
        return  # don't sync this reaction to other channels

    thread_channels = cluster.get("thread_channels", {})
    for channel_id, msg_id in cluster["channels"].items():
        if msg_id == payload.message_id:
            continue
        actual_ch_id = thread_channels.get(channel_id, channel_id)
        ch = bot.get_channel(actual_ch_id)
        if not ch:
            continue
        try:
            msg = await ch.fetch_message(msg_id)
            await msg.add_reaction(payload.emoji)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            log_event(f"Failed to add reaction in channel {channel_id}: {e}")


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    if payload.user_id == bot.user.id:
        return
    cluster = _msg_clusters.get(payload.message_id)
    if not cluster:
        return
    thread_channels = cluster.get("thread_channels", {})
    for channel_id, msg_id in cluster["channels"].items():
        if msg_id == payload.message_id:
            continue
        actual_ch_id = thread_channels.get(channel_id, channel_id)
        ch = bot.get_channel(actual_ch_id)
        if not ch:
            continue
        try:
            msg = await ch.fetch_message(msg_id)
            await msg.remove_reaction(payload.emoji, bot.user)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            log_event(f"Failed to remove reaction in channel {channel_id}: {e}")


@bot.event
async def on_raw_reaction_clear(payload: discord.RawReactionClearEvent):
    cluster = _msg_clusters.get(payload.message_id)
    if not cluster:
        return
    thread_channels = cluster.get("thread_channels", {})
    for channel_id, msg_id in cluster["channels"].items():
        if msg_id == payload.message_id:
            continue
        actual_ch_id = thread_channels.get(channel_id, channel_id)
        ch = bot.get_channel(actual_ch_id)
        if not ch:
            continue
        try:
            msg = await ch.fetch_message(msg_id)
            await msg.clear_reactions()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            log_event(f"Failed to clear reactions in channel {channel_id}: {e}")


@bot.event
async def on_raw_reaction_clear_emoji(payload: discord.RawReactionClearEmojiEvent):
    cluster = _msg_clusters.get(payload.message_id)
    if not cluster:
        return
    thread_channels = cluster.get("thread_channels", {})
    for channel_id, msg_id in cluster["channels"].items():
        if msg_id == payload.message_id:
            continue
        actual_ch_id = thread_channels.get(channel_id, channel_id)
        ch = bot.get_channel(actual_ch_id)
        if not ch:
            continue
        try:
            msg = await ch.fetch_message(msg_id)
            await msg.clear_reaction(payload.emoji)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            log_event(f"Failed to clear emoji reaction in channel {channel_id}: {e}")


# ---------------------------------------------------------------------------
# Pin events
# ---------------------------------------------------------------------------

@bot.event
async def on_guild_channel_pins_update(channel: discord.abc.GuildChannel, _last_pin):
    if not isinstance(channel, discord.TextChannel):
        return
    guild_channels = channel_configs.get(channel.guild.id, {})
    if channel.id not in guild_channels:
        return
    try:
        current_ids = {m.id async for m in channel.pins()}
    except discord.HTTPException:
        return
    prev_ids = _channel_pins.get(channel.id, set())
    _channel_pins[channel.id] = current_ids

    for msg_id in current_ids - prev_ids:
        cluster = _msg_clusters.get(msg_id)
        if not cluster:
            continue
        for ch_id, cluster_msg_id in cluster["channels"].items():
            if ch_id == channel.id:
                continue
            if cluster_msg_id in _channel_pins.get(ch_id, set()):
                continue  # already pinned — skip to avoid cascade re-pinning
            ch = bot.get_channel(ch_id)
            if not ch:
                continue
            try:
                await (await ch.fetch_message(cluster_msg_id)).pin()
                _channel_pins.setdefault(ch_id, set()).add(cluster_msg_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                log_event(f"Failed to pin {cluster_msg_id} in channel {ch_id}: {e}")

    for msg_id in prev_ids - current_ids:
        cluster = _msg_clusters.get(msg_id)
        if not cluster:
            continue
        for ch_id, cluster_msg_id in cluster["channels"].items():
            if ch_id == channel.id:
                continue
            if cluster_msg_id not in _channel_pins.get(ch_id, set()):
                continue  # not pinned there — skip to avoid cascade
            ch = bot.get_channel(ch_id)
            if not ch:
                continue
            try:
                await (await ch.fetch_message(cluster_msg_id)).unpin()
                _channel_pins.get(ch_id, set()).discard(cluster_msg_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                log_event(f"Failed to unpin {cluster_msg_id} in channel {ch_id}: {e}")


# ---------------------------------------------------------------------------
# Thread events
# ---------------------------------------------------------------------------

@bot.event
async def on_thread_create(thread: discord.Thread):
    if not thread.guild:
        return
    # Skip threads created by the bot itself to prevent cascade
    if thread.owner_id == bot.user.id:
        return
    all_gc = channel_configs.get(thread.guild.id, {})
    if thread.parent_id not in all_gc:
        return
    gc = _group_channels(all_gc, thread.parent_id)
    thread_map: dict[int, int] = {thread.parent_id: thread.id}

    thread_targets = [
        (ch_id, normalize_lang(info["lang"]), target_ch)
        for ch_id, info in gc.items()
        if ch_id != thread.parent_id
        and isinstance((target_ch := bot.get_channel(ch_id)), discord.TextChannel)
    ]
    outcomes = (
        await asyncio.to_thread(
            translate_many_with_status,
            thread.name,
            [target_lang for _, target_lang, _ in thread_targets],
        )
        if thread_targets else {}
    )

    for ch_id, target_lang, target_ch in thread_targets:
        translated_name = outcomes.get(
            target_lang, TranslationOutcome(None, False)
        ).text or thread.name
        try:
            new_thread = await target_ch.create_thread(
                name=translated_name[:100],
                type=discord.ChannelType.public_thread,
            )
            thread_map[ch_id] = new_thread.id
        except Exception as e:
            log_event(f"[thread] failed to create in ch={ch_id}: {e}")

    # Bidirectional index so any thread_id can look up the full mapping
    for tid in thread_map.values():
        _thread_clusters[tid] = thread_map


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _retry_translate(
    text: str,
    src: str,
    dest: str,
    webhook_url: str,
    msg_id: int,
    ch_id: int,
    cluster: dict,
    glossary: dict | None = None,
    delay: int = 60,
) -> None:
    await asyncio.sleep(delay)
    outcome = await asyncio.to_thread(
        translate_text_with_status, text, src, dest, glossary or {}
    )
    translated = outcome.text
    if not outcome.provider_succeeded or not translated:
        log_event(f"[retry] still failed ({src}->{dest}): {repr(text)}")
        return
    prefix = cluster.get("prefixes", {}).get(ch_id, "")
    full_content = f"{prefix}\n{translated}" if prefix else translated
    try:
        await _edit_message_parts(webhook_url, msg_id, ch_id, cluster, full_content)
        cluster["contents"][ch_id] = translated
        log_event(f"[retry] updated ({src}->{dest}): {repr(translated)}")
    except Exception as e:
        log_event(f"[retry] edit failed msg={msg_id} ch={ch_id}: {e}")


def _retry_key(ch_id: int, msg_id: int) -> str:
    return f"{ch_id}:{msg_id}"


_pending_persist_lock = asyncio.Lock()


async def _persist_pending_retries() -> None:
    # Snapshot inside the lock so concurrent callers can't write an older
    # snapshot after a newer one.
    async with _pending_persist_lock:
        await asyncio.to_thread(save_pending_retries, list(_pending_retries.values()))


async def _schedule_retry(
    text: str, src: str, dest: str, guild_id: int, ch_id: int, msg_id: int,
    delay: float = RETRY_DELAY_SECONDS, prefix: str = "",
    extra_ids: tuple[int, ...] | list[int] = (),
) -> None:
    key = _retry_key(ch_id, msg_id)
    if key in _pending_retries:
        # One live task per message: a second would let whichever finishes
        # first delete the other's persisted entry.
        return
    # `prefix` (the reply-quote header) is stored so the edit can be rebuilt
    # after a restart even though clusters are only saved every 60s and the
    # cluster for this message may not be on disk yet.
    entry = {
        "text": text, "src": src, "dest": dest, "guild_id": guild_id,
        "ch_id": ch_id, "msg_id": msg_id, "due": time.time() + delay,
        "prefix": prefix, "extra_ids": list(extra_ids),
    }
    _pending_retries[key] = entry
    await _persist_pending_retries()
    _spawn(_run_retry(key))


async def _run_retry(key: str) -> None:
    entry = _pending_retries.get(key)
    if entry is None:
        return
    try:
        await asyncio.sleep(max(0.0, entry["due"] - time.time()))
        info = channel_configs.get(entry["guild_id"], {}).get(entry["ch_id"])
        if not info or not info.get("webhook_url"):
            log_event(
                f"[retry] dropped: channel no longer configured "
                f"(ch={entry['ch_id']} msg={entry['msg_id']})"
            )
            return
        cluster = _msg_clusters.get(entry["msg_id"])
        if cluster is None:
            # Not tracked in memory — typically a retry restored after a
            # restart whose cluster was never persisted. The stored prefix is
            # enough to edit the message; there is no cluster to update.
            cluster = {"prefixes": {entry["ch_id"]: entry.get("prefix", "")}, "contents": {}}
            if entry.get("extra_ids"):
                # Continuation messages of a split post, so the edit updates
                # them instead of leaving the old text behind as orphans.
                cluster["extra_parts"] = {entry["ch_id"]: list(entry["extra_ids"])}
        await _retry_translate(
            entry["text"], entry["src"], entry["dest"], info["webhook_url"],
            entry["msg_id"], entry["ch_id"], cluster,
            get_guild_glossary(entry["guild_id"], _glossary_data), delay=0,
        )
    finally:
        _pending_retries.pop(key, None)
        await _persist_pending_retries()


async def _restore_pending_retries() -> None:
    """Re-arm retries that were still waiting when the process last stopped."""
    now = time.time()
    restored = 0
    for entry in load_pending_retries():
        key = _retry_key(entry["ch_id"], entry["msg_id"])
        if key in _pending_retries or now - entry["due"] > _RETRY_MAX_AGE_SECONDS:
            continue
        _pending_retries[key] = entry
        _spawn(_run_retry(key))
        restored += 1
    if restored:
        log_event(f"[retry] restored {restored} pending retr{'y' if restored == 1 else 'ies'}")


_UNKNOWN_WEBHOOK = 10015   # Discord JSON error code: Unknown Webhook
_heal_lock = asyncio.Lock()
# old webhook url -> recreated url, so callers still holding a stale snapshot
# of channel_configs (e.g. a fan-out already in flight) reach the new webhook.
_healed_urls: dict[str, str] = {}


def _find_channel_by_webhook(webhook_url: str):
    for guild_id, chans in channel_configs.items():
        for ch_id, info in chans.items():
            if info.get("webhook_url") == webhook_url:
                return guild_id, ch_id, info
    return None


async def _heal_webhook(old_url: str) -> str | None:
    """Recreate a webhook that was deleted in Discord and store the new URL.
    Returns the new URL, or None if it can't be recovered. Never logs URLs."""
    async with _heal_lock:
        if old_url in _healed_urls:
            return _healed_urls[old_url]
        found = _find_channel_by_webhook(old_url)
        if found is None:
            return None
        _, ch_id, info = found
        channel = bot.get_channel(ch_id)
        if not isinstance(channel, discord.TextChannel):
            return None
        try:
            hook = next(
                (w for w in await channel.webhooks() if w.name == WEBHOOK_NAME), None
            )
            if hook is None:
                hook = await channel.create_webhook(name=WEBHOOK_NAME)
        except (discord.Forbidden, discord.HTTPException) as e:
            log_event(
                f"[webhook] could not recreate webhook for channel {ch_id}: {e}",
                type="error",
            )
            return None
        info["webhook_url"] = hook.url
        await asyncio.to_thread(save_channel_config, channel_configs)
        _healed_urls[old_url] = hook.url
        log_event(f"[webhook] recreated missing webhook for channel {ch_id}")
        return hook.url


# Ids of messages we just posted through a webhook, so the MESSAGE_UPDATE that
# follows a link unfurl is recognised as ours instead of logged as an ignored edit.
_OWN_MESSAGE_TTL_SECONDS = 120.0
_own_message_ids: dict[int, float] = {}


def _note_own_message(message):
    now = time.monotonic()
    for old_id in [i for i, t in _own_message_ids.items() if now - t > _OWN_MESSAGE_TTL_SECONDS]:
        del _own_message_ids[old_id]
    _own_message_ids[message.id] = now
    return message


def _is_recent_own_message(message_id: int) -> bool:
    seen = _own_message_ids.get(message_id)
    return seen is not None and time.monotonic() - seen <= _OWN_MESSAGE_TTL_SECONDS


async def _webhook_send(webhook_url: str, base_kwargs: dict, file_data: list):
    """webhook.send with one self-heal attempt if the webhook no longer exists.
    discord.File objects are single-use, so they are rebuilt for each attempt."""
    def build() -> dict:
        kwargs = dict(base_kwargs)
        if file_data:
            kwargs["files"] = [
                discord.File(io.BytesIO(data), filename=name) for name, data in file_data
            ]
        return kwargs

    async def post(url: str):
        webhook = discord.Webhook.from_url(url, session=_get_http_session())
        return await webhook.send(**build())

    webhook_url = _healed_urls.get(webhook_url, webhook_url)
    try:
        return _note_own_message(await post(webhook_url))
    except discord.NotFound as e:
        if e.code != _UNKNOWN_WEBHOOK:
            raise
        new_url = await _heal_webhook(webhook_url)
        if new_url is None or new_url == webhook_url:
            raise
        return _note_own_message(await post(new_url))


async def _send_with_parts(webhook_url: str, send_kwargs: dict, file_data: list):
    """Send send_kwargs["content"], split into several messages if it exceeds
    Discord's limit. The first part carries the files and thread routing is kept
    for every part. Returns (first_message, [continuation message ids]); a
    continuation that fails is logged and the parts sent so far are kept."""
    chunks = _split_message(send_kwargs["content"]) if send_kwargs.get("content") else []
    if chunks:
        send_kwargs = {**send_kwargs, "content": chunks[0]}
    first = await _webhook_send(webhook_url, send_kwargs, file_data)
    extra_ids: list[int] = []
    for index, chunk in enumerate(chunks[1:], start=2):
        part_kwargs = {k: v for k, v in send_kwargs.items() if k != "content"}
        part_kwargs["content"] = chunk
        try:
            part = await _webhook_send(webhook_url, part_kwargs, [])
        except Exception as e:
            log_event(f"[forward] part {index}/{len(chunks)} failed (author={send_kwargs.get('username')!r}): {e}")
            break
        extra_ids.append(part.id)
    return first, extra_ids


async def _raw_forward_send(
    text: str,
    webhook_url: str,
    username: str,
    avatar_url: str,
    attachments: list,
    stickers: list,
    quoted_content: str | None,
    quoted_author: str | None = None,
    thread_id: int | None = None,
    msg_link: str | None = None,
) -> _ForwardResult | None:
    file_data: list[tuple[str, bytes]] = []
    urls: list[tuple[str, str]] = (
        [(att.url, att.filename) for att in attachments]
        + [(s.url, f"{s.name}.{'gif' if s.format == discord.StickerFormatType.gif else 'png'}") for s in stickers]
    )
    for url, filename in urls:
        try:
            async with _get_http_session().get(url) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    file_data.append((filename, data))
        except Exception as e:
            log_event(f"Download failed ({filename}): {e}")

    if not text and not file_data:
        return None

    parts: list[str] = []
    if quoted_content:
        lines = quoted_content.splitlines()
        if quoted_author and lines:
            first = f"**{quoted_author}**: {lines[0]}"
            parts.append(f"> {first} [↗]({msg_link})" if msg_link else f"> {first}")
            parts.extend(f"> {line}" for line in lines[1:])
        else:
            parts.extend(f"> {line}" for line in lines)
    if text:
        parts.append(text)
    final_content = "\n".join(parts) if parts else None

    send_kwargs: dict = {"username": username, "avatar_url": avatar_url, "wait": True}
    if final_content:
        send_kwargs["content"] = final_content
    if thread_id:
        send_kwargs["thread"] = discord.Object(id=thread_id)

    try:
        msg, extra_ids = await _send_with_parts(webhook_url, send_kwargs, file_data)
        return _ForwardResult(msg.id, text or "", True, tuple(extra_ids))
    except Exception as e:
        # Never log webhook_url — it embeds the webhook's auth token.
        log_event(f"[forward] send failed (author={username!r}, files={len(file_data)}): {e}")
        return None


async def _send_pretranslated(
    outcome: TranslationOutcome,
    dest: str,
    webhook_url: str,
    username: str,
    avatar_url: str,
    attachments: list,
    stickers: list,
    quoted_content: str | None,
    quoted_author: str | None = None,
    thread_id: int | None = None,
    msg_link: str | None = None,
) -> _ForwardResult | None:
    translated = outcome.text

    file_data: list[tuple[str, bytes]] = []
    urls: list[tuple[str, str]] = (
        [(att.url, att.filename) for att in attachments]
        + [(s.url, f"{s.name}.{'gif' if s.format == discord.StickerFormatType.gif else 'png'}") for s in stickers]
    )
    for url, filename in urls:
        try:
            async with _get_http_session().get(url) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    file_data.append((filename, data))
        except Exception as e:
            log_event(f"Download failed ({filename}): {e}")

    if not translated and not file_data:
        return None

    parts: list[str] = []
    if quoted_content:
        lines = quoted_content.splitlines()
        if quoted_author and lines:
            first = f"**{quoted_author}**: {lines[0]}"
            parts.append(f"> {first} [↗]({msg_link})" if msg_link else f"> {first}")
            parts.extend(f"> {line}" for line in lines[1:])
        else:
            parts.extend(f"> {line}" for line in lines)
    if translated:
        parts.append(translated)
    final_content = "\n".join(parts) if parts else None

    send_kwargs: dict = {"username": username, "avatar_url": avatar_url, "wait": True}
    if final_content:
        send_kwargs["content"] = final_content
    if thread_id:
        send_kwargs["thread"] = discord.Object(id=thread_id)

    try:
        msg, extra_ids = await _send_with_parts(webhook_url, send_kwargs, file_data)
        return _ForwardResult(
            msg.id,
            translated or "",
            outcome.provider_succeeded,
            tuple(extra_ids),
        )
    except Exception as e:
        # Never log webhook_url — it embeds the webhook's auth token.
        log_event(f"[forward] send failed (author={username!r}, dest={dest}, files={len(file_data)}): {e}")
        return None


async def _translate_and_send(
    text: str,
    src: str,
    dest: str,
    webhook_url: str,
    username: str,
    avatar_url: str,
    attachments: list,
    stickers: list,
    quoted_content: str | None,
    quoted_author: str | None = None,
    glossary: dict | None = None,
    substitutions: dict | None = None,
    thread_id: int | None = None,
    msg_link: str | None = None,
) -> _ForwardResult | None:
    """Single-target compatibility wrapper around pretranslated delivery."""
    outcome = TranslationOutcome(None, True)
    if text:
        outcome = await asyncio.to_thread(
            translate_text_with_status,
            text,
            src,
            dest,
            glossary or {},
            substitutions or {},
        )
    return await _send_pretranslated(
        outcome, dest, webhook_url, username, avatar_url,
        attachments, stickers, quoted_content, quoted_author,
        thread_id, msg_link,
    )


async def _edit_pretranslated(
    outcome: TranslationOutcome,
    webhook_url: str,
    msg_id: int,
    ch_id: int,
    cluster: dict,
) -> str | None:
    translated = outcome.text
    if not translated:
        return None

    prefix = cluster.get("prefixes", {}).get(ch_id, "")
    full_content = f"{prefix}\n{translated}" if prefix else translated

    try:
        await _edit_message_parts(webhook_url, msg_id, ch_id, cluster, full_content)
    except Exception as e:
        log_event(f"Failed to edit webhook message {msg_id} in channel {ch_id}: {e}")
        return None

    return translated


async def _translate_and_edit(
    text: str,
    src: str,
    dest: str,
    webhook_url: str,
    msg_id: int,
    ch_id: int,
    cluster: dict,
    glossary: dict | None = None,
    substitutions: dict | None = None,
) -> str | None:
    """Single-target compatibility wrapper around pretranslated editing."""
    outcome = await asyncio.to_thread(
        translate_text_with_status,
        text, src, dest, glossary or {}, substitutions or {},
    )
    return await _edit_pretranslated(outcome, webhook_url, msg_id, ch_id, cluster)


async def _edit_message_parts(
    webhook_url: str, msg_id: int, ch_id: int, cluster: dict, full_content: str
) -> None:
    """Edit a mirrored message in place, growing or shrinking its continuation
    messages when the new content needs more or fewer parts. Raises on failure;
    the cluster's extra_parts always reflects what actually exists."""
    chunks = _split_message(full_content)
    thread_kwargs = _thread_kwargs(_thread_of(cluster, ch_id))
    extra_parts = cluster.setdefault("extra_parts", {})
    extras = extra_parts.setdefault(ch_id, [])
    ids = [msg_id, *extras]
    try:
        webhook = discord.Webhook.from_url(webhook_url, session=_get_http_session())
        for index, chunk in enumerate(chunks):
            if index < len(ids):
                await webhook.edit_message(ids[index], content=chunk, **thread_kwargs)
                continue
            kwargs: dict = {
                "content": chunk, "wait": True,
                "username": cluster.get("author", ""),
                "avatar_url": cluster.get("avatar_url", ""),
            }
            kwargs.update(thread_kwargs)
            part = await _webhook_send(webhook_url, kwargs, [])
            extras.append(part.id)
            _msg_clusters[part.id] = cluster
        for surplus in ids[len(chunks):]:
            extras.remove(surplus)
            _msg_clusters.pop(surplus, None)
            await _delete_webhook_message(webhook_url, surplus, ch_id, _thread_of(cluster, ch_id))
    finally:
        if not extras:
            extra_parts.pop(ch_id, None)
        if not extra_parts:
            cluster.pop("extra_parts", None)


async def _delete_webhook_message(
    webhook_url: str, msg_id: int, ch_id: int, thread_id: int | None = None
) -> None:
    try:
        webhook = discord.Webhook.from_url(webhook_url, session=_get_http_session())
        await webhook.delete_message(msg_id, **_thread_kwargs(thread_id))
    except Exception as e:
        log_event(f"Failed to delete webhook message {msg_id} in channel {ch_id}: {e}")


class _ClusterAttachment:
    """Stand-in for discord.Attachment, built from the url/filename pairs a
    cluster already persists. Only .url/.filename are read by the download
    helpers in _send_pretranslated / _raw_forward_send, so this is enough to
    re-run a forward without the original discord.Message object."""
    __slots__ = ("url", "filename")

    def __init__(self, url: str, filename: str):
        self.url = url
        self.filename = filename


async def _retry_missing_channels(cluster: dict, guild_id: int) -> tuple[list[int], list[int]]:
    """Forward the source message to any group channels missing from the
    cluster — i.e. channels whose original webhook.send() failed and were
    silently dropped (see _translate_and_send / _raw_forward_send). Returns
    (succeeded_channel_ids, failed_channel_ids).

    Text is translated as one batch before retry fan-out. Raw-forward and
    attachment-only clusters are delivered without invoking translation.
    """
    source_ch_id = cluster["source_ch"]
    group_channels = _guild_channels_for(source_ch_id)
    missing = [
        ch_id for ch_id, info in group_channels.items()
        if ch_id != source_ch_id
        and info.get("webhook_url")
        and ch_id not in cluster["channels"]
    ]
    if not missing:
        return [], []

    source_text = cluster["contents"].get(source_ch_id, "")
    username = cluster.get("author", "")
    avatar_url = cluster.get("avatar_url", "")
    attachments = [
        _ClusterAttachment(url, name)
        for url, name in zip(
            cluster.get("att_urls", {}).get(source_ch_id, []),
            cluster.get("att_names", {}).get(source_ch_id, []),
        )
    ]
    guild_glossary = get_guild_glossary(guild_id, _glossary_data)
    guild_substitutions = get_guild_substitutions(guild_id, _substitutions_data)
    outcomes = (
        await asyncio.to_thread(
            translate_many_with_status,
            source_text,
            [normalize_lang(group_channels[ch_id]["lang"]) for ch_id in missing],
            guild_glossary,
            guild_substitutions,
        )
            if source_text and not cluster.get("raw_forward") else {}
    )

    # Thread routing mirrors on_message: the source's own thread id (if any)
    # looks up the matching per-channel thread ids via the same registry.
    source_thread_id = cluster.get("thread_channels", {}).get(source_ch_id)
    thread_map = _thread_clusters.get(source_thread_id) if source_thread_id else None

    async def _retry_one(ch_id: int):
        info = group_channels[ch_id]
        target_thread_id = thread_map.get(ch_id) if thread_map else None
        if thread_map is not None and target_thread_id is None:
            return ch_id, None
        # quoted_content/quoted_author are deliberately not passed here:
        # cluster["prefixes"][ch_id] already holds a fully "> "-formatted
        # reply-quote block, but _send_pretranslated expects the *raw* quote
        # text and applies its own "> " prefixing — passing the pre-formatted
        # block through would double-quote it (e.g. "> > **name**: ..."). The
        # tradeoff: a backfilled message loses its reply-quote header if the
        # original had one; the alternative (visibly broken quoting) is worse.
        target_lang = normalize_lang(info["lang"])
        result = (
            await _raw_forward_send(
                source_text, info["webhook_url"], username, avatar_url,
                attachments, [], None, None, target_thread_id, None,
            )
            if cluster.get("raw_forward") else
            await _send_pretranslated(
                outcomes.get(target_lang, TranslationOutcome(None, False)), target_lang,
                info["webhook_url"], username, avatar_url,
                attachments, [],  # stickers aren't persisted on the cluster
                None, None, target_thread_id, None,
            )
        )
        return ch_id, result

    pairs = await asyncio.gather(*[_retry_one(ch_id) for ch_id in missing])

    succeeded, failed = [], []
    for ch_id, result in pairs:
        if result is None:
            failed.append(ch_id)
            continue
        cluster["contents"][ch_id] = _record_forward(cluster, ch_id, result)
        cluster["att_names"][ch_id] = cluster.get("att_names", {}).get(source_ch_id, [])
        cluster["att_urls"][ch_id] = cluster.get("att_urls", {}).get(source_ch_id, [])
        if thread_map is not None:
            tid = thread_map.get(ch_id)
            if tid is not None:
                cluster.setdefault("thread_channels", {})[ch_id] = tid
        succeeded.append(ch_id)

    if succeeded:
        _store_cluster(cluster)
        log_event(f"[forward-retry] backfilled channels {succeeded} for source msg in ch={source_ch_id}")
    if failed:
        log_event(f"[forward-retry] still failed for channels {failed} for source msg in ch={source_ch_id}")

    return succeeded, failed


async def _do_retranslate(parent_ch_id: int, msg_id: int, cluster: dict, guild_id: int) -> str | None:
    """Re-translate a specific message and edit it in place. Returns new text or None."""
    guild_channels = _guild_channels_for(parent_ch_id)
    if parent_ch_id not in guild_channels:
        return None
    info = guild_channels[parent_ch_id]
    source_ch = cluster["source_ch"]
    source_text = cluster["contents"].get(source_ch, "")
    source_lang = AUTO_SOURCE_LANGUAGE
    target_lang = info["lang"]
    if source_lang == target_lang or not source_text:
        return None
    webhook_url = info.get("webhook_url")
    if not webhook_url:
        return None

    guild_glossary = get_guild_glossary(guild_id, _glossary_data)
    guild_subs = get_guild_substitutions(guild_id, _substitutions_data)
    outcome = await asyncio.to_thread(
        translate_text_with_status, source_text, source_lang, target_lang,
        guild_glossary, guild_subs, False,
    )
    translated = outcome.text
    if not outcome.provider_succeeded or not translated:
        log_event(f"[retranslate] ({source_lang}->{target_lang}) translation failed msg={msg_id}")
        return None
    # Compare with what the copy shows now, not with the source: a correct
    # result can equal the source (an emoji-only message, a copy in the
    # source's own language) and still repair a copy that was mangled.
    if translated.strip() == cluster["contents"].get(parent_ch_id, "").strip():
        log_event(f"[retranslate] ({source_lang}->{target_lang}) unchanged msg={msg_id}")
        return None

    prefix = cluster.get("prefixes", {}).get(parent_ch_id, "")
    full_content = f"{prefix}\n{translated}" if prefix else translated
    try:
        await _edit_message_parts(webhook_url, msg_id, parent_ch_id, cluster, full_content)
        cluster["contents"][parent_ch_id] = translated
        log_event(f"[retranslate] ({source_lang}->{target_lang}) updated msg={msg_id}")
        return translated
    except Exception as e:
        log_event(f"[retranslate] edit failed msg={msg_id}: {e}")
        return None


def _untranslated_copies(cluster: dict) -> list[int]:
    """Mirror channels whose delivered text is still the untranslated source
    (what a provider outage leaves behind). Copies whose destination matches
    the source language also look like this; re-translating those yields the
    same text and is skipped."""
    source_ch = cluster["source_ch"]
    source_text = cluster["contents"].get(source_ch, "")
    if cluster.get("raw_forward") or not source_text or not has_translatable_content(source_text):
        return []
    return [
        ch_id for ch_id, text in cluster["contents"].items()
        if ch_id != source_ch and ch_id in cluster["channels"] and text == source_text
    ]


async def _retranslate_untranslated(cluster: dict, guild_id: int) -> tuple[int, int]:
    """Re-translate every untranslated copy of one cluster in a single batch
    and edit them in place. Returns (updated, failed)."""
    return await _retranslate_copies(cluster, guild_id, _untranslated_copies(cluster))


async def _retranslate_all_copies(cluster: dict, guild_id: int) -> tuple[int, int]:
    """Re-translate every mirror of a message, bypassing the cache (the point
    of a manual re-translate is a fresh result). Raw-forward (`\\`) messages
    are left alone, since their author asked for no translation."""
    if cluster.get("raw_forward"):
        return 0, 0
    source_ch = cluster["source_ch"]
    mirrors = [ch_id for ch_id in cluster["channels"] if ch_id != source_ch]
    return await _retranslate_copies(cluster, guild_id, mirrors, use_cache=False)


async def _retranslate_copies(
    cluster: dict, guild_id: int, channel_ids: list[int], use_cache: bool = True
) -> tuple[int, int]:
    """Translate the source once for the given mirror channels and edit each
    copy in place, keeping its reply prefix. Only provider-successful text
    that differs from what the copy shows now is written — it may equal the
    source (emoji-only message, copy in the source's language) and still
    repair a mangled copy. Returns (updated, failed)."""
    source_ch = cluster["source_ch"]
    source_text = cluster["contents"].get(source_ch, "")
    if not source_text:
        return 0, 0
    group = _guild_channels_for(source_ch)
    targets = [ch for ch in channel_ids if group.get(ch, {}).get("webhook_url")]
    if not targets:
        return 0, 0
    outcomes = await asyncio.to_thread(
        translate_many_with_status,
        source_text,
        [normalize_lang(group[ch]["lang"]) for ch in targets],
        get_guild_glossary(guild_id, _glossary_data),
        get_guild_substitutions(guild_id, _substitutions_data),
        use_cache,
    )
    updated = failed = 0
    for ch_id in targets:
        # The source may have been edited while translating; that edit
        # already re-translated every copy, so don't overwrite it.
        if cluster["contents"].get(source_ch) != source_text:
            break
        outcome = outcomes.get(normalize_lang(group[ch_id]["lang"]))
        if (
            outcome is None or not outcome.provider_succeeded or not outcome.text
            or outcome.text.strip() == cluster["contents"].get(ch_id, "").strip()
        ):
            if outcome is None or not outcome.provider_succeeded:
                failed += 1
            continue
        prefix = cluster.get("prefixes", {}).get(ch_id, "")
        full_content = f"{prefix}\n{outcome.text}" if prefix else outcome.text
        try:
            await _edit_message_parts(
                group[ch_id]["webhook_url"], cluster["channels"][ch_id], ch_id, cluster, full_content
            )
            cluster["contents"][ch_id] = outcome.text
            updated += 1
        except Exception as e:
            failed += 1
            log_event(f"[bulk-retranslate] edit failed ch={ch_id}: {type(e).__name__}")
    return updated, failed


_bulk_retranslate_running: set[int] = set()


async def _bulk_retranslate(guild_id: int, since: float) -> dict:
    """Re-translate every tracked message of a guild sent at or after `since`
    (unix seconds) whose copies were delivered untranslated."""
    guild_channels = channel_configs.get(guild_id, {})
    clusters = {id(c): c for c in _msg_clusters.values()}.values()
    todo = []
    for cluster in clusters:
        source_ch = cluster["source_ch"]
        source_id = cluster["channels"].get(source_ch)
        if source_ch not in guild_channels or not source_id:
            continue
        sent_at = discord.utils.snowflake_time(source_id).timestamp()
        if sent_at >= since and _untranslated_copies(cluster):
            todo.append((sent_at, cluster))
    todo.sort(key=lambda pair: pair[0])

    stats = {"messages": len(todo), "updated": 0, "failed": 0}
    for _, cluster in todo:
        try:
            updated, failed = await _retranslate_untranslated(cluster, guild_id)
        except Exception as e:
            updated, failed = 0, 1
            log_event(f"[bulk-retranslate] cluster failed: {type(e).__name__}")
        stats["updated"] += updated
        stats["failed"] += failed
        await asyncio.sleep(0.5)  # stay well under webhook edit rate limits
    log_event(
        f"[bulk-retranslate] guild={guild_id} messages={stats['messages']} "
        f"updated={stats['updated']} failed={stats['failed']}"
    )
    return stats


async def _handle_feedback(payload: discord.RawReactionActionEvent, cluster: dict) -> None:
    """Re-translate every channel's copy of the message 🔄 was reacted on —
    one reaction on any copy (the source included) fixes them all."""
    react_ch_id = payload.channel_id
    thread_channels = cluster.get("thread_channels", {})
    parent_ch_id = react_ch_id
    if thread_channels:
        for pid, tid in thread_channels.items():
            if tid == react_ch_id:
                parent_ch_id = pid
                break

    guild_id: int | None = None
    for guild in bot.guilds:
        if parent_ch_id in channel_configs.get(guild.id, {}):
            guild_id = guild.id
            break
    if guild_id is None:
        return

    # Whatever copy the user reacted on, also retry any channels the cluster
    # never reached in the first place — the cluster is shared, so this
    # backfill applies regardless of which channel triggered the reaction.
    await _retry_missing_channels(cluster, guild_id)

    updated, failed = await _retranslate_all_copies(cluster, guild_id)
    log_event(
        f"[retranslate] 🔄 on msg={payload.message_id} updated={updated} failed={failed}"
    )
    if not updated:
        return

    # Remove the 🔄 reaction so user can trigger again if needed
    ch = bot.get_channel(payload.channel_id)
    if ch:
        try:
            msg = await ch.fetch_message(payload.message_id)
            await msg.remove_reaction(FEEDBACK_EMOJI, discord.Object(id=payload.user_id))
        except Exception:
            pass


async def _ui_msg(user_id: int, text_zh: str) -> str:
    """Return text_zh translated to the user's first registered language (LRU-cached)."""
    langs = _user_langs_data.get(str(user_id), [])
    if not langs:
        return text_zh
    target = normalize_lang(langs[0])
    if target.lower().startswith("zh"):
        return text_zh
    translated = await asyncio.to_thread(translate_text, text_zh, "zh-TW", target)
    return translated or text_zh


# ---------------------------------------------------------------------------
# Prefix commands (legacy / backwards-compat)
# ---------------------------------------------------------------------------

@bot.command(name="addlang")
@commands.has_permissions(manage_channels=True)
async def prefix_setlang(ctx: commands.Context, lang_code: str, channel: discord.TextChannel = None, group: str = "default"):
    await _do_setlang(ctx.guild.id, channel or ctx.channel, lang_code, ctx.send, group)


@bot.command(name="removelang")
@commands.has_permissions(manage_channels=True)
async def prefix_unsetlang(ctx: commands.Context, channel: discord.TextChannel = None):
    await _do_unsetlang(ctx.guild.id, channel or ctx.channel, ctx.send)


@bot.command(name="listlang")
async def prefix_listlang(ctx: commands.Context):
    await _do_listlang(ctx.guild.id, ctx.send)


# ---------------------------------------------------------------------------
# Slash commands
# ---------------------------------------------------------------------------

_STATUS_UNAVAILABLE = "尚無資料"
_SAFE_STATUS_REASONS = frozenset({
    "request_error", "invalid_json", "invalid_response", "circuit_open",
    "azure_failed", "libretranslate_failed", "missing_key", "empty_response",
    "partial_response",
})
_SAFE_CIRCUIT_STATES = frozenset({"closed", "open", "half_open"})


def _status_timestamp(value) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"<t:{int(value)}:R>"
    return _STATUS_UNAVAILABLE


def _status_number(value, suffix: str = "") -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{int(value)}{suffix}"
    return _STATUS_UNAVAILABLE


def _status_reason(value) -> str:
    if isinstance(value, str):
        if value in _SAFE_STATUS_REASONS:
            return value
        if (
            value.startswith("http_")
            and value[5:].isdigit()
            and 100 <= int(value[5:]) <= 599
        ):
            return value
    return _STATUS_UNAVAILABLE


def _status_languages(value) -> str:
    if not isinstance(value, list):
        return _STATUS_UNAVAILABLE
    languages = [
        language for language in value
        if isinstance(language, str)
        and language.replace("-", "").replace("_", "").isalnum()
        and len(language) <= 20
    ]
    return "、".join(languages) if languages else _STATUS_UNAVAILABLE


def _provider_last_result(provider: dict) -> str:
    success_at = provider.get("last_success_at")
    failure_at = provider.get("last_failure_at")
    if isinstance(success_at, (int, float)) and not isinstance(success_at, bool) and (
        not isinstance(failure_at, (int, float)) or isinstance(failure_at, bool)
        or success_at >= failure_at
    ):
        return f"成功（{_status_timestamp(success_at)}）"
    if isinstance(failure_at, (int, float)) and not isinstance(failure_at, bool):
        return (
            f"失敗（{_status_timestamp(failure_at)}；"
            f"{_status_reason(provider.get('last_failure_reason'))}）"
        )
    return _STATUS_UNAVAILABLE


def _format_translation_status(status: dict) -> discord.Embed:
    """Render only the health data deliberately approved for the status command."""
    if not isinstance(status, dict):
        status = {}
    azure = status.get("azure") if isinstance(status.get("azure"), dict) else {}
    libretranslate = (
        status.get("libretranslate")
        if isinstance(status.get("libretranslate"), dict)
        else {}
    )
    fallback = status.get("fallback") if isinstance(status.get("fallback"), dict) else {}
    probe = (
        status.get("libretranslate_probe")
        if isinstance(status.get("libretranslate_probe"), dict)
        else None
    )

    circuit_state = azure.get("circuit_state")
    circuit = (
        circuit_state
        if isinstance(circuit_state, str) and circuit_state in _SAFE_CIRCUIT_STATES
        else _STATUS_UNAVAILABLE
    )
    azure_value = "\n".join((
        f"設定：{'已設定' if azure.get('configured') is True else '未設定'}",
        f"熔斷器：{circuit}",
        f"最近結果：{_provider_last_result(azure)}",
        f"最近延遲：{_status_number(azure.get('last_latency_ms'), ' ms')}",
        f"最近目標數：{_status_number(azure.get('last_target_count'))}",
    ))

    if probe is None:
        libre_result = "未探測（被動結果）"
        libre_languages = _STATUS_UNAVAILABLE
    else:
        probe_latency = _status_number(probe.get("latency_ms"), " ms")
        if probe.get("healthy") is True:
            libre_result = f"健康（{probe_latency}）"
        else:
            libre_result = f"失敗（{probe_latency}；{_status_reason(probe.get('failure_reason'))}）"
        libre_languages = _status_languages(probe.get("languages"))
    libre_value = "\n".join((
        f"探測：{libre_result}",
        f"被動結果：{_provider_last_result(libretranslate)}",
        f"已載入語言：{libre_languages}",
    ))

    fallback_value = "\n".join((
        f"最近備援：{_status_timestamp(fallback.get('last_at'))}",
        f"原因：{_status_reason(fallback.get('reason'))}",
    ))

    embed = discord.Embed(title="翻譯服務狀態", color=discord.Color.blue())
    embed.add_field(name="Azure Translator", value=azure_value, inline=False)
    embed.add_field(name="LibreTranslate", value=libre_value, inline=False)
    embed.add_field(name="最近備援", value=fallback_value, inline=False)
    return embed


@bot.tree.command(name="translation-status", description="查看翻譯服務健康狀態")
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_translation_status(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        status = await asyncio.to_thread(get_translation_status, probe_libre=True)
        embed = _format_translation_status(status)
    except Exception:
        embed = discord.Embed(
            title="翻譯服務狀態",
            description="暫時無法取得狀態，翻譯服務不受此查詢影響。",
            color=discord.Color.orange(),
        )
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="retranslate-recent", description="補翻最近幾小時內未翻譯（原文轉發）的訊息")
@app_commands.describe(hours="往回追溯的小時數（1–72）")
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_retranslate_recent(
    interaction: discord.Interaction, hours: app_commands.Range[int, 1, 72]
):
    guild_id = interaction.guild_id
    if guild_id is None:
        await interaction.response.send_message("請在伺服器內使用此指令。", ephemeral=True)
        return
    if guild_id in _bulk_retranslate_running:
        await interaction.response.send_message("補翻已在進行中，請稍候。", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    _bulk_retranslate_running.add(guild_id)
    try:
        stats = await _bulk_retranslate(guild_id, time.time() - hours * 3600)
    finally:
        _bulk_retranslate_running.discard(guild_id)
    text = (
        f"補翻完成：檢查 {stats['messages']} 則未翻譯訊息，"
        f"更新 {stats['updated']} 個副本，失敗 {stats['failed']} 個。"
    )
    try:
        await interaction.followup.send(text, ephemeral=True)
    except discord.HTTPException:
        pass  # the interaction token expires after 15 minutes; the log has the totals


@bot.tree.command(name="addlang", description="設定語言頻道")
@app_commands.describe(
    lang_code="語言代碼（例如 zh-TW, en, ja, ko）",
    channel="目標頻道（留空表示目前頻道）",
    group="頻道群組名稱（留空為 default；同群組頻道互相翻譯）",
)
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_addlang(
    interaction: discord.Interaction,
    lang_code: str,
    channel: discord.TextChannel = None,
    group: str = "default",
):
    await _do_setlang(
        interaction.guild_id,
        channel or interaction.channel,
        lang_code,
        interaction.response.send_message,
        group,
    )


@bot.tree.command(name="removelang", description="取消語言頻道設定")
@app_commands.describe(channel="目標頻道（留空表示目前頻道）")
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_removelang(
    interaction: discord.Interaction,
    channel: discord.TextChannel = None,
):
    await _do_unsetlang(
        interaction.guild_id,
        channel or interaction.channel,
        interaction.response.send_message,
    )


@bot.tree.command(name="listlang", description="列出所有語言頻道")
async def slash_listlang(interaction: discord.Interaction):
    await _do_listlang(interaction.guild_id, interaction.response.send_message)


@bot.tree.command(name="addterm", description="新增詞彙表條目")
@app_commands.describe(
    word="來源詞彙",
    lang="目標語言代碼（例如 en, ja）",
    translation="對應翻譯",
)
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_addterm(
    interaction: discord.Interaction,
    word: str,
    lang: str,
    translation: str,
):
    guild_id = str(interaction.guild_id)
    if guild_id not in _glossary_data:
        _glossary_data[guild_id] = {}
    if word not in _glossary_data[guild_id]:
        _glossary_data[guild_id][word] = {}
    normalized = normalize_lang(lang)
    _glossary_data[guild_id][word][normalized] = translation
    save_glossary(_glossary_data)
    await interaction.response.send_message(
        f"已新增詞彙：`{word}` → `{translation}` （{normalized}）", ephemeral=True
    )


@bot.tree.command(name="removeterm", description="移除詞彙表條目")
@app_commands.describe(
    word="來源詞彙",
    lang="目標語言代碼（留空則刪除該詞彙所有語言的翻譯）",
)
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_removeterm(
    interaction: discord.Interaction,
    word: str,
    lang: str = None,
):
    guild_id = str(interaction.guild_id)
    guild_terms = _glossary_data.get(guild_id, {})
    if word not in guild_terms:
        await interaction.response.send_message(f"找不到詞彙 `{word}`。", ephemeral=True)
        return
    if lang:
        normalized = normalize_lang(lang)
        guild_terms[word].pop(normalized, None)
        if not guild_terms[word]:
            del guild_terms[word]
        msg = f"已移除詞彙：`{word}` 的 {normalized} 翻譯。"
    else:
        del guild_terms[word]
        msg = f"已移除詞彙：`{word}` 所有語言的翻譯。"
    save_glossary(_glossary_data)
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="addproper", description="新增專有名詞（在所有語言頻道保留原文，不翻譯）")
@app_commands.describe(word="要保留原文的詞彙，例如人名 Jim、伺服器名稱等")
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_addproper(interaction: discord.Interaction, word: str):
    guild_id = str(interaction.guild_id)
    if guild_id not in _glossary_data:
        _glossary_data[guild_id] = {}
    _glossary_data[guild_id][word] = {"*": word}
    save_glossary(_glossary_data)
    await interaction.response.send_message(
        f"已新增專有名詞：`{word}`（所有語言頻道皆保留原文）", ephemeral=True
    )


@bot.tree.command(name="removeproper", description="移除專有名詞")
@app_commands.describe(word="要移除的專有名詞")
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_removeproper(interaction: discord.Interaction, word: str):
    guild_id = str(interaction.guild_id)
    guild_terms = _glossary_data.get(guild_id, {})
    entry = guild_terms.get(word)
    if not entry or "*" not in entry:
        await interaction.response.send_message(f"找不到專有名詞 `{word}`。", ephemeral=True)
        return
    del guild_terms[word]
    save_glossary(_glossary_data)
    await interaction.response.send_message(f"已移除專有名詞：`{word}`。", ephemeral=True)


@bot.tree.command(name="listterms", description="列出所有詞彙表條目")
async def slash_listterms(interaction: discord.Interaction):
    guild_id = str(interaction.guild_id)
    terms = _glossary_data.get(guild_id, {})
    if not terms:
        await interaction.response.send_message("詞彙表目前是空的。", ephemeral=True)
        return

    proper_lines: list[str] = []
    term_lines: list[str] = []
    for word, translations in terms.items():
        if "*" in translations:
            proper_lines.append(f"`{word}`")
        else:
            pairs = "、".join(f"{lang}: {t}" for lang, t in translations.items())
            term_lines.append(f"`{word}` → {pairs}")

    embed = discord.Embed(title="詞彙表", color=discord.Color.blue())
    if proper_lines:
        embed.add_field(name="專有名詞（不翻譯）", value="\n".join(proper_lines), inline=False)
    if term_lines:
        embed.add_field(name="翻譯詞彙", value="\n".join(term_lines), inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="addsub", description="新增翻譯前替換規則（來源文字替換後再翻譯）")
@app_commands.describe(
    word="要被替換的來源文字",
    replacement="替換成的文字",
)
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_addsub(interaction: discord.Interaction, word: str, replacement: str):
    guild_id = str(interaction.guild_id)
    if guild_id not in _substitutions_data:
        _substitutions_data[guild_id] = {}
    _substitutions_data[guild_id][word] = replacement
    save_substitutions(_substitutions_data)
    await interaction.response.send_message(
        f"已新增替換規則：`{word}` → `{replacement}`（翻譯前替換）", ephemeral=True
    )


@bot.tree.command(name="removesub", description="移除翻譯前替換規則")
@app_commands.describe(word="要移除的來源文字")
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_removesub(interaction: discord.Interaction, word: str):
    guild_id = str(interaction.guild_id)
    guild_subs = _substitutions_data.get(guild_id, {})
    if word not in guild_subs:
        await interaction.response.send_message(f"找不到替換規則 `{word}`。", ephemeral=True)
        return
    del guild_subs[word]
    save_substitutions(_substitutions_data)
    await interaction.response.send_message(f"已移除替換規則：`{word}`。", ephemeral=True)


@bot.tree.command(name="listsubs", description="列出所有翻譯前替換規則")
async def slash_listsubs(interaction: discord.Interaction):
    guild_id = str(interaction.guild_id)
    subs = _substitutions_data.get(guild_id, {})
    if not subs:
        await interaction.response.send_message("目前沒有替換規則。", ephemeral=True)
        return
    lines = [f"`{word}` → `{rep}`" for word, rep in subs.items()]
    embed = discord.Embed(
        title="翻譯前替換規則",
        description="\n".join(lines),
        color=discord.Color.orange(),
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="addmylang", description="新增個人翻譯語言（右鍵翻譯時使用）")
@app_commands.describe(lang="語言代碼（例如 zh-TW, en, ja）")
async def slash_addmylang(interaction: discord.Interaction, lang: str):
    user_id = str(interaction.user.id)
    normalized = normalize_lang(lang)
    langs = _user_langs_data.setdefault(user_id, [])
    if normalized in langs:
        await interaction.response.send_message(
            f"`{normalized}` 已在你的翻譯語言清單中。", ephemeral=True
        )
        return
    langs.append(normalized)
    save_user_langs(_user_langs_data)
    await interaction.response.send_message(
        f"已新增 `{normalized}` 到你的翻譯語言。目前清單：{', '.join(f'`{l}`' for l in langs)}",
        ephemeral=True,
    )


@bot.tree.command(name="removemylang", description="移除個人翻譯語言")
@app_commands.describe(lang="要移除的語言代碼")
async def slash_removemylang(interaction: discord.Interaction, lang: str):
    user_id = str(interaction.user.id)
    normalized = normalize_lang(lang)
    langs = _user_langs_data.get(user_id, [])
    if normalized not in langs:
        await interaction.response.send_message(
            f"找不到 `{normalized}`，請先用 `/listmylang` 確認目前清單。", ephemeral=True
        )
        return
    langs.remove(normalized)
    if not langs:
        del _user_langs_data[user_id]
    save_user_langs(_user_langs_data)
    remaining = f"目前清單：{', '.join(f'`{l}`' for l in langs)}" if langs else "目前清單為空。"
    await interaction.response.send_message(f"已移除 `{normalized}`。{remaining}", ephemeral=True)


@bot.tree.command(name="listmylang", description="列出你目前設定的個人翻譯語言")
async def slash_listmylang(interaction: discord.Interaction):
    langs = _user_langs_data.get(str(interaction.user.id), [])
    if not langs:
        await interaction.response.send_message(
            "你尚未設定任何翻譯語言。使用 `/addmylang` 新增。", ephemeral=True
        )
        return
    await interaction.response.send_message(
        f"你的翻譯語言：{', '.join(f'`{l}`' for l in langs)}", ephemeral=True
    )


@bot.tree.context_menu(name="查看原文")
async def view_source_context_menu(interaction: discord.Interaction, message: discord.Message):
    uid = interaction.user.id
    cluster = _msg_clusters.get(message.id)
    if not cluster:
        await interaction.response.send_message(
            await _ui_msg(uid, "找不到此訊息的原文記錄。（僅追蹤容器重啟後發送的訊息）"),
            ephemeral=True,
        )
        return

    source_ch_id = cluster["source_ch"]
    source_text = cluster["contents"].get(source_ch_id, "")
    source_lang = cluster["source_lang"]
    author = cluster.get("author", "")

    source_ch = bot.get_channel(source_ch_id)
    ch_mention = source_ch.mention if source_ch else f"(#{source_ch_id})"

    title, f_channel, f_sender, f_content, no_text = await asyncio.gather(
        _ui_msg(uid, "原文"),
        _ui_msg(uid, f"來源頻道（{source_lang}）"),
        _ui_msg(uid, "發送者"),
        _ui_msg(uid, "原文內容"),
        _ui_msg(uid, "（無文字）"),
    )
    embed = discord.Embed(title=title, color=discord.Color.greyple())
    embed.add_field(name=f_channel, value=ch_mention, inline=True)
    if author:
        embed.add_field(name=f_sender, value=author, inline=True)
    embed.add_field(name=f_content, value=(source_text[:1024] or no_text), inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.context_menu(name="重新翻譯")
async def retranslate_context_menu(interaction: discord.Interaction, message: discord.Message):
    await interaction.response.defer(ephemeral=True)

    uid = interaction.user.id
    cluster = _msg_clusters.get(message.id)
    if not cluster:
        await interaction.followup.send(
            await _ui_msg(uid, "找不到此訊息的翻譯記錄。（僅追蹤容器重啟後發送的訊息）"),
            ephemeral=True,
        )
        return

    guild_id = interaction.guild_id
    if guild_id is None:
        await interaction.followup.send(
            await _ui_msg(uid, "找不到對應的伺服器設定。"), ephemeral=True
        )
        return

    # Whatever copy this was used on, also retry any channels the cluster
    # never reached in the first place (e.g. a channel whose webhook.send()
    # failed on the original forward) — the cluster is shared across copies.
    backfilled, still_missing = await _retry_missing_channels(cluster, guild_id)

    # Find parent_ch_id for this message in the cluster
    parent_ch_id: int | None = None
    for pid, mid in cluster["channels"].items():
        if mid == message.id:
            parent_ch_id = pid
            break
    if parent_ch_id is None:
        await interaction.followup.send(
            await _ui_msg(uid, "無法找到此訊息對應的頻道。"), ephemeral=True
        )
        return

    if parent_ch_id == cluster["source_ch"]:
        if backfilled:
            names = "、".join(f"<#{c}>" for c in backfilled)
            await interaction.followup.send(f"已補發到：{names}", ephemeral=True)
        elif still_missing:
            names = "、".join(f"<#{c}>" for c in still_missing)
            await interaction.followup.send(f"補發失敗：{names}", ephemeral=True)
        else:
            await interaction.followup.send(
                await _ui_msg(uid, "此訊息是原文，無法重新翻譯。"), ephemeral=True
            )
        return

    translated = await _do_retranslate(parent_ch_id, message.id, cluster, guild_id)
    if translated:
        note = f"（另補發到：{'、'.join(f'<#{c}>' for c in backfilled)}）" if backfilled else ""
        await interaction.followup.send(await _ui_msg(uid, "已重新翻譯。") + note, ephemeral=True)
    else:
        await interaction.followup.send(
            await _ui_msg(uid, "重新翻譯失敗，或翻譯結果與原文相同。"), ephemeral=True
        )


@bot.tree.context_menu(name="翻譯此訊息")
async def translate_context_menu(interaction: discord.Interaction, message: discord.Message):
    await interaction.response.defer(ephemeral=True)

    uid = interaction.user.id
    text = message.content
    if not text:
        await interaction.followup.send(
            await _ui_msg(uid, "此訊息沒有文字內容。"), ephemeral=True
        )
        return

    # Check user's registered languages
    user_langs = _user_langs_data.get(str(interaction.user.id), [])
    if not user_langs:
        await interaction.followup.send(
            "## 尚未設定翻譯語言\n"
            "請使用以下指令新增你想翻譯成的語言（可新增多個）：\n"
            "> `/addmylang lang:zh-TW` — 繁體中文\n"
            "> `/addmylang lang:en` — 英文\n"
            "> `/addmylang lang:ja` — 日文\n\n"
            "## Translation languages not set up\n"
            "Use the command below to add languages (you can add multiple):\n"
            "> `/addmylang lang:zh-TW` — Traditional Chinese\n"
            "> `/addmylang lang:en` — English\n"
            "> `/addmylang lang:ja` — Japanese",
            ephemeral=True,
        )
        return

    # Determine source language from channel config
    all_gc = channel_configs.get(interaction.guild_id, {})
    ch_id = message.channel.id
    if isinstance(message.channel, discord.Thread) and message.channel.parent_id:
        ch_id = message.channel.parent_id
    source_lang = AUTO_SOURCE_LANGUAGE

    target_langs = list(dict.fromkeys(normalize_lang(lang) for lang in user_langs))

    guild_glossary = get_guild_glossary(interaction.guild_id, _glossary_data)
    outcomes = await asyncio.to_thread(
        translate_many_with_status, text, target_langs, guild_glossary
    )

    src_label = source_lang if source_lang != "auto" else "自動偵測"
    valid_results = [
        (lang, outcomes[lang].text)
        for lang in target_langs
        if outcomes.get(lang) and outcomes[lang].text
    ]
    # Discord embed total limit is 6000 chars; divide evenly across all fields
    num_fields = 1 + len(valid_results)
    per_field = min(1024, max(100, 5500 // num_fields))

    embed = discord.Embed(title="翻譯結果", color=discord.Color.blue())
    embed.add_field(name=f"原文（{src_label}）", value=text[:per_field], inline=False)
    for lang, translated in valid_results:
        embed.add_field(name=lang, value=translated[:per_field], inline=False)

    await interaction.followup.send(embed=embed, ephemeral=True)


# Command error handling.
# Commands that have their own `.error` handler make discord.py's default
# CommandTree.on_error return silently, so any error other than the one the
# handler checks for used to vanish without a reply or a log line. All errors
# are now handled here instead.
_MISSING_PERMISSIONS_TEXT = "需要「管理頻道」權限。"


def _command_error_text(error: Exception) -> str:
    """User-facing reply for a command failure (never includes internals)."""
    error = getattr(error, "original", error)
    if isinstance(error, (app_commands.MissingPermissions, commands.MissingPermissions)):
        return _MISSING_PERMISSIONS_TEXT
    if isinstance(error, discord.Forbidden):
        return "機器人缺少所需權限（例如「管理 Webhook」或在該頻道發言），請調整權限後再試。"
    if isinstance(error, discord.HTTPException):
        return f"Discord 回應錯誤（HTTP {error.status}），請稍後再試。"
    if isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
        return "指令參數有誤，請確認用法。"
    return "發生未預期的錯誤，已記錄，請稍後再試。"


def _log_command_error(name: str | None, error: Exception, guild_id, channel_id) -> None:
    original = getattr(error, "original", error)
    log_event(
        f"[command] {name or '?'} failed: {type(original).__name__}: {original}",
        type="error", command=name, guild_id=guild_id, channel_id=channel_id,
    )


@bot.tree.error
async def _on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if not isinstance(error, (app_commands.MissingPermissions, app_commands.CheckFailure)):
        _log_command_error(
            interaction.command.name if interaction.command else None,
            error, interaction.guild_id, interaction.channel_id,
        )
    text = _command_error_text(error)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    # "!" is a common prefix shared with other bots: stay quiet on unknown commands.
    if isinstance(error, (commands.CommandNotFound, commands.CheckFailure)) and not isinstance(
        error, commands.MissingPermissions
    ):
        return
    if not isinstance(error, (commands.MissingPermissions, commands.UserInputError)):
        _log_command_error(
            ctx.command.name if ctx.command else None, error,
            ctx.guild.id if ctx.guild else None, ctx.channel.id,
        )
    try:
        await ctx.send(_command_error_text(error))
    except discord.HTTPException:
        pass


# ---------------------------------------------------------------------------
# Core command logic (shared by prefix and slash)
# ---------------------------------------------------------------------------

async def _do_setlang(guild_id: int, target: discord.TextChannel, lang_code: str, respond, group: str = "default") -> None:
    try:
        webhooks = await target.webhooks()
        webhook = next((w for w in webhooks if w.name == WEBHOOK_NAME), None)
        if webhook is None:
            webhook = await target.create_webhook(name=WEBHOOK_NAME)
    except discord.Forbidden:
        await respond(
            f"機器人在 {target.mention} 缺少「管理 Webhook」權限，無法建立轉發用的 Webhook。"
            "請授權後再執行一次。"
        )
        return

    if guild_id not in channel_configs:
        channel_configs[guild_id] = {}

    normalized = normalize_lang(lang_code)
    channel_configs[guild_id][target.id] = {
        "lang": normalized,
        "webhook_url": webhook.url,
        "group": group,
    }
    save_channel_config(channel_configs)
    await respond(f"Set {target.mention} as the `{normalized}` language channel (group: `{group}`).")


async def _do_unsetlang(guild_id: int, target: discord.TextChannel, respond) -> None:
    removed = channel_configs.get(guild_id, {}).pop(target.id, None)
    if removed:
        save_channel_config(channel_configs)
        try:
            webhooks = await target.webhooks()
            for wh in webhooks:
                if wh.name == WEBHOOK_NAME:
                    await wh.delete()
        except discord.Forbidden:
            pass
        await respond(f"Removed {target.mention} from language channels.")
    else:
        await respond(f"{target.mention} was not a registered language channel.")


async def _do_listlang(guild_id: int, respond) -> None:
    guild_channels = channel_configs.get(guild_id, {})
    if not guild_channels:
        await respond("No language channels registered. Use `/addlang` to add one.")
        return
    groups: dict[str, list[str]] = {}
    for ch_id, info in guild_channels.items():
        ch = bot.get_channel(ch_id)
        ch_mention = ch.mention if ch else f"(unknown {ch_id})"
        g = info.get("group", "default")
        groups.setdefault(g, []).append(f"{ch_mention} → `{info['lang']}`")
    embed = discord.Embed(title="Language Channels", color=discord.Color.green())
    for g_name, lines in groups.items():
        embed.add_field(name=f"群組：{g_name}", value="\n".join(lines), inline=False)
    await respond(embed=embed)


if __name__ == "__main__":
    bot.run(TOKEN)

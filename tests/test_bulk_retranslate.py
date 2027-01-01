import asyncio
import datetime

import discord
import pytest

import bot as bot_module
from translator import TranslationOutcome


def run(coro):
    return asyncio.run(coro)


def _sid(hours_ago: float) -> int:
    when = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours_ago)
    return discord.utils.time_snowflake(when)


GROUP = {
    1: {"lang": "zh-TW", "webhook_url": "u1", "group": "default"},
    2: {"lang": "en", "webhook_url": "u2", "group": "default"},
    3: {"lang": "ja", "webhook_url": "u3", "group": "default"},
}


def _cluster(source_id, contents, **extra):
    channels = {1: source_id, 2: source_id + 1, 3: source_id + 2}
    return {"source_ch": 1, "channels": channels, "contents": contents, **extra}


@pytest.fixture
def env(monkeypatch):
    edits, calls = [], []
    monkeypatch.setattr(bot_module, "channel_configs", {7: GROUP})
    monkeypatch.setattr(bot_module, "_guild_channels_for", lambda _ch: GROUP)
    monkeypatch.setattr(bot_module, "_msg_clusters", {})
    monkeypatch.setattr(bot_module, "log_event", lambda *a, **k: None)

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(bot_module.asyncio, "sleep", no_sleep)

    def fake_translate(text, targets, glossary=None, subs=None, use_cache=True):
        calls.append(list(targets))
        return {t: TranslationOutcome(f"{text}-{t}", True) for t in targets}

    monkeypatch.setattr(bot_module, "translate_many_with_status", fake_translate)

    async def fake_edit(url, msg_id, ch_id, cluster, content):
        edits.append((ch_id, msg_id, content))

    monkeypatch.setattr(bot_module, "_edit_message_parts", fake_edit)
    return edits, calls


def _register(*clusters):
    for cluster in clusters:
        for msg_id in cluster["channels"].values():
            bot_module._msg_clusters[msg_id] = cluster


def test_only_untranslated_copies_inside_the_window_are_retranslated(env):
    edits, calls = env
    sid = _sid(1)
    outage = _cluster(sid, {1: "你好", 2: "你好", 3: "こんにちは"})
    old = _cluster(_sid(10), {1: "舊", 2: "舊", 3: "舊"})
    _register(outage, old)

    stats = run(bot_module._bulk_retranslate(7, datetime.datetime.now().timestamp() - 2 * 3600))

    assert calls == [["en"]], "one batch per message, only the untranslated copy"
    assert edits == [(2, sid + 1, "你好-en")]
    assert outage["contents"][2] == "你好-en"
    assert old["contents"][2] == "舊", "messages outside the window are left alone"
    assert stats == {"messages": 1, "updated": 1, "failed": 0}


def test_reply_prefix_is_kept_and_raw_forwards_are_skipped(env):
    edits, calls = env
    since = datetime.datetime.now().timestamp() - 3600
    replied = _cluster(_sid(0.5), {1: "hi", 2: "hi", 3: "hi"}, prefixes={2: "> **A**: q"})
    raw = _cluster(_sid(0.4), {1: "raw", 2: "raw", 3: "raw"}, raw_forward=True)
    _register(replied, raw)

    stats = run(bot_module._bulk_retranslate(7, since))

    assert calls == [["en", "ja"]]
    assert (2, replied["channels"][2], "> **A**: q\nhi-en") in edits
    assert raw["contents"][2] == "raw"
    assert stats["messages"] == 1


def test_provider_failure_counts_as_failed_and_leaves_the_copy(env, monkeypatch):
    edits, _ = env
    monkeypatch.setattr(
        bot_module, "translate_many_with_status",
        lambda text, targets, g=None, s=None, c=True: {t: TranslationOutcome(text, False) for t in targets},
    )
    cluster = _cluster(_sid(0.5), {1: "你好", 2: "你好", 3: "你好"})
    _register(cluster)

    stats = run(bot_module._bulk_retranslate(7, datetime.datetime.now().timestamp() - 3600))

    assert edits == []
    assert cluster["contents"][2] == "你好"
    assert stats == {"messages": 1, "updated": 0, "failed": 2}


def test_same_language_copy_is_not_edited(env, monkeypatch):
    edits, _ = env
    monkeypatch.setattr(
        bot_module, "translate_many_with_status",
        lambda text, targets, g=None, s=None, c=True: {t: TranslationOutcome(text, True) for t in targets},
    )
    cluster = _cluster(_sid(0.5), {1: "hello", 2: "hello", 3: "hello"})
    _register(cluster)

    stats = run(bot_module._bulk_retranslate(7, datetime.datetime.now().timestamp() - 3600))

    assert edits == []
    assert stats["failed"] == 0


def test_edit_failure_is_counted_and_does_not_stop_other_copies(env, monkeypatch):
    edits, _ = env

    async def flaky(url, msg_id, ch_id, cluster, content):
        if ch_id == 2:
            raise RuntimeError("boom")
        edits.append(ch_id)

    monkeypatch.setattr(bot_module, "_edit_message_parts", flaky)
    cluster = _cluster(_sid(0.5), {1: "你好", 2: "你好", 3: "你好"})
    _register(cluster)

    stats = run(bot_module._bulk_retranslate(7, datetime.datetime.now().timestamp() - 3600))

    assert edits == [3]
    assert cluster["contents"][2] == "你好"
    assert stats == {"messages": 1, "updated": 1, "failed": 1}


# ---- 🔄 re-translates every copy ---------------------------------------------

def _feedback_env(monkeypatch, env):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    fetched = SimpleNamespace(remove_reaction=AsyncMock())
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=fetched))
    monkeypatch.setattr(bot_module.bot, "get_channel", lambda _id: channel)
    monkeypatch.setattr(type(bot_module.bot), "guilds", property(lambda self: [SimpleNamespace(id=7)]))

    async def no_missing(cluster, guild_id):
        return [], []

    monkeypatch.setattr(bot_module, "_retry_missing_channels", no_missing)
    return fetched


def _payload(channel_id, message_id):
    from types import SimpleNamespace
    return SimpleNamespace(channel_id=channel_id, message_id=message_id, user_id=55)


def test_one_reaction_retranslates_every_mirror_without_cache(env, monkeypatch):
    edits, _ = env
    fetched = _feedback_env(monkeypatch, env)
    seen = {}

    def fake_translate(text, targets, glossary=None, subs=None, use_cache=True):
        seen["targets"], seen["use_cache"] = list(targets), use_cache
        return {t: TranslationOutcome(f"{text}-{t}", True) for t in targets}

    monkeypatch.setattr(bot_module, "translate_many_with_status", fake_translate)
    # Mirrors already "translated" (e.g. mangled) — a manual 🔄 still redoes them.
    cluster = _cluster(_sid(0.1), {1: "你好", 2: "broken", 3: "壊れた"})

    run(bot_module._handle_feedback(_payload(2, cluster["channels"][2]), cluster))

    assert seen == {"targets": ["en", "ja"], "use_cache": False}
    assert sorted(ch for ch, _, _ in edits) == [2, 3]
    assert cluster["contents"] == {1: "你好", 2: "你好-en", 3: "你好-ja"}
    fetched.remove_reaction.assert_awaited_once()


def test_reaction_on_the_source_copy_also_fixes_all_mirrors(env, monkeypatch):
    edits, _ = env
    _feedback_env(monkeypatch, env)
    cluster = _cluster(_sid(0.1), {1: "你好", 2: "x", 3: "y"})

    run(bot_module._handle_feedback(_payload(1, cluster["channels"][1]), cluster))

    assert sorted(ch for ch, _, _ in edits) == [2, 3]


def test_reaction_is_kept_when_nothing_could_be_updated(env, monkeypatch):
    edits, _ = env
    fetched = _feedback_env(monkeypatch, env)
    monkeypatch.setattr(
        bot_module, "translate_many_with_status",
        lambda text, targets, g=None, s=None, c=True: {t: TranslationOutcome(text, False) for t in targets},
    )
    cluster = _cluster(_sid(0.1), {1: "你好", 2: "你好", 3: "你好"})

    run(bot_module._handle_feedback(_payload(2, cluster["channels"][2]), cluster))

    assert edits == []
    fetched.remove_reaction.assert_not_awaited()


def test_reaction_does_not_translate_a_raw_forward(env, monkeypatch):
    edits, calls = env
    _feedback_env(monkeypatch, env)
    cluster = _cluster(_sid(0.1), {1: "raw", 2: "raw", 3: "raw"}, raw_forward=True)

    run(bot_module._handle_feedback(_payload(2, cluster["channels"][2]), cluster))

    assert edits == [] and calls == []


# ---- results equal to the source still repair mangled copies ----------------

EMOJI = "<:crywatermelon:1588119484776980630>"
MANGLED = "<:crywatermelon:1588119是不是776980630>"


def test_reaction_repairs_mangled_copies_of_an_emoji_only_message(env, monkeypatch):
    edits, _ = env
    _feedback_env(monkeypatch, env)
    # The real pipeline forwards an emoji-only message verbatim (success, no provider call).
    monkeypatch.setattr(
        bot_module, "translate_many_with_status",
        lambda text, targets, g=None, s=None, c=True: {t: TranslationOutcome(text, True) for t in targets},
    )
    cluster = _cluster(_sid(0.1), {1: EMOJI, 2: MANGLED, 3: EMOJI})

    run(bot_module._handle_feedback(_payload(2, cluster["channels"][2]), cluster))

    assert edits == [(2, cluster["channels"][2], EMOJI)], "only the mangled copy is rewritten"
    assert cluster["contents"][2] == EMOJI


def _menu_env(monkeypatch, env):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    _feedback_env(monkeypatch, env)

    async def plain(uid, text):
        return text

    monkeypatch.setattr(bot_module, "_ui_msg", plain)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=55), guild_id=7,
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    return interaction


def _menu(interaction, cluster, ch_id):
    from types import SimpleNamespace
    _register(cluster)
    message = SimpleNamespace(id=cluster["channels"][ch_id])
    run(bot_module.retranslate_context_menu.callback(interaction, message))
    return interaction.followup.send.await_args.args[0]


def test_context_menu_repairs_every_copy_of_an_emoji_only_message(env, monkeypatch):
    edits, _ = env
    interaction = _menu_env(monkeypatch, env)
    monkeypatch.setattr(
        bot_module, "translate_many_with_status",
        lambda text, targets, g=None, s=None, c=True: {t: TranslationOutcome(text, True) for t in targets},
    )
    cluster = _cluster(_sid(0.1), {1: EMOJI, 2: MANGLED, 3: MANGLED})

    reply = _menu(interaction, cluster, 2)

    assert sorted(ch for ch, _, _ in edits) == [2, 3]
    assert cluster["contents"] == {1: EMOJI, 2: EMOJI, 3: EMOJI}
    assert "2 個頻道" in reply


def test_context_menu_on_the_source_copy_retranslates_the_mirrors(env, monkeypatch):
    edits, _ = env
    interaction = _menu_env(monkeypatch, env)
    cluster = _cluster(_sid(0.1), {1: "你好", 2: "x", 3: "y"})

    _menu(interaction, cluster, 1)

    assert sorted(ch for ch, _, _ in edits) == [2, 3]


def test_context_menu_reports_up_to_date_and_failures(env, monkeypatch):
    edits, _ = env
    interaction = _menu_env(monkeypatch, env)
    monkeypatch.setattr(
        bot_module, "translate_many_with_status",
        lambda text, targets, g=None, s=None, c=True: {t: TranslationOutcome(text, True) for t in targets},
    )
    assert "最新" in _menu(interaction, _cluster(_sid(0.2), {1: "hi", 2: "hi", 3: "hi"}), 2)

    monkeypatch.setattr(
        bot_module, "translate_many_with_status",
        lambda text, targets, g=None, s=None, c=True: {t: TranslationOutcome(text, False) for t in targets},
    )
    assert "失敗" in _menu(interaction, _cluster(_sid(0.1), {1: "你好", 2: "你好", 3: "你好"}), 2)
    assert edits == []

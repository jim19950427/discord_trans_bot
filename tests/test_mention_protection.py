from unittest.mock import Mock

import translator


def test_substitution_does_not_corrupt_user_mention_id(monkeypatch):
    """A substitution term that happens to be a substring of a mention's
    numeric ID must not corrupt the mention. Reproduces a real incident where
    a "484" -> "是不是" substitution rule mangled <@...484...> into
    <@...是不是...> because the pre-translation substitution regex has no
    word-boundary protection and runs on the raw message text.
    """
    monkeypatch.setattr(translator, "_translate_with_fallback", Mock(return_value="translated"))
    text = "<@1234567890484567> hello"
    subs = {"484": "是不是"}

    result = translator.translate_text(text, "en", "zh-TW", substitutions=subs, _use_cache=False)

    assert "<@1234567890484567>" in result
    assert "是不是" not in result


def test_glossary_does_not_corrupt_user_mention_id(monkeypatch):
    monkeypatch.setattr(translator, "_translate_with_fallback", Mock(return_value="translated"))
    text = "<@1234567890484567> hello"
    glossary = {"484": {"zh-TW": "是不是"}}

    result = translator.translate_text(text, "en", "zh-TW", glossary=glossary, _use_cache=False)

    assert "<@1234567890484567>" in result
    assert "是不是" not in result


def test_mention_only_message_forwards_verbatim(monkeypatch):
    mock_translate = Mock(return_value="should not be called")
    monkeypatch.setattr(translator, "_translate_with_fallback", mock_translate)

    result = translator.translate_text("<@1234567890484567>", "en", "zh-TW", _use_cache=False)

    assert result == "<@1234567890484567>"
    mock_translate.assert_not_called()


def test_role_and_channel_mentions_protected(monkeypatch):
    monkeypatch.setattr(translator, "_translate_with_fallback", Mock(return_value="translated"))
    text = "<@&1234567890484567> and <#1234567890484567> hello"
    subs = {"484": "是不是"}

    result = translator.translate_text(text, "en", "zh-TW", substitutions=subs, _use_cache=False)

    assert "<@&1234567890484567>" in result
    assert "<#1234567890484567>" in result
    assert "是不是" not in result


def test_substitution_does_not_corrupt_custom_emoji_id(monkeypatch):
    """Same incident class for custom emoji: the "484" -> "是不是" rule turned
    <:crywatermelon:1588119484776980630> into <:crywatermelon:1588119是不是776980630>,
    which no longer matched the emoji regex, so the provider translated the
    mangled remains (fullwidth colons and all)."""
    provider = Mock(return_value="translated")
    monkeypatch.setattr(translator, "_translate_with_fallback", provider)
    emoji = "<:crywatermelon:1588119484776980630>"
    subs = {"484": "是不是"}

    result = translator.translate_text(f"{emoji} hello", "en", "zh-TW", substitutions=subs, _use_cache=False)

    assert emoji in result
    assert "是不是" not in result
    assert emoji not in provider.call_args.args[0]


def test_substitution_still_applies_around_custom_emoji(monkeypatch):
    provider = Mock(side_effect=lambda text, src, dest: text)
    monkeypatch.setattr(translator, "_translate_with_fallback", provider)
    emoji = "<a:wave:1234484>"

    result = translator.translate_text(
        f"484 {emoji} 484", "en", "zh-TW", substitutions={"484": "是不是"}, _use_cache=False
    )

    assert provider.call_args.args[0] == "是不是  是不是"
    assert result.endswith(emoji)


def test_emoji_only_message_with_matching_substitution_forwards_verbatim(monkeypatch):
    provider = Mock(return_value="should not be called")
    monkeypatch.setattr(translator, "_translate_with_fallback", provider)
    emoji = "<:crywatermelon:1588119484776980630>"

    result = translator.translate_text(emoji, "en", "zh-TW", substitutions={"484": "是不是"}, _use_cache=False)

    assert result == emoji
    provider.assert_not_called()


def _echo(monkeypatch):
    provider = Mock(side_effect=lambda text, src, dest: text)
    monkeypatch.setattr(translator, "_translate_with_fallback", provider)
    return provider


def test_substitution_does_not_corrupt_urls(monkeypatch):
    provider = _echo(monkeypatch)
    url = "https://example.com/p/14845?x=484"

    result = translator.translate_text(
        f"看這個 {url} 484", "auto", "en", substitutions={"484": "是不是"}, _use_cache=False
    )

    assert url in result
    assert "是不是" in provider.call_args.args[0], "text outside the URL is still substituted"


def test_ascii_substitution_matches_whole_numbers_and_words_only(monkeypatch):
    provider = _echo(monkeypatch)

    translator.translate_text(
        "1484 4845 484 gg egg GG", "auto", "en",
        substitutions={"484": "是不是", "gg": "good game"}, _use_cache=False,
    )

    assert provider.call_args.args[0] == "1484 4845 是不是 good game egg good game"


def test_ascii_substitution_still_matches_next_to_cjk(monkeypatch):
    provider = _echo(monkeypatch)

    translator.translate_text("你484嗎", "auto", "en", substitutions={"484": "是不是"}, _use_cache=False)

    assert provider.call_args.args[0] == "你是不是嗎"


def test_cjk_substitution_still_matches_as_substring(monkeypatch):
    provider = _echo(monkeypatch)

    translator.translate_text("今天北車見", "auto", "en", substitutions={"北車": "台北車站"}, _use_cache=False)

    assert provider.call_args.args[0] == "今天台北車站見"


def test_substitution_replacement_is_literal(monkeypatch):
    provider = _echo(monkeypatch)

    translator.translate_text("hi bro", "auto", "en", substitutions={"bro": r"\1 bro\n"}, _use_cache=False)

    assert provider.call_args.args[0] == r"hi \1 bro\n"

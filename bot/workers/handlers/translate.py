import json
import re
import urllib.request
from functools import cache
from urllib.parse import urlencode

import httpx

from bot.config import bot
from bot.utils.bot_utils import KeyedLock, LimitedDict, sync_to_async
from bot.utils.db_utils import save2db2
from bot.utils.log_utils import log, logger
from bot.utils.msg_utils import (
    chat_is_allowed,
    function_dict,
    get_user_info,
    user_is_admin,
    user_is_allowed,
    user_is_privileged,
)

# Languages py3langid can detect, from ISO 639
LANGUAGES = {
    "ace": "Achinese", "af": "Afrikaans", "am": "Amharic", "an": "Aragonese",
    "ar": "Arabic", "ary": "Moroccan Arabic", "arz": "Egyptian Arabic", "as": "Assamese",
    "az": "Azerbaijani", "ba": "Bashkir", "bcl": "Central Bikol", "be": "Belarusian",
    "bg": "Bulgarian", "bn": "Bangla", "br": "Breton", "bs": "Bosnian", "ca": "Catalan",
    "crh": "Crimean Tatar", "cs": "Czech", "cy": "Welsh", "da": "Danish", "de": "German",
    "dz": "Dzongkha", "el": "Greek", "en": "English", "eo": "Esperanto", "es": "Spanish",
    "et": "Estonian", "eu": "Basque", "ext": "Extremaduran", "fa": "Persian",
    "fi": "Finnish", "fo": "Faroese", "fr": "French", "fuv": "Nigerian Fulfulde",
    "fy": "Western Frisian", "ga": "Irish", "gcf": "Guadeloupean Creole",
    "gcr": "Guianese Creole", "gd": "Scottish Gaelic", "gl": "Galician",
    "gom": "Goan Konkani", "grc": "Ancient Greek", "gu": "Gujarati", "gug": "Guarani",
    "guw": "Gun", "ha": "Hausa", "hbo": "Ancient Hebrew", "he": "Hebrew", "hi": "Hindi",
    "hr": "Croatian", "ht": "Haitian Creole", "hu": "Hungarian", "hy": "Armenian",
    "id": "Indonesian", "ig": "Igbo", "is": "Icelandic", "it": "Italian", "ja": "Japanese",
    "jv": "Javanese", "ka": "Georgian", "kab": "Kabyle", "kik": "Kikuyu", "kk": "Kazakh",
    "km": "Khmer", "kn": "Kannada", "ko": "Korean", "ku": "Kurdish", "ky": "Kyrgyz",
    "la": "Latin", "lb": "Luxembourgish", "lg": "Ganda", "lij": "Ligurian",
    "ln": "Lingala", "lo": "Lao", "lt": "Lithuanian", "ltg": "Latgalian", "lv": "Latvian",
    "mg": "Malagasy", "mk": "Macedonian", "ml": "Malayalam", "mn": "Mongolian",
    "mr": "Marathi", "ms": "Malay", "mt": "Maltese", "my": "Burmese", "ne": "Nepali",
    "nl": "Dutch", "nn": "Norwegian Nynorsk", "no": "Norwegian", "nso": "Pedi",
    "oc": "Occitan", "om": "Oromo", "or": "Odia", "pa": "Punjabi", "pcm": "Nigerian Pidgin",
    "pl": "Polish", "ps": "Pashto", "pt": "Portuguese", "qu": "Quechua", "ro": "Romanian",
    "ru": "Russian", "rw": "Kinyarwanda", "sa": "Sanskrit", "sdh": "Southern Kurdish",
    "se": "Northern Sami", "si": "Sinhala", "sk": "Slovak", "sl": "Slovenian",
    "sn": "Shona", "so": "Somali", "sq": "Albanian", "sr": "Serbian",
    "st": "Southern Sotho", "sv": "Swedish", "sw": "Swahili", "ta": "Tamil",
    "te": "Telugu", "tg": "Tajik", "th": "Thai", "tk": "Turkmen", "tl": "Tagalog",
    "tr": "Turkish", "tt": "Tatar", "ug": "Uyghur", "uk": "Ukrainian", "ur": "Urdu",
    "uz": "Uzbek", "uzs": "Southern Uzbek", "vec": "Venetian", "vi": "Vietnamese",
    "vo": "Volapük", "wa": "Walloon", "wuu": "Wu Chinese", "xh": "Xhosa", "yo": "Yoruba",
    "yue": "Cantonese", "zh": "Chinese", "zu": "Zulu",
}  # fmt: skip
# Variants that count as their main language, so they aren't translated into it
FAMILY = {
    "ary": "ar",
    "arz": "ar",
    "hbo": "he",
    "grc": "el",
    "nn": "no",
    "sdh": "ku",
    "uzs": "uz",
    "wuu": "zh",
    "yue": "zh",
}
# Languages that can be translated into, with Google's code where it differs
TARGETS = {
    code: {"he": "iw", "jv": "jw", "zh": "zh-CN"}.get(code, code)
    for code in (
        "af am ar az be bg bn bs ca cs cy da de el en eo es et eu fa fi fr fy ga gd gl "
        "gu ha he hi hr ht hu hy id ig is it ja jv ka kk km kn ko ku ky la lb lg lo lt "
        "lv mg mk ml mn mr ms mt my ne nl no or pa pl ps pt qu ro ru rw sa si sk sl sn so "
        "sq sr st sv sw ta te tg th tk tl tr tt ug uk ur uz vi xh yo zh zu"
    ).split()
}
# Languages Google can translate from when told the source, by detected code.
# Google has no Nigerian Pidgin but reads it well as Krio, a close relative
SOURCES = {**TARGETS, "pcm": "kri"}

# Short or ambiguous messages ("ok", "lol") are left alone
MIN_LETTERS = 12
# A Chinese or Japanese character or a Korean syllable says about as much as a
# short word, so each counts as this many letters
WIDE_LETTER = 3
_wide = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]"
)
# A short sentence rarely scores higher than this even when its language is
# clear, so it also has to score this many times the next likeliest language
MIN_CONFIDENCE = 0.5
MIN_LEAD = 4
# Longest text sent to Google at once; longer parts go in pieces
MAX_CHARS = 5000
# Longer messages aren't translated
MAX_MESSAGE = 20000
GOOGLE_URL = "https://translate.googleapis.com/translate_a/single"
# The translate.google.com page's own API; used when GOOGLE_URL fails
WEB_URL = "https://translate.google.com/_/TranslateWebserverUi/data/batchexecute"
WEB_RPC = "MkEWBc"
WEB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://translate.google.com",
}
# Google's Japanese keyboard, which turns romaji into kana and kanji
IME_URL = "https://inputtools.google.com/request"

# The bot's translation reply to each recent message, by (chat, message id), so
# it can be updated when the message is edited
replies = LimitedDict(maxsize=256)
# An edit that comes in while the message is still being translated waits
reply_locks = KeyedLock()

# Start of the bot's translation replies
HEADER = "🌐 _Translated from "

_noise = re.compile(r"https?://\S+|www\.\S+|@\d+|```.*?```|[*_~`>]", re.S)
_mention = re.compile(r"@(\d{5,16})")
_quote = re.compile(r"(?m)^>(?=[^\s>])")

# Japanese in Latin letters (romaji): every word is made of Japanese syllables,
# and one is a common Japanese word, as plenty of Swahili, Indonesian and even
# English ("I hate you") is made of the same syllables
_macrons = str.maketrans({"ā": "aa", "ī": "ii", "ū": "uu", "ē": "ee", "ō": "ou"})
_word = re.compile(r"[^\W\d_]+(?:['-][^\W\d_]+)*")
_romaji_word = re.compile(
    r"(?:(?:([kgsztdhbpfjm])(?=\1)|t(?=ch))?"
    r"(?:sh|ch|ts|[kgnhbpmr]y|[kgsztdnhbpmrfjwy])?[aeiou]|n'?|-)+"
)
_japanese_word = re.compile(
    r"watashi|boku|ore|anata|kimi|kore|doko|desu|deshita|deshou|janai|\w*ma(su|shita|sen|shou)|"
    r"konnichiwa|konbanwa|ohayou?|arigatou?|sumimasen|gomen(nasai)?|daijou?bu|sugoi|"
    r"kawaii|nande|doushite|kudasai|onegai|sayou?nara|yoroshiku|oyasumi|ganbatte|"
    r"senpai|sensei|daisuki|shiteru|hontou?"
)
# The particles は and を, which Google's keyboard runs into the words
# around them
_particle = re.compile(r"(?<![\w'-])(wa|wo)(?![\w'-])")
_romaji_run = re.compile(r"[a-z'-]+(?:[ \t]+[a-z'-]+)*")


@cache
def identifier():
    from py3langid.langid import MODEL_FILE, LanguageIdentifier

    return LanguageIdentifier.from_model_file(MODEL_FILE, norm_probs=True)


def lang_code(name: str) -> str | None:
    """A language code from a code or an English name"""
    name = name.strip().casefold()
    if name in LANGUAGES:
        return name
    return next((c for c, n in LANGUAGES.items() if n.casefold() == name), None)


def family(code: str) -> str:
    return FAMILY.get(code, code)


def is_romaji(text: str) -> bool:
    words = _word.findall(_noise.sub(" ", text).casefold().translate(_macrons))
    return all(_romaji_word.fullmatch(w) for w in words) and any(
        _japanese_word.fullmatch(w) for w in words
    )


def _ime(text: str) -> str:
    params = {"text": text, "itc": "ja-t-i0-und", "num": 1}
    with urllib.request.urlopen(f"{IME_URL}?{urlencode(params)}", timeout=20) as resp:
        status, segments = json.loads(resp.read())
    if status != "SUCCESS":
        raise ValueError(f"Google's Japanese keyboard answered {status}")
    return "".join(segment[1][0] for segment in segments)


def romaji_to_japanese(text: str) -> str:
    """
    Romaji in Japanese script, which Google translates (romaji it gives back as
    it is). The words between particles go to Google's keyboard without spaces,
    as they'd be typed.
    """

    def convert(run: re.Match) -> str:
        return "".join(
            {"wa": "は", "wo": "を"}.get(part) or _ime(re.sub(r"[\s'-]", "", part))
            for part in _particle.split(run[0])
            if part.strip(" \t'-")
        )

    return _romaji_run.sub(convert, text.casefold().translate(_macrons))


def classify(text: str) -> str | None:
    """The text's language, or None when it's too short or unclear"""
    text = _noise.sub(" ", text)
    letters = sum(c.isalpha() for c in text)
    letters += (WIDE_LETTER - 1) * len(_wide.findall(text))
    if letters < MIN_LETTERS:
        return None
    # The language model only knows Japanese in Japanese script
    if is_romaji(text):
        return "ja"
    (lang, prob), (_, runner_up) = identifier().rank(text)[:2]
    if prob < MIN_CONFIDENCE or prob < MIN_LEAD * runner_up or lang not in LANGUAGES:
        return None
    return lang


def language_parts(text: str) -> list[tuple[str | None, str]]:
    """
    The text split into runs of lines in one language, as (language, text),
    so a message that's partly in the chat's language or mixes several only
    has its foreign parts translated. Lines too short to tell join the run
    they're in.
    """
    runs = []
    for line in text.splitlines():
        lang = classify(line)
        lang = lang and family(lang)
        if runs and (lang is None or runs[-1][0] in (None, lang)):
            runs[-1][0] = runs[-1][0] or lang
            runs[-1][1].append(line)
        else:
            runs.append([lang, [line]])
    # Each run is classified again as a whole, which is surer than its lines
    return [(classify("\n".join(lines)), "\n".join(lines)) for _, lines in runs]


def pieces(text: str) -> list[str]:
    """The text in pieces of up to MAX_CHARS, split between lines if it can be"""
    result = [""]
    for line in text.splitlines(keepends=True):
        while len(line) > MAX_CHARS:
            result += [line[:MAX_CHARS], ""]
            line = line[MAX_CHARS:]
        if len(result[-1]) + len(line) > MAX_CHARS:
            result.append("")
        result[-1] += line
    return [piece for piece in result if piece.strip()]


def _post_translate(text: str, target: str, source: str) -> list:
    params = {"client": "gtx", "sl": source, "tl": TARGETS[target], "dt": "t"}
    request = urllib.request.Request(
        f"{GOOGLE_URL}?{urlencode(params)}", data=urlencode({"q": text}).encode()
    )
    with urllib.request.urlopen(request, timeout=20) as resp:
        return json.loads(resp.read())


async def translate_web(text: str, target: str, source: str = "auto") -> str:
    """Translates through the translate.google.com page's API"""
    compact = {"separators": (",", ":")}
    request = json.dumps([[text, source, TARGETS[target], True], [None]], **compact)
    params = {
        "rpcids": WEB_RPC,
        "bl": "boq_translate-webserver_20201207.13_p0",
        "soc-app": 1,
        "soc-platform": 1,
        "soc-device": 1,
        "rt": "c",
    }
    data = {"f.req": json.dumps([[[WEB_RPC, request, None, "generic"]]], **compact)}
    async with httpx.AsyncClient(headers=WEB_HEADERS, timeout=20) as client:
        resp = await client.post(WEB_URL, params=params, data=data)
        resp.raise_for_status()
    # The reply is ")]}'" then a JSON chunk per line, the result as JSON in it
    for line in resp.text.splitlines():
        if not line.startswith("["):
            continue
        for entry in json.loads(line):
            if entry[:2] == ["wrb.fr", WEB_RPC] and entry[2]:
                result = json.loads(entry[2])[1][0][0]
                # Parts carry their own line breaks; some languages need spaces
                return (" " if result[3] else "").join(part[0] for part in result[5])
    raise ValueError("No translation in the reply")


async def translate(text: str, target: str, source: str = "auto") -> str:
    try:
        # urllib, not aiohttp or httpx: Google answers those with 429 here
        data = await sync_to_async(_post_translate, text, target, source)
        return "".join(part[0] for part in data[0] if part and part[0])
    except Exception as e:
        log(e=f"Google's gtx endpoint failed ({e}); using the web page API", debug=True)
        return await translate_web(text, target, source)


async def translate_long(text: str, target: str, source: str = "auto") -> str:
    """Translates text of any length, a piece at a time"""
    return "\n".join(
        [(await translate(p, target, source)).strip("\n") for p in pieces(text)]
    )


def same_text(a: str, b: str) -> bool:
    return " ".join(a.casefold().split()) == " ".join(b.casefold().split())


def _mentioned_jids(event) -> list[str]:
    """mentionedJID of the message being translated (text, caption or edit)"""
    jids = []
    for msg in (getattr(event, "media", None), getattr(event, "_ext_msg", None)):
        try:
            jids += msg.contextInfo.mentionedJID
        except Exception:
            pass
    return jids


def _mention_server(event, digits: str) -> str:
    """
    Server the mentioned id lives on, for building its JID: from its
    mentionedJID in the original message when we have it, else the chat's
    addressing (lid_address false means the id is a phone number)
    """
    for jid_ in _mentioned_jids(event):
        if (
            m := re.fullmatch(r"(\d+)(?::\d+)?@(lid|s\.whatsapp\.net)", jid_)
        ) and m.group(1) == digits:
            return m.group(2)
    return "lid" if event.lid_address else "s.whatsapp.net"


def _fallback_label(event, digits: str) -> str:
    """
    An unknown mention as shown in a translation: its id behind a word
    joiner, which renders the same but can't ping anyone. Phone numbers
    are redacted to their last three digits.
    """
    if _mention_server(event, digits) == "s.whatsapp.net" or not event.lid_address:
        return f"@\u2060•••{digits[-3:]}"
    return f"@\u2060{digits}"


async def _mention_label(event, digits: str, labels: dict[str, str]) -> str:
    """
    What a mention shows as in a translation: "@<name>", from their pushname
    (get_user_info folds in the name the bot has them saved under).
    """
    if digits not in labels:
        name = ""
        try:
            info = await get_user_info(digits, _mention_server(event, digits))
            name = info.PushName or info.FullName or ""
        except Exception:
            pass
        me = getattr(bot.client, "me", None)
        if not name and me and digits in (me.JID.User, me.LID.User):
            # The bot itself: its own pushname is the name to show
            name = me.PushName or getattr(bot, "author", "") or ""
        # No markdown or second @ in a name, and no leading digit run,
        # or "@name" would format something or ping a number instead
        name = " ".join("".join(c for c in name if c not in "*_~`@").split())
        labels[digits] = (
            _fallback_label(event, digits)
            if not name or name.isdigit() or re.match(r"\d{5,}", name)
            else f"@{name}"
        )
    return labels[digits]


def _with_labels(event, text: str, labels: dict[str, str]) -> str:
    """text with each @mention swapped for its label, as in a translation"""
    return _mention.sub(
        lambda m: labels.get(m.group(1), _fallback_label(event, m.group(1))), text
    )


async def _translate_part(
    event, text: str, target: str, labels: dict[str, str], source: str = "auto"
) -> str:
    """
    Translate text around its @mentions, which are shown by name; the ids
    themselves never go to Google, so they can't be mangled or leaked there
    """
    out = []
    for pos, piece in enumerate(_mention.split(text)):
        if pos % 2:
            out.append(await _mention_label(event, piece, labels))
        elif not piece.strip():
            out.append(piece)
        else:
            lead = piece[: len(piece) - len(piece.lstrip())]
            trail = piece[len(piece.rstrip()) :]
            core = (await translate_long(piece.strip(), target, source)).strip()
            out.append(f"{lead}{core}{trail}")
    return "".join(out)


async def translation_for(event, text: str | None) -> str | None:
    """The translation reply for a message's text, or None when there's none"""
    settings = bot.group_dict.get(event.chat.id, {}).get("auto_translate")
    if not settings or not text or len(text) > MAX_MESSAGE:
        return
    if text.split()[0] in function_dict:
        return
    user = event.from_user.id
    if not user_is_privileged(user):
        if not (chat_is_allowed(event) and user_is_allowed(user)):
            return
    target, ignore = settings["lang"], settings.get("ignore", [])
    langs, translations, labels = [], [], {}
    for lang, part in await sync_to_async(language_parts, text):
        if not lang or family(lang) == target or family(lang) in ignore:
            continue
        try:
            if family(lang) == "ja" and is_romaji(part):
                source_text = await sync_to_async(romaji_to_japanese, part)
                translated = await _translate_part(
                    event, source_text, target, labels, "ja"
                )
            else:
                source_text = part
                translated = await _translate_part(event, source_text, target, labels)
                # Google's own guess can be the target language (Pidgin full of
                # English words), so it's asked again with the language found
                # here
                source = SOURCES.get(family(lang))
                if source and same_text(
                    translated, _with_labels(event, source_text, labels)
                ):
                    translated = await _translate_part(
                        event, source_text, target, labels, source
                    )
        except Exception:
            # Not worth a log chat message for every message
            return log(Exception, warning=True)
        # Unchanged text means Google saw it as the target language already
        if not translated or same_text(
            translated, _with_labels(event, source_text, labels)
        ):
            continue
        if LANGUAGES[lang] not in langs:
            langs.append(LANGUAGES[lang])
        translations.append(translated.strip())
    if not translations:
        return
    # Mentions already show as @names (see _translate_part), which can't
    # ping; WhatsApp quotes ("> "), which Google sometimes runs into the
    # text, stay quotes
    translated = _quote.sub("> ", "\n\n".join(translations))
    names = ", ".join(langs[:-1]) + (" and " if len(langs) > 1 else "") + langs[-1]
    return f"{HEADER}{names}:_\n{translated}"


async def auto_translate(event, _, client):
    """
    Automatic handler (not a command): replies with a translation when a message
    isn't in the chat's language (see autotranslate), the bot owner's own
    messages included. When the message is edited, the translation is updated,
    or removed if it's no longer needed.
    """
    try:
        text = event.text or event.caption
        # Never a translation of a translation
        if text and text.startswith(HEADER):
            return
        key = (event.chat.id, event.edited_id if event.is_edit else event.id)
        async with reply_locks(key):
            old = replies.get(key)
            reply = await translation_for(event, text)
            if old and reply:
                try:
                    return await old.edit(reply)
                except Exception:
                    log(Exception, warning=True)
            elif old:
                # Edited into the chat's language, a command or too little text
                replies.pop(key, None)
                return await old.delete()
            if reply:
                replies[key] = await event.reply(reply)
    except Exception:
        await logger(Exception)


async def autotranslate(event, args, client):
    """
    Translates messages that aren't in the chat's language.
    In groups only the owner, sudoers and admins can change it. In PM, anyone the
    bot answers there can (with IGNORE_PM on, only the owner and sudoers).
    With no arguments, shows the current setting.

    Usage:
        autotranslate <language> [-i <language> ...] - Translate into the language
        autotranslate off - Stop translating
    Arguments:
        language: a code or English name, e.g. en or english
        -i <language> ... : [Optional] languages to leave untranslated (e.g. pcm for
            Nigerian Pidgin); -i none clears the list. Left out, the list is kept.
    Messages shorter than about two words, or whose language is unclear, aren't translated.
    """
    user = event.from_user.id
    if not user_is_privileged(user):
        if not chat_is_allowed(event):
            return
        if not user_is_allowed(user):
            return await event.react("⛔")
    try:
        gc_dict = bot.group_dict.setdefault(event.chat.id, {})
        settings = gc_dict.get("auto_translate")
        if not args:
            if not settings:
                return await event.reply("*Auto translation is off in this chat.*")
            ignore = ", ".join(LANGUAGES[c] for c in settings.get("ignore", []))
            return await event.reply(
                f"*Translating into {LANGUAGES[settings['lang']]}.*"
                + (f"\n*Left untranslated:* {ignore}" if ignore else "")
            )
        if event.chat.is_group and not user_is_privileged(user):
            group_info = await client.get_group_info(event.chat.jid)
            if not user_is_admin(user, group_info.Participants):
                return await event.react("🚫")
        if args.strip().casefold() == "off":
            gc_dict.pop("auto_translate", None)
            await save2db2(bot.group_dict, "groups")
            return await event.reply("*Auto translation is now off.*")
        words = args.split()
        ignore_words = None
        if "-i" in words:
            at = words.index("-i")
            words, ignore_words = words[:at], words[at + 1 :]
        target = lang_code(" ".join(words))
        if target not in TARGETS:
            return await event.reply(
                f"*Can't translate into:* {' '.join(words) or '?'}\n"
                f"Use a language code or English name, e.g. en, english, fr, yoruba."
            )
        ignore = (settings or {}).get("ignore", [])
        if ignore_words is not None:
            names = [w for w in re.split(r"[,\s]+", " ".join(ignore_words)) if w]
            if [n.casefold() for n in names] == ["none"]:
                ignore = []
            else:
                codes = [lang_code(n) for n in names]
                if None in codes or not codes:
                    unknown = [n for n, c in zip(names, codes) if not c] or ["?"]
                    return await event.reply(
                        f"*Unknown language(s):* {', '.join(unknown)}\n"
                        "Use codes for names with spaces, e.g. pcm for Nigerian Pidgin."
                    )
                ignore = list(dict.fromkeys(family(c) for c in codes))
        gc_dict["auto_translate"] = {"lang": target, "ignore": ignore}
        await save2db2(bot.group_dict, "groups")
        skipped = ", ".join(LANGUAGES[c] for c in ignore)
        await event.reply(
            f"*Messages in other languages will be translated into {LANGUAGES[target]}.*"
            + (f"\n*Left untranslated:* {skipped}" if skipped else "")
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")

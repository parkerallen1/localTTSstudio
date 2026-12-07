"""
Speech check — does a take say what its paragraph says?

The runaway check in main.py catches takes that are far too long. This catches
the rest of what goes wrong in generation: garbled or repeated words, skipped
phrases, an HTML entity read aloud. The take is transcribed (Whisper, through
mlx_worker.py) and the transcript is compared word by word with the text.

Pure text functions, no dependencies, so the app (main.py), the worker's venv
and audit_speech.py can all use it. Whisper never matches a reading exactly —
"17" vs "seventeen", "2 Corinthians" vs "Second Corinthians", dropped
punctuation — so both sides are normalized first, and the thresholds were set
against the backfill's own narration (see audit_speech.py).
"""
import difflib
import html
import re
import unicodedata

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
         "fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
_ORDINAL = {"1": "first", "2": "second", "3": "third"}
# Books read with an ordinal: "2 Corinthians" is "Second Corinthians".
_BOOKS = r"(?:samuel|kings|chronicles|corinthians|thessalonians|timothy|peter|john)"
_ENTITY_RE = re.compile(r"&#?\w+;")
# An outline marker opening a paragraph: "A. Valuing God's love", "2) In what…".
_MARKER_RE = re.compile(r"^\s*(?:[A-Za-z]|\d{1,2})[.)]\s+(?=\S)")


def _spell(n):
    """An integer as words, the way it'd be read: 1999 -> nineteen ninety nine."""
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    if n < 1000:
        return _ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + _spell(n % 100))
    if 1100 <= n < 10000 and n % 100 != 0 and not 2000 <= n < 2010:
        return _spell(n // 100) + " " + _spell(n % 100)          # years
    if n < 1_000_000:
        return _spell(n // 1000) + " thousand" + ("" if n % 1000 == 0 else " " + _spell(n % 1000))
    return " ".join(_ONES[int(d)] for d in str(n))


def words(text):
    """Normalized words: lowercase, no punctuation or apostrophes, numbers
    spelled out, a leading book number read as an ordinal ("2 Corinthians")."""
    t = unicodedata.normalize("NFKC", html.unescape(text or ""))
    # A hashtag is read as its words: "#ChemistryLabFire" -> "chemistry lab fire".
    t = re.sub(r"#([A-Za-z]\w*)", lambda m: re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", m.group(1)), t)
    t = t.lower().replace("’", "'").replace("&", " and ")
    # "Priority + conversation = connection" is read with the words (Reimagining Jesus, 2026-12-06).
    t = re.sub(r"(?<=\s)\+(?=\s)", " plus ", t)
    t = re.sub(r"(?<=\s)=(?=\s)", " equals ", t)
    # Whisper writes "you're" for "you are" and back: compare the long forms.
    t = re.sub(r"\b(can|won)'t\b", lambda m: {"can": "can not", "won": "will not"}[m.group(1)], t)
    t = re.sub(r"\bcannot\b", "can not", t)
    t = re.sub(r"n't\b", " not", t)
    t = re.sub(r"'re\b", " are", t)
    t = re.sub(r"'ve\b", " have", t)
    t = re.sub(r"'ll\b", " will", t)
    t = re.sub(r"\bi'm\b", "i am", t)
    t = re.sub(r"\b([123]) (?=" + _BOOKS + r"\b)", lambda m: _ORDINAL[m.group(1)] + " ", t)
    t = re.sub(r"\b(i{1,3}) (?=" + _BOOKS + r"\b)", lambda m: ("first", "second", "third")[len(m.group(1)) - 1] + " ", t)
    t = re.sub(r"(\d),(\d{3})", r"\1\2", t)
    t = re.sub(r"(\d)\s*[-\u2013]\s*(\d)", r"\1 through \2", t)      # "3-4" is read "3 through 4"
    t = re.sub(r"#\s*(\d)", r"number \1", t)
    t = re.sub(r"\b([a-z])\.(?=[a-z]\b)", r"\1", t)                     # "g.w." = "gw"
    t = re.sub(r"\d+", lambda m: " " + _spell(int(m.group())) + " ", t)
    t = t.replace("'", "")
    return re.findall(r"[a-z]+", t)


def compare(expected_text, heard_text):
    """How far the transcript is from the text. `missing` and `extra` are
    unmatched words as a fraction of the text's length; `error` is their sum
    (a word error rate, roughly). `longest_extra` is the longest run of words
    heard that aren't in the text — babble shows up there first."""
    exp, got = words(expected_text), words(heard_text)
    total = len(exp)                    # with the marker: MIN_WORDS still applies to the line
    marker = _MARKER_RE.match(expected_text or "")
    if marker:
        # Whisper drops a leading "A." / "2)" or hears it as "uh", "see", "to",
        # "for" — on a four-word heading that alone reads as a 50% error. Leave
        # the marker out, and the one short word it was heard as, if any.
        exp = exp[len(words(marker.group())):]
        if exp and len(got) > 1 and got[0] != exp[0] and len(got[0]) <= 4 and got[1] == exp[0]:
            got = got[1:]
    n = max(1, len(exp))
    sm = difflib.SequenceMatcher(None, exp, got, autojunk=False)
    matched = sum(b.size for b in sm.get_matching_blocks())
    longest_extra = max((j2 - j1 for op, _i1, _i2, j1, j2 in sm.get_opcodes()
                         if op in ("insert", "replace")), default=0)
    missing, extra = (len(exp) - matched) / n, (len(got) - matched) / n
    # An HTML entity read aloud ("Don&#8217;t" -> "Don 8217 t"): short, so it
    # barely moves the error, but it's always wrong. Hear for its number.
    heard_joined = " " + " ".join(got) + " "
    entity_read = False
    for m in _ENTITY_RE.finditer(expected_text or ""):
        num = m.group().strip("&#;")
        if not num.isdigit():
            continue
        n = int(num)
        readings = {_spell(n), _spell(n // 1000) + " thousand " + _spell(n % 1000) if n >= 1000 else _spell(n)}
        if num in (heard_text or "") or any(f" {r} " in heard_joined for r in readings):
            entity_read = True
    return {"words": total, "heard_words": len(got), "missing": round(missing, 3),
            "extra": round(extra, 3), "error": round(missing + extra, 3),
            "longest_extra": longest_extra, "entity_read": entity_read}


# Thresholds — calibrated in audit_speech.py against the backfill's narration.
MAX_ERROR = 0.4
MAX_EXTRA_RUN = 8
MIN_WORDS = 4      # shorter than this, Whisper's guesses swamp the signal


def is_bad(result):
    """Whether a compare() result means the take doesn't say its text."""
    if result.get("entity_read"):
        return True
    if result["words"] < MIN_WORDS:
        return False
    return result["error"] > MAX_ERROR or result["longest_extra"] > MAX_EXTRA_RUN

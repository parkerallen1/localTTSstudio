"""
WordPress backfill — narrate existing posts that have no audio of their own.

The Google Doc watcher narrates new devotionals as they're written. This does
the back catalogue: it walks the published posts in the configured categories
(Devotionals, Quick Quiet Times) that have no narration of their own, newest
first, and for each one

  1. reads the post's block content from WordPress and turns it into the
     Markdown the importer takes (headings, paragraphs, lists, scripture
     quotes; images, embeds, pull quotes, buttons and the like are left out;
     each <h2> becomes a chapter; a quote's Bible reference is read before
     the passage, though the site shows it after),
  2. imports it into TTS Studio, which generates every paragraph,
  3. publishes the result exactly as the watcher does — upload, the ACF
     fields, the FileBird folder, the publish log (so it shows on the
     Published page) — but only if the post STILL has no narration of its
     own at the moment of writing.

One post at a time, and never while anything else is generating: a Google Doc
always goes first. No emails — there would be hundreds; check the Published
page, and this script's log for anything skipped or failed.

"limit" caps how many posts it publishes in total (the state file keeps
count), which is how a trial run works: set it to 3, listen, raise it.

Config — the "backfill" block of doc_watcher.json (the "wordpress" block
supplies the SSH and field settings):
    "backfill": {
      "enabled": true,
      "categories": ["Devotionals", "Quick Quiet Times"],
      "limit": 3,
      "stop_at_headings": ["Next step"],  // narration ends at the first heading
                                          // starting with one of these
      "skip_sections": ["View all studies"], // these sections are left out;
                                             // narration resumes at the next heading
      "restart_app_every": 1,                // restart the app after this many posts
      "restart_app_command": "launchctl kickstart -k gui/501/com.localtts.server"
    }

Why restart the app: its memory grows with every generation (it reached an
84 GB footprint, mostly swap, after 25 posts on a 16 GB mini) even though it
empties the GPU cache after each paragraph. A restart between posts — only
when nothing is generating — keeps it flat, for one model reload (~30s) per
~35-minute post.

Retries: WP Engine's SSH host drops out for half an hour at a time (it did
2026-09-23 22:10-22:40), so failures are retried spaced out, and the backfill
works on other posts in between rather than waiting:
  - reading or importing a post: after 5, 15 and 45 minutes, then "failed";
  - uploading a finished narration: the post goes to "upload_pending" and the
    upload alone is retried between posts, after 5, 15, 45, 120, 240 and 480
    minutes (~15 hours) — the narration is kept, never regenerated.

Re-narration (the "renarrate" block of the backfill config): when a narrated
post's text changes, WordPress (ds-backend's ds-tts-sync.php) puts it on a
queue in Firestore; this lists that queue every few minutes, and once a post
has gone QUIET minutes without another save it narrates it again — ahead of
the back catalogue — and swaps the new audio in (the old file stays in the
media library). "Changed" is decided here, exactly: the post is converted to
the text it's read from and compared with the hash stored when it was last
narrated (_tts_text_hash), so an edit that only touched images or formatting
just updates the stored hashes. Only the edited paragraphs are generated:
the rest keep their audio from the narration being replaced (the project
its attachment names), unless the voice settings changed since, or most of
the post did. A `--renarrate` by hand narrates the whole post, even unchanged;
with `--if-changed` it's treated like a save in the editor instead.
    "renarrate": {
      "enabled": true,
      "queue_url": "https://us-west2-dspirituality-461ee.cloudfunctions.net/ttsQueue",
      "queue_key": "<TTS_WORKER_KEY>",
      "quiet_minutes": 10
    }
An hourly sweep of the narrated posts backs the queue up: it stamps a baseline
on narrations that have none yet (older ones, the Doc watcher's, uploads by
hand — assuming they match the post as it is), and picks up any post whose
content no longer matches its narration but whose queue request was lost.

Run:  python wp_backfill.py            (loop; launchd keeps it running)
      python wp_backfill.py --status   (what's done, skipped, failed)
      python wp_backfill.py --text ID  (print the text a post WOULD be read as)
      python wp_backfill.py --renarrate ID [--renarrate ID ...] [--if-changed]
"""
import argparse
import hashlib
import html
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from html.parser import HTMLParser

import requests

import doc_watcher
from doc_watcher import Watcher, _append_publish_log, _audio_filename, load_json, log
from wp_publisher import WordPressError, WordPressSkip

STATE_FILE = os.path.join(doc_watcher.DEFAULT_DIR, "wp_backfill_state.json")
# Post ids from `--renarrate`, waiting for the running backfill to pick them up.
# A file of its own because the backfill owns STATE_FILE and rewrites it.
RENARRATE_REQUESTS = os.path.join(doc_watcher.DEFAULT_DIR, "wp_backfill_renarrate.json")
POLL_SECONDS = 60
# Re-read the candidate list at most this often — each read is a ~25s wp-cli
# call, and the back catalogue doesn't change minute to minute.
CANDIDATE_TTL = 3600
# Minutes to wait before each retry of reading/importing a post; one more
# failure after the last delay gives up (so MAX_ATTEMPTS tries in all).
RETRY_DELAYS = (5, 15, 45)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
# Minutes before each retry of a failed upload. Longer, because the expensive
# part (the narration) is already done and waiting in the app.
UPLOAD_RETRY_DELAYS = (5, 15, 45, 120, 240, 480)
_TERMINAL = ("published", "skipped", "failed")
UPLOAD_PENDING = "upload_pending"
# A post narrated only by re-narration (never by the backfill itself); not
# counted against backfill.limit.
RENARRATED = "renarrated"
# How often to list the re-narration queue, and to sweep the narrated posts.
QUEUE_POLL = 300
SWEEP_TTL = 3600
# After a failure reading a queued post, wait this long before trying it again
# (the entry stays on the queue meanwhile).
RENARRATE_BACKOFF = 15 * 60
# More posts than this whose read-aloud TEXT changed without a queue request,
# in one sweep, looks like a bulk change (a plugin, a search-and-replace), not
# editing: queue none, say so. Markup-only drift doesn't count — on 2026-09-25
# something rewrote 14 posts' HTML without touching their text, and counting
# those blocked a real edit among them for three days.
MAX_DRIFT = 10
# Fewer words than this after conversion means the post is mostly embeds (a
# video or podcast page) — nothing worth narrating.
MIN_WORDS = 150


# ---- Post HTML -> Markdown -------------------------------------------------

# Whole blocks that are never read aloud. Stripped by their block comments
# before parsing: images, media, embeds, pull quotes (they repeat a line from
# the body), buttons, tables, custom HTML, shortcodes, tables of contents and
# related-post lists. Self-closing blocks (<!-- wp:x /-->) carry no text.
_SKIP_BLOCKS = (
    r"html|shortcode|pullquote|embed|gallery|image|video|audio|file|"
    r"buttons|button|table|spacer|separator|media-text|"
    r"canvas/[a-z0-9-]+|core-embed/[a-z0-9-]+"
)
_BLOCK_RE = re.compile(
    r"<!--\s*wp:(" + _SKIP_BLOCKS + r")(?:\s[^>]*?)?-->.*?<!--\s*/wp:\1\s*-->", re.S)
# A cover block is a picture banner. In Quick Quiet Times its heading is the
# section's h2 ("post-cover-heading"): that's read. Its other text is a pull
# quote repeating the body (Devotionals, Articles): that's not. So a cover
# keeps only its headings; the image and everything else in it go.
_COVER_RE = re.compile(r"<!--\s*wp:cover\b.*?<!--\s*/wp:cover\s*-->", re.S)
_HEADING_RE = re.compile(r"<(h[1-6])\b[^>]*>.*?</\1>", re.S | re.I)


def _cover_headings(content):
    return _COVER_RE.sub(
        lambda m: "\n".join(h.group(0) for h in _HEADING_RE.finditer(m.group(0))), content)
# The "Humor break!" pattern (reusable block 10015189, in 64 narrated QQTs)
# keeps its joke in a wp:html paragraph, so it was cut with every other html
# block and only the heading got read. Inside that pattern the html block's
# text is read; html blocks everywhere else (scripts, players, notes) aren't.
_HUMOR_RE = re.compile(
    r"<!--\s*wp:group\s[^>]*?(?:\"name\":\"Humor break|core/block/10015189)[^>]*-->.*?<!--\s*/wp:group\s*-->",
    re.S | re.I)
_HTML_BLOCK_RE = re.compile(r"<!--\s*wp:html\b(?:\s[^>]*?)?-->(.*?)<!--\s*/wp:html\s*-->", re.S)


def _humor_breaks(content):
    return _HUMOR_RE.sub(lambda m: _HTML_BLOCK_RE.sub(lambda h: h.group(1), m.group(0)), content)


# Other html blocks that are only text the reader sees: older QQTs' humor
# breaks (a plain group, not the pattern; 23 jokes unread), emoji step lists,
# sign-offs (2026-12-06 audit). Read if every tag is text markup; not if it
# has any other tag (scripts, players, forms, embeds) or is a download/print
# promo. The website is the ground truth for what's read.
_HTML_TEXT_TAGS = {"p", "br", "strong", "b", "em", "i", "u", "span", "ul", "ol", "li", "div", "a",
              "sup", "sub", "mark", "small", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "cite"}
_TAG_NAME_RE = re.compile(r"</?\s*([a-zA-Z][a-zA-Z0-9]*)")
_PROMO_RE = re.compile(r"\.pdf\b|\bdownload\b|\bprintable\b|\bprint\b", re.I)


def _text_html_blocks(content):
    def keep(m):
        inner = m.group(1)
        tags = {t.lower() for t in _TAG_NAME_RE.findall(inner)}
        if tags - _HTML_TEXT_TAGS or _PROMO_RE.search(inner):
            return m.group(0)
        return inner
    return _HTML_BLOCK_RE.sub(keep, content)


# Anything a leftover [shortcode] would add is noise to a listener. Only a
# known builder/plugin name, a name_with_underscore, or a name with attr=
# counts: the loose "[any words]" form also ate Amplified Bible insertions
# ("[the one who believes]": 540 in 127 narrated posts, 2026-11-26 audit) and
# labels like "[Humor Break]". This changes the text hash of those posts, so
# their next save (or --renarrate --if-changed) narrates just the new lines.
_SHORTCODE_RE = re.compile(
    r"\[/?(?:(?:fusion|avada|awb|ds|sticky|gravityform|wpcode|icon|caption|audio|video|embed|"
    r"playlist|gallery|rank_math|toc)\b[^\]]*"           # known builders/plugins
    r"|[a-z][a-z0-9-]*_[a-z0-9_-]*(?:\s[^\]]*)?"              # name_with_underscore
    r"|[a-z][a-z0-9_-]*\s+[a-z_-]+\s*=[^\]]*)\]", re.I)       # name attr=...

# A Bible reference on its own: "Psalm 63:1-3 NIV", "Matthew 7:3–5 AMP",
# "Genesis 32:24,28 NIV", "— Luke 11:34 Voice", "Isaiah 38:17 - The Voice",
# "I Timothy 1:5 MSG", "Hebrews 7:24-25 NIV (1984)". The shapes come from the
# site's 7,131 quote-block citations (2026-10-05); this matches 98% of the
# English ones. A translation name must start with a capital or a digit, so
# "Psalm 23 reminds us..." is a sentence, not a reference.
_BIBLE_BOOKS = (
    "Genesis|Exodus|Leviticus|Numbers|Deuteronomy|Joshua|Judges|Ruth|Samuel|Kings|"
    "Chronicles|Ezra|Nehemiah|Esther|Job|Psalms?|Proverbs|Ecclesiastes|Song of Solomon|"
    "Song of Songs|Isaiah|Jeremiah|Lamentations|Ezekiel|Daniel|Hosea|Joel|Amos|Obadiah|"
    "Jonah|Micah|Nahum|Habakkuk|Zephaniah|Haggai|Zechariah|Malachi|Matthew|Mark|Luke|"
    "John|Acts|Romans|Corinthians|Galatians|Ephesians|Philippians|Colossians|"
    "Thessalonians|Timothy|Titus|Philemon|Hebrews|James|Peter|Jude|Revelation|"
    # common abbreviations
    "Gen|Exod|Lev|Deut|Josh|Judg|Sam|Chron|Neh|Prov|Eccl|Isa|Jer|Lam|Ezek|Dan|Matt|"
    "Rom|Cor|Gal|Eph|Phil|Col|Thess|Tim|Heb|Pet|Rev")
_SCRIPTURE_REF = re.compile(
    r"^[\s\u2014\u2013~(-]*"
    r"(?:(?:[1-3]|I{1,3}|First|Second|Third)\s*)?(?i:" + _BIBLE_BOOKS + r")\.?"
    r"\s*\d+(?:\s*[:.]\s*\d+[a-z]?)?"                                       # 3:16, 3.18
    r"(?:\s*(?:[-\u2013\u2014,;]|and)\s*\d+(?:\s*[:.]\s*\d+)?[a-z]?)*"      # 7:3–5, 24,28, 6 and 8-9
    r"(?:\s*[-\u2013\u2014,]?\s*\(?[A-Z0-9][\w'\u2019-]*\)?,?){0,6}"        # NIV, The Voice, (1984)
    r"[\s.)\u2013\u2014-]*$")
# Direction marks, zero-width spaces and byte-order marks pasted in from other
# apps ("\u202dJames\u202c \u202d1\u202c:...").
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_QUOTE_BLOCK_RE = re.compile(r"<!--\s*wp:quote\b.*?<!--\s*/wp:quote\s*-->", re.S)
_CITE_RE = re.compile(r"<cite\b[^>]*>(.*?)</cite>", re.S)
_P_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S)
_BLOCKQUOTE_OPEN_RE = re.compile(r"<blockquote\b[^>]*>")


def is_scripture_reference(html):
    """True if this bit of HTML is nothing but a Bible reference."""
    text = re.sub(r"<[^>]+>", " ", html or "").replace("&nbsp;", " ").replace("\xa0", " ")
    text = _INVISIBLE_RE.sub("", text)
    return bool(_SCRIPTURE_REF.match(re.sub(r"\s+", " ", text).strip()))


def scripture_reference_first(content):
    """Read each quote block's Bible reference before the passage (the site
    shows it under the quote): the reference is taken out of its citation and
    put at the start of the passage's first paragraph, so the two always land
    in the same narrated chunk ("John 10:10 NIV The thief comes...", which
    Bible-mode cleanup reads as "John 10, verse 10, New International Version.
    The thief comes..."). On its own line it could merge into the paragraph
    before the quote instead, with the pause between it and the verse.

    The citation is the block's <cite>, or, when there is none, a last
    paragraph that is only a reference. A citation that isn't a Bible
    reference (a person, a book) stays after its quote, and a passage spread
    over several paragraphs gets its reference at the start of the first."""
    def move(match):
        block = match.group(0)
        if not _BLOCKQUOTE_OPEN_RE.search(block):
            return block
        cite = _CITE_RE.search(block)
        if cite:
            if not is_scripture_reference(cite.group(1)):
                return block
            ref = cite
        else:
            paras = list(_P_RE.finditer(block))
            if len(paras) < 2 or not is_scripture_reference(paras[-1].group(1)):
                return block
            ref = paras[-1]
        text = _INVISIBLE_RE.sub("", re.sub(r"<[^>]+>", " ", ref.group(1)).replace("&nbsp;", " ").replace("\xa0", " "))
        text = re.sub(r"\s+", " ", text).strip().lstrip("\u2014\u2013-~( ")   # "— Luke 15:11", "(John 3:16)"
        if text.endswith(")") and text.count(")") > text.count("("):
            text = text[:-1].rstrip()
        block = block[:ref.start()] + block[ref.end():]
        first = _P_RE.search(block)
        if first:
            at = first.start(1)
            return block[:at] + text + " " + block[at:]
        opening = _BLOCKQUOTE_OPEN_RE.search(block)
        return block[:opening.end()] + f"<p>{text}</p>" + block[opening.end():]
    return _QUOTE_BLOCK_RE.sub(move, content or "")

# A fill-in blank ("I am giving this fear to God: ________") is something to
# write on, not read: the voice says a row of underscores as nonsense
# ("Capasso, capasso, capasso... rock", Power Over Panic, 2026-12-08). Three
# or more underscores, spaced or not, count. One that ends the line (maybe
# before a closing quote or stop) is dropped; one mid-sentence is read as the
# word "blank" ("give up about blank, but I trust your timing").
_BLANK_RE = re.compile(r"\s*_(?:\s*_){2,}\s*")
_LINE_END_RE = re.compile(r"[\s.,;:!?\"'\u201d\u2019)]*$")


def _blank(m):
    if _LINE_END_RE.fullmatch(m.string[m.end():]):
        return ""
    nxt = m.string[m.end():m.end() + 1]
    return " blank" + ("" if nxt in ".,;:!?\"'\u201d\u2019)" else " ")

_SKIP_TAGS = {"figure", "img", "iframe", "script", "style", "svg", "noscript",
              "button", "table", "form", "video", "audio", "object", "select",
              "textarea"}
_TEXT_TAGS = {"p", "li", "cite", "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd"}


class _Narration(HTMLParser):
    def __init__(self, stop_prefixes, skip_prefixes=()):
        super().__init__(convert_charrefs=True)
        self.lines = []
        self.stop_prefixes = [p.casefold() for p in stop_prefixes]
        self.skip_prefixes = [p.casefold() for p in skip_prefixes]
        self.stopped = False
        self._skipping_level = None   # inside a skipped section under this heading level
        self._skip = 0          # depth inside a tag we don't read
        self._stack = []        # open text tags
        self._buf = []

    def _flush(self):
        text = "".join(self._buf).replace("\xa0", " ")
        text = re.sub(r"\s+", " ", _BLANK_RE.sub(_blank, text)).strip()
        self._buf = []
        if not text or not self._stack or self.stopped:
            return
        tag = self._stack[-1]
        if tag[0] == "h" and tag[1:].isdigit():
            level, key = int(tag[1:]), text.casefold()
            if self._skipping_level is not None and level <= self._skipping_level:
                self._skipping_level = None       # the skipped section has ended
            if any(key.startswith(p) for p in self.stop_prefixes):
                self.stopped = True     # e.g. "Next steps": links, not narration
                return
            if any(key.startswith(p) for p in self.skip_prefixes):
                self._skipping_level = level      # e.g. a series' table of links
                return
            if self._skipping_level is not None:
                return
            self.lines.append("#" * level + " " + text)
            return
        if self._skipping_level is not None:
            return
        if tag == "li":
            self.lines.append("- " + text)
        else:
            self.lines.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            if tag != "img":            # void element: no end tag to balance
                self._skip += 1
            return
        if self._skip:
            return
        if tag in _TEXT_TAGS:
            self._flush()               # text before a nested list item
            self._stack.append(tag)
        elif tag == "br":
            self._buf.append(" ")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag in _TEXT_TAGS and self._stack:
            self._flush()
            if tag in self._stack:
                while self._stack and self._stack.pop() != tag:
                    pass

    def handle_data(self, data):
        if not self._skip and self._stack:
            self._buf.append(data)


# Posts from before the block editor (the Avada/Fusion builder, 2017-2020) keep
# their text bare inside [fusion_text] shortcodes, without <p> tags: WordPress
# adds those when it renders the page (wpautop). The parser reads only tagged
# text, so 14 narrated posts lost 40-80% of what the site shows (2026-12-06).
# For content without blocks: shortcodes become paragraph breaks, and text not
# inside a text tag is wrapped in <p>, one per blank-line-separated chunk.
_AUTOP_BLOCK_RE = re.compile(
    r"(</?(?:p|h[1-6]|ul|ol|li|blockquote|div|figure|table|cite|pre|dl|dt|dd|section)\b[^>]*>)", re.I)
_AUTOP_OPEN_RE = re.compile(r"<(p|h[1-6]|li|cite|dt|dd|figure|table|pre)\b[^>]*>", re.I)
_AUTOP_CLOSE_RE = re.compile(r"</(p|h[1-6]|li|cite|dt|dd|figure|table|pre)\s*>", re.I)


def _autop(content):
    if "<!-- wp:" in content:
        return content
    # Builder boxes that hold code or media, not text: [fusion_code] is base64
    # (a script, a GIF tag), [fusion_imageframe] wraps an image URL. Dropped whole.
    text = re.sub(r"\[(fusion_(?:code|imageframe|image|images|gallery|youtube|vimeo|video|audio|"
                  r"map|slider|button|modal|lightbox|fontawesome|separator))\b[^\]]*\].*?\[/\1\]",
                  "\n\n", content, flags=re.S)
    text = _SHORTCODE_RE.sub("\n\n", text)
    text = re.sub(r"\[/?fusion_[^\]]*\]", "\n\n", text)
    text = _AUTOP_BLOCK_RE.sub(r"\n\n\1\n\n", text)
    out, depth = [], 0
    for chunk in re.split(r"\n\s*\n", text):
        c = chunk.strip()
        if not c:
            continue
        if depth == 0 and re.fullmatch(r"(?:https?://\S+|[A-Za-z0-9+/=]{40,})", c):
            continue                    # a bare URL or an encoded blob left by the builder
        if depth == 0 and not _AUTOP_BLOCK_RE.fullmatch(c):
            out.append("<p>" + c + "</p>")
        else:
            out.append(c)
        depth += len(_AUTOP_OPEN_RE.findall(c)) - len(_AUTOP_CLOSE_RE.findall(c))
        depth = max(depth, 0)
    return "\n".join(out)


def post_markdown(title, content, stop_at_headings=(), skip_sections=(), scripture_first=False):
    """A post's block HTML as the Markdown the importer takes: "# Title" first
    (the parser's title line), then one line per paragraph, heading (h2 = a
    chapter), list item or quote citation.

    scripture_first: read each quote's Bible reference before the passage
    (scripture_reference_first). Narration uses it; the text hashes don't, so
    they keep matching the narrations made before it existed."""
    html = scripture_reference_first(content) if scripture_first else (content or "")
    html = _autop(html)
    html = _cover_headings(html)
    html = _humor_breaks(html)
    html = _text_html_blocks(html)
    while True:
        stripped = _BLOCK_RE.sub("", html)
        if stripped == html:
            break
        html = stripped
    html = _SHORTCODE_RE.sub("", html)
    parser = _Narration(stop_at_headings, skip_sections)
    parser.feed(html)
    parser.close()
    parser._flush()
    return "\n\n".join([f"# {title}"] + parser.lines)


# ---- The app ----------------------------------------------------------------

def app_busy(app_url, headers):
    """True while the app is generating or has imports queued — a Google Doc,
    the backfill, or someone using the app. Also used by
    restart_app_if_idle.py.

    Asks the app (/api/busy) rather than reading projects' saved
    import_status: a job a restart killed leaves its project saying
    "generating" forever, which would read as busy forever. The project scan
    is only the fallback for an app too old to have /api/busy."""
    def get(path):
        r = requests.get(f"{app_url}{path}", headers=headers, timeout=60)
        r.raise_for_status()
        return r.json()
    try:
        return bool(get("/api/busy")["busy"])
    except requests.HTTPError as e:
        if e.response is None or e.response.status_code != 404:
            raise
    for p in get("/api/projects")[:8]:
        if str(get(f"/api/projects/{p['id']}").get("import_status") or "") in ("pending", "generating"):
            return True
    return False


def restart_app(command, app_url, headers):
    """Run the restart command, then wait (up to ~2 min) for the app to answer.
    Raises OSError/SubprocessError if the command itself fails."""
    argv = shlex.split(command) if isinstance(command, str) else list(command)
    subprocess.run(argv, check=True, capture_output=True, timeout=60)
    for _ in range(60):
        time.sleep(2)
        try:
            requests.get(f"{app_url}/api/health", headers=headers, timeout=5)
            return
        except requests.RequestException:
            continue


# ---- The queue --------------------------------------------------------------

def _now():
    return time.time()


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


class Backfill:
    def __init__(self, config):
        self.cfg = config.get("backfill") or {}
        # The watcher already knows how to talk to the app and to WordPress —
        # export, chapters, field templates, the publisher.
        self.watcher = Watcher(config)
        self.pub = self.watcher._wp_publisher()
        self.state = load_json(STATE_FILE, {}) or {}
        self.state.setdefault("posts", {})
        self.state.setdefault("current", None)
        self._candidates, self._candidates_at = None, 0
        self._said_limit = False
        self.rcfg = self.cfg.get("renarrate") or {}
        # post id -> {content_hash, title, ready_at, from}; rebuilt from the
        # queue each QUEUE_POLL, so it's not saved.
        self._renarrate = {}
        self._queued = set()        # post ids on ds-backend's queue at the last read
        self._queue_at, self._sweep_at = 0, 0
        self._backoff = {}

    # -- helpers --

    @property
    def limit(self):
        return int(self.cfg.get("limit", 0))

    def published_count(self):
        return sum(1 for p in self.state["posts"].values() if p.get("status") == "published")

    def _app(self, path, **kw):
        r = requests.get(f"{self.watcher.app_url}{path}",
                         headers=self.watcher._app_headers(), timeout=60, **kw)
        r.raise_for_status()
        return r.json()

    def app_busy(self):
        return app_busy(self.watcher.app_url, self.watcher._app_headers())

    def restart_due(self):
        every = int(self.cfg.get("restart_app_every", 0))
        return every > 0 and int(self.state.get("since_restart", 0)) >= every

    def restart_app(self):
        """Restart the app while it's idle (poll() checked), then wait for it
        to answer before the next post is imported."""
        command = self.cfg.get("restart_app_command")
        if not command:
            log("restart_app_every is set but restart_app_command isn't — not restarting.", "warn")
            self.state["since_restart"] = 0
            return save_state(self.state)
        try:
            restart_app(command, self.watcher.app_url, self.watcher._app_headers())
        except (OSError, subprocess.SubprocessError) as e:
            log(f"Couldn't restart the app ({e}) — carrying on without.", "warn")
        else:
            log("Restarted the app to release the memory generation holds on to.")
        self.state["since_restart"] = 0
        save_state(self.state)

    def next_candidate(self):
        now = time.time()
        if self._candidates is None or now - self._candidates_at > CANDIDATE_TTL:
            self._candidates = self.pub.backfill_candidates(
                self.cfg.get("categories") or ["Devotionals", "Quick Quiet Times"])
            self._candidates_at = now
            log(f"{len(self._candidates)} post(s) without narration of their own.")
        done = self.state["posts"]
        for post in self._candidates:
            entry = done.get(str(post["ID"]), {})
            if entry.get("status") in _TERMINAL or entry.get("status") == UPLOAD_PENDING:
                continue
            if entry.get("retry_at", 0) > now:
                continue      # waiting out a failure; newer/older posts go first
            return post
        return None

    def due_upload(self):
        """A post whose narration is done but whose upload failed, if its next
        try is due."""
        now = _now()
        for post_id, entry in self.state["posts"].items():
            if entry.get("status") == UPLOAD_PENDING and entry.get("retry_at", 0) <= now:
                return int(post_id), entry    # state keys are strings
        return None

    def _markdown(self, post, scripture_first=False):
        """The post as the text it's read from. As published (the default) for
        word counts and text hashes; scripture_first for what's narrated.

        get_the_title() hands titles back texturized ("Don&#8217;t"), and the
        voice reads the entity aloud, so what's narrated gets it decoded. The
        published form keeps it as-is: the stored text hashes were made from it."""
        title = html.unescape(post["post_title"]) if scripture_first else post["post_title"]
        return post_markdown(title, post["content"],
                             self.cfg.get("stop_at_headings") or ["Next step"],
                             self.cfg.get("skip_sections") or [],
                             scripture_first=scripture_first)

    def _entry(self, post_id):
        return self.state["posts"].setdefault(str(post_id), {})

    def _finish(self, post_id, status, note=None):
        entry = self._entry(post_id)
        if entry.get("kind") == "renarrate":
            return self._end_renarration(post_id, status, note)
        entry["status"] = status
        entry.pop("retry_at", None)
        entry["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        if note:
            entry["note"] = note
        if str(self.state.get("current")) == str(post_id):
            self.state["current"] = None
        save_state(self.state)

    # -- one step --

    def summary(self):
        """What's left, for the app's queue counter (/api/backfill_status):
        posts still to narrate, what's narrating now, and edits waiting to be
        re-narrated. `remaining` is None until the candidate list is read."""
        posts = self.state["posts"]
        remaining = None
        if self._candidates is not None:
            remaining = sum(1 for p in self._candidates
                            if posts.get(str(p["ID"]), {}).get("status") not in _TERMINAL)
        cur = self.state.get("current")
        entry = posts.get(str(cur), {}) if cur else {}
        when = lambda t: datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")

        def post(pid, title=None):
            # A `--renarrate` request carries no title; the post's entry from
            # its first narration has the title and the link.
            e = posts.get(str(pid), {})
            return {"post_id": int(pid), "title": html.unescape(title or e.get("title") or "") or None,
                    "permalink": e.get("permalink")}
        return {
            "remaining": remaining,
            "published": self.published_count(),
            "limit": self.limit,
            "current": {"post_id": cur, "title": entry.get("title"),
                        "kind": entry.get("kind") or "narrate", "started_at": entry.get("started_at"),
                        "permalink": entry.get("permalink"),
                        "project_id": entry.get("project_id")} if cur else None,
            "renarrate_enabled": bool(self.rcfg.get("enabled")),
            # ready_at is 0 for a `--renarrate` request: ready now, no time to show.
            "renarrate": [dict(post(pid, item.get("title")),
                               ready_at=when(item["ready_at"]) if item["ready_at"] else None)
                          for pid, item in sorted(self._renarrate.items(), key=lambda kv: kv[1]["ready_at"])
                          if str(pid) != str(cur)],
            "upload_pending": [post(pid) for pid, e in posts.items() if e.get("status") == UPLOAD_PENDING],
        }

    def _save_summary(self):
        summary = self.summary()
        if summary["remaining"] is None:     # not read since a restart: keep the last count
            summary["remaining"] = (self.state.get("summary") or {}).get("remaining")
        # Also every 5 minutes regardless: the file's mtime is the app's "is the
        # backfill still running?" signal, and one long post can run 30+.
        stale = _now() - getattr(self, "_summary_saved_at", 0) > 300
        if summary != self.state.get("summary") or stale:
            self.state["summary"] = summary
            save_state(self.state)
            self._summary_saved_at = _now()

    def poll(self):
        try:
            if self.rcfg.get("enabled"):
                # Every poll, not just between posts, so the Queue panel lists
                # hand requests while a post narrates (and after a restart).
                self.take_requests()
            self._step()
        finally:
            self._save_summary()

    def _step(self):
        if self.state.get("current"):
            return self.check_current()
        if self.app_busy():
            return
        due = self.due_upload()
        if due:
            return self.retry_upload(*due)
        if self.rcfg.get("enabled"):
            if self.restart_due():
                return self.restart_app()
            if _now() - self._sweep_at > SWEEP_TTL:
                return self.sweep()
            item = self.due_renarration()
            if item:
                return self.start_renarration(*item)
        if self.published_count() >= self.limit:
            if not self._said_limit:
                log(f"Published {self.published_count()} of the limit {self.limit} — "
                    f"paused. Raise backfill.limit and restart to continue.")
                self._said_limit = True
            return
        if self.restart_due():
            return self.restart_app()
        post = self.next_candidate()
        if not post:
            if not self._said_limit:
                log("Nothing left to narrate.", "ok")
                self._said_limit = True
            return
        self.start(post)

    def start(self, candidate):
        post_id = candidate["ID"]
        entry = self._entry(post_id)
        entry.update({"title": html.unescape(candidate.get("post_title") or ""), "status": "starting"})
        try:
            post = self.pub.post_for_narration(post_id)
        except WordPressError as e:
            return self._attempt_failed(post_id, f"couldn't read the post: {e}")
        if post.get("own_audio"):
            return self._finish(post_id, "skipped", "has narration of its own now")
        markdown = self._markdown(post)
        words = len(markdown.split())
        if words < MIN_WORDS:
            log(f"\"{html.unescape(post['post_title'])}\" is only {words} words once embeds are "
                f"left out — skipping.", "warn")
            return self._finish(post_id, "skipped", f"only {words} words of text")
        self._import(post_id, post, markdown)

    def _import(self, post_id, post, markdown, **extra):
        """Import the post into the app and make it the current one."""
        entry = self._entry(post_id)
        payload = {
            "name": html.unescape(post["post_title"]),
            # Read with each scripture reference before its passage. `markdown`
            # (as published) still supplies the word count and text_hash below.
            "raw_text": self._markdown(post, scripture_first=True),
            # A re-narration keeps the audio of paragraphs the edit didn't touch.
            "reuse_from": extra.pop("reuse_from", None),
            "source": {"kind": "wordpress_post", "post_id": post_id,
                       "url": post.get("permalink")},
        }
        if self.watcher.settings:
            payload["settings"] = self.watcher.settings
        try:
            r = requests.post(f"{self.watcher.app_url}/api/projects/import", json=payload,
                              headers=self.watcher._app_headers(), timeout=60)
            r.raise_for_status()
            result = r.json()
        except requests.RequestException as e:
            if extra.get("kind") == "renarrate":
                raise                   # start_renarration backs off; it stays queued
            return self._attempt_failed(post_id, f"import failed: {e}")
        entry.update({
            "status": "generating", "project_id": result.get("id"),
            "permalink": post.get("permalink"), "words": len(markdown.split()),
            "content_hash": _sha(post["content"]), "text_hash": _sha(markdown),
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            **extra,
        })
        self.state["current"] = post_id
        save_state(self.state)
        verb = "Re-narrating" if extra.get("kind") == "renarrate" else "Narrating"
        reused = result.get("reused") or 0
        log(f"{verb} \"{html.unescape(post['post_title'])}\" (post {post_id}, {entry['words']} words, "
            f"{result.get('para_count')} paragraphs"
            f"{f', {reused} unchanged and kept' if reused else ''}).", "ok")

    def check_current(self):
        post_id = self.state["current"]
        entry = self._entry(post_id)
        title = entry.get("title") or f"post {post_id}"
        try:
            project = self._app(f"/api/projects/{entry['project_id']}")
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return self._finish(post_id, "failed", "the project was deleted")
            log(f"Couldn't check \"{title}\": {e}", "warn")
            return
        except requests.RequestException as e:
            log(f"Couldn't check \"{title}\": {e}", "warn")
            return
        status = str(project.get("import_status") or "")
        if not status.startswith("done"):
            return
        if status != "done":
            # Unlike a Doc, nobody is emailed about this one: publishing it
            # would put narration with missing paragraphs on a live post.
            log(f"\"{title}\" finished with gaps ({status}) — not publishing it. "
                f"Regenerate the missing paragraphs in the app to use it.", "error")
            return self._finish(post_id, "failed", status)
        self.publish(post_id, entry, project)

    def retry_upload(self, post_id, entry):
        title = entry.get("title") or f"post {post_id}"
        try:
            project = self._app(f"/api/projects/{entry['project_id']}")
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return self._finish(post_id, "failed", "the project was deleted")
            log(f"Couldn't read the narration for \"{title}\": {e}", "warn")
            return
        except requests.RequestException as e:
            log(f"Couldn't read the narration for \"{title}\": {e}", "warn")
            return
        log(f"Retrying the upload for \"{title}\" "
            f"(attempt {int(entry.get('upload_attempts', 0)) + 1} of {len(UPLOAD_RETRY_DELAYS) + 1}).")
        self.publish(post_id, entry, project)

    def publish(self, post_id, entry, project):
        title = entry.get("title") or f"post {post_id}"
        project_id = entry["project_id"]
        file_ids = [f"{p['id']}-t{p['activeTake']}" for p in project.get("paragraphs", [])
                    if p.get("hasAudio") and p.get("activeTake")]
        info = {"name": title, "doc_url": entry.get("permalink")}
        tmpdir = None
        try:
            m4a = self.watcher.export_m4a(project_id, file_ids)
            fields = self.watcher._wp_extra_fields(info, project_id)
            tmpdir = tempfile.mkdtemp(prefix="tts-backfill-")
            local = os.path.join(tmpdir, _audio_filename(title))
            with open(local, "wb") as f:
                f.write(m4a)
            renarrate = entry.get("kind") == "renarrate"
            result = self.pub.publish(
                post_id, local, extra_fields=fields, media_title=title, source=project_id,
                only_if_no_own_audio=not renarrate,
                expect_audio=entry.get("expect_audio") if renarrate else None,
                content_hash=entry.get("content_hash"), text_hash=entry.get("text_hash"))
        except WordPressSkip as e:
            log(f"Not attaching \"{title}\": {e}.", "warn")
            return self._finish(post_id, "skipped", str(e))
        except (WordPressError, requests.RequestException, OSError) as e:
            return self._upload_failed(post_id, f"publish failed: {e}")
        finally:
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)
        _append_publish_log(info, post_id, result, matched_by="backfill")
        entry["attachment_id"] = result.get("attachment_id")
        self.state["since_restart"] = int(self.state.get("since_restart", 0)) + 1
        if entry.get("kind") == "renarrate":
            log(f"Re-narrated \"{title}\" — {result.get('permalink')} (the old audio "
                f"stays in the media library).", "ok")
            return self._finish(post_id, "published")
        self._finish(post_id, "published")
        log(f"Attached narration for \"{title}\" — {result.get('permalink')} "
            f"({self.published_count()} of {self.limit}).", "ok")

    def _attempt_failed(self, post_id, reason):
        """Reading or importing the post failed (nothing narrated yet)."""
        entry = self._entry(post_id)
        entry["attempts"] = int(entry.get("attempts", 0)) + 1
        entry["last_error"] = reason
        title = entry.get("title") or f"post {post_id}"
        if entry["attempts"] >= MAX_ATTEMPTS:
            log(f"Giving up on \"{title}\" after {entry['attempts']} attempts — {reason}", "error")
            return self._finish(post_id, "failed", reason)
        delay = RETRY_DELAYS[entry["attempts"] - 1]
        entry["status"] = "retry"   # not terminal: picked again once retry_at passes
        entry["retry_at"] = _now() + delay * 60
        log(f"\"{title}\": {reason} — will retry in {delay} min "
            f"({entry['attempts']}/{MAX_ATTEMPTS}).", "warn")
        save_state(self.state)

    def _upload_failed(self, post_id, reason):
        """The narration is done but didn't reach WordPress: park it and move
        on; due_upload() brings it back between posts."""
        entry = self._entry(post_id)
        entry["upload_attempts"] = n = int(entry.get("upload_attempts", 0)) + 1
        entry["last_error"] = reason
        title = entry.get("title") or f"post {post_id}"
        if n > len(UPLOAD_RETRY_DELAYS):
            log(f"Giving up on uploading \"{title}\" after {n} attempts — {reason}. "
                f"The narration is still in the app (project {entry.get('project_id')}).", "error")
            return self._finish(post_id, "failed", reason)
        delay = UPLOAD_RETRY_DELAYS[n - 1]
        entry["status"] = UPLOAD_PENDING
        entry["retry_at"] = _now() + delay * 60
        if str(self.state.get("current")) == str(post_id):
            self.state["current"] = None
        log(f"\"{title}\": {reason} — narration kept; will retry the upload in {delay} min "
            f"({n}/{len(UPLOAD_RETRY_DELAYS) + 1}) and carry on with the next post meanwhile.", "warn")
        save_state(self.state)


    # -- re-narration --

    def _queue_request(self, method, **kw):
        r = requests.request(method, self.rcfg["queue_url"], timeout=30,
                             headers={"x-api-key": self.rcfg.get("queue_key", "")}, **kw)
        r.raise_for_status()
        return r.json()

    def refresh_queue(self):
        """Merge the Firestore queue into self._renarrate. `ready_at` is local
        time: the server's own clock decides how long ago the last save was."""
        self._queue_at = _now()
        try:
            data = self._queue_request("GET")
        except (requests.RequestException, ValueError) as e:
            log(f"Couldn't read the re-narration queue: {e}", "warn")
            return
        quiet = float(self.rcfg.get("quiet_minutes", 10)) * 60
        queued = set()
        for item in data.get("items", []):
            pid = int(item["postId"])
            queued.add(pid)
            since = max(0.0, (data["now"] - (item.get("lastSavedAt") or 0)) / 1000)
            self._renarrate[pid] = {"content_hash": item.get("contentHash"),
                                    "title": item.get("title"), "from": "queue",
                                    "ready_at": _now() + max(0.0, quiet - since),
                                    "saved_at": item.get("lastSavedAt")}
        self._queued = queued
        for pid in [p for p, i in self._renarrate.items()
                    if i["from"] == "queue" and p not in queued]:
            del self._renarrate[pid]      # acked, or done elsewhere

    def take_requests(self):
        """Move `--renarrate` requests into the state, where they last until
        that re-narration ends."""
        try:
            ids = load_json(RENARRATE_REQUESTS, []) or []
            os.remove(RENARRATE_REQUESTS)
        except FileNotFoundError:
            ids = []
        forced = self.state.setdefault("force_renarrate", [])
        if_changed = self.state.setdefault("renarrate_if_changed", [])
        for req in ids:
            # An id, or {"id", "if_changed": true} from `--renarrate ... --if-changed`.
            pid = int(req["id"] if isinstance(req, dict) else req)
            wanted = if_changed if isinstance(req, dict) and req.get("if_changed") else forced
            if pid not in wanted:
                wanted.append(pid)
                log(f"Re-narration of post {pid} requested by hand"
                    f"{' (if its text changed)' if wanted is if_changed else ''}.")
        if ids:
            save_state(self.state)
        for pid in forced:
            # Read again even when its text hasn't changed: the point is
            # usually a bad take, not an edit.
            self._renarrate.setdefault(pid, {"content_hash": None, "title": None, "from": "manual",
                                             "force": True, "ready_at": 0})
        for pid in if_changed:
            # Like a queued save: unchanged text keeps its narration, and only
            # the edited paragraphs are generated.
            self._renarrate.setdefault(pid, {"content_hash": None, "title": None, "from": "manual",
                                             "ready_at": 0})

    def due_renarration(self):
        if _now() - self._queue_at > QUEUE_POLL:
            self.refresh_queue()
        self.take_requests()
        now = _now()
        for pid, item in sorted(self._renarrate.items(), key=lambda kv: kv[1]["ready_at"]):
            status = self.state["posts"].get(str(pid), {}).get("status")
            if item["ready_at"] > now or self._backoff.get(pid, 0) > now or status == UPLOAD_PENDING:
                continue
            return pid, item
        return None

    def sweep(self):
        """Stamp baselines on narrations without one; queue posts whose
        content drifted from their narration without a queue request."""
        self._sweep_at = _now()
        try:
            r = self.pub.narrated_posts(self.cfg.get("categories") or ["Devotionals", "Quick Quiet Times"])
        except WordPressError as e:
            log(f"Couldn't sweep the narrated posts: {e}", "warn")
            return
        if r["baseline"]:
            posts = [{"ID": p["ID"], "content_hash": _sha(p["content"]),
                      "text_hash": _sha(self._markdown(p))}
                     for p in r["baseline"]]
            try:
                w = self.pub.set_narration_hashes(posts)
                log(f"Recorded what {w['written']} existing narration(s) were made from.")
            except WordPressError as e:
                log(f"Couldn't record narration baselines: {e}", "warn")
        if r.get("baseline_remaining"):
            # Baselines go a batch per sweep; the next batch between the next posts.
            log(f"{r['baseline_remaining']} more narration(s) to record baselines for.")
            self._sweep_at = _now() - SWEEP_TTL + QUEUE_POLL
        quiet = float(self.rcfg.get("quiet_minutes", 10)) * 60
        # Markup-only drift: record the new content hash and move on.
        markup_only, changed = [], []
        for p in r["drifted"]:
            if "content" not in p:
                continue            # past the cap; next sweep
            text_hash = _sha(self._markdown(p))
            if text_hash == p.get("text_hash_meta"):
                markup_only.append({"ID": p["ID"], "content_hash": p["content_hash"], "text_hash": text_hash})
            else:
                changed.append(p)
        if markup_only:
            try:
                w = self.pub.set_narration_hashes(markup_only)
                log(f"{w['written']} narrated post(s) had their markup changed but not their text — "
                    f"narration kept.")
            except WordPressError as e:
                log(f"Couldn't update the hashes of markup-only changes: {e}", "warn")
        if len(changed) > MAX_DRIFT:
            log(f"{len(changed)} narrated posts' text changed without being queued — "
                f"that looks like a bulk edit, so none are being re-narrated. Check what changed; "
                f"to re-narrate them anyway, save them in the editor.", "error")
            return
        for p in changed:
            if p["ID"] not in self._renarrate:
                log(f"\"{p['post_title']}\" changed since it was narrated, and wasn't queued — queueing it.")
                self._renarrate[p["ID"]] = {"content_hash": p["content_hash"], "title": p["post_title"],
                                            "from": "sweep", "ready_at": max(_now(), p["modified"] + quiet)}

    def start_renarration(self, post_id, item):
        title = item.get("title") or f"post {post_id}"
        try:
            post = self.pub.post_for_narration(post_id)
        except WordPressError as e:
            log(f"Couldn't read \"{title}\" to re-narrate it: {e} — trying again later.", "warn")
            self._backoff[post_id] = _now() + RENARRATE_BACKOFF
            return
        content_hash = _sha(post.get("content") or "")
        if item.get("force") and post.get("post_status") == "publish" and not post.get("audio_id"):
            # Asked for by hand, but the post has no narration now (someone took
            # a bad one off): narrate it like a backfill candidate.
            self._unforce(post_id)
            self._renarrate.pop(post_id, None)
            log(f"\"{html.unescape(post['post_title'])}\" has no narration now — narrating it afresh.")
            return self.start({"ID": post_id, "post_title": post["post_title"]})
        if post.get("post_status") != "publish" or not post.get("audio_id"):
            return self._ack(post_id, content_hash, "skipped", "not published, or no narration of its own", seen_saved_at=item.get("saved_at"))
        markdown = self._markdown(post)
        text_hash = _sha(markdown)
        if post.get("text_hash_meta") == text_hash and not item.get("force"):
            try:
                self.pub.set_narration_hashes([{"ID": post_id, "content_hash": content_hash,
                                                "text_hash": text_hash}])
            except WordPressError as e:
                log(f"Couldn't update the hashes for \"{title}\": {e} — trying again later.", "warn")
                self._backoff[post_id] = _now() + RENARRATE_BACKOFF
                return
            log(f"\"{html.unescape(post['post_title'])}\" was edited, but not the text it's read from — "
                f"keeping its narration.")
            return self._ack(post_id, content_hash, "unchanged", seen_saved_at=item.get("saved_at"))
        if len(markdown.split()) < MIN_WORDS:
            return self._ack(post_id, content_hash, "skipped", "too little text to narrate", seen_saved_at=item.get("saved_at"))
        entry = self._entry(post_id)
        prev = entry.get("status")
        entry["title"] = html.unescape(post["post_title"])
        entry["prev_status"] = prev if prev in _TERMINAL + (RENARRATED,) else None
        entry["upload_attempts"] = 0
        try:
            # Not by hand: --renarrate is for replacing a bad narration whole.
            self._import(post_id, post, markdown, kind="renarrate", expect_audio=post["audio_id"],
                         queue_saved_at=item.get("saved_at"),
                         reuse_from=None if item.get("force") else post.get("audio_source") or None)
        except requests.RequestException as e:
            entry.pop("prev_status", None)
            log(f"Couldn't import \"{title}\" to re-narrate it: {e} — trying again later.", "warn")
            self._backoff[post_id] = _now() + RENARRATE_BACKOFF

    def _end_renarration(self, post_id, status, note=None):
        """A re-narration finished: record it, put the entry back to what it
        was (a failed re-narration leaves the old narration standing), ack."""
        entry = self._entry(post_id)
        outcome = {"published": "renarrated", "skipped": "skipped"}.get(status, "failed")
        prev = entry.pop("prev_status", None)
        if status == "published":
            entry["status"] = "published" if prev == "published" else RENARRATED
            entry["renarrations"] = int(entry.get("renarrations", 0)) + 1
        else:
            entry["status"] = prev or RENARRATED
        seen_saved_at = entry.pop("queue_saved_at", None)
        for k in ("kind", "expect_audio", "retry_at"):
            entry.pop(k, None)
        entry["renarrated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        entry["renarration_outcome"] = outcome + (f": {note}" if note else "")
        if outcome != "renarrated":
            log(f"Re-narration of \"{entry.get('title')}\" {outcome}"
                f"{': ' + note if note else ''} — its old narration stays.", "warn")
        if str(self.state.get("current")) == str(post_id):
            self.state["current"] = None
        save_state(self.state)
        self._ack(int(post_id), entry.get("content_hash") or "", outcome, note, seen_saved_at)

    def _unforce(self, post_id):
        """Drop a hand request for the post, once its re-narration ends."""
        changed = False
        for key in ("force_renarrate", "renarrate_if_changed"):
            ids = self.state.get(key) or []
            if post_id in ids:
                ids.remove(post_id)
                changed = True
        if changed:
            save_state(self.state)

    def _ack(self, post_id, content_hash, outcome, note=None, seen_saved_at=None):
        item = self._renarrate.pop(post_id, None) or {}
        self._backoff.pop(post_id, None)
        self._unforce(post_id)
        if item.get("from") == "manual" and post_id not in self._queued:
            if outcome != "renarrated":
                log(f"Re-narration of post {post_id} (requested by hand) {outcome}"
                    f"{': ' + note if note else ''}.", "warn")
            return                      # nothing on ds-backend's queue to ack
        try:
            r = self._queue_request("POST", json={"postId": post_id, "contentHash": content_hash,
                                                  "outcome": outcome, "note": note or ""})
        except (requests.RequestException, ValueError) as e:
            # Still queued, so it comes back; the hashes now match, and it
            # acks as unchanged next time.
            log(f"Couldn't ack post {post_id} on the re-narration queue: {e}", "warn")
            return
        if r.get("result") == "stale" and not self._ack_earlier_save(
                post_id, content_hash, outcome, note, seen_saved_at):
            log(f"Post {post_id} was saved again meanwhile — it stays queued.")

    def _ack_earlier_save(self, post_id, content_hash, outcome, note, seen_saved_at):
        """A stale ack can also mean the queue's hash is from a save BEFORE the
        one we read: WordPress queues a save only when its content differs from
        the narration's, so a later save back to narrated content (or a queue
        call WordPress dropped — they're fire-and-forget) leaves the entry on an
        old hash that no read of the post will ever match. Acked by hash alone,
        it came back every few minutes forever (Big Little Lies, Oct 2026).

        If the entry hasn't been saved since the read it was acked from
        (lastSavedAt unchanged since before that read), ack it with its own
        hash. A save in between changes that hash, so the server still calls
        that stale and the entry stays queued. Returns whether it closed."""
        if seen_saved_at is None:
            return False
        try:
            data = self._queue_request("GET")
            entry = next((i for i in data.get("items", []) if int(i["postId"]) == post_id), None)
            if not entry or entry.get("lastSavedAt") != seen_saved_at \
                    or not entry.get("contentHash") or entry["contentHash"] == content_hash:
                return False
            r = self._queue_request("POST", json={
                "postId": post_id, "contentHash": entry["contentHash"], "outcome": outcome,
                "note": ((note + "; ") if note else "") + "queued hash was from an earlier save"})
        except (requests.RequestException, ValueError, KeyError) as e:
            log(f"Couldn't re-check post {post_id} on the re-narration queue: {e}", "warn")
            return False
        if r.get("result") != "done":
            return False
        log(f"Post {post_id}: the queue held a hash from a save before the one read — "
            f"closed it ({outcome}).")
        return True


def print_status():
    state = load_json(STATE_FILE, {}) or {}
    posts = state.get("posts", {})
    by = {}
    for pid, p in posts.items():
        by.setdefault(p.get("status", "?"), []).append((pid, p))
    print(f"current: {state.get('current')}")
    for status, items in sorted(by.items()):
        print(f"\n{status} ({len(items)}):")
        for pid, p in items:
            note = f" — {p['note']}" if p.get("note") else ""
            if p.get("retry_at"):
                note += f" (next try {datetime.fromtimestamp(p['retry_at']).strftime('%a %H:%M')})"
            print(f"  {pid}  {p.get('title')}{note}")


def main():
    ap = argparse.ArgumentParser(description="Narrate existing WordPress posts that have no audio of their own.")
    ap.add_argument("--config", default=doc_watcher.DEFAULT_CONFIG)
    ap.add_argument("--status", action="store_true", help="show progress and exit")
    ap.add_argument("--text", type=int, metavar="POST_ID",
                    help="print the text a post would be narrated from, and exit")
    ap.add_argument("--once", action="store_true", help="one poll, then exit")
    ap.add_argument("--renarrate", type=int, metavar="POST_ID", action="append",
                    help="narrate a post again even if its text hasn't changed (e.g. a bad "
                         "take); the running backfill picks it up and replaces the audio")
    ap.add_argument("--if-changed", action="store_true",
                    help="with --renarrate: only if the post's text changed since it was "
                         "narrated, and only the edited paragraphs (like a save in the editor)")
    args = ap.parse_args()

    if args.status:
        return print_status()
    if args.renarrate:
        ids = load_json(RENARRATE_REQUESTS, []) or []
        new = [{"id": pid, "if_changed": True} if args.if_changed else pid for pid in args.renarrate]
        ids += [req for req in new if req not in ids]
        tmp = RENARRATE_REQUESTS + ".tmp"
        with open(tmp, "w") as f:
            json.dump(ids, f)
        os.replace(tmp, RENARRATE_REQUESTS)
        print(f"Requested: {', '.join(str(r['id'] if isinstance(r, dict) else r) for r in ids)}. The backfill takes them when it's next idle "
              f"(it needs backfill.renarrate.enabled) and replaces each post's audio.")
        return
    config = load_json(args.config, None)
    if config is None:
        sys.exit(f"Config not found or invalid: {args.config}")
    cfg = config.get("backfill") or {}
    if args.text:
        bf = Backfill(config)
        print(bf._markdown(bf.pub.post_for_narration(args.text), scripture_first=True))
        return
    if not cfg.get("enabled"):
        # A clean exit, so launchd (KeepAlive: SuccessfulExit false) leaves it
        # stopped instead of restarting it every few seconds.
        log("backfill.enabled is not true in the config — exiting.")
        return

    bf = Backfill(config)
    log(f"Backfill ON — {', '.join(cfg.get('categories') or [])}; "
        f"published {bf.published_count()} of limit {bf.limit}.")
    while True:
        try:
            bf.poll()
        except Exception as e:
            log(f"Backfill poll failed: {e}", "error")
        if args.once:
            return
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()

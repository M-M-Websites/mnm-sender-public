"""Hard-rule lint for M&M cold emails (see ../COLD_EMAIL_TIPS.md and ../TEMPLATE.md).

Standard library only. Nothing here sends or contacts anyone.

    lint_first(subject, body)      -> (errors, warnings)   first email, body WITHOUT footer/signature
    lint_followup(subject, body, step) -> (errors, warnings)
    lint_rendered(text)            -> errors  (final text incl. signature/footer: only our domain allowed)

Errors reject a draft (send.py enqueue + the pre-send check). Warnings are advice
(reading level, contractions) and never block.
"""
import re

OUR_DOMAIN = "mnmwebsitesforyou.com"

MAX_WORDS_FIRST = 90        # Michael: "under ~90 words" (tips 28, 31)
MIN_WORDS_FIRST = 25
MAX_WORDS_FOLLOWUP = 45     # tip 66 (one or two lines); breakup < 60 (tip 69)
MAX_SUBJECT_WORDS = 4       # tip 1
MIN_SUBJECT_WORDS = 2

# Phrases that must never appear in subject or body (word-boundary, case-insensitive).
BANNED_PHRASES = [
    # AI vocabulary (tip 38) + filler/noticing tells (tips 10, 11, 40)
    "delve", "leverage", "seamless", "unlock", "synergy", "circle back", "impressive",
    "stood out", "love what you", "couldn't help but notice", "could not help but notice",
    "i noticed", "i came across", "came across", "i saw", "i stumbled", "i was browsing",
    "hope this finds you", "hope you're doing", "hope you are doing", "hope all is well",
    "i'll be brief", "i will be brief", "won't take much of your time", "take much of your time",
    "touch base", "reach out", "game-changer", "game changer", "cutting-edge", "cutting edge",
    "state-of-the-art", "best-in-class", "world-class", "tailored", "elevate", "streamline",
    "empower", "robust", "innovative", "solutions", "digital presence", "online presence",
    "take your business to the next level", "next level",
    # follow-up fillers (tip 67)
    "just checking in", "checking in", "bumping this", "bump this", "following up", "follow up",
    "per my last", "any thoughts",
    # no-obligation / audit sales language (tips 43, 44)
    "no obligation", "no-obligation", "no strings", "audit", "strategy session", "free consultation",
    "free quote", "free estimate", "100% free", "risk-free", "risk free",
    # M&M word bans
    "preview", "mockup", "mock-up", "mock up", "concept", "demo", "prototype", "sample site", "draft site",
    # price / negotiable (tips 45, 53)
    "price", "pricing", "priced", "cost", "costs", "fee", "fees", "quote", "discount", "cheap",
    "affordable", "budget", "per month", "a month", "monthly", "negotiable", "work out a",
    "payment", "invoice", "free", "$",
    # ownership / hosting terms belong on the call (tip 54)
    "you own", "yours to keep", "own the site", "own the domain", "ownership",
    # promised results / invented proof (tips 36, 55)
    "guarantee", "guaranteed", "rank", "ranking", "rankings", "traffic", "more customers",
    "more calls", "more leads", "more clients", "more business", "boost your", "grow your",
    "increase your", "skyrocket", "testimonial", "testimonials", "clients like", "we've helped",
    "we have helped", "trusted by", "hundreds of", "thousands of", "years of experience",
    # greeting tells (tip 13)
    "hey there", "hi there", "hello there", "dear ", "greetings", "to whom it may",
    # scheduling links (tip 59)
    "calendly", "book a time", "schedule a call", "zoom.us", "meet.google", "linkedin",
    # AI-flavored openers
    "in today's", "in this day and age", "i wanted to", "i'm reaching out", "i am reaching out",
    "my name is", "we're michael", "we are michael", "we build professional",
]
_BANNED_RX = [(p, re.compile((r"(?<![\w'])" if p[0].isalnum() else "") + re.escape(p)
                              + (r"(?!\w)" if p[-1].isalnum() else ""), re.I)) for p in BANNED_PHRASES]

DASH_RX = re.compile(r"[\u2014\u2013\u2015]| -- ")
URL_RX = re.compile(r"(?:https?://|www\.)\S+", re.I)
DOMAIN_RX = re.compile(r"(?<![@\w.-])(?:[a-z0-9-]+\.)+(?:com|net|org|biz|info|us|co|io|site|online|store|shop|pro|"
                       r"services|app|me|ly|page|website|ai|dev|xyz)\b", re.I)
EMAIL_RX = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PLACEHOLDER_RX = re.compile(r"\[[^\]\n]+\]|\{(?!PARTNER\})[A-Za-z_]+\}")
GREETING_RX = re.compile(r"^\s*(hey|hello|hi|dear|greetings|good (?:morning|afternoon|evening))\b[ ,]*(.*)", re.I)
WORD_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’-]*")


def words(text):
    return WORD_RX.findall(text)


def word_count(text):
    return len(words(text))


def _syllables(w):
    w = re.sub(r"[^a-z]", "", w.lower())
    if not w:
        return 0
    if len(w) <= 3:
        return 1
    w = re.sub(r"(?:[^laeiouy]es|ed|[^laeiouy]e)$", "", w)
    w = re.sub(r"^y", "", w)
    return max(1, len(re.findall(r"[aeiouy]{1,2}", w)))


def reading_grade(text):
    """Flesch-Kincaid grade (approximate, good enough to flag college-level prose)."""
    sents = [s for s in re.split(r"[.!?]+(?:\s|$)|\n\s*\n", text) if words(s)]
    ws = words(text)
    if not sents or not ws:
        return 0.0
    syl = sum(_syllables(w) for w in ws)
    return 0.39 * (len(ws) / len(sents)) + 11.8 * (syl / len(ws)) - 15.59


def _banned_hits(text):
    return sorted({p.strip() for p, rx in _BANNED_RX if rx.search(text)})


def _links(text, allow_our_domain=False):
    hits = [m.group(0) for m in URL_RX.finditer(text)]
    rest = URL_RX.sub(" ", text)
    rest = EMAIL_RX.sub(" ", rest)
    for m in DOMAIN_RX.finditer(rest):
        d = m.group(0).lower()
        if allow_our_domain and d in (OUR_DOMAIN, "www." + OUR_DOMAIN):
            continue
        hits.append(m.group(0))
    return hits


def _mask_name(text, business, tokens=False):
    """Hide the business's own name (it may contain a banned word like 'Free' or 'Solutions')."""
    b = (business or "").strip()
    if not b:
        return text
    text = re.sub(re.escape(b), "Biz", text, flags=re.I)
    if tokens:
        for w in set(re.findall(r"[A-Za-z][A-Za-z']+", b)):
            if len(w) >= 3:
                text = re.sub(r"(?<![\w'])%s(?!\w)" % re.escape(w), "biz", text, flags=re.I)
    return text


def lint_subject(subject, business=""):
    errs = []
    s = (subject or "").strip()
    ws = words(s)
    if not s:
        return ["missing subject"]
    if not (MIN_SUBJECT_WORDS <= len(ws) <= MAX_SUBJECT_WORDS):
        errs.append("subject has %d words (want %d-%d)" % (len(ws), MIN_SUBJECT_WORDS, MAX_SUBJECT_WORDS))
    if re.search(r"\d", s):
        errs.append("subject has a number")
    if "!" in s or "?" in s:
        errs.append("subject has ! or ?")
    alpha = [w for w in ws if re.match(r"[A-Za-z]", w)]
    if len(alpha) >= 2 and all(w[0].isupper() for w in alpha):
        errs.append("subject is Title Case (use lowercase or sentence case)")
    if s.isupper():
        errs.append("subject is ALL CAPS")
    if DASH_RX.search(s):
        errs.append("subject has a dash")
    sm = _mask_name(s, business, tokens=True)
    for h in _banned_hits(sm) + (["idea"] if re.search(r"\bidea\b", sm, re.I) else []):
        errs.append("subject has banned word/phrase: %s" % h)
    if _links(s):
        errs.append("subject has a link")
    return errs


def lint_first(subject, body, business=""):
    """First cold email. body = what goes in the draft (no signature/footer)."""
    errs, warns = lint_subject(subject, business), []
    b = (body or "").strip()
    n = word_count(b)
    if n > MAX_WORDS_FIRST:
        errs.append("body is %d words (max %d)" % (n, MAX_WORDS_FIRST))
    if n < MIN_WORDS_FIRST:
        errs.append("body is only %d words (min %d)" % (n, MIN_WORDS_FIRST))
    if DASH_RX.search(b):
        errs.append("em/en dash in body")
    bm = _mask_name(b, business)
    for h in _banned_hits(bm):
        errs.append("banned word/phrase: %s" % h)
    for ph in PLACEHOLDER_RX.findall(b):
        errs.append("leftover placeholder: %s" % ph)
    for l in _links(bm):
        errs.append("link/domain in body: %s" % l)
    if EMAIL_RX.search(b):
        errs.append("email address in body")
    first = b.splitlines()[0] if b.splitlines() else ""
    g = GREETING_RX.match(first)
    if g:
        m = re.match(r"^\s*(?i:hi) ([A-Z][a-z'’-]+),\s*$", first)
        if not m:
            errs.append("greeting must be 'Hi Firstname,' or no greeting at all (got %r)" % first[:40])
    if re.match(r"^\s*we\b", b, re.I):
        errs.append("opens with 'we' (open with a fact about their business)")
    if not re.search(r"\balready built\b", b, re.I) or not re.search(r"\bfull website\b", b, re.I):
        errs.append("missing 'already built a full website'")
    if not re.search(r"\bI\b|\bI['’]", b):
        errs.append("not first person 'I'")
    if b.count("?") != 1:
        errs.append("needs exactly one question (the ask); has %d" % b.count("?"))
    if "!" in b:
        errs.append("exclamation mark in body")
    if not re.search(r"no worries", b, re.I):
        errs.append("missing easy out ('If it's not for you, no worries.')")
    if re.search(r"not interested\?|no thanks|unsubscribe", b, re.I):
        errs.append("body contains the opt-out footer (send.py adds it)")
    if re.search(r"\n\s*(best|regards|thanks|sincerely|cheers)\b", b, re.I):
        errs.append("body has its own sign-off (send.py adds the signature)")
    # warnings
    if reading_grade(b) > 6.5:
        warns.append("reading level about grade %.1f (aim for 3rd-5th)" % reading_grade(b))
    if not re.search(r"\b\w+['’](?:s|re|ve|ll|d|t|m)\b", b):
        warns.append("no contractions")
    long_words = [w for w in words(b) if len(w) >= 13]
    if long_words:
        warns.append("long words: %s" % ", ".join(sorted(set(long_words))[:5]))
    return errs, warns


def lint_followup(subject, body, step=1):
    errs, warns = [], []
    b = (body or "").strip()
    n = word_count(b)
    if n > MAX_WORDS_FOLLOWUP:
        errs.append("follow-up is %d words (max %d)" % (n, MAX_WORDS_FOLLOWUP))
    if n < 4:
        errs.append("follow-up too short")
    if not (subject or "").lower().startswith("re: "):
        errs.append("follow-up subject must be 'Re: <original subject>' (same thread)")
    if DASH_RX.search(b):
        errs.append("em/en dash in body")
    for h in _banned_hits(b):
        errs.append("banned word/phrase: %s" % h)
    for ph in PLACEHOLDER_RX.findall(b):
        errs.append("leftover placeholder: %s" % ph)
    for l in _links(b):
        errs.append("link/domain in body: %s" % l)
    if GREETING_RX.match(b.splitlines()[0] if b.splitlines() else ""):
        errs.append("follow-up must not open with a greeting")
    if "!" in b:
        errs.append("exclamation mark in body")
    if b.count("?") > 1:
        errs.append("more than one question")
    if re.search(r"not interested\?|no thanks|unsubscribe", b, re.I):
        errs.append("body contains the opt-out footer (send.py adds it)")
    return errs, warns


def lint_rendered(text):
    """Final message text (body + signature + footer). Only our own domain may appear, once."""
    errs = []
    if DASH_RX.search(text):
        errs.append("em/en dash in final message")
    bad = [l for l in _links(text, allow_our_domain=True)]
    for l in bad:
        errs.append("link/domain in final message: %s" % l)
    if len(re.findall(re.escape(OUR_DOMAIN), text, re.I)) > 1:
        errs.append("our domain appears more than once")
    if "linkedin" in text.lower():
        errs.append("LinkedIn in final message")
    return errs


_DRAFT_CACHE = {}


def lint_draft(item, personas=None):
    """Lint one queue/draft item (first email). `personas` = list of dicts with 'partner';
    the body is rendered once per persona so {PARTNER} is checked as a real name.
    Results are cached (the sender re-checks every queued item on every loop)."""
    personas = personas or [{"partner": "Winston"}, {"partner": "Michael"}]
    key = (item.get("subject", ""), item.get("body", ""), item.get("business", ""),
           tuple(p["partner"] for p in personas))
    hit = _DRAFT_CACHE.get(key)
    if hit is None:
        errs, warns, seen = [], [], set()
        for p in personas:
            body = (item.get("body") or "").replace("{PARTNER}", p["partner"])
            e, w = lint_first(item.get("subject", ""), body, item.get("business", ""))
            for x in e:
                if x not in seen:
                    seen.add(x)
                    errs.append(x)
            warns += [x for x in w if x not in warns]
        if len(_DRAFT_CACHE) > 5000:
            _DRAFT_CACHE.clear()
        hit = _DRAFT_CACHE[key] = (errs, warns)
    return list(hit[0]), list(hit[1])

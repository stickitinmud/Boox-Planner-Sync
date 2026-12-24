"""Dictionary-confidence reranking of OCR text. Not a gate.

Handwriting OCR (tesseract especially) returns near-miss words:
"meting", "emial", "ca11". A dictionary can rerank those toward
the word that was probably written -- but it must never act as a
gate: a word with no confident dictionary neighbour passes
through exactly as OCR read it. Names, abbreviations, numbers
and deliberate spellings are content, not errors to reject.
Nothing is dropped, nothing is blanked, no token is removed.

Replacement requires a unique best candidate with a margin over
the runner-up, so ambiguous near-misses ("San" -> can/man/pan)
stay untouched. OCR confusion substitutions (rn->m, 1->l, 0->o,
cl->d, vv->w) score better than arbitrary edits.

Wordlist: a compact bundled English/German common-word set, plus
any files named by BPS_OCR_WORDLIST (colon-separated, one word
per line, e.g. /usr/share/dict/words) when present.
BPS_OCR_DICTIONARY=off disables reranking entirely.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache

_COMMON = """
the of and a an to in is it you that he she we they i me my your his her our
this that with for on at by from as be are was were been have has had do does
did will would can could should may might must shall not no yes if then than
so but or when where what who how why all any some more most other into over
under after before between about through during each every first second third
one two three four five six seven eight nine ten day week month year today
tomorrow yesterday morning afternoon evening night monday tuesday wednesday
thursday friday saturday sunday january february march april may june july
august september october november december time hour minute date week weekend
meeting call phone email mail message text letter send sent receive reply
task tasks priority priorities check checked list note notes write written
read book buy bought sell pay paid bill invoice money bank account work home
house office school kids children family doctor dentist appointment visit
travel flight train car drive road street city town shop store market food
eat lunch dinner breakfast coffee water milk bread cheese chicken fish
happy good bad new old big small long short high low early late free busy
important urgent please thanks thank hello sorry help need want like love
make made take get got go going come came see look find give tell ask try
use used work works play start finish done open close move change add
remove delete update fix build test review plan planned schedule calendar
project report document file files computer phone screen print copy sign
contract customer client team manager boss holiday vacation birthday party
weather rain sun snow cold warm hot wind garden plant grow water clean
wash cook sleep wake walk run exercise health pain medicine sick hospital
der die das den dem des ein eine einen einem einer und oder aber ist sind
war waren ich du er sie wir ihr mein meine dein seine ihre unser nicht kein
keine ja nein wenn dann als auch noch nur schon sehr mehr viel wenig heute
morgen gestern abend nacht tag woche monat jahr zeit uhr termin besprechung
anruf telefon email nachricht brief senden arbeit zuhause haus büro schule
kinder familie arzt zahnarzt besuch reise zug auto straße stadt laden markt
essen mittagessen abendessen frühstück kaffee wasser milch brot käse
gut schlecht neu alt groß klein lang kurz hoch niedrig früh spät frei
wichtig dringend bitte danke hallo hilfe brauchen wollen machen nehmen
gehen kommen sehen finden geben sagen fragen versuchen benutzen spielen
anfang ende fertig offen schließen ändern hinzufügen löschen prüfen liste
aufgabe aufgaben notiz notizen schreiben lesen buch kaufen verkaufen zahlen
rechnung geld bank konto kunde projekt bericht dokument datei computer
vertrag team chef urlaub geburtstag wetter regen sonne schnee kalt warm
garten pflanze wachsen sauber waschen kochen schlafen laufen gesundheit
schmerz medizin krank krankenhaus montag dienstag mittwoch donnerstag
freitag samstag sonntag januar februar märz april mai juni juli august
september oktober november dezember
""".split()

_CONFUSIONS = [
    ("rn", "m"), ("cl", "d"), ("vv", "w"), ("ii", "u"), ("li", "h"),
    ("0", "o"), ("1", "l"), ("1", "i"), ("5", "s"), ("8", "b"),
    ("3", "e"), ("@", "a"), ("$", "s"),
]

_TOKEN = re.compile(r"^([^A-Za-zÄÖÜäöüß0-9@$]*)([A-Za-zÄÖÜäöüß0-9@$]+)"
                    r"([^A-Za-zÄÖÜäöüß0-9@$]*)$")


def _load_words(env=None) -> frozenset:
    env = os.environ if env is None else env
    words = {w.casefold() for w in _COMMON}
    for path in (env.get("BPS_OCR_WORDLIST") or "").split(":"):
        path = path.strip()
        if not path:
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    w = line.strip().casefold()
                    if w.isalpha():
                        words.add(w)
        except OSError:
            continue  # missing wordlist is not an error, not a gate
    return frozenset(words)


@lru_cache(maxsize=4)
def _words_cached(wordlist_env: str) -> frozenset:
    return _load_words({"BPS_OCR_WORDLIST": wordlist_env})


def dictionary_words(env=None) -> frozenset:
    env = os.environ if env is None else env
    return _words_cached(env.get("BPS_OCR_WORDLIST") or "")


def _distance(a: str, b: str, cap: int) -> int:
    """Damerau (optimal string alignment) distance, capped."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev2 = None
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1,
                         prev[j - 1] + (ca != cb))
            if (prev2 is not None and j > 1
                    and ca == b[j - 2] and a[i - 2] == cb):
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > cap:
            return cap + 1
        prev2, prev = prev, cur
    return prev[-1]


def _confusion_variants(word: str) -> set:
    out = set()
    frontier = {word}
    for _ in range(3):  # ca11 -> cal1 -> call needs two passes
        nxt = set()
        for w in frontier:
            for src, dst in _CONFUSIONS:
                if src in w:
                    nxt.add(w.replace(src, dst))
                    start = 0
                    while True:
                        k = w.find(src, start)
                        if k < 0:
                            break
                        nxt.add(w[:k] + dst + w[k + len(src):])
                        start = k + 1
        nxt -= out | {word}
        out |= nxt
        frontier = nxt
        if not frontier or len(out) > 64:
            break
    return out


def word_confidence(word: str, words=None) -> float:
    """0..1 dictionary confidence. Informational only, never a gate."""
    w = (word or "").casefold()
    words = dictionary_words() if words is None else words
    if w in words:
        return 1.0
    if len(w) < 3 or not any(c.isalpha() for c in w):
        return 0.5  # numbers/short tokens: no opinion
    cap = 1 if len(w) <= 5 else 2
    best = min((_distance(w, c, cap) for c in words
                if abs(len(c) - len(w)) <= cap), default=cap + 1)
    return max(0.0, 1.0 - best / (len(w) + 1)) if best <= cap else 0.0


def _rerank_word(core: str, words) -> str:
    if len(core) < 3 or core.isupper() or not any(c.isalpha() for c in core):
        return core
    lower = core.casefold()
    if lower in words:
        return core
    cap = 1 if len(lower) <= 5 else 2
    variants = _confusion_variants(lower)
    scored = []
    for cand in words:
        if abs(len(cand) - len(lower)) > cap:
            continue
        dist = _distance(lower, cand, cap)
        if dist > cap and cand not in variants:
            continue
        if dist > cap:
            dist = cap  # reachable purely by OCR confusions
        score = 1.0 - dist / (len(lower) + 1)
        if cand in variants:
            score += 0.1  # known OCR confusion beats arbitrary edit
        scored.append((score, cand))
    if not scored:
        return core  # not a gate: unknown word passes through
    scored.sort(reverse=True)
    best_score, best = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    if best_score < 0.75 or best_score - second < 0.08:
        return core  # ambiguous or weak: leave OCR text alone
    if core[:1].isupper():
        return best[:1].upper() + best[1:]
    return best


def rerank_text(text, env=None, words=None):
    """Dictionary-rerank OCR text; unknown words unchanged."""
    if not text:
        return text
    env = os.environ if env is None else env
    if (env.get("BPS_OCR_DICTIONARY") or "").strip().lower() in (
            "off", "none", "false", "no", "0", "disabled"):
        return text
    words = dictionary_words(env) if words is None else words
    out = []
    for token in str(text).split(" "):
        m = _TOKEN.match(token)
        if not m:
            out.append(token)
            continue
        pre, core, post = m.groups()
        out.append(pre + _rerank_word(core, words) + post)
    return " ".join(out)

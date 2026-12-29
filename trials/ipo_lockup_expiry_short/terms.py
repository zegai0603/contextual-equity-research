"""The lock-up terms rule of ``card.md`` (Lock-up table): the constants and functions of
``artifacts/quant-factory/cycle-7/c7_lockup_excerpts.py`` (text and passages) and
``c7_lockup_terms.py`` (parser, eligibility, self-check), copied unchanged but for layout, as the
card requires. ``run.py terms`` asserts that this copy gives the reference table's status, L and
unit for all 1,668 prospectuses, so the rule cannot drift once tuning starts.

Terms only: no price is opened here and no return computed. The prospectuses are untrusted
downloaded data: each is read as text with ``Path.read_text`` and nothing else is done with it;
nothing in that folder is imported or executed and nothing is written into it.
"""

# ruff: noqa: E501
from __future__ import annotations

import html
import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path("/data/contextual/artifacts/quant-factory/cycle-7")
SEC = ROOT / "sec"
# anchors: any passage a holders' lock-up can be described in
HY = r"\s*[-\u2010\u2011\u2012\u2013\u2014]?\s*"  # "lock-up", "lock up", "lock -up", "lockup", any hyphen
ANCHOR = re.compile(
    rf"(?i)lock{HY}up|locked{HY}up|stand{HY}off|leak{HY}out|restricted period|restriction period|"
    r"not to (?:\w+,? ){0,3}(?:offer|sell|dispose|transfer)|will not[^.]{0,120}(?:offer|sell|dispose|transfer)"
)
PAD, HEAD = 1500, 8000
SEP = "\n@@@@\n"  # between passages that were not adjacent in the prospectus


def text_of(path: Path) -> str:
    """Tags stripped, entities decoded, white space collapsed. A .txt is a whole submission: its first document."""
    raw = path.read_text(errors="ignore")
    if path.suffix == ".txt":
        raw = raw.split("</DOCUMENT>", 1)[0]
    raw = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]*>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(raw).replace("\xa0", " "))


def file_of(row: dict) -> Path:
    cik, acc = re.fullmatch(r"edgar/data/(\d+)/([\d-]+)\.txt", row["path"]).groups()
    stem = SEC / "prospectuses" / f"{cik}__{acc}"
    return (
        stem.with_suffix(".htm") if stem.with_suffix(".htm").exists() else stem.with_suffix(".txt")
    )


def excerpts(text: str) -> str:
    spans = [(0, min(HEAD, len(text)))]
    for m in ANCHOR.finditer(text):
        a, b = max(0, m.start() - PAD), min(len(text), m.end() + PAD)
        if a <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], b))
        else:
            spans.append((a, b))
    return SEP.join(text[a:b] for a, b in spans)


def rx(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern.replace("{HY}", HY), re.I)


WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "six": 6,
    "nine": 9,
    "twelve": 12,
    "eighteen": 18,
    "twenty-four": 24,
    "thirty-six": 36,
}
NUM = r"(?:\d{1,3}|" + "|".join(WORDS) + r")"
# 1. a length: "180 days", "180-day", "one hundred eighty (180) days", "180th day", "six months",
#    "six (6) months", "12-month", "one year". A year is twelve months.
LENGTH = re.compile(
    rf"(?<![\d,.$%])(?:(?P<days>\d{{2,3}})\s*\)?[\s-]*(?:calendar[\s-]+)?days?\b"
    rf"|(?P<months>{NUM})(?:\s*\(\s*\d{{1,2}}\s*\))?[\s-]*(?:calendar[\s-]+)?months?\b"
    rf"|(?P<years>{NUM})(?:\s*\(\s*\d\s*\))?[\s-]*years?\b|(?P<ord>\d{{2,3}})(?:st|nd|rd|th) day\b)",
    re.I,
)
# 2. what the length is counted from, looked for in the 90 characters after it ...
BASE = rx(
    r"(?:after|following|from|of|since|beginning on|commencing on)\s+(?:and including\s+)?(?:(?:the|such)\s+)?"
    r"(?:date\s+of\s+(?:this|the|our)\s+(?:final\s+)?prospectus|date\s+(?:of|on)\s+(?:this|the)\s+(?:final\s+)?prospectus"
    r"|effective\s+date|effectiveness|date\s+of\s+the\s+underwriting\s+agreement|closing\s+of\s+(?:this|the|our)\s+(?:initial\s+public\s+)?offering"
    r"|completion\s+of\s+(?:this|the|our)\s+(?:initial\s+public\s+)?offering|consummation\s+of\s+(?:this|the|our)\s+(?:initial\s+public\s+)?offering"
    r"|commencement\s+of\s+(?:sales|trading|this\s+offering|the\s+offering)|date\s+of\s+(?:this|the|our)\s+(?:initial\s+public\s+)?offering"
    r"|pricing\s+of\s+(?:this|the|our)|date\s+(?:on\s+which\s+)?(?:the\s+|our\s+)?(?:trading|shares|ordinary\s+shares|common\s+stock)|listing|this\s+offering|the\s+offering|date\s+hereof)"
)
TIER = rx(
    r"^\s*\)?\s*,?\s*in\s+the\s+case\s+of"
)  # "90 days, in the case of ..., or 120 days, in the case of ..."
# ... or the length names the lock-up itself in the 40 characters after it ("180-day lock-up period")
LOCKWORD = rx(r"lock{HY}up|locked{HY}up|stand{HY}off|restricted\s+period|restriction\s+period")
# 3. the sentence must name a holder ...
HOLDER = rx(
    r"directors?|officers?|stockholders?|shareholders?|holders?|securityholders?|equityholders?|unitholders?|"
    r"existing\s+owners?|investors?|sponsors?|affiliates|members|employees?|optionholders?|warrantholders?|founders?"
)
REFERS = rx(
    r"\b(?:they|them|such\s+(?:persons|holders|parties)|each\s+of|these\s+(?:persons|holders|agreements))\b"
)
# ... and a restriction on selling
RESTRICT = rx(
    r"lock{HY}up|locked{HY}up|stand{HY}off|restricted\s+period|not\s+to\s+(?:\w+,?\s+){0,4}(?:offer|sell|dispose|transfer|pledge)"
    r"|(?:will|may|shall)\s+not[^.]{0,200}(?:offer|sell|dispose|transfer|pledge)|restrict\w*[^.]{0,80}(?:sale|sell|transfer|dispos)"
    r"|prohibit\w*[^.]{0,80}(?:offer|sell|transfer|dispos)|agreed[^.]{0,200}\bnot\s+to\b"
)
# 4. and must not be about something else (looked for from 250 characters before the length to 60 after)
OTHER = rx(
    r"rule\s+144|rule\s+701|three[\s-]month\s+period|reporting\s+requirements|directed\s+share|reserved\s+share|friends\s+and\s+family"
    r"|option\s+to\s+purchase\s+(?:up\s+to\s+)?(?:an\s+additional|additional|[\d,]+)|over-?allotment|regulation\s+m\b|form\s+s-8"
    r"|10b5-1|quiet\s+period|research\s+report|penalty\s+bid|warrants?\s+(?:will\s+be\s+|are\s+|is\s+)?exercisable"
    r"|section\s+16|form\s+[45]\b|right\s+of\s+first\s+refusal|finra\s+rule\s+5110"
)
BEFORE, AFTER, SENTENCE_AFTER = 250, 60, 160
# a lock-up whose end can move later: the old research-blackout clause ("if during the last 17 days of the
# restricted period ..."), or any wording that the period is subject to extension or will be extended
EXTENSION = rx(
    r"last\s+17\s+days|17-day\s+period|18-day\s+period|16-day\s+period\s+beginning\s+on\s+the\s+last\s+day"
    r"|subject\s+to\s+(?:\w+\s+){0,3}?(?:exceptions\s+(?:and|or)\s+)?(?:an\s+)?extensions?\b|(?:will|shall|may)\s+be\s+(?:automatically\s+)?extended|automatic(?:ally)?\s+exten"
)
EXTENSION_CLAUSE = re.compile(
    r"(?is)(?:if\s*)?(?:\(\s*[1i]\s*\)\s*)?during\s+the\s+last\s+17\s+days.{0,900}"
)
# a blank-cheque company, by its own cover page (the first 8,000 characters)
BLANK = rx(
    r"blank\s+check|special\s+purpose\s+acquisition|trust\s+account|initial\s+business\s+combination"
)
COVER_CHARS = 8000
# early-release or staggered-release terms. Each is looked for in the lock-up passages, with the old
# extension clause cut out first, and counts only with a lock-up word (CONTEXT) within 300 characters of it.
# The underwriters' right to release shares at their discretion is in every prospectus and is not a term.
CONTEXT = rx(r"lock{HY}up|locked{HY}up|stand{HY}off")
NEAR = 300
EARLY = [
    (
        "named",
        r"early\s+(?:lock{HY}up\s+)?(?:release|expiration|expiry)\s+(?:date|day|threshold|trigger\w*|conditions?|period|provisions?)"
        r"|(?:employee|earnings|blackout|black-out|price|performance)[\s-]+(?:related\s+|based\s+|early\s+)release"
        r"|(?:threshold|triggering|measurement)\s+(?:date|day|period)|(?:first|second|third|initial|final|subsequent)\s+(?:early\s+)?release\s+(?:date|day|period|trigger\w*)",
    ),
    (
        "price condition",
        r"\d{1,3}(?:\.\d+)?\s*%\s+(?:or\s+more\s+)?(?:greater|higher|above|more|over)\s+than\s+the\s+(?:initial\s+public\s+offering|public\s+offering|offering|ipo|price)"
        r"|(?:exceeds?|at\s+least|greater\s+than|above|equals?\s+or\s+exceeds?)\s+1\d{2}\s*%\s+of\s+the\s+(?:initial\s+public\s+offering|public\s+offering|offering|ipo)\s+price",
    ),
    (
        "earnings or blackout",
        r"(?:second|first|third|two|one|three)\s+(?:full\s+)?trading\s+days?\s+(?:immediately\s+)?(?:after|following)[^.]{0,200}(?:earnings|results|quarterly|annual\s+report|form\s+10-[qk])"
        r"|\b(?:end|ends|ending|expir\w*|terminat\w*|releas\w*|early|earlier)\b[^.]{0,250}(?:trading\s+window|black-?out)"
        r"|(?:trading\s+window|black-?out)[^.]{0,250}\b(?:end|ends|ending|expir\w*|terminat\w*|releas\w*|earlier)\b"
        r"|(?:release|announcement|announce\w*)\s+of\s+(?:our\s+|its\s+|the\s+company['’]s\s+)?(?:earnings|quarterly\s+(?:financial\s+)?results|financial\s+results)",
    ),
    (
        "share released",
        r"\d{1,2}(?:\.\d+)?\s*%\s+of\s+(?:the|such|their|his|her|its|each)\s+(?:\w+\s+){0,6}?(?:shares|securities|holdings|stock)[^.;]{0,160}(?:will\s+be\s+released|shall\s+be\s+released|released\s+from|may\s+be\s+sold|will\s+expire|shall\s+expire|no\s+longer\s+(?:be\s+)?subject|become\s+eligible)"
        r"|(?:released|release|expire|terminate|may\s+sell|may\s+be\s+sold)\s+(?:\w+\s+){0,8}?(?:as\s+to|with\s+respect\s+to|up\s+to)\s+(?:an\s+additional\s+)?\d{1,2}(?:\.\d+)?\s*%"
        r"|(?:lock{HY}up|released?)[^.]{0,120}\b(?:tranches?|installments)\b|leak{HY}out",
    ),
    (
        "the earlier of",
        r"(?:earlier|earliest|sooner)\s+(?:to\s+occur\s+)?of[^.]{0,300}(?:9\d|[1-3]\d\d)\s+days\s+(?:after|following|from)\s+the\s+date\s+of\s+this\s+prospectus",
    ),
]
EARLY = [(name, rx(pattern)) for name, pattern in EARLY]
TOLERANCE = (
    5  # lengths within five days of each other are one length (180 days, 181 days, six months)
)
MIN_DAYS, MAX_DAYS = 90, 365
ABBREVIATION = re.compile(
    r"(?:\b[A-Za-z]|\b(?:Inc|Co|Corp|Ltd|LLC|L\.L\.C|L\.P|Mr|Ms|Mrs|Dr|No|Nos|U\.S|S\.A|N\.A|N\.V|plc|Messrs|Jr|Sr|St))\.$"
)
STATUSES = [
    "eligible",
    "early release",
    "shorter tier",
    "extension",
    "length outside 90-365",
    "no length",
    "blank cheque",
]


def number(word: str) -> int:
    return int(word) if word.isdigit() else WORDS[word.lower()]


def in_days(unit: str, n: int) -> int:
    return n if unit == "d" else 30 * n


def sentence_start(text: str, at: int, floor: int) -> int:
    """The start of the sentence that holds position ``at``: after the last full stop, colon, semicolon or
    bullet that is followed by a capital, a full stop after an initial or a company suffix (J.P. Morgan,
    Goldman Sachs & Co. LLC) not counting. Never earlier than ``floor``."""
    cut = floor
    for m in re.finditer(r"[.:;•]\s+(?=[A-Z“\"(])", text[floor:at]):
        if not ABBREVIATION.search(text[max(floor, floor + m.start() - 8) : floor + m.start() + 1]):
            cut = floor + m.end()
    return cut


def mentions(passage: str, why: list | None = None) -> list[dict]:
    """Every length in the passage that is a holders' lock-up length, by the card's rule."""
    out = []
    for m in LENGTH.finditer(passage):
        if m.group("days") or m.group("ord"):
            unit, n = "d", int(m.group("days") or m.group("ord"))
        elif m.group("months"):
            unit, n = "m", number(m.group("months"))
        else:
            unit, n = "m", 12 * number(m.group("years"))
        after = passage[m.end() : m.end() + 90]
        if not (BASE.search(after) or TIER.search(after) or LOCKWORD.search(after[:40])):
            continue
        start = sentence_start(passage, m.start(), max(0, m.start() - 1500))
        sentence = passage[start : m.end() + SENTENCE_AFTER]
        previous = passage[sentence_start(passage, max(0, start - 2), max(0, start - 700)) : start]
        other = OTHER.search(passage[max(0, m.start() - BEFORE) : m.end() + AFTER])
        holder = HOLDER.search(passage[start : m.end() + 60]) or (
            HOLDER.search(previous) and REFERS.search(sentence)
        )
        reason = (
            f"other: {other.group(0)}"
            if other
            else "no restriction"
            if not RESTRICT.search(sentence)
            else "no holder (the company's own lock-up, or nobody named)"
            if not holder
            else ""
        )
        if why is not None:
            why.append((f"{n}{unit}", reason or "accepted", re.sub(r"\s+", " ", sentence)[-300:]))
        if not reason:
            out.append({"unit": unit, "n": n, "sentence": re.sub(r"\s+", " ", sentence).strip()})
    return out


def lock_text(passages: list[str]) -> str:
    """Every passage after the cover that speaks of a lock-up, the extension clause left in."""
    return " ".join(p for p in passages[1:] if LOCKWORD.search(p))


def early_terms(lock: str) -> list[str]:
    lock = EXTENSION_CLAUSE.sub(" ", lock)
    return [
        name
        for name, pattern in EARLY
        if any(
            CONTEXT.search(lock[max(0, m.start() - NEAR) : m.end() + NEAR])
            for m in pattern.finditer(lock)
        )
    ]


def parse(text: str) -> dict:
    passages = text.split(SEP)
    found = [m for p in passages for m in mentions(p)]
    spelled = Counter((m["unit"], m["n"]) for m in found)
    groups: list[list[tuple[str, int]]] = []  # spellings merged into lengths
    for key in sorted(spelled, key=lambda k: in_days(*k)):
        if groups and in_days(*key) - in_days(*groups[-1][0]) <= TOLERANCE:
            groups[-1].append(key)
        else:
            groups.append([key])
    lock = lock_text(passages)
    row = {
        "mentions": len(found),
        "lengths": " ".join(f"{n}{u}x{c}" for (u, n), c in spelled.most_common()),
        "L": "",
        "unit": "",
        "shorter": 0,
        "longer": 0,
        "early": "; ".join(early_terms(lock)),
        "extension": int(
            any(
                CONTEXT.search(lock[max(0, m.start() - NEAR) : m.end() + NEAR])
                for m in EXTENSION.finditer(lock)
            )
        ),
        "blank": int(bool(BLANK.search(passages[0][:COVER_CHARS]))),
        "sentence": "",
    }
    if groups:  # the length with the most mentions, the shorter on a tie; its commonest spelling
        best = max(groups, key=lambda g: (sum(spelled[k] for k in g), -in_days(*g[0])))
        unit, n = max(best, key=lambda k: (spelled[k], -in_days(*k)))
        at = groups.index(
            best
        )  # another holders' length before L puts supply before the event day; one after L does not
        row |= {
            "L": n,
            "unit": unit,
            "shorter": int(at > 0),
            "longer": int(at < len(groups) - 1),
            "sentence": next(m["sentence"] for m in found if (m["unit"], m["n"]) == (unit, n)),
        }
    return row


def status(row: dict) -> str:
    """The card's eligibility rule, terms only; the first that applies."""
    if row["blank"]:
        return "blank cheque"
    if row["L"] == "":
        return "no length"
    if row["shorter"]:
        return "shorter tier"
    if row["early"]:
        return "early release"
    if row["extension"]:
        return "extension"
    if not MIN_DAYS <= in_days(row["unit"], int(row["L"])) <= MAX_DAYS:
        return "length outside 90-365"
    return "eligible"


def selfcheck() -> None:
    plain = (
        "Lock-Up Agreements We, our officers and directors and holders of substantially all of our common stock have agreed "
        "that, for a period of 180 days after the date of this prospectus, we and they will not offer, sell or pledge any shares. "
    )
    cases = {
        plain: ("eligible", 180),
        plain
        + "The representatives may, in their sole discretion, release all or any portion of the shares subject to the lock-up agreements at any time. ": (
            "eligible",
            180,
        ),
        plain
        + "Notwithstanding the foregoing, 25% of the shares subject to each lock-up agreement will be released from the lock-up "
        "if the closing price is at least 33% greater than the initial public offering price for 10 of 15 trading days. ": (
            "early release",
            180,
        ),
        plain
        + "The lock-up period will end ten trading days before the start of our quarterly blackout period if the lock-up would end in it. ": (
            "early release",
            180,
        ),
        plain
        + "Our other stockholders have agreed with the underwriters not to sell any shares for a period of 90 days after the date of this prospectus under their lock-up agreements. ": (
            "eligible",
            90,
        ),  # a tie goes to the shorter, and a longer tier does not exclude
        plain
        + "The 180-day restricted period under the lock-up agreements is subject to extension in certain circumstances. ": (
            "extension",
            180,
        ),
        plain
        + plain
        + "Our employees have agreed with the underwriters not to sell any shares for a period of 90 days after the date of this prospectus under their lock-up agreements. ": (
            "shorter tier",
            180,
        ),
        plain
        + "Our chief executive has agreed with the underwriters not to sell any shares for a period of twelve months after the date of this prospectus under a lock-up agreement. ": (
            "eligible",
            180,
        ),
        plain
        + "The shares purchased in the private placement will be subject to a lock-up agreement for a period of up to 180 days after the date of this prospectus. ": (
            "eligible",
            180,
        ),
        plain
        + "Under our equity plan the restricted stock units vest in two equal tranches after the lock-up period. Members cannot redeem units during black-out periods. ": (
            "eligible",
            180,
        ),
        "Our directors, officers and shareholders have agreed to a lock -up for a period of six (6) months from the closing of this offering not to sell any shares. ": (
            "eligible",
            6,
        ),
        "We have agreed that we will not offer or sell any shares for a period of 180 days after the date of this prospectus. Under Rule 144, "
        "beginning 90 days after the date of this prospectus, our affiliates may sell shares subject to the lock-up agreements. ": (
            "no length",
            "",
        ),
    }
    for text, want in cases.items():
        row = parse("cover" + SEP + text)
        assert (status(row), row["L"]) == want, (
            want,
            status(row),
            row["L"],
            row["lengths"],
            text[-160:],
        )
    assert (
        status(parse("This is a blank check company with a trust account." + SEP + plain))
        == "blank cheque"
    )


def rows() -> list[dict]:
    """The 1,668 common-stock IPOs of ``sec/list.json``, used only as the index of the files."""
    found = [r for r in json.loads((SEC / "list.json").read_text()) if r["kind"] == "common"]
    assert len(found) == 1668, len(found)
    return found


def build(row: dict) -> dict:
    """One prospectus, from the downloaded file: its parsed row with its status."""
    got = parse(excerpts(text_of(file_of(row))))
    return {
        "symbol": row["symbol"],
        "listed": row["listed"],
        "filed": row["filed"],
        "company": row["company"],
        "path": row["path"],
        **got,
        "status": status(got),
    }

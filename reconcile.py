"""Invoice reconciliation and validation layer against a fixed SQLite inventory snapshot."""

from __future__ import annotations

import datetime
import os
import re
import sqlite3
import unicodedata
from collections import Counter
from typing import Any

SEED_INVENTORY: tuple[tuple[str, int], ...] = (
    ("WidgetA", 15),
    ("WidgetB", 10),
    ("GadgetX", 5),
    ("FakeItem", 0),
)

HIGH_VALUE_THRESHOLD_CENTS = 1_000_000  # $10,000.00

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")
_REV_NUM_RE = re.compile(
    r"^(?:r|rev|revision|v|ver|version)?[\s._-]*(\d+)$", re.IGNORECASE
)
_SEVERITY_ORDER = {"block": 0, "review": 1, "note": 2}

_LEGAL_ENTITY_TOKENS = frozenset(
    {
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "co",
        "company",
        "ltd",
        "limited",
        "llc",
        "llp",
        "lp",
        "plc",
        "pllc",
        "pc",
        "gmbh",
        "ag",
        "kg",
        "ohg",
        "ug",
        "kgaa",
        "sa",
        "bv",
        "nv",
        "pty",
        "sarl",
        "srl",
        "sas",
        "spa",
        "sl",
        "slu",
        "sau",
        "snc",
        "sca",
        "oy",
        "oyj",
        "ab",
        "aps",
        "kk",
        "pte",
        "bhd",
        "sdn",
        "ulc",
        "ltda",
        "eirl",
        "sro",
        "kft",
        "zrt",
        "nyrt",
        "doo",
    }
)
_SPACED_LEGAL_SEQUENCES: tuple[tuple[str, ...], ...] = (
    ("p", "l", "l", "c"),
    ("l", "l", "c"),
    ("l", "l", "p"),
    ("p", "l", "c"),
    ("p", "c"),
    ("l", "p"),
    ("s", "a", "r", "l"),
    ("s", "a", "s"),
    ("s", "r", "l"),
    ("s", "p", "a"),
    ("s", "r", "o"),
    ("d", "o", "o"),
    ("s", "p", "z", "o", "o"),
    ("s", "a", "de", "c", "v"),
    ("s", "a", "de", "cv"),
    ("s", "a"),
    ("b", "v"),
    ("n", "v"),
)
_VENDOR_BRANCH_QUALIFIER_TOKENS = frozenset(
    {
        "us",
        "usa",
        "uk",
        "eu",
        "ca",
        "can",
        "au",
        "aus",
        "nz",
        "de",
        "fr",
        "jp",
        "cn",
        "sg",
        "hk",
        "mx",
        "br",
        "na",
        "emea",
        "apac",
        "latam",
        "americas",
        "america",
        "europe",
        "asia",
        "canada",
        "north",
        "south",
        "east",
        "west",
        "central",
        "billing",
        "ar",
        "ap",
        "receivables",
        "receivable",
        "payables",
        "payable",
        "accounting",
        "accounts",
        "treasury",
        "collections",
        "invoicing",
        "invoices",
        "remittance",
        "payments",
        "payment",
        "division",
        "div",
        "dept",
        "department",
        "branch",
        "office",
        "unit",
        "hq",
        "headquarters",
        "subsidiary",
        "desk",
    }
)
_VENDOR_BUSINESS_QUALIFIER_TOKENS = frozenset(
    {
        "intl",
        "international",
        "global",
        "finance",
        "sales",
        "ops",
        "operations",
        "corporate",
        "services",
        "service",
        "group",
        "holdings",
        "holding",
    }
)
_VENDOR_QUALIFIER_TOKENS = _VENDOR_BRANCH_QUALIFIER_TOKENS | _VENDOR_BUSINESS_QUALIFIER_TOKENS
_VENDOR_BRANCH_QUALIFIER_SEQUENCES: tuple[tuple[str, ...], ...] = (
    ("u", "s", "a"),
    ("u", "s"),
    ("u", "k"),
    ("north", "america"),
    ("south", "america"),
    ("united", "states"),
    ("united", "kingdom"),
    ("accounts", "receivable"),
    ("accounts", "payable"),
    ("billing", "department"),
    ("billing", "dept"),
    ("finance", "department"),
    ("finance", "dept"),
    ("ar", "department"),
    ("ar", "dept"),
    ("us", "division"),
    ("us", "branch"),
    ("us", "office"),
)
_VENDOR_STOP_TOKENS = frozenset({"the", "and", "of"})
_CJK_LEGAL_PREFIXES: tuple[str, ...] = (
    "一般社団法人",
    "公益社団法人",
    "株式会社",
    "有限会社",
    "合同会社",
    "合資会社",
    "合名会社",
    "医療法人",
    "주식회사",
    "유한회사",
    "합자회사",
    "합명회사",
)
_CJK_LEGAL_SUFFIXES: tuple[str, ...] = (
    "股份有限公司",
    "有限责任公司",
    "一般社団法人",
    "公益社団法人",
    "株式会社",
    "有限会社",
    "合同会社",
    "合資会社",
    "合名会社",
    "医療法人",
    "有限公司",
    "公司",
    "주식회사",
    "유한회사",
    "합자회사",
    "합명회사",
)
_VENDOR_ACRONYM_DOTS_RE = re.compile(r"(?<!\w)(?:[^\W\d_]\.){2,}(?:[^\W\d_](?!\w))?")
_VENDOR_SEP_RE = re.compile(r"[^\w]+|_+")
_VENDOR_PAREN_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]|【[^】]*】")
_VENDOR_DBA_RE = re.compile(
    r"\b(?:d/?b/?a|t/?a|a/?k/?a|f/?k/?a|c/?o|attn:?)\b", re.IGNORECASE
)
_VENDOR_MAJOR_DELIM_RE = re.compile(r"(?:\s+[-/|]\s+|:\s+)")

# Unicode homoglyph / confusable folding table (Cyrillic, Greek, Latin-ext, Unicode dashes/slashes)
_CONFUSABLE_TRANS = str.maketrans(
    {
        # Cyrillic lookalikes (lowercase after casefold)
        "\u0430": "a",  # а
        "\u0432": "b",  # в
        "\u0441": "c",  # с
        "\u0501": "d",  # ԁ
        "\u0435": "e",  # е
        "\u0451": "e",  # ё
        "\u0493": "f",  # ғ
        "\u0261": "g",  # ɡ
        "\u04bb": "h",  # һ
        "\u043d": "h",  # н
        "\u0456": "i",  # і
        "\u0457": "i",  # ї
        "\u04cf": "l",  # ӏ
        "\u0458": "j",  # ј
        "\u043a": "k",  # к
        "\u043c": "m",  # м
        "\u043e": "o",  # о
        "\u0440": "p",  # р
        "\u051b": "q",  # ԛ
        "\u0455": "s",  # ѕ
        "\u0442": "t",  # т
        "\u0475": "v",  # ѵ
        "\u051d": "w",  # ԝ
        "\u0445": "x",  # х
        "\u0443": "y",  # у
        # Greek lookalikes (lowercase after casefold)
        "\u03b1": "a",  # α
        "\u03b2": "b",  # β
        "\u03b5": "e",  # ε
        "\u03b6": "z",  # ζ
        "\u03b7": "h",  # η
        "\u03b9": "i",  # ι
        "\u03ba": "k",  # κ
        "\u03bc": "m",  # μ
        "\u03bd": "v",  # ν
        "\u03bf": "o",  # ο
        "\u03c1": "p",  # ρ
        "\u03c2": "s",  # ς
        "\u03c3": "s",  # σ
        "\u03c4": "t",  # τ
        "\u03c5": "u",  # υ
        "\u03c7": "x",  # χ
        # Non-decomposing Latin lookalikes
        "\u0131": "i",  # dotless ı
        "\u0237": "j",  # dotless ȷ
        "\u0142": "l",  # ł
        "\u00f8": "o",  # ø
        "\u0111": "d",  # đ
        "\u00df": "ss",  # ß
        "\u00e6": "ae",  # æ
        "\u0153": "oe",  # œ
        "\u017f": "s",  # long ſ
        # Unicode dashes, hyphens, slashes, quotes
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2212": "-",
        "\u2044": "/",
        "\u2215": "/",
        "\u2018": "'",
        "\u2019": "'",
    }
)

_EXPLICIT_REV_WORDS = (
    "FINAL|REVISED|REVISION|REV|AMENDED|AMENDMENT|AMEND|"
    "CORRECTED|CORRECTION|CORR|UPDATED|UPDATE|UPD|MODIFIED|MOD|"
    "DUPLICATE|DUP|COPY|DRAFT|REPLACED|REPLACEMENT|REPLACE|"
    "SUPERSEDED|REISSUED|REISSUE|RESUBMITTED|RESUBMIT|RESENT|"
    "SUPPLEMENTAL|SUPPLEMENT|SUPP|ADJUSTED|ADJ|NEW|ALT"
)
_ID_PARENS_REV_RE = re.compile(
    rf"[\s._/-]*[\(\[]\s*(?P<inner>#?\d+|{_EXPLICIT_REV_WORDS}|"
    rf"(?:REVISION|REV|R|VERSION|VER|V)[\s._/-]*\d+|[A-Z])"
    rf"(?:[\s._/-]*(?:\d+|[A-Z]))?\s*[\)\]]\s*$"
)
_ID_NUM_REV_SUFFIX_RE = re.compile(
    r"(?:[\s._/-]+|(?<=\d))(?:REVISION|REV|R|VERSION|VER|V)[\s._/-]*(\d+)$"
)
_ID_WORD_REV_SUFFIX_RE = re.compile(
    rf"[\s._/-]+(?P<suf>(?:{_EXPLICIT_REV_WORDS})(?:[\s._/-]*(?:\d+|[A-Z]))?)$"
)
_ID_V_WORD_SUFFIX_RE = re.compile(
    r"[\s._/-]+(?P<suf>(?:VERSION|VER)[\s._/-]*(?:FINAL|DRAFT|[A-Z])|V[\s._/-]+(?:FINAL|DRAFT|[A-Z]))$"
)
_ID_ROMAN_SUFFIX_RE = re.compile(r"(?<=\d)[\s._/-]+(?P<suf>II|III|IV|VI|VII|VIII|IX)$")
_ID_ALPHA_SUFFIX_RE = re.compile(r"(?<=\d)[\s._/-]*(?P<suf>[A-Z])$")
_ID_DELIM_NUM_SUFFIX_RE = re.compile(r"(?<=\d)(?P<sep>[./_# ]|-)(?P<hash>#?)(?P<num>\d+)$")
_ID_YEAR_SERIES_RE = re.compile(
    r"^(?:[^\W\d_]{1,8}(?:[-/][^\W\d_]{1,4})?[-/ ]?)?(?:19|20)\d{2}$"
)
_ID_FISCAL_YEAR_PAIR_RE = re.compile(
    r"^(?:[^\W\d_]{1,8}(?:[-/][^\W\d_]{1,4})?[-/ ]?)?(?P<y1>(?:19|20)\d{2})[-/](?P<y2>(?:(?:19|20)\d{2}|\d{2}))$"
)
_ID_PERIOD_SERIES_RE = re.compile(
    r"^(?:[^\W\d_]{1,8}(?:[-/][^\W\d_]{1,4})?[-/ ]?)?"
    r"(?:(?:19|20)\d{2}[-/](?:0[1-9]|1[0-2])(?:[-/](?:0[1-9]|[12]\d|3[01]))?"
    r"|(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:(?:0[1-9]|[12]\d|3[01]))?"
    r"|(?:19|20)\d{2}[-/]?Q[1-4])$"
)
_ID_BRANCH_SERIES_RE = re.compile(
    r"^(?:0\d{1,4}(?:[-/]0\d{1,4})?"
    r"|(?!INV(?![^\W\d_]))[^\W\d_]{1,4}(?:[-/][^\W\d_]{1,2})?[-/]?0\d{1,4}(?:[-/]0\d{1,4})?)$"
)
_ID_INV_NUM_RE = re.compile(r"^INV[\s_#-]*(\d+)$")
_ID_INV_COMPOUND_RE = re.compile(r"^INV[\s_#-]*(\d+)([-./_].+)$")
_ID_PURE_NUM_RE = re.compile(r"^(\d+)$")


def seed_inventory(db: sqlite3.Connection) -> dict[str, int]:
    """Seed only an empty demo database. An existing catalog is authoritative."""
    # audit() owns the write transaction or an isolated inference snapshot.
    # Even an empty inventory, a view, or a removed SKU must not be filled in.
    try:
        schema = db.execute(
            "SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' "
            "UNION ALL SELECT 1 FROM sqlite_temp_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1"
        ).fetchone()
        if schema is None:
            db.execute("CREATE TABLE inventory (item TEXT PRIMARY KEY, stock INTEGER)")
            db.executemany("INSERT INTO inventory (item, stock) VALUES (?, ?)", SEED_INVENTORY)
        rows = db.execute("SELECT item, stock FROM inventory").fetchall()
    except sqlite3.DatabaseError as exc:
        raise SystemExit(f"Use a database with an inventory table containing item and stock columns. {exc}") from None

    snapshot: dict[str, int] = {}
    for item, stock in rows:
        if not isinstance(item, str) or not item.strip() or "\x00" in item:
            raise SystemExit("Every inventory row needs a nonempty text item name.")
        if not _is_strict_int(stock):
            raise SystemExit(f"Provide an integer stock level for {item!r}.")
        if item in snapshot:
            raise SystemExit(f"Resolve duplicate inventory entries for {item!r}.")
        snapshot[item] = stock
    return snapshot


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _norm_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _filename(doc: dict[str, Any]) -> str:
    raw = doc.get("file")
    return os.path.basename(raw) if isinstance(raw, str) else ""


def vendor_key(vendor: str) -> str:
    """Group common company punctuation variants. Preserve the original as evidence."""
    return _norm_text(vendor.casefold().replace(",", " ").replace(".", ""))


def _is_strippable_diacritic(ch: str) -> bool:
    code = ord(ch)
    return (
        0x0300 <= code <= 0x036F
        or 0x1AB0 <= code <= 0x1AFF
        or 0x1DC0 <= code <= 0x1DFF
        or 0xFE20 <= code <= 0xFE2F
        or 0x0591 <= code <= 0x05C7
        or 0x064B <= code <= 0x065F
        or code in (0x0640, 0x0670)
    )


def _fold_confusables(text: str) -> str:
    """Fold Unicode compatibility forms, invisibles, script-safe diacritics, and homoglyphs."""
    text = unicodedata.normalize("NFKC", text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(
        ch
        for ch in text
        if unicodedata.category(ch) not in ("Cf", "Cc") and not _is_strippable_diacritic(ch)
    )
    text = unicodedata.normalize("NFC", text).casefold()
    return text.translate(_CONFUSABLE_TRANS)


_NON_LATIN_LEGAL_PREFIX_TOKENS = frozenset(
    _fold_confusables(t)
    for t in (
        *_CJK_LEGAL_PREFIXES,
        "ООО",
        "ОАО",
        "ЗАО",
        "ПАО",
        "ЕООД",
        "ООД",
        "شركة",
        "مؤسسة",
        "บริษัท",
        "חברת",
    )
)
_ALL_LEGAL_ENTITY_TOKENS = _LEGAL_ENTITY_TOKENS | _NON_LATIN_LEGAL_PREFIX_TOKENS | frozenset(
    _fold_confusables(t)
    for t in (
        *_CJK_LEGAL_SUFFIXES,
        "ЕΠΕ",
        "ΕΠΕ",
        "المحدودة",
        "ذمم",
        "شمع",
        "شمم",
        "จำกัด",
        "בעמ",
    )
)
_VENDOR_LEGAL_AND_STOP_TOKENS = _ALL_LEGAL_ENTITY_TOKENS | _VENDOR_STOP_TOKENS
_VENDOR_BRANCH_AND_LEGAL_TOKENS = _VENDOR_BRANCH_QUALIFIER_TOKENS | _VENDOR_LEGAL_AND_STOP_TOKENS
_VENDOR_GENERIC_ONLY_TOKENS = _VENDOR_LEGAL_AND_STOP_TOKENS | _VENDOR_QUALIFIER_TOKENS


def _tokenize_vendor_candidate(text: str) -> list[str]:
    work = text.replace("&", " and ")
    work = _VENDOR_ACRONYM_DOTS_RE.sub(lambda m: m.group(0).replace(".", ""), work)
    work = work.replace("'", "").replace('"', "")
    return [tok for tok in _VENDOR_SEP_RE.split(work) if tok]


def _strip_cjk_affixes(token: str) -> str:
    work = token
    changed = True
    while changed:
        changed = False
        for pre in _CJK_LEGAL_PREFIXES:
            if work.startswith(pre) and len(work) - len(pre) >= 2:
                work = work[len(pre) :]
                changed = True
                break
        if changed:
            continue
        for suf in _CJK_LEGAL_SUFFIXES:
            if work.endswith(suf) and len(work) - len(suf) >= 2:
                work = work[: -len(suf)]
                changed = True
                break
    return work


def _is_non_legal_vendor(tokens: list[str]) -> bool:
    return bool(tokens) and not all(t in _VENDOR_LEGAL_AND_STOP_TOKENS for t in tokens)


def _has_distinctive_vendor_token(tokens: list[str]) -> bool:
    return bool(tokens) and not all(t in _VENDOR_GENERIC_ONLY_TOKENS for t in tokens)


def _can_strip_qualifier(next_core: list[str], *, branch_qualifier: bool) -> bool:
    if not _is_non_legal_vendor(next_core):
        return False
    if _has_distinctive_vendor_token(next_core):
        return True
    if branch_qualifier and next_core[-1] in _ALL_LEGAL_ENTITY_TOKENS:
        return True
    return len(next_core) >= 2 and not all(
        t in _VENDOR_BRANCH_AND_LEGAL_TOKENS for t in next_core
    )


def _vendor_alias_keys(vendor: str) -> frozenset[str]:
    """Build broader normalized vendor tokens for collision detection without merging vendors."""
    raw = _norm_text(vendor)
    if not raw:
        return frozenset()
    folded = _fold_confusables(raw)
    if not folded:
        vk = vendor_key(raw)
        return frozenset({vk}) if vk else frozenset()

    candidates: set[str] = {folded}
    no_parens = _norm_text(_VENDOR_PAREN_RE.sub(" ", folded))
    if no_parens:
        candidates.add(no_parens)

    for cand in list(candidates):
        m_dba = _VENDOR_DBA_RE.search(cand)
        if m_dba:
            left = cand[: m_dba.start()].strip(" -/|:,;")
            right = cand[m_dba.end() :].strip(" -/|:,;")
            left_tokens = _tokenize_vendor_candidate(left)
            right_tokens = _tokenize_vendor_candidate(right)
            if _is_non_legal_vendor(left_tokens):
                candidates.add(left)
            if right_tokens and (
                _has_distinctive_vendor_token(right_tokens)
                or (not _is_non_legal_vendor(left_tokens) and _is_non_legal_vendor(right_tokens))
            ):
                candidates.add(right)

    for cand in list(candidates):
        parts = [
            p.strip(" -/|:,;")
            for p in _VENDOR_MAJOR_DELIM_RE.split(cand)
            if p.strip(" -/|:,;")
        ]
        if len(parts) > 1:
            first_tokens = _tokenize_vendor_candidate(parts[0])
            rest = " ".join(parts[1:])
            rest_tokens = _tokenize_vendor_candidate(rest)
            first_has_legal = any(t in _ALL_LEGAL_ENTITY_TOKENS for t in first_tokens)
            rest_only_branch = bool(rest_tokens) and all(
                t in _VENDOR_BRANCH_QUALIFIER_TOKENS | _VENDOR_STOP_TOKENS
                for t in rest_tokens
            )
            first_only_branch = bool(first_tokens) and all(
                t in _VENDOR_BRANCH_QUALIFIER_TOKENS | _VENDOR_STOP_TOKENS
                for t in first_tokens
            )
            if _has_distinctive_vendor_token(first_tokens) or (
                _is_non_legal_vendor(first_tokens)
                and (first_has_legal or (rest_only_branch and not first_only_branch))
            ):
                candidates.add(parts[0])
            elif _has_distinctive_vendor_token(rest_tokens) or (
                first_only_branch and _is_non_legal_vendor(rest_tokens)
            ):
                candidates.add(rest)

    full_tokens = _tokenize_vendor_candidate(folded)
    keys: set[str] = set()
    if full_tokens:
        keys.add("".join(full_tokens))
    else:
        compact = re.sub(r"\s+", "", folded)
        if compact:
            keys.add(compact)

    def _emit_core_keys(initial_tokens: list[str]) -> None:
        if not initial_tokens:
            return
        if _is_non_legal_vendor(initial_tokens):
            keys.add("".join(initial_tokens))

        core = list(initial_tokens)
        if len(core) > 1 and core[0] == "the":
            next_core = core[1:]
            if _is_non_legal_vendor(next_core):
                core = next_core
                keys.add("".join(core))

        while len(core) > 1 and core[0] in _NON_LATIN_LEGAL_PREFIX_TOKENS:
            next_core = core[1:]
            if _is_non_legal_vendor(next_core):
                core = next_core
                keys.add("".join(core))
            else:
                break

        changed = True
        while changed and len(core) > 1:
            changed = False
            for seq in _SPACED_LEGAL_SEQUENCES:
                seq_len = len(seq)
                if len(core) > seq_len and tuple(core[-seq_len:]) == seq:
                    next_core = core[:-seq_len]
                    if len(next_core) > 1 and next_core[-1] == "and":
                        next_core = next_core[:-1]
                    if _is_non_legal_vendor(next_core):
                        core = next_core
                        keys.add("".join(core))
                        changed = True
                        break
            if changed:
                continue

            if core[-1] in _ALL_LEGAL_ENTITY_TOKENS:
                next_core = core[:-1]
                if len(next_core) > 1 and next_core[-1] == "and":
                    next_core = next_core[:-1]
                if _is_non_legal_vendor(next_core):
                    core = next_core
                    keys.add("".join(core))
                    changed = True
                    continue

            for seq in _VENDOR_BRANCH_QUALIFIER_SEQUENCES:
                seq_len = len(seq)
                if len(core) > seq_len and tuple(core[-seq_len:]) == seq:
                    next_core = core[:-seq_len]
                    if len(next_core) > 1 and next_core[-1] == "and":
                        next_core = next_core[:-1]
                    if _can_strip_qualifier(next_core, branch_qualifier=True):
                        core = next_core
                        keys.add("".join(core))
                        changed = True
                        break
            if changed:
                continue

            if core[-1] in _VENDOR_BRANCH_QUALIFIER_TOKENS or (
                core[-1].isdigit() and len(core[-1]) <= 2
            ):
                next_core = core[:-1]
                if len(next_core) > 1 and next_core[-1] == "and":
                    next_core = next_core[:-1]
                if _can_strip_qualifier(next_core, branch_qualifier=True):
                    core = next_core
                    keys.add("".join(core))
                    changed = True
                    continue

            if core[-1] in _VENDOR_BUSINESS_QUALIFIER_TOKENS:
                next_core = core[:-1]
                if len(next_core) > 1 and next_core[-1] == "and":
                    next_core = next_core[:-1]
                if _can_strip_qualifier(next_core, branch_qualifier=False):
                    core = next_core
                    keys.add("".join(core))
                    changed = True

    for cand in candidates:
        tokens = _tokenize_vendor_candidate(cand)
        if not tokens:
            continue
        _emit_core_keys(tokens)
        cjk_stripped = [_strip_cjk_affixes(tok) for tok in tokens]
        if cjk_stripped != tokens:
            _emit_core_keys(cjk_stripped)

    return frozenset(keys)


def _canonicalize_id_prefix(work: str) -> str:
    m_inv = _ID_INV_NUM_RE.match(work)
    if m_inv:
        return "INV-" + (m_inv.group(1).lstrip("0") or "0")
    m_num = _ID_PURE_NUM_RE.match(work)
    if m_num:
        return "INV-" + (m_num.group(1).lstrip("0") or "0")
    m_comp = _ID_INV_COMPOUND_RE.match(work)
    if m_comp:
        digits = m_comp.group(1).lstrip("0") or "0"
        rest = re.sub(r"[\s_]+", "-", m_comp.group(2))
        return f"INV-{digits}{rest}"
    return re.sub(r"[\s_]+", "-", work)


def _is_unambiguous_series_suffix(
    candidate: str, sep: str, hash_sign: str, num: str
) -> bool:
    """Return True only when candidate+sep+num is an unambiguous fiscal/branch/year series."""
    if hash_sign or sep not in ("-", "/"):
        return False
    if len(num) >= 3:
        if _ID_YEAR_SERIES_RE.fullmatch(candidate) or _ID_PERIOD_SERIES_RE.fullmatch(candidate):
            return True
        m_fy = _ID_FISCAL_YEAR_PAIR_RE.fullmatch(candidate)
        if m_fy:
            y1 = int(m_fy.group("y1"))
            y2_s = m_fy.group("y2")
            y2 = int(y2_s)
            if (len(y2_s) == 4 and y2 == y1 + 1) or (
                len(y2_s) == 2 and y2 == (y1 + 1) % 100
            ):
                return True
    if len(num) >= 4 and _ID_BRANCH_SERIES_RE.fullmatch(candidate):
        return True
    return False


def _normalized_final_stems(stem: str) -> set[str]:
    """Normalize separators and leading zeros on a final invoice stem for collision matching."""
    if not stem:
        return set()
    norm = re.sub(r"[/._\s]+", "-", stem)
    norm = re.sub(r"\d+", lambda m: m.group(0).lstrip("0") or "0", norm)
    out = {norm}
    if norm and norm[0].isdigit():
        out.add(f"INV-{norm}")
    return out


def _invoice_collision_stems(raw_id: Any) -> tuple[str, frozenset[str], frozenset[str], list[str], bool]:
    """Extract canonical stem, collision stems, exact-parent prefixes, stripped suffixes, and explicit-rev flag."""
    folded = _fold_confusables(_norm_text(raw_id)).lstrip("#").strip().upper()
    if not folded:
        return "", frozenset(), frozenset(), [], False

    suffixes: list[str] = []
    stems: set[str] = set()
    parent_prefixes: set[str] = set()
    explicit_rev = False
    work = folded

    while work:
        stems.add(_canonicalize_id_prefix(work))

        m = _ID_PARENS_REV_RE.search(work)
        if m:
            candidate = work[: m.start()].rstrip(" ._/-")
            if any(ch.isdigit() for ch in candidate):
                suffixes.append(_norm_text(m.group("inner")))
                explicit_rev = True
                work = candidate
                continue

        m = _ID_NUM_REV_SUFFIX_RE.search(work)
        if m:
            candidate = work[: m.start()].rstrip(" ._/-")
            if any(ch.isdigit() for ch in candidate):
                suffixes.append(f"R{int(m.group(1))}")
                explicit_rev = True
                work = candidate
                continue

        m = _ID_WORD_REV_SUFFIX_RE.search(work)
        if m:
            candidate = work[: m.start()].rstrip(" ._/-")
            if any(ch.isdigit() for ch in candidate):
                suffixes.append(_norm_text(m.group("suf")))
                explicit_rev = True
                work = candidate
                continue

        m = _ID_V_WORD_SUFFIX_RE.search(work)
        if m:
            candidate = work[: m.start()].rstrip(" ._/-")
            if any(ch.isdigit() for ch in candidate):
                suffixes.append(_norm_text(m.group("suf")))
                explicit_rev = True
                work = candidate
                continue

        m = _ID_ROMAN_SUFFIX_RE.search(work)
        if m:
            candidate = work[: m.start()].rstrip(" ._/-")
            if any(ch.isdigit() for ch in candidate):
                suffixes.append(m.group("suf"))
                work = candidate
                continue

        m = _ID_ALPHA_SUFFIX_RE.search(work)
        if m:
            candidate = work[: m.start()].rstrip(" ._/-")
            if any(ch.isdigit() for ch in candidate):
                suffixes.append(m.group("suf"))
                work = candidate
                continue

        m = _ID_DELIM_NUM_SUFFIX_RE.search(work)
        if m:
            candidate = work[: m.start()].rstrip(" ._/-#")
            sep = m.group("sep")
            hash_sign = m.group("hash")
            num = m.group("num")
            if any(ch.isdigit() for ch in candidate):
                # Preserve distinct fiscal/branch/year sequence IDs while still flagging
                # if an exact base or short-suffix invoice exists for that prefix.
                if _is_unambiguous_series_suffix(candidate, sep, hash_sign, num):
                    parent = _canonicalize_id_prefix(candidate)
                    if parent:
                        parent_prefixes.add(parent)
                        alt_parent = re.sub(r"[/._\s]+", "-", parent)
                        if alt_parent:
                            parent_prefixes.add(alt_parent)
                    break
                suffixes.append(f"{sep}{hash_sign}{num}".strip())
                work = candidate
                continue

        break

    stem = _canonicalize_id_prefix(work)
    if stem:
        stems.add(stem)
        stems.update(_normalized_final_stems(stem))

    suffixes.reverse()
    return stem, frozenset(stems), frozenset(parent_prefixes), suffixes, explicit_rev


def _invoice_stem(raw_id: Any) -> tuple[str, list[str], bool]:
    """Extract canonical invoice stem and stripped revision/variant suffixes."""
    stem, _, _, suffixes, explicit_rev = _invoice_collision_stems(raw_id)
    return stem, suffixes, explicit_rev


def _revision_label(doc: dict[str, Any]) -> str:
    rev = doc.get("revision")
    return rev.strip() if isinstance(rev, str) else ""


def _revision_rank(doc: dict[str, Any]) -> tuple[int, int, str]:
    rev = _revision_label(doc)
    if not rev:
        return (0, 0, "")
    match = _REV_NUM_RE.match(rev)
    if match:
        return (1, int(match.group(1)), "")
    upper = _norm_text(rev).upper()
    if upper == "FINAL":
        return (3, 0, "FINAL")
    return (2, 0, upper)


def _is_nonnumeric_revision(doc: dict[str, Any]) -> bool:
    rev = _revision_label(doc)
    return bool(rev) and _REV_NUM_RE.match(rev) is None


def _parse_iso_date(value: Any) -> datetime.date | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _ISO_DATE_RE.match(text):
        return None
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def _format_money(cents: int, currency: str) -> str:
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    code = currency.upper() if isinstance(currency, str) and _CURRENCY_RE.match(currency.strip()) else ""
    if whole.bit_length() > 13000:
        approx_exp = int(whole.bit_length() * 0.3010299956639812)
        body = f"~10^{approx_exp}"
    else:
        body = f"{whole:,}.{frac:02d}"
    if code == "USD":
        return f"{sign}${body}"
    if code:
        return f"{sign}{code} {body}"
    return f"{sign}{body}"


def _format_signed_money(cents: int, currency: str) -> str:
    prefix = "+" if cents > 0 else ""
    return f"{prefix}{_format_money(cents, currency)}"


def _extract_optional_int(doc: dict[str, Any], key: str, default: int = 0) -> tuple[int | None, bool]:
    val = doc.get(key)
    if val is None:
        return default, True
    if _is_strict_int(val):
        return val, True
    return None, False


def _typed_key(value: Any) -> tuple[type, Any]:
    return (type(value), value)


def _safe_sort_repr(value: Any) -> tuple[int, Any]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (0, value)
    return (1, str(value))


def _canonical_lines(doc: dict[str, Any]) -> list[tuple[str, tuple[type, Any], tuple[type, Any]]] | None:
    lines = doc.get("lines")
    if not isinstance(lines, list):
        return None
    items: list[tuple[str, tuple[type, Any], tuple[type, Any]]] = []
    for line in lines:
        if not isinstance(line, dict):
            return None
        sku = line.get("sku").strip() if isinstance(line.get("sku"), str) else ""
        qty = line.get("qty")
        unit = line.get("unit")
        items.append((sku, _typed_key(qty), _typed_key(unit)))
    items.sort(
        key=lambda t: (
            t[0],
            t[1][0].__name__,
            _safe_sort_repr(t[1][1]),
            t[2][0].__name__,
            _safe_sort_repr(t[2][1]),
        )
    )
    return items


def _check_active_docs_consistency(
    active_docs: list[dict[str, Any]],
    issues: list[dict[str, str]],
) -> bool:
    """Return whether the active copies can share a single validation result."""
    if len(active_docs) < 2:
        return True

    conflicts: list[str] = []

    vendors = {_norm_text(d.get("vendor")).casefold() for d in active_docs}
    if len(vendors) > 1:
        conflicts.append("vendor")

    dates = {
        _typed_key(d.get("date").strip() if isinstance(d.get("date"), str) else d.get("date"))
        for d in active_docs
    }
    if len(dates) > 1:
        conflicts.append("invoice date")

    dues = {
        _typed_key(d.get("due").strip() if isinstance(d.get("due"), str) else d.get("due"))
        for d in active_docs
    }
    if len(dues) > 1:
        conflicts.append("due date")

    currencies = {
        _typed_key(
            d.get("currency").strip().upper()
            if isinstance(d.get("currency"), str)
            else d.get("currency")
        )
        for d in active_docs
    }
    if len(currencies) > 1:
        conflicts.append("currency")

    line_sigs = [_canonical_lines(d) for d in active_docs]
    lines_agree = all(sig == line_sigs[0] for sig in line_sigs[1:])
    if not lines_agree:
        conflicts.append("line items")

    subtotals = {_typed_key(d.get("subtotal")) for d in active_docs if d.get("subtotal") is not None}
    if len(subtotals) > 1:
        conflicts.append("subtotal")

    taxes = {_typed_key(0 if d.get("tax") is None else d.get("tax")) for d in active_docs}
    if len(taxes) > 1:
        conflicts.append("tax")

    shippings = {_typed_key(0 if d.get("shipping") is None else d.get("shipping")) for d in active_docs}
    if len(shippings) > 1:
        conflicts.append("shipping")

    totals = {_typed_key(d.get("total")) for d in active_docs}
    if len(totals) > 1:
        conflicts.append("total")

    files = [_filename(d) or "<unnamed>" for d in active_docs]
    if conflicts:
        field_list = ", ".join(conflicts)
        issues.append(
            {
                "code": "document_conflict",
                "level": "block",
                "message": (
                    f"Conflicting values across {', '.join(files)} for: {field_list}."
                ),
            }
        )
        return False

    formats = Counter(d.get("format", "unknown") for d in active_docs)
    if len(formats) > 1:
        issues.append(
            {
                "code": "cross_format_match",
                "level": "note",
                "message": (
                    f"Cross-format documents agree ({', '.join(files)})."
                ),
            }
        )

    if any(count > 1 for count in formats.values()):
        issues.append(
            {
                "code": "duplicate_document",
                "level": "review",
                "message": (
                    f"Duplicate same-format documents found ({', '.join(files)}); verify only one is paid."
                ),
            }
        )

    return True


def _dedupe_and_sort_issues(issues: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict[str, str]] = []
    for issue in issues:
        key = (issue["level"], issue["code"], issue["message"])
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    unique.sort(key=lambda item: _SEVERITY_ORDER.get(item["level"], 99))
    return unique


def _status_from_issues(issues: list[dict[str, str]]) -> str:
    levels = {issue["level"] for issue in issues}
    if "block" in levels:
        return "blocked"
    if "review" in levels:
        return "review"
    return "clear"


def _consume_source_issues(
    active_docs: list[dict[str, Any]],
    superseded_docs: list[dict[str, Any]],
    issues: list[dict[str, str]],
) -> None:
    """Consume optional reader-reported source_issues using reconcile's issue shape."""
    for doc, is_superseded in (
        *((d, False) for d in active_docs),
        *((d, True) for d in superseded_docs),
    ):
        raw_issues = doc.get("source_issues")
        if raw_issues is None:
            continue
        fname = _filename(doc) or "document"
        if not isinstance(raw_issues, list):
            issues.append(
                {
                    "code": "invalid_source_issues",
                    "level": "review" if is_superseded else "block",
                    "message": f"Malformed source_issues metadata in {fname}.",
                }
            )
            continue
        for entry in raw_issues:
            if not isinstance(entry, dict):
                text = _norm_text(entry)
                issues.append(
                    {
                        "code": "source_issue",
                        "level": "review",
                        "message": text or f"Source issue reported by reader for {fname}.",
                    }
                )
                continue
            code = _norm_text(entry.get("code")) or "source_issue"
            raw_level = _norm_text(entry.get("level")).lower()
            if is_superseded:
                level = "review"
            elif raw_level == "block":
                level = "block"
            else:
                # Fail closed: any active source issue with 'review' or an unexpected/missing
                # level prevents silent automatic payment.
                level = "review"
            message = _norm_text(entry.get("message")) or (
                f"Source issue '{code}' reported for {fname}."
            )
            if is_superseded and fname not in message:
                message = f"Superseded {fname}: {message}"
            issues.append({"code": code, "level": level, "message": message})


def _reconcile_group(
    group_docs: list[dict[str, Any]],
    inventory: dict[str, int],
) -> dict[str, Any]:
    # Order docs: latest revision FIRST, then ascending filename (leaving input dicts untouched).
    ranks_desc = sorted({_revision_rank(d) for d in group_docs}, reverse=True)
    ordered_docs: list[dict[str, Any]] = []
    for rank in ranks_desc:
        same_rank = [d for d in group_docs if _revision_rank(d) == rank]
        same_rank.sort(key=_filename)
        ordered_docs.extend(same_rank)

    top_rank = ranks_desc[0]
    active_docs = [d for d in ordered_docs if _revision_rank(d) == top_rank]
    superseded_docs = [d for d in ordered_docs if _revision_rank(d) != top_rank]
    primary = active_docs[0]

    inv_id = _norm_text(primary.get("id"))
    vendor = _norm_text(primary.get("vendor"))
    issues: list[dict[str, str]] = []

    # 1. Revision handling (never pay both; never auto-clear standalone or non-numeric revisions).
    if superseded_docs:
        latest_rev = _revision_label(primary) or "revised"
        earlier_desc = ", ".join(
            f"{_revision_label(d) or 'original'} ({_filename(d) or 'unnamed'})"
            for d in superseded_docs
        )
        issues.append(
            {
                "code": "revised_invoice",
                "level": "review",
                "message": (
                    f"Revision {latest_rev} supersedes {earlier_desc}; review changes and do not pay both."
                ),
            }
        )
        if any(_is_nonnumeric_revision(d) for d in ordered_docs):
            non_empty_ranks = {r for r in ranks_desc if r[0] != 0}
            if len(non_empty_ranks) > 1:
                issues.append(
                    {
                        "code": "ambiguous_revision",
                        "level": "review",
                        "message": (
                            "Non-numeric revision labels cannot be ordered automatically; "
                            "confirm which version is authoritative before paying."
                        ),
                    }
                )
    elif _revision_label(primary):
        latest_rev = _revision_label(primary)
        issues.append(
            {
                "code": "revised_invoice",
                "level": "review",
                "message": (
                    f"Invoice carries revision {latest_rev} without an earlier version in this batch; "
                    "confirm the original and amendment before paying."
                ),
            }
        )
    else:
        id_stem, id_suffixes, has_explicit_rev_suffix = _invoice_stem(inv_id)
        if has_explicit_rev_suffix:
            issues.append(
                {
                    "code": "revised_invoice",
                    "level": "review",
                    "message": (
                        f"Invoice ID '{inv_id}' carries revision/status suffix "
                        f"({', '.join(id_suffixes)}); confirm against base invoice {id_stem} before paying."
                    ),
                }
            )

    # 2. Cross-format agreement / same-revision conflict detection.
    if not _check_active_docs_consistency(active_docs, issues):
        # A conflict has no authoritative copy. Keep each claim and its own
        # findings, without adding together alternative quantities or prices.
        claims = []
        for doc in active_docs:
            checked = _validate_copies([doc], [], inventory)
            claims.append({"file": doc["file"], "currency": doc["currency"],
                           "stated": doc["total"], **checked})
            for finding in checked["issues"]:
                issues.append({**finding, "message": f"{doc['file']}: {finding['message']}"})
        _consume_source_issues([], superseded_docs, issues)
        return {
            "id": min(_norm_text(d.get("id")) for d in active_docs),
            "vendor": min(_norm_text(d.get("vendor")) for d in active_docs),
            "docs": ordered_docs, "disputed": claims, "computed": None, "variance": None,
            "stock": [{"file": d["file"], **row} for d in claims for row in d["stock"]],
            "issues": _dedupe_and_sort_issues(issues), "status": "blocked",
        }
    checked = _validate_copies(active_docs, superseded_docs, inventory)
    issues = _dedupe_and_sort_issues(issues + checked["issues"])
    return {"id": inv_id, "vendor": vendor, "docs": ordered_docs, **checked,
            "issues": issues, "status": _status_from_issues(issues)}


def _validate_copies(active_docs, superseded_docs, inventory):
    """Validate one claim, optionally backed by several agreeing documents."""
    primary = active_docs[0]
    inv_id = _norm_text(primary.get("id"))
    vendor = _norm_text(primary.get("vendor"))
    issues = []
    for doc in active_docs:
        for position, line in enumerate(doc.get("lines") or [], 1):
            if (
                isinstance(line, dict)
                and "stated" in line
                and line["stated"] is not None
                and _is_strict_int(line.get("qty"))
                and _is_strict_int(line.get("unit"))
                and (
                    not _is_strict_int(line["stated"])
                    or line["stated"] != line["qty"] * line["unit"]
                )
            ):
                issues.append({"code": "line_mismatch", "level": "block",
                               "message": f"{_filename(doc)} line {position} differs from quantity times unit price."})

    # 2b. Reader-reported source_issues (fail closed so no suspect record is paid).
    _consume_source_issues(active_docs, superseded_docs, issues)

    # 3. Core metadata & date validation (no clock-based overdue checks, ignore Net terms vs due date).
    if not inv_id:
        issues.append(
            {
                "code": "missing_id",
                "level": "block",
                "message": "Invoice number is missing.",
            }
        )
    if not vendor_key(vendor):
        issues.append(
            {
                "code": "missing_vendor",
                "level": "block",
                "message": "Vendor name is missing.",
            }
        )

    inv_date = _parse_iso_date(primary.get("date"))
    if inv_date is None:
        issues.append(
            {
                "code": "invalid_date",
                "level": "block",
                "message": "Invoice date is missing or invalid.",
            }
        )

    due_date = _parse_iso_date(primary.get("due"))
    if due_date is None:
        issues.append(
            {
                "code": "invalid_due_date",
                "level": "block",
                "message": "Due date is missing or invalid.",
            }
        )
    elif inv_date is not None and due_date < inv_date:
        issues.append(
            {
                "code": "due_before_date",
                "level": "block",
                "message": f"Due date ({due_date.isoformat()}) is earlier than invoice date ({inv_date.isoformat()}).",
            }
        )

    raw_currency = primary.get("currency")
    currency = raw_currency.strip().upper() if isinstance(raw_currency, str) else ""
    if not _CURRENCY_RE.match(currency):
        issues.append(
            {
                "code": "invalid_currency",
                "level": "block",
                "message": "Currency is missing or invalid.",
            }
        )
    elif currency != "USD":
        issues.append(
            {
                "code": "non_usd_currency",
                "level": "review",
                "message": f"Invoice is billed in {currency} rather than USD; verify FX rate and approval threshold.",
            }
        )

    # 4. Line items, SKU aggregation, and arithmetic.
    raw_lines = primary.get("lines")
    sku_totals: dict[str, int] = {}
    lines_subtotal = 0

    if not isinstance(raw_lines, list) or len(raw_lines) == 0:
        issues.append(
            {
                "code": "missing_lines",
                "level": "block",
                "message": "Invoice has no line items.",
            }
        )
    else:
        for idx, line in enumerate(raw_lines, start=1):
            if not isinstance(line, dict):
                issues.append(
                    {
                        "code": "invalid_line",
                        "level": "block",
                        "message": f"Line {idx} is malformed.",
                    }
                )
                continue

            raw_sku = line.get("sku")
            sku = raw_sku.strip() if isinstance(raw_sku, str) else ""
            qty = line.get("qty")
            unit = line.get("unit")

            if not sku:
                issues.append(
                    {
                        "code": "invalid_line",
                        "level": "block",
                        "message": f"Line {idx} is missing an item SKU.",
                    }
                )

            qty_ok = _is_strict_int(qty)
            unit_ok = _is_strict_int(unit)

            if not qty_ok:
                issues.append(
                    {
                        "code": "invalid_line",
                        "level": "block",
                        "message": f"Line {idx} ({sku or 'unknown SKU'}) has an invalid quantity.",
                    }
                )
            elif qty <= 0:
                issues.append(
                    {
                        "code": "invalid_quantity",
                        "level": "block",
                        "message": f"Item '{sku or f'line {idx}'}' has non-positive quantity ({qty}).",
                    }
                )

            if not unit_ok:
                issues.append(
                    {
                        "code": "invalid_line",
                        "level": "block",
                        "message": f"Line {idx} ({sku or 'unknown SKU'}) has an invalid unit price.",
                    }
                )
            elif unit < 0:
                issues.append(
                    {
                        "code": "invalid_unit_price",
                        "level": "block",
                        "message": f"Item '{sku or f'line {idx}'}' has a negative unit price ({_format_money(unit, currency)}).",
                    }
                )
            elif unit == 0:
                issues.append(
                    {
                        "code": "zero_unit_price",
                        "level": "review",
                        "message": f"Item '{sku or f'line {idx}'}' has a zero unit price; verify if intentional.",
                    }
                )

            if sku:
                if sku not in sku_totals:
                    sku_totals[sku] = 0
                if qty_ok:
                    sku_totals[sku] += qty

            if qty_ok and unit_ok:
                lines_subtotal += qty * unit

    tax, tax_ok = _extract_optional_int(primary, "tax", default=0)
    if not tax_ok or tax is None:
        issues.append(
            {
                "code": "invalid_amount",
                "level": "block",
                "message": "Tax amount is invalid.",
            }
        )
        tax = 0
    elif tax < 0:
        issues.append(
            {
                "code": "invalid_amount",
                "level": "block",
                "message": f"Tax amount cannot be negative ({_format_money(tax, currency)}).",
            }
        )

    shipping, shipping_ok = _extract_optional_int(primary, "shipping", default=0)
    if not shipping_ok or shipping is None:
        issues.append(
            {
                "code": "invalid_amount",
                "level": "block",
                "message": "Shipping amount is invalid.",
            }
        )
        shipping = 0
    elif shipping < 0:
        issues.append(
            {
                "code": "invalid_amount",
                "level": "block",
                "message": f"Shipping amount cannot be negative ({_format_money(shipping, currency)}).",
            }
        )

    # Validate explicit subtotal (check all agreeing active docs so omitted PDF subtotals don't mask mismatches).
    for doc in active_docs:
        stated_sub = doc.get("subtotal")
        if stated_sub is None:
            continue
        if not _is_strict_int(stated_sub):
            issues.append(
                {
                    "code": "invalid_amount",
                    "level": "block",
                    "message": "Stated subtotal is invalid.",
                }
            )
        elif stated_sub != lines_subtotal:
            issues.append(
                {
                    "code": "subtotal_mismatch",
                    "level": "block",
                    "message": (
                        f"Stated subtotal ({_format_money(stated_sub, currency)}) does not match "
                        f"line item sum ({_format_money(lines_subtotal, currency)})."
                    ),
                }
            )

    computed = lines_subtotal + tax + shipping
    stated_total = primary.get("total")
    total_ok = _is_strict_int(stated_total)
    if not total_ok:
        issues.append(
            {
                "code": "invalid_amount",
                "level": "block",
                "message": "Invoice total is missing or invalid.",
            }
        )
        variance = -computed
    else:
        variance = stated_total - computed
        if stated_total <= 0:
            issues.append(
                {
                    "code": "invalid_amount",
                    "level": "block",
                    "message": f"Invoice total must be positive (stated {_format_money(stated_total, currency)}).",
                }
            )
        if variance != 0:
            issues.append(
                {
                    "code": "total_mismatch",
                    "level": "block",
                    "message": (
                        f"Stated total ({_format_money(stated_total, currency)}) differs from "
                        f"computed total ({_format_money(computed, currency)}) by "
                        f"{_format_signed_money(variance, currency)}."
                    ),
                }
            )

    if (
        computed <= 0
        and isinstance(raw_lines, list)
        and len(raw_lines) > 0
        and (not total_ok or stated_total > 0)
    ):
        issues.append(
            {
                "code": "invalid_amount",
                "level": "block",
                "message": f"Computed invoice total must be positive ({_format_money(computed, currency)}).",
            }
        )

    # 5. High-value VP approval threshold (>$10,000 USD).
    effective_amount = max(stated_total, computed) if total_ok else computed
    if currency == "USD" and effective_amount > HIGH_VALUE_THRESHOLD_CENTS:
        issues.append(
            {
                "code": "high_value",
                "level": "review",
                "message": (
                    f"Invoice amount ({_format_money(effective_amount, currency)}) exceeds "
                    f"$10,000.00 approval threshold."
                ),
            }
        )

    # 6. Inventory snapshot check (summed by SKU, never decremented across invoices).
    stock: list[dict[str, Any]] = []
    for sku, qty in sku_totals.items():
        available = inventory.get(sku)
        stock.append({"sku": sku, "qty": qty, "available": available})
        if available is None:
            issues.append(
                {
                    "code": "unknown_item",
                    "level": "block",
                    "message": f"Item '{sku}' is not in inventory.",
                }
            )
        elif qty > 0:
            if available <= 0:
                issues.append(
                    {
                        "code": "out_of_stock",
                        "level": "block",
                        "message": f"Item '{sku}' has {available} units available in inventory (requested {qty}).",
                    }
                )
            elif qty > available:
                issues.append(
                    {
                        "code": "insufficient_stock",
                        "level": "block",
                        "message": f"Requested {qty} of '{sku}', but only {available} available in inventory.",
                    }
                )

    # 7. OCR / extraction corrections across active documents.
    corrections: list[str] = []
    seen_corr: set[str] = set()
    for doc in active_docs:
        doc_corr = doc.get("corrections")
        if isinstance(doc_corr, list):
            for entry in doc_corr:
                text = _norm_text(entry)
                if text and text not in seen_corr:
                    seen_corr.add(text)
                    corrections.append(text)
    if corrections:
        summary = "; ".join(corrections[:3])
        if len(corrections) > 3:
            summary += f"; +{len(corrections) - 3} more"
        issues.append(
            {
                "code": "ocr_corrections",
                "level": "review",
                "message": f"OCR/text corrections were applied ({summary}); verify extracted values.",
            }
        )

    return {
        "computed": computed,
        "variance": variance,
        "stock": stock,
        "issues": _dedupe_and_sort_issues(issues),
    }


def _load_prior_ledger(
    db: sqlite3.Connection,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Read prior decision/payment identities indexed by canonical invoice stems and exact IDs."""
    tables = {
        str(row[0])
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('decisions', 'mock_payments')"
        ).fetchall()
    }
    if not tables:
        return {"by_stem": {}, "by_parent": {}}

    records: dict[tuple[str, str], dict[str, Any]] = {}

    if "decisions" in tables:
        cols = {str(row[1]) for row in db.execute("PRAGMA table_info(decisions)").fetchall()}
        if {"vendor_key", "invoice"} <= cols:
            has_vendor = "vendor" in cols
            has_outcome = "outcome" in cols
            select_cols = [
                "vendor_key",
                "vendor" if has_vendor else "vendor_key",
                "invoice",
                "outcome" if has_outcome else "''",
            ]
            for raw_vk, raw_vendor, raw_inv, outcome in db.execute(
                f"SELECT DISTINCT {', '.join(select_cols)} FROM decisions"
            ).fetchall():
                vk_str = _norm_text(raw_vk)
                vendor_str = _norm_text(raw_vendor) or vk_str
                inv_str = _norm_text(raw_inv).upper()
                if not inv_str:
                    continue
                rec_key = (vk_str, inv_str)
                rec = records.get(rec_key)
                if rec is None:
                    rec = {
                        "raw_vk": vk_str,
                        "exact_vk": vendor_key(vk_str),
                        "vendor": vendor_str,
                        "alias_keys": set(_vendor_alias_keys(vk_str) | _vendor_alias_keys(vendor_str)),
                        "invoice": inv_str,
                        "paid": False,
                        "outcomes": set(),
                    }
                    records[rec_key] = rec
                else:
                    rec["alias_keys"].update(_vendor_alias_keys(vendor_str))
                if outcome:
                    rec["outcomes"].add(str(outcome))

    if "mock_payments" in tables:
        cols = {str(row[1]) for row in db.execute("PRAGMA table_info(mock_payments)").fetchall()}
        if {"vendor_key", "invoice"} <= cols:
            for raw_vk, raw_inv in db.execute(
                "SELECT DISTINCT vendor_key, invoice FROM mock_payments"
            ).fetchall():
                vk_str = _norm_text(raw_vk)
                inv_str = _norm_text(raw_inv).upper()
                if not inv_str:
                    continue
                rec_key = (vk_str, inv_str)
                rec = records.get(rec_key)
                if rec is None:
                    records[rec_key] = {
                        "raw_vk": vk_str,
                        "exact_vk": vendor_key(vk_str),
                        "vendor": vk_str,
                        "alias_keys": set(_vendor_alias_keys(vk_str)),
                        "invoice": inv_str,
                        "paid": True,
                        "outcomes": {"approved"},
                    }
                else:
                    rec["paid"] = True

    by_stem: dict[str, list[dict[str, Any]]] = {}
    by_parent: dict[str, list[dict[str, Any]]] = {}
    for rec in records.values():
        rec["alias_keys"] = frozenset(rec["alias_keys"])
        stem, stems, parent_prefixes, _, _ = _invoice_collision_stems(rec["invoice"])
        rec["stem"] = stem
        rec["stems"] = stems
        rec["parent_prefixes"] = parent_prefixes
        if not rec["alias_keys"] and not rec["exact_vk"]:
            continue
        for s in stems:
            by_stem.setdefault(s, []).append(rec)
        for p in parent_prefixes:
            by_parent.setdefault(p, []).append(rec)
    return {"by_stem": by_stem, "by_parent": by_parent}


def _flag_alias_collisions(
    results: list[dict[str, Any]],
    db: sqlite3.Connection,
) -> None:
    """Flag same-run and prior-ledger vendor/invoice alias collisions without merging cases."""
    prior_index = _load_prior_ledger(db)
    prior_by_stem: dict[str, list[dict[str, Any]]] = prior_index.get("by_stem", {})
    prior_by_parent: dict[str, list[dict[str, Any]]] = prior_index.get("by_parent", {})

    meta: list[
        tuple[dict[str, Any], str, frozenset[str], str, str, frozenset[str], frozenset[str]]
    ] = []
    for case in results:
        exact_vk = vendor_key(case["vendor"])
        alias_keys = _vendor_alias_keys(case["vendor"])
        exact_id = _norm_text(case["id"]).upper()
        stem, stems, parent_prefixes, _, _ = _invoice_collision_stems(exact_id)
        meta.append((case, exact_vk, alias_keys, exact_id, stem, stems, parent_prefixes))

    dirty: set[int] = set()

    # 1. Same-run cross-case collisions (grouped by candidate invoice stems & parent prefixes).
    by_stem: dict[str, list[int]] = {}
    for idx, (_, exact_vk, alias_keys, _, _, stems, _) in enumerate(meta):
        if not alias_keys and not exact_vk:
            continue
        for s in stems:
            by_stem.setdefault(s, []).append(idx)

    candidate_pairs: dict[tuple[int, int], str] = {}
    for stem, indices in by_stem.items():
        if len(indices) < 2:
            continue
        for pos, i in enumerate(indices):
            for j in indices[pos + 1 :]:
                pair = (i, j) if i < j else (j, i)
                prev = candidate_pairs.get(pair)
                if prev is None or len(stem) < len(prev):
                    candidate_pairs[pair] = stem

    for idx, (_, exact_vk, alias_keys, _, _, _, parent_prefixes) in enumerate(meta):
        if (not alias_keys and not exact_vk) or not parent_prefixes:
            continue
        for parent in parent_prefixes:
            for other in by_stem.get(parent, ()):
                if other == idx:
                    continue
                pair = (idx, other) if idx < other else (other, idx)
                prev = candidate_pairs.get(pair)
                if prev is None or len(parent) < len(prev):
                    candidate_pairs[pair] = parent

    for (i, j), shared_stem in sorted(candidate_pairs.items()):
        case_i, vk_i, keys_i, id_i, _, _, _ = meta[i]
        case_j, vk_j, keys_j, id_j, _, _, _ = meta[j]
        if not (vk_i == vk_j or (keys_i & keys_j)):
            continue
        files_i = ", ".join(_filename(d) or "unnamed" for d in case_i["docs"])
        files_j = ", ".join(_filename(d) or "unnamed" for d in case_j["docs"])

        if vk_i != vk_j:
            case_i["issues"].append(
                {
                    "code": "ambiguous_vendor_alias",
                    "level": "review",
                    "message": (
                        f"Vendor '{case_i['vendor']}' closely matches '{case_j['vendor']}' "
                        f"on invoice {case_j['id']} ({files_j}); confirm whether these are "
                        "the same supplier before paying."
                    ),
                }
            )
            case_j["issues"].append(
                {
                    "code": "ambiguous_vendor_alias",
                    "level": "review",
                    "message": (
                        f"Vendor '{case_j['vendor']}' closely matches '{case_i['vendor']}' "
                        f"on invoice {case_i['id']} ({files_i}); confirm whether these are "
                        "the same supplier before paying."
                    ),
                }
            )
            dirty.add(i)
            dirty.add(j)

        if id_i != id_j:
            case_i["issues"].append(
                {
                    "code": "possible_revision_alias",
                    "level": "review",
                    "message": (
                        f"Invoice '{case_i['id']}' shares base identifier '{shared_stem}' with "
                        f"'{case_j['id']}' ({files_j}); confirm whether these are revisions "
                        "or distinct obligations before paying."
                    ),
                }
            )
            case_j["issues"].append(
                {
                    "code": "possible_revision_alias",
                    "level": "review",
                    "message": (
                        f"Invoice '{case_j['id']}' shares base identifier '{shared_stem}' with "
                        f"'{case_i['id']}' ({files_i}); confirm whether these are revisions "
                        "or distinct obligations before paying."
                    ),
                }
            )
            dirty.add(i)
            dirty.add(j)

    # 2. Sequential-run collisions against prior ledger decisions/payments (including old keys).
    if prior_by_stem or prior_by_parent:
        for idx, (case, exact_vk, alias_keys, exact_id, primary_stem, stems, parent_prefixes) in enumerate(meta):
            if (not alias_keys and not exact_vk) or (not stems and not parent_prefixes):
                continue
            matched_priors: dict[tuple[str, str], tuple[dict[str, Any], str]] = {}
            for s in stems:
                for prior in prior_by_stem.get(s, ()):
                    pkey = (prior["raw_vk"], prior["invoice"])
                    prev = matched_priors.get(pkey)
                    if prev is None or len(s) < len(prev[1]):
                        matched_priors[pkey] = (prior, s)
                for prior in prior_by_parent.get(s, ()):
                    pkey = (prior["raw_vk"], prior["invoice"])
                    prev = matched_priors.get(pkey)
                    if prev is None or len(s) < len(prev[1]):
                        matched_priors[pkey] = (prior, s)
            for parent in parent_prefixes:
                for prior in prior_by_stem.get(parent, ()):
                    pkey = (prior["raw_vk"], prior["invoice"])
                    prev = matched_priors.get(pkey)
                    if prev is None or len(parent) < len(prev[1]):
                        matched_priors[pkey] = (prior, parent)

            for prior, shared_stem in matched_priors.values():
                if not (exact_vk == prior["exact_vk"] or (alias_keys & prior["alias_keys"])):
                    continue
                same_vendor_key = exact_vk == prior["exact_vk"]
                same_invoice_id = exact_id == prior["invoice"]
                if same_vendor_key and same_invoice_id:
                    continue

                prior_kind = "prior payment" if prior["paid"] else "prior ledger record"
                if not same_vendor_key:
                    case["issues"].append(
                        {
                            "code": "ambiguous_vendor_alias",
                            "level": "review",
                            "message": (
                                f"Vendor '{case['vendor']}' closely matches {prior_kind} for "
                                f"'{prior['vendor']}' on invoice {prior['invoice']}; confirm "
                                "whether these are the same supplier before paying."
                            ),
                        }
                    )
                    dirty.add(idx)

                if not same_invoice_id:
                    case["issues"].append(
                        {
                            "code": "possible_revision_alias",
                            "level": "review",
                            "message": (
                                f"Invoice '{case['id']}' shares base identifier '{shared_stem}' with "
                                f"{prior_kind} '{prior['invoice']}' ({prior['vendor']}); confirm "
                                "whether this is a revision or a distinct obligation before paying."
                            ),
                        }
                    )
                    dirty.add(idx)

    for idx in dirty:
        case = results[idx]
        case["issues"] = _dedupe_and_sort_issues(case["issues"])
        case["status"] = _status_from_issues(case["issues"])


def reconcile(
    documents: list[dict[str, Any]],
    db: sqlite3.Connection,
) -> list[dict[str, Any]]:
    """Reconcile extracted invoice documents against a fixed SQLite inventory snapshot.

    Initialize only an empty demo database and return one result dict
    per ``(vendor, invoice_id)`` sorted by invoice ``id``.
    """
    inventory = seed_inventory(db)
    if not documents:
        return []

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for idx, doc in enumerate(documents):
        norm_vendor = vendor_key(_norm_text(doc.get("vendor")))
        norm_id = _norm_text(doc.get("id")).upper()
        # Only disambiguate when invoice ID is completely missing so unrelated broken files do not collide.
        disambiguator = "" if norm_id else f"#{idx}:{_filename(doc)}"
        key = (norm_vendor, norm_id, disambiguator)
        groups.setdefault(key, []).append(doc)

    results = [_reconcile_group(group_docs, inventory) for group_docs in groups.values()]
    _flag_alias_collisions(results, db)
    results.sort(key=lambda r: (r["id"], r["vendor"]))
    return results

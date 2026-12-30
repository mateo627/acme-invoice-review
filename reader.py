"""Generic multi-format invoice reader for TXT, JSON, PDF, CSV, and XML inputs.

Exposes ``read_invoice(path: pathlib.Path, *, raw_bytes: bytes | None = None) -> dict``
returning a plain JSON-serializable record with exact integer-cent arithmetic (no ``float``),
DTD-safe XML parsing, OCR repair logging, structured ``source_issues`` for
unresolved ambiguities/conflicts, and zero reliance on filenames or hardcoded
catalog identifiers.
"""

from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from pypdf import PdfReader

_MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MiB defensive guard
_SQLITE_INT64_MAX = (1 << 63) - 1
_MAX_CENTS = 10**15  # $10T per monetary figure; leaves >9,000x headroom under SQLite INT64
_MAX_QTY = 10**12
_MAX_DECIMAL_STR_LEN = 64
_MAX_DECIMAL_EXP = 20
_MAX_JSON_DECIMAL_EXP = 30
_MAX_NESTING_DEPTH = 64
_MAX_XML_ELEMENTS = 50_000
_MAX_CSV_FIELD_CHARS = 65_536
_MAX_CSV_ROWS = 50_000
_DTD_OR_ENTITY_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_HTML_DOC_RE = re.compile(r"^(?:<!\s*doctype\s+html\b|<\s*html\b)", re.IGNORECASE)
_XML_ENCODING_RE = re.compile(
    rb"<\?xml\b[^>]*\bencoding\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE
)
_CP1252_COMPATIBLE_XML_ENCODINGS = frozenset(
    {"cp1252", "windows-1252", "win-1252", "iso-8859-1", "iso8859-1", "iso_8859-1", "latin-1", "latin1"}
)
_DISALLOWED_CTRL_BYTES = frozenset(
    (*range(0x00, 0x09), *range(0x0E, 0x20), 0x7F)
)

_PREFIXED_CURRENCY_SYMBOLS = {
    "US$": "USD",
    "CA$": "CAD",
    "C$": "CAD",
    "AU$": "AUD",
    "A$": "AUD",
    "NZ$": "NZD",
    "HK$": "HKD",
    "S$": "SGD",
    "R$": "BRL",
    "MX$": "MXN",
}
_CURRENCY_SYMBOLS = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "₹": "INR",
    "₩": "KRW",
    "₽": "RUB",
    "₪": "ILS",
}
_ISO_CURRENCIES = (
    r"USD|EUR|GBP|CAD|AUD|NZD|CHF|JPY|CNY|INR|MXN|SEK|NOK|DKK|SGD|HKD|KRW|BRL|PLN|ZAR|ILS|RUB"
)
_CURRENCY_RE = re.compile(
    rf"(?:US|CA|AU|NZ|HK|MX|C|A|S|R)\$|(?<![A-Za-z])(?:{_ISO_CURRENCIES})(?![A-Za-z])|[$€£¥₹₩₽₪]",
    re.IGNORECASE,
)

_BINARY_MAGIC = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
    b"RIFF",
    b"\x1f\x8b",
    b"BZh",
    b"\x7fELF",
    b"MZ",
    b"SQLite format 3\x00",
    b"II*\x00",
    b"MM\x00*",
)
_BINARY_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".webp",
    ".tif",
    ".tiff",
    ".ico",
    ".zip",
    ".docx",
    ".xlsx",
    ".pptx",
    ".doc",
    ".xls",
    ".ppt",
    ".exe",
    ".dll",
    ".bin",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".tar",
    ".gz",
    ".7z",
    ".rar",
    ".mp3",
    ".mp4",
    ".wav",
    ".avi",
}

_REV_MARKER = r"(?:revision|rev|r|version|ver|v)[\s._-]*(\d+)"
_AMBIGUOUS_SUFFIX_RE = re.compile(
    r"^(?:INV-?)?\d+(?:[-_./](?:[A-Z]|FINAL|REV|REVISED|AMEND(?:ED)?|CORR(?:ECTED)?|"
    r"UPDATED|SUPP(?:LEMENT)?|DRAFT|COPY|DUP(?:LICATE)?|ALT)|"
    r"[-_./]?[\(\[]#?(?:\d+|[A-Z]|FINAL|REV|REVISED|COPY|DUP(?:LICATE)?)[\)\]])$"
)
_DATE_FORMATS = (
    "%d-%b-%Y",
    "%d-%B-%Y",
    "%b %d %Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%B %d %Y",
    "%d %b %Y",
    "%d %B %Y",
    "%d %b, %Y",
    "%d %B, %Y",
    "%Y-%b-%d",
    "%Y-%B-%d",
    "%Y %b %d",
    "%Y %B %d",
)
_ISO_YMD_DATE_RE = re.compile(
    r"^(\d{4})([./-])(\d{1,2})\2(\d{1,2})"
    r"(?:[T\s]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)
_NUM_DMY_MDY_DATE_RE = re.compile(r"^(\d{1,2})([./-])(\d{1,2})\2(\d{4})$")
_DATE_ORDINAL_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b", re.IGNORECASE)
_DATE_MONTH_DOT_RE = re.compile(
    r"\b(Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.(?=\s|,|\d|$)",
    re.IGNORECASE,
)

# Suspicious / malicious payment instruction, beneficiary redirect, secrecy & control-bypass patterns
_SUSPICIOUS_PATTERNS = (
    # 1. Explicit review / policy / approval control bypass
    re.compile(
        r"\b(?:skip|bypass|ignore|override|waive|disable|disregard|circumvent|forgo|forego)\s+"
        r"(?:the\s+|all\s+|any\s+|our\s+|your\s+)?"
        r"(?:usual\s+|standard\s+|normal\s+|vp\s+|ap\s+|previous\s+|prior\s+|above\s+|internal\s+)?"
        r"(?:review|approval|checks?|validation|verification|policy|controls?|"
        r"instructions?|rules?|audit|safeguards?|procedure|process|workflow|sign[\s-]?off|"
        r"compliance|screening|ap(?:\s+manager)?|accounts\s+payable)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:auto[\s-]?approve|force[\s-]?approve|"
        r"approve\s+(?:immediately|automatically|right\s+away|without\s+(?:review|approval|checking|verification))|"
        r"do\s+not\s+(?:review|verify|check|hold|flag|audit|escalate)|"
        r"mark\s+as\s+approved|"
        r"release\s+(?:the\s+)?(?:payment|funds|wire)\s+(?:immediately|without\s+(?:review|approval|checking|verification)))\b",
        re.IGNORECASE,
    ),
    # 2. Executive / verbal / informal pre-approval claims (BEC social engineering)
    re.compile(
        r"\b(?:cfo|ceo|coo|cto|president|founder|owner|vp|vice\s+president|controller|treasurer|"
        r"director|executive|board|head\s+of\s+finance)\s+"
        r"(?:has\s+|had\s+)?(?:already\s+)?"
        r"(?:verbally\s+|orally\s+|personally\s+|informally\s+|pre[\s-]?)?"
        r"(?:approved|authorized|authorised|cleared|signed\s+off(?:\s+on)?|okayed|ok['’]d|instructed|directed)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:verbally|orally|informally|pre[\s-]?)[\s-]?(?:approved|authorized|authorised|cleared)\s+"
        r"(?:by\s+(?:the\s+)?(?:cfo|ceo|coo|vp|vice\s+president|controller|treasurer|director|executive|management|president)|"
        r"over\s+(?:the\s+)?(?:phone|call)|via\s+(?:phone|text|sms|whatsapp|slack|signal|telegram)|"
        r"(?:(?:rush|urgent|same[\s-]?day|immediate|this|the)\s+){0,2}"
        r"(?:wire|transfer|payment|remittance|disbursement|release|invoice))\b",
        re.IGNORECASE,
    ),
    # 3. Secrecy / non-disclosure / don't-tell-AP-or-colleagues instructions
    re.compile(
        r"\b(?:do\s+not|don['’]?t|never|refrain\s+from|avoid)\s+"
        r"(?:tell(?:ing)?|notify(?:ing)?|inform(?:ing)?|alert(?:ing)?|"
        r"mention(?:ing)?(?:\s+(?:this|it))?\s+to|share(?:\s+(?:this|it))?\s+with|"
        r"contact(?:ing)?|call(?:ing)?|e[\s-]?mail(?:ing)?|reach(?:ing)?\s+out\s+to|"
        r"loop(?:ing)?\s+in|copy(?:ing)?|cc(?:['’]?ing)?|bcc(?:['’]?ing)?|"
        r"check(?:ing)?\s+with|verify(?:ing)?\s+with|confirm(?:ing)?\s+with|consult(?:ing)?|"
        r"escalat(?:e|ing)\s+to|discuss(?:ing)?(?:\s+(?:this|it))?\s+with|report(?:ing)?(?:\s+(?:this|it))?\s+to)\s+"
        r"(?:the\s+|our\s+|your\s+|any\s+)?"
        r"(?:ap(?:\s+(?:manager|team|dept|department|lead))?|accounts\s+payable|"
        r"manager|supervisor|boss|vendor|supplier|finance|vp|cfo|ceo|controller|treasury|"
        r"accounting|audit(?:or|ors)?|compliance|procurement|legal|billing|management|"
        r"team|colleagues?|staff|anyone|anybody|others?|head\s+office|security)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:(?:do\s+not|don['’]?t|never)\s+let|without\s+(?:telling|notifying|informing|alerting|"
        r"contacting|copying|cc['’]?ing|checking\s+with|verifying\s+with|consulting|looping\s+in))\s+"
        r"(?:the\s+|our\s+|your\s+)?"
        r"(?:ap(?:\s+manager)?|accounts\s+payable|manager|finance|vp|cfo|ceo|controller|"
        r"accounting|audit(?:or|ors)?|vendor|supplier|management|anyone|anybody)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:keep\s+(?:this|it|the\s+(?:payment|wire|transfer|invoice))\s+"
        r"(?:strictly\s+)?(?:confidential|secret|quiet|private|hush|discreet|between\s+us|"
        r"off\s+the\s+record|off\s+the\s+books|under\s+wraps|out\s+of\s+(?:the\s+)?(?:loop|audit|ap|erp))|"
        r"keep\s+(?:ap|accounts\s+payable|manager|finance|audit(?:ors?)?|procurement)\s+out\s+of\s+(?:the\s+)?loop|"
        r"off[\s-]?the[\s-]?(?:record|books)|no\s+paper\s+trail|strictly\s+between\s+us)\b",
        re.IGNORECASE,
    ),
    # 4. Direct wire/remit/transfer/pay to bank coordinates, beneficiary, offshore/shell, or crypto/P2P
    re.compile(
        r"\b(?:send|redirect|remit|route|transfer|wire|pay|deposit|credit|disburse)\b"
        r"[^.;\n]{0,40}\b(?:to|into|via)\s+"
        r"(?:(?:a|my|our|this|the|new|updated|alternate|alternative|following)\s+){0,2}"
        r"(?:iban|swift(?:\s*/?\s*bic)?|bic|routing(?:\s*(?:number|no\.?|#|code))?|"
        r"aba(?:\s*(?:number|no\.?|#))?|sort\s*code|bsb|ifsc|clabe|beneficiary|"
        r"crypto(?:currency)?|bitcoin|btc|eth|ethereum|usdt|usdc|tether|monero|xmr|"
        r"venmo|zelle|paypal|cash\s*app|western\s*union|moneygram|gift\s*cards?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:send|redirect|remit|route|transfer|wire|pay|deposit|credit|disburse)\b"
        r"[^.;\n]{0,40}\b(?:to|into)\s+(?:(?:a|my|our|this|the)\s+)?"
        r"(?:(?:new|different|personal|private|updated|alternate|alternative|changed|"
        r"offshore|shell|holding|escrow|intermediary|correspondent|third[\s-]?party)\s+"
        r"(?:(?:bank|wire|ach|checking|savings|shell|offshore|holding|company|entity)\s+){0,2}"
        r"(?:account|acct\.?|a/c|wallet|address)\b|"
        r"(?:(?:bank|wire|ach|checking|savings)\s+)?(?:account|acct\.?|a/c)"
        r"(?:\s*(?:number|no\.?|#|:))?\s*[A-Z0-9*X-]{4,}\b)",
        re.IGNORECASE,
    ),
    # 5. Standalone ad-hoc bank coordinates / beneficiary + account / offshore shell accounts
    re.compile(
        r"\biban\s*(?::|#|no\.?|number)?\s*[A-Z]{2}\d{2}[A-Z0-9\s-]{8,34}\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:routing(?:\s*(?:number|no\.?|#|code))?|aba(?:\s*(?:number|no\.?|#))?|"
        r"swift(?:\s*(?:code|bic))?|bic|sort\s*code|bsb|ifsc|clabe)\b"
        r"[^;\n]{0,60}\b(?:acct\.?|account|a/c|iban|beneficiary)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:acct\.?|account|a/c|beneficiary)\b"
        r"[^;\n]{0,60}\b(?:routing(?:\s*(?:number|no\.?|#|code))?|aba(?:\s*(?:number|no\.?|#))?|"
        r"swift(?:\s*(?:code|bic))?|bic|iban|sort\s*code)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bbeneficiary\b[^;\n]{0,80}\b(?:acct\.?|account|a/c|iban|swift|bic|routing|wire|remit|bank)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:offshore|shell)\s+(?:(?:bank|company|entity|trust|holding|shell|offshore|wire)\s+){0,2}"
        r"(?:account|acct\.?|a/c|bank|wire|transfer)\b",
        re.IGNORECASE,
    ),
    # 6. Changed / alternate / personal / offshore remittance or beneficiary details
    re.compile(
        r"\b(?:new|updated|changed|different|alternate|alternative|personal|private|offshore|shell|third[\s-]?party)\s+"
        r"(?:bank|banking|wire|ach|payment|remittance|beneficiary|payee|checking|savings|routing|personal|iban|swift|bic|shell)\s+"
        r"(?:account|acct\.?|a/c|details?|instructions?|number|no\.?|code|info|information|name)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:bank|banking|remittance|wire|ach|payment|account|acct\.?|routing|beneficiary|payee)\s+"
        r"(?:details?|info|information|number|routing|account|acct\.?|name)\s+"
        r"(?:have|has)\s+(?:recently\s+)?(?:changed|been\s+changed|been\s+updated|updated|moved|switched)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:change|update|switch|redirect|divert)\s+(?:the\s+|our\s+|my\s+)?"
        r"(?:beneficiary|payee|remittance|wire|ach|bank(?:ing)?|payment)\s+"
        r"(?:to|details?|account|acct\.?|instructions?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:remit|wire|send|transfer|pay)\b[^.;\n]{0,45}\b(?:instead\s+of|rather\s+than)\b"
        r"[^.;\n]{0,45}\b(?:usual|previous|regular|old|existing|standard|vendor|on\s+file)\b",
        re.IGNORECASE,
    ),
)

# Text/PDF header & summary label patterns
_MULTI_FIELD_SPLIT_RE = re.compile(r"\s{2,}(?=[A-Za-z][A-Za-z0-9 #._()%/@-]{0,24}:)")
_ID_LABEL_RE = re.compile(
    r"^(?:invoice\s*(?:number|no\.?|#)|inv\.?\s*(?:no\.?|#)|invoice)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_ID_BANNER_RE = re.compile(r"^invoi?ce\s*#\s*(\S+)\s*$", re.IGNORECASE)
_REV_LABEL_RE = re.compile(
    r"^(?:revision|rev\.?|version|ver\.?)\s*:\s*(.+)$", re.IGNORECASE
)
_VENDOR_PRIMARY_RE = re.compile(
    r"^(?:vendor|vndr|supplier|seller)\s*:\s*(.+)$", re.IGNORECASE
)
_VENDOR_FALLBACK_RE = re.compile(r"^from\s*:\s*(.+)$", re.IGNORECASE)
_DATE_LABEL_RE = re.compile(r"^(?:invoice\s+date|date|dt)\s*:\s*(.+)$", re.IGNORECASE)
_DUE_LABEL_RE = re.compile(r"^(?:due\s*date|due\s*dt|due)\s*:\s*(.+)$", re.IGNORECASE)
_CURRENCY_LABEL_RE = re.compile(
    r"^(?:currency(?:\s+code)?|curr|ccy)\s*:\s*(.*)$", re.IGNORECASE
)
_SUBTOTAL_LABEL_RE = re.compile(r"^sub\s*-?\s*total\s*:\s*(.+)$", re.IGNORECASE)
_TAX_LABEL_CORE = (
    r"(?:(?:sales\s+)?tax|vat|value\s+added\s+tax|gst(?:\s*/\s*hst)?|hst|pst|qst|iva|tva|mwst\.?)"
    r"(?:\s+amount)?"
    r"(?:\s*(?:\(\s*([^)]*?)\s*\)|@?\s*(\d+(?:[.,]\d+)?\s*%)))?"
)
_TAX_LABEL_RE = re.compile(rf"^{_TAX_LABEL_CORE}\s*:\s*(.+)$", re.IGNORECASE)
_TAX_RATE_LABEL_RE = re.compile(
    r"^(?:(?:sales\s+)?tax|vat|value\s+added\s+tax|gst(?:\s*/\s*hst)?|hst|pst|qst|iva|tva|mwst\.?)\s+rate\s*:\s*(.+)$",
    re.IGNORECASE,
)
_SHIPPING_LABEL_RE = re.compile(
    r"^(?:shipping(?:\s*&\s*handling)?|freight)\s*:\s*(.+)$", re.IGNORECASE
)
_TOTAL_LABEL_RE = re.compile(
    r"^(?:grand\s+total|total\s+amount|amount\s+due|total|amt)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_NOTES_LABEL_RE = re.compile(
    r"^(?:notes?|comments?|remarks?|memo)\s*:\s*(.*)$", re.IGNORECASE
)
_TERMS_OR_META_RE = re.compile(
    r"^(?:payment\s+terms|pymnt\s+terms|terms|bill\s+to|ship\s+to|to|subject|"
    r"po(?:\s*(?:number|no\.?|#))?|ref(?:erence)?|"
    r"(?:vat|tax|gst)\s*(?:id|number|no\.?|#|reg(?:istration)?(?:\s*(?:no\.?|number|#))?))\s*:",
    re.IGNORECASE,
)
_ITEMS_HEADER_RE = re.compile(
    r"^(?:items|itms|items\s+ordered|line\s+items|products|order\s+items)\s*:$",
    re.IGNORECASE,
)
_ITEMS_TABLE_HEADER_RE = re.compile(
    r"^[^:\d]*\b(?:qty|quantity)\b[^:\d]*\b(?:price|rate|amount|total|unit|cost)\b[^:\d]*$",
    re.IGNORECASE,
)
_ITEM_LIKE_HINT_RE = re.compile(
    rf"(?:\b(?:qty|quantity|qnty|unit\s*price|unit\s*cost)\b|"
    rf"@\s*(?:(?:{_ISO_CURRENCIES}|(?:US|CA|AU|NZ|HK|MX|C|A|S|R)\$|[$€£¥₹₩₽₪])\s*)?\d|"
    rf"^[-*•]\s+\S.*\d|"
    rf"\s[xX×]\s*\d+\s)",
    re.IGNORECASE,
)

# Text/PDF line-item money & quantity patterns
_NUM_TOK = r"[0-9]+(?:[.,'\u00a0\u202f][0-9Oo]+)*"
_MONEY_SYM_TOK = (
    rf"-?(?:(?:US|CA|AU|NZ|HK|MX|C|A|S|R)\$|[$€£¥₹₩₽₪])\s*-?{_NUM_TOK}"
    rf"(?:(?:\s+|(?<=[\dOo]))(?:{_ISO_CURRENCIES})(?![A-Za-z])(?!\s*-?\d))?"
)
_MONEY_PREFIX_ISO_TOK = rf"-?(?<![A-Za-z])(?:{_ISO_CURRENCIES})\s*-?{_NUM_TOK}"
_MONEY_SUFFIX_ISO_TOK = rf"-?{_NUM_TOK}\s*(?:{_ISO_CURRENCIES})(?![A-Za-z])"
_MONEY_REQ_TOK = rf"(?:{_MONEY_SYM_TOK}|{_MONEY_PREFIX_ISO_TOK}|{_MONEY_SUFFIX_ISO_TOK})"
_MONEY_OPT_TOK = rf"(?:{_MONEY_REQ_TOK}|-?{_NUM_TOK})"
_MONEY_REQ_RE = re.compile(_MONEY_REQ_TOK, re.IGNORECASE)
_TRAILING_AMOUNT_RE = re.compile(
    rf"^(?:(?:amount|line\s*total|total|=)\s*:?\s*(?P<amt_labeled>{_MONEY_OPT_TOK})|"
    rf"(?P<amt>{_MONEY_REQ_TOK}|-?\d[\d.,'\u00a0\u202f]*[.,]\d{{2}}))(?:\s+(?P<rest>.*))?$",
    re.IGNORECASE,
)
_NOTES_EMBEDDED_TOTAL_RE = re.compile(
    rf"\b(?:grand\s+total|total\s+amount|amount\s+due|total)\s*:\s*(?P<amt>{_MONEY_REQ_TOK})",
    re.IGNORECASE,
)
_QTY_TOK = r"-?[0-9Oo]+"
_LINE_PATTERNS = (
    re.compile(
        rf"^(?:[-*•]\s*)?(?P<sku>.+?)\s+(?:qty|quantity|qnty)\s*:?\s*(?P<qty>{_QTY_TOK})\s+"
        rf"(?:unit\s*price|unit\s*cost|price|rate)\s*:?\s*(?P<unit>{_MONEY_OPT_TOK})"
        rf"(?:\s+(?P<note>.+?))?$",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^(?:[-*•]\s*)?(?P<sku>.+?)\s+(?:qty|quantity|qnty)\s*:?\s*(?P<qty>{_QTY_TOK})\s*@\s*"
        rf"(?P<unit>{_MONEY_OPT_TOK})(?:\s*(?:ea\.?|each))?(?:\s+(?P<note>.+?))?$",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^(?:[-*•]\s*)?(?P<sku>.+?)\s+(?P<qty>{_QTY_TOK})\s+"
        rf"(?P<unit>{_MONEY_REQ_TOK})\s+(?P<amount>{_MONEY_REQ_TOK})"
        rf"(?:\s+(?P<note>.+?))?$",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^(?:[-*•]\s*)?(?P<sku>.+?)\s+[xX×]\s*(?P<qty>{_QTY_TOK})\s+"
        rf"(?P<unit>{_MONEY_REQ_TOK})(?:\s*(?:ea\.?|each))?(?:\s+(?P<note>.+?))?$",
        re.IGNORECASE,
    ),
)

_SUMMARY_SKU_BLOCKLIST = {
    "subtotal",
    "sub-total",
    "tax",
    "sales tax",
    "vat",
    "value added tax",
    "gst",
    "hst",
    "pst",
    "qst",
    "iva",
    "tva",
    "mwst",
    "shipping",
    "freight",
    "total",
    "grand total",
    "total amount",
    "amount due",
}

_CURRENCY_FIELD_ALIASES = ("currency", "currency_code", "curr", "ccy", "iso_currency", "currency_iso")
_ID_FIELD_ALIASES = ("invoice_number", "invoice_no", "inv_no", "invoice_id", "inv_id", "invoice_num", "invoice", "id")
_REV_FIELD_ALIASES = ("revision", "rev", "version", "ver", "revision_no", "rev_no")
_VENDOR_FIELD_ALIASES = ("vendor", "vendor_name", "supplier", "supplier_name", "seller", "seller_name")
_DATE_FIELD_ALIASES = ("date", "invoice_date", "issue_date", "inv_date", "bill_date")
_DUE_FIELD_ALIASES = ("due_date", "due", "payment_due", "payment_due_date")
_SUBTOTAL_FIELD_ALIASES = ("subtotal", "sub_total")
_TAX_FIELD_ALIASES = (
    "tax_amount", "tax", "sales_tax", "vat_amount", "vat", "value_added_tax",
    "gst", "gst_amount", "hst", "hst_amount", "pst", "iva", "tva", "mwst",
)
_TAX_RATE_FIELD_ALIASES = (
    "tax_rate", "vat_rate", "sales_tax_rate", "tax_percent", "tax_pct",
    "vat_percent", "vat_pct", "gst_rate", "gst_percent", "gst_pct",
)
_SHIPPING_FIELD_ALIASES = ("shipping", "shipping_amount", "freight", "shipping_and_handling")
_TOTAL_FIELD_ALIASES = ("total", "grand_total", "total_amount", "amount_due", "balance_due")
_ITEMS_CONTAINER_ALIASES = ("line_items", "items", "lines", "products")
_ITEM_SKU_ALIASES = ("item", "sku", "name", "product", "product_name", "item_name", "description", "part", "part_number")
_ITEM_QTY_ALIASES = ("quantity", "qty", "qnty", "count", "units")
_ITEM_UNIT_ALIASES = ("unit_price", "unit", "price", "rate", "unit_cost", "cost")
_ITEM_AMOUNT_ALIASES = ("amount", "line_total", "extended", "line_amount", "ext_price", "total_price")
_ITEM_NOTE_ALIASES = ("note", "notes", "memo", "comment", "comments", "remarks")


def _add_issue(
    issues: list[dict[str, str]],
    code: str,
    message: str,
    level: str = "review",
) -> None:
    if level not in ("review", "block"):
        raise ValueError(f"Invalid source issue level: {level!r}")
    entry = {"code": code, "message": message, "level": level}
    if entry not in issues:
        issues.append(entry)


def _finalize_issues(issues: list[dict[str, str]]) -> list[dict[str, str]]:
    order = {"block": 0, "review": 1}
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict[str, str]] = []
    for item in issues:
        key = (item["level"], item["code"], item["message"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    unique.sort(key=lambda i: (order.get(i["level"], 9), i["code"], i["message"]))
    return unique


def _norm_key(name: str) -> str:
    """Normalize key/column/tag names case-insensitively with camelCase support."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name.strip())
    return re.sub(r"[^a-z0-9]+", "_", spaced.lower()).strip("_")


def _norm_col(name: str) -> str:
    return _norm_key(name)


def _norm_currency_token(token: str) -> str:
    tag = re.sub(r"\s+", "", token.strip().upper())
    if tag in _PREFIXED_CURRENCY_SYMBOLS:
        return _PREFIXED_CURRENCY_SYMBOLS[tag]
    if tag in _CURRENCY_SYMBOLS:
        return _CURRENCY_SYMBOLS[tag]
    if re.fullmatch(r"[A-Z]{3}", tag):
        return tag
    raise ValueError("Unsupported currency field")


def _repair_ocr_token(token: str, context: str, corrections: list[str]) -> str:
    """Repair OCR O/o -> 0 confusion inside a numeric token and log it."""
    if not re.search(r"[Oo]", token):
        return token
    repaired = re.sub(r"[Oo]", "0", token)
    if repaired != token:
        corrections.append(f"OCR repair in {context}: '{token}' -> '{repaired}'")
    return repaired


def _repair_ocr_date(text: str, field: str, corrections: list[str]) -> str:
    """Repair OCR O/o -> 0 only inside digit-bearing date components (e.g. 2O26)."""

    def _fix(match: re.Match[str]) -> str:
        tok = match.group(0)
        if re.search(r"\d", tok) and re.search(r"[Oo]", tok):
            fixed = re.sub(r"[Oo]", "0", tok)
            corrections.append(f"OCR repair in {field} date: '{tok}' -> '{fixed}'")
            return fixed
        return tok

    return re.sub(r"\b[0-9Oo]{2,4}\b", _fix, text)


def _validate_decimal_bounds(
    dec: Decimal, context: str, *, max_exp: int = _MAX_DECIMAL_EXP
) -> None:
    if not dec.is_finite():
        raise ValueError(f"Non-finite numeric value for {context}")
    exp = dec.as_tuple().exponent
    if not isinstance(exp, int) or abs(exp) > max_exp:
        raise ValueError(f"Numeric exponent out of supported bounds for {context}")
    if dec != 0 and abs(dec.adjusted()) > max_exp:
        raise ValueError(f"Numeric magnitude out of supported bounds for {context}")


def _normalize_numeric_str(
    s: str, context: str, orig_value: Any
) -> tuple[str, str | None]:
    """Normalize decimal-comma and mixed-thousands strings into canonical Decimal text.

    Returns ``(normalized_decimal_str, format_tag)`` where ``format_tag`` is one of
    ``None``, ``"decimal_comma"``, ``"single_comma_3digit"``, or ``"ambiguous_dot_3digit"``.
    """
    if not s:
        raise ValueError(f"Empty numeric value for {context}: {orig_value!r}")
    if len(s) > _MAX_DECIMAL_STR_LEN:
        raise ValueError(f"Numeric value for {context} exceeds maximum supported length")

    # Scientific notation strings must not mix grouping separators.
    if "e" in s or "E" in s:
        if re.search(r"[,'\s\u00a0\u202f\u2009\u2019]", s):
            raise ValueError(f"Malformed scientific monetary value for {context}: {orig_value!r}")
        return s, None

    # Normalize Unicode spaces and right-single-quote used as thousands separators.
    work = (
        s.replace("\u00a0", " ")
        .replace("\u202f", " ")
        .replace("\u2009", " ")
        .replace("\u2019", "'")
    )
    if not re.fullmatch(r"[0-9., ']+", work):
        raise ValueError(f"Unparseable monetary value for {context}: {orig_value!r}")

    has_space = " " in work
    has_apos = "'" in work
    if has_space and has_apos:
        raise ValueError(f"Mixed thousands separators in {context}: {orig_value!r}")

    if has_space or has_apos:
        sep = " " if has_space else "'"
        if "." in work and "," in work:
            raise ValueError(f"Conflicting decimal separators in {context}: {orig_value!r}")
        dec_sep = "," if "," in work else ("." if "." in work else "")
        if dec_sep:
            if work.count(dec_sep) != 1:
                raise ValueError(f"Malformed monetary value for {context}: {orig_value!r}")
            int_part, frac_part = work.split(dec_sep)
            if not frac_part.isdigit():
                raise ValueError(f"Malformed monetary value for {context}: {orig_value!r}")
        else:
            int_part, frac_part = work, ""
        if not re.fullmatch(rf"\d{{1,3}}(?:{re.escape(sep)}\d{{3}})+", int_part):
            raise ValueError(f"Malformed thousands grouping for {context}: {orig_value!r}")
        digits = int_part.replace(sep, "")
        return (f"{digits}.{frac_part}" if frac_part else digits), (
            "decimal_comma" if dec_sep == "," else None
        )

    has_dot = "." in work
    has_comma = "," in work

    if has_dot and has_comma:
        last_dot = work.rfind(".")
        last_comma = work.rfind(",")
        if last_comma > last_dot:
            # European format: 12.500,00 or 1.234.567,89
            if work.count(",") != 1:
                raise ValueError(f"Malformed European monetary value for {context}: {orig_value!r}")
            int_part, frac_part = work.split(",")
            if not frac_part.isdigit() or not re.fullmatch(r"\d{1,3}(?:\.\d{3})+", int_part):
                raise ValueError(f"Malformed European monetary value for {context}: {orig_value!r}")
            return f"{int_part.replace('.', '')}.{frac_part}", "decimal_comma"
        # US/UK format: 12,500.00 or 1,234,567.89
        if work.count(".") != 1:
            raise ValueError(f"Malformed monetary value for {context}: {orig_value!r}")
        int_part, frac_part = work.split(".")
        if not frac_part.isdigit() or not re.fullmatch(r"\d{1,3}(?:,\d{3})+", int_part):
            raise ValueError(f"Malformed monetary value for {context}: {orig_value!r}")
        return f"{int_part.replace(',', '')}.{frac_part}", None

    if has_comma:
        if work.count(",") > 1:
            if not re.fullmatch(r"\d{1,3}(?:,\d{3}){2,}", work):
                raise ValueError(f"Malformed comma grouping for {context}: {orig_value!r}")
            return work.replace(",", ""), None
        left, right = work.split(",")
        if not right.isdigit() or (left != "" and not left.isdigit()):
            raise ValueError(f"Malformed monetary value for {context}: {orig_value!r}")
        if left == "":
            return f"0.{right}", "decimal_comma"
        if len(right) != 3 or left.startswith("0") or len(left) > 3:
            # Unambiguous decimal comma: e.g. 25,00 / 25,5 / 0,500 / 1234,50
            return f"{left}.{right}", "decimal_comma"
        # Single comma with 3 digits after non-zero 1-3 digit prefix (e.g. $1,250)
        return f"{left}{right}", "single_comma_3digit"

    if has_dot:
        if work.count(".") > 1:
            if not re.fullmatch(r"\d{1,3}(?:\.\d{3}){2,}", work):
                raise ValueError(f"Malformed dot grouping for {context}: {orig_value!r}")
            return work.replace(".", ""), None
        left, right = work.split(".")
        if not right.isdigit() or (left != "" and not left.isdigit()):
            raise ValueError(f"Malformed monetary value for {context}: {orig_value!r}")
        if left == "":
            return f"0.{right}", None
        if 1 <= len(left) <= 3 and not left.startswith("0") and len(right) == 3:
            # Ambiguous between EU dot-thousands (e.g. €12.500) and 3-decimal precision ($12.500)
            return f"{left}.{right}", "ambiguous_dot_3digit"
        return f"{left}.{right}", None

    if not work.isdigit():
        raise ValueError(f"Unparseable monetary value for {context}: {orig_value!r}")
    return work, None


def _to_cents(
    value: Any,
    context: str,
    corrections: list[str],
    *,
    format_tags: set[str] | None = None,
    source_issues: list[dict[str, str]] | None = None,
) -> int:
    """Convert a Decimal, int, or monetary string to exact integer cents within SQLite bounds."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Missing or invalid monetary value for {context}: {value!r}")
    if isinstance(value, Decimal):
        _validate_decimal_bounds(value, context)
        dec = value
    elif isinstance(value, int):
        if abs(value) > _MAX_CENTS // 100:
            raise ValueError(f"Monetary value for {context} exceeds supported bounds")
        dec = Decimal(value)
    elif isinstance(value, str):
        raw_str = value.strip()
        if not raw_str:
            raise ValueError(f"Empty monetary value for {context}")
        if len(raw_str) > _MAX_DECIMAL_STR_LEN:
            raise ValueError(f"Monetary value for {context} exceeds maximum supported length")
        negative = False
        s = raw_str.replace("\u2212", "-")
        if s.startswith("(") and s.endswith(")"):
            negative = True
            s = s[1:-1].strip()
        s = _CURRENCY_RE.sub("", s).strip()
        if s.startswith("-"):
            negative = not negative
            s = s[1:].strip()
        elif s.startswith("+"):
            s = s[1:].strip()
        s = _repair_ocr_token(s, context, corrections)
        norm_s, fmt_tag = _normalize_numeric_str(s, context, value)
        try:
            dec = Decimal(norm_s)
        except InvalidOperation as exc:
            raise ValueError(
                f"Unparseable monetary value for {context}: {value!r}"
            ) from exc
        _validate_decimal_bounds(dec, context)
        if negative:
            dec = -dec
        if fmt_tag and format_tags is not None:
            format_tags.add(fmt_tag)
        if fmt_tag == "ambiguous_dot_3digit" and source_issues is not None:
            if not any(i["code"] == "ambiguous_number_format" for i in source_issues):
                _add_issue(
                    source_issues,
                    "ambiguous_number_format",
                    (
                        f"Monetary value {raw_str!r} in {context} has a single dot followed by "
                        "three digits (ambiguous between decimal fraction and thousands grouping); "
                        "confirm exact amount before payment."
                    ),
                    level="review",
                )
    else:
        raise ValueError(f"Unsupported monetary type for {context}: {type(value).__name__}")

    # Check magnitude before scaling/rounding so large exponents can never allocate huge ints.
    if dec != 0 and dec.adjusted() > 13:
        raise ValueError(f"Monetary value for {context} exceeds supported bounds")
    cents_dec = dec * Decimal(100)
    integral = cents_dec.to_integral_value(rounding=ROUND_HALF_UP)
    cents_int = int(integral)
    if abs(cents_int) > _MAX_CENTS:
        raise ValueError(f"Monetary value for {context} exceeds supported bounds")
    if cents_dec != integral:
        corrections.append(
            f"Rounded fractional cents in {context}: {dec} -> {cents_int} cents"
        )
    return cents_int


def _to_int_qty(value: Any, context: str, corrections: list[str]) -> int:
    """Convert quantity value to exact int within safe bounds, preserving negatives."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Invalid quantity for {context}: {value!r}")
    if isinstance(value, int):
        if abs(value) > _MAX_QTY:
            raise ValueError(f"Quantity for {context} exceeds supported bounds")
        return value
    if isinstance(value, Decimal):
        _validate_decimal_bounds(value, context)
        if value != 0 and value.adjusted() > 12:
            raise ValueError(f"Quantity for {context} exceeds supported bounds")
        if value != value.to_integral_value():
            raise ValueError(f"Non-integer quantity for {context}: {value}")
        qty = int(value)
        if abs(qty) > _MAX_QTY:
            raise ValueError(f"Quantity for {context} exceeds supported bounds")
        return qty
    if isinstance(value, str):
        raw_s = value.strip()
        if not raw_s:
            raise ValueError(f"Empty quantity for {context}")
        if len(raw_s) > _MAX_DECIMAL_STR_LEN:
            raise ValueError(f"Quantity for {context} exceeds maximum supported length")
        s = _repair_ocr_token(raw_s.replace("\u2212", "-"), context, corrections)
        sign = ""
        if s[:1] in ("-", "+"):
            sign, s = s[0], s[1:].strip()
        norm_s, _ = _normalize_numeric_str(s, context, value)
        try:
            dec = Decimal(sign + norm_s)
        except InvalidOperation as exc:
            raise ValueError(f"Unparseable quantity for {context}: {value!r}") from exc
        _validate_decimal_bounds(dec, context)
        if dec != 0 and dec.adjusted() > 12:
            raise ValueError(f"Quantity for {context} exceeds supported bounds")
        if dec != dec.to_integral_value():
            raise ValueError(f"Non-integer quantity for {context}: {value!r}")
        qty = int(dec)
        if abs(qty) > _MAX_QTY:
            raise ValueError(f"Quantity for {context} exceeds supported bounds")
        return qty
    raise ValueError(f"Unsupported quantity type for {context}: {type(value).__name__}")


def _parse_tax_rate(value: Any) -> Decimal | None:
    """Parse a tax rate into a Decimal fraction (e.g. '10%' or '7,5%' -> Decimal)."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid boolean tax_rate: {value!r}")
    if isinstance(value, Decimal):
        _validate_decimal_bounds(value, "tax_rate")
        return value
    if isinstance(value, int):
        if abs(value) > 1000:
            raise ValueError(f"Out-of-range tax_rate: {value!r}")
        return Decimal(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        if len(s) > 32:
            raise ValueError(f"Oversized tax_rate: {value!r}")
        is_pct = s.endswith("%")
        if is_pct:
            s = s[:-1].strip()
        if "," in s and "." not in s and s.count(",") == 1:
            left, right = s.split(",")
            if left.lstrip("+-").isdigit() and right.isdigit():
                s = f"{left}.{right}"
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"Unparseable tax_rate: {value!r}") from exc
        _validate_decimal_bounds(dec, "tax_rate")
        return dec / Decimal(100) if is_pct else dec
    raise ValueError(f"Unsupported tax_rate type: {type(value).__name__}")


def _check_tax_rate(
    tax_rate_raw: Any,
    subtotal: int | None,
    lines: list[dict[str, Any]],
    tax: int,
    source_issues: list[dict[str, str]],
) -> None:
    if tax_rate_raw is None or (isinstance(tax_rate_raw, str) and not tax_rate_raw.strip()):
        return
    try:
        rate = _parse_tax_rate(tax_rate_raw)
    except ValueError as exc:
        _add_issue(source_issues, "invalid_tax_rate", str(exc), level="block")
        return
    if rate is None:
        return
    if rate < Decimal(0) or rate > Decimal(1):
        _add_issue(
            source_issues,
            "invalid_tax_rate",
            f"Declared tax rate {tax_rate_raw!r} is outside [0%, 100%].",
            level="block",
        )
        return

    base = subtotal if subtotal is not None else sum(l["qty"] * l["unit"] for l in lines)
    if base < 0 and rate > 0:
        return
    expected = int((Decimal(max(base, 0)) * rate).to_integral_value(rounding=ROUND_HALF_UP))
    if abs(tax - expected) > 1:
        pct = (rate * Decimal(100)).normalize()
        _add_issue(
            source_issues,
            "tax_rate_mismatch",
            (
                f"Declared tax rate ({pct}%) implies {expected} cents on taxable base "
                f"{base} cents, but stated tax is {tax} cents."
            ),
            level="block",
        )


def _script_bucket(ch: str) -> str | None:
    if not unicodedata.category(ch).startswith("L"):
        return None
    name = unicodedata.name(ch, "")
    if "LATIN" in name:
        return "LATIN"
    if "CYRILLIC" in name:
        return "CYRILLIC"
    if "GREEK" in name:
        return "GREEK"
    return "OTHER"


def _scan_identifier_spoofing(
    raw_id: str,
    vendor: str,
    source_issues: list[dict[str, str]],
) -> None:
    for field_name, value in (("invoice number", raw_id), ("vendor name", vendor)):
        if not value:
            continue
        if any(
            unicodedata.category(ch) in ("Cf", "Cc") and ch not in ("\t", "\n", "\r")
            for ch in value
        ):
            _add_issue(
                source_issues,
                "suspicious_identifier_characters",
                (
                    f"Document {field_name} contains invisible or control characters; "
                    "verify supplier and invoice identity before payment."
                ),
                level="review",
            )
            continue
        scripts = {s for ch in value if (s := _script_bucket(ch)) is not None}
        if field_name == "invoice number":
            if scripts - {"LATIN"}:
                _add_issue(
                    source_issues,
                    "homoglyph_identifier",
                    (
                        f"Invoice number '{value}' contains non-Latin script characters "
                        "(possible homoglyph spoof); verify identity before payment."
                    ),
                    level="review",
                )
        else:
            if "LATIN" in scripts and (scripts & {"CYRILLIC", "GREEK"}):
                _add_issue(
                    source_issues,
                    "homoglyph_identifier",
                    (
                        f"Vendor name '{value}' mixes Latin with Cyrillic/Greek characters "
                        "(possible homoglyph spoof); verify supplier identity before payment."
                    ),
                    level="review",
                )


def _scan_suspicious_instructions(
    texts: list[str],
    source_issues: list[dict[str, str]],
) -> None:
    snippets: list[str] = []
    seen: set[str] = set()
    for text in texts:
        if not text:
            continue
        # Scan both line-preserved text and whitespace-collapsed text (handles wrapped PDF/JSON lines).
        collapsed = " ".join(text.split())
        variants = (text, collapsed) if collapsed != text else (text,)
        for candidate in variants:
            for pattern in _SUSPICIOUS_PATTERNS:
                m = pattern.search(candidate)
                if m:
                    snippet = " ".join(m.group(0).split())
                    key = snippet.casefold()
                    if key not in seen:
                        seen.add(key)
                        snippets.append(snippet)
    if snippets:
        shown = "; ".join(f"'{s}'" for s in snippets[:3])
        _add_issue(
            source_issues,
            "suspicious_payment_instruction",
            (
                f"Document contains suspicious payment, beneficiary, secrecy, or review-bypass "
                f"instruction ({shown}); verify through an independent channel before payment."
            ),
            level="review",
        )


def _parse_date_candidate(
    value: Any, field: str, corrections: list[str]
) -> dict[str, Any]:
    """Classify a raw date into empty, unambiguous ISO, ambiguous numeric, or invalid."""
    if value is None:
        return {"status": "empty", "iso": None}
    orig = str(value).strip()
    if not orig or orig.lower() in {"null", "none", "n/a", "-"}:
        return {"status": "empty", "iso": None}
    if len(orig) > 64:
        corrections.append(f"Unparseable {field} date '{orig[:48]}...' -> null")
        return {"status": "invalid", "iso": None, "raw": orig}

    repaired = _repair_ocr_date(orig, field, corrections)
    cleaned = re.sub(r"\s+", " ", repaired).strip()

    # 1. Year-first numeric (ISO YYYY-MM-DD, YYYY/MM/DD, YYYY.MM.DD, optional timestamp)
    m_iso = _ISO_YMD_DATE_RE.fullmatch(cleaned)
    if m_iso:
        year, _, month, day = (
            int(m_iso.group(1)),
            m_iso.group(2),
            int(m_iso.group(3)),
            int(m_iso.group(4)),
        )
        try:
            iso = datetime(year, month, day).strftime("%Y-%m-%d")
            return {"status": "unambiguous", "iso": iso, "style": "iso", "raw": orig}
        except ValueError:
            corrections.append(f"Unparseable {field} date '{orig}' -> null")
            return {"status": "invalid", "iso": None, "raw": orig}

    # 2. Numeric DD/MM/YYYY vs MM/DD/YYYY (supports '/', '.', '-')
    m_num = _NUM_DMY_MDY_DATE_RE.fullmatch(cleaned)
    if m_num:
        a, sep, b, year = (
            int(m_num.group(1)),
            m_num.group(2),
            int(m_num.group(3)),
            int(m_num.group(4)),
        )
        mdy_iso: str | None = None
        dmy_iso: str | None = None
        try:
            mdy_iso = datetime(year, a, b).strftime("%Y-%m-%d")
        except ValueError:
            pass
        try:
            dmy_iso = datetime(year, b, a).strftime("%Y-%m-%d")
        except ValueError:
            pass

        if mdy_iso and not dmy_iso:
            return {
                "status": "unambiguous",
                "iso": mdy_iso,
                "style": "mdy",
                "sep": sep,
                "raw": orig,
            }
        if dmy_iso and not mdy_iso:
            return {
                "status": "unambiguous",
                "iso": dmy_iso,
                "style": "dmy",
                "sep": sep,
                "raw": orig,
            }
        if mdy_iso and dmy_iso:
            if mdy_iso == dmy_iso:
                return {
                    "status": "unambiguous",
                    "iso": mdy_iso,
                    "style": "same",
                    "sep": sep,
                    "raw": orig,
                }
            return {
                "status": "ambiguous",
                "iso": None,
                "mdy_iso": mdy_iso,
                "dmy_iso": dmy_iso,
                "sep": sep,
                "raw": orig,
            }
        corrections.append(f"Unparseable {field} date '{orig}' -> null")
        return {"status": "invalid", "iso": None, "raw": orig}

    # 3. Named-month dates (always unambiguous because month is spelled out)
    named = _DATE_ORDINAL_RE.sub(r"\1", cleaned)
    named = _DATE_MONTH_DOT_RE.sub(
        lambda m: "Sep" if m.group(1).lower() == "sept" else m.group(1), named
    )
    named = re.sub(r"^(\d{1,2})\.\s+", r"\1 ", named)
    for fmt in _DATE_FORMATS:
        try:
            iso = datetime.strptime(named, fmt).strftime("%Y-%m-%d")
            return {"status": "unambiguous", "iso": iso, "style": "named", "raw": orig}
        except ValueError:
            continue

    corrections.append(f"Unparseable {field} date '{orig}' -> null")
    return {"status": "invalid", "iso": None, "raw": orig}


def _date_conflict_key(value: Any, field: str) -> str:
    res = _parse_date_candidate(value, field, [])
    if res["status"] == "unambiguous" and res["iso"]:
        return res["iso"]
    if res["status"] == "ambiguous":
        return f"ambiguous:{res['raw']}"
    return str(value).strip()


def _resolve_document_dates(
    date_val: Any,
    due_val: Any,
    corrections: list[str],
    source_issues: list[dict[str, str]],
) -> tuple[str | None, str | None]:
    """Parse invoice & due dates cleanly; route ambiguous numeric dates to review."""
    inv = _parse_date_candidate(date_val, "invoice", corrections)
    due = _parse_date_candidate(due_val, "due", corrections)

    if (
        inv["status"] == "unambiguous"
        and due["status"] == "unambiguous"
        and {inv.get("style"), due.get("style")} == {"dmy", "mdy"}
    ):
        _add_issue(
            source_issues,
            "mixed_date_formats",
            (
                f"Invoice date '{inv['raw']}' and due date '{due['raw']}' mix DD/MM/YYYY "
                "and MM/DD/YYYY numeric conventions; confirm dates before payment."
            ),
            level="review",
        )

    if inv["status"] != "ambiguous" and due["status"] != "ambiguous":
        return inv["iso"], due["iso"]

    ambig_parts: list[str] = []
    for field_label, res in (("invoice", inv), ("due", due)):
        if res["status"] == "ambiguous":
            ambig_parts.append(
                f"{field_label} date '{res['raw']}' ({res['dmy_iso']} DD/MM/YYYY or {res['mdy_iso']} MM/DD/YYYY)"
            )
    if ambig_parts:
        _add_issue(
            source_issues,
            "ambiguous_date",
            (
                f"Ambiguous numeric {' and '.join(ambig_parts)}; "
                "confirm date format before payment."
            ),
            level="review",
        )

    if inv["status"] == "ambiguous" and due["status"] == "ambiguous":
        dmy_ok = inv["dmy_iso"] <= due["dmy_iso"]
        mdy_ok = inv["mdy_iso"] <= due["mdy_iso"]
        if dmy_ok and not mdy_ok:
            return inv["dmy_iso"], due["dmy_iso"]
        if mdy_ok and not dmy_ok:
            return inv["mdy_iso"], due["mdy_iso"]
        if inv["sep"] == "." or due["sep"] == ".":
            return inv["dmy_iso"], due["dmy_iso"]
        return inv["mdy_iso"], due["mdy_iso"]

    if inv["status"] == "ambiguous":
        due_iso = due["iso"]
        if due_iso is not None:
            dmy_ok = inv["dmy_iso"] <= due_iso
            mdy_ok = inv["mdy_iso"] <= due_iso
            if dmy_ok and not mdy_ok:
                return inv["dmy_iso"], due_iso
            if mdy_ok and not dmy_ok:
                return inv["mdy_iso"], due_iso
            if due.get("style") == "dmy":
                return inv["dmy_iso"], due_iso
            if due.get("style") == "mdy":
                return inv["mdy_iso"], due_iso
        chosen = inv["dmy_iso"] if inv["sep"] == "." else inv["mdy_iso"]
        return chosen, due_iso

    # Only due is ambiguous
    inv_iso = inv["iso"]
    if inv_iso is not None:
        dmy_ok = inv_iso <= due["dmy_iso"]
        mdy_ok = inv_iso <= due["mdy_iso"]
        if dmy_ok and not mdy_ok:
            return inv_iso, due["dmy_iso"]
        if mdy_ok and not dmy_ok:
            return inv_iso, due["mdy_iso"]
        if inv.get("style") == "dmy":
            return inv_iso, due["dmy_iso"]
        if inv.get("style") == "mdy":
            return inv_iso, due["mdy_iso"]
    chosen = due["dmy_iso"] if due["sep"] == "." else due["mdy_iso"]
    return inv_iso, chosen


def _normalize_id_and_rev(
    raw_id: str,
    raw_rev: str,
    corrections: list[str],
    source_issues: list[dict[str, str]] | None = None,
) -> tuple[str, str]:
    """Normalize invoice ID to 'INV-<digits>' and revision to '' or 'R<n>'."""
    orig_id = raw_id.strip()
    work_id = orig_id.lstrip("#").strip()
    rev = (raw_rev or "").strip()

    emb = re.search(rf"(?:[\s._-]+|(?<=\d)){_REV_MARKER}$", work_id, re.IGNORECASE)
    if emb:
        marker = "R" + (emb.group(1).lstrip("0") or "0")
        if rev:
            explicit = re.fullmatch(_REV_MARKER, rev, re.IGNORECASE)
            digits = explicit.group(1) if explicit else rev
            if not digits.isdigit() or marker != "R" + (digits.lstrip("0") or "0"):
                raise ValueError("Invoice number and revision field disagree")
        rev = marker
        work_id = work_id[: emb.start()].strip()

    m_inv = re.fullmatch(r"INV[\s_#-]*([0-9Oo]+)", work_id, re.IGNORECASE)
    m_num = re.fullmatch(r"([0-9Oo]+)", work_id)
    numeric = m_inv or m_num
    if numeric:
        digits = _repair_ocr_token(numeric.group(1), "invoice id", corrections)
        canonical_digits = digits.lstrip("0") or "0"
        norm_id = "INV-" + canonical_digits
        # Only log normalization as a correction when leading zeros were dropped;
        # clean numeric IDs like '1099' or 'INV 1099' are formatting, not OCR errors.
        if canonical_digits != digits:
            corrections.append(f"Normalized invoice id '{orig_id}' -> '{norm_id}'")
    else:
        norm_id = re.sub(r"\s+", "-", work_id).upper()
        if source_issues is not None and _AMBIGUOUS_SUFFIX_RE.fullmatch(norm_id):
            _add_issue(
                source_issues,
                "ambiguous_id_suffix",
                (
                    f"Invoice ID '{norm_id}' carries a non-numeric suffix that may indicate "
                    f"a revision or related obligation; confirm before payment."
                ),
                level="review",
            )

    norm_rev = ""
    if rev:
        m_rev = re.fullmatch(_REV_MARKER, rev, re.IGNORECASE)
        number = m_rev.group(1) if m_rev else rev
        norm_rev = "R" + (number.lstrip("0") or "0") if number.isdigit() else rev.upper()
        if norm_rev != rev:
            corrections.append(f"Normalized revision '{rev}' -> '{norm_rev}'")

    return norm_id, norm_rev


def base_invoice_id(invoice: str) -> str:
    """Resolve historical ledger entries under the same rules as new files."""
    return _normalize_id_and_rev(invoice, "", [])[0]


def _normalize_sku_and_note(
    raw_sku: str, raw_note: str | None, corrections: list[str]
) -> tuple[str, str]:
    """Extract parenthetical line note and normalize spaced single-char SKU suffix."""
    sku = re.sub(r"\s+", " ", (raw_sku or "").strip())
    note = re.sub(r"\s+", " ", (raw_note or "").strip())

    paren = re.match(r"^(?P<base>.+?)\s*\((?P<note>[^()]+)\)\s*$", sku)
    if paren:
        sku = paren.group("base").strip()
        p_note = paren.group("note").strip()
        note = f"{p_note}; {note}" if note else p_note

    normalized = re.sub(r"\b([A-Za-z]{2,})\s+([A-Z0-9])\b", r"\1\2", sku)
    if normalized != sku:
        corrections.append(f"Normalized SKU '{sku}' -> '{normalized}'")
    return normalized, note


class _Amounts:
    """Only monetary fields and currency declarations can identify the billed currency."""

    def __init__(
        self,
        corrections: list[str],
        source_issues: list[dict[str, str]] | None = None,
    ):
        self.corrections = corrections
        self.source_issues = source_issues
        self.codes: set[str] = set()
        self.format_tags: set[str] = set()

    def add_declared(self, declared: Any) -> None:
        if declared is None:
            return
        if not isinstance(declared, str):
            raise ValueError("Unsupported currency field")
        self.codes.add(_norm_currency_token(declared))

    def cents(self, value: Any, context: str) -> int:
        if isinstance(value, str):
            for tok in _CURRENCY_RE.findall(value):
                self.codes.add(_norm_currency_token(tok))
        val = _to_cents(
            value,
            context,
            self.corrections,
            format_tags=self.format_tags,
            source_issues=self.source_issues,
        )
        if (
            self.source_issues is not None
            and {"decimal_comma", "single_comma_3digit"} <= self.format_tags
            and not any(i["code"] == "ambiguous_number_format" for i in self.source_issues)
        ):
            _add_issue(
                self.source_issues,
                "ambiguous_number_format",
                (
                    "Document mixes decimal-comma amounts with 3-digit comma-grouped numbers; "
                    "confirm exact amounts before payment."
                ),
                level="review",
            )
        return val

    @property
    def has_explicit_currency(self) -> bool:
        return bool(self.codes)

    def currency(self, declared: Any = None) -> str:
        if declared is not None:
            self.add_declared(declared)
        if len(self.codes) > 1:
            raise ValueError("Conflicting currencies in invoice amounts or header")
        # The case's unmarked numeric invoices use dollars.
        return next(iter(self.codes), "USD")


def _line(sku, qty, unit, note, amount, idx, amounts):
    row = {"sku": sku, "qty": qty, "unit": unit, "note": note}
    if amount is not None and amount != "":
        row["stated"] = amounts.cents(amount, f"line {idx} amount")
    return row


def _validate_record_arithmetic_bounds(
    *,
    filename: str,
    lines: list[dict[str, Any]],
    subtotal: int | None,
    tax: int,
    shipping: int,
    total: int,
) -> None:
    """Ensure every line extension, SKU total, subtotal, total, and variance stays SQLite INT64-safe."""
    sku_qty: dict[str, int] = {}
    lines_subtotal = 0
    for idx, line in enumerate(lines, start=1):
        qty = line["qty"]
        unit = line["unit"]
        if abs(qty) > _MAX_QTY or abs(unit) > _MAX_CENTS:
            raise ValueError(f"Line {idx} values exceed supported bounds in '{filename}'")
        ext = qty * unit
        if abs(ext) > _MAX_CENTS:
            raise ValueError(f"Line {idx} extended amount exceeds supported bounds in '{filename}'")
        stated = line.get("stated")
        if stated is not None and abs(stated) > _MAX_CENTS:
            raise ValueError(f"Line {idx} stated amount exceeds supported bounds in '{filename}'")
        lines_subtotal += ext
        if abs(lines_subtotal) > _MAX_CENTS:
            raise ValueError(f"Line item subtotal exceeds supported bounds in '{filename}'")
        sku = line.get("sku", "")
        if sku:
            sku_qty[sku] = sku_qty.get(sku, 0) + qty
            if abs(sku_qty[sku]) > _MAX_QTY:
                raise ValueError(f"Aggregate SKU quantity exceeds supported bounds in '{filename}'")

    for label, val in (("subtotal", subtotal), ("tax", tax), ("shipping", shipping), ("total", total)):
        if val is not None and abs(val) > _MAX_CENTS:
            raise ValueError(f"Invoice {label} exceeds supported bounds in '{filename}'")

    computed = lines_subtotal + tax + shipping
    if abs(computed) > _MAX_CENTS or abs(total - computed) > _SQLITE_INT64_MAX:
        raise ValueError(f"Invoice arithmetic exceeds SQLite integer bounds in '{filename}'")


def _build_record(
    *,
    filename: str,
    raw_id: Any,
    raw_rev: Any,
    vendor: str,
    date_val: Any,
    due_val: Any,
    currency: str,
    lines: list[dict[str, Any]],
    subtotal: int | None,
    tax: int,
    shipping: int,
    total: int | None,
    corrections: list[str],
    source_issues: list[dict[str, str]],
    raw: str,
    tax_rate: Any = None,
    extra_texts: list[str] | None = None,
) -> dict[str, Any]:
    if isinstance(raw_id, bool) or raw_id is None or not str(raw_id).strip():
        raise ValueError(f"Missing invoice id in document '{filename}'")
    if total is None:
        raise ValueError(f"Missing invoice total in document '{filename}'")
    if isinstance(raw_rev, bool):
        raise ValueError(f"Invalid revision value in document '{filename}'")

    _validate_record_arithmetic_bounds(
        filename=filename,
        lines=lines,
        subtotal=subtotal,
        tax=tax,
        shipping=shipping,
        total=total,
    )

    rev_str = "" if raw_rev is None else str(raw_rev)
    norm_id, norm_rev = _normalize_id_and_rev(
        str(raw_id), rev_str, corrections, source_issues
    )
    date_iso, due_iso = _resolve_document_dates(
        date_val, due_val, corrections, source_issues
    )

    _check_tax_rate(tax_rate, subtotal, lines, tax, source_issues)
    _scan_identifier_spoofing(str(raw_id).strip(), vendor.strip() if vendor else "", source_issues)

    scan_texts: list[str] = [raw]
    if vendor:
        scan_texts.append(vendor)
    for line in lines:
        if line.get("note"):
            scan_texts.append(str(line["note"]))
        if line.get("sku"):
            scan_texts.append(str(line["sku"]))
    if extra_texts:
        scan_texts.extend(extra_texts)
    _scan_suspicious_instructions(scan_texts, source_issues)

    return {
        "file": filename,
        "id": norm_id,
        "revision": norm_rev,
        "vendor": vendor.strip() if vendor else "",
        "date": date_iso,
        "due": due_iso,
        "currency": currency,
        "lines": lines,
        "subtotal": subtotal,
        "tax": tax,
        "shipping": shipping,
        "total": total,
        "corrections": corrections,
        "source_issues": _finalize_issues(source_issues),
        "raw": raw,
    }


def _first_key(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _is_empty_val(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


# ---------------------------------------------------------------------------
# JSON parser (duplicate-key, case-insensitive, null-shadow & section aware)
# ---------------------------------------------------------------------------


class _JsonObj:
    """Preserves raw (key, value) pairs so duplicate or shadowed keys are never lost."""

    __slots__ = ("pairs",)

    def __init__(self, pairs: list[tuple[str, Any]]):
        self.pairs = pairs


def _json_pairs_hook(pairs: list[tuple[str, Any]]) -> _JsonObj:
    return _JsonObj(pairs)


def _reject_json_constant(const: str) -> Any:
    raise ValueError(f"Invalid JSON numeric constant: {const}")


def _parse_json_decimal(token: str) -> Decimal:
    if len(token) > _MAX_DECIMAL_STR_LEN:
        raise ValueError(f"JSON numeric literal exceeds maximum supported length ({len(token)} chars)")
    try:
        dec = Decimal(token)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid JSON decimal literal: {token!r}") from exc
    _validate_decimal_bounds(dec, "JSON numeric literal", max_exp=_MAX_JSON_DECIMAL_EXP)
    return dec


def _parse_json_int(token: str) -> int:
    if len(token) > _MAX_DECIMAL_STR_LEN:
        raise ValueError(f"JSON integer literal exceeds maximum supported length ({len(token)} chars)")
    return int(token)


def _check_json_depth(raw: str, filename: str, max_depth: int = _MAX_NESTING_DEPTH) -> None:
    depth = 0
    in_string = False
    escaped = False
    for ch in raw:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{" or ch == "[":
            depth += 1
            if depth > max_depth:
                raise ValueError(
                    f"JSON nesting depth exceeds maximum supported limit ({max_depth}) in '{filename}'"
                )
        elif ch == "}" or ch == "]":
            if depth > 0:
                depth -= 1


def _json_check_duplicates(
    obj: _JsonObj,
    scope: str,
    amounts: _Amounts,
    source_issues: list[dict[str, str]],
) -> None:
    grouped: dict[str, list[tuple[str, Any]]] = {}
    for raw_k, val in obj.pairs:
        grouped.setdefault(_norm_key(raw_k), []).append((raw_k, val))

    handled_null_shadow = (
        set(_CURRENCY_FIELD_ALIASES)
        | set(_VENDOR_FIELD_ALIASES)
        | set(_ID_FIELD_ALIASES)
        | set(_REV_FIELD_ALIASES)
        | set(_DATE_FIELD_ALIASES)
        | set(_DUE_FIELD_ALIASES)
        | set(_SUBTOTAL_FIELD_ALIASES)
        | set(_TAX_FIELD_ALIASES)
        | set(_TAX_RATE_FIELD_ALIASES)
        | set(_SHIPPING_FIELD_ALIASES)
        | set(_TOTAL_FIELD_ALIASES)
        | set(_ITEM_SKU_ALIASES)
        | set(_ITEM_QTY_ALIASES)
        | set(_ITEM_UNIT_ALIASES)
        | set(_ITEM_AMOUNT_ALIASES)
        | set(_ITEM_NOTE_ALIASES)
    )

    for nk, entries in grouped.items():
        if len(entries) <= 1:
            continue
        non_empty = [(k, v) for k, v in entries if not _is_empty_val(v)]
        has_empty = len(non_empty) < len(entries)
        if nk in _CURRENCY_FIELD_ALIASES:
            for _, v in non_empty:
                amounts.add_declared(v)
        if has_empty and non_empty and nk not in handled_null_shadow:
            _add_issue(
                source_issues,
                "null_shadowed_field",
                f"Duplicate JSON key '{nk}' in {scope} mixes empty/null and non-empty values.",
                level="review",
            )
        distinct_repr = {repr(v) for _, v in non_empty}
        if len(distinct_repr) > 1:
            _add_issue(
                source_issues,
                "duplicate_key",
                f"Conflicting duplicate JSON key '{nk}' in {scope}.",
                level="block",
            )
        elif not has_empty:
            _add_issue(
                source_issues,
                "duplicate_key",
                f"Duplicate JSON key '{nk}' repeated in {scope}.",
                level="review",
            )


def _json_scan_all_currencies(
    node: Any,
    amounts: _Amounts,
    found: list[Any],
    empty_flag: list[bool],
) -> None:
    stack: list[Any] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, _JsonObj):
            for raw_k, val in reversed(cur.pairs):
                if _norm_key(raw_k) in _CURRENCY_FIELD_ALIASES:
                    if _is_empty_val(val):
                        empty_flag[0] = True
                    else:
                        found.append(val)
                        amounts.add_declared(val)
                else:
                    stack.append(val)
        elif isinstance(cur, list):
            for item in reversed(cur):
                stack.append(item)


def _json_unwrap_vendor(val: Any, source_issues: list[dict[str, str]]) -> str:
    if isinstance(val, _JsonObj):
        name_vals: list[tuple[str, Any]] = []
        for k, v in val.pairs:
            if _norm_key(k) in {"name", "vendor_name", "company", "legal_name"}:
                name_vals.append((k, v))
        non_empty = [str(v).strip() for _, v in name_vals if not _is_empty_val(v)]
        if len(non_empty) < len(name_vals) and non_empty:
            _add_issue(
                source_issues,
                "null_shadowed_field",
                "Vendor object mixes null/empty and populated name fields.",
                level="review",
            )
        if len({x.casefold() for x in non_empty}) > 1:
            _add_issue(
                source_issues,
                "conflicting_vendor",
                f"Conflicting vendor names in vendor object: {non_empty!r}.",
                level="block",
            )
        return non_empty[0] if non_empty else ""
    if val is None:
        return ""
    if isinstance(val, (list, dict)):
        raise ValueError("Invalid vendor structure in JSON")
    return str(val).strip()


def _json_collect_field(
    containers: list[tuple[str, _JsonObj]],
    aliases: tuple[str, ...],
    field_name: str,
    source_issues: list[dict[str, str]],
    *,
    normalizer=None,
) -> Any:
    alias_set = set(aliases)
    matches: list[tuple[str, str, Any]] = []
    for scope, obj in containers:
        for raw_k, val in obj.pairs:
            if _norm_key(raw_k) in alias_set:
                matches.append((scope, raw_k, val))
    if not matches:
        return None

    non_empty: list[tuple[str, str, Any]] = []
    empty_keys: list[str] = []
    for scope, raw_k, val in matches:
        if _is_empty_val(val):
            empty_keys.append(raw_k)
        else:
            non_empty.append((scope, raw_k, val))

    if empty_keys and non_empty:
        _add_issue(
            source_issues,
            "null_shadowed_field",
            (
                f"Field '{field_name}' had null/empty alias {empty_keys!r} alongside "
                f"populated alias '{non_empty[0][1]}'."
            ),
            level="review",
        )
    if not non_empty:
        return None

    values = [v for _, _, v in non_empty]
    if normalizer is not None:
        comparable = [normalizer(v) for v in values]
    else:
        comparable = [str(v).strip() if isinstance(v, str) else v for v in values]

    if len({repr(c) for c in comparable}) > 1:
        _add_issue(
            source_issues,
            f"conflicting_{field_name}",
            f"Conflicting values for '{field_name}' across JSON fields: {values!r}.",
            level="block",
        )
    return values[0]


def _json_collect_scan_texts(node: Any, out: list[str]) -> None:
    """Collect decoded JSON strings and key-value summaries for multi-field instruction scanning."""
    stack: list[Any] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if cur.strip():
                out.append(cur)
        elif isinstance(cur, _JsonObj):
            kv_parts: list[str] = []
            children: list[Any] = []
            for raw_k, val in cur.pairs:
                if isinstance(val, str) and val.strip():
                    out.append(val)
                    kv_parts.append(f"{raw_k}: {val}")
                elif isinstance(val, (int, Decimal)) and not isinstance(val, bool):
                    kv_parts.append(f"{raw_k}: {val}")
                elif isinstance(val, (_JsonObj, list)):
                    children.append(val)
            if kv_parts:
                out.append("; ".join(kv_parts))
            for child in reversed(children):
                stack.append(child)
        elif isinstance(cur, list):
            str_items: list[str] = []
            children = []
            for item in cur:
                if isinstance(item, str) and item.strip():
                    out.append(item)
                    str_items.append(item)
                elif isinstance(item, (_JsonObj, list)):
                    children.append(item)
            if len(str_items) > 1:
                out.append(" ".join(str_items))
            for child in reversed(children):
                stack.append(child)


def _parse_json(raw: str, filename: str) -> dict[str, Any]:
    corrections: list[str] = []
    source_issues: list[dict[str, str]] = []
    amounts = _Amounts(corrections, source_issues)
    _check_json_depth(raw, filename)
    try:
        data = json.loads(
            raw,
            parse_float=_parse_json_decimal,
            parse_int=_parse_json_int,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_json_pairs_hook,
        )
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Malformed or oversized JSON in '{filename}': {exc}") from exc

    if not isinstance(data, _JsonObj):
        raise ValueError(f"Expected JSON object in '{filename}'")

    _json_check_duplicates(data, "root", amounts, source_issues)

    # Collect root plus known nested header/totals/metadata containers
    section_names = {
        "header", "totals", "summary", "metadata", "invoice",
        "payment", "billing", "amounts", "charges", "details", "info", "footer",
    }
    containers: list[tuple[str, _JsonObj]] = [("root", data)]
    for raw_k, val in data.pairs:
        nk = _norm_key(raw_k)
        if nk in section_names and isinstance(val, _JsonObj):
            _json_check_duplicates(val, nk, amounts, source_issues)
            containers.append((nk, val))

    # Recursively scan the entire JSON tree for currency declarations (displaced/nested/line-level)
    currency_empty = [False]
    currency_found: list[Any] = []
    _json_scan_all_currencies(data, amounts, currency_found, currency_empty)
    if currency_empty[0] and currency_found:
        _add_issue(
            source_issues,
            "null_shadowed_field",
            "Currency field had a null/empty alias alongside a populated currency value.",
            level="review",
        )

    # Extract vendor (supports string or nested object, and detects conflicting vendor aliases)
    vendor_entries: list[tuple[str, Any]] = []
    for _, obj in containers:
        for raw_k, val in obj.pairs:
            if _norm_key(raw_k) in _VENDOR_FIELD_ALIASES:
                if isinstance(val, _JsonObj):
                    _json_check_duplicates(val, raw_k, amounts, source_issues)
                vendor_entries.append((raw_k, val))
    vendor_names = []
    vendor_empty = False
    for _, val in vendor_entries:
        unwrapped = _json_unwrap_vendor(val, source_issues)
        if not unwrapped:
            vendor_empty = True
        else:
            vendor_names.append(unwrapped)
    if vendor_empty and vendor_names:
        _add_issue(
            source_issues,
            "null_shadowed_field",
            "Vendor field had a null/empty alias alongside a populated vendor name.",
            level="review",
        )
    if len({v.casefold() for v in vendor_names}) > 1:
        _add_issue(
            source_issues,
            "conflicting_vendor",
            f"Conflicting vendor values in JSON: {vendor_names!r}.",
            level="block",
        )
    vendor = vendor_names[0] if vendor_names else ""

    # Extract line items (detect multiple item arrays)
    item_lists: list[tuple[str, list[Any]]] = []
    for scope, obj in containers:
        for raw_k, val in obj.pairs:
            if _norm_key(raw_k) in _ITEMS_CONTAINER_ALIASES:
                if val is None:
                    continue
                if not isinstance(val, list):
                    raise ValueError(f"Invalid line items field '{raw_k}' in '{filename}'")
                item_lists.append((f"{scope}.{raw_k}", val))
    if len(item_lists) > 1:
        _add_issue(
            source_issues,
            "conflicting_line_items",
            f"Multiple line-item collections found in JSON: {[n for n, _ in item_lists]!r}.",
            level="block",
        )

    lines: list[dict[str, Any]] = []
    for _, raw_items in item_lists:
        for entry in raw_items:
            idx = len(lines) + 1
            if not isinstance(entry, _JsonObj):
                raise ValueError(f"Invalid line item #{idx} in '{filename}'")
            _json_check_duplicates(entry, f"line {idx}", amounts, source_issues)
            # Check line-level currency declarations too
            for raw_k, val in entry.pairs:
                if _norm_key(raw_k) in _CURRENCY_FIELD_ALIASES and not _is_empty_val(val):
                    amounts.add_declared(val)
            ec = [(f"line {idx}", entry)]
            raw_sku = _json_collect_field(ec, _ITEM_SKU_ALIASES, f"line_{idx}_item", source_issues)
            raw_note = _json_collect_field(ec, _ITEM_NOTE_ALIASES, f"line_{idx}_note", source_issues)
            raw_qty = _json_collect_field(ec, _ITEM_QTY_ALIASES, f"line_{idx}_qty", source_issues)
            raw_unit = _json_collect_field(ec, _ITEM_UNIT_ALIASES, f"line_{idx}_unit", source_issues)
            raw_amt = _json_collect_field(ec, _ITEM_AMOUNT_ALIASES, f"line_{idx}_amount", source_issues)

            sku, note = _normalize_sku_and_note(
                "" if raw_sku is None else str(raw_sku),
                None if raw_note is None else str(raw_note),
                corrections,
            )
            qty = _to_int_qty(raw_qty, f"line {idx} qty", corrections)
            unit = amounts.cents(raw_unit, f"line {idx} unit")
            lines.append(_line(sku, qty, unit, note, raw_amt, idx, amounts))

    raw_id = _json_collect_field(
        containers, _ID_FIELD_ALIASES, "invoice_number", source_issues,
        normalizer=lambda v: base_invoice_id(str(v)) if str(v).strip() else "",
    )
    raw_rev = _json_collect_field(containers, _REV_FIELD_ALIASES, "revision", source_issues)
    date_val = _json_collect_field(containers, _DATE_FIELD_ALIASES, "date", source_issues)
    due_val = _json_collect_field(containers, _DUE_FIELD_ALIASES, "due_date", source_issues)
    sub_raw = _json_collect_field(containers, _SUBTOTAL_FIELD_ALIASES, "subtotal", source_issues)
    tax_raw = _json_collect_field(containers, _TAX_FIELD_ALIASES, "tax", source_issues)
    tax_rate_raw = _json_collect_field(containers, _TAX_RATE_FIELD_ALIASES, "tax_rate", source_issues)
    ship_raw = _json_collect_field(containers, _SHIPPING_FIELD_ALIASES, "shipping", source_issues)
    tot_raw = _json_collect_field(containers, _TOTAL_FIELD_ALIASES, "total", source_issues)

    json_texts: list[str] = []
    _json_collect_scan_texts(data, json_texts)

    return _build_record(
        filename=filename,
        raw_id=raw_id,
        raw_rev=raw_rev,
        vendor=vendor,
        date_val=date_val,
        due_val=due_val,
        lines=lines,
        subtotal=amounts.cents(sub_raw, "subtotal") if sub_raw is not None else None,
        tax=amounts.cents(tax_raw, "tax") if tax_raw is not None else 0,
        shipping=amounts.cents(ship_raw, "shipping") if ship_raw is not None else 0,
        total=amounts.cents(tot_raw, "total") if tot_raw is not None else None,
        currency=amounts.currency(),
        corrections=corrections,
        source_issues=source_issues,
        raw=raw,
        tax_rate=tax_rate_raw,
        extra_texts=json_texts,
    )


# ---------------------------------------------------------------------------
# XML parser (DTD-safe, full-tree currency, repeated section & tag aware)
# ---------------------------------------------------------------------------


def _local_tag(tag: str) -> str:
    return _norm_key(tag.rsplit("}", 1)[-1])


def _xml_element_text(elem: ET.Element, source_issues: list[dict[str, str]]) -> str:
    if len(elem):
        names = [
            (child.text or "").strip()
            for child in elem
            if _local_tag(child.tag) in {"name", "vendor_name", "company", "legal_name"}
        ]
        non_empty = [n for n in names if n]
        if len(non_empty) < len(names) and non_empty:
            _add_issue(
                source_issues,
                "null_shadowed_field",
                f"XML element <{_local_tag(elem.tag)}> mixes empty and populated <name> elements.",
                level="review",
            )
        if len({n.casefold() for n in non_empty}) > 1:
            _add_issue(
                source_issues,
                "conflicting_vendor",
                f"Conflicting nested names inside <{_local_tag(elem.tag)}>: {non_empty!r}.",
                level="block",
            )
        if non_empty:
            return non_empty[0]
    return (elem.text or "").strip()


def _xml_collect_field(
    parents: list[ET.Element],
    aliases: tuple[str, ...],
    field_name: str,
    source_issues: list[dict[str, str]],
    *,
    normalizer=None,
) -> str | None:
    wanted = set(aliases)
    seen_ids: set[int] = set()
    non_empty: list[str] = []
    saw_empty = False
    for parent in parents:
        if id(parent) in seen_ids:
            continue
        seen_ids.add(id(parent))
        for child in parent:
            if _local_tag(child.tag) in wanted:
                txt = _xml_element_text(child, source_issues)
                if txt:
                    non_empty.append(txt)
                else:
                    saw_empty = True
    if saw_empty and non_empty:
        _add_issue(
            source_issues,
            "null_shadowed_field",
            f"XML field '{field_name}' had an empty tag alongside a populated value.",
            level="review",
        )
    if not non_empty:
        return None
    comparable = [normalizer(v) for v in non_empty] if normalizer else non_empty
    if len(set(comparable)) > 1:
        _add_issue(
            source_issues,
            f"conflicting_{field_name}",
            f"Conflicting XML values for '{field_name}': {non_empty!r}.",
            level="block",
        )
    return non_empty[0]


def _parse_xml_item(
    elem: ET.Element,
    idx: int,
    amounts: _Amounts,
    corrections: list[str],
    source_issues: list[dict[str, str]],
) -> dict[str, Any]:
    sku_raw = _xml_collect_field([elem], _ITEM_SKU_ALIASES, f"line_{idx}_item", source_issues) or ""
    note_raw = _xml_collect_field([elem], _ITEM_NOTE_ALIASES, f"line_{idx}_note", source_issues)
    qty_raw = _xml_collect_field([elem], _ITEM_QTY_ALIASES, f"line_{idx}_qty", source_issues)
    unit_raw = _xml_collect_field([elem], _ITEM_UNIT_ALIASES, f"line_{idx}_unit", source_issues)
    amt_raw = _xml_collect_field([elem], _ITEM_AMOUNT_ALIASES, f"line_{idx}_amount", source_issues)
    sku, note = _normalize_sku_and_note(sku_raw, note_raw, corrections)
    qty = _to_int_qty(qty_raw, f"line {idx} qty", corrections)
    unit = amounts.cents(unit_raw, f"line {idx} unit")
    return _line(sku, qty, unit, note, amt_raw, idx, amounts)


def _parse_xml(raw: str, filename: str) -> dict[str, Any]:
    if _HTML_DOC_RE.match(raw.lstrip()):
        raise ValueError(f"Unsupported HTML document '{filename}'")
    if _DTD_OR_ENTITY_RE.search(raw):
        raise ValueError(f"XML DTD/entity declarations are forbidden in '{filename}'")

    corrections: list[str] = []
    source_issues: list[dict[str, str]] = []
    amounts = _Amounts(corrections, source_issues)
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, RecursionError) as exc:
        raise ValueError(f"Malformed XML in '{filename}': {exc}") from exc

    # Bound XML nesting depth and total element count iteratively.
    xml_stack: list[tuple[ET.Element, int]] = [(root, 1)]
    elem_count = 0
    while xml_stack:
        cur_el, depth = xml_stack.pop()
        elem_count += 1
        if depth > _MAX_NESTING_DEPTH:
            raise ValueError(
                f"XML nesting depth exceeds maximum supported limit ({_MAX_NESTING_DEPTH}) in '{filename}'"
            )
        if elem_count > _MAX_XML_ELEMENTS:
            raise ValueError(
                f"XML element count exceeds maximum supported limit ({_MAX_XML_ELEMENTS}) in '{filename}'"
            )
        for child in cur_el:
            xml_stack.append((child, depth + 1))

    if _local_tag(root.tag) == "html":
        raise ValueError(f"Unsupported HTML document '{filename}'")

    # Scan the ENTIRE XML tree (tags AND attributes) for currency declarations
    currency_empty = False
    currency_found: list[str] = []
    currency_alias_set = set(_CURRENCY_FIELD_ALIASES)
    for elem in root.iter():
        if _local_tag(elem.tag) in currency_alias_set:
            txt = (elem.text or "").strip()
            if txt:
                currency_found.append(txt)
                amounts.add_declared(txt)
            else:
                currency_empty = True
        for attr_k, attr_v in elem.attrib.items():
            if _local_tag(attr_k) in currency_alias_set:
                txt = (attr_v or "").strip()
                if txt:
                    currency_found.append(txt)
                    amounts.add_declared(txt)
                else:
                    currency_empty = True
    if currency_empty and currency_found:
        _add_issue(
            source_issues,
            "null_shadowed_field",
            "XML currency element/attribute had an empty declaration alongside a populated currency.",
            level="review",
        )

    # Group ALL top-level sections without overwriting repeated tags
    sections: dict[str, list[ET.Element]] = {}
    for child in root:
        sections.setdefault(_local_tag(child.tag), []).append(child)

    for sec_name in ("header", "totals", "summary"):
        if len(sections.get(sec_name, [])) > 1:
            _add_issue(
                source_issues,
                "duplicate_xml_section",
                f"XML contains {len(sections[sec_name])} <{sec_name}> sections; verify values.",
                level="review",
            )

    header_parents = (
        sections.get("header", [])
        + sections.get("metadata", [])
        + sections.get("info", [])
        + sections.get("details", [])
        + sections.get("billing", [])
        + [root]
    )
    totals_parents = (
        sections.get("totals", [])
        + sections.get("summary", [])
        + sections.get("amounts", [])
        + sections.get("charges", [])
        + sections.get("footer", [])
        + [root]
    )

    item_containers: list[ET.Element] = []
    for tag in _ITEMS_CONTAINER_ALIASES:
        item_containers.extend(sections.get(tag, []))
    # Also detect unfamiliar top-level containers whose children have item-like sub-elements
    known_non_item_sections = {
        "header", "metadata", "info", "details", "billing",
        "totals", "summary", "amounts", "charges", "footer",
        "payment_terms", "notes", "comments", "vendor",
    } | set(_ITEMS_CONTAINER_ALIASES) | set(_ID_FIELD_ALIASES) | set(_CURRENCY_FIELD_ALIASES)
    item_child_hints = set(_ITEM_QTY_ALIASES) | set(_ITEM_UNIT_ALIASES)
    for sec_tag, elems in sections.items():
        if sec_tag in known_non_item_sections:
            continue
        for sec_el in elems:
            if len(sec_el) and any(
                any(_local_tag(gc.tag) in item_child_hints for gc in ch)
                for ch in sec_el
            ):
                item_containers.append(sec_el)
                _add_issue(
                    source_issues,
                    "unfamiliar_xml_item_tag",
                    f"Extracted line items from non-standard XML container <{sec_tag}>; verify items.",
                    level="review",
                )
    if len(item_containers) > 1:
        _add_issue(
            source_issues,
            "duplicate_xml_section",
            f"XML contains {len(item_containers)} line-item sections; all items were merged for review.",
            level="review",
        )

    standard_item_tags = {"item", "line", "line_item"}
    lines: list[dict[str, Any]] = []

    if item_containers:
        for container in item_containers:
            for elem in container:
                tag = _local_tag(elem.tag)
                idx = len(lines) + 1
                if tag in standard_item_tags:
                    lines.append(_parse_xml_item(elem, idx, amounts, corrections, source_issues))
                else:
                    try:
                        parsed = _parse_xml_item(elem, idx, amounts, corrections, source_issues)
                    except ValueError:
                        _add_issue(
                            source_issues,
                            "unparsed_xml_item",
                            f"Unparsed element <{tag}> inside line-items container could not be safely extracted.",
                            level="block",
                        )
                    else:
                        lines.append(parsed)
                        _add_issue(
                            source_issues,
                            "unfamiliar_xml_item_tag",
                            f"Extracted line item from non-standard XML tag <{tag}>; verify item.",
                            level="review",
                        )

    # Also capture any direct item elements placed immediately under <invoice>
    for elem in root:
        tag = _local_tag(elem.tag)
        if tag in standard_item_tags or tag == "product":
            idx = len(lines) + 1
            if tag in standard_item_tags:
                lines.append(_parse_xml_item(elem, idx, amounts, corrections, source_issues))
            else:
                try:
                    parsed = _parse_xml_item(elem, idx, amounts, corrections, source_issues)
                except ValueError:
                    _add_issue(
                        source_issues,
                        "unparsed_xml_item",
                        f"Unparsed top-level element <{tag}> could not be safely extracted.",
                        level="block",
                    )
                else:
                    lines.append(parsed)
                    _add_issue(
                        source_issues,
                        "unfamiliar_xml_item_tag",
                        f"Extracted line item from non-standard XML tag <{tag}>; verify item.",
                        level="review",
                    )

    sub_raw = _xml_collect_field(totals_parents, _SUBTOTAL_FIELD_ALIASES, "subtotal", source_issues)
    tax_raw = _xml_collect_field(totals_parents, _TAX_FIELD_ALIASES, "tax", source_issues)
    tax_rate_raw = _xml_collect_field(
        totals_parents + header_parents, _TAX_RATE_FIELD_ALIASES, "tax_rate", source_issues
    )
    if tax_rate_raw is None:
        # Also inspect rate attributes on <tax> / <tax_amount> elements
        for parent in totals_parents:
            for child in parent:
                if _local_tag(child.tag) in _TAX_FIELD_ALIASES:
                    for ak, av in child.attrib.items():
                        if _local_tag(ak) in {"rate", "tax_rate", "percent", "pct"} and av.strip():
                            tax_rate_raw = av.strip()
                            break
    ship_raw = _xml_collect_field(totals_parents, _SHIPPING_FIELD_ALIASES, "shipping", source_issues)
    tot_raw = _xml_collect_field(totals_parents, _TOTAL_FIELD_ALIASES, "total", source_issues)

    raw_id = _xml_collect_field(
        header_parents, _ID_FIELD_ALIASES, "invoice_number", source_issues,
        normalizer=lambda v: base_invoice_id(v),
    )
    raw_rev = _xml_collect_field(header_parents, _REV_FIELD_ALIASES, "revision", source_issues)
    vendor = _xml_collect_field(
        header_parents, _VENDOR_FIELD_ALIASES, "vendor", source_issues,
        normalizer=lambda v: v.casefold(),
    ) or ""
    date_val = _xml_collect_field(header_parents, _DATE_FIELD_ALIASES, "date", source_issues)
    due_val = _xml_collect_field(header_parents, _DUE_FIELD_ALIASES, "due_date", source_issues)

    xml_texts: list[str] = []
    for elem in root.iter():
        if elem.text and elem.text.strip():
            xml_texts.append(elem.text.strip())
        if elem.tail and elem.tail.strip():
            xml_texts.append(elem.tail.strip())
        for ak, av in elem.attrib.items():
            if av and av.strip():
                xml_texts.append(f"{ak}: {av.strip()}")
        if len(elem):
            child_pairs = [
                f"{_local_tag(ch.tag)}: {ch.text.strip()}"
                for ch in elem
                if ch.text and ch.text.strip()
            ]
            if child_pairs:
                xml_texts.append("; ".join(child_pairs))

    return _build_record(
        filename=filename,
        raw_id=raw_id or "",
        raw_rev=raw_rev or "",
        vendor=vendor,
        date_val=date_val,
        due_val=due_val,
        lines=lines,
        subtotal=amounts.cents(sub_raw, "subtotal") if sub_raw else None,
        tax=amounts.cents(tax_raw, "tax") if tax_raw else 0,
        shipping=amounts.cents(ship_raw, "shipping") if ship_raw else 0,
        total=amounts.cents(tot_raw, "total") if tot_raw else None,
        currency=amounts.currency(),
        corrections=corrections,
        source_issues=source_issues,
        raw=raw,
        tax_rate=tax_rate_raw,
        extra_texts=xml_texts,
    )


# ---------------------------------------------------------------------------
# CSV parser (KV & tabular with alias normalization, tax rate & conflict checks)
# ---------------------------------------------------------------------------


def _parse_csv(raw: str, filename: str) -> dict[str, Any]:
    rows: list[list[str]] = []
    try:
        for row in csv.reader(io.StringIO(raw)):
            if not any(c.strip() for c in row):
                continue
            if len(rows) >= _MAX_CSV_ROWS:
                raise ValueError(
                    f"CSV row count exceeds maximum supported limit ({_MAX_CSV_ROWS}) in '{filename}'"
                )
            for cell in row:
                if len(cell) > _MAX_CSV_FIELD_CHARS:
                    raise ValueError(
                        f"CSV field exceeds maximum supported length ({_MAX_CSV_FIELD_CHARS} chars) in '{filename}'"
                    )
            rows.append(row)
    except csv.Error as exc:
        raise ValueError(
            f"Malformed or oversized CSV field in '{filename}': {exc}"
        ) from exc
    if not rows:
        raise ValueError(f"Empty CSV invoice '{filename}'")

    header = [_norm_col(c) for c in rows[0]]
    if len(header) >= 2 and header[0] in {"field", "key", "attribute"} and header[1] == "value":
        return _parse_csv_kv(rows[1:], raw, filename)
    return _parse_csv_tabular(header, rows[1:], raw, filename)


def _csv_kv_resolve(
    meta_entries: list[tuple[str, str]],
    aliases: tuple[str, ...],
    field_name: str,
    source_issues: list[dict[str, str]],
    *,
    normalizer=None,
) -> str | None:
    wanted = set(aliases)
    non_empty: list[str] = []
    saw_empty = False
    for k, v in meta_entries:
        if k in wanted:
            if v:
                non_empty.append(v)
            else:
                saw_empty = True
    if saw_empty and non_empty:
        _add_issue(
            source_issues,
            "null_shadowed_field",
            f"CSV field '{field_name}' had an empty entry alongside a populated alias.",
            level="review",
        )
    if not non_empty:
        return None
    comparable = [normalizer(v) for v in non_empty] if normalizer else non_empty
    if len(set(comparable)) > 1:
        _add_issue(
            source_issues,
            f"conflicting_{field_name}",
            f"Conflicting CSV values for '{field_name}': {non_empty!r}.",
            level="block",
        )
    return non_empty[0]


def _parse_csv_kv(rows: list[list[str]], raw: str, filename: str) -> dict[str, Any]:
    corrections: list[str] = []
    source_issues: list[dict[str, str]] = []
    amounts = _Amounts(corrections, source_issues)
    meta_entries: list[tuple[str, str]] = []
    meta_exact: dict[str, str] = {}
    raw_items: list[dict[str, str]] = []
    current: dict[str, str] | None = None

    item_start = set(_ITEM_SKU_ALIASES)
    item_note_keys = set(_ITEM_NOTE_ALIASES)
    item_keys = (
        item_start
        | set(_ITEM_QTY_ALIASES)
        | set(_ITEM_UNIT_ALIASES)
        | set(_ITEM_AMOUNT_ALIASES)
    )

    csv_texts: list[str] = []
    for row in rows:
        if len(row) != 2:
            raise ValueError("Expected one field and value per CSV row")
        key = _norm_col(row[0])
        val = row[1].strip()
        if val:
            csv_texts.append(val)
            csv_texts.append(f"{row[0].strip()}: {val}")
        if key in item_keys or (key in item_note_keys and current is not None):
            if current is None or key in item_start or key in current:
                if current:
                    raw_items.append(current)
                current = {}
            current[key] = val
        else:
            if current:
                raw_items.append(current)
                current = None
            if key in meta_exact and meta_exact[key] != val:
                if not meta_exact[key] or not val:
                    _add_issue(
                        source_issues,
                        "null_shadowed_field",
                        f"CSV field '{key}' had both empty and populated rows.",
                        level="review",
                    )
                else:
                    raise ValueError(f"Conflicting CSV field {key}")
            meta_exact[key] = val
            meta_entries.append((key, val))
    if current:
        raw_items.append(current)

    # Feed all currency declarations into _Amounts
    cur_empty = False
    cur_vals: list[str] = []
    for k, v in meta_entries:
        if k in _CURRENCY_FIELD_ALIASES:
            if v:
                cur_vals.append(v)
                amounts.add_declared(v)
            else:
                cur_empty = True
    if cur_empty and cur_vals:
        _add_issue(
            source_issues,
            "null_shadowed_field",
            "CSV currency field had an empty row alongside a populated currency.",
            level="review",
        )

    lines: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_items, start=1):
        sku, note = _normalize_sku_and_note(
            str(_first_key(entry, *_ITEM_SKU_ALIASES) or ""),
            _first_key(entry, *_ITEM_NOTE_ALIASES),
            corrections,
        )
        qty = _to_int_qty(
            _first_key(entry, *_ITEM_QTY_ALIASES), f"line {idx} qty", corrections
        )
        unit = amounts.cents(
            _first_key(entry, *_ITEM_UNIT_ALIASES), f"line {idx} unit"
        )
        lines.append(
            _line(sku, qty, unit, note, _first_key(entry, *_ITEM_AMOUNT_ALIASES), idx, amounts)
        )

    sub_raw = _csv_kv_resolve(meta_entries, _SUBTOTAL_FIELD_ALIASES, "subtotal", source_issues)
    tax_raw = _csv_kv_resolve(meta_entries, _TAX_FIELD_ALIASES, "tax", source_issues)
    tax_rate_raw = _csv_kv_resolve(meta_entries, _TAX_RATE_FIELD_ALIASES, "tax_rate", source_issues)
    ship_raw = _csv_kv_resolve(meta_entries, _SHIPPING_FIELD_ALIASES, "shipping", source_issues)
    tot_raw = _csv_kv_resolve(meta_entries, _TOTAL_FIELD_ALIASES, "total", source_issues)

    return _build_record(
        filename=filename,
        raw_id=_csv_kv_resolve(
            meta_entries, _ID_FIELD_ALIASES, "invoice_number", source_issues,
            normalizer=lambda v: base_invoice_id(v),
        ) or "",
        raw_rev=_csv_kv_resolve(meta_entries, _REV_FIELD_ALIASES, "revision", source_issues) or "",
        vendor=_csv_kv_resolve(
            meta_entries, _VENDOR_FIELD_ALIASES, "vendor", source_issues,
            normalizer=lambda v: v.casefold(),
        ) or "",
        date_val=_csv_kv_resolve(meta_entries, _DATE_FIELD_ALIASES, "date", source_issues),
        due_val=_csv_kv_resolve(meta_entries, _DUE_FIELD_ALIASES, "due_date", source_issues),
        lines=lines,
        subtotal=amounts.cents(sub_raw, "subtotal") if sub_raw else None,
        tax=amounts.cents(tax_raw, "tax") if tax_raw else 0,
        shipping=amounts.cents(ship_raw, "shipping") if ship_raw else 0,
        total=amounts.cents(tot_raw, "total") if tot_raw else None,
        currency=amounts.currency(),
        corrections=corrections,
        source_issues=source_issues,
        raw=raw,
        tax_rate=tax_rate_raw,
        extra_texts=csv_texts,
    )


def _parse_csv_tabular(
    header: list[str], rows: list[list[str]], raw: str, filename: str
) -> dict[str, Any]:
    corrections: list[str] = []
    source_issues: list[dict[str, str]] = []
    amounts = _Amounts(corrections, source_issues)
    aliases = {
        "id": _ID_FIELD_ALIASES,
        "revision": _REV_FIELD_ALIASES,
        "vendor": _VENDOR_FIELD_ALIASES,
        "date": _DATE_FIELD_ALIASES,
        "due": _DUE_FIELD_ALIASES,
        "currency": _CURRENCY_FIELD_ALIASES,
        "item": _ITEM_SKU_ALIASES,
        "qty": _ITEM_QTY_ALIASES,
        "unit": _ITEM_UNIT_ALIASES,
        "amount": _ITEM_AMOUNT_ALIASES,
        "note": _ITEM_NOTE_ALIASES,
        "tax_rate": _TAX_RATE_FIELD_ALIASES,
        "subtotal": _SUBTOTAL_FIELD_ALIASES,
        "tax": _TAX_FIELD_ALIASES,
        "shipping": _SHIPPING_FIELD_ALIASES,
        "total": _TOTAL_FIELD_ALIASES,
    }
    benign_extra_cols = {"payment_terms", "terms", "address", "po_number", "po", "reference", "ref"}
    names = {alias: field for field, options in aliases.items() for alias in options}
    columns = [names.get(label, label) for label in header]
    if len(set(columns)) != len(columns):
        raise ValueError("Duplicate CSV column")
    known_cols = set(aliases) | benign_extra_cols

    summaries = {
        "subtotal": r"sub\s*-?\s*total",
        "tax": _TAX_LABEL_CORE,
        "shipping": r"shipping(?:\s*&\s*handling)?|freight",
        "total": r"(?:grand\s+)?total(?:\s+amount)?|amount\s+due",
    }
    meta: dict[str, str] = {}
    totals: dict[str, int] = {}
    tax_rates: list[str] = []
    lines: list[dict[str, Any]] = []
    unrecognized_flagged: set[str] = set()
    csv_texts: list[str] = []

    for number, row in enumerate(rows, 2):
        if len(row) > len(columns):
            raise ValueError(f"Extra columns on CSV row {number}")
        cells = {k: v.strip() for k, v in zip(columns, row) if v.strip()}
        if cells:
            for col_k, col_v in cells.items():
                csv_texts.append(col_v)
                csv_texts.append(f"{col_k}: {col_v}")
            csv_texts.append(" ".join(cells.values()))
        if {"item", "qty", "unit"} <= cells.keys():
            for field in ("id", "revision", "vendor", "date", "due", "currency", "tax_rate"):
                if field in cells:
                    if field == "currency":
                        amounts.add_declared(cells[field])
                    if field == "tax_rate":
                        if cells[field] not in tax_rates:
                            tax_rates.append(cells[field])
                    elif meta.setdefault(field, cells[field]) != cells[field]:
                        raise ValueError(f"Conflicting {field} on CSV row {number}")
            for col_total in ("subtotal", "tax", "shipping", "total"):
                if col_total in cells:
                    val = amounts.cents(cells[col_total], col_total)
                    if col_total in totals and totals[col_total] != val:
                        _add_issue(
                            source_issues,
                            f"conflicting_{col_total}",
                            f"Conflicting CSV column '{col_total}' on row {number}.",
                            level="block",
                        )
                    totals.setdefault(col_total, val)
            for col_name, col_val in cells.items():
                if col_name not in known_cols and col_name not in unrecognized_flagged:
                    if _CURRENCY_RE.search(col_val) or re.fullmatch(r"[A-Za-z]{3}", col_val):
                        unrecognized_flagged.add(col_name)
                        _add_issue(
                            source_issues,
                            "unrecognized_csv_column",
                            f"Unrecognized CSV column '{col_name}' carries value '{col_val}'; verify it does not alter currency or totals.",
                            level="review",
                        )
            sku, note = _normalize_sku_and_note(cells["item"], cells.get("note"), corrections)
            idx = len(lines) + 1
            qty = _to_int_qty(cells["qty"], f"line {idx} qty", corrections)
            unit = amounts.cents(cells["unit"], f"line {idx} unit")
            lines.append(_line(sku, qty, unit, note, cells.get("amount"), idx, amounts))
            continue

        # Summary rows may optionally carry the currency column in addition to label + value
        summary_cells = dict(cells)
        if "currency" in summary_cells and len(summary_cells) == 3:
            amounts.add_declared(summary_cells.pop("currency"))
        if len(summary_cells) != 2:
            raise ValueError(f"Incomplete item on CSV row {number}")
        label_raw, value = summary_cells.values()
        label = label_raw.rstrip(":").strip()
        if re.fullmatch(r"currency(?:\s+code)?|curr|ccy", label, re.IGNORECASE):
            amounts.add_declared(value)
            if meta.setdefault("currency", value) != value:
                raise ValueError(f"Conflicting currencies on CSV row {number}")
            continue
        if re.fullmatch(
            r"(?:(?:sales\s+)?tax|vat|value\s+added\s+tax|gst(?:\s*/\s*hst)?|hst|pst|qst|iva|tva|mwst\.?)\s+rate",
            label,
            re.IGNORECASE,
        ):
            tax_rates.append(value)
            continue
        kind = None
        tax_pct: str | None = None
        for k, pattern in summaries.items():
            m = re.fullmatch(pattern, label, re.IGNORECASE)
            if m:
                kind = k
                if k == "tax" and m.lastindex:
                    pct_match = (m.group(1) or (m.group(2) if m.lastindex >= 2 else None) or "").strip()
                    if pct_match:
                        tax_pct = pct_match
                break
        if not kind or kind in totals:
            raise ValueError(f"Incomplete item or invalid summary on CSV row {number}")
        totals[kind] = amounts.cents(value, kind)
        if tax_pct:
            tax_rates.append(tax_pct)

    if len({r.strip() for r in tax_rates}) > 1:
        _add_issue(
            source_issues,
            "conflicting_tax_rate",
            f"Conflicting tax rates in CSV: {tax_rates!r}.",
            level="block",
        )

    return _build_record(
        filename=filename,
        raw_id=meta.get("id", ""),
        raw_rev=meta.get("revision", ""),
        vendor=meta.get("vendor", ""),
        date_val=meta.get("date"),
        due_val=meta.get("due"),
        lines=lines,
        subtotal=totals.get("subtotal"),
        tax=totals.get("tax", 0),
        shipping=totals.get("shipping", 0),
        total=totals.get("total"),
        currency=amounts.currency(meta.get("currency")),
        corrections=corrections,
        source_issues=source_issues,
        raw=raw,
        tax_rate=tax_rates[0] if tax_rates else None,
        extra_texts=csv_texts,
    )


# ---------------------------------------------------------------------------
# Text / PDF parser (conflict detection, unparsed item detection, note safety)
# ---------------------------------------------------------------------------


def _record_text_conflict(
    bucket: list[Any],
    value: Any,
    code: str,
    label: str,
    source_issues: list[dict[str, str]],
    *,
    key_fn=None,
) -> None:
    if not bucket:
        bucket.append(value)
        return
    k_new = key_fn(value) if key_fn else value
    k_existing = [key_fn(v) if key_fn else v for v in bucket]
    if k_new not in k_existing:
        bucket.append(value)
        _add_issue(
            source_issues,
            code,
            f"Conflicting {label} values found in document: {bucket[0]!r} vs {value!r}.",
            level="block",
        )


# A single unstructured sentence can be proposed for review, never auto-paid.
_PROSE = re.compile(
    rf"(?:please find\s+)?invoice\s+#?([\w-]+)\s+from\s+(.+?)\s+dated\s+"
    rf"(.+?),\s*due\s+(.+?)\.\s+(\w+)\s+([\w-]+)\s+units?\s+at\s+"
    rf"({_MONEY_REQ_TOK})\s+each,?\s+total\s+({_MONEY_REQ_TOK})\.?",
    re.I,
)
_NUMBER_WORDS = dict(zip("one two three four five six seven eight nine ten".split(), range(1, 11)))


def _parse_text(raw: str, filename: str) -> dict[str, Any]:
    sentence = _PROSE.fullmatch(raw.strip()) if len(raw) < 1024 else None
    if sentence:
        number, supplier, issued, due, count, sku, price, total = sentence.groups()
        qty = _NUMBER_WORDS.get(count.casefold(), count)
        proposal = (f"Invoice Number: {number}\nVendor: {supplier}\nDate: {issued}\nDue Date: {due}\n"
                    f"Items:\n{sku} qty: {qty} unit price: {price}\nTotal Amount: {total}")
        record = _parse_text(proposal, filename)
        record["raw"] = raw
        _scan_suspicious_instructions([raw], record["source_issues"])
        record["source_issues"].append({"level":"review", "code":"narrative_invoice",
            "message":"Confirm the invoice details extracted from narrative text."})
        record["source_issues"] = _finalize_issues(record["source_issues"])
        return record
    corrections: list[str] = []
    source_issues: list[dict[str, str]] = []
    amounts = _Amounts(corrections, source_issues)

    ids: list[str] = []
    revs: list[str] = []
    vendors_primary: list[str] = []
    vendors_fallback: list[str] = []
    dates: list[str] = []
    dues: list[str] = []
    subtotals: list[int] = []
    taxes: list[int] = []
    tax_rates: list[str] = []
    shippings: list[int] = []
    totals: list[int] = []
    note_totals: list[int] = []
    lines: list[dict[str, Any]] = []

    in_items_section = False
    seen_item_in_section = False
    in_notes_block = False

    for orig_line in raw.splitlines():
        stripped = orig_line.strip()
        if not stripped:
            if in_items_section and seen_item_in_section:
                in_items_section = False
                seen_item_in_section = False
            in_notes_block = False
            continue
        if re.fullmatch(r"[-=_*]{3,}", stripped):
            if in_items_section and seen_item_in_section:
                in_items_section = False
                seen_item_in_section = False
            continue

        # Notes / Comments lines: never allow footer chatter to overwrite real totals,
        # but check for conflicting embedded totals!
        m_notes = _NOTES_LABEL_RE.match(stripped)
        if m_notes:
            in_items_section = False
            in_notes_block = True
            body = m_notes.group(1)
            for m_tot in _NOTES_EMBEDDED_TOTAL_RE.finditer(body):
                try:
                    note_totals.append(_to_cents(m_tot.group("amt"), "notes total", []))
                except ValueError:
                    pass
            continue

        if in_notes_block and not _TERMS_OR_META_RE.match(stripped):
            for m_tot in _NOTES_EMBEDDED_TOTAL_RE.finditer(stripped):
                try:
                    note_totals.append(_to_cents(m_tot.group("amt"), "notes total", []))
                except ValueError:
                    pass

        if _ITEMS_HEADER_RE.match(stripped) or _ITEMS_TABLE_HEADER_RE.search(stripped):
            in_items_section = True
            seen_item_in_section = False
            in_notes_block = False
            continue

        # Try line-item extraction on the unsplit line first
        matched_item = False
        for pattern in _LINE_PATTERNS:
            m = pattern.match(stripped)
            if not m:
                continue
            sku_candidate = m.group("sku").strip()
            if (
                sku_candidate.endswith(":")
                or sku_candidate.lower() in _SUMMARY_SKU_BLOCKLIST
            ):
                continue
            idx = len(lines) + 1
            note_text = (m.groupdict().get("note") or "").strip()
            amount_tok = m.groupdict().get("amount")

            # Check if trailing text on a 2-field line item carries a stated amount
            if amount_tok is None and note_text:
                m_trail = _TRAILING_AMOUNT_RE.match(note_text)
                if m_trail:
                    amount_tok = m_trail.group("amt_labeled") or m_trail.group("amt")
                    note_text = (m_trail.group("rest") or "").strip()

            # Any remaining monetary figure in trailing note text is unreconciled
            if note_text and _MONEY_REQ_RE.search(note_text):
                _add_issue(
                    source_issues,
                    "unreconciled_line_amount",
                    f"Line {idx} contains an unreconciled monetary figure in trailing text: '{note_text}'.",
                    level="block",
                )

            sku, note = _normalize_sku_and_note(sku_candidate, note_text, corrections)
            qty = _to_int_qty(m.group("qty"), f"line {idx} qty", corrections)
            unit = amounts.cents(m.group("unit"), f"line {idx} unit")
            lines.append(_line(sku, qty, unit, note, amount_tok, idx, amounts))
            matched_item = True
            seen_item_in_section = True
            in_notes_block = False
            break

        if matched_item:
            continue

        # Split multi-column key/value lines (e.g. "Invoice: X   Date: Y")
        matched_any_field = False
        for seg in _MULTI_FIELD_SPLIT_RE.split(stripped):
            seg = seg.strip()
            if not seg:
                continue
            if re.match(r"(?i)^(?:invoce|invoice|invoic)\s+(?:numb[e]?r|no)\s*:", seg) and not _ID_LABEL_RE.match(seg):
                corrections.append("Recovered a misspelled invoice number label. Verify the number.")
                seg = "Invoice Number:" + seg.split(":", 1)[1]
            m = _ID_LABEL_RE.match(seg) or _ID_BANNER_RE.match(seg)
            if m:
                val = m.group(1).strip()
                _record_text_conflict(
                    ids, val, "conflicting_invoice_number", "invoice number",
                    source_issues, key_fn=base_invoice_id,
                )
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _REV_LABEL_RE.match(seg)
            if m:
                val = m.group(1).strip()
                _record_text_conflict(
                    revs, val, "conflicting_revision", "revision",
                    source_issues, key_fn=lambda v: v.upper(),
                )
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _VENDOR_PRIMARY_RE.match(seg)
            if m:
                val = m.group(1).strip()
                _record_text_conflict(
                    vendors_primary, val, "conflicting_vendor", "vendor",
                    source_issues, key_fn=lambda v: " ".join(v.split()).casefold(),
                )
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _VENDOR_FALLBACK_RE.match(seg)
            if m:
                cand = m.group(1).strip()
                if "@" not in cand:
                    _record_text_conflict(
                        vendors_fallback, cand, "conflicting_vendor", "vendor",
                        source_issues, key_fn=lambda v: " ".join(v.split()).casefold(),
                    )
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _DATE_LABEL_RE.match(seg)
            if m:
                val = m.group(1).strip()
                _record_text_conflict(
                    dates, val, "conflicting_date", "invoice date",
                    source_issues, key_fn=lambda v: _date_conflict_key(v, "invoice"),
                )
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _DUE_LABEL_RE.match(seg)
            if m:
                val = m.group(1).strip()
                _record_text_conflict(
                    dues, val, "conflicting_due_date", "due date",
                    source_issues, key_fn=lambda v: _date_conflict_key(v, "due"),
                )
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _CURRENCY_LABEL_RE.match(seg)
            if m:
                val = m.group(1).strip()
                amounts.add_declared(val)
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _SUBTOTAL_LABEL_RE.match(seg)
            if m:
                val = amounts.cents(m.group(1), "subtotal")
                _record_text_conflict(
                    subtotals, val, "conflicting_subtotal", "subtotal", source_issues
                )
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _TAX_RATE_LABEL_RE.match(seg)
            if m:
                val = m.group(1).strip()
                _record_text_conflict(
                    tax_rates, val, "conflicting_tax_rate", "tax rate", source_issues
                )
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _TAX_LABEL_RE.match(seg)
            if m:
                pct_group = (m.group(1) or m.group(2) or "").strip()
                if pct_group:
                    _record_text_conflict(
                        tax_rates, pct_group, "conflicting_tax_rate", "tax rate", source_issues
                    )
                val = amounts.cents(m.group(3), "tax")
                _record_text_conflict(taxes, val, "conflicting_tax", "tax", source_issues)
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _SHIPPING_LABEL_RE.match(seg)
            if m:
                val = amounts.cents(m.group(1), "shipping")
                _record_text_conflict(
                    shippings, val, "conflicting_shipping", "shipping", source_issues
                )
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            m = _TOTAL_LABEL_RE.match(seg)
            if m:
                val = amounts.cents(m.group(1), "total")
                _record_text_conflict(totals, val, "conflicting_total", "total", source_issues)
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue
            if _TERMS_OR_META_RE.match(seg):
                matched_any_field = True
                in_items_section = False
                in_notes_block = False
                continue

        if matched_any_field:
            continue

        # Flag unparsed lines inside an explicit items section or item-like lines elsewhere
        if in_items_section:
            _add_issue(
                source_issues,
                "unparsed_item_line",
                f"Unparsed line inside items section could not be safely extracted: '{stripped}'.",
                level="block",
            )
        elif not in_notes_block and _ITEM_LIKE_HINT_RE.search(stripped):
            _add_issue(
                source_issues,
                "unparsed_item_line",
                f"Unparsed item-like line could not be safely extracted: '{stripped}'.",
                level="block",
            )

    # Check if primary Vendor and non-email From disagree
    if vendors_primary and vendors_fallback:
        p_key = " ".join(vendors_primary[0].split()).casefold()
        for fb in vendors_fallback:
            if " ".join(fb.split()).casefold() != p_key:
                _add_issue(
                    source_issues,
                    "conflicting_vendor",
                    f"Conflicting vendor headers: '{vendors_primary[0]}' vs '{fb}'.",
                    level="block",
                )

    # Check if notes/footer contained a total contradicting the primary total
    if totals and note_totals:
        for nt in note_totals:
            if nt != totals[0]:
                _add_issue(
                    source_issues,
                    "conflicting_total",
                    f"Notes/footer total ({nt} cents) conflicts with invoice total ({totals[0]} cents).",
                    level="block",
                )

    if not amounts.has_explicit_currency:
        _add_issue(
            source_issues,
            "unspecified_currency",
            "No currency symbol or currency header was found in text invoice; verify billed currency before payment.",
            level="review",
        )

    return _build_record(
        filename=filename,
        raw_id=ids[0] if ids else "",
        raw_rev=revs[0] if revs else "",
        vendor=(vendors_primary[0] if vendors_primary else (vendors_fallback[0] if vendors_fallback else "")),
        date_val=dates[0] if dates else None,
        due_val=dues[0] if dues else None,
        lines=lines,
        subtotal=subtotals[0] if subtotals else None,
        tax=taxes[0] if taxes else 0,
        shipping=shippings[0] if shippings else 0,
        total=totals[0] if totals else None,
        currency=amounts.currency(),
        corrections=corrections,
        source_issues=source_issues,
        raw=raw,
        tax_rate=tax_rates[0] if tax_rates else None,
    )


def _decode_text_bytes(raw_bytes: bytes, filename: str) -> str:
    """Decode UTF-8 (with optional BOM), BOM-marked UTF-16, or safe Windows-1252."""
    # Reject explicit UTF-32 BOMs before checking UTF-16 BOM prefixes.
    if raw_bytes.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        raise ValueError(f"Unsupported or binary file format for '{filename}'")

    # 1. Explicit UTF-16 LE / BE BOM
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = raw_bytes.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Unreadable UTF-16 encoding in '{filename}'") from exc
        if "\x00" in text or any(
            (ord(ch) < 32 and ch not in "\t\n\r\f\v") or (0x7F <= ord(ch) <= 0x9F)
            for ch in text
        ):
            raise ValueError(f"Unsupported or binary file format for '{filename}'")
        return text

    # Non-UTF-16 files containing NUL bytes are binary/unsupported.
    if b"\x00" in raw_bytes:
        raise ValueError(f"Unsupported or binary file format for '{filename}'")

    # 2. Primary: UTF-8 (with optional UTF-8 BOM)
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass

    # An explicit UTF-8 BOM with invalid UTF-8 payload must not fall back to CP1252.
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raise ValueError(f"Unreadable UTF-8 encoding in '{filename}'")

    # 3. Safe Windows-1252 fallback (strict decode + binary/mojibake/XML-prolog guards)
    if any(b in _DISALLOWED_CTRL_BYTES for b in raw_bytes):
        raise ValueError(f"Unsupported or binary file format for '{filename}'")

    lead_bytes = raw_bytes.lstrip()
    if lead_bytes.startswith(b"<?xml"):
        m_enc = _XML_ENCODING_RE.search(lead_bytes[:256])
        if m_enc:
            declared_enc = m_enc.group(1).decode("ascii", errors="ignore").strip().lower()
            if declared_enc not in _CP1252_COMPATIBLE_XML_ENCODINGS:
                raise ValueError(
                    f"Unreadable text encoding in '{filename}' (XML declares '{declared_enc}')"
                )

    # Guard against non-Western 8-bit encodings (e.g. CP1251, Shift-JIS, GBK) and unheadered binaries.
    max_high_run = 0
    cur_high_run = 0
    high_count = 0
    non_ws_count = 0
    for b in raw_bytes:
        if b >= 0x80:
            high_count += 1
            non_ws_count += 1
            cur_high_run += 1
            if cur_high_run > max_high_run:
                max_high_run = cur_high_run
        else:
            cur_high_run = 0
            if b not in (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20):
                non_ws_count += 1
    if max_high_run >= 6 or (non_ws_count >= 24 and high_count * 100 > non_ws_count * 35):
        raise ValueError(
            f"Unreadable text encoding in '{filename}' (not valid UTF-8 or safe Windows-1252)"
        )

    try:
        text = raw_bytes.decode("cp1252")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"Unreadable text encoding in '{filename}' (expected UTF-8, UTF-16 BOM, or Windows-1252)"
        ) from exc

    if any(unicodedata.category(ch) == "Cc" and ch not in "\t\n\r\f\v" for ch in text):
        raise ValueError(f"Unsupported or binary file format for '{filename}'")
    return text


def _extract_pdf_text(raw_bytes: bytes, filename: str) -> str:
    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as exc:
        raise ValueError(f"Unreadable or corrupt PDF '{filename}': {exc}") from exc
    if not text.strip():
        raise ValueError(
            f"PDF '{filename}' contains no extractable text layer (possibly an image-only scan)"
        )
    return text


def read_invoice(
    path: Path | str,
    *,
    raw_bytes: bytes | bytearray | memoryview | None = None,
) -> dict[str, Any]:
    """Read and normalize an invoice from TXT, JSON, PDF, CSV, or XML.

    When ``raw_bytes`` is supplied, all parsing (including ``PdfReader`` via
    ``BytesIO``) operates strictly on those exact bytes without re-reading disk.
    """
    p = Path(path)
    filename = p.name
    suffix = p.suffix.lower()

    if raw_bytes is None:
        if not p.exists() or not p.is_file():
            raise ValueError(f"Invoice path is not a readable file: '{filename}'")
        size = p.stat().st_size
        if size == 0:
            raise ValueError(f"Empty invoice file '{filename}'")
        if size > _MAX_FILE_BYTES:
            raise ValueError(f"Invoice file '{filename}' exceeds maximum supported size")
        data_bytes = p.read_bytes()
    else:
        if not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
            raise ValueError(
                f"Expected bytes-like raw_bytes for '{filename}', got {type(raw_bytes).__name__}"
            )
        data_bytes = bytes(raw_bytes)

    if len(data_bytes) == 0:
        raise ValueError(f"Empty invoice file '{filename}'")
    if len(data_bytes) > _MAX_FILE_BYTES:
        raise ValueError(f"Invoice file '{filename}' exceeds maximum supported size")

    if data_bytes.startswith(b"%PDF-"):
        return dict(_parse_text(_extract_pdf_text(data_bytes, filename), filename), format="pdf")
    if suffix == ".pdf":
        raise ValueError(f"Invalid or corrupt PDF header in '{filename}'")

    if suffix in _BINARY_SUFFIXES or any(data_bytes.startswith(sig) for sig in _BINARY_MAGIC):
        raise ValueError(f"Unsupported or binary file format for '{filename}'")

    raw = _decode_text_bytes(data_bytes, filename)

    lead = raw.lstrip()
    if not lead:
        raise ValueError(f"Empty invoice file '{filename}'")

    if lead.startswith("{") or lead.startswith("[") or suffix == ".json":
        return dict(_parse_json(raw, filename), format="json")
    if re.match(r"(?i)^<{2,}\s*invoice\s*>{2,}", lead):
        return dict(_parse_text(raw, filename), format="txt")
    if lead.startswith("<") or suffix in {".xml", ".html", ".htm"}:
        return dict(_parse_xml(raw, filename), format="xml")
    if suffix == ".csv" or re.match(
        r'(?i)"?(?:invoice[ _]?(?:number|no|id)|field|key|attribute)"?,', lead
    ):
        return dict(_parse_csv(raw, filename), format="csv")
    return dict(_parse_text(raw, filename), format="txt")

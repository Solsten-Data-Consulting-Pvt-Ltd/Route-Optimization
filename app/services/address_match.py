"""Same-place matching for consignments inside one DRS.

Used only by the DRS address memo (`app/db/drs_memo.py`). Nothing here is
sent to Places or used as the global `geocode_cache` key; it only decides
whether two consignments in the SAME DRS go to the same place, so the second
one can reuse the first one's pin instead of a fresh Places call.

Inputs come from the consignment document:

  receiver.fullAddress           raw label text (fallback only; matching is building-level)
  receiver.address               cleaned address, no unit (what we match on)
  receiver.phone                 receiver's phone - the ONLY phone source used
  receiver.addressComponent      postal_code, premise, sub_premise, locality, city

Rules, in order (see `drs_match`):

  1. Different pincode                      -> never the same place.
  2. Same receiver phone                    -> same place, unless both
                                               addresses carry door numbers
                                               and they conflict (one set
                                               being a subset of the other is
                                               not a conflict).
  3. Either address is road-level           -> no text match (e.g. OCR text
     (no door number, < 3 distinctive words)   "Kodathi Village Main Road,
                                               Kodathi Gate, Bangalore ..."
                                               is shared by the whole road).
  4. Door numbers must be identical         -> (a trailing unit letter is
     ignored: "17A" == "17"), then            exact key, or one address's
                                               words contained in the other's,
                                               or token_sort_ratio >= cutoff.
"""

from functools import lru_cache
import hashlib
import re
from typing import Iterable, Optional

from rapidfuzz import fuzz

from app.config import (
    DRS_MEMO_CONTAINMENT_RATIO,
    DRS_MEMO_FUZZY_THRESHOLD,
    DRS_MEMO_MIN_CONTAINED_TOKENS,
    DRS_MEMO_PHONE_MIN_TEXT_SIMILARITY,
)
from app.services.address import normalize_to_single_line

PINCODE_RE = re.compile(r"\b\d{6}\b")
# Indian mobile, optionally prefixed with +91 / 91. Only STRIPPED from the
# address text so it cannot affect text comparison; never used as a phone.
MOBILE_IN_TEXT_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)")
DOOR_NUMBER_RE = re.compile(r"\d+(?:/\d+)*[a-z]?")
ORDINAL_RE = re.compile(r"\d+(?:st|nd|rd|th)")

CITY_VARIANTS = {
    "bangalore": "bengaluru",
    "banglore": "bengaluru",
    "bengalore": "bengaluru",
    "bangaluru": "bengaluru",
    "benglore": "bengaluru",
    "blr": "bengaluru",
    "sarjapur": "sarjapura",
    "amblipura": "ambalipura",
    "ambaipura": "ambalipura",
    "belandur": "bellandur",
    "ilandur": "bellandur",
    "kasarjpura": "sarjapura",
}

# Spelling fixes and filler words ("" = drop the token).
WORD_VARIANTS = {
    "flore": "floor",
    "flr": "floor",
    "opp": "opposite",
    "rd": "road",
    "no": "",
    "pincode": "",
    "pin": "",
    "near": "",
    "nr": "",
}

# Company-name spelling variants ("Exports" vs "Export", "Private" vs "Pvt").
# Legal-form words ("pvt ltd") say nothing about WHICH place, so they are
# dropped from the match key; business words are reduced to one spelling.
LEGAL_WORDS = {"pvt", "ltd", "private", "limited", "llp"}
BUSINESS_WORD_VARIANTS = {
    "exports": "export", "imports": "import", "enterprises": "enterprise",
    "industries": "industry", "traders": "trader", "company": "co",
}
SLASH_SPACE_RE = re.compile(r"(?<=[0-9a-z])\s*/\s*(?=[0-9a-z])")
BRACKET_P_RE = re.compile(r"[\[(]\s*p\s*[\])]")

# Words that say nothing about WHICH building on a road.
GENERIC_WORDS = {
    "road", "main", "cross", "street", "village", "gate", "layout", "nagar",
    "stage", "phase", "sector", "block", "floor", "opposite", "behind",
    "bengaluru", "karnataka", "india", "district", "taluk", "post",
}


# Words that say what KIND of building it is, not WHICH one.
BUILDING_TYPE_WORDS = {
    "apartment", "apartments", "apt", "apts", "flat", "flats", "tower",
    "towers", "building", "bldg", "complex", "society", "wing",
}
NAME_WORD_SIMILARITY = 80


def match_key(address: str) -> str:
    """Comparison key: lowercase, no punctuation, no phone/pincode, spellings
    standardised, repeated words dropped. Keeps '140/1' intact."""
    if not address:
        return ""
    s = address.lower()
    s = MOBILE_IN_TEXT_RE.sub(" ", s)
    s = PINCODE_RE.sub(" ", s)
    s = SLASH_SPACE_RE.sub("/", s)       # "18 / 2A" == "18/2A"
    s = BRACKET_P_RE.sub(" pvt ", s)     # "Export [P] Ltd" == "Export Pvt Ltd"
    s = re.sub(r"[^a-z0-9/]+", " ", s)
    out = []
    for token in s.split():
        if token in LEGAL_WORDS:
            continue
        token = BUSINESS_WORD_VARIANTS.get(token, token)
        token = CITY_VARIANTS.get(token, token)
        token = WORD_VARIANTS.get(token, token)
        token = token.strip("/")
        if token and token not in out:
            out.append(token)
    return " ".join(out)


def door_numbers(key: str) -> set:
    """Door / plot / shop numbers in a match key: '31', '140/1', '12a'.
    Ordinals like '2nd' or '1st' (floors, stages) are ignored."""
    return {
        t for t in key.split()
        if DOOR_NUMBER_RE.fullmatch(t) and not ORDINAL_RE.fullmatch(t)
    }


def loose_key(key: str) -> str:
    """`key` with the trailing letter of door numbers dropped ('17a' -> '17',
    '18/2a' -> '18/2'). OCR/handwriting often adds or drops a unit suffix for
    the same building ("Unit 17A" vs "Unit 17"), so same-place decisions use
    this form. Ordinals ('2nd') and ordinary words are untouched."""
    out = []
    for token in key.split():
        if DOOR_NUMBER_RE.fullmatch(token) and not ORDINAL_RE.fullmatch(token):
            token = token.rstrip("abcdefghijklmnopqrstuvwxyz")
        if token and token not in out:
            out.append(token)
    return " ".join(out)


def is_precise(key: str, locality_words: Iterable[str] = ()) -> bool:
    """False for road-level addresses that many receivers could share."""
    if door_numbers(key):
        return True
    distinctive = set(key.split()) - GENERIC_WORDS - set(locality_words or ())
    return len(distinctive) >= 3


def _name_words(key: str) -> set:
    return {
        t for t in key.split()
        if t.isalpha() and len(t) >= 3
        and t not in GENERIC_WORDS and t not in BUILDING_TYPE_WORDS
    }


def _has_similar_word(word: str, words: set) -> bool:
    return any(fuzz.ratio(word, other) >= NAME_WORD_SIMILARITY for other in words)


def name_match_words(name: str) -> list:
    """Distinctive words of a building name for the cache name match: letters
    only, 3+ letters, no tower/wing/block/flat labels, road or city words.
    east/west/north/south stay (Owners Court East is not Owners Court West)."""
    return sorted(_name_words(match_key(name)))


def name_words_in_text(words, text: str) -> bool:
    """True when EVERY word appears (spelling tolerant) in `text`'s name words."""
    text_words = _name_words(match_key(text))
    return bool(words) and all(_has_similar_word(w, text_words) for w in words)


# Words naming a desk or department INSIDE one organisation ("Inward Dept",
# "Gold Loan (File)", "South Regional Office"). Two labels that differ only by
# these are the same business at the same building.
ORG_UNIT_WORDS = frozenset({
    "dept", "department", "departments", "inward", "outward", "operations",
    "operation", "ops", "accounts", "account", "admin", "administration", "hr",
    "loan", "loans", "gold", "file", "files", "vehicle", "vechile", "finance",
    "regional", "region", "office", "branch", "division", "section", "desk",
    "reception", "mailroom", "legal", "compliance", "treasury", "team", "cell",
    "head", "corporate", "zonal", "store", "stores", "dispatch", "purchase",
})


def building_name_conflict(key_a: str, key_b: str, ignore=frozenset()) -> bool:
    """True when BOTH labels carry building/area name words the other lacks.

    Two labels that share a road and city ("... Apartments, Silver County Road,
    Bengaluru") can score high on text similarity while naming different
    buildings ("RBD Still Water" vs "Purva Skydale"). A spelling variant
    ("Harlur"/"Haralur") still counts as the same word, and extra words on one
    side only (a landmark, a floor) are not a conflict.
    """
    a, b = _name_words(key_a) - set(ignore), _name_words(key_b) - set(ignore)
    only_a = [w for w in a if not _has_similar_word(w, b)]
    only_b = [w for w in b if not _has_similar_word(w, a)]
    return bool(only_a and only_b)


# Match the original label before loose_key strips suffixes. A different
# entrance, unit, block or plot must outrank phone, spelling and proximity.
NUMBER_PREFIX = r"(?=\b|\d)\s*(?:no\.?\s*)?[-:#]?\s*"
ENTRANCE = re.compile(r"\b(?:gate|entrance)" + NUMBER_PREFIX + r"(\d+[a-z]?|[a-z]\d*)\b", re.I)
UNIT_NUMBER = re.compile(r"\bunit" + NUMBER_PREFIX + r"(\d+(?:\s*-?\s*[a-z])?|[a-z]\d*)\b", re.I)
BUILDING_NUMBER = re.compile(
    r"\b(?:building|plot|block|door|site)" + NUMBER_PREFIX + r"(\d+(?:/\d+)?[a-z]?|[a-z]\d*)\b", re.I
)
ATTACHED_BUILDING_NUMBER = re.compile(r"\b([a-z]{2,})(?=\d+/\d)", re.I)
_PLOT = re.compile(r"(?<!\d)(\d+/\d+[a-z]?)\b", re.I)
_LEGAL = re.compile(r"\b(?:pvt|private|limited|ltd|llp)\b", re.I)


def units(address):
    return {re.sub(r"[-\s]", "", unit.lower()) for unit in UNIT_NUMBER.findall(address)}


@lru_cache(maxsize=8192)
def site_details(address):
    text = SLASH_SPACE_RE.sub("/", PINCODE_RE.sub(" ", (address or "").lower()))
    # "6th Block, 80 Feet Road" is not Block 80 after punctuation is stripped.
    text = re.sub(r"\b\d+(?:st|nd|rd|th)\s+block\b", " ", text)
    return (frozenset(ENTRANCE.findall(text)), frozenset(units(text)),
            frozenset(BUILDING_NUMBER.findall(text)), frozenset(_PLOT.findall(text)))


def conflicting_site(left, right):
    return any(a and b and a != b for a, b in zip(site_details(left), site_details(right)))


def business_name(address):
    """Use the company clause, skipping a recipient before a legal company name."""
    parts = BRACKET_P_RE.sub(" pvt ", (address or "").lower()).split(",")[:3]
    clause = next((part for part in parts if _LEGAL.search(part)), parts[0])
    return match_key(_LEGAL.split(clause, 1)[0].split(" - ", 1)[0])


def same_business(left, right):
    key = business_name(left)
    return (key == business_name(right) and
            len(set(key.split()) - GENERIC_WORDS - BUILDING_TYPE_WORDS) >= 2)


def clean_phone(value) -> Optional[str]:
    digits = re.sub(r"\D", "", str(value or ""))[-10:]
    return digits if len(digits) == 10 and digits[0] in "6789" else None


def extract_pincode(*texts: str) -> Optional[str]:
    for text in texts:
        m = PINCODE_RE.search(text or "")
        if m:
            return m.group(0)
    return None


def _entry_id(key: str) -> str:
    return hashlib.sha256(f"drs-v1|{key}".encode("utf-8")).hexdigest()[:32]


def consignment_match_info(receiver: dict) -> dict:
    """Everything the DRS memo needs from `consignment.receiver`."""
    receiver = receiver or {}
    # OCR writes addressComponent, while preview/save payloads have also used
    # the plural spelling. Both describe the same structured address.
    comp = receiver.get("addressComponent") or receiver.get("addressComponents") or {}

    formatted = normalize_to_single_line(str(receiver.get("address") or ""))
    raw = normalize_to_single_line(str(receiver.get("fullAddress") or ""))
    # Building-level matching: `address` (the cleaned geocoding string, unit /
    # floor stripped) is what we compare. fullAddress is only a fallback for
    # records that have no `address`.
    match_address = formatted or raw

    # Receiver's phone only (string or list) - never numbers from the text.
    phone_field = receiver.get("phone")
    if not isinstance(phone_field, (list, tuple)):
        phone_field = [phone_field]
    phones = sorted({p for p in map(clean_phone, phone_field) if p})

    postal = str(comp.get("postal_code") or "").strip()
    pincode = postal if PINCODE_RE.fullmatch(postal) else extract_pincode(raw, formatted)

    extra_numbers = str(comp.get("premise") or "")   # building no.; not the unit
    key = match_key(f"{match_address} {extra_numbers}")
    locality_words = match_key(
        f"{comp.get('locality') or ''} {comp.get('city') or ''}"
    ).split()

    return {
        "match_address": match_address,
        "match_key": key,
        "entry_id": _entry_id(key) if key else None,
        "phones": phones,
        "pincode": pincode,
        "locality_words": locality_words,
    }


def match_info_from_address(address: str) -> dict:
    """Fallback when only an address string is available (no consignment doc)."""
    key = match_key(address)
    return {
        "match_address": address or "",
        "match_key": key,
        "entry_id": _entry_id(key) if key else None,
        "phones": [],
        "pincode": extract_pincode(address),
        "locality_words": [],
    }


def _text_match(a_key: str, b_key: str) -> Optional[str]:
    if a_key == b_key:
        return "exact"
    ta, tb = set(a_key.split()), set(b_key.split())
    small = ta if len(ta) <= len(tb) else tb
    if len(small) >= DRS_MEMO_MIN_CONTAINED_TOKENS and \
            len(ta & tb) / len(small) >= DRS_MEMO_CONTAINMENT_RATIO:
        return "contained"
    if fuzz.token_sort_ratio(a_key, b_key) >= DRS_MEMO_FUZZY_THRESHOLD:
        return "fuzzy"
    return None


def drs_match(new: dict, entry: dict) -> Optional[str]:
    """Return 'phone' | 'exact' | 'contained' | 'fuzzy' if `new` and `entry`
    are the same place, else None. Both are match-info dicts."""
    a_key, b_key = new.get("match_key") or "", entry.get("match_key") or ""
    if not a_key or not b_key:
        return None

    if conflicting_site(new.get("match_address") or a_key, entry.get("match_address") or b_key):
        return None
    pa, pb = new.get("pincode"), entry.get("pincode")
    if pa and pb and pa != pb:
        return None

    # Compare door numbers and text without unit-suffix letters, so "17A" and
    # "17" (same building, differently written) are the same place. 12 vs 13
    # or 31 vs 32 still differ.
    a_key, b_key = loose_key(a_key), loose_key(b_key)
    na, nb = door_numbers(a_key), door_numbers(b_key)

    if set(new.get("phones") or ()) & set(entry.get("phones") or ()):
        # Same phone: same place, unless the door numbers conflict (shop vs
        # home). One address merely missing a number the other has ("Unit 17"
        # vs "Unit 17, 18/2A") is not a conflict - the same person at the same
        # building, written with fewer details.
        if na and nb and not (na <= nb or nb <= na):
            return None          # same person, different building (shop vs home)
        # A phone alone is not proof: the two addresses must also read alike
        # (shared road / locality / company words), so one person with two
        # unrelated addresses in the same pincode is not merged.
        if fuzz.token_set_ratio(a_key, b_key) < DRS_MEMO_PHONE_MIN_TEXT_SIMILARITY:
            return None
        return "phone"

    if not (is_precise(a_key, new.get("locality_words"))
            and is_precise(b_key, entry.get("locality_words"))):
        return None

    # Building-level: one side missing a door number the other has is fine
    # (same building written with fewer details); two DIFFERENT numbers are
    # different buildings.
    if na and nb and not (na <= nb or nb <= na):
        return None

    return _text_match(a_key, b_key)

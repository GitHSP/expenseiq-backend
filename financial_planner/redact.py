"""
Personal details out of a document before Aurora reads it. Only the PDF's
text goes to her, never the file, and the text has these blanked out:
  - the user's own name (account name, email name) and any name after labels
    like "Life Insured:", "Owner:", "Beneficiary:"
  - policy, account, certificate and other ID numbers (any run of 6+ digits,
    and anything after "Policy Number:", "Contract #" ...)
  - the user's addresses (from their Citizenship record), any street address
    line, postal codes, PIN codes
  - phone numbers, emails, dates of birth, SIN
Amounts (with commas or decimals), dates and percentages stay, since those
are what she reads.
"""
import io
import re

# Labels a person's name follows: "Life Insured: A B", "Policy Owner(s)  A B", "Designed for: A B, Male".
PERSON = r"(?:life\s*insured|insured\s*person|policy\s*owner(?:\(s\))?|owner(?:\(s\))?|policyholder|annuitant|" \
         r"beneficiar(?:y|ies)|payor|payer|on the life of|lives? of|life\s*\d|designed for|prepared for|" \
         r"applicant(?:\s*/\s*owner)?(?:\s*signature)?|owner\s*signature|insured\s*signature|signature|" \
         r"dear|attention|attn|client\s*name|insured\s*name|owner\s*name)"
# A name: 2 to 4 words in capitals or Title case.
NAME = r"[A-Z][A-Za-z'\-]+(?:[ \t]+[A-Z][A-Za-z'\-]+){1,3}"
RELATION = r"(?:brother|sister|mother|father|spouse|wife|husband|son|daughter|parent|child|sibling|partner|estate)"
NOT_NAMES = {"Male", "Female", "Standard", "Preferred", "Smoker", "Non", "Life", "Single", "Joint", "Insured", "Owner",
             "Policy", "The", "And", "Age", "Insurance", "Company", "Canada", "Coverage", "Plan", "Basic", "Total",
             "Premium", "Payment", "Date", "Signature", "Advisor", "Applicant", "Class", "Rating", "Issue", "Level"}
ID_LABELS = r"(?:policy|contract|certificate|account|plan|client|member|customer|reference|ref|sin|social insurance)" \
            r"\s*(?:no\.?|number|#|id)"
STREET = r"(?:street|st|avenue|ave|road|rd|drive|boulevard|blvd|crescent|cres|court|ct|way|lane|place|" \
         r"circle|cir|trail|trl|parkway|pkwy|terrace|terr|square|sq|highway|hwy|nagar|marg)"


def _names(user):
    """The user's own name parts, longest first."""
    parts = set()
    for v in (user.first_name, user.last_name, user.username, (user.email or "").split("@")[0]):
        for p in re.split(r"[\s._\-]+", v or ""):
            if len(p) >= 3 and not p.isdigit():
                parts.add(p)
        if v and " " in v.strip():
            parts.add(v.strip())
    return sorted(parts, key=len, reverse=True)


def _addresses(user):
    from .citizen_models import Address
    out = set()
    for a in Address.objects.filter(user=user):
        for v in (a.street, a.postal, a.city):
            if v and len(v.strip()) >= 4:
                out.add(v.strip())
    return sorted(out, key=len, reverse=True)


def redact(text, user):
    """The text with personal details blanked; returns (text, counts)."""
    counts = {}

    def sub(pattern, repl, kind, flags=re.I):
        nonlocal text
        text, n = re.subn(pattern, repl, text, flags=flags)
        if n:
            counts[kind] = counts.get(kind, 0) + n

    sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "[EMAIL]", "email")
    for a in _addresses(user):
        sub(re.escape(a), "[ADDRESS]", "address")
    # Names: the user's own, plus any the document gives after a label like
    # "Life Insured" or before a relation like "Brother", each word then
    # blanked everywhere in it.
    found = set(_names(user))

    def learn(words):
        # A word that also appears in lowercase ("surrender", "value") is an
        # ordinary word, not a name.
        found.update(w for w in words.split() if len(w) >= 3 and w.title() not in NOT_NAMES
                     and not re.search(r"\b" + re.escape(w.lower()) + r"\b", text))

    for m in re.finditer(r"(?i:\b" + PERSON + r")\s*[:/]?[ \t]+(" + NAME + r")", text):
        learn(m.group(1))
    for m in re.finditer(r"(?m)^\s*(" + NAME + r")[ \t]{2,}(?i:" + RELATION + r")\b", text):
        learn(m.group(1))
    for n in sorted(found, key=len, reverse=True):
        sub(r"\b" + re.escape(n) + r"\b", "[NAME]", "name")
    sub(r"(" + ID_LABELS + r"[ \t]*[:.]?[ \t]*)[A-Z0-9][A-Z0-9\-]*\d[A-Z0-9\-]*", r"\1[NUMBER]", "number")
    sub(r"(date of birth|birth ?date|d\.?o\.?b\.?|born)([ \t]*:?[ \t]*(?:on[ \t]+)?)"
        r"(?:[A-Za-z]{3,9}\.?[ \t]+\d{1,2},?[ \t]+\d{4}|\d{1,2}[ \t]+[A-Za-z]{3,9}\.?,?[ \t]+\d{4}|\d{1,4}[-/.]\d{1,2}[-/.]\d{2,4})",
        r"\1\2[DOB]", "date of birth")
    # "123 Main Street", "45-B Lake Rd W", "PO Box 12", "Unit 4"
    sub(r"\b\d+[A-Za-z]?(?:-\d+)?\s+(?:[A-Za-z'.]+\s+){0,4}" + STREET +
        r"\b\.?(?:\s+(?:N|S|E|W|NE|NW|SE|SW|East|West|North|South)\b)?", "[ADDRESS]", "address")
    sub(r"\b(?:p\.?\s?o\.?\s*box|unit|apt\.?|suite)\s*#?\s*\d+\b", "[ADDRESS]", "address")
    sub(r"\b[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z][ -]?\d[ABCEGHJ-NPRSTV-Z]\d\b", "[POSTCODE]", "postal code")
    sub(r"(?<![\d.,$])(?:\+\d{1,3}[-. ]?)?\(?\d{3}\)?[-. ]?\d{3}[-. ]\d{4}\b", "[PHONE]", "phone")
    sub(r"(?<![\d.,$])\+91[-. ]?\d{5}[-. ]?\d{5}\b", "[PHONE]", "phone")                      # India
    sub(r"\b\d{3}[- ]\d{3}[- ]\d{3}\b", "[NUMBER]", "number")                    # SIN-shaped
    # Any other long run of digits is an ID (amounts have commas or decimals; years are 4 digits).
    sub(r"(?<![\d.,$-])\d{6,}(?![\d.,]\d)", "[NUMBER]", "number")
    return text, counts


def pdf_text(raw, max_pages=60):
    """The PDF's text, page by page, keeping its layout; '' if it has none (a scan)."""
    import pdfplumber
    pages = []
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        for i, page in enumerate(pdf.pages[:max_pages]):
            t = page.extract_text(layout=True) or ""
            t = "\n".join(line.rstrip() for line in t.splitlines())
            t = re.sub(r"\n{3,}", "\n\n", t).strip()
            if t:
                pages.append(f"--- page {i + 1} ---\n{t}")
    return "\n\n".join(pages)

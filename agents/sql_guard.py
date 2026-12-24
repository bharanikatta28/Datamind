"""Refuses SQL and SQL injection typed into the chat.

This runs before any AI or database step, so it does not depend on the
confirm setting. It is the first layer only: parameter binding, the read-only
transaction, SQLValidationAgent and the database role are what protect data.
"""
import re
import unicodedata

BLOCKED_REPLY = (
    "I can't run SQL typed into the chat, and nothing was changed. "
    "Please ask in plain words, for example \"show total sales by city\" "
    "or \"delete the orders table\"."
)
BLOCKED_PLACEHOLDER = "[Message containing SQL was blocked]"

_NAME = r'(?:"[^"\n]+"|`[^`\n]+`|\[[^\]\n]+\]|[a-z_][\w$]*)'
_IDENT = rf"{_NAME}(?:\s*\.\s*{_NAME})*"
_IDENTS = rf"{_IDENT}(?:\s*,\s*{_IDENT})*"
_PARENS = r"\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)"
# "select data from orders" is plain English, so these words are not columns.
_ITEM = (
    r"(?!(?:all|everything|data|rows|records|details|entries)\b)"
    rf"(?:\*|'[^']*'|\d+|{_IDENT}(?:\s*{_PARENS})?)(?:\s+as\s+{_NAME})?"
)
_END = r"(?:\s+(?:please|now))?[\s.!?'\"`)]*$"

# Matched anywhere in the message.
_ANYWHERE = [
    r"\bunion\s+(?:all\s+|distinct\s+)?select\b",
    r"\bselect\s+(?:distinct\s+)?\*\s*from\b",
    # ' OR '1'='1   " or 1=1   ') or true
    r"['\"]\s*\)*\s*(?:\b(?:or|and)\b|\|\|)\s*(?:(?:'[^']*'?|\"[^\"]*\"?|\d+)\s*(?:=|<>|!=|\blike\b)|true\b)",
    r"\bor\s+(\d+)\s*=\s*\1\b",
    r"['\"]\s*\)*\s*\bor\s+([a-z_]\w*)\s*=\s*\1\b",
    r"['\"]\)*\s*--",
    r"\b(?:pg_sleep|pg_read_file|pg_ls_dir|pg_shadow|pg_authid|pg_catalog|information_schema|xp_cmdshell|load_file)\b",
    r"\b(?:sleep|benchmark)\s*\(\s*\d",
    r"\bwaitfor\s+delay\b",
    rf"\bdrop\s+(?:table|database|schema)\s+(?:if\s+exists\s+)?{_IDENTS}(?:\s+(?:cascade|restrict))?{_END}",
]

# Matched where a statement can start: a new line, or after ; : or a code fence.
_STATEMENTS = [
    rf"select\s+(?:distinct\s+)?{_ITEM}(?:\s*,\s*{_ITEM})*\s+from\s+{_IDENT}",
    rf"select\s.+?\sfrom\s+{_IDENT}(?:\s+where\s+{_IDENT}\s*[=<>!]|\s+limit\s+\d|\s+(?:inner|left|right|full|cross)\s+join\b)",
    rf"select\s+(?:\d+|@@\w+|{_IDENT}\s*{_PARENS}){_END}",
    rf"insert\s+into\s+{_IDENT}\s*(?:\(|values\s*\(|select\b|default\s+values\b)",
    rf"update\s+(?:only\s+)?{_IDENT}(?:\s+as\s+{_NAME})?\s+set\s+{_IDENT}\s*=",
    rf"delete\s+from\s+(?:only\s+)?{_IDENT}(?:{_END}|\s+using\b|\s+where\s+{_IDENT}"
    r"(?:\s*(?:=|<>|!=|<|>)|\s+like\s|\s+in\s*\(|\s+is\s+(?:not\s+)?null\b|\s+between\s))",
    rf"drop\s+(?:table|database|schema|view|materialized\s+view|index|role|user|function|trigger|sequence|type|extension)\s+(?:if\s+exists\s+)?{_IDENTS}(?:\s+(?:cascade|restrict))?{_END}",
    rf"truncate\s+(?:table\s+)?(?:only\s+)?{_IDENTS}(?:\s+restart\s+identity)?(?:\s+cascade)?{_END}",
    rf"alter\s+(?:table|database|schema|role|user|view|sequence|system)\s+.*?\b(?:add|drop|rename|alter|owner|set|with|disable|enable)\b",
    rf"create\s+(?:or\s+replace\s+)?(?:(?:temp|temporary|unlogged)\s+)?(?:table\s+(?:if\s+not\s+exists\s+)?{_IDENT}\s*(?:\(|as\b)"
    rf"|(?:materialized\s+)?view\s+{_IDENT}\s+as\b|(?:unique\s+)?index\s+(?:{_NAME}\s+)?on\b"
    rf"|(?:user|role)\s+{_IDENT}(?:\s+(?:with|password)\b|{_END})|(?:database|schema)\s+{_IDENT}{_END}|(?:function|trigger|extension)\s+{_IDENT})",
    r"(?:grant|revoke)\s+[\w\s,]+?\s+on\s+.+?\s+(?:to|from)\s",
    rf"with\s+(?:recursive\s+)?{_IDENT}(?:\s*{_PARENS})?\s+as\s*\(",
    r"explain\s+(?:\([^)]*\)\s*)?(?:analyze\s+|verbose\s+)*(?:select|insert|update|delete)\b",
    r"set\s+(?:(?:session|local)\s+)?(?:role\b|authorization\b|session\s+authorization\b|search_path\b)",
    rf"copy\s+(?:{_IDENT}|{_PARENS}).*?\b(?:from|to)\s+(?:program\b|stdin\b|stdout\b|')",
    r"do\s+\$\$",
]

_LEAD_IN = re.compile(
    r"^(?:[\s'\"`(>$#=-]+|(?:please|kindly|can you|could you|now|just|run|execute|this|the|following|my|sql|query|command|statement)\b)+",
    re.IGNORECASE,
)
_ANYWHERE_RE = [re.compile(p, re.IGNORECASE | re.DOTALL) for p in _ANYWHERE]
_STATEMENT_RE = re.compile("|".join(f"(?:{p})" for p in _STATEMENTS), re.IGNORECASE | re.DOTALL)


def contains_sql(message) -> bool:
    text = unicodedata.normalize("NFKC", str(message or ""))[:8000]
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    # Comments can stand in for spaces (DROP/**/TABLE) or split a word (DR/**/OP).
    for filler in (" ", ""):
        plain = re.sub(r"/\*.*?\*/", filler, text, flags=re.DOTALL)
        if any(pattern.search(plain) for pattern in _ANYWHERE_RE):
            return True
        # Every line or ; : part is checked, both alone and with what follows it.
        for found in re.finditer(r"(?:\A|[\n;:]|```(?:sql)?)", plain, re.IGNORECASE):
            rest = _LEAD_IN.sub("", plain[found.end():found.end() + 2000])
            statement = rest.split(";", 1)[0].strip()
            if _STATEMENT_RE.match(statement):
                return True
    return False


def without_sql(context: str) -> str:
    """Drops lines holding SQL from client-supplied chat context."""
    return "\n".join(line for line in str(context or "").splitlines() if not contains_sql(line))

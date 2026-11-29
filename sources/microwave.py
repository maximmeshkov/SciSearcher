"""IEEE Transactions on Microwave Theory and Techniques, indexed by Crossref."""

from .crossref_journal import journal

SPEC, search, pages = journal(
    "microwave", "IEEE T-MTT",
    "IEEE Transactions on Microwave Theory and Techniques", "0018-9480",
)

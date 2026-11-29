"""IEEE Transactions on Circuits and Systems I: Regular Papers, indexed by Crossref."""

from .crossref_journal import journal

SPEC, search, pages = journal(
    "rf_circuit", "IEEE TCAS-I",
    "IEEE Transactions on Circuits and Systems I: Regular Papers", "1549-8328",
)

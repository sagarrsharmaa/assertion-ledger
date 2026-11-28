"""Exceptions raised by assertion-ledger. All inherit from LedgerError."""


class LedgerError(Exception):
    """Base class for every error this library raises on purpose."""


class PolicyError(LedgerError):
    """The policy file is invalid, or no policy is active when one is needed."""


class MappingError(LedgerError):
    """A CSV mapping file is invalid, or a row can't be mapped to assertions."""

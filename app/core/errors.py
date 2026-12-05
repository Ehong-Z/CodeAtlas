"""Storage errors shared by recovery and database implementations."""


class PersistenceError(RuntimeError):
    pass


class PersistenceConflict(PersistenceError):
    pass

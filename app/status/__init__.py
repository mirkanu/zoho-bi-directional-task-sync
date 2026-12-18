"""Read-only status view of the Zoho/Nirvana sync service.

Nothing in this package writes to the database, to Redis, or to any
provider. Every function here issues SELECTs (and the arq queue length)
only — the page must never be able to change service state.
"""

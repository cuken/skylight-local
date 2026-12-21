"""
External calendar providers.

`base` defines the interface and the registry; each module beside it implements
one service and registers itself on import. Importing them here is what makes
`base.get("google")` work from anywhere without the caller knowing which module
a provider lives in — the same reason `routers/` is auto-discovered.

Keep these imports at the bottom of the dependency graph: a provider may import
`ingest`, but `ingest` must only import providers from inside a function, or the
package cannot finish importing itself.
"""
from . import base  # noqa: F401
from . import google_http  # noqa: F401  (registers "google")

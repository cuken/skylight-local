"""
Model providers.

`base` defines the interface and the registry; each module beside it implements
one backend and registers itself on import. Importing them here is what makes
`base.get("local")` work from anywhere without the caller knowing which module a
provider lives in — the same reason `routers/` is auto-discovered and the same
arrangement as `providers/` for calendars.

Keep these imports at the bottom of the dependency graph: a provider may import
`config` and `crypto`, but a service must import providers from module scope
only, never the other way round, or the package cannot finish importing itself.
"""
from . import anthropic  # noqa: F401  (registers "anthropic")
from . import base  # noqa: F401
from . import ollama  # noqa: F401  (registers "local")
from . import openai  # noqa: F401  (registers "openai")
from . import opencode  # noqa: F401  (registers "opencode")

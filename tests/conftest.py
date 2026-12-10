"""Let the tests import this repo's plugin from an editable install.

The plugin lives at livekit/plugins/autessa. `livekit` itself is LiveKit's
package, a regular package with its own __init__.py, so Python only looks
for livekit.* inside the installed copy. A normal install copies the plugin
there; an editable install leaves it in this repo, where Python never looks.
Adding this repo's livekit/ folder to the package's search path makes
`from livekit.plugins import autessa` load the code being edited.
"""

import pathlib

import livekit

_REPO_LIVEKIT = str(pathlib.Path(__file__).resolve().parent.parent / "livekit")
if _REPO_LIVEKIT not in livekit.__path__:
    livekit.__path__.append(_REPO_LIVEKIT)

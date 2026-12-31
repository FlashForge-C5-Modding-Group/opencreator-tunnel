# The link's server (oc_link.py), started by the oc-plugin script for `oc-plugin link --serve`. It runs
# all the time, also on printers with 256 MB, so it starts without what it doesn't use: not through
# oc_plugin.py, which Python would compile each time, and without OpenSSL, 3 MB for connections that
# are all plain HTTP.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import os
import sys

if not os.environ.get("OC_MOONRAKER_URL", "").startswith("https"):
    sys.modules["ssl"] = None               # an import of it fails, as in a Python built without
    try:
        import _sha2  # noqa: F401
        sys.modules["_hashlib"] = None      # Python's own SHA-256 does
    except ImportError:                     # before Python 3.12
        pass
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oc_link  # noqa: E402
import oc_plugin  # noqa: E402

if __name__ == "__main__":
    sys.exit(oc_link.serve(oc_plugin.Paths(), oc_plugin))

# SPDX-License-Identifier: AGPL-3.0-or-later
"""``python -m nc_voice``."""

import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main(sys.argv))

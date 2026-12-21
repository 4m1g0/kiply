"""``python -m kiply`` (the installed launcher calls ``kiply.cli.main`` directly)."""

import sys

from kiply.cli import main

if __name__ == "__main__":
    sys.exit(main())

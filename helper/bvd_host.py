#!/usr/bin/python3
"""Native messaging host for the Brave Video Downloader extension. Brave starts this."""

import sys

from bvd.host import main

if __name__ == "__main__":
    sys.exit(main())

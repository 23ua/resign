#!/bin/sh
set -eu
cd "$(dirname "$0")"
python=$(command -v python3)
"$python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "Install Python 3.11+ first.")'
exec "$python" resign.py install "$@"

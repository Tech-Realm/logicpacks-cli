import sys

if sys.argv[1:2] == ["agent"] and "--tui" in sys.argv:   # the full-screen agent: its first frame without the CLI's parser
    from .tui import main as _tui
    sys.exit(_tui(sys.argv[2:]) or 0)

from .cli import main

sys.exit(main())

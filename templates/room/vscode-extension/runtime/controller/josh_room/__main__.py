import sys

if sys.argv[1:2] == ["room-edit"]:
    from .instant_edit import run_room_edit_cli

    raise SystemExit(run_room_edit_cli(sys.argv[2:]))

from .cli import main

raise SystemExit(main())

import sys

if sys.argv[1:3] in (
    ["composition", "plan-child-save"], ["composition", "save-child"],
    ["composition", "plan-whole-catalog-save"], ["composition", "save-whole-catalog"],
    ["encryption", "status"],
    ["--save-session"],
):
    from .controller_startup import use_managed_bytecode

    use_managed_bytecode()

if sys.argv[1:] == ["--save-session"]:
    from .save_session import serve_save

    raise SystemExit(serve_save())

if sys.argv[1:2] == ["room-edit"]:
    from .instant_edit import run_room_edit_cli

    raise SystemExit(run_room_edit_cli(sys.argv[2:]))

from .cli import main

raise SystemExit(main())

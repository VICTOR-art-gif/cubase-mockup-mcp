# Contributing

Issues and pull requests are welcome. Include the Cubase edition and build, platform, bridge version, and which step you observed. Distinguish generating a file, Cubase importing it, project playback, and audio rendering.

Use generated scores and synthetic archive fixtures. For native tests, work in a disposable local project. Share the smallest reproducible example and relevant readback, keeping commercial samples, serialized plugin state, copyrighted scores, account details, and personal paths out of issues and commits.

Run `uv sync --locked --no-editable` and `uv run --no-sync python -m unittest discover -s tests` before proposing a change. When contributing a new live command, describe its target scope, how it was verified in Cubase, and whether it caused a window, focus, or input change. Offline tests can run without Cubase.

# Cubase Mockup MCP

A local MCP server and companion Skill for preparing musical scores for Cubase. The mockup workflow uses native Expression Map note attributes and reuses your own instrument template. It can work with a reviewed transcription of a printed, scanned, or handwritten score.

The server never sends keyboard or mouse input. Archive tools work without Cubase running. Live operations use the separate Trackwright MIDI Remote bridge on macOS.

## Install

Use Python 3.12 and [uv](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/VICTOR-art-gif/cubase-mockup-mcp.git
cd cubase-mockup-mcp
uv sync --locked --no-editable --python 3.12
codex mcp add cubase-mockup -- "$PWD/.venv/bin/cubase16-mcp"
```

For another desktop MCP client, configure the absolute path to `.venv/bin/cubase16-mcp` as a stdio server. The repository includes an Agent Plugins manifest and the [Cubase Mockup Skill](skills/cubase-mockup/SKILL.md). A Codex client that supports installing local plugins can load the bundle together. For a manual setup, copy the skill folder into your Codex skills directory and register the MCP server separately. The local bundle runs through `uv` and expects it on the desktop client's PATH.

### Optional live controls

Install [Trackwright](https://github.com/impalah/trackwright), set up its Cubase MIDI Remote script, then run `trackwright bridge`. Use **Reload Scripts** in the MIDI Remote console after a script install or update.

Verify with `live_status`, `live_tracks`, and `live_transport`. The default socket is `${TMPDIR}/trackwright-<uid>/bridge.sock`. Pass `--socket /absolute/path/to/bridge.sock` if your bridge uses a custom location.

To expose write tools, add `--allow-tempo-project <fingerprint>` and/or `--allow-meter-project <fingerprint>` to the explicit server command. Get the fingerprint from `live_tracks` in the intended test project. Provide the expected current value and preview before writing. The opening meter tool requires the cursor at **1.1.1.0** in Bars+Beats. Trackwright, Cubase, and its sound libraries are installed separately.

## Score-to-mockup workflow

1. **Read the score.** `mockup_inspect_score` reads MusicXML and MXL and reports part IDs, marks, BPM and meter. For a photo or PDF it returns a transcription task. Review uncertain notes, rhythms, voices, and markings before preparing the performance. For printed scans, a local recognizer such as Audiveris can supply a draft transcription. Its handbook specifies printed notation support. [Audiveris handbook](https://audiveris.github.io/audiveris/_pages/handbook/)
2. **Pick the template.** Export selected MIDI or instrument tracks as a native track archive. Use musical time base and include the saved Kontakt/VST states, routing, and note-attribute Expression Maps you intend to use.
3. **Map native articulations.** Inspect your Sound Slots with `expression_map_inspect`. Preview `mockup_prepare_archive` using part IDs, exact template track names, and Sound Slot names or indices. The output preserves the template’s plugin state, Expression Map and compensation. Review any unmapped parts and techniques. Then write a new archive.
4. **Apply and listen.** Import the archive into a project copy, verify the selected destination tracks and settings, and audition the result. Import a Cubase Tempo Track `.smt` when you need changes beyond the live controls. The archive output is editable in Cubase. Cubase playback and rendered audio are separate from preparation. [Steinberg Track Import](https://www.steinberg.help/r/cubase-pro/16.0/en/cubase_nuendo/topics/track_handling/track_handling_importing_tracks_c.html)

Example arguments for `mockup_prepare_archive`:

```json
{
  "source": "/path/to/reviewed.musicxml",
  "template": "/path/to/orchestra-template.xml",
  "bindings": [
    {
      "part_id": "P1",
      "track": "Flute 1",
      "slots": {
        "staccato": "Staccato",
        "legato-first": "Legato - First Note",
        "legato": "Legato"
      }
    }
  ]
}
```

Omit `output` to preview and add a new `.xml` path to write. `archive_notes` can check the written note timing and native technique IDs. The built-in reader supports partwise MusicXML, voices, chords, ties, common tempo/meter and dynamics, and notated articulations. Expand repeats and endings before conversion. Review grace-note warnings, unusual text, percussion pitch assignments, and ambiguous handwriting. `--score-parser-root` can optionally point to a local ScoreToCSS checkout for its notation parser.

## Tool status

| Area | Current behavior |
| --- | --- |
| Background mixer and instruments | Read through MIDI Remote. Instrument plug-in assignment to an empty test slot is experimental. |
| Transport BPM and opening time signature | Live writes with readback were verified in Cubase Pro 16.0.5 in an independent test project. |
| Tempo and meter events across the project | Preview and edit a native `.smt`. Cubase imports the resulting full tempo and signature tracks. |
| Notes, existing CC, routing, and Expression Maps | Edit new track archives; the server does not overwrite its inputs. |
| Recording new CC | Experimental CoreMIDI loopback into a selected MIDI track. Port creation was verified. Cubase project recording and playback readback still need a supported MIDI route on a disposable test project. |
| Mockup preparation | Verified score-to-native-archive generation, chord and slur handling, note-attribute articulation serialization, and timing readback. The full unattended Cubase apply-and-render workflow remains open. |

For the experimental CC helper, compile the shipped source on macOS and pass both `--cc-helper <executable>` and `--allow-cc-project <fingerprint>`. The tools expose port setup, route readback, and recording into a new part. Use a standard MIDI track and select the dedicated input/output. The offline `archive_cc` and `archive_patch` tools retain precise editing of existing points.

```sh
clang -framework CoreMIDI -framework CoreFoundation \
  cubase16_mcp/cc_loopback.c -o .venv/bin/cubase16-cc-loopback
```

## Development

Run the offline suite with `uv run --no-sync python -m unittest discover -s tests` after installation. The suite uses synthetic data and starts the actual stdio server. See [CONTRIBUTING](CONTRIBUTING.md) for test case and pull request guidance.

中文入口请见 [随附的 Skill](skills/cubase-mockup/SKILL.md)。手写谱先校对成 MusicXML，Cubase 原生 Expression Map 负责技法分配。当前重点是实现从谱面到可试听、可回读的 Cubase mockup。

[MIT](LICENSE). Independent project. Cubase and Kontakt are third-party products.

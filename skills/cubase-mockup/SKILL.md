---
name: cubase-mockup
description: Prepare a Cubase mockup from MusicXML, PDF, or a photo of a score. Use native Cubase Expression Maps and an instrument template, review uncertain notation, and verify the archive or live result.
---

# Cubase mockup

Use the local Cubase Mockup MCP and work in a dedicated project or from a native archive export. Check the user’s target project and any hands-off constraints before live changes. A mixer fingerprint helps detect a project switch. It is separate from the actual project file path.

## Read the score

- For MusicXML or MXL, use `mockup_inspect_score` to find part IDs, notated marks, and tempo and meter events. Review parser warnings and confirm the playback order if the score uses repeats, endings, or jumps.
- For PDF and photos, prepare and review a MusicXML transcription first. Compare measure and voice lengths, clefs, key and accidentals, ties and articulations with the original. For handwriting, identify each uncertain spot by page, staff, and measure. Ask only about ambiguities that affect the arrangement and keep them visible in the result. The MCP’s photo/PDF response is intake triage.
- Use the written score and the user’s requested arrangement to choose instrument and track assignments. For a melody-only sketch, clarify missing orchestration choices only when they affect the requested result.

## Prepare the instrument tracks

- Inspect the reusable template with `archive_tracks` and `expression_map_inspect`. Identify the actual patch, routing, Sound Slot names, and any Attack Compensation. Reuse the calibrated template, including Kontakt state.
- Map written marks to the template’s exact note-attribute Sound Slots. Prefer explicit mappings for a slur’s first note and continuation when the library distinguishes them. Use a separate mapping for simultaneous articulations when a Sound Slot combines them.
- Preview `mockup_prepare_archive` before setting an output path. Resolve or report unmapped parts and techniques, then write a new archive. The native map handles switching and compensation. Preserve the notated timing and avoid baking sampler-specific articulation switches into CC alongside the map.
- Read generated notes with `archive_notes` and compare pitches, durations, chord timing, and technique IDs on representative passages. Compare score and project tempo/meter separately. Project tempo and meter may require a native `.smt` import. Use the verified live transport tools only for the current BPM and opening meter in an explicitly enabled project.

## Verify the result

`mockup_prepare_archive` writes a file for Cubase import. Treat project application, playback, and audio rendering as separate checks. When the user needs an audible mockup, confirm sample playback, technique transitions, dynamics and levels in the target copy before calling it complete. Use CCs for performance control where the template expects them. The experimental live CC tool records a new part. Existing CC editing uses the native track archive.

See the repository [README](../../README.md) for installation, tool status, and contribution guidance.

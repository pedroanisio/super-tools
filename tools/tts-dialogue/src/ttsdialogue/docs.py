"""The script DSL reference, shown by --dsl-help."""

DSL_HELP = """\
SCRIPT DSL REFERENCE
─────────────────────────────────────────────────────────────────────────────
Turns and structure
    [host]: Welcome to today's deep dive.        one turn per tag
    [guest] Glad to be here.                     colon optional
    [host]: Long turns continue on
            indented or following lines.         until blank line / next tag
    # comment lines are ignored
    [pause: 1.5]                                 standalone pause (seconds)

Emotion / delivery styles
    [host|excited]: We cracked it!               turn-level style
    [guest]: Well {slow}let me think{/slow} ...  inline span (nestable)
    Built-in styles: excited, happy, sad, angry, calm, whisper,
                     fast, slow, loud, quiet, phone, radio, echo
    Custom styles:   --styles styles.json  (merged over built-ins)

Non-verbal human sounds
    [guest]: (laugh) That's incredible. (sigh) Okay... (breath) here goes.
    [host]: One sec (pause:0.6) right.           inline micro-pause
    Built-ins: laugh, chuckle, sigh, gasp, hmm, cough, breath, groan, yawn
    Unknown (parentheticals) stay as literal spoken text.

How each layer works (no magic — the models have no emotion tags):
  1. VOICE VARIANTS (best quality): map "<speaker>.<style>" to an emotional
     reference wav and the engine clones that tone:
         --voice host=refs/host_neutral.wav
         --voice host.excited=refs/host_excited.wav
  2. SPEED: per-style speech-rate via the engine's native speed parameter.
  3. POST-FX: pitch (semitones, time-preserving), gain (dB), and ffmpeg
     filters (compression, bandpass, echo) applied per part (engine-agnostic).
  4. SOUNDS: (a) a file in --sfx-dir (variants rotate), (b) voiced
     onomatopoeia in the SAME voice, (c) procedural noise (breath).
  5. PUNCTUATION HINTS: e.g. `excited` turns a trailing "." into "!".

Styles are heuristics, not acting. For convincing emotion, record per-emotion
reference wavs (lever 1) — cloning carries tone.
─────────────────────────────────────────────────────────────────────────────\
"""

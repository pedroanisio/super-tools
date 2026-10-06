---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-06"
---

# elevenlabs

## Disclaimer

This work is subject to the methodological caveats and commitments described in [@DISCLAIMER.md](../../DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

## What it does

A Python standard-library client and CLI for the ElevenLabs API. It covers:

- speech from text, one call or a list of scenes;
- sound effects;
- music;
- transcription;
- voices, including the Voice Library;
- pronunciation dictionaries.

Every file it generates gets a provenance record next to it. The channel's sound gate (B-RIGHTS-2) can be filled from those records.

```sh
elevenlabs account                                    # plan, characters used and left, reset date
elevenlabs models --language pt                       # models that speak Portuguese
elevenlabs library --language pt --locale pt-BR --use-case narrative_story
elevenlabs voice VOICE_ID                             # one voice, with its sharing terms
elevenlabs tts --voice VOICE_ID --language pt --text "Ninguém foi eleito." --out s01.mp3 --timestamps
elevenlabs tts-scenes scenes.json --voice VOICE_ID --language pt --out-dir vo/
elevenlabs sfx --text "heavy door slam in a stone hall" --duration 2 --out door.mp3
elevenlabs music --prompt "quiet piano, no vocals" --length-ms 30000 --instrumental --out bed.mp3
elevenlabs dict-create --name eleicoes-pt --rules rules.json
elevenlabs stt take.wav --language pt --out take.json  # Scribe, word timings
elevenlabs history
```

`elevenlabs --help` prints the manpage. `python3 elevenlabs_kit.py -h` gives the argument list.

## Key

The key is read from `ELEVENLABS_API_KEY`. If that is not set, it is read from the file named by `PALS_ENV_FILE`, which defaults to `~/.config/pals-notes/.env` (mode 600).

The key is sent only in the `xi-api-key` header. It is never written to a record, a log or `repr(Client)`, and a test checks this.

## What each generation writes

- `OUT`: the audio.
- `OUT.provenance.json`, with:
  - the tool, the time (UTC), the plan and the subscription status;
  - the model;
  - the voice: its id, name, category and labels from `/v1/voices/{id}`, and its source (premade, clone, generated or library);
  - for a Library voice, the sharing terms: `public_owner_id`, `notice_period` and `disable_at_unix`;
  - the request, without the key;
  - the character count, the `request-id` and a fingerprint of the request;
  - the sha256 of the output;
  - the terms that applied: URLs and the date they were read.
- With `--timestamps`: `OUT-stem.alignment.json`, the start and end time of each character, for timing captions.
- `tts-scenes`: one file per scene, plus `scenes.provenance.json` for the whole run.

## Guards

Characters are a monthly budget: 280,161 a month on the Creator plan, checked 2026-10-06.

The account debits fewer units than the text has characters. On 2026-10-06, `history` showed about 19 units for a 160-character `eleven_v4` scene, roughly 0.12 per character, measured over the F-35 run. The reason was not found in the docs. The guard below compares the text length with the units left, so it is conservative. The records' `characters` field is text length, not billed units.

The kit guards that budget in four ways.

- **Before each call:**
  - it reads `/v1/user/subscription`;
  - it refuses if the subscription is not `active`;
  - it refuses if the characters left are fewer than the text needs.
- **`--max-chars`** caps a single call. The default is 5,000 for `tts` and 20,000 for `tts-scenes`.
- **No re-sending:** an identical request is not sent again if its output still matches the sha256 in its record. `--force` regenerates.
- **Library voices:** a Library voice must be in the account before `tts` can use it, because `tts` looks the voice up to record its terms. `add-library-voice` copies it in and needs `--yes`.

## Scenes file and continuity

`tts-scenes` reads a JSON list: `[{"id": "s01", "text": "..."}, ...]`. It makes one call per scene. Each call carries:

- `previous_text` and `next_text` from the neighbouring scenes;
- the `previous_request_ids` of up to three earlier scenes.

These are the API's own continuity fields, so the scenes keep one intonation without one long call. This follows the channel rule of per-scene synthesis.

## Pronunciation dictionaries

`dict-create --rules rules.json` takes a list of rules:

- alias: `{"type": "alias", "string_to_replace": "TSE", "alias": "tê ésse é"}`;
- phoneme: `{"type": "phoneme", "string_to_replace": "...", "phoneme": "...", "alphabet": "ipa"}`.

The rules are checked before the call. Use the returned `id[:version]` with `tts --dict`. Phoneme rules work only on some models; see the ElevenLabs documentation for the current list.

## Rules for the channel

These rules come from `pals-notes-channel/production/SOUND-AND-NARRATION.md`.

- **Model.** `eleven_v4` for pt-BR. Avoid Flash v2.5 for narration.
- **Data use.** Turn off "Data use" in the account settings before production use.
- **Licence.** Output generated while a paid plan is active carries the commercial licence. The record stores the plan at generation time.
- **No politician imitation.** Do not imitate any politician's voice, as the Prohibited Use Policy requires. No voice clone of anyone except the owner, made by the owner himself (PVC).
- **pt-BR VO rules still apply:**
  - spoken text kept separate from the captions;
  - gender agreement;
  - stress marked with accents ("sub júdici");
  - acronyms written as spoken;
  - a Whisper or `stt` check of every take;
  - an A/B to the owner before a new voice is used.

## API source

Endpoints and parameters come from the official OpenAPI spec, https://api.elevenlabs.io/openapi.json, read 2026-10-06.

- `POST /v1/text-to-speech/{voice_id}[/with-timestamps]`
- `POST /v1/sound-generation`
- `POST /v1/music`
- `POST /v1/speech-to-text` (multipart)
- `GET /v1/voices`, `GET /v1/voices/{id}`, `GET /v1/shared-voices`
- `POST /v1/voices/add/{public_user_id}/{voice_id}`
- `POST /v1/pronunciation-dictionaries/add-from-rules`
- `GET /v1/models`, `GET /v1/user/subscription`, `GET /v1/history`

`output_format` depends on the plan. On Creator, MP3 at 192 kbit/s is available (the default is `mp3_44100_192`). 44.1 kHz PCM needs Pro.

The terms were read on 2026-10-06:

- Terms of Use: https://elevenlabs.io/terms-of-use
- Prohibited Use Policy: https://elevenlabs.io/use-policy
- Voice Library Addendum: https://elevenlabs.io/vla

## Tests

```sh
cd tools/elevenlabs && python3 test_elevenlabs_kit.py
```

The tests run against a local fake API. They use no network, no key and no characters. They cover:

- the provenance record, and that the key never leaks;
- the cache, `--force`, and a tampered file;
- the budget, max-chars and status guards;
- Library terms in the record;
- the alignment file;
- scene chaining;
- sfx, music, stt and dictionaries;
- reading the key from the env file;
- a wrong key.

Back to the [super-tools README](../../README.md).

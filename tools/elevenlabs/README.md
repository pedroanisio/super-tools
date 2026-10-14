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

> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

## What it does

A Python standard-library client and CLI for the ElevenLabs API. It covers:

- speech from text, one call or a list of scenes;
- sound effects;
- music;
- transcription;
- voices, including the Voice Library;
- pronunciation dictionaries.

Every audio file it generates (`tts`, `tts-scenes`, `sfx`, `music`) gets a provenance record next to it. The channel's sound gate (B-RIGHTS-2) can be filled from those records.

<!-- readme-example: skip: calls the ElevenLabs API (network and credentials) -->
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

`elevenlabs --help` prints the manpage. `python3 elevenlabs_kit.py -h` gives the argument list; `python3 elevenlabs_kit.py COMMAND -h` gives one command's flags.

## Commands and flags

| Command | Arguments and flags |
|---|---|
| `account` | none. Prints tier, status, characters used and left, reset date, IVC/PVC flags. |
| `models` | `--language L`: only models with a language id starting with `L`. |
| `voices` | `--search TEXT`: the account's voices (first 100). |
| `library` | `--language`, `--locale`, `--gender`, `--age`, `--accent`, `--use-case`, `--search`, `--category`; `--page-size N` (default 30); `--json` also prints the raw voice list. |
| `voice` | `VOICE_ID`. Prints name, category, labels and Library sharing terms. |
| `add-library-voice` | `PUBLIC_OWNER_ID VOICE_ID --name NAME`; refuses without `--yes`. |
| `tts` | `--voice ID` (required); `--text T` or `--file F` (one required; the file is read and stripped); `--out OUT` (required); `--max-chars N` (default 5000); `--previous-text T`; `--next-text T`; plus the shared synthesis flags below. |
| `tts-scenes` | `SCENES.json`; `--voice ID` (required); `--out-dir DIR` (required); `--max-chars N` (default 20000); plus the shared synthesis flags below. |
| `sfx` | `--text T` and `--out OUT` (required); `--duration S`; `--loop`; `--prompt-influence P`; `--force`. |
| `music` | `--prompt T` and `--out OUT` (required); `--length-ms N`; `--instrumental`; `--seed N`; `--force`. |
| `dict-create` | `--name NAME` and `--rules RULES.json` (required). Prints the created dictionary. |
| `stt` | `FILE`; `--out OUT.json` (required); `--language L`; `--granularity none\|word\|character` (default `word`). Model `scribe_v1`. |
| `history` | `--page-size N` (default 20). |

Shared synthesis flags for `tts` and `tts-scenes`:

| Flag | Default | Meaning |
|---|---|---|
| `--model ID` | `eleven_v4` | `model_id`. |
| `--format FMT` | `mp3_44100_192` | `output_format`. |
| `--language L` | none | `language_code`. |
| `--stability S`, `--similarity S`, `--style S`, `--speed S` | none | `voice_settings` (`--similarity` is sent as `similarity_boost`). |
| `--seed N` | none | `seed`. |
| `--dict ID[:VERSION]` | none | Pronunciation dictionary locator; repeatable. |
| `--normalization auto\|on\|off` | none | `apply_text_normalization`. |
| `--timestamps` | off | Use the `/with-timestamps` endpoint and write the alignment file. |
| `--force` | off | Send the request even when a matching output and record exist. |

Exit status: `0` on success, `1` on an API, budget or input error reported by the kit, `2` on bad usage (argparse).

## Key

The key is read from `ELEVENLABS_API_KEY`. If that is not set, it is read from the `ELEVENLABS_API_KEY=` line of the file named by `PALS_ENV_FILE`, which defaults to `~/.config/pals-notes/.env` (mode 600).

`ELEVENLABS_BASE_URL` overrides the API host (default `https://api.elevenlabs.io`); the tests point it at a local fake.

The key is sent only in the `xi-api-key` header. It is never written to a record, a log or `repr(Client)`, and a test checks this.

## What each generation writes

- `OUT`: the audio.
- `OUT.provenance.json`. For `tts` it holds:
  - the tool, the time (UTC), the plan and the subscription status;
  - the model;
  - the voice: its id, name, category and labels from `/v1/voices/{id}`, and its source (premade, clone, generated or library);
  - for a Library voice, the sharing terms: `public_owner_id`, `notice_period` and `disable_at_unix`;
  - the request, without the key;
  - the character count, the `request-id` and a fingerprint of the request;
  - the sha256 of the output;
  - the terms that applied: URLs and the date they were read.
- For `sfx` and `music` the record holds the tool, kind, time, plan, request, fingerprint, `request-id`, licence terms and the output's sha256; there is no voice or character count.
- With `--timestamps`: `OUT-stem.alignment.json`, the start and end time of each character, for timing captions.
- `tts-scenes`: `OUT-DIR/<id>.mp3` and its record per scene, plus `scenes.provenance.json` for the whole run.
- `stt` writes only the transcription JSON to `--out`, with no provenance record.

## Guards

Characters are a monthly budget: 280,161 a month on the Creator plan, checked 2026-10-06.

The account debits fewer units than the text has characters. On 2026-10-06, `history` showed about 19 units for a 160-character `eleven_v4` scene, roughly 0.12 per character, measured over the F-35 run. The reason was not found in the docs. The guard below compares the text length with the units left, so it is conservative. The records' `characters` field is text length, not billed units.

The kit guards that budget in four ways.

- **Before each `tts` call** (and each scene of `tts-scenes`):
  - it reads `/v1/user/subscription`;
  - it refuses if the characters left are fewer than the text needs;
  - it refuses if the subscription status is set and is neither `active` nor `trialing`.
- **`--max-chars`**: for `tts` it caps the one call (default 5,000). For `tts-scenes` it caps the sum over all scenes (default 20,000) and is checked once, before the first scene is sent; the per-scene calls carry no cap of their own.
- `sfx` and `music` read the subscription only to record the plan; they have no budget or status guard.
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
- `GET /v2/voices` (the `voices` command), `GET /v1/voices/{id}`, `GET /v1/shared-voices`
- `POST /v1/voices/add/{public_user_id}/{voice_id}`
- `POST /v1/pronunciation-dictionaries/add-from-rules`
- `GET /v1/models`, `GET /v1/user/subscription`, `GET /v1/history`

`output_format` depends on the plan. On Creator, MP3 at 192 kbit/s is available (the default is `mp3_44100_192`). 44.1 kHz PCM needs Pro.

The terms were read on 2026-10-06:

- Terms of Use: https://elevenlabs.io/terms-of-use
- Prohibited Use Policy: https://elevenlabs.io/use-policy
- Voice Library Addendum: https://elevenlabs.io/vla

## Tests

<!-- readme-example: cwd=repo -->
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

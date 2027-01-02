# Audio in the mediaprov contract (proposal)

`lp/mediaprov/elevenlabs.py` (own ElevenLabs key: text to speech, sound effects, music) returns the shared result with
`"kind": "audio"` and files `{"path": "...mp3", "mime": "audio/mpeg", "bytes": N, "kind": "audio"}`.

## What works today without a contract change
`contract.result_from(raw, ..., kind="audio", ...)` keeps kind `audio` and the given mime when each file is given by
**path** with its mime. The ElevenLabs adapter always writes its mp3 itself and passes the path, so `elevenlabs.run()`
already returns the right shape. `contract.error_from` maps all of its errors (auth 13, quota 7, bad_input 2, no_key 9,
not_found 6, network 12, provider 1).

## The gap
A **byte** (or URL) audio answer handed to `result_from` is saved with an image extension and, without a mime, an image mime:
- `_EXT` has no audio types, and `_ext_of()` falls back to `.png` for anything that is not video.
- `_sniff()` does not know mp3 / wav / ogg / flac.
- `fkind = item.get("kind") if item.get("kind") in ("image", "video") else kind` drops a per-file `"audio"`.
- `_mime_of(path, fallback)` falls back to `image/png`.

Test naming it: `tests/test_mediaprov_elevenlabs.py::TestContract::test_contract_result_from_byte_audio_answer_AUDIO_CONTRACT`
(`@unittest.expectedFailure`; remove the decorator when the change lands).

## Minimal change (owner of contract.py, registry.py, models.json)
1. contract.py
   - `_EXT`: add `"audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/ogg": ".ogg", "audio/flac": ".flac",
     "audio/mp4": ".m4a"`.
   - `_sniff`: `ID3` or an MPEG frame sync (`0xFF`, `0xE0` mask) -> `audio/mpeg`; `RIFF....WAVE` -> `audio/wav`;
     `OggS` -> `audio/ogg`; `fLaC` -> `audio/flac`.
   - fallbacks: a helper `_default_mime(kind)` = `{"video": "video/mp4", "audio": "audio/mpeg"}.get(kind, "image/png")`
     used in the three places that now pick video-or-png; `_ext_of` returns `.mp3` for kind audio.
   - `fkind`: accept `("image", "video", "audio")`; after the mime is known, `audio/*` sets `fkind = "audio"`.
   - docstring: kind is `image | video | audio`.
2. registry.py: add `"elevenlabs"` to `ADAPTERS`, `_SAVE["elevenlabs"] = "out_dir"`, alias `{"seconds": "seconds"}` not needed;
   `_no_key` already maps non image/video kinds to `"gen"`. Then `python -m lp.mediaprov.registry --write` (6 new models).
3. `__main__.py`: `--kind` choices gain `audio`.
4. M4 (cmd_gen.py): `lpc gen audio <prompt> [--model own:elevenlabs/...] [--voice ID] [--seconds N]` calling
   `registry.generate`; `lpc gen voices` for the read-only voice list. Not wired here on purpose.

No key ever goes into a result, an error or a log: the adapter scrubs provider text with `lp.util.scrub_keys` and the
contract scrubs again with `contract.scrub_obj`.

## Wiring item for the owner of lp/lpc/cmd_keys.py (own keys)
`lpc keys own add elevenlabs` does not work yet: elevenlabs is in neither `lp/ownproviders.py` nor `cmd_keys.EXTRA`.
Until then the adapter's no-key message says the same as the contract hint: set `ELEVENLABS_API_KEY` in the
environment, or `lp keys add ELEVENLABS_API_KEY`. To wire it:
- `lp/lpc/cmd_keys.py`: `EXTRA["elevenlabs"] = {"vault": "ELEVENLABS_API_KEY", "label": "ElevenLabs (audio)", "kind": "media",
  "hosts": ["api.elevenlabs.io"]}` (and the SPEC provider list).
- `lp/lpc/out.py`: `_VAULT_TO_PROVIDER["ELEVENLABS_API_KEY"] = "elevenlabs"`, so `lpc_words()` turns the hint into
  `lpc keys add elevenlabs`; then change `elevenlabs.NO_KEY_MSG` to the lpc words too.

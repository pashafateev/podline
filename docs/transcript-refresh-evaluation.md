# Transcript refresh: initial alternatives evaluation

Issue: [#59](https://github.com/pashafateev/podline/issues/59). This is an
initial screening, not a validation or a decision to change the refresh
provider. Research and measurements were made on 2026-11-29. Prices and
provider capabilities can change.

## Alternatives

| Approach | Cost for one episode | Languages and output | Recovery considerations |
| --- | --- | --- | --- |
| Existing Auphonic refresh | Approximately one credit hour per hour of final audio; the cash cost depends on the account's plan and unused credits. Auphonic bills a minimum of three minutes per production. | Whisper supports about 100 languages; Auphonic supplies timed VTT and can identify speakers in single-track productions. | Podline records the production ID and resumes it. A failed production must be replaced; Auphonic says unsuccessful productions are not charged. |
| Local OpenAI Whisper, `small` | No per-minute provider charge; uses local compute, electricity and storage. The screened clips took 15–21 seconds each, not a full-episode benchmark. | Multilingual with auto-detection or an explicit language; outputs VTT with timestamps. The standard CLI does not provide speaker diarization. | The CLI invocation tested here restarts after interruption; Podline does not yet integrate it or save chunk checkpoints. |
| OpenAI `gpt-transcribe` file API | $0.0045/minute at the published rate: approximately $0.48 for ep51 and $0.38 for ep54, excluding any processing or retry costs. | The API supports language hints and detection. The documented direct VTT and word-timestamp examples use `whisper-1`, which is scheduled to shut down on February 26, 2027. Check current support before choosing a format or model. | Files over 25 MB require compression or splitting. A durable implementation would need chunk tracking, timeline offsets and a way to handle uncertain paid requests. No retry behavior was tested here. |

Sources: [Auphonic pricing and billing](https://auphonic.com/pricing),
[Auphonic speech recognition](https://eu1.auphonic.com/help/algorithms/speech_recognition.html),
[Auphonic single-track speaker detection](https://eu1.auphonic.com/blog/2024/08/05/speaker-identification-in-single-track-productions/),
[Whisper repository](https://github.com/openai/whisper),
[OpenAI transcription pricing](https://developers.openai.com/api/docs/pricing), and
[OpenAI file transcription](https://developers.openai.com/api/docs/guides/speech-to-text).
Actual Auphonic cash cost and OpenAI retry charges were not established for this account.

## Local screening

Two existing edited final masters and their corresponding Auphonic refresh
transcripts were selected from Podline's local artifact records. No new
Auphonic production was created, no audio was uploaded, and no Podline state
was changed.

| Master | Final duration | Window tested | Auphonic transcript compared | Normalized word edits / Auphonic words |
| --- | ---: | --- | --- | ---: |
| ep51 | 107 min 1.2 sec | 15:00–16:00 | Existing final-master refresh | 25 / 139 (18.0%) |
| ep54 | 83 min 25.6 sec | 15:00–16:00 | Existing final-master refresh | 17 / 145 (11.7%) |

These numbers measure **disagreement, not accuracy**: neither transcript was
checked against a human transcription of the audio. Different cue boundaries
can also affect the result. This sample does not cover whole episodes, edits,
overlapping speakers, other languages, or silence-related hallucinations.
The output timestamps and speaker attribution have not been audited against
the audio. It is insufficient to validate a replacement.

The 60-second clips were decoded to mono 16 kHz WAV with FFmpeg 8.1. Whisper
version 20250625 with PyTorch 2.8.0 ran on CPU on an arm64 Mac, using the
cached `small` model and explicitly selecting English. The first of the two
sequential test clips took about 15 seconds and the second about 19 seconds
according to Whisper's progress; the separate ep51 process took 21.23 seconds
wall time including model loading. Different concurrent machine load and model
loading make these timings unsuitable for predicting a full-episode runtime.
A separate ep52 excerpt was also transcribed, but its current transcript was
not verified as a final-master refresh and was excluded from comparison.

For the comparison, cues whose midpoint fell in 15:05–15:55 were selected
from each transcript, with the local clip's cue times offset by 15 minutes.
Text was lowercased and tokenized into alphanumeric words with internal
apostrophes; Levenshtein word edits were divided by the number of Auphonic
words. These rules do not resolve boundary differences between cues.

Example commands (replace paths with the selected files):

```sh
ffmpeg -hide_banner -loglevel error -ss 900 -i FINAL_MASTER.mp3 \
  -t 60 -ac 1 -ar 16000 CLIP.wav
whisper CLIP.wav --model small --device cpu --language en \
  --output_format vtt --output_dir OUTPUT_DIR --verbose False
```

## Before selecting an alternative

1. Compare multiple longer, representative sections of edited masters against
   human-checked reference text, including edit boundaries, overlapping voices,
   silence, proper names, and any languages or accents used by the show. Check
   VTT cue timing against the audio and decide whether speaker labels matter.
2. Benchmark whole-episode runtime and memory on the intended machine; compare
   at least one higher-quality local model and any cloud candidate using the
   same material and documented settings. Establish the real account costs.
3. Exercise interruption and retry scenarios. Design artifact registration and
   metadata invalidation so a failed or partial refresh cannot replace the
   current transcript; protect against a changed final master and concurrent
   runs. Verify no refresh publishes or changes episode audio.
4. Only after validation, integrate the selected alternative and regression-test
   artifact registration, metadata invalidation and safe recovery. Until then,
   the existing explicit `pod transcript-refresh` behavior remains in place.

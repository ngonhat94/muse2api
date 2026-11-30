# Vietsub for Mandarin library videos

An authenticated tenant selects an owned MP4 up to 64 MiB and 120 seconds. The local pipeline reads the first speech track, recognizes Mandarin using Qwen3-ASR-1.7B with Qwen3-ForcedAligner-0.6B, groups aligned words into phrases and translates each phrase from Chinese to Vietnamese using M2M100-418M. FFmpeg/libass burns those same cues into a new H.264/AAC MP4 in the tenant's library. The source remains available. Text embedded in the image is outside the speech recognition workflow.

## Operator configuration

Use a separate local Python environment with a compatible PyTorch build, `qwen-asr==0.0.6`, `sentencepiece` and `sacremoses`. Install FFmpeg with libass, libx264, AAC and a Vietnamese-capable FreeSans or DejaVu Sans font. Provision complete local checkpoints from the model publishers, including tokenizer and processor files. The API environment accepts these absolute paths:

| Setting | Value |
| --- | --- |
| MUSE_VIETSUB_PYTHON | Python executable of the optional environment |
| MUSE_VIETSUB_ASR | Qwen/Qwen3-ASR-1.7B directory |
| MUSE_VIETSUB_ALIGNER | Qwen/Qwen3-ForcedAligner-0.6B directory |
| MUSE_VIETSUB_TRANSLATOR | facebook/m2m100_418M directory |

Allow the service UID to read the environment and checkpoints and write private temporary files. A worker uses CUDA when available, otherwise CPU. Size memory for both ASR and alignment models. A model invocation times out after 15 minutes. The capability probe checks local tooling and configuration. Validate transcription accuracy and latency on representative Mandarin speech before enabling for users. Restart the service after changing packages. The base server has no required ML packages. Workers use Hugging Face offline mode.

## HTTP contract

All routes use the active Muse bearer credential.

- `GET /v1/vietsub/capability` returns `available`, `max_seconds`, `max_bytes`.
- `POST /v1/vietsub` with `{"media_id":"source.mp4","request_id":"<uuid>"}` returns a 202 receipt. Persist the UUID before submission. Replaying it for the same owner/video returns that receipt. Reuse with another filename returns 409. Fresh jobs require capacity and storage quota. One model job can run at once, with up to 128 retained Vietsub output videos per owner.
- `GET /v1/vietsub/{request_id}` reconciles a submission. Status values are `processing`, `completed`, `failed`, `removed`, and `interrupted`. Restart marks in-flight work interrupted. Completed responses contain UTF-8 `srt` and `vtt` strings, output filename and a short-lived playback URL. Read the receipt again for a fresh URL. Removed outputs no longer return downloadable results.
- Other owners receive 404. Requests never auto-resubmit. An explicit retry of a failed job uses a new UUID.

Model references: [Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR), [M2M100](https://huggingface.co/facebook/m2m100_418M).

## Automatic on-screen Chinese text

Set `mode` to `screen` on POST for Chinese text embedded in the picture. Omitting it selects `speech`. The request UUID binds both the source and mode. `screen_available` on the capability response is independent of speech. Configure these absolute paths in the API environment:

- `MUSE_VIETSUB_OCR_PYTHON` points to a separate local Python environment with `rapidocr-onnxruntime==1.4.4` (bundled Chinese PP-OCRv4 weights), `ctranslate2`, and `sentencepiece`.
- `MUSE_VIETSUB_OCR_TRANSLATOR` points to a local CTranslate2 conversion of Helsinki-NLP/opus-mt-zh-vi with its model.bin, config.json, shared_vocabulary.json, source.spm and target.spm. The trial used the Android int8 conversion by manancode, revision 3b89c3c2531af56d2d82ed85e9eda58a55147cb1. Model provisioning is separate from serving requests.

FFmpeg samples the displayed picture twice per second. The worker ranks horizontal bands by distinct Chinese strings and persistence, groups consecutive duplicates, and translates locally on CPU. The render covers the detected line and puts Vietnamese text over it. Existing audio is optional. Inputs share the existing 120-second and 64 MiB limits. Subtitles shorter than a sampling interval can be missed. The intended input is one stationary horizontal subtitle line.

The receipt lists ambiguous or low-confidence intervals in `review` as millisecond `start` and `end` values. These intervals retain the original pixels. If no usable lines remain, the terminal status is `needs_review` and there are no exports. Completed jobs expose the same three formats as speech jobs. Automatic detection can select the wrong line in complex scenes.

## Upload a source from a device

Send the raw MP4 with bearer authentication and Content-Type `video/mp4` to
`PUT /v1/vietsub/uploads/{sha256}`. Use the lowercase SHA-256 of the exact bytes.
The server checks the digest, MP4 container, video stream, dimensions and duration,
and applies the owner's library quota. Silent video is supported for screen OCR.
A successful response contains `media_id` for use in the normal Vietsub request.
Uploading alone does not submit a subtitle job. Identical uploads share one
library source per owner. After a lost response, GET the same URI for the receipt.
A deleted or unknown source returns 404 and can be explicitly uploaded again.

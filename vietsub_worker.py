"""Local model entry point. The API supplies only private files and installed checkpoints."""
import json
import sys
from pathlib import Path


def phrases(items, transcript=''):
    # The aligner strips punctuation. Recover sentence boundaries from ASR text.
    result = []
    cursor = 0
    new_sentence = False
    for token in items:
        word = token.text.strip()
        if not word:
            continue
        start, end = round(token.start_time * 1000), round(token.end_time * 1000)
        if (not result or new_sentence or start - result[-1]['end'] >= 550 or
                end - result[-1]['start'] > 5500 or len(result[-1]['text']) >= 28):
            result.append(dict(start=start, end=end, text=word))
        else:
            result[-1]['end'] = end
            result[-1]['text'] += word
        index = transcript.find(word, cursor)
        new_sentence = False
        if index >= 0:
            cursor = index + len(word)
            tail = transcript[cursor:].lstrip()
            if tail and tail[0] in '。！？；，、,.!?;':
                result[-1]['text'] += tail[0]
                new_sentence = tail[0] in '。！？；.!?;'
    return result


def main(audio, output, asr, aligner, translator):
    import torch
    from qwen_asr import Qwen3ASRModel
    from transformers import M2M100ForConditionalGeneration, M2M100Tokenizer

    cuda = torch.cuda.is_available()
    options = dict(dtype=torch.bfloat16 if cuda and torch.cuda.is_bf16_supported() else
                   torch.float16 if cuda else torch.float32, device_map='cuda:0' if cuda else 'cpu')
    model = Qwen3ASRModel.from_pretrained(asr, **options, forced_aligner=aligner,
                                          forced_aligner_kwargs=options, max_inference_batch_size=1,
                                          max_new_tokens=4096)
    transcript = model.transcribe(audio=audio, language='Chinese', return_time_stamps=True)[0]
    cues = phrases(transcript.time_stamps or [], transcript.text)
    if not cues or len(cues) > 500:
        raise ValueError('No supported speech segments')
    del model
    tokenizer = M2M100Tokenizer.from_pretrained(translator, src_lang='zh', local_files_only=True)
    mt = M2M100ForConditionalGeneration.from_pretrained(translator, local_files_only=True).eval()
    with torch.inference_mode():
        for cue in cues:
            tokens = tokenizer(cue['text'], return_tensors='pt')
            translated = mt.generate(**tokens, forced_bos_token_id=tokenizer.get_lang_id('vi'), max_new_tokens=128)
            cue['text'] = tokenizer.decode(translated[0], skip_special_tokens=True)
    Path(output).write_text(json.dumps(cues, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    main(*sys.argv[1:])

"""Offline OCR on bounded FFmpeg samples of a single subtitle line."""
import json
import re
import sys
from pathlib import Path

STEP_MS = 500
HAN = re.compile(r'[\u3400-\u9fff]')


def subtitle_cues(samples, duration):
    """Rank horizontal bands by distinct phrases, discounting static corner labels."""
    bands = []
    for at, lines in samples:
        for box, text, score in lines:
            if not HAN.search(text):
                continue
            y = (box[1] + box[3]) / 2
            band = next((b for b in bands if abs(y-b['center']) < .055), None)
            if band is None:
                band = {'center': y, 'samples': {}, 'texts': set()}
                bands.append(band)
            band['samples'].setdefault(at, []).append((box, text, score))
            if score >= .8:
                band['texts'].add(text)
    def rank(b):
        return len(b['texts']), len(b['samples'])
    bands.sort(key=rank, reverse=True)
    if not bands:
        return [], []
    ambiguous = len(bands) > 1 and rank(bands[0]) == rank(bands[1])
    cues, review = [], []
    for at, lines in bands[0]['samples'].items():
        end = min(at+STEP_MS, duration)
        if at >= end:
            continue
        if ambiguous or len(lines) != 1 or lines[0][2] < .8:
            if review and review[-1]['end'] == at:
                review[-1]['end'] = end
            else:
                review.append(dict(start=at,end=end))
            continue
        box, text, _ = lines[0]
        if cues and cues[-1]['end'] == at and cues[-1]['source'] == text:
            cue = cues[-1]
            cue['end'] = end
            cue['box'] = [f(a,b) for f,a,b in zip((min,min,max,max),cue['box'],box)]
        else:
            cues.append(dict(start=at,end=end,source=text,box=box))
    return cues, review


def main(folder, model, duration):
    import cv2
    import ctranslate2
    import sentencepiece as sp
    from rapidocr_onnxruntime import RapidOCR
    folder, model = Path(folder), Path(model)
    detector = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    samples = []
    for index, frame in enumerate(sorted(folder.glob('sample-*.jpg'))):
        image = cv2.imread(str(frame))
        height, width = image.shape[:2]
        hits, _ = detector(image)
        lines = []
        for quad, text, score in hits or []:
            xs, ys = zip(*quad)
            box = [max(0,min(xs)/width), max(0,min(ys)/height),
                   min(1,max(xs)/width), min(1,max(ys)/height)]
            lines.append((box,text,float(score)))
        samples.append((index*STEP_MS,lines))
    cues, review = subtitle_cues(samples,int(duration))
    if cues:
        mt = ctranslate2.Translator(str(model),device='cpu',compute_type='int8',intra_threads=2)
        src, tgt = [sp.SentencePieceProcessor(model_file=str(model/(n+'.spm'))) for n in ('source','target')]
        translations = {}
        for cue in cues:
            text = cue.pop('source')
            if text not in translations:
                tokens = src.encode(text,out_type=str) + ['</s>']
                best = mt.translate_batch([tokens],beam_size=4,max_decoding_length=128)[0]
                translations[text] = tgt.decode(best.hypotheses[0])
            cue['text'] = translations[text]
    (folder/'ocr.json').write_text(json.dumps(dict(cues=cues, review=review)), encoding='utf-8')


if __name__ == '__main__':
    main(*sys.argv[1:])

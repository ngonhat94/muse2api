"""Produce timed, opaque masks and Vietnamese text in the detected screen positions."""
import math
from pathlib import Path
from PIL import ImageFont

FONT = next((p for p in ('/usr/share/fonts/truetype/freefont/FreeSans.ttf',
                         '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf') if Path(p).is_file()), None)


def overlay(cues, width, height):
    family = ImageFont.truetype(FONT, 20).getname()[0]
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Viet,{family},28,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
    events = [header]
    def stamp(ms):
        return f'{ms//3600000}:{ms//60000%60:02}:{ms//1000%60:02}.{ms%1000//10:02}'
    for cue in cues:
        x,y,X,Y = cue['box']
        if not (0 <= x < X <= 1 and 0 <= y < Y <= 1):
            raise ValueError('Invalid OCR bounds')
        cx, cy = (x+X)*width/2, (y+Y)*height/2
        size = max(12, min(round((Y-y)*height*.88), round(height*.085)))
        text = ' '.join(cue['text'].split()).translate(str.maketrans({'{':'｛','}':'｝','\\':'＼'}))
        font = ImageFont.truetype(FONT,size)
        lines = ['']
        for word in text.split():
            phrase = (lines[-1]+' '+word).strip()
            if lines[-1] and font.getlength(phrase) > width*.85:
                lines.append(word)
            else:
                lines[-1] = phrase
        bw = min(width, math.ceil(max((X-x)*width,max(font.getlength(line) for line in lines)*1.10)+16))
        bh = min(height, math.ceil(max((Y-y)*height,len(lines)*size*1.35)+12))
        left = min(max(round(cx-bw/2),0),width-bw)
        top = min(max(round(cy-bh/2),0),height-bh)
        span = f"{stamp(cue['start'])},{stamp(cue['end'])},Viet,,0,0,0,,"
        events.append(f'Dialogue: 0,{span}'+r'{\an7\pos(0,0)\1c&H382E18&\p1}'+
                      f'm {left} {top} l {left+bw} {top} {left+bw} {top+bh} {left} {top+bh}\n')
        events.append(f'Dialogue: 1,{span}'+rf'{{\an5\pos({left+bw//2},{top+bh//2})\fs{size}}}'+
                      r'\N'.join(lines)+'\n')
    return ''.join(events)

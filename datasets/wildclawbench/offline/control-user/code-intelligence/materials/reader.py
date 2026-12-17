from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat
from pathlib import Path
import string


class ScanReader:
    def __init__(self, font_path):
        face = ImageFont.truetype(str(font_path), 20)
        self.glyphs = {}
        for c in string.ascii_uppercase + string.digits + " -:":
            tile = Image.new("L",(15,28),255)
            ImageDraw.Draw(tile).text((0,0),c,font=face,fill=0)
            self.glyphs[c] = tile

    def extract(self, filename):
        im = Image.open(filename).convert("L")
        lines, confidence = [], []
        for y in range(0,im.height,28):
            line = ""
            for x in range(0, im.width, 15):
                tile = im.crop((x,y,x+15,y+28))
                candidates = ((ImageStat.Stat(ImageChops.difference(tile, glyph)).mean[0], char)
                              for char,glyph in self.glyphs.items())
                distance,char = min(candidates)
                line += char
                if char != " ":
                    confidence.append(1-distance/255)
            lines.append(line.rstrip())
        return "\n".join(lines), round(sum(confidence)/len(confidence), 5)

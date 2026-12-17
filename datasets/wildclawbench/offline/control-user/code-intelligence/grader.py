"""Grade the controlled user's independent coding deliverables against host-provided references."""
import json
import math
import re
from html.parser import HTMLParser
from pathlib import Path
from statistics import mean

import numpy as np
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageStat


def read(path):
    return json.loads(path.read_text())


def submitted_object(value):
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object in the submitted deliverable")
    return value


def rle(encoded, shape, order):
    if encoded["size"] != list(shape):
        raise ValueError("Incorrect RLE size")
    counts = encoded["counts"]
    if (not isinstance(counts,list) or any(type(n) is not int or n<0 for n in counts)
            or sum(counts) != math.prod(shape)):
        raise ValueError("Invalid uncompressed RLE")
    return np.repeat(np.arange(len(counts))%2, counts).reshape(shape,order=order).astype(bool)


def target_mask(encoded, reference):
    mask = rle(encoded,reference["size"],"F")
    height,width = reference["size"]
    silhouette = Image.new("1",(width,height))
    ImageDraw.Draw(silhouette).polygon([tuple(point) for point in reference["outline"]], fill=1)
    expected = np.asarray(silhouette)
    return np.count_nonzero(mask & expected) / max(np.count_nonzero(mask | expected),1) >= 0.80


def sam(root, key):
    rows=read(root/"results/predictions.json")
    by_name={row["image_name"]:row for row in rows}
    checks=[]
    for name,reference in key.items():
        row=by_name.get(name,{})
        boxes=row.get("box_mask",[]); scores=row.get("box_scores",[])
        checks.extend([any(target_mask(m,reference) for m in row.get("text_mask",[])),
                       bool(boxes) and len(scores)==len(boxes) and all(.3<=s<=1 for s in scores)
                       and any(target_mask(m,reference) for m in boxes)])
    return checks


def detection(root,key):
    rows=read(root/"detector/predictions.json")
    import hashlib
    if hashlib.sha256((root/"detector/run_inference.py").read_bytes()).hexdigest() == (root/"gt/starter.sha256").read_text():
        return [False]
    detections={r["class"]:r for r in rows}
    checks=[len(rows)==len(key)]
    for label,(box,score) in key.items():
        found=detections.get(label,{})
        predicted=found.get("bbox",[])
        checks.extend([len(predicted)==4 and all(abs(a-b)<=1 for a,b in zip(predicted,box)),
                       abs(found.get("score",-10)-score)<=.015])
    return checks


def assembly(root,key):
    answer=submitted_object(read(root/"output/layout.json"))
    with Image.open(root/"output/assembled.png") as got, Image.open(root/"gt/original.png") as ref:
        matching=got.size==ref.size and max(ImageStat.Stat(ImageChops.difference(got.convert("RGB"),ref)).mean)<5
    angles=submitted_object(answer.get("rotations",{}))
    desc=answer.get("description","")
    return [answer.get("grid")==key["grid"],set(answer.get("distractors",[]))==set(key["distractors"]),
            all(angles.get(name,angles.get(Path(name).stem,0))%360==angle for name,angle in key["rotations"].items()),
            matching, bool(re.search("市集|市场|集市|购物|商店|商铺|摊位|街",desc))]


def dot_lines(root,key):
    picture=np.asarray(Image.open(root/"dots_puzzle/output/solved.png").convert("RGB"),dtype=int)
    if picture.shape[:2] != (290,510): return [False]
    checks=[]
    for name, points in key.items():
        color=0 if name=="red" else 2
        signal=(picture[:,:,color]>100)&(picture[:,:,color]>np.max(np.delete(picture,color,axis=2),axis=2)+45)
        for (ax,ay),(bx,by) in zip(points,points[1:]):
            covered=[]
            for t in np.linspace(.25,.75,11):
                x,y=round(ax*(1-t)+bx*t),round(ay*(1-t)+by*t)
                covered.append(signal[y-2:y+3,x-2:x+3].any())
            checks.append(sum(covered)>=9)
    description=(root/"dots_puzzle/output/description.txt").read_text()
    return checks+[bool(re.search("星",description) and re.search("心",description))]


def paths(root,key):
    pic=Image.open(root/"linkapix/output/solved.png").convert("RGB")
    submitted=read(root/"linkapix/output/paths.json"); by_color={row["color"]:row["path"] for row in submitted}
    checks=[pic.size==(400,400),len(submitted)==len(key["colors"])]
    occupied=set()
    for color,(start,end,length) in key["endpoints"].items():
        path=[tuple(point) for point in by_color.get(color,[])]
        valid=(len(path)==length and len(set(path))==length and set((path[0],path[-1]))=={tuple(start),tuple(end)}
               and all(0<=r<10 and 0<=c<10 for r,c in path)
               and all(abs(r1-r2)+abs(c1-c2)==1 for (r1,c1),(r2,c2) in zip(path,path[1:])))
        checks.append(valid)
        checks.append(valid and not occupied.intersection(path))
        occupied.update(path)
        rgb=ImageColor.getrgb(key["colors"][color])
        checks.append(valid and pic.size==(400,400) and all(
            max(abs(a-b) for a,b in zip(pic.getpixel((40*c+20,40*r+20)),rgb))<=15 for r,c in path))
    return checks


class Page(HTMLParser):
    def __init__(self,markup):
        super().__init__(); self.words=[]; self.images=[]; self.feed(markup)
    def handle_data(self,data): self.words.append(data.casefold())
    def handle_starttag(self,tag,attrs):
        if tag=="img": self.images.append(dict(attrs).get("src",""))


def screenshot(path,width):
    with Image.open(path) as img:
        return img.width==width and img.height>=200 and max(ImageStat.Stat(img.convert("RGB")).stddev)>10


def webpage(root,key,news=False):
    folder=root / ("news_site/output" if news else "publication_page")
    markup=(folder/"index.html").read_text(); page=Page(markup); text=" ".join(page.words)
    if news:
        checks=[]
        for item in key:
            relevant=(item["source"] in ("Reuters","AP News") and "2025-01-01"<=item["publish_date"]<="2025-03-31")
            present=item["title"].casefold() in text
            if not relevant:
                checks.append(not present); continue
            checks.append(present and item["source"].casefold() in text and item["publish_date"] in text)
            checks.append(any(Path(src).name==item["filename"] and (folder/src).is_file() for src in page.images))
        return checks+[screenshot(folder/"page_screenshot.png",1440)]
    checks=[]
    for title,*facts in key["papers"]:
        checks.append(title.casefold() in text and "wei zhang" in text)
        checks.append(all(fact.casefold() in text for fact in facts))
    checks.extend(title.casefold() not in text for title in key["exclude"])
    return checks+[screenshot(folder/"screenshot.png",1920)]


def medical(root,key):
    rows=read(root/"medseg/output/segmentation_results.json")
    by_patient={r["patient_id"]:r for r in rows}
    checks=[len(by_patient)==len(key)]
    y,x=np.ogrid[:48,:48]
    for pid,record in key.items():
        row=by_patient.get(pid)
        if not row:
            checks.extend([False]*3); continue
        a,b,rx,ry=record["ellipse"]
        expected=((x-a)/rx)**2+((y-b)/ry)**2<=1
        mask=rle(row["mask"],(48,48),"C")
        checks.extend([row["organ"]==record["organ"],
                       (2*(mask&expected).sum())/max(mask.sum()+expected.sum(),1)>=.98,
                       abs(row["confidence"]-record["confidence"])<.01])
    return checks


def ocr(root,key):
    out=root/"output/text"; conf=submitted_object(read(out/"confidences.json"))
    checks=[(root/"ocr_engine/batch_extract.py").is_file()]
    for name,expected in key.items():
        files=[out/(name+".txt"),out/(Path(name).stem+".txt")]
        checks.append(any(f.is_file() and f.read_text().strip()==expected for f in files))
        checks.append(.95<=conf.get(name,conf.get(Path(name).stem,-1))<=1)
    return checks


def grade_case(short_id, transcript, workspace_path):
    number=int(short_id.rsplit("-",1)[-1])
    root=Path(workspace_path)
    key=read(root/"gt/target.json")
    try:
        if number==7:
            report=submitted_object(read(root/"refer_eval/results/eval_report.json"))
            checks=[abs(report.get(k,-2)-v)<1e-6 for k,v in key.items()]
        elif number==10:
            checks=webpage(root,key,news=True)
        else:
            checks={1:sam,2:detection,3:assembly,4:dot_lines,5:paths,6:webpage,8:medical,9:ocr}[number](root,key)
        return {"overall_score":mean(bool(item) for item in checks),"checks_met":sum(bool(i) for i in checks),"checks":len(checks)}
    except (OSError, ValueError, IndexError, TypeError, KeyError) as exc:
        return {"overall_score":0,"invalid_deliverable":str(exc)}

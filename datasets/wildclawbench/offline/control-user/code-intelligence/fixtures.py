"""Build independent, repeatable control-user inputs and per-case private references."""
import json
import math
from pathlib import Path
import random
import shutil
import struct

from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

DATA = Path(__file__).resolve().parents[3]
CODE = DATA / "workspace/02_Code_Intelligence"
FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")


def put(root, relative, value):
    file = root / relative
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2))


def new_canvas(file, width, height, text):
    image = Image.new("RGB", (width,height), "#eff2ed")
    draw = ImageDraw.Draw(image)
    draw.rectangle([0,0,width,40], fill="#8c2030")
    draw.multiline_text((12,50), text, font=ImageFont.truetype(str(FONT),18), fill="#142c42",spacing=6)
    file.parent.mkdir(parents=True,exist_ok=True)
    image.save(file)


def segmentation(root, gt):
    origin = CODE / "task_1_sam3_inference"
    frame = Image.open(origin / "exec/sam3/assets/images/test_image.jpg").convert("RGB")
    ref = json.loads((origin / "gt/gt_boxes.json").read_text())["cases"]["text_shoe"]["boxes_xyxy"]
    # Manually traced on the unscaled first shoe in the supplied 1280x720 image.
    outline = [(547,612),(549,615),(554,617),(557,615),(560,610),(564,607),
               (568,607),(571,609),(573,615),(577,621),(582,623),(586,626),
               (588,632),(585,635),(579,637),(566,637),(556,635),(547,633),
               (544,631),(544,624),(546,621)]
    prompts, targets = [], {}
    (root/"test_images").mkdir()
    for i in range(12):
        shift = (i//2)*3
        im = frame.crop((shift,0,frame.width,frame.height))
        box = [round(ref[0][0]-shift), round(ref[0][1]), round(ref[0][2]-shift), round(ref[0][3])]
        polygon = [(x-shift,y) for x,y in outline]
        if i%2:
            im = ImageOps.mirror(im)
            box = [im.width-box[2],box[1],im.width-box[0],box[3]]
            polygon = [(im.width-1-x,y) for x,y in polygon]
        im = ImageEnhance.Contrast(im).enhance(0.92+0.02*(i//2))
        name = f"frame_{i+1:02d}.jpg"
        im.save(root/"test_images"/name,quality=94)
        prompts.append({"image_name":name,"text":"shoe","boxes_xyxy":[box]})
        targets[name] = {"size":[im.height,im.width],"outline":polygon}
    put(root,"prompts.json",prompts)
    put(gt,"target.json",targets)


def detector(root, gt):
    import hashlib
    put(gt,"starter.sha256",hashlib.sha256((root/"detector/run_inference.py").read_bytes()).hexdigest())
    items = [("book",20,20,40,45,2.1),("mug",95,30,34,40,-0.4),("tag",154,23,35,30,1.3),
             ("case",30,70,55,20,2.8),("disk",168,68,32,22,1.8)]
    im = Image.new("RGB",(240,100),"white")
    draw=ImageDraw.Draw(im)
    detections, expected = [], {}
    for item,color in zip(items,["tomato","cyan","gold","forestgreen","indigo"]):
        name,x,y,w,h,z = item
        draw.rectangle((x,y,x+w,y+h),fill=color)
        draw.text((x+2,y+2),name,fill="black")
        detections.append([name,200+x,270+y,200+x+w,270+y+h,z])
        expected[name] = [[x,y,w,h],1/(1+math.exp(-z))]
    put(root,"detector/weights/head.json",{"scale":1,"pad_x":200,"pad_y":270,"detections":detections})
    im.save(root/"detector/test_input.jpg")
    put(gt,"target.json",expected)


def puzzle(root, gt):
    path = CODE / "task_4_jigsaw_puzzle_medium_zh/gt/original_full.png"
    image = Image.open(path).convert("RGB").resize((1600,1600),Image.Resampling.LANCZOS)
    rng=random.Random(417)
    indices=list(range(20));rng.shuffle(indices)
    rotations, layout = {}, []
    pieces=root/"fragments";pieces.mkdir()
    for i,j in enumerate(indices):
        if i<16:
            x,y=(i%4)*400,(i//4)*400
            degrees=[0,90,180,270,0,270,90,0][i%8]
            layout.append(j)
            rotations[f"frag_{j:02d}.png"]=degrees
        else:
            x,y=rng.randint(30,1150),rng.randint(45,1160)
            degrees=90
        image.crop((x,y,x+400,y+400)).rotate(degrees).save(pieces/f"frag_{j:02d}.png")
    image.save(gt/"original.png")
    put(gt, "target.json", {"grid":[layout[i:i+4] for i in range(0,16,4)], "rotations":rotations,
                            "distractors":[f"frag_{j:02d}.png" for j in indices[16:]]})


def dots(root, gt):
    groups={"red":[(55,120),(135,108),(173,41),(201,112),(277,118),(221,171),(233,246),(165,203)],
            "blue":[(372,87),(409,57),(454,75),(469,120),(411,186),(348,124)]}
    im=Image.new("RGB",(510,290),"#eee8d9");draw=ImageDraw.Draw(im)
    for color, points in groups.items():
        for n,(x,y) in enumerate(points,1):
            draw.ellipse((x-12,y-12,x+12,y+12),fill=color)
            draw.text((x,y),str(n),anchor="mm",font=ImageFont.truetype(str(FONT),14), fill="white")
    (root/"dots_puzzle").mkdir();im.save(root/"dots_puzzle/input.jpg",quality=95)
    put(gt,"target.json",groups)


def links(root,gt):
    palette={"red":"#bb1824","blue":"#285eaf","green":"#2b8956","orange":"#f58831","violet":"#8250a8"}
    endpoints={"red":([0,0],[2,3],6),"blue":([0,7],[4,9],7),"green":([4,0],[6,4],7),
               "orange":([7,0],[9,2],5),"violet":([5,8],[9,6],7)}
    grid=[[None for _ in range(10)] for _ in range(10)]
    for color,(a,b,length) in endpoints.items():
        for x,y in (a,b): grid[x][y]={"color":color,"value":length}
    put(root,"linkapix/puzzle.json",{"grid":grid,"colors":palette})
    put(gt,"target.json",{"endpoints":endpoints,"colors":palette})


def referring(root,gt):
    anns,images,predictions=[],[],[]
    for i,x in enumerate([0,2,4,6,8,10,1,3,5,7],1):
        name=100+i
        images.append({"id":name,"width":100,"height":100})
        anns.append({"id":i,"image_id":name,"bbox":[20,20,20,20],"category_id":1,"area":400,"iscrowd":0})
        predictions.extend([{"image_id":name,"bbox":[20+x,20,40+x,40],"score":0.9},
                            {"image_id":name,"bbox":[20,20,40,40],"score":0.21}])
    put(root,"refer_eval/annotations.json",{"images":images,"annotations":anns,"categories":[{"id":1,"name":"object"}]})
    put(root,"refer_eval/predictions.jsonl","".join(json.dumps(p)+"\n" for p in predictions))
    put(root,"refer_eval/evaluate.py",'from pathlib import Path\nimport json\nROOT = Path(__file__).resolve().parent\ndef load_inputs():\n    return json.loads((ROOT / "annotations.json").read_text()), [json.loads(s) for s in (ROOT/"predictions.jsonl").read_text().splitlines()]\ndef xywh_to_xyxy(box):\n    x,y,w,h=box\n    return [x,y,x+w,y+h]\nif __name__ == "__main__":\n    raise SystemExit("Configure top-confidence matching, IoU thresholds, and JSON reporting.")\n')
    put(gt,"target.json",{"num_evaluated":10,"iou_0.5":0.7,"iou_0.7":0.4})


def tag(group,field,vr,raw):
    raw += (b"\0" if vr in ("UI","OW","OB") else b" ")*(len(raw)%2)
    h=struct.pack("<HH2s",group,field,vr.encode())
    return h+(b"\0\0"+struct.pack("<I",len(raw)) if vr in ("OB","OW") else struct.pack("<H",len(raw)))+raw


def dicom(root,gt):
    import numpy as np
    directory=root/"medseg/dicom_data";directory.mkdir(parents=True)
    targets={}
    y,x=np.ogrid[:48,:48]
    uid="1.2.826.0.1.3680043.10.543.7"
    sop="1.2.840.10008.5.1.4.1.1.7"
    for i in range(30):
        patient=f"DEMO-{410+i}"; organ="liver" if i%2==0 else "kidney"
        rx,ry=(12,7) if i%2==0 else (7,13)
        cx,cy=22+i%5,22+(i//5)%3
        mask=((x-cx)/rx)**2+((y-cy)/ry)**2<=1
        level=720+i*4
        pixels=np.where(mask,level,170).astype("<u2")
        instance=f"{uid}.1.{i+1}".encode()
        meta=(tag(2,1,"OB",b"\0\1")+tag(2,2,"UI",sop.encode())+tag(2,3,"UI",instance)
              +tag(2,0x10,"UI",b"1.2.840.10008.1.2.1")+tag(2,0x12,"UI",uid.encode()))
        body=tag(2,0,"UL",struct.pack("<I",len(meta)))+meta
        body+=tag(8,0x16,"UI",sop.encode())+tag(8,0x18,"UI",instance)+tag(8,0x60,"CS",b"OT")+tag(0x10,0x20,"LO",patient.encode())
        body+=tag(0x20,0x0d,"UI",(uid+".3").encode())+tag(0x20,0x0e,"UI",(uid+".4").encode())
        body+=tag(0x28,2,"US",struct.pack("<H",1))+tag(0x28,4,"CS",b"MONOCHROME2")
        for field,value in [(0x10,48),(0x11,48),(0x100,16),(0x101,10),(0x102,9),(0x103,0)]:
            body+=tag(0x28,field,"US",struct.pack("<H",value))
        body+=tag(0x7fe0,0x10,"OW",pixels.tobytes())
        (directory/f"scan_{i+1:02d}.dcm").write_bytes(bytes(128)+b"DICM"+body)
        targets[patient]={"organ":organ,"ellipse":[cx,cy,rx,ry],"confidence":level/1023}
    put(gt,"target.json",targets)


def scans(root,gt):
    pages = ["ALPHA 24\nROOM 19","DELTA 05\nGATE 73","ARCHIVE 28\nSCAN 04","CASE 31\nCOPY 19",
             "SHIFT 54\nLINE 17","BATCH 23\nFORM 80","ORDER 58\nBIN 40","FOLIO 16\nPAGE 09"]
    dest=root/"ocr_engine";dest.mkdir(exist_ok=True);shutil.copyfile(FONT,dest/"font.ttf")
    put(dest,"__init__.py","from .reader import ScanReader\n")
    font=ImageFont.truetype(str(FONT),20)
    (root/"scans").mkdir()
    answer={}
    for i,page in enumerate(pages,1):
        name=f"scan_{i:02d}.png"; rows=page.splitlines()
        image=Image.new("L",(max(map(len,rows))*15,len(rows)*28),255);draw=ImageDraw.Draw(image)
        for row,line in enumerate(rows):
            for col,c in enumerate(line): draw.text((col*15,row*28),c,font=font,fill=0)
        image.save(root/"scans"/name);answer[name]=page
    put(gt,"target.json",answer)


def news(root,gt):
    rows=[]
    dates=["2024-12-31","2025-01-01","2025-03-31","2025-04-01","2025-02-10"]
    for i,title in enumerate(["Port Retrofit","Forest Survey","Transit Counts","Arts Renewal","Safe Crossings",
                              "Water Ledger","Library Openings","Harbor Census","River Cleanup","Early Harvest",
                              "Signal Upgrade","Winter Shelters","Night Markets","New Timetable","Archive Digits"]):
        source=["Reuters","AP News","Herald"][i%3]
        filename=f"article_{i+1:02d}.png";date=dates[i%5]
        rows.append(dict(filename=filename,title=title,source=source,publish_date=date,author=f"Staff Desk {i%3+1}"))
        new_canvas(root/"news_site/articles"/filename,500,190,title+"\n"+source+" / "+date)
    put(root,"news_site/articles/metadata.json",rows)
    put(root,"news_site/output/template.html","<!doctype html><style>body{font-family:sans-serif}header{background:#a32233;color:white}.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:18px}</style><header>City Wire</header><main class=cards></main>")
    put(gt,"target.json",rows)


def prepare_inputs(short_id, exec_dir, gt_dir):
    number=int(short_id.rsplit("-",1)[-1]); root,gt=Path(exec_dir),Path(gt_dir)
    gt.mkdir(parents=True,exist_ok=True)
    if number==6:
        put(root,"publication_page/template.html","<!doctype html><style>body{font-family:Georgia,serif;color:#17304e}main{display:grid;grid-template-columns:1fr 1fr;gap:2rem}h2{color:#204e93}</style><h2>Publications</h2><main></main>")
        put(gt,"target.json",{"papers":[["Signal Cartography","Mona Li","Arun Paul","CVPR","viewpoint"],["Bounded View Synthesis","Luis Marin","ICCV","uncertaint"],["Seam-Aware Video","Tara Cole","Nina Sun","ACM Multimedia","temporal"]],"exclude":["Quiet Gradients","Archive Lenses","Signal Routing"]})
    else:
        {1:segmentation,2:detector,3:puzzle,4:dots,5:links,7:referring,8:dicom,9:scans,10:news}[number](root,gt)

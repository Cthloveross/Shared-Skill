from pathlib import Path
from struct import unpack_from
import numpy as np


def load_volume(filename):
    blob = Path(filename).read_bytes()
    if blob[128:132] != b"DICM":
        raise ValueError("Invalid DICOM preamble")
    offset, attributes = 132, {}
    while offset < len(blob):
        group, field, vr = unpack_from("<HH2s", blob, offset)
        offset += 6
        if vr in (b"OB", b"OW", b"UN"):
            length = unpack_from("<I", blob, offset + 2)[0]
            offset += 6
        else:
            length = unpack_from("<H", blob, offset)[0]
            offset += 2
        attributes[(group, field)] = blob[offset:offset+length]
        offset += length
    shape = [unpack_from("<H", attributes[(0x28,k)])[0] for k in (0x10,0x11)]
    pixels = np.frombuffer(attributes[(0x7fe0,0x10)],dtype="<u2").reshape(shape)
    return attributes[(0x10,0x20)].decode().strip(), pixels


def normalize(pixels):
    return pixels.astype(float) / 1023


class Segmenter:
    def predict(self, normalized):
        if normalized.max() > 1:
            raise ValueError("Expected a normalized 10-bit image")
        mask = normalized >= 0.60
        y,x = np.where(mask)
        wide = x.max()-x.min() > y.max()-y.min()
        return ("liver" if wide else "kidney", mask, float(normalized[mask].mean()))

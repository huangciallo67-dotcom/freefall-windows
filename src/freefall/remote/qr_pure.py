"""Zero-dependency QR encoder: Byte mode, EC level M, versions 1-10.
Adapted from Muse's draft. True represents a dark module.
"""
import io
import re
from urllib.parse import urlsplit

# (ec_codewords_per_block, [(num_blocks, data_codewords_per_block), ...])
_M = {1:(10,[(1,16)]),2:(16,[(1,28)]),3:(26,[(1,44)]),4:(18,[(2,32)]),
      5:(24,[(2,43)]),6:(16,[(4,27)]),7:(18,[(4,31)]),8:(22,[(2,38),(2,39)]),
      9:(22,[(3,36),(2,37)]),10:(26,[(4,43),(1,44)])}
_ALIGN = {1:[],2:[6,18],3:[6,22],4:[6,26],5:[6,30],6:[6,34],
          7:[6,22,38],8:[6,24,42],9:[6,26,46],10:[6,28,50]}
_REM = {1:0,2:7,3:7,4:7,5:7,6:7,7:0,8:0,9:0,10:0}

# GF(256) tables, primitive polynomial 0x11D
_EXP=[0]*512; _LOG=[0]*256; _x=1
for i in range(255):
    _EXP[i]=_x; _LOG[_x]=i; _x<<=1
    if _x&0x100: _x^=0x11D
for i in range(255,512): _EXP[i]=_EXP[i-255]
def _gmul(a,b): return 0 if a==0 or b==0 else _EXP[_LOG[a]+_LOG[b]]

def _rs_divisor(deg):
    poly=[0]*(deg-1)+[1]
    root=1
    for _ in range(deg):
        for j in range(len(poly)):
            poly[j]=_gmul(poly[j],root)
            if j+1<len(poly): poly[j]^=poly[j+1]
        root=_gmul(root,0x02)
    return poly

def _rs_remainder(data,div):
    res=[0]*len(div)
    for b in data:
        factor=b^res.pop(0); res.append(0)
        for i,c in enumerate(div): res[i]^=_gmul(c,factor)
    return res

def _data_codewords(payload:bytes,version:int)->list[int]:
    ec,groups=_M[version]
    total_data=sum(n*d for n,d in groups)
    bits=[]
    def put(val,n):
        for i in range(n-1,-1,-1): bits.append((val>>i)&1)
    put(0b0100,4)                       # Byte mode
    put(len(payload),8 if version<=9 else 16)
    for b in payload: put(b,8)
    cap=total_data*8
    put(0,min(4,cap-len(bits)))         # terminator
    while len(bits)%8: bits.append(0)
    pads=[0xEC,0x11]; i=0
    while len(bits)<cap:
        put(pads[i%2],8); i+=1
    return [int("".join(map(str,bits[i:i+8])),2) for i in range(0,cap,8)]

def _interleave(data:list[int],version:int)->list[int]:
    ec,groups=_M[version]; div=_rs_divisor(ec)
    blocks=[]; eccs=[]; pos=0
    for n,d in groups:
        for _ in range(n):
            blk=data[pos:pos+d]; pos+=d
            blocks.append(blk); eccs.append(_rs_remainder(blk,div))
    out=[]
    for i in range(max(len(b) for b in blocks)):
        for b in blocks:
            if i<len(b): out.append(b[i])
    for i in range(ec):
        for e in eccs: out.append(e[i])
    return out

def _format_bits(mask:int)->int:
    data=(0b00<<3)|mask                 # EC level M = 00
    rem=data
    for _ in range(10): rem=(rem<<1)^((rem>>9)*0x537)
    return ((data<<10)|rem)^0x5412

def _version_bits(v:int)->int:
    rem=v
    for _ in range(12): rem=(rem<<1)^((rem>>11)*0x1F25)
    return (v<<12)|rem

def encode_qr_matrix(payload: str, *, min_version: int = 1, max_version: int = 10,
                     quiet_zone: int = 4) -> tuple[int, list[list[bool]]]:
    if (not isinstance(payload, str) or not payload or
            any(type(v) is not int for v in (min_version, max_version, quiet_zone))
            or not 1 <= min_version <= max_version <= 10 or quiet_zone < 0):
        raise ValueError("invalid QR input")
    if any(ch in payload for ch in ("?", "#")) or re.search(r"(?i)token", payload):
        raise ValueError("forbidden QR payload")
    if re.match(r"(?i)\s*https?:", payload):
        url = urlsplit(payload)
        if (not payload.isascii() or not url.hostname or not url.port or
                not re.fullmatch(r"(?i)https?://(?:[\w.-]+|\[[0-9a-f:]+\]):\d+", payload)):
            raise ValueError("expected clean origin")
        if len(payload) <= 42:
            min_version, max_version = max(3, min_version), min(3, max_version)
    payload = payload.encode("utf-8")
    version = None
    for v in range(min_version, max_version + 1):
        ec,groups=_M[v]; total_data=sum(n*d for n,d in groups)
        header=4+(8 if v<=9 else 16)
        if header+8*len(payload)<=total_data*8:
            version=v; break
    if version is None: raise ValueError("payload outside requested QR range")
    codewords=_interleave(_data_codewords(payload,version),version)
    bits=[]
    for cw in codewords:
        for i in range(7,-1,-1): bits.append((cw>>i)&1)
    bits+=[0]*_REM[version]
    size=version*4+17
    m=[[None]*size for _ in range(size)]
    def setf(x,y,val):
        if 0<=x<size and 0<=y<size: m[y][x]=val
    # timing
    for i in range(size):
        setf(i,6,i%2==0); setf(6,i,i%2==0)
    # finder patterns + separators
    def finder(cx,cy):
        for dy in range(-4,5):
            for dx in range(-4,5):
                xx,yy=cx+dx,cy+dy
                if 0<=xx<size and 0<=yy<size:
                    d=max(abs(dx),abs(dy))
                    m[yy][xx]=(d!=2 and d!=4)
    finder(3,3); finder(size-4,3); finder(3,size-4)
    # alignment patterns
    centers=_ALIGN[version]
    for cy in centers:
        for cx in centers:
            if (cx,cy) in {(6,6),(6,size-7),(size-7,6)}: continue
            for dy in range(-2,3):
                for dx in range(-2,3):
                    m[cy+dy][cx+dx]=(max(abs(dx),abs(dy))!=1)
    # reserve format info areas
    for i in range(9):
        if m[8][i] is None: m[8][i]=False
        if m[i][8] is None: m[i][8]=False
    for i in range(8):
        if m[8][size-1-i] is None: m[8][size-1-i]=False
        if m[size-1-i][8] is None: m[size-1-i][8]=False
    m[size-8][8]=True                  # dark module
    # version info areas
    if version>=7:
        for i in range(6):
            for j in range(3):
                m[i][size-11+j]=False; m[size-11+j][i]=False
    fmap = [[cell is not None for cell in row] for row in m]
    # data placement (zigzag, upward first, skip column 6)
    idx=0; upward=True; col=size-1
    while col>0:
        if col==6: col-=1
        rows=range(size-1,-1,-1) if upward else range(size)
        for y in rows:
            for x in (col,col-1):
                if m[y][x] is None:
                    m[y][x]=bool(bits[idx]) if idx<len(bits) else False
                    idx+=1
        upward=not upward; col-=2
    assert idx == len(bits)
    matrix = _apply_best_mask(m, version, fmap)
    q = quiet_zone
    white = [False] * q
    border = [[False] * (size + 2*q) for _ in range(2*q)]
    return version, border[:q] + [white + row + white for row in matrix] + border[q:]


_MASK_FNS=[lambda x,y:(x+y)%2==0, lambda x,y:y%2==0, lambda x,y:x%3==0,
           lambda x,y:(x+y)%3==0, lambda x,y:(y//2+x//3)%2==0,
           lambda x,y:(x*y)%2+(x*y)%3==0, lambda x,y:((x*y)%2+(x*y)%3)%2==0,
           lambda x,y:((x+y)%2+(x*y)%3)%2==0]

def _draw_format(m,mask):
    size=len(m); bits=_format_bits(mask)
    def bit(i): return ((bits>>i)&1)==1
    for i in range(6):
        m[i][8] = bit(i)
    m[7][8], m[8][8], m[8][7] = bit(6), bit(7), bit(8)
    for i in range(9, 15):
        m[8][14-i] = bit(i)
    for i in range(8):
        m[8][size-1-i] = bit(i)
    for i in range(8, 15):
        m[size-15+i][8] = bit(i)
    m[size-8][8] = True

def _draw_version(m,version):
    if version<7: return
    size=len(m); bits=_version_bits(version)
    for i in range(18):
        b=((bits>>i)&1)==1
        m[i//3][size-11+i%3]=b; m[size-11+i%3][i//3]=b

def _penalty(m)->int:
    size=len(m); score=0
    lines=[row[:] for row in m]+[[m[y][x] for y in range(size)] for x in range(size)]
    for line in lines:                  # rule 1: runs >= 5
        run=1
        for i in range(1,size):
            if line[i]==line[i-1]: run+=1
            else:
                if run>=5: score+=3+(run-5)
                run=1
        if run>=5: score+=3+(run-5)
    for y in range(size-1):             # rule 2: 2x2 blocks
        for x in range(size-1):
            if m[y][x]==m[y][x+1]==m[y+1][x]==m[y+1][x+1]: score+=3
    pat=[True,False,True,True,True,False,True,False,False,False,False]
    for line in lines:                  # rule 3: finder-like pattern
        for i in range(size-10):
            if line[i:i+11]==pat or line[i:i+11]==pat[::-1]: score+=40
    dark=sum(sum(row) for row in m)     # rule 4: dark ratio
    total=size*size
    k=int(abs(dark*20-total*10)+total-1)//total-1
    score+=max(0,k)*10
    return score

def _apply_best_mask(base,version,fmap):
    size=len(base)
    best=None; best_score=None
    for mask in range(8):
        m=[row[:] for row in base]
        fn=_MASK_FNS[mask]
        for y in range(size):
            for x in range(size):
                if not fmap[y][x] and fn(x,y): m[y][x]=not m[y][x]
        _draw_format(m,mask); _draw_version(m,version)
        s=_penalty(m)
        if best_score is None or s<best_score:
            best,best_score=m,s
    return [[bool(c) for c in row] for row in best]


def render_qr_pil(payload: str, *, box_size: int = 8, quiet_zone: int = 4):
    from PIL import Image

    if type(box_size) is not int or box_size < 1:
        raise ValueError("invalid box size")
    _, matrix = encode_qr_matrix(payload, quiet_zone=quiet_zone)
    n = len(matrix)
    image = Image.frombytes("L", (n, n), bytes(0 if b else 255 for row in matrix for b in row))
    return image.resize((n * box_size,) * 2, Image.Resampling.NEAREST)


def render_qr_png(payload: str, *, box_size: int = 8, quiet_zone: int = 4) -> bytes:
    buffer = io.BytesIO()
    render_qr_pil(payload, box_size=box_size, quiet_zone=quiet_zone).save(buffer, "PNG")
    return buffer.getvalue()


def render_qr_svg(payload: str, *, box_size: int = 8, quiet_zone: int = 4) -> str:
    if type(box_size) is not int or box_size < 1:
        raise ValueError("invalid box size")
    _, matrix = encode_qr_matrix(payload, quiet_zone=quiet_zone)
    n = len(matrix)
    path = "".join(f"M{x} {y}h1v1h-1z" for y, row in enumerate(matrix)
                   for x, dark in enumerate(row) if dark)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{n*box_size}" height="{n*box_size}" '
            f'viewBox="0 0 {n} {n}" shape-rendering="crispEdges">'
            f'<rect width="{n}" height="{n}" fill="white"/><path d="{path}"/></svg>')

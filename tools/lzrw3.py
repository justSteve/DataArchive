def H(b,i):
    return ((40543*((b[i]<<8)^(b[i+1]<<4)^b[i+2]))>>4)&0xFFF
def decompress(src,pos,end,want=None,init=b'123456789012345678'):
    """LZRW3 decoder. Output buffer is prefixed with the 18-byte start string the hash table points at."""
    out=bytearray(init); base=len(out)
    hash_=[0]*4096
    control=1; literals=0
    while pos<end and (want is None or len(out)-base<want):
        if control==1:
            control=0x10000|src[pos]|(src[pos+1]<<8); pos+=2
        if control&1:
            lenmt=src[pos]; index=((lenmt&0xF0)<<4)|src[pos+1]; pos+=2; lenmt&=0xF
            p=hash_[index]; start=len(out)
            for k in range(lenmt+3): out.append(out[p+k])
            if literals>0:
                r=start-literals
                hash_[H(out,r)]=r
                if literals==2:
                    r+=1; hash_[H(out,r)]=r
                literals=0
            hash_[index]=start
        else:
            out.append(src[pos]); pos+=1
            literals+=1
            if literals==3:
                p=len(out)-3; hash_[H(out,p)]=p; literals=2
        control>>=1
    return bytes(out[base:]),pos

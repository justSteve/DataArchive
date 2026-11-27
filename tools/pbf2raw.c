// Paragon PBF (PImg, 2012-era) partition image -> raw partition image.
// Layout worked out from the files: each volume file has a 0x1000-byte header; data is a run of
// "PB" block records: 95-byte header (start sector = u64 at +34), then two chunks, each
// {u32 csize, u32 kind, u32 flag, csize-4 bytes}: a 64-byte cluster bitmap for one 2 MiB block,
// then the data of the clusters present. flag 0 = LZRW3-compressed, otherwise stored.
// usage: pbf2raw [-n] [-v N] out.img first_offset vol0 vol1 ...     (-n: parse only, write nothing)
#define _FILE_OFFSET_BITS 64
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
static uint64_t first_off=0x69d9; static FILE *vf; static char **vols; static int nvol, cur=-1; static uint64_t consumed=0;
static int open_next(void){ if(vf) fclose(vf); if(++cur>=nvol) return 0; vf=fopen(vols[cur],"rb"); if(!vf){perror(vols[cur]);exit(2);} static char b[1<<22]; setvbuf(vf,b,_IOFBF,sizeof b); fseeko(vf,first_off,SEEK_SET); return 1; }
static size_t rd(void *p,size_t n){ size_t got=0; while(got<n){ size_t r=fread((char*)p+got,1,n-got,vf); got+=r; if(got<n){ if(!open_next()) break; } } consumed+=got; return got; }
static unsigned Hh(const uint8_t*b){ return ((40543u*(((unsigned)b[0]<<8)^((unsigned)b[1]<<4)^b[2]))>>4)&0xFFF; }
static long lzrw3(const uint8_t*src,size_t n,uint8_t*out,size_t cap){
  static uint32_t h[4096]; memset(h,0,sizeof h); size_t pos=0,o=18; memset(out,0,18); unsigned control=1; int lit=0;
  while(pos<n){
    if(control==1){ if(pos+2>n)break; control=0x10000u|src[pos]|(src[pos+1]<<8); pos+=2; if(pos>=n)break; }
    if(control&1){ if(pos+2>n)break; unsigned l=src[pos], idx=((l&0xF0)<<4)|src[pos+1]; pos+=2; int len=(l&0xF)+3;
      size_t p=h[idx], st=o; if(o+len>cap) return -1; for(int k=0;k<len;k++) out[o++]=out[p+k];
      if(lit>0){ size_t r=st-lit; h[Hh(out+r)]=r; if(lit==2){ r++; h[Hh(out+r)]=r; } lit=0; }
      h[idx]=st;
    } else { if(o+1>cap) return -1; out[o++]=src[pos++]; if(++lit==3){ size_t p=o-3; h[Hh(out+p)]=p; lit=2; } }
    control>>=1; }
  return (long)(o-18); }
int main(int argc,char**argv){
  int dry=0, verbose=0; int a=1;
  while(a<argc && argv[a][0]=='-'){ if(argv[a][1]=='n') dry=1; else if(argv[a][1]=='v'){ verbose=atoi(argv[++a]); } a++; }
  const char*outp=argv[a++]; first_off=strtoull(argv[a++],0,0); vols=argv+a; nvol=argc-a;
  open_next();
  FILE*out= dry?NULL:fopen(outp,"r+b"); if(!dry&&!out) out=fopen(outp,"w+b"); if(!dry&&!out){perror(outp);return 2;}
  static uint8_t hdr[95], comp[4<<20], bm[18+4096], data[18+(2<<20)+64];
  uint64_t blocks=0, clusters=0, maxsec=0, bad=0, stored=0;
  for(;;){
    size_t g=rd(hdr,95); if(g<95) break;
    if(hdr[0]!='P'||hdr[1]!='B'||hdr[2]!=0x15){ int z=1; for(int i=0;i<95;i++) if(hdr[i]){z=0;break;}
      if(hdr[0]=='P'&&hdr[1]=='B'&&hdr[2]!=0x15) z=1;   /* end-of-volume trailer record */
      if(z){ /* zero padding to the end of a volume: skip to the next volume */ if(!open_next()) break; continue; }
      fprintf(stderr,"lost sync after %llu blocks at volume %d (consumed %llu): %02x %02x %02x %02x\n",(unsigned long long)blocks,cur,(unsigned long long)consumed,hdr[0],hdr[1],hdr[2],hdr[3]); bad++; break; }
    uint64_t sec; memcpy(&sec,hdr+34,8);
    uint32_t ch[3]; long bl, dl;
    if(rd(ch,12)<12) break; if(ch[0]<4||ch[0]-4>sizeof comp){fprintf(stderr,"bad bitmap csize %u at block %llu\n",ch[0],(unsigned long long)blocks);break;}
    rd(comp,ch[0]-4); if(ch[1]==2&&ch[2]==0) bl=lzrw3(comp,ch[0]-4,bm,sizeof bm); else { bl=ch[0]; memcpy(bm+18,&ch[2],4); memcpy(bm+22,comp,ch[0]-4); }
    if(rd(ch,12)<12) break; if(ch[0]<4||ch[0]-4>sizeof comp){fprintf(stderr,"bad data csize %u kind %u at block %llu sector %llu, volume %d file offset %lld\n",ch[0],ch[1],(unsigned long long)blocks,(unsigned long long)sec,cur,(long long)ftello(vf));break;}
    if(rd(comp,ch[0]-4)<ch[0]-4){ fprintf(stderr,"truncated data at block %llu\n",(unsigned long long)blocks); break; }
    if(ch[1]==2 && ch[2]==0) dl=lzrw3(comp,ch[0]-4,data,sizeof data);
    else { /* stored: no flag word, the 4 bytes read as "flag" are the first data bytes */ dl=ch[0]; memcpy(data+18,&ch[2],4); memcpy(data+22,comp,ch[0]-4); stored++; if(stored<=3) fprintf(stderr,"stored block %llu kind=%u\n",(unsigned long long)blocks,ch[1]); }
    int pc=0; for(long i=0;i<bl;i++) pc+=__builtin_popcount(bm[18+i]);
    if((uint64_t)blocks<(uint64_t)verbose) fprintf(stderr,"block %llu sector=%llu bitmap=%ld bytes, set=%d, data=%ld (expect %d) kind=%u flag=%u\n",(unsigned long long)blocks,(unsigned long long)sec,bl,pc,dl,pc*4096,ch[1],ch[2]);
    if(dl!=(long)pc*4096){ bad++; if(bad<10) fprintf(stderr,"size mismatch block %llu sector %llu: data %ld vs bitmap %d clusters\n",(unsigned long long)blocks,(unsigned long long)sec,dl,pc); }
    if(!dry && dl>0){ long avail=dl/4096; long k=0; for(long i=0;i<bl*8;i++) if((bm[18+i/8]>>(i%8)&1) && k<avail){ fseeko(out,(off_t)sec*512+(off_t)i*4096,SEEK_SET); fwrite(data+18+k*4096,1,4096,out); k++; } }
    clusters+=pc; if(sec>maxsec) maxsec=sec; blocks++;
  }
  if(out) fclose(out);
  fprintf(stderr,"blocks=%llu clusters=%llu (%.2f GB) max_sector=%llu stored_blocks=%llu problems=%llu last_volume=%d\n",(unsigned long long)blocks,(unsigned long long)clusters,clusters*4096/1e9,(unsigned long long)maxsec,(unsigned long long)stored,(unsigned long long)bad,cur);
  return bad?1:0; }

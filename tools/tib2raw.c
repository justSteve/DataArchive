// Acronis True Image .TIB (2012-era, zlib) -> raw NTFS volume image, without Acronis.
// Layout worked out from Tera1A's Archive(1).TIB: 0x20-byte header, then chunks: an 8-byte bitmap
// (one bit per 4 KiB cluster of a 256 KiB group) followed by one zlib stream holding the clusters
// present. Groups with no used cluster are omitted, so a chunk's place on the volume is not stored
// next to it. It is recovered from the volume's own NTFS $Bitmap: the k-th non-empty 64-cluster
// group of $Bitmap is the k-th chunk, and each chunk's 8-byte bitmap must equal that group.
//   pass 1:  tib2raw scan  file.tib index.bin bitmap.bin      (finds the volume and its $Bitmap)
//   pass 2:  tib2raw write file.tib index.bin bitmap.bin out.img
#define _FILE_OFFSET_BITS 64
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <zlib.h>
#define CH 262144
static FILE *f; static uint8_t ibuf[1<<20]; static size_t ilen=0, ipos=0; static uint64_t fpos=0x20;
static int fill(void){ if(ipos<ilen) return 1; ilen=fread(ibuf,1,sizeof ibuf,f); ipos=0; return ilen>0; }
// read one chunk: returns clusters decoded (>=0), -1 at end of chunk data
static long next_chunk(uint64_t *bm, uint8_t *out, uint64_t *off){
  uint8_t b[8]; *off=fpos; for(int i=0;i<8;i++){ if(!fill()) return -1; b[i]=ibuf[ipos++]; fpos++; }
  memcpy(bm,b,8);
  if(!fill()|| ibuf[ipos]!=0x78) return -1;
  z_stream z; memset(&z,0,sizeof z); if(inflateInit(&z)!=Z_OK) return -1;
  z.next_out=out; z.avail_out=CH; int r=Z_OK;
  while(r!=Z_STREAM_END){ if(!fill()){ inflateEnd(&z); return -1; }
    z.next_in=ibuf+ipos; z.avail_in=ilen-ipos; r=inflate(&z,Z_NO_FLUSH);
    size_t used=(ilen-ipos)-z.avail_in; ipos+=used; fpos+=used;
    if(r!=Z_OK && r!=Z_STREAM_END){ inflateEnd(&z); return -1; } }
  long n=z.total_out; inflateEnd(&z); return n/4096; }
int main(int argc,char**argv){
  if(argc<5){ fprintf(stderr,"usage: tib2raw scan|write file.tib index.bin bitmap.bin [out.img]\n"); return 2; }
  int writing=!strcmp(argv[1],"write"); f=fopen(argv[2],"rb"); if(!f){perror(argv[2]);return 2;} fseeko(f,0x20,SEEK_SET);
  static uint8_t out[CH];
  if(!strcmp(argv[1],"mft")){ /* tib2raw mft file.tib out.mftdump x x : every cluster starting with "FILE0", tagged (chunk, bit) */
    FILE*o=fopen(argv[3],"wb"); uint64_t n=0,bm,off,cnt=0; long c;
    while((c=next_chunk(&bm,out,&off))>=0){ long k=0; for(int i=0;i<64;i++) if(bm>>i&1){ uint8_t*q=out+k*4096; if(!memcmp(q,"FILE0",5)){ uint64_t hd[2]={n,(uint64_t)i}; fwrite(hd,8,2,o); fwrite(q,1,4096,o); cnt++; } k++; } n++; }
    fclose(o); fprintf(stderr,"chunks=%llu FILE0 clusters=%llu\n",(unsigned long long)n,(unsigned long long)cnt); return 0; }
  int mapmode=!strcmp(argv[1],"place");
  if(mapmode){ /* tib2raw place file.tib chunkmap.bin x out.img : chunkmap = u64 group per chunk (~0 = skip) */
    FILE*m=fopen(argv[3],"rb"); fseeko(m,0,SEEK_END); uint64_t nm=ftello(m)/8; fseeko(m,0,SEEK_SET); uint64_t*map=malloc(nm*8); if(fread(map,8,nm,m)!=nm) return 2; fclose(m);
    FILE*o=fopen(argv[5],"w+b"); if(!o){perror(argv[5]);return 2;} uint64_t n=0,bm,off,placed=0; long c;
    while((c=next_chunk(&bm,out,&off))>=0 && n<nm){ if(map[n]!=~0ull){ long k=0; for(int i=0;i<64;i++) if(bm>>i&1){ fseeko(o,(off_t)(map[n]*64+i)*4096,SEEK_SET); fwrite(out+k*4096,1,4096,o); k++; } placed++; } n++; }
    fclose(o); fprintf(stderr,"placed %llu of %llu chunks\n",(unsigned long long)placed,(unsigned long long)n); return 0; }
  if(!writing){
    FILE *ix=fopen(argv[3],"wb"); char mn[4096]; snprintf(mn,sizeof mn,"%s.mft",argv[4]); FILE *mftf=fopen(mn,"wb"); uint64_t n=0, vol_start=0, vol_sectors=0, bm, off; long c;
    #define NPAT 24
    uint64_t pat[NPAT]; int npat=0; uint8_t *cand=NULL; size_t need=0, got=0; int capturing=0, found=0; uint64_t found_chunk=0;
    while((c=next_chunk(&bm,out,&off))>=0){
      if(__builtin_popcountll(bm)!=c){ fprintf(stderr,"chunk %llu: bitmap says %d clusters, stream has %ld\n",(unsigned long long)n,__builtin_popcountll(bm),c); }
      if(c>0 && (bm&1) && !memcmp(out+3,"NTFS    ",8)){ uint64_t ts; memcpy(&ts,out+0x28,8);
        if(n<vol_start+16 && vol_start) {} else { fprintf(stderr,"NTFS volume at chunk %llu: %llu sectors (%.1f GB)\n",(unsigned long long)n,(unsigned long long)ts,ts*512/1e9);
          if(ts>vol_sectors && ts<(1ull<<40)){ vol_sectors=ts; vol_start=n; npat=0; found=0; capturing=0; free(cand); need=(ts/8+7)/8; cand=malloc(need+CH); got=0; } } }
      if(vol_sectors && n>=vol_start && npat<NPAT) pat[npat++]=bm;
      uint64_t rec[2]={off,bm}; fwrite(rec,8,2,ix);
      if(vol_sectors && npat==NPAT && !found){
        if(capturing){ size_t take=c*4096; memcpy(cand+got,out,take); got+=take; if(got>=need){ found=1; capturing=0; } }
        else for(long k=0;k<c;k++){ /* tolerant: the image may omit clusters NTFS counts as used (pagefile, hiberfil) */
            uint64_t w[NPAT]; memcpy(w,out+k*4096,sizeof w); int sup=1, eq=0; for(int i=0;i<NPAT;i++){ if(pat[i]&~w[i]){sup=0;break;} if(pat[i]==w[i]) eq++; }
            if(sup && eq>=NPAT-6){ capturing=1; found_chunk=n; got=(c-k)*4096; memcpy(cand,out+k*4096,got); fprintf(stderr,"$Bitmap candidate at chunk %llu cluster %ld (%d of %d leading groups identical)\n",(unsigned long long)n,k,eq,NPAT); if(got>=need){found=1;capturing=0;} break; } }
      }
      if(mftf) for(long k=0;k<c;k++){ uint8_t *q=out+k*4096; if(!memcmp(q,"FILE0",5) && memmem(q,4096,"$\0B\0i\0t\0m\0a\0p\0",14) && memmem(q,4096,"$\0B\0o\0o\0t\0",10)){ uint64_t hd[2]={n,(uint64_t)k}; fwrite(hd,8,2,mftf); fwrite(q,1,4096,mftf); fprintf(stderr,"MFT system records cluster at chunk %llu cluster %ld\n",(unsigned long long)n,k); } }
      n++; if(n%20000==0) fprintf(stderr,"  %llu chunks, %.1f GB read\n",(unsigned long long)n,fpos/1e9);
    }
    if(mftf) fclose(mftf); fclose(ix); fprintf(stderr,"chunks=%llu end_of_chunk_data_at=%llu volume_start_chunk=%llu sectors=%llu\n",(unsigned long long)n,(unsigned long long)fpos,(unsigned long long)vol_start,(unsigned long long)vol_sectors);
    if(found){ FILE*b=fopen(argv[4],"wb"); uint64_t h[2]={vol_start,vol_sectors}; fwrite(h,8,2,b); fwrite(cand,1,need,b); fclose(b); fprintf(stderr,"$Bitmap candidate captured starting in chunk %llu (%zu bytes)\n",(unsigned long long)found_chunk,need); return 0; }
    fprintf(stderr,"$Bitmap not found in the stream\n"); return 1;
  }
  // write: place each chunk using the captured $Bitmap
  FILE*b=fopen(argv[4],"rb"); uint64_t h[2]; if(!b||fread(h,8,2,b)!=2){perror(argv[4]);return 2;}
  uint64_t vol_start=h[0], clusters=h[1]/8; size_t need=(clusters+7)/8; uint8_t *B=calloc(need+16,1); if(fread(B,1,need,b)!=need){fprintf(stderr,"short bitmap\n");return 2;} fclose(b);
  uint64_t groups=(clusters+63)/64, g=0, n=0, bm, off, placed=0, mism=0; long c; int dry = argc<6; FILE*o=NULL;
  if(!dry){ o=fopen(argv[5],"w+b"); if(!o){perror(argv[5]);return 2;} }
  while((c=next_chunk(&bm,out,&off))>=0){
    if(n>=vol_start){ uint64_t w=0;
      while(g<groups){ memcpy(&w,B+g*8,8); if(w) break; g++; }
      if(g>=groups){ fprintf(stderr,"ran out of $Bitmap groups at chunk %llu (placed %llu)\n",(unsigned long long)n,(unsigned long long)placed); break; }
      if(w!=bm){ mism++; if(mism<=10) fprintf(stderr,"chunk %llu vs group %llu: chunk bitmap %016llx, $Bitmap %016llx\n",(unsigned long long)n,(unsigned long long)g,(unsigned long long)bm,(unsigned long long)w); }
      if(o){ long k=0; for(int i=0;i<64;i++) if(bm>>i&1){ fseeko(o,(off_t)(g*64+i)*4096,SEEK_SET); fwrite(out+k*4096,1,4096,o); k++; } }
      placed++; g++; }
    n++; }
  uint64_t rest=0; for(;g<groups;g++){ uint64_t w; memcpy(&w,B+g*8,8); if(w) rest++; }
  if(o){ fseeko(o,(off_t)clusters*4096-1,SEEK_SET); fputc(0,o); fclose(o); }
  fprintf(stderr,"placed=%llu chunks, bitmap mismatches=%llu, non-empty $Bitmap groups left without a chunk=%llu\n",(unsigned long long)placed,(unsigned long long)mism,(unsigned long long)rest);
  return (mism||rest)?1:0; }

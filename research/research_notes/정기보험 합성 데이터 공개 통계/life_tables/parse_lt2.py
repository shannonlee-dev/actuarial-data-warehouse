import sys,re,zipfile,glob
path=sys.argv[1]
z=zipfile.ZipFile(path)
txt=''
for n in sorted(x for x in z.namelist() if re.match(r'Contents/section\d+\.xml',x)):
    s=z.read(n).decode('utf-8')
    t=re.sub(r'<hp:p [^>]*>','\n',s); t=re.sub(r'</hp:tc>',' | \n',t); t=re.sub(r'<[^>]+>','',t)
    txt+=t
lines=txt.split('\n')
heads=[]
for i,l in enumerate(lines):
    if re.match(r'\s*\d+\.\s*완전\s*생명표,\s*\d{4}년\s*$',l.strip()) and i+1<len(lines):
        sx=lines[i+1].strip().replace('|','').strip()
        if sx in ('남녀 전체','남자','여자'): heads.append((i,sx))
def parse(start,end):
    toks=[l.replace('|','').strip() for l in lines[start:end]]
    toks=[t for t in toks if t]
    out={}
    i=0
    while i<len(toks)-7:
        a=toks[i]
        if re.fullmatch(r'\d{1,3}\+?',a) and re.fullmatch(r'[01]\.\d+',toks[i+1]) and toks[i+7]==a:
            out.setdefault(a,(toks[i+1],toks[i+6])); i+=8
        else: i+=1
    return out
res={}
for k,(i,sx) in enumerate(heads):
    end=heads[k+1][0] if k+1<len(heads) else i+4000
    res.setdefault(sx,parse(i,min(end,i+4000)))
print('#',path,{k:len(v) for k,v in res.items()},file=sys.stderr)
print('age,qx_male,qx_female,ex_male,ex_female')
for a in res.get('남자',{}):
    m=res['남자'][a]; f=res.get('여자',{}).get(a,('',''))
    print(a,m[0],f[0],m[1],f[1],sep=',')

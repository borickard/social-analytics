#!/usr/bin/env python3
"""
Analys: kopplar innehåll till engagemang för IQ:s TikTok-inlägg.

Läser iq_tiktok_data/iq_tiktok_enriched.csv och skriver:
  - en terminalsammanfattning
  - en INTERAKTIV, fristående HTML-rapport (iq_tiktok_data/iq_analys.html):
      * segment-väljare Alla / Organiskt / Boostat (filtrerar allt)
      * sorterbara kolumner (median-ER, medel-ER, visningar, n)
      * klickbara kategorier som fälls ut och visar inläggen (thumbnail +
        caption + ER + visningar), varje inlägg länkar till TikTok
      * topp/botten separat för organiskt och boostat

ENGAGEMANG (så IQ mäter): viktad engagemangsgrad, visad som procent
    ER = (likes + kommentarer*5 + delningar*10 + favoriter*5) / visningar
Riktmärken: <0,5 % svagt · 0,5–2 % normalt · 2 %+ starkt. Exakta siffror
(*_exakt) används där de finns. Median är huvudmått (robust mot virala
extremvärden). Organiskt och boostat (is_ad) skiljer sig kraftigt och bör
jämföras var för sig – därav segment-väljaren.

Kör:  python analyze.py            (använder standard-CSV:n)
      python analyze.py fil.csv    (annan CSV, t.ex. för test)
"""

import csv
import datetime
import json
import os
import statistics
import sys
from collections import Counter, defaultdict

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CSV = os.path.join(PROJECT_DIR, "iq_tiktok_data", "iq_tiktok_enriched.csv")
CSV_PATH = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CSV
OUT_HTML = os.path.join(os.path.dirname(CSV_PATH) or ".", "iq_analys.html")
# Manuella rättelser (video_id,field,value). Ligger separat från enriched.csv
# och läggs ÖVERST – så modellkörningar (reclassify m.fl.) aldrig skriver över
# dem. Skapas/uppdateras via "Ladda ner overrides.csv" i dashboarden.
OVERRIDES_PATH = os.path.join(os.path.dirname(CSV_PATH) or ".", "overrides.csv")
AVAIL_PATH = os.path.join(os.path.dirname(CSV_PATH) or ".", "availability.csv")

# Fält som går att ändra manuellt i dashboarden, med tillåtna värden. Nycklarna
# måste matcha kolumnnamnen i enriched.csv (och POSTS-fälten i JS).
EDITABLE = {
    "strategi": ["always on", "kampanj"],
    "typ": ["", "video", "bild"],
    "kategori": ["fakta", "humor", "POV", "frågor på stan", "quiz/lek",
                 "dramatiserat", "övrigt"],
    "format": ["filmat", "animerat", "skärmavbildning", "voiceover",
               "talking head", "sketch", "bildinlägg", "övrigt"],
    "budskapston": ["", "lattsamt", "blandat", "budskap"],
    "hogtid": ["", "Nyår", "Jul", "Midsommar", "Valborg", "Studenten",
               "Halloween", "Sommarlov", "Födelsedag", "Påsk", "Kräftskiva"],
    "har_hook": ["", "ja", "nej"],
}


# ----------------------------------------------------------------- inläsning ---
def num(x):
    if x is None:
        return None
    s = str(x).strip().replace(" ", "").replace(" ", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def pick(row, exact, scraped):
    return num(row.get(exact)) if num(row.get(exact)) is not None else num(row.get(scraped))


def weighted_er(row):
    views = pick(row, "visningar_exakt", "visningar")
    if not views:
        return None
    likes = pick(row, "likes_exakt", "likes") or 0
    comments = pick(row, "kommentarer_exakt", "kommentarer") or 0
    shares = pick(row, "delningar_exakt", "delningar") or 0
    saves = pick(row, "sparade_exakt", "sparade") or 0
    return (likes + comments * 5 + shares * 10 + saves * 5) / views


def is_organic(r):
    return str(r.get("is_ad", "")).strip().lower() not in ("true", "1", "ja")


def levels(vals):
    """Datadrivna nivågränser (kvartiler): (q1, median, q3). Under q1 = lågt,
    över q3 = högt, däremellan = medel. Robust för små n."""
    vals = [v for v in vals if v is not None]
    if not vals:
        return (0, 0, 0)
    if len(vals) < 4:
        m = statistics.median(vals)
        return (m, m, m)
    q1, q2, q3 = statistics.quantiles(vals, n=4)
    return (q1, q2, q3)


def pct(er):
    return f"{er * 100:.2f} %".replace(".", ",")


def parse_list(v):
    v = v or ""
    try:
        p = json.loads(v)
        return [str(x) for x in p] if isinstance(p, list) else []
    except Exception:
        return []


def load_overrides():
    """Läs overrides.csv → {video_id: {field: value}}. Tom om filen saknas."""
    ov = {}
    if os.path.exists(OVERRIDES_PATH):
        with open(OVERRIDES_PATH, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                vid = (r.get("video_id") or "").strip()
                fld = (r.get("field") or "").strip()
                if vid and fld in EDITABLE:
                    ov.setdefault(vid, {})[fld] = r.get("value", "")
    return ov


def load_video_urls():
    """Läs video_urls.csv → {video_id: url} (egna hostade videor på Vercel Blob,
    skrivs av upload_videos_blob.mjs). Tom om filen saknas → dashboarden faller
    tillbaka på TikToks inbäddning för alla."""
    vu = {}
    path = os.path.join(os.path.dirname(CSV_PATH) or ".", "video_urls.csv")
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                vid = (r.get("video_id") or "").strip()
                url = (r.get("url") or "").strip()
                if vid and url:
                    vu[vid] = url
    return vu


# Egna hostade thumbnails (Vercel Blob) – annars pekar thumb på en lokal fil som
# inte finns på Vercel och 404:ar. Skrivs av upload_videos_blob.mjs (--thumbs).
_THUMB_URLS = {}


def load_thumb_urls():
    tu = {}
    path = os.path.join(os.path.dirname(CSV_PATH) or ".", "thumb_urls.csv")
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                vid = (r.get("video_id") or "").strip()
                url = (r.get("url") or "").strip()
                if vid and url:
                    tu[vid] = url
    return tu


def load_availability():
    """Läs availability.csv → {video_id: status}. Skrivs av check_availability.py.
    Tom om filen saknas (då markeras inga inlägg som borttagna)."""
    av = {}
    if os.path.exists(AVAIL_PATH):
        with open(AVAIL_PATH, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                vid = (r.get("video_id") or "").strip()
                if vid:
                    av[vid] = (r.get("status") or "").strip()
    return av


def load(path, ov):
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    ana = []
    for r in rows:
        o = ov.get(r.get("video_id", ""))
        if o:                                  # lägg manuella rättelser överst
            for fld, val in o.items():
                r[fld] = val
        if not r.get("format"):
            continue
        er = weighted_er(r)
        if er is None:
            continue
        r["_er"] = er
        r["_views"] = pick(r, "visningar_exakt", "visningar")
        ana.append(r)
    return ana


def _pubdate(r):
    s = (r.get("publiceringsdatum", "") or "")[:10]
    try:
        return datetime.date.fromisoformat(s)
    except ValueError:
        return None


def attach_benchmarks(ana, half_window_days=45):
    """Per inlägg: jämför dess ER mot MEDIANEN för samma segment (organiskt vs
    boostat) i ett rullande fönster ±1,5 mån runt publiceringen. Sparar kvoten
    (ER/median) och periodens gränser för hover-texten i dashboarden."""
    pts = [(_pubdate(r), r["_er"], is_organic(r), r) for r in ana]
    delta = datetime.timedelta(days=half_window_days)
    for d, er, seg, r in pts:
        if d is None:
            r["_bench"] = None
            continue
        lo, hi = d - delta, d + delta
        vals = [e for (dd, e, s, _) in pts if s == seg and dd is not None and lo <= dd <= hi]
        med = statistics.median(vals) if vals else None
        r["_bench"] = (er / med) if med else None
        r["_bench_lo"] = lo.isoformat()
        r["_bench_hi"] = hi.isoformat()


# --------------------------------------------------------- server-side charts ---
def months(rows):
    m = defaultdict(list)
    for r in rows:
        d = (r.get("publiceringsdatum", "") or "")[:7]
        if len(d) == 7:
            m[d].append(r["_er"])
    return [(k, statistics.median(m[k]), len(m[k])) for k in sorted(m)]


def trend(series):
    pts = [(i, v) for i, (_, v, _) in enumerate(series)]
    n = len(pts)
    if n < 3:
        return 0.0, "för få månader för trend"
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    denom = sum((p[0] - mx) ** 2 for p in pts)
    if denom == 0:
        return 0.0, "stabilt →"
    slope = sum((p[0] - mx) * (p[1] - my) for p in pts) / denom * 100
    return slope, ("uppåt ↗" if slope > 0.03 else "nedåt ↘" if slope < -0.03 else "stabilt →")


# ---------------------------------------------------------- data för JS-appen ---
def post_json(r):
    vid = r.get("video_id", "")
    return {
        "id": vid,
        "url": r.get("url", ""),
        "gone": bool(r.get("_gone")),          # borttagen/privat på TikTok
        "thumb": _THUMB_URLS.get(vid) or r.get("thumbnail", "") or f"thumbnails/{vid}.jpg",
        "caption": (r.get("caption", "") or "")[:180],
        # hela beskrivningen (gemener) för fritextsök, kapad för att hålla nere storleken
        "sok": (r.get("caption", "") or "").lower()[:1000],
        "typ": r.get("typ", "") or "?",
        "format": r.get("format", "") or "?",
        "kategori": r.get("kategori", "") or "okänt",
        "hook_typ": r.get("hook_typ", ""),
        "har_hook": r.get("har_hook", ""),
        "har_cta": r.get("har_cta", ""),
        "budskapston": r.get("budskapston", "") or "okänt",
        "teman": parse_list(r.get("budskap_teman", "")),
        "alk": r.get("alkohol_i_bild", "") or "?",
        "alkkontext": r.get("alkohol_kontext", "") or "ingen",
        "hogtid": r.get("hogtid", ""),
        "strategi": r.get("strategi", "") or "always on",
        "organic": is_organic(r),
        "er": round(r["_er"], 6),
        "views": int(r["_views"]),
        "likes": int(pick(r, "likes_exakt", "likes") or 0),
        "kommentarer": int(pick(r, "kommentarer_exakt", "kommentarer") or 0),
        "delningar": int(pick(r, "delningar_exakt", "delningar") or 0),
        "sparade": int(pick(r, "sparade_exakt", "sparade") or 0),
        "date": (r.get("publiceringsdatum", "") or "")[:10],
        "bench": round(r["_bench"], 4) if r.get("_bench") else None,
        "bench_lo": r.get("_bench_lo", ""),
        "bench_hi": r.get("_bench_hi", ""),
    }


APP_JS = r"""
const fmtPct = e => (e*100).toFixed(2).replace('.',',')+' %';
const fmtNum = n => Math.round(n).toLocaleString('sv-SE');
// Kortform för väldigt stora tal: 276 860 300 → "276,9 m". Exakt tal visas
// vid hover (title). Under en miljon visas talet oavkortat.
function compactNum(n){
  n=Math.round(n);const a=Math.abs(n);
  const dec=x=>x.toLocaleString('sv-SE',{maximumFractionDigits:1});
  if(a>=1e9)return dec(n/1e9)+' md';
  if(a>=1e6)return dec(n/1e6)+' m';
  return fmtNum(n);
}
const esc = s => (s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const median = a => {if(!a.length)return 0;const s=[...a].sort((x,y)=>x-y);const m=s.length>>1;return s.length%2?s[m]:(s[m-1]+s[m])/2;};
const mean = a => a.length?a.reduce((x,y)=>x+y,0)/a.length:0;
const MIN_N = 3, MIN_VIEWS = 3000;
let segment = 'boost';   // boostat är default (störst volym)

// Datadrivna nivåer (kvartiler). Varje inläggs nivå bedöms mot SITT eget
// segment (organiskt mot organiskt, boostat mot boostat) eftersom de skiljer
// sig kraftigt. lågt < q1, högt > q3, annars medel.
function quantile(s,p){if(!s.length)return 0;const i=(s.length-1)*p,lo=Math.floor(i),hi=Math.ceil(i);return lo===hi?s[lo]:s[lo]+(s[hi]-s[lo])*(i-lo);}
function levelsOf(posts){const s=posts.map(p=>p.er).sort((a,b)=>a-b);return{q1:quantile(s,.25),med:quantile(s,.5),q3:quantile(s,.75)};}
const ORG_L=levelsOf(POSTS.filter(p=>p.organic)),BOOST_L=levelsOf(POSTS.filter(p=>!p.organic));
POSTS.forEach(p=>{const L=p.organic?ORG_L:BOOST_L;p.band=p.er>L.q3?'hög':(p.er<L.q1?'låg':'medel');});
const BY_ID={};POSTS.forEach(p=>BY_ID[p.id]=p);   // snabb uppslagning per video_id

// Tidsfilter: periodFrom/periodTo (ISO 'YYYY-MM-DD' eller null). Allt nedanför
// (översikt, graf, dimensioner, topplistor, sök) filtreras på publiceringsdatum.
let periodFrom=null, periodTo=null;
function inPeriod(p){const d=p.date||'';
  if(periodFrom&&(!d||d<periodFrom))return false;
  if(periodTo&&(!d||d>periodTo))return false;return true;}
function timePosts(){return POSTS.filter(inPeriod);}                 // bara tidsfilter
// Globala egenskaps-filter (t.ex. strategi='always on'): styr HELA dashboarden
// (översikt, graf, dimensioner, topplistor) – men inte sök/justering som har egna.
let gfilter={};
function gMatch(p){for(const f in gfilter){if((p[f]||'')!==gfilter[f])return false;}return true;}
function gPosts(){return timePosts().filter(gMatch);}                 // tid + globala filter
function segPosts(){return gPosts().filter(p=>segment==='alla'?true:segment==='org'?p.organic:!p.organic);}
function hookKey(p){if(p.har_hook)return p.har_hook==='ja'?'hook':'ingen hook';
  if(!p.hook_typ)return '';return p.hook_typ==='ovrigt'?'ingen/oklar hook':'hook: '+p.hook_typ;}

const DIMS = [
  {id:'strategi',label:'Strategi (kampanj / always on)',key:p=>[p.strategi],field:'strategi'},
  {id:'kategori',label:'Kategori',key:p=>[p.kategori],field:'kategori'},
  {id:'format',label:'Format',key:p=>[p.format],field:'format'},
  {id:'typ',label:'Typ (video/bild)',key:p=>[p.typ],field:'typ'},
  {id:'hook',label:'Hook',key:p=>[hookKey(p)],field:'har_hook'},
  {id:'cta',label:'Call to action',key:p=>[p.har_cta==='ja'?'CTA':'ingen CTA']},
  {id:'alk',label:'Alkohol i bild',key:p=>['alkohol: '+p.alk]},
  {id:'alkkontext',label:'Alkohol-kontext',key:p=>[p.alkkontext]},
];
if(window.HAS_TONE){
  DIMS.splice(5,0,{id:'ton',label:'Budskapston (budskap vs lättsamt)',key:p=>[p.budskapston],field:'budskapston'},
                 {id:'teman',label:'Budskap-teman',key:p=>p.teman});
}
if(window.HAS_OCCASION){
  DIMS.push({id:'hogtid',label:'Högtid / tillfälle',key:p=>p.hogtid?[p.hogtid]:[],field:'hogtid'});
}

const sortState = {};   // dimId -> {col, dir}
const openState = {};   // dimId -> Set av öppna grupper
const SEL = new Set();  // markerade inläggs-id för bulkändring
const EXP = new Set();  // inlägg med utfälld ("läs mer") beskrivning

function groups(posts, keyfn){
  const g={};
  posts.forEach(p=>keyfn(p).forEach(k=>{if(k){(g[k]=g[k]||[]).push(p);}}));
  return Object.entries(g).map(([k,ps])=>({k,n:ps.length,
      med:median(ps.map(p=>p.er)),avg:mean(ps.map(p=>p.er)),
      views:median(ps.map(p=>p.views)),
      delningar:median(ps.map(p=>p.delningar)),
      kommentarer:median(ps.map(p=>p.kommentarer)),
      likes:median(ps.map(p=>p.likes)),
      sparade:median(ps.map(p=>p.sparade)),
      posts:ps})).filter(x=>x.n>=MIN_N);
}

const COLS=[{k:'k',t:'Grupp',num:false,fmt:esc},{k:'n',t:'n',num:true,fmt:fmtNum,cls:'n'},
  {k:'share',t:'Andel',num:true,cls:'n',fmt:v=>v>0&&v<0.01?'<1 %':Math.round((v||0)*100)+' %'},
  {k:'med',t:'Median ER',num:true,fmt:fmtPct},{k:'avg',t:'Medel ER',num:true,fmt:fmtPct,muted:true},
  {k:'views',t:'Visn.',num:true,fmt:fmtNum,muted:true},
  {k:'delningar',t:'Deln.',num:true,fmt:fmtNum,muted:true},
  {k:'kommentarer',t:'Komm.',num:true,fmt:fmtNum,muted:true},
  {k:'likes',t:'Likes',num:true,fmt:fmtNum,muted:true},
  {k:'sparade',t:'Spar.',num:true,fmt:fmtNum,muted:true}];

function renderDim(dim){
  const st = sortState[dim.id] || (sortState[dim.id]={col:'med',dir:-1});
  const open = openState[dim.id] || (openState[dim.id]=new Set());
  const basePs=segPosts();
  let rows = groups(basePs, dim.key);
  const tot = rows.reduce((s,r)=>s+r.n,0)||1;     // andel av totalen (av det som visas)
  const segMed = basePs.length?median(basePs.map(p=>p.er)):0;   // för bra/dålig-färg
  rows.forEach(r=>r.share=r.n/tot);
  rows.sort((a,b)=>{const c=st.col;const va=a[c],vb=b[c];
    return (va<vb?-1:va>vb?1:0)*st.dir;});
  let h = '<table class="bt"><thead><tr>';
  COLS.forEach(c=>{const arrow=st.col===c.k?(st.dir<0?' ▾':' ▴'):'';
    h+=`<th class="${c.num?'v':''}${c.cls?' '+c.cls:''} sortable" data-dim="${dim.id}" data-col="${c.k}">${c.t}${arrow}</th>`;});
  h+='</tr></thead><tbody>';
  rows.forEach(r=>{
    const isopen=open.has(r.k);
    let cells='';
    COLS.forEach((c,i)=>{
      if(i===0){cells+=`<td>${isopen?'▾ ':'▸ '}${esc(r.k)}</td>`;return;}
      let gb='';   // bra/dålig-färg på median-ER: bara TYDLIGT över/under segmentets median (±15 %)
      if(c.k==='med'&&segMed&&r.n>=3)gb=r.med>segMed*1.15?' good':r.med<segMed*0.85?' bad':'';
      cells+=`<td class="v${c.cls?' '+c.cls:''}${c.muted?' muted':''}${gb}">${c.fmt(r[c.k])}</td>`;});
    h+=`<tr class="grow" data-dim="${dim.id}" data-k="${esc(r.k)}">${cells}</tr>`;
    if(isopen){
      const ps=[...r.posts].sort((a,b)=>b.er-a.er);
      const ids=ps.map(p=>p.id);
      const allsel=ids.every(id=>SEL.has(id));
      const sall=`<div class="selall"><label><input type="checkbox" class="selallbox" `+
        `data-ids="${esc(ids.join(','))}"${allsel?' checked':''}> Markera alla ${ps.length} i "${esc(r.k)}"</label></div>`;
      h+=`<tr class="drow"><td colspan="${COLS.length}">${sall}<div class="cards">${ps.map(p=>card(p)).join('')}</div></td></tr>`;
    }
  });
  h+='</tbody></table>';
  if(!rows.length) h='<p class="muted">För få inlägg i detta segment.</p>';
  document.getElementById('dim-'+dim.id).innerHTML=h;
}

const ICON={
 like:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.6l-1-1a5.5 5.5 0 0 0-7.8 7.8l1 1L12 21l7.8-7.6 1-1a5.5 5.5 0 0 0 0-7.8z"/></svg>',
 comment:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 9.9 9.9 0 0 1-4-.8L3 20l1-3.8A8.4 8.4 0 1 1 21 11.5z"/></svg>',
 share:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2 11 13"/><path d="M22 2 15 22l-4-9-9-4z"/></svg>',
 save:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>',
 flame:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2c1 3 3 4.6 4 6.6 1 2 1 4 0 6a5 5 0 0 1-8 0c-1-2-.5-4 1-5.6.2 1.3.8 2.1 2 2.4-.5-3 .3-5.6 1-9.4z"/></svg>',
 eye:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>',
};
const ER_FORMULA='(likes + kommentarer×5 + delningar×10 + favoriter×5) / visningar';
// ER som 0,24% – heltalet fullstort, decimalerna mindre, coral %-tecken (ErValue-stil).
function erSplit(v){const s=(Math.max(0,v)*100).toFixed(2),i=s.split('.')[0],d=s.split('.')[1];
  return `<b>${i}<span class="erd">,${d}<span class="erp">%</span></span></b>`;}
function erInner(p){return `${erSplit(p.er)}<span class="tip tip-l">Viktad ER<i>${ER_FORMULA}</i></span>`;}
// Viktad engagemangsfördelning som stapel (delningar först, samma färger överallt).
const MIX=[['delningar',10,'var(--c-shares)','Delningar'],['sparade',5,'var(--c-saves)','Sparade'],
  ['kommentarer',5,'var(--c-comments)','Kommentarer'],['likes',1,'var(--c-likes-bar)','Likes']];
function mixBar(p){
  const parts=MIX.map(([f,w,c,l])=>({c,l,v:(p[f]||0)*w,raw:p[f]||0}));
  const tot=parts.reduce((a,x)=>a+x.v,0)||1;
  const segs=parts.filter(x=>x.raw>0).map(x=>{const sh=Math.round(x.v/tot*100);
    return `<span class="mxseg" style="flex:${Math.max(x.v,1e-4)} 1 0;background:${x.c}" title="${x.l}: ${fmtNum(x.raw)} · ${sh}% av engagemanget"></span>`;}).join('');
  return `<span class="mxbar" aria-hidden="true">${segs||'<span class="mxseg" style="flex:1;background:var(--line)"></span>'}</span>`;}
const MCOL={like:'var(--c-likes-bar)',comment:'var(--c-comments)',share:'var(--c-shares)',save:'var(--c-saves)'};
function mixLegend(){return '<div class="mxlegend">'+
  MIX.map(m=>`<span class="mxlg"><span class="mxlg-dot" style="background:${m[2]}"></span>${m[3]}</span>`).join('')+
  '<span class="mxlg-note">= viktad engagemangsfördelning (stapeln under varje inlägg)</span></div>';}
function benchText(p){const r=p.bench;
  if(r==null)return null;
  if(r>=1.05){let m=(Math.round(r*10)/10).toFixed(1).replace('.',',').replace(/,0$/,'');return {t:m+'× median',c:'pos'};}
  if(r>0.95)return {t:'≈ median',c:'mid'};
  return {t:'under median',c:'neg'};}
function benchHTML(p){const b=benchText(p);if(!b)return '';
  const seg=p.organic?'organiskt':'boostat';
  const tip=`<span class="tip tip-r">Mot medianen för ${seg}<i>${esc(p.bench_lo)} – ${esc(p.bench_hi)} (±1,5 mån)</i></span>`;
  return `<span class="bench ${b.c}">${b.t}${tip}</span>`;}
function metricsHTML(p){return [['like',p.likes],['comment',p.kommentarer],['share',p.delningar],['save',p.sparade]]
  .map(([k,v])=>`<span class="m"><span class="mi" style="color:${MCOL[k]}">${ICON[k]}</span>${fmtNum(v)}</span>`).join('');}
function card(p,compact){
  const sel=SEL.has(p.id),exp=EXP.has(p.id),ovd=OV[p.id];
  const seg=p.organic?'organiskt':'boostat';
  const check=`<input type="checkbox" class="selbox" data-id="${esc(p.id)}"${sel?' checked':''} title="Markera för bulkändring">`;
  const img=`<img loading="lazy" src="${esc(p.thumb)}" alt="" onerror="this.style.visibility=&apos;hidden&apos;">`;
  // Borttagna/privata videor: visa märke, dämpa miniatyren, ingen play-knapp.
  const play=p.gone?'':'<span class="playbtn" aria-hidden="true"></span>';
  const flag=p.gone?'<span class="goneflag" title="Finns inte längre på TikTok (borttagen eller privat)">borttagen</span>':'';
  const cap=`<div class="pcc">${esc(p.caption)||'<span class="muted">(ingen beskrivning)</span>'}</div>`+
    `<button class="morebtn" data-id="${esc(p.id)}" hidden>${exp?'visa mindre':'läs mer'}</button>`;
  const foot=`<div class="foot"><div class="metaw"><span class="l1">${esc(p.typ)} · ${esc(p.kategori)}</span>`+
    `<span class="l2">${esc(p.date)} · ${seg}</span>`+
    `<span class="l3 pid" data-id="${esc(p.id)}" title="Klicka för att kopiera video-id">id ${esc(p.id)}</span></div>`+
    `<button class="editbtn" data-id="${esc(p.id)}" title="Ändra taggar">✎ ändra</button></div>`;
  if(compact){
    return `<div class="pc compact${sel?' sel':''}${exp?' expanded':''}">${check}`+
      `<a class="pcimg${p.gone?' gone':''}" href="${esc(p.url)}" data-play="${esc(p.id)}" target="_blank" rel="noopener">${img}${play}${flag}</a>`+
      `<div class="pcm"><div class="erline"><span class="er sm">${erInner(p)}</span>${benchHTML(p)}`+
      `${ovd?'<span class="ovmark">ändrad</span>':''}</div>`+
      `<div class="metrics">${metricsHTML(p)}</div>${mixBar(p)}${cap}${foot}</div></div>`;
  }
  return `<div class="pc${sel?' sel':''}${exp?' expanded':''}">${check}`+
    `<a class="pcimg${p.gone?' gone':''}" href="${esc(p.url)}" data-play="${esc(p.id)}" target="_blank" rel="noopener">${img}${play}${flag}`+
      `<div class="pcoverlay"><span class="er">${erInner(p)}</span>${benchHTML(p)}</div>`+
      `${ovd?'<span class="ovchip">ändrad</span>':''}</a>`+
    `<div class="pcm"><div class="metrics">${metricsHTML(p)}</div>${mixBar(p)}${cap}${foot}</div></div>`;
}

const METRICS={
  er:{label:'Viktad ER',get:p=>p.er,fmt:fmtPct,minv:true,both:true},
  delningar:{label:'Delningar',get:p=>p.delningar,fmt:fmtNum},
  kommentarer:{label:'Kommentarer',get:p=>p.kommentarer,fmt:fmtNum},
  likes:{label:'Likes',get:p=>p.likes,fmt:fmtNum},
  sparade:{label:'Sparningar',get:p=>p.sparade,fmt:fmtNum},
  views:{label:'Visningar',get:p=>p.views,fmt:fmtNum},
};
let rankMetric='er';
let rankDir='top';    // 'top' = Mest, 'bottom' = Svagast (bara för viktad ER)
function rankCard(p,M,i){
  return `<div class="rankitem"><div class="rankval">`+
    `<span class="rnk">#${i+1}</span>`+
    `<span class="rnkm">${M.fmt(M.get(p))} <span class="muted">${M.label.toLowerCase()}</span></span>`+
    `</div>${card(p,false)}</div>`;
}
function renderRank(){
  const M=METRICS[rankMetric];
  const best=M.both?(rankDir==='top'):true;
  const dirLbl=M.both?(best?'Högst engagemang':'Lägst engagemang'):'Mest';
  const mk=(posts)=>{let c=posts.slice();
    if(M.minv)c=c.filter(p=>p.views>=MIN_VIEWS);
    c=c.sort((a,b)=>best?M.get(b)-M.get(a):M.get(a)-M.get(b)).slice(0,10);
    return c.length?`<div class="cards ranklist">${c.map((p,i)=>rankCard(p,M,i)).join('')}</div>`:'<p class="muted">Inga inlägg.</p>';};
  const org=gPosts().filter(p=>p.organic), bo=gPosts().filter(p=>!p.organic);
  const cols=[];                              // följer segment-valet
  if(segment!=='boost')cols.push(['organiskt',org]);
  if(segment!=='org')cols.push(['boostat',bo]);
  const pills=Object.keys(METRICS).map(k=>`<button class="pill mini${k===rankMetric?' active':''}" data-metric="${k}">${METRICS[k].label}</button>`).join('');
  const dirToggle=M.both?('<span class="lbl" style="margin-left:18px">Visa</span>'+
    `<button class="pill mini${rankDir==='top'?' active':''}" data-rankdir="top">Högst engagemang</button>`+
    `<button class="pill mini${rankDir==='bottom'?' active':''}" data-rankdir="bottom">Lägst engagemang</button>`):'';
  const h=`<div class="metricbar"><span class="lbl">Sortera efter</span>${pills}${dirToggle}</div>`+
    mixLegend()+
    cols.map(c=>`<div class="ranksec"><div class="rankhead">${dirLbl} – ${c[0]}</div>${mk(c[1])}</div>`).join('');
  document.getElementById('rank').innerHTML=h;
}

// Tidsupplösning i grafen beror på vald period: ~1 mån → dag, ~3 mån → vecka,
// ~1–1,5 år → månad, längre → kvartal.
function isoWeek(ws){const d=new Date(ws+'T00:00:00Z'),dn=(d.getUTCDay()+6)%7;
  d.setUTCDate(d.getUTCDate()-dn+3);const ft=new Date(Date.UTC(d.getUTCFullYear(),0,4));
  const fn=(ft.getUTCDay()+6)%7;ft.setUTCDate(ft.getUTCDate()-fn+3);
  return 1+Math.round((d-ft)/6048e5);}
function bucketKey(d,gran){
  if(gran==='day')return [d,(+d.slice(8,10))+'/'+(+d.slice(5,7))];
  if(gran==='week'){const dt=new Date(d+'T00:00:00Z'),dow=(dt.getUTCDay()+6)%7;
    dt.setUTCDate(dt.getUTCDate()-dow);const ws=dt.toISOString().slice(0,10);
    return [ws,'v'+isoWeek(ws)];}
  if(gran==='month'){const MN=['jan','feb','mar','apr','maj','jun','jul','aug','sep','okt','nov','dec'];
    return [d.slice(0,7),MN[(+d.slice(5,7))-1]+' -'+d.slice(2,4)];}
  const y=+d.slice(0,4),q=(((+d.slice(5,7))-1)/3|0)+1;
  return [y+'-Q'+q,'Q'+q+'-'+String(y).slice(2)];
}
function timeAgg(posts,gran){
  gran=gran||'quarter';const m={};
  posts.forEach(p=>{const d=(p.date||'').slice(0,10);if(d.length<7)return;
    const kl=bucketKey(d,gran);(m[kl[0]]=m[kl[0]]||{lbl:kl[1],ers:[]}).ers.push(p.er);});
  return Object.keys(m).sort().map(k=>[m[k].lbl,median(m[k].ers),m[k].ers.length]);
}
function chartGran(){
  let from=periodFrom,to=periodTo;
  if(!from||!to){const ds=segPosts().map(p=>p.date).filter(Boolean).sort();
    from=from||ds[0];to=to||ds[ds.length-1];}
  if(!from||!to)return 'quarter';
  const span=(new Date(to)-new Date(from))/864e5;
  return span<=45?'day':span<=130?'week':span<=600?'month':'quarter';
}
const GRAN_LBL={day:'per dag',week:'per vecka',month:'per månad',quarter:'per kvartal'};
function quartersAgg(posts){return timeAgg(posts,chartGran());}
function trendOf(series){
  // Linjär regression på kvartalens median-ER (i %). Domen är RELATIV: total
  // förändring över perioden jämförs med nivån (medianen), så samma tröskel
  // funkar för både organiskt (~3-5%) och boostat (~0,2%).
  if(series.length<3)return{sl:0,total:0,verdict:'för få kvartal'};
  const pts=series.map((s,i)=>[i,s[1]*100]),n=pts.length;
  const mx=pts.reduce((a,p)=>a+p[0],0)/n,my=pts.reduce((a,p)=>a+p[1],0)/n;
  let nu=0,de=0;pts.forEach(p=>{nu+=(p[0]-mx)*(p[1]-my);de+=(p[0]-mx)**2;});
  const sl=de?nu/de:0, total=sl*(n-1), lvl=median(pts.map(p=>p[1]))||1;
  const rel=total/lvl;
  return{sl,total,verdict:rel>0.15?'uppåt ↗':rel<-0.15?'nedåt ↘':'stabilt →'};
}
function renderOverview(){
  const ps=segPosts(),n=ps.length;
  const sum=f=>ps.reduce((a,p)=>a+(p[f]||0),0);
  const sumV=sum('views'),sumL=sum('likes'),sumK=sum('kommentarer'),sumD=sum('delningar'),sumS=sum('sparade');
  const erMed=n?median(ps.map(p=>p.er)):0;
  const wSum=ps.reduce((a,p)=>a+(p.likes+p.kommentarer*5+p.delningar*10+p.sparade*5),0);
  const erSnitt=sumV?wSum/sumV:0;
  const tr=trendOf(quartersAgg(ps));
  // Stora tal i kortform; exakt tal vid hover (title).
  const big=x=>`<span title="${fmtNum(x)} exakt">${compactNum(x)}</span>`;
  const avg=x=>n?x/n:0;
  // Färgad tile: ikon+etikett, stor total, liten snitt-rad.
  const tile=(k,label,ic,total,sub)=>`<div class="kpi kpi--${k}">`+
    `<span class="kl"><span class="ki">${ic}</span>${label}</span>`+
    `<span class="kv">${total}</span>`+
    `<span class="ksub">${sub}</span></div>`;
  const host=document.getElementById('kpis');if(!host)return;
  host.innerHTML=
    `<div class="kpi kpi--er">`+
      `<span class="kl"><span class="ki">${ICON.flame}</span>Eng.rate · viktad</span>`+
      `<span class="kv">${n?fmtPct(erMed):'–'}</span>`+
      `<span class="ksub">median · snitt ${n?fmtPct(erSnitt):'–'} · ${big(n)} inlägg</span></div>`+
    tile('views','Visningar',ICON.eye,big(sumV),big(avg(sumV))+' snitt')+
    tile('likes','Likes',ICON.like,big(sumL),big(avg(sumL))+' snitt')+
    tile('comments','Kommentarer',ICON.comment,big(sumK),big(avg(sumK))+' snitt')+
    tile('shares','Delningar',ICON.share,big(sumD),big(avg(sumD))+' snitt')+
    tile('saves','Sparade',ICON.save,big(sumS),big(avg(sumS))+' snitt')+
    `<div class="kpi kpi--trend"><span class="kl">Eng.rate-trend</span>`+
      `<span class="kv trendverdict">${tr.verdict}</span>`+
      `<div class="trendmini" id="trendmini"></div></div>`;
  renderMiniChart();
}
// Förenklad trendgraf i dashboarden: samma typ av area-/linjegraf som den stora,
// men avskalad (inga axlar/etiketter), plus en rät trendlinje (linjär regression)
// som visar riktningen över tid. Följer segment- och periodvalet.
function renderMiniChart(){
  const host=document.getElementById('trendmini');if(!host)return;
  const series=timeAgg(segPosts(),chartGran());
  if(series.length<2){host.innerHTML='<div class="trendempty">för få datapunkter</div>';return;}
  const W=320,H=72,pad=5;
  const ys=series.map(s=>s[1]*100),ymax=Math.max(...ys)*1.18||1;
  const n=series.length;
  const X=i=>pad+i*(W-2*pad)/(n-1), Y=v=>H-pad-(Math.max(0,Math.min(ymax,v))/ymax)*(H-2*pad);
  const P=series.map((s,i)=>[X(i),Y(ys[i])]);
  const base=H-pad;
  const line=P.map(p=>p[0].toFixed(1)+','+p[1].toFixed(1)).join(' ');
  const area='M '+P[0][0].toFixed(1)+' '+base.toFixed(1)+' '+
    P.map(p=>'L '+p[0].toFixed(1)+' '+p[1].toFixed(1)).join(' ')+
    ' L '+P[n-1][0].toFixed(1)+' '+base.toFixed(1)+' Z';
  // Linjär regression → rät trendlinje från första till sista punkten.
  const mx=(n-1)/2, my=ys.reduce((a,b)=>a+b,0)/n;
  let nu=0,de=0;for(let i=0;i<n;i++){nu+=(i-mx)*(ys[i]-my);de+=(i-mx)**2;}
  const sl=de?nu/de:0, a0=my-sl*mx;
  const trend=X(0).toFixed(1)+','+Y(a0).toFixed(1)+' '+X(n-1).toFixed(1)+','+Y(a0+sl*(n-1)).toFixed(1);
  host.innerHTML='<svg viewBox="0 0 '+W+' '+H+'" width="100%" height="100%" preserveAspectRatio="none" style="display:block">'
    +'<defs><linearGradient id="miniarea" x1="0" y1="0" x2="0" y2="1">'
    +'<stop offset="0" stop-color="#1359c5" stop-opacity=".16"/><stop offset="1" stop-color="#1359c5" stop-opacity="0"/></linearGradient></defs>'
    +'<path d="'+area+'" fill="url(#miniarea)"/>'
    +'<polyline points="'+line+'" fill="none" stroke="rgba(36,47,85,.30)" stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round"/>'
    +'<polyline points="'+trend+'" fill="none" stroke="#1359c5" stroke-width="2.4" stroke-linecap="round"/>'
    +'</svg>';
}
// Totalt avtryck per kategori: för en vald dimension (budskapston/format/kategori)
// och ett mått (delningar/sparade/…) visas varje grupps TOTALA avtryck (stapel)
// + per inlägg + andel, plus en slutsats-rad. Svarar på "budskapstunga sprider
// så här mycket totalt, lättsamma så här" – följer segment/period/filter.
let fpDim='budskapston', fpMetric='delningar';
const FP_DIMS=[['budskapston','Budskapston'],['format','Format'],['kategori','Kategori'],['typ','Typ']];
const FP_METRICS=[['delningar','Delningar'],['sparade','Sparade'],['kommentarer','Kommentarer'],['likes','Likes'],['views','Visningar']];
function renderFootprint(){
  const host=document.getElementById('footprint');if(!host)return;
  const ps=segPosts();
  const mlabel=(FP_METRICS.find(m=>m[0]===fpMetric)||[])[1]||fpMetric;
  const g={};
  ps.forEach(p=>{const k=(p[fpDim]||'(tom)');(g[k]=g[k]||{n:0,tot:0});g[k].n++;g[k].tot+=(p[fpMetric]||0);});
  const rows=Object.entries(g).sort((a,b)=>b[1].tot-a[1].tot);
  const grand=rows.reduce((a,[,d])=>a+d.tot,0)||1;
  const max=rows.length?rows[0][1].tot:1;
  const dimPills=FP_DIMS.map(([k,l])=>`<button class="pill mini${k===fpDim?' active':''}" data-fpdim="${k}">${l}</button>`).join('');
  const mPills=FP_METRICS.map(([k,l])=>`<button class="pill mini${k===fpMetric?' active':''}" data-fpmetric="${k}">${l}</button>`).join('');
  let h=`<div class="mod-head"><h2>Totalt avtryck per kategori</h2></div>`+
    `<div class="fp-ctrls"><span class="lbl">Dimension</span>${dimPills}`+
    `<span class="lbl" style="margin-left:14px">Mått</span>${mPills}</div><div class="fp-rows">`;
  rows.forEach(([k,d])=>{
    const share=Math.round(d.tot/grand*100), per=Math.round(d.tot/d.n), w=Math.max(2,d.tot/max*100);
    h+=`<div class="fp-row"><div class="fp-name">${esc(k)}</div>`+
       `<div class="fp-barwrap"><div class="fp-bar" style="width:${w.toFixed(1)}%"></div></div>`+
       `<div class="fp-tot"><b title="${fmtNum(d.tot)} exakt">${compactNum(d.tot)}</b> <span class="muted">${share}%</span></div>`+
       `<div class="fp-per muted">${compactNum(per)} / inlägg · ${d.n} st</div></div>`;
  });
  h+='</div>';
  if(rows.length>1){
    const byPer=[...rows].sort((a,b)=>b[1].tot/b[1].n-a[1].tot/a[1].n);
    const tt=rows[0], tp=byPer[0];
    h+=`<p class="fp-take">💡 <b>${esc(tt[0])}</b> står för störst totalt avtryck `+
       `(${Math.round(tt[1].tot/grand*100)} % av ${mlabel.toLowerCase()}), medan <b>${esc(tp[0])}</b> `+
       `presterar bäst <b>per inlägg</b> (${compactNum(Math.round(tp[1].tot/tp[1].n))} / inlägg). `+
       `Båda bidrar – mixen avgör totalen.</p>`;
  }
  host.innerHTML=h;
}
// === Jämför segment: varje värde i en dimension som kort (egen benchmarking) ===
let segDim='budskapston';
function pooledEr(rows){let w=0,v=0;rows.forEach(p=>{w+=p.likes+p.kommentarer*5+p.delningar*10+p.sparade*5;v+=(p.views||0);});return v?w/v*100:0;}
function renderSegments(){
  const host=document.getElementById('segments');if(!host)return;
  const ps=segPosts(),overall=pooledEr(ps),totalN=ps.length;
  const g={};ps.forEach(p=>{const k=(p[segDim]||'(tom)');(g[k]=g[k]||[]).push(p);});
  const rows=Object.entries(g).map(([k,rs])=>{const n=rs.length,sum=f=>rs.reduce((a,p)=>a+(p[f]||0),0);
    return {k,n,er:pooledEr(rs),share:totalN?Math.round(n/totalN*100):0,
      av:{views:sum('views')/n,likes:sum('likes')/n,kommentarer:sum('kommentarer')/n,delningar:sum('delningar')/n,sparade:sum('sparade')/n},
      boostPct:n?Math.round(rs.filter(p=>!p.organic).length/n*100):0};})
    .sort((a,b)=>b.er-a.er);
  const dimPills=FP_DIMS.map(([k,l])=>`<button class="pill mini${k===segDim?' active':''}" data-segdim="${k}">${l}</button>`).join('');
  const dimLbl=((FP_DIMS.find(d=>d[0]===segDim)||[])[1]||segDim).toLowerCase();
  const mt=(k,ic,v)=>`<div class="sg-m sg-m--${k}"><span class="sg-mi">${ic}</span><span class="sg-mv">${compactNum(Math.round(v))}</span></div>`;
  const cards=rows.map(r=>{const d=overall?Math.round((r.er-overall)/overall*100):0;
    const dd=d>0?`▲ +${d}%`:d<0?`▼ ${d}%`:'≈ 0%';
    return `<div class="sg-card"><div class="sg-top"><span class="sg-name">${esc(r.k)}</span>`+
        `<span class="sg-share">${r.n} inlägg · ${r.share}%</span></div>`+
      `<div class="sg-er"><span class="sg-er-lbl">Snitt-ER · viktad</span>`+
        `<span class="sg-er-v">${fmtPct(r.er/100)}</span>`+
        `<span class="sg-er-d ${d>=0?'up':'down'}">${dd} mot helheten</span></div>`+
      `<div class="sg-metrics">`+mt('views',ICON.eye,r.av.views)+mt('likes',ICON.like,r.av.likes)+
        mt('comments',ICON.comment,r.av.kommentarer)+mt('shares',ICON.share,r.av.delningar)+
        mt('saves',ICON.save,r.av.sparade)+`</div>`+
      `<div class="sg-foot">snitt per inlägg · ${r.boostPct}% boostat</div></div>`;}).join('');
  host.innerHTML=`<div class="mod-head"><h2>Jämför segment</h2></div>`+
    `<div class="fp-ctrls"><span class="lbl">Dimension</span>${dimPills}</div>`+
    `<p class="muted modsub" style="margin:2px 0 15px">Varje ${dimLbl}-värde som kort: viktad snitt-ER mot helheten + snittsiffror per inlägg. Följer segment/period/filter.</p>`+
    `<div class="sg-grid">${cards||'<p class="muted">Inga inlägg i urvalet.</p>'}</div>`;
}
// === Graf: två lägen – Eng.rate (ER över tid) och Interaktioner (dubbelaxel) ===
let chartMode='interactions';   // 'er' | 'interactions'
let chartAgg='totalt';          // 'totalt' | 'snitt' | 'median'
let chartIndexed=false;         // relativ skala (varje linje mot sitt eget snitt=100)
let chartSel={shares:true,collects:true,comments:true,likes:true,views:true};
// Interaktionsserier – samma fasta färger som tiles/MixBar. Views = navy höger axel.
const ISERIES=[
  {k:'shares',lbl:'Delningar',col:'#fe2c55',raw:'delningar',mk:'circle'},
  {k:'collects',lbl:'Sparningar',col:'#ffc93c',raw:'sparade',mk:'square'},
  {k:'comments',lbl:'Kommentarer',col:'#5bd16b',raw:'kommentarer',mk:'triangle'},
  {k:'likes',lbl:'Gillanden',col:'#a9bfca',raw:'likes',mk:'diamond'},
];
const VSERIES={k:'views',lbl:'Visningar',col:'#242f55',raw:'views'};
// Aggregera per period: summor + medianer för varje mått (samma bucket-logik som ER).
function metricAgg(posts,gran){gran=gran||'quarter';const m={};
  posts.forEach(p=>{const d=(p.date||'').slice(0,10);if(d.length<7)return;
    const kl=bucketKey(d,gran);(m[kl[0]]=m[kl[0]]||{lbl:kl[1],rows:[]}).rows.push(p);});
  return Object.keys(m).sort().map(k=>{const rows=m[k].rows,nn=rows.length;
    const sum=f=>rows.reduce((a,p)=>a+(p[f]||0),0),med=f=>median(rows.map(p=>p[f]||0));
    return {lbl:m[k].lbl,n:nn,
      sums:{delningar:sum('delningar'),sparade:sum('sparade'),kommentarer:sum('kommentarer'),likes:sum('likes'),views:sum('views')},
      medians:{delningar:med('delningar'),sparade:med('sparade'),kommentarer:med('kommentarer'),likes:med('likes'),views:med('views')}};});}
function markerSVG(mk,x,y,col){x=+x.toFixed(1);y=+y.toFixed(1);const s='stroke="#fff" stroke-width="1.5"';
  if(mk==='square')return `<rect x="${x-3.3}" y="${y-3.3}" width="6.6" height="6.6" rx="1" fill="${col}" ${s}/>`;
  if(mk==='triangle')return `<path d="M${x} ${y-4.1} L${x+3.7} ${y+3.1} L${x-3.7} ${y+3.1} Z" fill="${col}" ${s}/>`;
  if(mk==='diamond')return `<path d="M${x} ${y-4.2} L${x+4.2} ${y} L${x} ${y+4.2} L${x-4.2} ${y} Z" fill="${col}" ${s}/>`;
  return `<circle cx="${x}" cy="${y}" r="3.5" fill="${col}" ${s}/>`;}
function renderChartCtrls(){const host=document.getElementById('chart-ctrls');if(!host)return;
  const seg=(lbl,items,attr,cur,test)=>`<div class="chart-seg"><span class="lbl">${lbl}</span>`+
    items.map(it=>`<button class="pill mini${test(it[0])?' active':''}" data-${attr}="${it[0]}">${it[1]}</button>`).join('')+'</div>';
  let h=seg('Visa',[['interactions','Interaktioner'],['er','Eng.rate']],'chartmode',0,v=>chartMode===v);
  if(chartMode==='interactions'){
    h+=seg('Mått',[['totalt','Totalt'],['snitt','Snitt/inlägg'],['median','Median/inlägg']],'chartagg',0,v=>chartAgg===v);
    h+=seg('Skala',[['abs','Absoluta tal'],['idx','Relativ skala']],'chartscale',0,v=>(v==='idx')===chartIndexed);}
  host.innerHTML=h;}
function chartLegendHTML(){return [...ISERIES,VSERIES].map(s=>{const on=chartSel[s.k];
  return `<button class="chart-leg${on?'':' off'}" data-chartseries="${s.k}"><span class="chart-leg-dot" style="background:${on?s.col:'transparent'};border-color:${s.col}"></span>${s.lbl}</button>`;}).join('');}
function renderChart(){renderChartCtrls();
  if(chartMode==='er'){document.getElementById('chart-legend').innerHTML='';renderChartER();}
  else renderChartInteractions();}
function renderChartInteractions(){
  const gran=chartGran(),lbl={alla:'alla',org:'organiskt',boost:'boostat'}[segment];
  const periods=metricAgg(segPosts(),gran);
  document.getElementById('chart-title').textContent='Interaktioner över tid ('+lbl+', '+GRAN_LBL[gran]+')';
  const lv=document.getElementById('levels');if(lv)lv.innerHTML='Vänster axel = interaktioner, höger axel = visningar.';
  document.getElementById('chart-legend').innerHTML=chartLegendHTML();
  const host=document.getElementById('chart'),note=document.getElementById('chart-note');
  if(periods.length<2){host.innerHTML='<p class="muted" style="padding:12px">För få datapunkter i perioden/segmentet.</p>';note.textContent='';return;}
  const val=(p,raw)=>chartAgg==='median'?p.medians[raw]:chartAgg==='snitt'?(p.n?p.sums[raw]/p.n:0):p.sums[raw];
  const idx=a=>{if(!chartIndexed)return a;const nn=a.filter(v=>v>0),m=nn.length?nn.reduce((s,v)=>s+v,0)/nn.length:0;return a.map(v=>m>0?v/m*100:0);};
  const active=ISERIES.filter(s=>chartSel[s.k]),showV=chartSel.views;
  const iArrs=active.map(s=>({s,a:idx(periods.map(p=>val(p,s.raw)))}));
  const vRaw=periods.map(p=>val(p,'views')),vArr=idx(vRaw);
  const W=960,H=340,pl=54,pr=(chartIndexed||!showV)?26:62,pt=28,pb=44,n=periods.length;
  const X=i=>pl+i*(W-pl-pr)/(n-1);
  let lv2=[];iArrs.forEach(o=>lv2=lv2.concat(o.a));if(chartIndexed&&showV)lv2=lv2.concat(vArr);
  const leftMax=Math.max(1,...lv2)*1.16, rightMax=Math.max(1,...vRaw)*1.16;
  const YL=v=>H-pb-(v/leftMax)*(H-pt-pb), YR=v=>H-pb-(v/rightMax)*(H-pt-pb);
  const S=5;let grid='';
  for(let i=0;i<=S;i++){const t=leftMax*i/S,y=YL(t);
    grid+=`<line x1="${pl}" y1="${y.toFixed(1)}" x2="${W-pr}" y2="${y.toFixed(1)}" stroke="#e2ddd3"/>`+
      `<text x="${pl-9}" y="${(y+3.5).toFixed(1)}" text-anchor="end" font-size="10.5" fill="#8b857a">${chartIndexed?Math.round(t):compactNum(t)}</text>`;
    if(!chartIndexed&&showV)grid+=`<text x="${W-pr+9}" y="${(y+3.5).toFixed(1)}" text-anchor="start" font-size="10.5" fill="#242f55" opacity=".7">${compactNum(rightMax*i/S)}</text>`;}
  const poly=(arr,Yf,col,dash)=>{const pts=arr.map((v,i)=>`${X(i).toFixed(1)},${Yf(v).toFixed(1)}`).join(' ');
    return `<polyline points="${pts}" fill="none" stroke="${col}" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"${dash?' stroke-dasharray="4 4"':''}/>`;};
  let lines='',marks='';
  iArrs.forEach(o=>{lines+=poly(o.a,YL,o.s.col);
    o.a.forEach((v,i)=>marks+=markerSVG(o.s.mk,X(i),YL(v),o.s.col));});
  if(showV){lines+=poly(vArr,chartIndexed?YL:YR,VSERIES.col);
    vArr.forEach((v,i)=>marks+=markerSVG('circle',X(i),(chartIndexed?YL:YR)(v),VSERIES.col));}
  const st=Math.max(1,Math.ceil(n/16));let xl='';
  for(let i=0;i<n;i+=st)xl+=`<text x="${X(i).toFixed(1)}" y="${H-pb+20}" text-anchor="middle" font-size="10.5" fill="#8b857a">${periods[i].lbl}</text>`;
  const axT=`<text x="${pl}" y="16" font-size="10.5" font-weight="700" fill="#8b857a">${chartIndexed?'Relativ skala (snitt = 100)':'Interaktioner'}</text>`+
    (!chartIndexed&&showV?`<text x="${W-pr}" y="16" text-anchor="end" font-size="10.5" font-weight="700" fill="#242f55" opacity=".7">Visningar</text>`:'');
  const half=(W-pl-pr)/(n-1)/2;
  const hits=periods.map((p,i)=>`<rect class="chit" x="${(X(i)-half).toFixed(1)}" y="${pt}" width="${(half*2).toFixed(1)}" height="${(H-pt-pb).toFixed(1)}" fill="transparent" data-pi="${i}"/>`).join('');
  window._chartHover=periods.map(p=>({lbl:p.lbl,n:p.n,rows:
    active.map(s=>({lbl:s.lbl,col:s.col,v:val(p,s.raw)})).concat(showV?[{lbl:'Visningar',col:VSERIES.col,v:val(p,'views')}]:[])}));
  host.innerHTML=`<svg viewBox="0 0 ${W} ${H}" width="100%" style="width:100%">${grid}${axT}${lines}${marks}${xl}${hits}</svg>`+
    `<div id="charttip" class="charttip" hidden></div>`;
  // Trend-not: visningar + totalt engagemang först→sist.
  const k=Math.min(3,n),f0=periods.slice(0,k),f1=periods.slice(-k);
  const vm=a=>median(a.map(p=>p.sums.views)),im=a=>median(a.map(p=>p.sums.delningar+p.sums.sparade+p.sums.kommentarer+p.sums.likes));
  const vc=vm(f0)?Math.round((vm(f1)-vm(f0))/vm(f0)*100):0, ic=im(f0)?Math.round((im(f1)-im(f0))/im(f0)*100):0;
  const dd=(c)=>c>0?`+${c} %`:`${c} %`;
  note.innerHTML=`<strong>Över perioden:</strong> visningar ${dd(vc)} och totala interaktioner ${dd(ic)} (median per ${GRAN_LBL[gran]==='per kvartal'?'kvartal':'period'}, början→slut). Peka på en period för alla siffror.`;
}
function renderChartER(){
  const gran=chartGran(),series=timeAgg(segPosts(),gran);
  const lbl={alla:'alla',org:'organiskt',boost:'boostat'}[segment];
  document.getElementById('chart-title').textContent='Engagemang över tid ('+lbl+', '+GRAN_LBL[gran]+')';
  const L=levelsOf(segPosts());
  const lv=document.getElementById('levels');
  if(lv)lv.innerHTML=`Nivåer för <b>${lbl}</b> (datadrivet, kvartiler): lågt &lt; ${fmtPct(L.q1)} · medel · högt &gt; ${fmtPct(L.q3)} — median ${fmtPct(L.med)}.`;
  const note=document.getElementById('chart-note'),host=document.getElementById('chart');
  if(series.length<2){host.innerHTML='<p class="muted" style="padding:12px">För få datapunkter i perioden/segmentet.</p>';note.textContent='';return;}
  const W=960,H=340,pl=48,pr=58,pt=26,pb=44;
  const ys=series.map(s=>s[1]*100),ymax=Math.max(...ys)*1.18||1;
  const X=i=>pl+i*(W-pl-pr)/(series.length-1),Y=v=>H-pb-(v/ymax)*(H-pt-pb),base=Y(0);
  const pctLbl=v=>v.toFixed(2).replace('.',',')+' %';
  let grid='';const ystep=ymax<=1?0.2:ymax<=2.5?0.5:ymax<=6?1:ymax<=14?2:5,ydec=ystep<1?1:0;
  for(let i=0;i*ystep<=ymax+1e-9;i++){const t=i*ystep,y=Y(t);
    grid+=`<line x1="${pl}" y1="${y.toFixed(1)}" x2="${W-pr}" y2="${y.toFixed(1)}" stroke="#e2ddd3"/>`+
      `<text x="${pl-9}" y="${(y+3.5).toFixed(1)}" text-anchor="end" font-size="10.5" fill="#8b857a">${t.toFixed(ydec).replace('.',',')} %</text>`;}
  let band='';
  if(L.q1>0&&L.q3>L.q1){const y3=Y(Math.min(L.q3*100,ymax)),y1=Y(L.q1*100);
    band=`<rect x="${pl}" y="${y3.toFixed(1)}" width="${(W-pl-pr).toFixed(1)}" height="${(y1-y3).toFixed(1)}" fill="#242f550d"/>`;}
  let medline='';
  if(L.med*100<=ymax){const ym=Y(L.med*100);
    medline=`<line x1="${pl}" y1="${ym.toFixed(1)}" x2="${W-pr}" y2="${ym.toFixed(1)}" stroke="#242f55" stroke-width="1.2" stroke-dasharray="5 4" opacity=".5"/>`+
      `<text x="${pl+6}" y="${(ym-5).toFixed(1)}" font-size="10" font-weight="600" fill="#242f55" opacity=".72">median</text>`;}
  const P=series.map((s,i)=>[X(i),Y(ys[i])]);
  const line=P.map(p=>`${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(' ');
  const area=`M ${P[0][0].toFixed(1)} ${base.toFixed(1)} `+P.map(p=>`L ${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(' ')+` L ${P[P.length-1][0].toFixed(1)} ${base.toFixed(1)} Z`;
  const dots=P.map((p,i)=>`<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="4" fill="#1359c5" stroke="#fff" stroke-width="2" style="pointer-events:none"/>`).join('');
  const hits=P.map((p,i)=>`<circle class="cdot" cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="13" fill="transparent" data-q="${series[i][0]}" data-er="${pctLbl(ys[i])}" data-n="${series[i][2]}"/>`).join('');
  const vlab=series.length<=16?P.map((p,i)=>`<text x="${p[0].toFixed(1)}" y="${(p[1]-11).toFixed(1)}" text-anchor="middle" font-size="9.5" font-weight="700" fill="#242f55">${pctLbl(ys[i])}</text>`).join(''):'';
  const st=Math.max(1,Math.ceil(series.length/16));let xl='';
  for(let i=0;i<series.length;i+=st)xl+=`<text x="${X(i).toFixed(1)}" y="${H-pb+20}" text-anchor="middle" font-size="10.5" fill="#8b857a">${series[i][0]}</text>`;
  host.innerHTML=`<svg viewBox="0 0 ${W} ${H}" width="100%" style="width:100%">`+
    `<defs><linearGradient id="iqarea" x1="0" y1="0" x2="0" y2="1">`+
    `<stop offset="0" stop-color="#1359c5" stop-opacity=".22"/><stop offset="1" stop-color="#1359c5" stop-opacity="0"/></linearGradient></defs>`+
    `${grid}${band}${medline}<path d="${area}" fill="url(#iqarea)"/>`+
    `<polyline points="${line}" fill="none" stroke="#1359c5" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>`+
    `${dots}${vlab}${xl}${hits}</svg><div id="charttip" class="charttip" hidden></div>`;
  const tr=trendOf(series);
  const k=Math.min(3,series.length);
  const early=median(series.slice(0,k).map(s=>s[1]*100)),recent=median(series.slice(-k).map(s=>s[1]*100));
  const chg=early?Math.round((recent-early)/early*100):0;
  const dir=chg<0?`ungefär ${Math.abs(chg)} % lägre`:chg>0?`ungefär ${chg} % högre`:'på ungefär samma nivå';
  note.innerHTML=`<strong>Trend: ${tr.verdict}</strong> Engagemanget har gått från ${pctLbl(early)} i början av perioden till ${pctLbl(recent)} i slutet – ${dir}. Håll muspekaren på en punkt för eng.rate och antal inlägg.`;
}
function renderOverridden(){
  const el=document.getElementById('overridden');if(!el)return;
  // Visa bara riktiga taggrättelser – hoppa över rena strategi-ändringar
  // (kampanj-taggning) så listan inte blir jättelång.
  const items=Object.keys(OV).map(id=>({p:POSTS.find(x=>x.id===id),
      ch:Object.entries(OV[id]).filter(e=>e[0]!=='strategi')}))
    .filter(o=>o.p&&o.ch.length);
  const head=document.getElementById('ovhead');
  if(head)head.textContent='Manuellt ändrade ('+items.length+')';
  if(!items.length){el.innerHTML='<p class="muted">Inga manuella taggrättelser än (kampanj-taggning räknas inte här).</p>';return;}
  el.innerHTML='<div class="cards col">'+items.map(o=>{
    const ch=o.ch.map(e=>`${esc(e[0])} → <b>${esc(e[1]||'(tom)')}</b>`).join(' · ');
    return `<div class="ovitem">${card(o.p,true)}<div class="ovchg">Ändrat: ${ch}</div></div>`;
  }).join('')+'</div>';
}
// Sök-filter: fritextsök + ett filter per taggfält + justerad/ej. __all__ = alla.
let searchFilters={};   // {fält: värde}  (frånvarande = inget filter)
let searchAdj='all';    // 'all' | 'adj' | 'unadj'
function buildSearchFilters(){
  const host=document.getElementById('searchfilters');if(!host)return;
  let h='<span class="lbl">Filter</span>'+
    '<select class="sfilter" data-f="__adj__">'+
      '<option value="all">Justerade: alla</option>'+
      '<option value="adj">Bara justerade</option>'+
      '<option value="unadj">Bara ej justerade</option></select>';
  for(const f in window.EDITABLE){
    const opts=['<option value="__all__">'+esc(f)+': alla</option>'].concat(
      window.EDITABLE[f].map(v=>`<option value="${esc(v)}">${esc(f)}: ${esc(v||'(tom)')}</option>`)).join('');
    h+=`<select class="sfilter" data-f="${esc(f)}">${opts}</select>`;
  }
  host.innerHTML=h;
}
// Globala filter-raden (styr hela dashboarden). Ett urval per redigerbart fält.
function buildGlobalFilters(){
  const host=document.getElementById('gfilters');if(!host)return;
  host.innerHTML=Object.keys(window.EDITABLE).map(f=>{
    const opts=['<option value="__all__">'+esc(f)+': alla</option>'].concat(
      window.EDITABLE[f].filter(v=>v!=='').map(v=>`<option value="${esc(v)}">${esc(f)}: ${esc(v)}</option>`)).join('');
    return `<select class="gfilter" data-f="${esc(f)}">${opts}</select>`;
  }).join('');
  applyGlobalFilterUI();
}
// Spegla gfilter-tillståndet i kontrollerna + visa/dölj "Rensa filter".
function applyGlobalFilterUI(){
  document.querySelectorAll('.gfilter').forEach(sel=>{
    const f=sel.dataset.f;sel.value=(f in gfilter)?gfilter[f]:'__all__';
    sel.classList.toggle('on',f in gfilter);});
  const c=document.getElementById('gclear');if(c)c.hidden=Object.keys(gfilter).length===0;
}
function renderSearch(){
  const box=document.getElementById('searchbox');if(!box)return;
  const q=(box.value||'').trim().toLowerCase();
  const info=document.getElementById('searchinfo'),res=document.getElementById('searchres');
  const fkeys=Object.keys(searchFilters);
  const hasFilter=fkeys.length>0||searchAdj!=='all';
  if(!q&&!hasFilter){info.innerHTML='<span class="muted">Skriv ett nyckelord eller välj ett filter.</span>';res.innerHTML='';return;}
  if(q&&q.length<2&&!hasFilter){info.textContent='Skriv minst två tecken.';res.innerHTML='';return;}
  let hits=timePosts();
  if(q.length>=2)hits=hits.filter(p=>(p.sok||'').includes(q)||p.id.indexOf(q)>=0);
  fkeys.forEach(f=>{const v=searchFilters[f];hits=hits.filter(p=>(p[f]||'')===v);});
  if(searchAdj==='adj')hits=hits.filter(p=>OV[p.id]);
  else if(searchAdj==='unadj')hits=hits.filter(p=>!OV[p.id]);
  const how=q.length>=2?` som matchar ”${esc(q)}”`:'';
  info.innerHTML=`<b>${hits.length}</b> inlägg${how}${hasFilter?' med valda filter':''}.`;
  if(!hits.length){res.innerHTML='';return;}
  const ids=hits.map(p=>p.id),allsel=ids.every(id=>SEL.has(id));
  const sall=`<div class="selall"><label><input type="checkbox" class="selallbox" `+
    `data-ids="${esc(ids.join(','))}"${allsel?' checked':''}> Markera alla ${hits.length} träffarna</label></div>`;
  res.innerHTML=sall+mixLegend()+`<div class="cards">${hits.map(p=>card(p)).join('')}</div>`;
  requestAnimationFrame(refreshMore);
}
// Visa "läs mer" bara på kort vars beskrivning faktiskt är klippt (>3 rader).
// Kräver layout, så körs efter att korten ritats (och när bredd/kolumner ändras).
function refreshMore(){
  document.querySelectorAll('.pc').forEach(pc=>{
    const btn=pc.querySelector('.morebtn'),cc=pc.querySelector('.pcc');
    if(!btn||!cc)return;
    const id=btn.dataset.id;
    if(EXP.has(id)){btn.hidden=false;btn.textContent='visa mindre';return;}
    const clipped=cc.scrollHeight-cc.clientHeight>2;   // 0 utan layout (t.ex. i test)
    btn.hidden=!clipped;if(clipped)btn.textContent='läs mer';
  });
}
function renderAll(){renderOverview();renderChart();renderFootprint();renderSegments();DIMS.forEach(renderDim);renderRank();renderSearch();
  requestAnimationFrame(refreshMore);}

/* ---- Manuella rättelser (overrides) -------------------------------------
   OV = {video_id:{field:value}}. Seedas från overrides.csv (bakat i POSTS av
   analyze + speglat i window.OVERRIDES) samt localStorage (osparade ändringar).
   enriched.csv rörs aldrig. "Ladda ner overrides.csv" exporterar hela OV. */
const AUTOSAVE=location.protocol.indexOf('http')===0;  // serverad → spara direkt
const LS_KEY='iq_overrides_'+POSTS.length;
function loadLS(){try{return JSON.parse(localStorage.getItem(LS_KEY)||'{}')||{};}catch(e){return{};}}
function saveLS(){try{localStorage.setItem(LS_KEY,JSON.stringify(OV));}catch(e){}}
let OV={};
(function(){const disk=window.OVERRIDES||{},ls=loadLS();
  for(const v in disk)OV[v]=Object.assign({},disk[v]);
  for(const v in ls)OV[v]=Object.assign(OV[v]||{},ls[v]);})();
function applyOv(){POSTS.forEach(p=>{const o=OV[p.id];if(o)for(const f in o)p[f]=o[f];});}
applyOv();

/* ---- Bulkmarkering & bulkändring ---------------------------------------
   SEL = markerade inläggs-id. Kryssrutor på varje kort + "markera alla" per
   grupp. När minst ett är markerat visas bulkfältet (döljer ovbar): välj fält
   + värde och applicera på alla markerade på en gång. Sparas som vanliga
   overrides (KV i molnet). */
let bulkField='har_hook';
let bulkVal=null;        // förvalt värde (den tagg man hoppat in i)
let bulkManual=false;    // true när man själv ändrat fält/värde → sluta förvälja
// Vilket redigerbart fält hör en kryssruta till? (dvs vilken dimension man står
// i.) Används för att förvälja rätt fält i bulkraden när man börjar markera.
function ctxField(el){
  const host=el.closest&&el.closest('[id^="dim-"]');
  if(!host)return null;
  const d=DIMS.find(x=>'dim-'+x.id===host.id);
  return d&&d.field&&window.EDITABLE[d.field]?d.field:null;
}
// Postens värde för fältet, om det är ett giltigt alternativ (annars null).
function postFieldVal(id,field){const p=POSTS.find(x=>x.id===id);
  if(!p)return null;const v=p[field];
  return (window.EDITABLE[field]||[]).includes(v)?v:null;}
// Förvälj fält + värde efter den dimension/tagg man markerar i (om inte man
// själv redan ändrat bulkraden).
function autoPick(ctx,id){if(!ctx||bulkManual)return;bulkField=ctx;bulkVal=postFieldVal(id,ctx);}
function reflectSel(){                       // spegla SEL till alla kryssrutor + kort utan full omritning
  document.querySelectorAll('.selbox').forEach(cb=>{
    const on=SEL.has(cb.dataset.id);cb.checked=on;
    const pc=cb.closest('.pc');if(pc)pc.classList.toggle('sel',on);});
  document.querySelectorAll('.selallbox').forEach(cb=>{
    const ids=(cb.dataset.ids||'').split(',').filter(Boolean);
    cb.checked=ids.length>0&&ids.every(id=>SEL.has(id));});
}
function toggleSel(id,on,ctx){
  on?SEL.add(id):SEL.delete(id);
  if(on)autoPick(ctx,id);
  reflectSel();updateBulkBar();}
function toggleSelAll(ids,on,ctx){
  ids.forEach(id=>on?SEL.add(id):SEL.delete(id));
  if(on&&ids.length)autoPick(ctx,ids[0]);
  reflectSel();updateBulkBar();}
function bulkValueOptions(){
  return (window.EDITABLE[bulkField]||[]).map(v=>`<option value="${esc(v)}"${v===bulkVal?' selected':''}>${esc(v||'(tom)')}</option>`).join('');}
function updateBulkBar(){
  const bar=document.getElementById('bulkbar'),ov=document.getElementById('ovbar');
  if(!bar)return;
  if(!SEL.size){bar.hidden=true;if(ov)ov.hidden=false;bulkManual=false;bulkVal=null;return;}
  if(ov)ov.hidden=true;bar.hidden=false;
  const fopts=Object.keys(window.EDITABLE).map(f=>`<option value="${esc(f)}"${f===bulkField?' selected':''}>${esc(f)}</option>`).join('');
  bar.innerHTML=`<span><b>${SEL.size}</b> markerade</span><span class="sep">·</span>`+
    `<span>sätt</span><select id="bulkField">${fopts}</select>`+
    `<span>till</span><select id="bulkValue">${bulkValueOptions()}</select>`+
    `<button class="pill dark" data-act="bulkapply">Applicera på ${SEL.size}</button>`+
    `<button class="pill" data-act="bulkclear">Avmarkera</button>`;
}
function applyBulk(){
  const vsel=document.getElementById('bulkValue');if(!vsel)return;
  const v=vsel.value;let n=0;const changes=[];
  SEL.forEach(id=>{const p=POSTS.find(x=>x.id===id);if(!p)return;
    if(v!==(p[bulkField]||'')){OV[id]=OV[id]||{};OV[id][bulkField]=v;changes.push({id,field:bulkField,value:v});n++;}});
  saveLS();applyOv();pushDeltas(changes);
  SEL.clear();updateOvBar();renderAll();updateBulkBar();
  if(!AUTOSAVE&&n)toast(`${n} inlägg ändrade – ladda ner för att spara`);
}
function clearSel(){SEL.clear();reflectSel();updateBulkBar();}

let editId=null;
function openEditor(id){editId=id;const p=POSTS.find(x=>x.id===id);if(!p)return;
  document.getElementById('edCap').textContent=(p.caption||id).slice(0,90);
  const box=document.getElementById('edFields');box.innerHTML='';
  for(const f in window.EDITABLE){const cur=p[f]||'';
    const opts=window.EDITABLE[f].map(v=>`<option value="${esc(v)}"${v===cur?' selected':''}>${esc(v||'(tom)')}</option>`).join('');
    box.insertAdjacentHTML('beforeend',`<div><label>${f}</label><select data-f="${f}">${opts}</select></div>`);}
  document.getElementById('editor').hidden=false;}
function closeEditor(){document.getElementById('editor').hidden=true;editId=null;}
function saveEditor(){const p=POSTS.find(x=>x.id===editId);if(!p){closeEditor();return;}
  const changes=[];
  document.querySelectorAll('#edFields select').forEach(sel=>{const f=sel.dataset.f,v=sel.value;
    if(v!==(p[f]||'')){OV[editId]=OV[editId]||{};OV[editId][f]=v;changes.push({id:editId,field:f,value:v});}});
  saveLS();applyOv();pushDeltas(changes);updateOvBar();closeEditor();renderAll();}

/* ---- Justeringsflöde: gå igenom inläggen ett i taget och rätta taggar ---- */
// Stabil nyckel (oberoende av antal inlägg) så granskad-läget ÖVERLEVER att nya
// inlägg scrapeas in – då förblir de gamla granskade och bara de nya blir kvar.
const REV_KEY='iq_reviewed';
function loadRev(){try{
  let raw=localStorage.getItem(REV_KEY);
  if(raw===null){                                   // engångsmigrering från äldre antals-beroende nycklar
    let best=null,bestn=-1;
    for(let i=0;i<localStorage.length;i++){const k=localStorage.key(i);
      if(k&&k.indexOf('iq_reviewed_')===0){try{const a=JSON.parse(localStorage.getItem(k)||'[]');
        if(a.length>bestn){bestn=a.length;best=localStorage.getItem(k);}}catch(e){}}}
    if(best!==null){localStorage.setItem(REV_KEY,best);raw=best;}
  }
  return new Set(JSON.parse(raw||'[]'));
}catch(e){return new Set();}}
let reviewed=loadRev();
function saveRev(){try{localStorage.setItem(REV_KEY,JSON.stringify([...reviewed]));}catch(e){}}
// Packa granskade-setet som en bitmask (1 bit per inlägg i POSTS-ordning) och
// base64url-koda – kort nog att ligga i URL:en även med hundratals granskade.
function encodeRev(){
  if(!reviewed.size)return '';
  const by=new Uint8Array((POSTS.length+7)>>3);
  POSTS.forEach((p,i)=>{if(reviewed.has(p.id))by[i>>3]|=1<<(i&7);});
  let s='';for(let i=0;i<by.length;i++)s+=String.fromCharCode(by[i]);
  try{return btoa(s).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');}catch(e){return '';}}
function decodeRev(code){
  try{const s=atob(code.replace(/-/g,'+').replace(/_/g,'/'));
    POSTS.forEach((p,i)=>{if((s.charCodeAt(i>>3)||0)&(1<<(i&7)))reviewed.add(p.id);});}catch(e){}}
let flowStatus='all', flowField='', flowVal='', flowQuery='', flowHide=false, flowList=[], flowIdx=0;
// Inlägget man jobbar med just nu "nålas fast" så det inte filtreras bort mitt
// i en redigering (t.ex. när "Ej justerade" eller "dölj granskade" är på).
let flowFocusId=null;
const HOOK_HINT='Hook (vår definition): en direkt fråga i början ("Har du testat att…?"), eller något som sticker ut och får en att reagera – ibland ett kort klipp från längre fram i videon som lyfts först för att man ska vilja se mer.';
function buildFlowList(){
  let ps=POSTS.slice();
  if(flowStatus==='adj')ps=ps.filter(p=>OV[p.id]);
  else if(flowStatus==='unadj')ps=ps.filter(p=>!OV[p.id]);
  if(flowField&&flowVal!=='')ps=ps.filter(p=>(p[flowField]||'')===flowVal);
  const q=flowQuery.trim().toLowerCase();
  if(q)ps=ps.filter(p=>(p.sok||'').includes(q)||p.id.indexOf(q)>=0);
  if(flowHide)ps=ps.filter(p=>!reviewed.has(p.id));
  // Behåll det fastnålade inlägget även om det inte längre matchar filtret.
  if(flowFocusId&&BY_ID[flowFocusId]&&!ps.some(p=>p.id===flowFocusId))ps.push(BY_ID[flowFocusId]);
  ps.sort((a,b)=>(b.date||'').localeCompare(a.date||''));
  flowList=ps.map(p=>p.id);
  const fi=flowFocusId?flowList.indexOf(flowFocusId):-1;
  if(fi>=0)flowIdx=fi; else if(flowIdx>=flowList.length)flowIdx=Math.max(0,flowList.length-1);
}
function flowFieldsHTML(p){
  return Object.keys(window.EDITABLE).map(f=>{const cur=p[f]||'';
    const opts=window.EDITABLE[f].map(v=>`<option value="${esc(v)}"${v===cur?' selected':''}>${esc(v||'(tom)')}</option>`).join('');
    const hint=f==='har_hook'?` <span class="fhint" title="${esc(HOOK_HINT)}">?</span>`:'';
    return `<div class="ffield"><label>${f}${hint}</label><select class="flowsel" data-f="${f}" data-id="${esc(p.id)}">${opts}</select></div>`;
  }).join('');
}
function renderFlow(){
  const host=document.getElementById('flow');if(!host)return;
  buildFlowList();const total=flowList.length;
  if(!total){host.innerHTML='<p class="muted" style="padding:16px 0">Inga inlägg matchar filtret. 🎉</p>';flowFocusId=null;return;}
  if(flowIdx>=total)flowIdx=total-1;
  flowFocusId=flowList[flowIdx];        // det som visas nu är i fokus (nålas fast)
  const p=POSTS.find(x=>x.id===flowFocusId);if(!p){host.innerHTML='';return;}
  const adj=OV[p.id],rev=reviewed.has(p.id),seg=p.organic?'organiskt':'boostat',bench=benchText(p);
  host.innerHTML=
    `<div class="flowhead"><span>Inlägg <b>${flowIdx+1}</b> av <b>${total}</b></span>`+
    `<span class="dot">·</span><span><b>${reviewed.size}</b> granskade totalt</span>`+
    (adj?'<span class="flowbadge adj">justerad</span>':'')+
    (rev?'<span class="flowbadge rev">granskad ✓</span>':'')+'</div>'+
    `<div class="flowcard">`+
      `<a class="flowimg${p.gone?' gone':''}" href="${esc(p.url)}" data-play="${esc(p.id)}" target="_blank" rel="noopener"><img loading="lazy" src="${esc(p.thumb)}" alt="" onerror="this.style.visibility=&apos;hidden&apos;">`+
        (p.gone?'<span class="goneflag" title="Finns inte längre på TikTok">borttagen</span>':'<span class="playbtn" aria-hidden="true"></span>')+
        `<span class="er"><b>${fmtPct(p.er)}</b></span>`+(bench?`<span class="bench ${bench.c}">${bench.t}</span>`:'')+`</a>`+
      `<div class="flowbody">`+
        `<div class="flowmeta">${esc(p.typ)} · ${esc(p.kategori)} · ${esc(p.date)} · ${seg} · `+
          `<a href="${esc(p.url)}" target="_blank" rel="noopener">öppna på TikTok ↗</a> · `+
          `<span class="pid" data-id="${esc(p.id)}" title="Klicka för att kopiera video-id">id ${esc(p.id)}</span></div>`+
        `<div class="flowmetrics metrics">${metricsHTML(p)}</div>`+
        `<div class="flowcap">${esc(p.caption)||'<span class="muted">(ingen beskrivning)</span>'}</div>`+
        `<div class="flowfields">${flowFieldsHTML(p)}</div>`+
        `<p class="flowhook">${esc(HOOK_HINT)}</p>`+
      `</div></div>`+
    `<div class="flowactions">`+
      `<button class="pill" data-flow="prev"${flowIdx<=0?' disabled':''}>← Föregående</button>`+
      `<button class="pill" data-flow="skip">Hoppa över →</button>`+
      `<button class="pill dark" data-flow="done">Granskad ✓ → nästa</button></div>`;
}
function flowSet(id,field,value){const p=POSTS.find(x=>x.id===id);if(!p||value===(p[field]||''))return;
  OV[id]=OV[id]||{};OV[id][field]=value;saveLS();applyOv();pushDeltas([{id,field,value}]);
  updateOvBar();renderAll();renderFlow();}
function flowAct(act){
  if(!flowList.length)return;const id=flowList[flowIdx];
  flowFocusId=null;                       // släpp pinnen – nu får posten filtreras bort
  if(act==='prev'){if(flowIdx>0)flowIdx--;renderFlow();return;}
  if(act==='done'&&id){reviewed.add(id);saveRev();syncURL();
    if(flowHide){renderFlow();return;}}            // rebuild drops den → nästa glider in
  if(flowIdx<flowList.length-1)flowIdx++;
  renderFlow();}
function populateFlowFilters(){
  const fs=document.getElementById('ffield');if(fs)fs.innerHTML='<option value="">(alla fält)</option>'+
    Object.keys(window.EDITABLE).map(f=>`<option value="${f}">${f}</option>`).join('');
  updateFlowValFilter();}
function updateFlowValFilter(){const vs=document.getElementById('fval');if(!vs)return;
  if(!flowField){vs.innerHTML='<option value="">–</option>';vs.disabled=true;return;}
  vs.disabled=false;vs.innerHTML='<option value="">(alla värden)</option>'+
    (window.EDITABLE[flowField]||[]).map(v=>`<option value="${esc(v)}">${esc(v||'(tom)')}</option>`).join('');}
// Speglar justeringsflödets filter-tillstånd ut i kontrollerna (efter att de fyllts).
function applyFlowUI(){
  document.querySelectorAll('.pill[data-fstatus]').forEach(x=>x.classList.toggle('active',x.dataset.fstatus===flowStatus));
  const ff=document.getElementById('ffield');if(ff)ff.value=flowField;
  updateFlowValFilter();
  const fv=document.getElementById('fval');if(fv)fv.value=flowVal;
  const fh=document.getElementById('fhide');if(fh)fh.checked=flowHide;
  const fsq=document.getElementById('fsearch');if(fsq)fsq.value=flowQuery;}
function showTab(name){
  document.querySelectorAll('.tabpanel').forEach(p=>{p.hidden=(p.dataset.tab!==name);});
  document.querySelectorAll('.tab').forEach(b=>b.classList.toggle('active',b.dataset.tab===name));
  try{localStorage.setItem('iq_tab',name);}catch(e){}
  if(name==='justering')renderFlow();
  if(name==='sok'){const sb=document.getElementById('searchbox');if(sb)setTimeout(()=>sb.focus(),30);}
  if(typeof syncURL==='function')syncURL();
  requestAnimationFrame(refreshMore);}
const OV_ENDPOINT='/api/overrides';
// Spara bara de ÄNDRADE fälten (deltas) till den delade databasen – aldrig hela
// blobben. Då kan två personer spara samtidigt utan att skriva över varandra.
function pushDeltas(changes,quiet){
  if(!AUTOSAVE||!changes||!changes.length)return;
  fetch(OV_ENDPOINT,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({deltas:changes})})
    .then(r=>r.ok?r.json():Promise.reject())
    .then(()=>{if(!quiet)toast('sparat ✓ – synkat till alla');})
    .catch(()=>{if(!quiet)toast('kunde inte spara – kontrollera anslutningen');});}
function exportCsv(){let rows=[['video_id','field','value']];
  for(const v in OV)for(const f in OV[v])rows.push([v,f,OV[v][f]]);
  const csv=rows.map(r=>r.map(c=>'"'+String(c).replace(/"/g,'""')+'"').join(',')).join('\n');
  const blob=new Blob(['﻿'+csv],{type:'text/csv'}),url=URL.createObjectURL(blob),a=document.createElement('a');
  a.href=url;a.download='overrides.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
function clearLocal(){if(!confirm('Rensa lokala (osparade) ändringar? Redan sparade i overrides.csv finns kvar efter att du kört analyze.py igen.'))return;
  try{localStorage.removeItem(LS_KEY);}catch(e){}location.reload();}
// Liten självslocknande notis (i stället för en permanent bar) – ändringar
// sparas ändå automatiskt till den delade databasen.
function toast(msg){const t=document.getElementById('toast');if(!t)return;
  t.textContent=msg;t.classList.add('show');
  clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('show'),1900);}
function updateOvBar(){const b=document.getElementById('ovbar');if(!b)return;const n=Object.keys(OV).length;
  if(AUTOSAVE){
    // I molnet sparas allt automatiskt till den delade databasen – inga filer.
    b.hidden=true;b.innerHTML='';
  }else{
    b.hidden=false;
    b.innerHTML=`<span><b>${n}</b> inlägg med manuella ändringar</span>`+
      `<button class="pill dark" data-act="dl">⬇ Ladda ner overrides.csv</button>`+
      `<button class="pill" data-act="clr">Rensa lokala</button>`+
      `<span class="muted">Spara filen i iq_tiktok_data/ och kör <b>analyze.py</b> igen. `+
      `(Tips: kör <b>serve.py</b> så sparas ändringar automatiskt.)</span>`;}}

// Spela upp videon direkt på sidan i en lightbox via TikToks officiella
// inbäddade spelare. Inget API-nyckel behövs – spelaren laddas i en iframe
// i tittarens egen webbläsare. Öppna-på-TikTok finns alltid som reserv.
let _lbId=null;   // vilken video som visas i lightboxen just nu
// Granskningsläge i lightboxen: en navigeringslista (lbNav) att bläddra i, och
// ändringar som INTE sparas förrän man väljer "Granskad" (lbPending).
let lbNav=[], lbIdx=0, lbPending={};
function lbHasPending(){return Object.keys(lbPending).length>0;}
function lbUnavailable(p){
  const thumb=(p&&p.thumb)?'<img src="'+esc(p.thumb)+'" alt="" onerror="this.style.visibility=&apos;hidden&apos;">':'';
  document.getElementById('lbFrame').innerHTML=
    '<div class="lb-gone">'+thumb+
    '<div class="lb-gone-msg"><strong>Videon är inte tillgänglig</strong>'+
    '<p>Den har tagits bort eller gjorts privat på TikTok. Siffrorna och '+
    'miniatyren finns kvar i dashboarden.</p></div></div>';
}
// Foto-/karusellinlägg går inte att bädda in i videospelaren (ger "Player
// authentication failed"). Visa miniatyren + länk till TikTok i stället.
function lbPhoto(p){
  const thumb=(p&&p.thumb)?'<img src="'+esc(p.thumb)+'" alt="" onerror="this.style.visibility=&apos;hidden&apos;">':'';
  document.getElementById('lbFrame').innerHTML=
    '<div class="lb-photo">'+thumb+
    '<div class="lb-photo-msg"><strong>Bildinlägg</strong>'+
    '<p>Karusellinlägg (bilder) kan inte spelas upp här – öppna på TikTok för att se alla bilderna.</p></div></div>';
}
// Försök slå på ljudet i spelaren (webbläsare startar autoplay ljudlöst; vi
// skickar unMute direkt efter att användaren själv öppnat rutan, vilket oftast
// släpps igenom). Flera format/försök eftersom spelarens API inte är dokumenterat.
function lbUnmute(){
  const f=document.querySelector('#lbFrame iframe');if(!f||!f.contentWindow)return;
  const w=f.contentWindow;
  ['unMute','unmute'].forEach(t=>{
    try{w.postMessage(JSON.stringify({type:t,'x-tiktok-player':true}),'*');}catch(e){}
    try{w.postMessage({type:t,'x-tiktok-player':true},'*');}catch(e){}
  });
}
// Rita redigeringspanelen (fält + navigering). Fälten speglar ev. osparade
// ändringar (lbPending) ovanpå inläggets nuvarande värden.
function lbRenderEdit(p){
  const ed=document.getElementById('lbEdit');if(!ed)return;
  if(!p){ed.innerHTML='';ed.hidden=true;return;}
  const many=lbNav.length>1;
  const pos=many?`<div class="lb-pos">Inlägg <b>${lbIdx+1}</b> av <b>${lbNav.length}</b>`+
    (reviewed.has(p.id)?' · <span class="flowbadge rev">granskad ✓</span>':'')+'</div>':'';
  const fields=Object.keys(window.EDITABLE).map(f=>{
    const cur=(f in lbPending)?lbPending[f]:(p[f]||'');
    const opts=window.EDITABLE[f].map(v=>`<option value="${esc(v)}"${v===cur?' selected':''}>${esc(v||'(tom)')}</option>`).join('');
    const hint=f==='har_hook'?` <span class="fhint" title="${esc(HOOK_HINT)}">?</span>`:'';
    return `<div class="ffield${(f in lbPending)?' changed':''}"><label>${esc(f)}${hint}</label>`+
      `<select class="lbsel" data-f="${esc(f)}">${opts}</select></div>`;
  }).join('');
  const actions=many?
    `<button class="pill" data-lb="prev"${lbIdx<=0?' disabled':''}>← Tillbaka</button>`+
    `<div class="lb-actions-right">`+
      `<button class="pill" data-lb="skip">Hoppa över →</button>`+
      `<button class="pill dark" data-lb="done">Granskad ✓</button></div>`:
    `<button class="pill dark" data-lb="save"${lbHasPending()?'':' disabled'}>Spara ändringar</button>`;
  ed.innerHTML='<div class="lb-scroll">'+pos+
    '<div class="lb-cap" title="'+esc(p.caption||'')+'">'+(esc(p.caption)||'<span class="muted">(ingen beskrivning)</span>')+'</div>'+
    '<div class="lb-fields">'+fields+'</div></div>'+
    '<div class="lb-actions">'+actions+'</div>';
  ed.hidden=false;
}
// Visa miniatyren med en spela-knapp – ladda INTE TikTok-spelaren förrän man
// klickar. När man bläddrar snabbt i granskningsflödet laddas annars en ny
// iframe per inlägg, vilket får TikTok att rate-limita domänen (då failar ALLA
// videor med "Player authentication failed"). Med klick-för-att-spela görs bara
// en request i taget, för de videor man faktiskt vill se.
let _lbReady=false,_lbRetryTimer=null,_lbTries=0;
function lbPlayStub(p,note){
  const thumb=(p&&p.thumb)?'<img src="'+esc(p.thumb)+'" alt="" onerror="this.style.visibility=&apos;hidden&apos;">':'';
  const txt=note||'Spela upp';
  document.getElementById('lbFrame').innerHTML=
    '<button type="button" class="lb-play" data-lb="play" aria-label="Spela upp video">'+
    thumb+'<span class="lb-play-ico">▶</span><span class="lb-play-txt">'+esc(txt)+'</span></button>';
}
// Ladda TikTok-spelaren. embed_from=oembed KRÄVS – annars "Player authentication
// failed". Anropas bara på klick (spela-knappen eller "ladda om").
//
// TikTok rate-limitar inbäddningar per domän slumpmässigt – ibland svarar
// spelaren "authentication failed" trots att videon finns. Eftersom bara EN
// video laddas i taget (klick-för-att-spela) kan vi nu tryggt försöka om just
// den som tittas på: lyckad laddning postar ett meddelande (_lbReady), annars
// laddar vi om med växande paus. Det gör slumpmässiga fel självläkande utan att
// mata på och förvärra strypningen.
const LB_MAX_TRIES=4;
// Väljer spelare: egen hostad video (Vercel Blob) om vi har en URL – annars
// TikToks inbäddning. Egen video har ingen rate-limit och spelar direkt.
function lbLoadPlayer(id,isRetry){
  clearTimeout(_lbRetryTimer);
  const vurl=(window.VIDEOS||{})[id];
  if(vurl){lbLoadSelf(id,vurl);return;}
  lbLoadTikTok(id,isRetry);
}
// Egen hostad mp4. Klicket på "Spela upp" är en user-gesture → vi kan spela med
// ljud direkt (faller tillbaka på ljudlöst om webbläsaren ändå blockerar).
// Saknas/404:ar filen faller vi tillbaka på TikToks inbäddning.
function lbLoadSelf(id,src){
  _lbReady=true;const p=BY_ID[id];
  document.getElementById('lbFrame').innerHTML=
    '<video class="lb-video" src="'+esc(src)+'" autoplay loop playsinline controls preload="auto"'+
    (p&&p.thumb?(' poster="'+esc(p.thumb)+'"'):'')+'></video>';
  const v=document.querySelector('#lbFrame video');if(!v)return;
  v.onerror=()=>{if(_lbId===id)lbLoadTikTok(id);};   // fil saknas → TikTok-fallback
  v.muted=false;
  const play=()=>v.play&&v.play().catch(()=>{v.muted=true;v.play&&v.play().catch(()=>{});});
  play();
}
// Ladda TikTok-spelaren. embed_from=oembed KRÄVS – annars "Player authentication
// failed". Anropas bara på klick (spela-knappen eller "ladda om").
//
// TikTok rate-limitar inbäddningar per domän slumpmässigt – ibland svarar
// spelaren "authentication failed" trots att videon finns. Eftersom bara EN
// video laddas i taget (klick-för-att-spela) kan vi nu tryggt försöka om just
// den som tittas på: lyckad laddning postar ett meddelande (_lbReady), annars
// laddar vi om med växande paus. Det gör slumpmässiga fel självläkande utan att
// mata på och förvärra strypningen.
function lbLoadTikTok(id,isRetry){
  if(!isRetry)_lbTries=0;
  _lbTries++;_lbReady=false;
  // Cache-buster bara vid omförsök – tvingar fram en färsk begäran förbi ev.
  // cachat felsvar (första laddningen matchar oembed-länken exakt).
  const src='https://www.tiktok.com/player/v1/'+encodeURIComponent(id)+
    '?embed_from=oembed&autoplay=1&loop=1&music_info=1&description=0&volume_control=1'+
    (isRetry?('&_r='+Date.now()):'');
  document.getElementById('lbFrame').innerHTML=
    '<iframe src="'+src+'" allow="accelerometer; autoplay; clipboard-write; encrypted-media; fullscreen; gyroscope; picture-in-picture; web-share" '+
    'allowfullscreen scrolling="no" frameborder="0"></iframe>';
  [500,1200,2200].forEach(ms=>setTimeout(lbUnmute,ms));   // några försök att slå på ljudet
  clearTimeout(_lbRetryTimer);
  _lbRetryTimer=setTimeout(()=>{
    if(_lbReady||_lbId!==id||document.getElementById('lightbox').hidden)return;  // funkar/bytt → sluta
    if(_lbTries<LB_MAX_TRIES){lbLoadTikTok(id,true);return;}                     // försök om
    lbPlayStub(BY_ID[id],'Kunde inte ladda – försök igen');                      // ge upp → klickbar igen
    toast('TikTok svarar långsamt just nu – tryck för att försöka igen');
  },2600+_lbTries*600);
}
function openVideo(id,url,navList){
  if(!id)return;
  const p=BY_ID[id];_lbId=id;
  if(navList&&navList.length){lbNav=navList.slice();lbIdx=Math.max(0,lbNav.indexOf(id));}
  else if(!lbNav.length){lbNav=[id];lbIdx=0;}
  lbPending={};                                       // färska, osparade ändringar per inlägg
  const op=document.getElementById('lbOpen');if(op)op.href=url||(p&&p.url)||'#';
  const isVid=p&&!p.gone&&p.typ!=='bild';
  const rl=document.getElementById('lbReload');if(rl)rl.hidden=!isVid;   // "ladda om" bara för video
  if(p&&p.gone){
    lbUnavailable(p);                                 // känd borttagen → ingen iframe
  }else if(p&&p.typ==='bild'){
    lbPhoto(p);                                       // foto/karusell → kan ej bäddas in
  }else{
    lbPlayStub(p);                                    // miniatyr + spela-knapp (laddar på klick)
  }
  lbRenderEdit(p);
  document.getElementById('lightbox').hidden=false;
  document.body.classList.add('noscroll');
  lbPreload();                                         // värm nästa inläggs miniatyr(er)
}
// Förladda miniatyren för de kommande inläggen i navigeringslistan så att de
// redan ligger i webbläsarens cache när man bläddrar vidare (snabbare känsla).
const _lbPre=new Set();
function lbPreload(){
  for(let k=1;k<=2;k++){
    const np=BY_ID[lbNav[lbIdx+k]];
    if(np&&np.thumb&&!_lbPre.has(np.thumb)){_lbPre.add(np.thumb);const im=new Image();im.src=np.thumb;}
  }
}
// Byt inlägg i navigeringslistan (eller stäng efter det sista).
function lbGo(delta){
  const ni=lbIdx+delta;
  if(ni<0)return;
  if(ni>=lbNav.length){lbPending={};closeVideo();return;}
  lbIdx=ni;lbPending={};openVideo(lbNav[lbIdx],null,lbNav);
}
// Spara ev. osparade ändringar för aktuellt inlägg till den delade databasen.
function lbCommit(id){
  const changes=Object.keys(lbPending).map(f=>({id,field:f,value:lbPending[f]}));
  if(!changes.length)return;
  changes.forEach(c=>{OV[id]=OV[id]||{};OV[id][c.field]=c.value;});
  saveLS();applyOv();pushDeltas(changes);updateOvBar();renderAll();
}
function lbAct(act){
  const id=lbNav[lbIdx]||_lbId;if(!id)return;
  if(act==='play'||act==='reload'){lbLoadPlayer(id);return;}  // ladda spelaren på klick
  if(act==='done'){lbCommit(id);reviewed.add(id);saveRev();if(typeof syncURL==='function')syncURL();lbPending={};lbGo(1);return;}
  if(act==='skip'){
    if(lbHasPending()&&!confirm('Du har ändringar som inte sparats. Hoppa över utan att spara?'))return;
    lbPending={};lbGo(1);return;}
  if(act==='prev'){
    if(lbHasPending()&&!confirm('Du har ändringar som inte sparats. Gå tillbaka utan att spara?'))return;
    lbPending={};lbGo(-1);return;}
  if(act==='save'){lbCommit(id);lbPending={};toast('sparat ✓ – synkat till alla');lbRenderEdit(BY_ID[id]);return;}
}
function closeVideo(){
  const lb=document.getElementById('lightbox');if(!lb||lb.hidden)return;
  if(lbHasPending()&&!confirm('Du har ändringar som inte sparats. Stäng utan att spara?'))return;
  lb.hidden=true;_lbId=null;lbPending={};lbNav=[];lbIdx=0;clearTimeout(_lbRetryTimer);
  document.getElementById('lbFrame').innerHTML='';   // stoppar uppspelningen
  const ed=document.getElementById('lbEdit');if(ed){ed.innerHTML='';ed.hidden=true;}
  document.body.classList.remove('noscroll');
}
// Spelaren postar meddelanden till föräldrafönstret. Rapporterar den ett fel
// (videon togs bort efter senaste tillgänglighetskontrollen) byter vi till
// "inte tillgänglig"-vyn i stället för en svart ruta.
window.addEventListener('message',e=>{
  let host='';try{host=new URL(e.origin).hostname;}catch(_){return;}
  if(!/(^|\.)tiktok\.com$/.test(host))return;
  if(!_lbId||document.getElementById('lightbox').hidden)return;
  // Hör vi av spelaren alls så lever den (auth-fel-sidan postar inga meddelanden)
  // → markera som klar så vi inte laddar om en video som faktiskt funkar.
  _lbReady=true;
  let d=e.data;if(typeof d==='string'){try{d=JSON.parse(d);}catch(_){return;}}
  const kind=((d&&(d.type||d.event||d.name))||'')+'';
  // Vi litar på vår egen data (p.gone) för "inte tillgänglig", inte på spelarens
  // error-meddelanden (de kommer även för levande videor). Slå bara på ljudet.
  if(/ready|play|state|current/i.test(kind))lbUnmute();
});
document.addEventListener('click',e=>{
  // Klick på ett video-id → kopiera det (lätt att hitta tillbaka / söka på).
  const pid=e.target.closest('.pid');
  if(pid){const id=pid.dataset.id;
    const done=()=>toast('id kopierat: '+id);
    try{navigator.clipboard.writeText(id).then(done,()=>done());}catch(_){done();}
    return;}
  // Klick på en miniatyr → spela upp i lightbox. Cmd/Ctrl/mittenklick samt
  // högerklick lämnas till webbläsaren så att man kan öppna på TikTok i ny flik.
  const pv=e.target.closest('[data-play]');
  if(pv&&e.button===0&&!e.metaKey&&!e.ctrlKey&&!e.shiftKey&&!e.altKey){
    e.preventDefault();
    // Navigeringslista = kön man klickade ur (justeringsflödet) eller de
    // spelbara korten i samma lista (sök/topplista), så man kan bläddra vidare.
    let nav;
    if(pv.closest('#flow'))nav=flowList.slice();
    else{const scope=pv.closest('.cards')||pv.closest('.ranklist');
      nav=scope?[...scope.querySelectorAll('[data-play]')].map(a=>a.dataset.play):[pv.dataset.play];}
    openVideo(pv.dataset.play,pv.getAttribute('href'),nav);return;}
  const lbb=e.target.closest('[data-lb]');
  if(lbb){lbAct(lbb.dataset.lb);return;}
  if(e.target.closest('#lbClose')||e.target.id==='lightbox'||e.target.classList.contains('lb-backdrop')){
    closeVideo();return;}
  const eb=e.target.closest('.editbtn');
  if(eb){openEditor(eb.dataset.id);return;}
  const mb=e.target.closest('.morebtn');
  if(mb){const id=mb.dataset.id;EXP.has(id)?EXP.delete(id):EXP.add(id);
    const pc=mb.closest('.pc');if(pc)pc.classList.toggle('expanded',EXP.has(id));
    refreshMore();return;}
  const mp=e.target.closest('.pill[data-metric]');
  if(mp){rankMetric=mp.dataset.metric;renderRank();return;}
  const rd=e.target.closest('.pill[data-rankdir]');
  if(rd){rankDir=rd.dataset.rankdir;renderRank();return;}
  const cp=e.target.closest('.pill[data-cols]');
  if(cp){setCols(+cp.dataset.cols);return;}
  const fpd=e.target.closest('[data-fpdim]');
  if(fpd){fpDim=fpd.dataset.fpdim;renderFootprint();return;}
  const sgd=e.target.closest('[data-segdim]');
  if(sgd){segDim=sgd.dataset.segdim;renderSegments();return;}
  const fpm=e.target.closest('[data-fpmetric]');
  if(fpm){fpMetric=fpm.dataset.fpmetric;renderFootprint();return;}
  const cm=e.target.closest('[data-chartmode]');
  if(cm){chartMode=cm.dataset.chartmode;renderChart();return;}
  const ca=e.target.closest('[data-chartagg]');
  if(ca){chartAgg=ca.dataset.chartagg;renderChart();return;}
  const cs=e.target.closest('[data-chartscale]');
  if(cs){chartIndexed=cs.dataset.chartscale==='idx';renderChart();return;}
  const cser=e.target.closest('[data-chartseries]');
  if(cser){const k=cser.dataset.chartseries;chartSel[k]=!chartSel[k];renderChart();return;}
  if(e.target.id==='gclear'){gfilter={};applyGlobalFilterUI();renderAll();syncURL();return;}
  const tb=e.target.closest('.tab');
  if(tb){showTab(tb.dataset.tab);return;}
  const fst=e.target.closest('.pill[data-fstatus]');
  if(fst){flowStatus=fst.dataset.fstatus;flowIdx=0;flowFocusId=null;
    document.querySelectorAll('.pill[data-fstatus]').forEach(x=>x.classList.toggle('active',x===fst));renderFlow();syncURL();return;}
  const fa=e.target.closest('.pill[data-flow]');
  if(fa){flowAct(fa.dataset.flow);return;}
  const act=e.target.closest('[data-act]');
  if(act){const a=act.dataset.act;
    if(a==='dl')exportCsv();else if(a==='clr')clearLocal();
    else if(a==='bulkapply')applyBulk();else if(a==='bulkclear')clearSel();return;}
  if(e.target.closest('#edSave')){saveEditor();return;}
  if(e.target.closest('#edClose')||e.target.closest('#edCancel')||e.target.id==='editor'){closeEditor();return;}
  const th=e.target.closest('th.sortable');
  if(th){const d=th.dataset.dim,c=th.dataset.col;const st=sortState[d];
    if(st.col===c)st.dir*=-1;else{st.col=c;st.dir=(c==='k')?1:-1;}renderDim(DIMS.find(x=>x.id===d));return;}
  const gr=e.target.closest('tr.grow');
  if(gr){const d=gr.dataset.dim,k=gr.dataset.k;const s=openState[d];
    s.has(k)?s.delete(k):s.add(k);renderDim(DIMS.find(x=>x.id===d));return;}
});
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'){closeVideo();if(typeof closeEditor==='function')closeEditor();}
});
document.addEventListener('change',e=>{
  const cb=e.target.closest('.selbox');
  if(cb){toggleSel(cb.dataset.id,cb.checked,ctxField(cb));return;}
  const ca=e.target.closest('.selallbox');
  if(ca){toggleSelAll((ca.dataset.ids||'').split(',').filter(Boolean),ca.checked,ctxField(ca));return;}
  if(e.target.id==='bulkField'){bulkField=e.target.value;bulkVal=null;bulkManual=true;
    const vs=document.getElementById('bulkValue');if(vs)vs.innerHTML=bulkValueOptions();return;}
  if(e.target.id==='bulkValue'){bulkVal=e.target.value;bulkManual=true;return;}
  const fsel=e.target.closest('.flowsel');
  if(fsel){flowSet(fsel.dataset.id,fsel.dataset.f,fsel.value);return;}
  const lbs=e.target.closest('.lbsel');          // lightbox: ändring hålls kvar (osparad)
  if(lbs){const f=lbs.dataset.f,v=lbs.value,p=BY_ID[_lbId];
    if(p&&v===(p[f]||''))delete lbPending[f]; else lbPending[f]=v;
    const ff=lbs.closest('.ffield');if(ff)ff.classList.toggle('changed',f in lbPending);
    const sb=document.querySelector('#lbEdit [data-lb="save"]');if(sb)sb.disabled=!lbHasPending();
    return;}
  const sf=e.target.closest('.sfilter');
  if(sf){const f=sf.dataset.f,v=sf.value;
    if(f==='__adj__')searchAdj=v;
    else if(v==='__all__')delete searchFilters[f]; else searchFilters[f]=v;
    renderSearch();syncURL();return;}
  const gf=e.target.closest('.gfilter');
  if(gf){const f=gf.dataset.f,v=gf.value;
    if(v==='__all__')delete gfilter[f]; else gfilter[f]=v;
    applyGlobalFilterUI();renderAll();syncURL();return;}
  if(e.target.id==='ffield'){flowField=e.target.value;flowVal='';updateFlowValFilter();flowIdx=0;flowFocusId=null;renderFlow();syncURL();return;}
  if(e.target.id==='fval'){flowVal=e.target.value;flowIdx=0;flowFocusId=null;renderFlow();syncURL();return;}
  if(e.target.id==='fhide'){flowHide=e.target.checked;flowIdx=0;flowFocusId=null;renderFlow();syncURL();return;}
});
document.querySelectorAll('.pill[data-seg]').forEach(b=>b.addEventListener('click',e=>{
  segment=e.currentTarget.dataset.seg;
  document.querySelectorAll('.pill[data-seg]').forEach(x=>x.classList.toggle('active',x===e.currentTarget));
  renderAll();syncURL();}));
const _sb=document.getElementById('searchbox');
if(_sb)_sb.addEventListener('input',()=>{renderSearch();syncURL();});
// Chart-tooltip (snabb, egen – visar ER + antal inlägg för kvartalet).
(function(){const chart=document.getElementById('chart');if(!chart)return;
  const place=(el,tip)=>{const r=el.getBoundingClientRect(),cr=chart.getBoundingClientRect();
    tip.style.left=(r.left-cr.left+r.width/2)+'px';tip.style.top=(r.top-cr.top-8)+'px';tip.hidden=false;};
  chart.addEventListener('mouseover',e=>{const tip=document.getElementById('charttip');if(!tip)return;
    const c=e.target.closest('.cdot');
    if(c){tip.innerHTML=`<b>${c.dataset.q}</b><span>Antal inlägg: ${c.dataset.n} st</span><span>Eng.rate: ${c.dataset.er}</span>`;place(c,tip);return;}
    const h=e.target.closest('.chit');
    if(h&&window._chartHover){const d=window._chartHover[+h.dataset.pi];if(!d)return;
      tip.innerHTML=`<b>${d.lbl} · ${d.n} inlägg</b>`+d.rows.map(r=>
        `<span class="ctr"><span class="cdot2" style="background:${r.col}"></span>${r.lbl}<b>${compactNum(r.v)}</b></span>`).join('');
      place(h,tip);}});
  chart.addEventListener('mousemove',e=>{const h=e.target.closest('.chit'),tip=document.getElementById('charttip');
    if(h&&tip&&!tip.hidden){const cr=chart.getBoundingClientRect();tip.style.left=(e.clientX-cr.left)+'px';}});
  chart.addEventListener('mouseout',e=>{if(e.target.closest('.cdot')||e.target.closest('.chit')){const t=document.getElementById('charttip');if(t)t.hidden=true;}});
})();
// Tidsperiod: datumfält + snabbval. Referens = senaste inläggsdatum i datan.
const _dates=POSTS.map(p=>p.date).filter(Boolean).sort();
const DMIN=_dates[0]||'', DMAX=_dates[_dates.length-1]||'';
function daysAgo(nd){if(!DMAX)return '';const d=new Date(DMAX);d.setDate(d.getDate()-nd);return d.toISOString().slice(0,10);}
function setPeriod(from,to){periodFrom=from||null;periodTo=to||null;
  const pf=document.getElementById('pfrom'),pt=document.getElementById('pto');
  if(pf)pf.value=periodFrom||'';if(pt)pt.value=periodTo||'';
  document.querySelectorAll('.pill[data-period]').forEach(b=>{
    const act=(b.dataset.period==='all'&&!periodFrom&&!periodTo);
    b.classList.toggle('active',act);});
  renderAll();if(typeof syncURL==='function')syncURL();}
(function(){const pf=document.getElementById('pfrom'),pt=document.getElementById('pto');
  if(pf){pf.min=pt.min=DMIN;pf.max=pt.max=DMAX;
    pf.addEventListener('change',()=>setPeriod(pf.value,pt.value));
    pt.addEventListener('change',()=>setPeriod(pf.value,pt.value));}
  document.querySelectorAll('.pill[data-period]').forEach(b=>b.addEventListener('click',()=>{
    const v=b.dataset.period;
    if(v==='all')setPeriod('','');
    else if(v==='ytd')setPeriod((DMAX||'').slice(0,4)+'-01-01',DMAX);   // 1 jan i senaste årets år → senaste datum
    else setPeriod(daysAgo(+v),DMAX);}));})();
// "Logga ut" visas bara när sajten serveras (dvs bakom inloggning på Vercel).
if(AUTOSAVE){const _ll=document.getElementById('logoutlink');if(_ll)_ll.hidden=false;}
function setCols(n){n=Math.min(5,Math.max(1,n|0))||3;
  document.documentElement.style.setProperty('--cols',n);
  document.documentElement.dataset.cols=n;
  try{localStorage.setItem('iq_cols',n);}catch(e){}
  document.querySelectorAll('.pill[data-cols]').forEach(b=>b.classList.toggle('active',+b.dataset.cols===n));
  requestAnimationFrame(refreshMore);}
let _initCols=3;try{_initCols=+localStorage.getItem('iq_cols')||3;}catch(e){}
setCols(_initCols);

// Spara vyns tillstånd i URL:en (flik, segment, period, sök, filter) så att en
// omladdning eller delad länk återställer exakt samma vy.
let _restoring=false;
function activeTab(){const b=document.querySelector('.tab.active');return b?b.dataset.tab:'insikter';}
function syncURL(){
  if(_restoring)return;
  const q=new URLSearchParams();
  const tab=activeTab();if(tab&&tab!=='insikter')q.set('tab',tab);
  if(segment!=='boost')q.set('seg',segment);
  if(periodFrom)q.set('from',periodFrom);
  if(periodTo)q.set('to',periodTo);
  const sb=document.getElementById('searchbox'),sv=sb&&sb.value.trim();
  if(sv)q.set('q',sv);
  if(searchAdj!=='all')q.set('adj',searchAdj);
  for(const f in searchFilters)q.set('f_'+f,searchFilters[f]);
  for(const f in gfilter)q.set('g_'+f,gfilter[f]);        // globala filter
  // Justeringsflödets filter + vilka inlägg som granskats (för "fortsätt där jag är").
  if(flowStatus!=='all')q.set('fstatus',flowStatus);
  if(flowField)q.set('ffield',flowField);
  if(flowVal)q.set('fval',flowVal);
  if(flowQuery)q.set('fq',flowQuery);
  if(flowHide)q.set('fhide','1');
  const rv=encodeRev();if(rv){q.set('rev',rv);q.set('rn',POSTS.length);}
  const s=q.toString();
  try{history.replaceState(null,'',s?('?'+s):location.pathname);}catch(e){}
}
function restoreURL(){
  const q=new URLSearchParams(location.search);
  const seg=q.get('seg');
  if(seg==='org'||seg==='boost'||seg==='alla'){segment=seg;
    document.querySelectorAll('.pill[data-seg]').forEach(x=>x.classList.toggle('active',x.dataset.seg===seg));}
  searchAdj=q.get('adj')||'all';
  searchFilters={};gfilter={};
  for(const [k,v] of q){if(k.indexOf('f_')===0)searchFilters[k.slice(2)]=v;
    else if(k.indexOf('g_')===0)gfilter[k.slice(2)]=v;}
  const sb=document.getElementById('searchbox'),qq=q.get('q');if(sb&&qq)sb.value=qq;
  document.querySelectorAll('.sfilter').forEach(sel=>{const f=sel.dataset.f;
    sel.value=(f==='__adj__')?searchAdj:((f in searchFilters)?searchFilters[f]:'__all__');});
  const from=q.get('from'),to=q.get('to');
  if(from||to)setPeriod(from||'',to||'');
  // Justeringsflödets filter (kontrollerna speglas i applyFlowUI efter att de fyllts).
  flowStatus=q.get('fstatus')||'all';
  flowField=q.get('ffield')||'';
  flowVal=q.get('fval')||'';
  flowQuery=q.get('fq')||'';
  flowHide=q.get('fhide')==='1';
  // Granskade-setet läggs till (union med localStorage) om bygget matchar (rn).
  const rev=q.get('rev');if(rev&&(+q.get('rn')||0)===POSTS.length){decodeRev(rev);saveRev();}
  return q.get('tab');
}

// Bygg dimensions-sektionerna och rendera.
const host=document.getElementById('dims');
DIMS.forEach(d=>{host.insertAdjacentHTML('beforeend',
  `<section><h2>${d.label}</h2><div id="dim-${d.id}"></div></section>`);});
buildSearchFilters();
buildGlobalFilters();
updateOvBar();
_restoring=true;
const _urlTab=restoreURL();
_restoring=false;
applyGlobalFilterUI();        // spegla ev. återställda globala filter i kontrollerna
renderAll();
// Flikar + justeringsflöde.
populateFlowFilters();
applyFlowUI();
const _fsearch=document.getElementById('fsearch');
if(_fsearch)_fsearch.addEventListener('input',()=>{flowQuery=_fsearch.value;flowIdx=0;flowFocusId=null;renderFlow();syncURL();});
let _initTab=_urlTab||'insikter';try{if(!_urlTab)_initTab=localStorage.getItem('iq_tab')||'insikter';}catch(e){}
showTab(_initTab);
syncURL();
// När sajten serveras (serve.py lokalt eller Vercel): håll sidan i synk med den
// delade databasen. Hämtas vid start och sedan med jämna mellanrum, så en
// ändring som någon annan gör dyker upp automatiskt – utan att man laddar om.
function syncOverrides(initial){
  if(!AUTOSAVE)return;
  fetch(OV_ENDPOINT).then(r=>r.ok?r.json():{}).then(c=>{
    if(!c||typeof c!=='object')return;
    let changed=false;
    for(const v in c){const cur=OV[v]||{};
      for(const f in c[v]){if(cur[f]!==c[v][f])changed=true;}
      OV[v]=Object.assign(OV[v]||{},c[v]);}
    saveLS();
    if(initial)seedBaseline(c);
    if(!changed&&!initial)return;
    // Stör inte pågående redigering – nästa synk tar det när rutan stängts.
    const busy=!document.getElementById('editor').hidden||(typeof SEL!=='undefined'&&SEL.size>0);
    if(busy&&!initial)return;
    applyOv();updateOvBar();renderAll();
  }).catch(()=>{});
}
// Engångs-sådd: lägg den inbakade baslinjen i databasen om den inte redan finns
// där, så databasen blir den enda sanningen. Skriver bara fält som SAKNAS i KV
// (rör aldrig något som redan ändrats där), så det körs i praktiken bara en gång.
function seedBaseline(kv){
  const disk=window.OVERRIDES||{};const seed=[];
  for(const id in disk){const kf=(kv&&kv[id])||{};
    for(const f in disk[id]){if(!(f in kf))seed.push({id,field:f,value:disk[id][f]});}}
  if(seed.length)pushDeltas(seed,true);
}
syncOverrides(true);
setInterval(()=>{if(document.visibilityState==='visible')syncOverrides(false);},25000);
"""


def main():
    if not os.path.exists(CSV_PATH):
        sys.exit(f"Hittar inte {CSV_PATH}.")
    ov = load_overrides()
    ana = load(CSV_PATH, ov)
    if not ana:
        sys.exit("Inga analyserade rader med visningar hittades.")
    video_urls = load_video_urls()
    global _THUMB_URLS
    _THUMB_URLS = load_thumb_urls()
    avail = load_availability()
    n_gone = 0
    for r in ana:
        if avail.get(r.get("video_id", "")) == "gone":
            r["_gone"] = True
            n_gone += 1
    if avail:
        print(f"Tillgänglighet: {n_gone} inlägg borttagna/privata på TikTok "
              f"(av {len(avail)} kontrollerade i availability.csv).")
    attach_benchmarks(ana)
    if ov:
        print(f"Tillämpar {sum(len(v) for v in ov.values())} manuella rättelser "
              f"på {len(ov)} inlägg (overrides.csv).")

    org = [r for r in ana if is_organic(r)]
    boost = [r for r in ana if not is_organic(r)]
    has_tone = any(r.get("budskapston") for r in ana)
    has_occasion = any(r.get("hogtid") for r in ana)

    ser_org = months(org)
    slope, verdict = trend(ser_org)
    med_org = statistics.median([r["_er"] for r in org]) if org else 0
    med_boost = statistics.median([r["_er"] for r in boost]) if boost else 0
    lo_org, md_org, hi_org = levels([r["_er"] for r in org])
    lo_bo, md_bo, hi_bo = levels([r["_er"] for r in boost])

    # ---- terminal ----
    print(f"\nAnalyserade inlägg: {len(ana)}  (organiska: {len(org)}, "
          f"boostade: {len(boost)})")
    print("\nNivåer (datadrivet ur den faktiska datan, kvartiler per segment):")
    print(f"  ORGANISKT (n={len(org)}):  lågt < {pct(lo_org)}   "
          f"medel {pct(lo_org)}–{pct(hi_org)} (median {pct(md_org)})   högt > {pct(hi_org)}")
    print(f"  BOOSTAT   (n={len(boost)}):  lågt < {pct(lo_bo)}   "
          f"medel {pct(lo_bo)}–{pct(hi_bo)} (median {pct(md_bo)})   högt > {pct(hi_bo)}")
    print(f"\nTrend (organiskt): {verdict} ({slope:+.3f} pe/månad)")
    if not has_tone:
        print("(Obs: budskapston saknas – kör classify_tone.py för ton/hook.)")
    print(f"\nInteraktiv rapport: {OUT_HTML}")

    # ---- HTML ----
    data = [post_json(r) for r in ana]
    data_js = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")

    css = """
      /* Stil inspirerad av playchipless.com: varmt cream, svart/rust, piller,
         versala spärrade etiketter, mjukt rundade kort. */
      :root{--bg:#efece6;--panel:#f7f5f1;--card:#fbfaf7;--ink:#18140f;
        --muted:#8b857a;--line:#e2ddd3;--accent:#c0562f;--taupe:#8f8275;--cols:3;
        --iq-blue:#1359c5;--iq-pink:#ffaac7;--iq-navy:#242f55;
        /* Fast interaktions-färgkodning (samma överallt: tiles, staplar, kort) */
        --c-views:#7cc4ff;--c-likes:#d8e3e9;--c-likes-bar:#a9bfca;--c-comments:#5bd16b;
        --c-shares:#fe2c55;--c-saves:#ffc93c;--c-coral-strong:#e0163f;--pos:#1f9d57;
        --disp:"Bricolage Grotesque","Onest","Helvetica Neue",Arial,system-ui,sans-serif;
        --sans:"Instrument Sans","Helvetica Neue",Helvetica,Arial,system-ui,sans-serif}
      *{box-sizing:border-box}
      body{font:15px/1.55 var(--sans);
        margin:0;background:var(--bg);color:var(--ink);-webkit-font-smoothing:antialiased}
      .wrap{max-width:1520px;margin:0 auto;padding:22px 24px 100px}
      /* === Topbar (ersätter vänsterpanelen) === */
      .topbar{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;
        flex-wrap:wrap;padding:2px 2px 16px;border-bottom:1px solid var(--line);margin-bottom:20px}
      .topbar .brand .eyebrow{display:block;margin:0 0 4px}
      .topbar h1{font-size:30px;margin:0}
      .topmeta{font-size:12px;color:var(--muted);font-weight:600;white-space:nowrap;padding-bottom:3px}
      /* === KPI-band: färgade tiles (riktning C) === */
      .kpis{display:grid;grid-template-columns:1.3fr 1fr 1fr 1fr;grid-auto-rows:1fr;gap:11px;margin:0 0 22px}
      .kpi{display:flex;flex-direction:column;justify-content:space-between;gap:7px;min-height:88px;
        min-width:0;overflow:hidden;border-radius:18px;padding:14px 17px;color:var(--iq-navy);
        background:var(--card);border:1px solid var(--line)}
      .kpi .kl{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:700;letter-spacing:.01em;opacity:.92}
      .kpi .ki{width:15px;height:15px;display:inline-flex;flex:none}.kpi .ki svg{width:15px;height:15px}
      .kpi .kv{font-family:var(--disp);font-size:clamp(21px,2.1vw,28px);font-weight:800;letter-spacing:-.03em;
        line-height:1;font-variant-numeric:tabular-nums;white-space:nowrap}
      .kpi .ksub{font-size:11.5px;font-weight:600;opacity:.72;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
      .kpi--er{grid-row:span 2;background:var(--iq-navy);color:#fff;border:none;border-radius:22px;
        justify-content:flex-start;gap:11px}
      .kpi--er .kl{font-size:13px;opacity:1}
      .kpi--er .kv{font-size:clamp(40px,5vw,62px);margin-top:auto;line-height:.9}
      .kpi--er .ksub{opacity:.82;white-space:normal}
      .kpi--views{background:var(--c-views);border:none}
      .kpi--likes{background:var(--c-likes);border:none}
      .kpi--comments{background:var(--c-comments);border:none}
      .kpi--shares{background:var(--c-shares);color:#fff;border:none}
      .kpi--saves{background:var(--c-saves);border:none}
      .kpi--trend .kv.trendverdict{font-size:16px;text-transform:capitalize}
      .kpi--trend .trendmini{height:34px;margin-top:2px}.kpi--trend .trendmini svg{height:34px}
      @media(max-width:640px){.kpis{grid-template-columns:1fr 1fr}
        .kpi--er{grid-row:span 1;grid-column:1/-1}}
      /* === Moduler === */
      .module{background:var(--panel);border:1px solid var(--line);border-radius:18px;
        padding:20px 22px;margin:0 0 20px}
      .mod-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;
        flex-wrap:wrap;margin-bottom:12px}
      .mod-head h2{margin:0}
      .dims-wrap>h2{margin:30px 0 2px}
      .modsub{font-size:12.5px;margin:0 0 14px}
      /* === Avtryck per kategori === */
      .fp-ctrls{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:2px 0 16px}
      .fp-ctrls .lbl{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);font-weight:700}
      .fp-rows{display:flex;flex-direction:column;gap:9px}
      .fp-row{display:grid;grid-template-columns:150px 1fr 130px 170px;align-items:center;gap:14px}
      .fp-name{font-weight:700;color:var(--ink);font-size:14px;text-transform:capitalize;overflow-wrap:anywhere}
      .fp-barwrap{background:#ece9e2;border-radius:8px;height:26px;overflow:hidden}
      .fp-bar{height:100%;background:linear-gradient(90deg,var(--iq-blue),#5b93ec);border-radius:8px;min-width:3px;transition:width .3s}
      .fp-tot{font-size:15px;color:var(--iq-navy);white-space:nowrap;font-variant-numeric:tabular-nums}
      .fp-tot b{font-family:var(--disp)} .fp-tot .muted{font-size:12px}
      .fp-per{font-size:12.5px;white-space:nowrap}
      .fp-take{background:#1359c50f;border:1px solid #1359c522;border-radius:12px;padding:12px 15px;
        margin:16px 0 0;font-size:13.5px;color:var(--ink);line-height:1.55}
      @media(max-width:760px){.fp-row{grid-template-columns:1fr auto;gap:4px 12px;padding:10px 0;border-bottom:1px solid var(--line)}
        .fp-name{grid-column:1/-1}.fp-barwrap{height:14px}.fp-per{text-align:right}}
      /* Jämför segment: kort per segmentvärde (egen benchmarking) */
      .sg-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(228px,1fr));gap:14px}
      .sg-card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:15px 16px;
        display:flex;flex-direction:column;gap:12px}
      .sg-top{display:flex;align-items:baseline;justify-content:space-between;gap:8px}
      .sg-name{font-family:var(--disp);font-size:18px;font-weight:800;letter-spacing:-.02em;color:var(--iq-navy);text-transform:capitalize}
      .sg-share{font-size:11.5px;font-weight:650;color:var(--muted);white-space:nowrap}
      .sg-er{background:var(--iq-navy);color:#fff;border-radius:16px;padding:13px 15px;display:flex;flex-direction:column;gap:3px}
      .sg-er-lbl{font-size:11px;font-weight:700;opacity:.8}
      .sg-er-v{font-family:var(--disp);font-size:34px;font-weight:800;letter-spacing:-.03em;line-height:.95;font-variant-numeric:tabular-nums}
      .sg-er-d{font-size:12px;font-weight:800;margin-top:3px}
      .sg-er-d.up{color:#7fe3a0}.sg-er-d.down{color:#ff9db0}
      .sg-metrics{display:grid;grid-template-columns:repeat(5,1fr);gap:6px}
      .sg-m{display:flex;flex-direction:column;align-items:center;gap:3px;border-radius:10px;padding:8px 3px}
      .sg-mi{width:14px;height:14px;display:inline-flex}.sg-mi svg{width:14px;height:14px}
      .sg-mv{font-size:12px;font-weight:750;font-variant-numeric:tabular-nums;color:var(--ink)}
      .sg-m--views{background:#7cc4ff26}.sg-m--views .sg-mi{color:#2b7fc0}
      .sg-m--likes{background:#d8e3e9}.sg-m--likes .sg-mi{color:#7b94a1}
      .sg-m--comments{background:#5bd16b22}.sg-m--comments .sg-mi{color:#2f9a44}
      .sg-m--shares{background:#fe2c551a}.sg-m--shares .sg-mi{color:var(--c-shares)}
      .sg-m--saves{background:#ffc93c2b}.sg-m--saves .sg-mi{color:#c79412}
      .sg-foot{font-size:11.5px;color:var(--muted);font-weight:600}
      /* hero / header-band i IQ-marinblått */
      .hero{position:relative;overflow:hidden;background:var(--iq-navy);color:#fff;
        border-radius:24px;padding:26px 30px 22px;margin-bottom:26px}
      .hero::before{content:"";position:absolute;top:-45%;right:-8%;width:440px;height:440px;
        background:radial-gradient(circle,rgba(19,89,197,.75),transparent 68%);pointer-events:none}
      .hero::after{content:"";position:absolute;bottom:-70%;left:28%;width:380px;height:380px;
        background:radial-gradient(circle,rgba(255,170,199,.5),transparent 70%);pointer-events:none}
      .hero>*{position:relative;z-index:1}
      .eyebrow{font-size:12px;font-weight:700;letter-spacing:.15em;text-transform:uppercase;
        color:var(--iq-pink);margin:0 0 8px}
      .hero h1{color:#fff;margin:0 0 18px}
      /* logga ut: diskret länk i sidfoten – ingen behöver den normalt */
      .logout{color:inherit;text-decoration:none;opacity:.8}
      .logout:hover{text-decoration:underline;opacity:1}
      h1{font-family:var(--disp);font-size:40px;line-height:1.02;letter-spacing:-.025em;font-weight:800;margin:0 0 8px}
      @media(max-width:560px){h1{font-size:30px}}
      h2{font-family:var(--disp);font-size:22px;letter-spacing:-.015em;font-weight:800;color:var(--iq-navy);margin:32px 0 12px}
      h3{font-size:11px;text-transform:uppercase;letter-spacing:.09em;color:var(--muted);
        font-weight:700;margin:16px 0 8px}
      .muted{color:var(--muted)} a{color:inherit}
      /* nyckeltal-kort (i hero) */
      .stat{display:flex;gap:12px;flex-wrap:wrap;margin:0}
      .stat .c{flex:1 1 150px;min-width:0;background:rgba(255,255,255,.10);
        border:1px solid rgba(255,255,255,.20);border-radius:16px;padding:14px 16px;overflow:hidden}
      .stat .c.ac-pink{border-top:3px solid var(--iq-pink)}
      .stat .c.ac-blue{border-top:3px solid var(--iq-blue)}
      .stat .big{font-family:var(--disp);font-size:24px;font-weight:800;letter-spacing:-.02em;
        margin-bottom:2px;color:#fff;line-height:1.1;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
      .stat .muted{font-size:12.5px;color:rgba(255,255,255,.7)}
      /* förenklad trendgraf i dashboarden */
      .trendcard .trendhead{display:flex;align-items:baseline;justify-content:space-between;gap:10px;margin-bottom:8px}
      .trendcard .trendhead .big{font-size:18px;margin:0}
      .trendcard .trendhead .muted{font-size:11px;text-transform:uppercase;letter-spacing:.06em}
      .trendmini{height:64px}
      .trendmini svg{height:64px}
      .trendempty{font-size:11.5px;color:rgba(255,255,255,.5);padding:20px 0;text-align:center}
      /* interaktioner (i hero) – egna rutor, lyft fram */
      .introw-lbl{font-size:11px;text-transform:uppercase;letter-spacing:.11em;font-weight:700;
        color:var(--iq-pink);margin:16px 0 8px}
      .introw{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px}
      .imc{background:rgba(255,255,255,.10);border:1px solid rgba(255,255,255,.18);
        border-radius:14px;padding:11px 14px;min-width:0;overflow:hidden}
      .imc .imi{width:15px;height:15px;color:rgba(255,255,255,.58);display:inline-flex}.imc .imi svg{width:15px;height:15px}
      .imc .imv{font-family:var(--disp);font-size:19px;font-weight:800;color:#fff;line-height:1.12;
        margin-top:5px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
      .imc .imt{font-size:11.5px;color:rgba(255,255,255,.72);margin-top:1px}
      .hero-foot{font-size:11.5px;color:rgba(255,255,255,.55);margin:16px 0 0;line-height:1.5}
      /* förklaringsruta (hopfällbar) */
      .explain{background:var(--card);border:1px solid var(--line);border-radius:12px;
        padding:2px 16px;margin:0 0 20px}
      .explain summary{font-family:var(--disp);font-weight:700;color:var(--iq-navy);
        font-size:14.5px;cursor:pointer;padding:12px 0;list-style:none}
      .explain summary::-webkit-details-marker{display:none}
      .explain summary::before{content:"▸ ";color:var(--iq-blue)}
      .explain[open] summary::before{content:"▾ "}
      .explain p{margin:0 0 14px;font-size:13.5px;color:var(--muted);line-height:1.6;max-width:72ch}
      .explain p b{color:var(--ink);font-weight:650}
      /* periodrad */
      .period{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:2px 0 10px}
      .period .lbl{font-size:11px;text-transform:uppercase;letter-spacing:.09em;color:var(--muted);font-weight:700;margin-right:2px}
      .period .dates{display:inline-flex;align-items:center;gap:7px;font-size:13px;color:var(--muted);margin-left:6px}
      .period input[type=date]{border:1px solid var(--line);border-radius:10px;padding:6px 10px;
        font:inherit;font-size:13px;color:var(--ink);background:var(--panel)}
      .period input[type=date]:focus{outline:none;border-color:var(--iq-blue)}
      /* chart-tooltip */
      .charttip{position:absolute;z-index:10;transform:translate(-50%,-100%);pointer-events:none;
        background:var(--iq-navy);color:#fff;padding:7px 10px;border-radius:9px;font-size:11.5px;
        line-height:1.35;box-shadow:0 8px 20px rgba(0,0,0,.3);white-space:nowrap;
        display:flex;flex-direction:column;gap:1px}
      .charttip[hidden]{display:none}
      .charttip b{font-size:12.5px}
      .charttip span{opacity:.82;font-weight:500}
      .charttip .ctr{display:flex;align-items:center;gap:6px;opacity:1;font-weight:500;font-variant-numeric:tabular-nums}
      .charttip .ctr b{font-weight:800;font-size:11.5px;margin-left:auto;padding-left:10px}
      .charttip .cdot2{width:8px;height:8px;border-radius:2px;flex:none}
      /* graf-kontroller + legend */
      .chart-ctrls{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;margin:2px 0 14px}
      .chart-seg{display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap}
      .chart-legend{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:12px 0 2px}
      .chart-leg{display:inline-flex;align-items:center;gap:7px;font-family:var(--sans);font-size:12.5px;font-weight:700;
        color:var(--ink);background:var(--card);border:1.5px solid var(--line);border-radius:999px;padding:6px 13px;cursor:pointer}
      .chart-leg.off{color:var(--muted);opacity:.6}
      .chart-leg-dot{width:11px;height:11px;border-radius:3px;border:2px solid;flex:none}
      /* segment-piller */
      .seg{position:sticky;top:0;z-index:5;display:flex;align-items:center;gap:8px;
        flex-wrap:wrap;padding:12px 0;
        background:linear-gradient(var(--bg),var(--bg) 72%,transparent)}
      .seg .lbl{font-size:11px;text-transform:uppercase;letter-spacing:.09em;
        color:var(--muted);font-weight:700;margin-right:2px}
      .pill{border:1px solid var(--line);background:transparent;color:var(--ink);
        border-radius:999px;padding:8px 16px;font:inherit;font-size:14px;font-weight:600;
        cursor:pointer;transition:all .15s ease}
      .pill:hover{border-color:var(--iq-blue)}
      .pill.active{background:var(--iq-navy);color:#fff;border-color:var(--iq-navy)}
      .pill.mini{padding:6px 12px;font-size:13px}
      .gfilter-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:0 0 12px}
      .gfilter-row .lbl{font-size:11px;text-transform:uppercase;letter-spacing:.09em;
        color:var(--muted);font-weight:700;margin-right:2px}
      .gfilters{display:flex;flex-wrap:wrap;gap:7px}
      .gfilters select{padding:7px 10px;border:1px solid var(--line);border-radius:9px;
        font:inherit;font-size:13px;background:var(--card);color:var(--ink);cursor:pointer}
      .gfilters select:focus{outline:none;border-color:var(--iq-blue)}
      .gfilters select.on{border-color:var(--iq-blue);background:#1359c512;
        color:var(--iq-blue);font-weight:700}
      .metricbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 18px}
      .metricbar .lbl{font-size:11px;text-transform:uppercase;letter-spacing:.09em;
        color:var(--muted);font-weight:700;margin-right:2px}
      .rankitem{position:relative}
      .rankval{display:flex;align-items:baseline;gap:8px;margin:0 0 7px 2px}
      .rankval .rnk{font-family:var(--disp);font-size:18px;font-weight:800;color:var(--iq-navy);letter-spacing:-.02em;line-height:1}
      .rankval .rnkm{font-size:12px;font-weight:700;color:var(--ink)}
      .rankval .muted{color:var(--muted);font-weight:600}
      /* tabeller */
      section{overflow-x:auto}
      /* tidsgraf */
      #chart{position:relative;background:var(--card);border:1px solid var(--line);border-radius:18px;
        padding:14px 14px 6px;margin-top:2px}
      #chart svg{display:block;overflow:visible}
      #chart-note{margin-top:14px;background:var(--card);border:1px solid var(--line);
        border-left:3px solid var(--iq-blue);border-radius:12px;padding:11px 15px;
        font-size:13.5px;line-height:1.5}
      #chart-note strong{color:var(--iq-navy)}
      table.bt{border-collapse:collapse;width:100%;font-size:14px;background:var(--card);
        border:1px solid var(--line);border-radius:16px;overflow:hidden;table-layout:fixed}
      table.bt th,table.bt td{padding:11px 12px;text-align:left;
        border-bottom:1px solid var(--line)}
      /* fasta kolumnbredder – annars hoppar kolumnerna när man sorterar om */
      table.bt th.v,table.bt td.v{width:82px;padding-left:8px;padding-right:12px}
      table.bt td.good{color:#15713a;font-weight:750;background:#1a7a3e10}
      table.bt td.bad{color:#a8392f;font-weight:750;background:#b4443a10}
      table.bt th.n,table.bt td.n{width:52px}
      table.bt tr.grow td:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
      table.bt tbody tr:last-child td{border-bottom:none}
      table.bt th{font-size:11px;text-transform:uppercase;letter-spacing:.07em;
        color:var(--muted);font-weight:700;background:var(--panel)}
      th.v,td.v{text-align:right;white-space:nowrap}
      th.sortable{cursor:pointer;user-select:none} th.sortable:hover{color:var(--iq-navy)}
      tr.grow{cursor:pointer;transition:background .12s} tr.grow:hover{background:#0000000a}
      td.muted{color:var(--muted)}
      .drow td{background:#00000006;padding:6px 12px 14px}
      /* ---- inläggskort ---- */
      .cards{display:grid;grid-template-columns:repeat(var(--cols),minmax(0,1fr));gap:14px;margin:10px 0}
      .cards.col{grid-template-columns:1fr}
      @media(max-width:640px){.cards:not(.col){grid-template-columns:1fr}}
      .pc{position:relative;display:flex;background:var(--card);overflow:hidden;
        border:1px solid var(--line);border-radius:16px;text-decoration:none;
        transition:transform .12s,box-shadow .12s,border-color .12s}
      .pc:hover{transform:translateY(-1px);box-shadow:0 8px 20px #0000000f}
      .pc.sel{border-color:var(--iq-blue);box-shadow:0 0 0 1px var(--iq-blue) inset}
      .selbox{position:absolute;top:9px;left:9px;z-index:3;width:18px;height:18px;
        accent-color:var(--iq-blue);cursor:pointer;border-radius:4px;box-shadow:0 0 0 3px #00000026}
      .selall{margin:2px 0 10px;font-size:12.5px}
      .selall label{display:inline-flex;align-items:center;gap:7px;cursor:pointer;color:var(--muted);font-weight:600}
      .selall input{width:16px;height:16px;accent-color:var(--iq-blue);cursor:pointer}
      .pcimg{flex:0 0 auto;line-height:0;display:block;position:relative}
      .pcimg img{object-fit:cover;background:var(--line);display:block}
      .pcm{min-width:0;flex:1;display:flex;flex-direction:column}
      /* play-knapp över miniatyrerna (signalerar att videon spelas upp på sidan) */
      .playbtn{position:absolute;top:50%;left:50%;width:46px;height:46px;transform:translate(-50%,-50%);
        border-radius:999px;background:rgba(18,20,26,.52);backdrop-filter:blur(2px);pointer-events:none;
        display:flex;align-items:center;justify-content:center;opacity:.92;transition:transform .12s,background .12s;z-index:3}
      .playbtn::before{content:"";border-style:solid;border-width:9px 0 9px 15px;
        border-color:transparent transparent transparent #fff;margin-left:3px}
      .pcimg:hover .playbtn,.flowimg:hover .playbtn{background:var(--iq-blue);transform:translate(-50%,-50%) scale(1.08);opacity:1}
      .pc.compact .playbtn{width:34px;height:34px}
      .pc.compact .playbtn::before{border-width:7px 0 7px 11px}
      /* borttagna/privata videor: dämpad miniatyr + litet märke */
      .pcimg.gone img,.flowimg.gone img{filter:grayscale(1) brightness(.62)}
      .goneflag{position:absolute;top:8px;left:8px;z-index:3;background:rgba(18,20,26,.82);color:#fff;
        font-size:9.5px;font-weight:800;text-transform:uppercase;letter-spacing:.05em;
        padding:3px 7px;border-radius:7px;line-height:1;pointer-events:none}
      /* lightbox-spelare */
      body.noscroll{overflow:hidden}
      .lb{position:fixed;inset:0;z-index:60;display:flex;align-items:center;justify-content:center;padding:24px}
      .lb[hidden]{display:none}
      .lb-backdrop{position:absolute;inset:0;background:rgba(10,12,18,.82);backdrop-filter:blur(3px)}
      .lb-inner{position:relative;z-index:1;max-width:min(96vw,820px);max-height:calc(100vh - 44px)}
      .lb-stage{display:flex;gap:16px;align-items:stretch;justify-content:center}
      .lb-left{display:flex;flex-direction:column;align-items:center;gap:12px;flex:0 0 auto}
      /* redigeringspanel bredvid videon – bredare med fälten i två kolumner så
         allt får plats utan scroll */
      .lb-edit{flex:0 0 auto;width:min(90vw,460px);background:var(--panel);color:var(--ink);
        border-radius:16px;padding:16px;max-height:min(84vh,calc(100vh - 92px));
        display:flex;flex-direction:column;text-align:left;box-shadow:0 30px 80px rgba(0,0,0,.5)}
      .lb-edit[hidden]{display:none}
      /* scroll bara som nödlösning på väldigt låga skärmar – syns normalt inte */
      .lb-scroll{overflow-y:auto;overflow-x:hidden;flex:1 1 auto;min-height:0;
        scrollbar-width:thin;scrollbar-color:var(--line) transparent}
      .lb-scroll::-webkit-scrollbar{width:6px}
      .lb-scroll::-webkit-scrollbar-thumb{background:var(--line);border-radius:3px}
      .lb-fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:11px 14px;margin-top:2px}
      .lb-edit .lb-cap{font-size:12.5px;color:var(--muted);line-height:1.45;margin:0 0 14px;
        display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
      .lb-edit .ffield{margin-bottom:0}
      .lb-pos{font-size:12px;color:var(--muted);font-weight:700;margin:0 0 12px}
      .lb-pos b{color:var(--ink)}
      /* ändrat men osparat fält markeras tills man väljer Granskad/Spara */
      .lb-edit .ffield.changed label{color:var(--iq-blue)}
      .lb-edit .ffield.changed select{border-color:var(--iq-blue);background:#1359c50d}
      .lb-actions{display:flex;align-items:center;justify-content:space-between;gap:8px;
        flex-shrink:0;padding-top:12px;margin-top:12px;border-top:1px solid var(--line)}
      .lb-actions-right{display:flex;gap:7px}
      .lb-actions .pill{padding:9px 12px;font-size:12.5px;white-space:nowrap}
      .lb-actions .pill[data-lb="save"]{width:100%;justify-content:center;text-align:center}
      .lb-frame{width:min(78vw,320px);aspect-ratio:9/16;max-height:min(78vh,calc(100vh - 92px));
        border-radius:16px;overflow:hidden;background:#000;box-shadow:0 30px 80px rgba(0,0,0,.5)}
      /* bildinlägg: miniatyr + not (kan ej spelas upp här) */
      .lb-photo{width:100%;height:100%;position:relative;display:flex;align-items:flex-end}
      .lb-photo img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
      .lb-photo-msg{position:relative;z-index:1;padding:18px 16px;color:#fff;
        background:linear-gradient(transparent,rgba(10,12,18,.9))}
      .lb-photo-msg strong{display:block;font-family:var(--disp);font-size:15px;margin-bottom:4px}
      .lb-photo-msg p{margin:0;font-size:12px;color:rgba(255,255,255,.85);line-height:1.45}
      @media(max-width:640px){
        .lb-stage{flex-direction:column;align-items:center}
        .lb-inner{max-height:94vh;overflow:auto}
        .lb-frame{max-height:56vh}
        .lb-edit{width:min(90vw,340px);max-height:none}
        /* på mobil scrollar hela rutan – håll knappraden fast längst ner */
        .lb-actions{position:sticky;bottom:-16px;background:var(--panel);
          padding-bottom:12px;margin-bottom:-4px}
      }
      .lb-frame iframe{width:100%;height:100%;border:0;display:block}
      .lb-video{width:100%;height:100%;display:block;object-fit:contain;background:#000}
      /* video: miniatyr + spela-knapp (laddar TikTok-spelaren först på klick) */
      .lb-play{width:100%;height:100%;position:relative;display:flex;flex-direction:column;
        align-items:center;justify-content:center;gap:10px;border:0;cursor:pointer;padding:0;
        background:#000;color:#fff;font-family:var(--disp)}
      .lb-play img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;filter:brightness(.62)}
      .lb-play-ico{position:relative;z-index:1;width:62px;height:62px;border-radius:999px;
        display:flex;align-items:center;justify-content:center;font-size:23px;padding-left:4px;
        background:rgba(255,255,255,.16);border:1.5px solid rgba(255,255,255,.7);
        backdrop-filter:blur(2px);transition:transform .12s,background .12s}
      .lb-play-txt{position:relative;z-index:1;font-size:13px;font-weight:700;letter-spacing:.02em;
        text-shadow:0 1px 6px rgba(0,0,0,.6)}
      .lb-play:hover .lb-play-ico{background:rgba(255,255,255,.28);transform:scale(1.06)}
      .lb-bar{display:flex;gap:8px;align-items:center;justify-content:center;flex-wrap:wrap}
      .lb-gone{width:100%;height:100%;position:relative;display:flex;align-items:flex-end}
      .lb-gone img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;
        filter:grayscale(1) brightness(.4)}
      .lb-gone-msg{position:relative;z-index:1;padding:20px 18px;color:#fff;
        background:linear-gradient(transparent,rgba(10,12,18,.9))}
      .lb-gone-msg strong{display:block;font-family:var(--disp);font-size:16px;margin-bottom:5px}
      .lb-gone-msg p{margin:0;font-size:12.5px;color:rgba(255,255,255,.8);line-height:1.5}
      .lb-x{position:absolute;top:-44px;right:-4px;width:36px;height:36px;border-radius:999px;border:none;
        background:rgba(255,255,255,.14);color:#fff;font-size:17px;cursor:pointer;line-height:1}
      .lb-x:hover{background:rgba(255,255,255,.28)}
      .lb-open{color:#fff;font-size:13.5px;font-weight:700;text-decoration:none;opacity:.85;
        border:1px solid rgba(255,255,255,.3);border-radius:999px;padding:7px 15px;
        background:none;cursor:pointer;font-family:inherit;line-height:1}
      .lb-open:hover{opacity:1;background:rgba(255,255,255,.12)}
      @media(max-width:560px){.lb-x{top:-42px}}
      /* ER-badge (bara siffran; "viktad ER" vid hover) + median-chip */
      .er{position:absolute;background:#ffffffee;color:var(--iq-navy);border-radius:11px;
        padding:6px 10px;box-shadow:0 5px 16px rgba(7,37,58,.24);line-height:1;-webkit-backdrop-filter:blur(3px);backdrop-filter:blur(3px)}
      .er b{font-family:var(--disp);font-weight:800;font-size:21px;letter-spacing:-.03em;font-variant-numeric:tabular-nums}
      .er .erd{font-size:.66em;font-weight:800}.er .erp{color:var(--c-shares)}
      /* MixBar: viktad engagemangsfördelning */
      .mxbar{display:flex;height:7px;width:100%;gap:2px;margin-top:9px;border-radius:4px;overflow:hidden}
      .mxseg{min-width:5px;border-radius:3px;transition:flex .3s}
      .mxlegend{display:flex;flex-wrap:wrap;gap:7px 15px;align-items:center;margin:2px 0 16px}
      .mxlg{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:650;color:var(--ink)}
      .mxlg-dot{width:10px;height:10px;border-radius:3px;flex:none}
      .mxlg-note{font-size:11.5px;color:var(--muted);font-style:italic}
      .bench{position:absolute;font-size:11px;font-weight:750;padding:5px 11px;border-radius:999px;
        line-height:1.5;white-space:nowrap;font-variant-numeric:tabular-nums}
      .bench.pos{background:var(--iq-pink);color:var(--iq-navy)}
      .bench.mid{background:#ffffffe6;color:var(--iq-navy)}
      .bench.neg{background:rgba(36,47,85,.78);color:#fff}
      .er,.bench{cursor:default}
      .tip{position:absolute;bottom:calc(100% + 8px);z-index:6;width:max-content;max-width:210px;
        background:var(--iq-navy);color:#fff;font-weight:600;font-size:11.5px;line-height:1.35;
        padding:8px 10px;border-radius:9px;box-shadow:0 8px 20px rgba(0,0,0,.3);opacity:0;
        transform:translateY(3px);transition:opacity .13s,transform .13s;pointer-events:none;text-align:left;white-space:normal}
      .tip i{display:block;font-style:normal;font-weight:450;opacity:.82;margin-top:3px;font-size:10.5px}
      .tip-l{left:0} .tip-r{right:0}
      .er:hover .tip,.bench:hover .tip{opacity:1;transform:translateY(0)}
      /* mått med symboler */
      .metrics{display:flex;flex-wrap:wrap;gap:12px;color:var(--ink)}
      .m{display:inline-flex;align-items:center;gap:5px;font-size:13px;font-weight:650;font-variant-numeric:tabular-nums}
      .mi{width:15px;height:15px;color:var(--muted);display:inline-flex} .mi svg{width:15px;height:15px}
      .pcc{font-size:12.5px;color:var(--muted);line-height:1.45;margin-top:8px;white-space:normal;
        overflow:hidden;overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
        min-height:calc(1.45em * 2)}
      .pc.expanded .pcc{-webkit-line-clamp:unset;overflow:visible;min-height:0}
      .morebtn{align-self:flex-start;margin-top:2px;border:none;background:none;color:var(--iq-blue);
        font:inherit;font-size:12px;font-weight:700;cursor:pointer;padding:2px 0}
      .morebtn:hover{text-decoration:underline}
      .foot{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:auto;padding-top:9px}
      .metaw{display:flex;flex-direction:column;gap:1px;min-width:0}
      .metaw .l1{font-size:11.5px;color:var(--muted);font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
      .metaw .l2{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}
      .pid{font-size:10.5px;color:var(--taupe);font-family:ui-monospace,Menlo,Consolas,monospace;
        cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:inline-block;max-width:100%}
      .metaw .l3{margin-top:1px}
      .pid:hover{color:var(--iq-blue);text-decoration:underline}
      .flowmeta .pid{font-size:11.5px}
      .editbtn{flex:0 0 auto;border:1px solid var(--line);background:transparent;color:var(--iq-blue);
        font:inherit;font-size:11.5px;font-weight:700;padding:6px 12px;border-radius:999px;cursor:pointer;white-space:nowrap;margin:0}
      .editbtn:hover{border-color:var(--iq-blue)}
      .ovchip{position:absolute;top:9px;right:9px;z-index:3;background:var(--iq-pink);color:var(--iq-navy);
        font-size:9.5px;font-weight:800;text-transform:uppercase;letter-spacing:.04em;padding:3px 8px;border-radius:999px}
      .ovmark{font-size:10px;color:var(--iq-blue);font-weight:800;text-transform:uppercase;letter-spacing:.04em}
      /* rutnät (dims + sök): bild överst, ER/median överlagrade på tumnageln */
      .cards:not(.col) .pc{flex-direction:column;height:100%}
      .cards:not(.col) .pcimg{width:100%}
      .cards:not(.col) .pcimg img{width:100%;aspect-ratio:3/4;max-height:360px}
      .cards:not(.col) .pcoverlay{position:absolute;left:0;right:0;bottom:0;display:flex;
        align-items:flex-end;justify-content:space-between;gap:8px;padding:10px}
      .cards:not(.col) .er,.cards:not(.col) .bench{position:relative;bottom:auto;left:auto;right:auto}
      .cards:not(.col) .bench{max-width:calc(100% - 92px)}
      .cards:not(.col) .pcm{padding:11px 13px 12px}
      :root[data-cols="1"] .cards:not(.col) .pcimg img{max-height:460px}
      /* kompakta listor (topplistor + manuellt ändrade): bild vänster, ER inline */
      .pc.compact{flex-direction:row;gap:14px;padding:12px;align-items:stretch}
      .pc.compact .pcimg{align-self:stretch}
      .pc.compact .pcimg img{width:118px;height:100%;min-height:158px;border-radius:11px;object-fit:cover}
      .pc.compact .pcm{padding:0}
      .erline{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
      .pc.compact .er{position:relative;box-shadow:none;padding:4px 9px;border-radius:9px}
      .pc.compact .er b{font-size:16px}
      .pc.compact .bench{position:relative}
      .pc.compact .tip{bottom:auto;top:calc(100% + 8px)}
      .pc.compact .pcc{-webkit-line-clamp:3;min-height:calc(1.45em * 3);margin-top:7px}
      .two{display:flex;gap:20px;flex-wrap:wrap} .two>div{flex:1;min-width:300px}
      /* topplistorna: följer KOLUMNER-valet som allt annat, men faller tillbaka
         till färre kolumner på smala skärmar (kompaktkorten behöver bredd) */
      .ranklist{display:grid;grid-template-columns:repeat(var(--cols),minmax(0,1fr));
        gap:14px;margin:10px 0 22px}
      @media(max-width:1040px){.ranklist{grid-template-columns:repeat(2,minmax(0,1fr))}}
      @media(max-width:620px){.ranklist{grid-template-columns:1fr}}
      .rankitem{display:flex;flex-direction:column;height:100%}
      .rankitem>.pc{flex:1}
      .ranksec{margin-bottom:10px}
      .rankhead{font-family:var(--disp);font-size:19px;font-weight:800;letter-spacing:-.01em;
        color:var(--iq-navy);margin:20px 0 4px}
      /* flikar + panel som tydligt hänger ihop */
      .tabs{display:flex;gap:5px;margin:4px 0 0;padding:0 4px}
      .tab{border:1px solid transparent;border-bottom:none;background:none;font-family:var(--disp);
        font-size:16px;font-weight:700;color:var(--muted);padding:12px 20px 13px;cursor:pointer;
        border-radius:13px 13px 0 0}
      .tab:hover{color:var(--ink)}
      .tab.active{color:var(--iq-navy);background:var(--panel);border-color:var(--line)}
      .tabpanel{background:var(--panel);border:1px solid var(--line);border-radius:16px;
        padding:22px 24px;margin-bottom:24px}
      .tabpanel[hidden]{display:none}
      .tabpanel>section:first-child>h2:first-child,.tabpanel>h2:first-child,
      .tabpanel>:first-child{margin-top:0}
      .tabpanel>:last-child{margin-bottom:0}
      /* justeringsflöde */
      .flowbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 12px}
      .flowbar .lbl{font-size:11px;text-transform:uppercase;letter-spacing:.09em;color:var(--muted);font-weight:700}
      .flowbar select,.flowbar input[type=search]{border:1px solid var(--line);border-radius:10px;
        padding:7px 10px;font:inherit;font-size:13px;background:var(--panel);color:var(--ink)}
      .flowbar input[type=search]{min-width:200px}
      .flowbar select:focus,.flowbar input:focus{outline:none;border-color:var(--iq-blue)}
      .fhide{display:inline-flex;align-items:center;gap:6px;font-size:13px;color:var(--muted);cursor:pointer;margin-left:8px}
      .fhide input{width:16px;height:16px;accent-color:var(--iq-blue);cursor:pointer}
      .flowhead{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:14px;color:var(--muted);margin:4px 0 12px}
      .flowhead b{color:var(--ink)} .flowhead .dot{color:var(--line)}
      .flowbadge{font-size:10px;font-weight:800;text-transform:uppercase;letter-spacing:.04em;padding:3px 9px;border-radius:999px}
      .flowbadge.adj{background:var(--iq-pink);color:var(--iq-navy)}
      .flowbadge.rev{background:#5f7d5c22;color:#4a6647}
      .flowcard{display:flex;gap:18px;align-items:flex-start;background:var(--card);
        border:1px solid var(--line);border-radius:18px;padding:16px}
      .flowimg{position:relative;flex:0 0 auto;line-height:0;display:block}
      .flowimg img{width:190px;aspect-ratio:3/4;object-fit:cover;border-radius:14px;background:var(--line)}
      .flowimg .er{position:absolute;bottom:8px;left:8px;background:var(--iq-blue);color:#fff;
        border-radius:11px;padding:6px 10px;line-height:1}
      .flowimg .er b{font-family:var(--disp);font-size:18px;font-weight:800;font-variant-numeric:tabular-nums}
      .flowimg .bench{position:absolute;bottom:8px;right:8px}
      .flowbody{flex:1;min-width:0;display:flex;flex-direction:column;gap:10px}
      .flowmeta{font-size:12.5px;color:var(--muted)} .flowmeta a{color:var(--iq-blue);font-weight:700}
      .flowcap{font-size:14px;color:var(--ink);line-height:1.5}
      .flowfields{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:12px 16px;margin-top:2px}
      .ffield label{display:block;font-size:11px;text-transform:uppercase;letter-spacing:.07em;
        color:var(--muted);font-weight:700;margin-bottom:5px}
      .ffield select{width:100%;padding:9px 10px;border:1px solid var(--line);border-radius:10px;
        background:var(--panel);font:inherit;font-size:14px;color:var(--ink)}
      .ffield select:focus{outline:none;border-color:var(--iq-blue)}
      .fhint{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;
        border-radius:50%;background:var(--line);color:var(--muted);font-size:10px;font-weight:800;cursor:help}
      .flowhook{font-size:12px;color:var(--muted);background:var(--panel);border-left:3px solid var(--iq-pink);
        border-radius:8px;padding:9px 12px;margin:4px 0 0;line-height:1.5}
      .flowactions{display:flex;gap:10px;margin-top:16px;flex-wrap:wrap}
      .flowactions .pill[disabled]{opacity:.4;cursor:default}
      @media(max-width:560px){.flowcard{flex-direction:column}.flowimg img{width:150px}}
      .ovitem{margin-bottom:10px}
      .ovchg{font-size:12px;color:var(--iq-blue);margin:4px 0 0 114px;font-weight:600}
      .ovdetails{margin-top:34px;border-top:1px solid var(--line);padding-top:14px}
      .ovdetails summary{font-family:var(--disp);font-size:22px;font-weight:800;letter-spacing:-.015em;
        cursor:pointer;list-style:none;margin-bottom:10px}
      .ovdetails summary::-webkit-details-marker{display:none}
      .ovdetails summary::before{content:'▸ ';color:var(--muted);font-weight:400}
      .ovdetails[open] summary::before{content:'▾ '}
      /* sök i beskrivningar */
      #searchbox{width:100%;max-width:520px;padding:11px 14px;border:1px solid var(--line);
        border-radius:12px;background:var(--panel);font:inherit;font-size:15px;color:var(--ink)}
      #searchbox:focus{outline:none;border-color:var(--iq-blue)}
      .searchbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:12px 0 2px}
      .searchbar .lbl{font-size:11px;text-transform:uppercase;letter-spacing:.09em;color:var(--muted);font-weight:700}
      .searchbar select{padding:7px 10px;border:1px solid var(--line);border-radius:9px;
        background:var(--card);font:inherit;font-size:13px;color:var(--ink);cursor:pointer}
      .searchbar select:focus{outline:none;border-color:var(--iq-blue)}
      #searchinfo{font-size:13px;color:var(--muted);margin:10px 0 2px}
      /* redigering av taggar: redigeraren (modal) */
      .modal{position:fixed;inset:0;background:#00000066;display:flex;
        align-items:center;justify-content:center;z-index:50;padding:16px}
      .modal[hidden]{display:none}
      .sheet{background:var(--panel);border:1px solid var(--line);border-radius:20px;
        padding:20px;max-width:420px;width:100%;box-shadow:0 24px 60px #00000030}
      .mh{display:flex;justify-content:space-between;align-items:center}
      .mh b{font-size:17px} .x{border:none;background:none;font-size:18px;
        cursor:pointer;color:var(--muted)}
      #edCap{font-size:13px;color:var(--muted);margin:6px 0 4px}
      #edFields{display:flex;flex-direction:column;gap:12px;margin:14px 0}
      #edFields label{font-size:11px;text-transform:uppercase;letter-spacing:.08em;
        color:var(--muted);font-weight:700;display:block;margin-bottom:4px}
      #edFields select{width:100%;padding:9px 10px;border:1px solid var(--line);
        border-radius:10px;background:var(--card);font:inherit;font-size:14px;color:var(--ink)}
      .mfoot{display:flex;justify-content:flex-end;gap:8px}
      .pill.dark{background:var(--ink);color:#fff;border-color:var(--ink)}
      .ovbar{position:fixed;left:0;right:0;bottom:0;background:var(--card);
        border-top:1px solid var(--line);padding:9px 16px;display:flex;
        align-items:center;gap:10px;flex-wrap:wrap;justify-content:center;
        font-size:13px;z-index:20}
      .ovbar[hidden]{display:none}
      .ovbar .pill{padding:6px 12px;font-size:13px}
      .ovbar select{padding:6px 9px;border:1px solid var(--line);border-radius:9px;
        background:var(--card);font:inherit;font-size:13px;color:var(--ink);cursor:pointer}
      .ovbar .sep{color:var(--line)}
      /* liten självslocknande spar-notis */
      .toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%) translateY(8px);
        background:var(--iq-navy);color:#fff;padding:10px 18px;border-radius:999px;
        font-size:13px;font-weight:600;letter-spacing:.01em;box-shadow:0 12px 30px rgba(0,0,0,.25);
        opacity:0;pointer-events:none;transition:opacity .2s,transform .2s;z-index:50}
      .toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
    """
    def stat(v, l, ac=""):
        cls = "c" + (" " + ac if ac else "")
        return f'<div class="{cls}"><div class="big">{v}</div><div class="muted">{l}</div></div>'

    header = (f'<header class="topbar">'
              f'<div class="brand"><span class="eyebrow">Innehåll × engagemang</span>'
              f'<h1>IQ × TikTok Dashboard</h1></div>'
              f'<span class="topmeta">{len(ana)} analyserade inlägg'
              f'<a href="/logout" id="logoutlink" class="logout" hidden> · logga ut</a></span>'
              f'</header>')

    seg = ('<div class="seg"><span class="lbl">Segment</span>'
           '<button class="pill active" data-seg="boost">Boostat</button>'
           '<button class="pill" data-seg="org">Organiskt</button>'
           '<button class="pill" data-seg="alla">Alla</button>'
           '<span class="lbl" style="margin-left:18px">Kolumner</span>'
           + "".join(f'<button class="pill mini" data-cols="{i}">{i}</button>'
                     for i in range(1, 6))
           + '</div>'
           '<div class="period"><span class="lbl">Period</span>'
           '<button class="pill mini active" data-period="all">Allt</button>'
           '<button class="pill mini" data-period="ytd">Hittills i år</button>'
           '<button class="pill mini" data-period="90">Senaste 90 dagar</button>'
           '<button class="pill mini" data-period="365">Senaste 12 mån</button>'
           '<span class="dates">Från <input type="date" id="pfrom"> till '
           '<input type="date" id="pto"></span></div>'
           '<div class="gfilter-row"><span class="lbl">Filter</span>'
           '<span class="gfilters" id="gfilters"></span>'
           '<button class="pill mini" id="gclear" hidden>Rensa filter</button></div>')

    tabs = ('<div class="tabs" role="tablist">'
            '<button class="tab active" data-tab="insikter">Insikter</button>'
            '<button class="tab" data-tab="topp">Topplistor</button>'
            '<button class="tab" data-tab="sok">Sök</button>'
            '<button class="tab" data-tab="justering">Justering</button></div>')

    # Tidsgrafen ritas av JS-appen (uppdateras med segment-/periodvalet).
    charts = ('<section class="module chartmod">'
              '<div class="mod-head"><h2 id="chart-title">Engagemang över tid</h2>'
              '<span id="levels" class="muted"></span></div>'
              '<div id="chart-ctrls" class="chart-ctrls"></div>'
              '<div id="chart"></div>'
              '<div id="chart-legend" class="chart-legend"></div>'
              '<p id="chart-note" class="muted"></p></section>')

    explain = ('<details class="explain"><summary>Vad är viktad engagement rate?</summary>'
               '<p><b>Viktad ER</b> = (likes + kommentarer×5 + delningar×10 + favoriter×5) '
               '/ visningar. Kommentarer, delningar och sparningar väger tyngre än likes '
               'eftersom de kräver mer av tittaren. Siffran visas som <b>median per grupp</b> '
               '(mindre känslig för enstaka virala toppar än ett snitt).</p></details>')

    insikter_panel = ('<div class="tabpanel" data-tab="insikter">'
                      '<div class="kpis" id="kpis"></div>'
                      f'{charts}'
                      '<section class="module" id="footprint"></section>'
                      '<section class="module" id="segments"></section>'
                      '<div class="dims-wrap"><h2>Fördjupning per dimension</h2>'
                      '<p class="muted modsub">Klicka på en rad för att se inläggen. Sortera med kolumnrubrikerna.</p>'
                      '<div id="dims"></div></div>'
                      f'{explain}</div>')

    topp_panel = (f'<div class="tabpanel" data-tab="topp" hidden>'
                  f'<section><h2>Topplistor</h2>'
                  f'<p class="muted">Välj vad som ska rangordnas. För viktad ER kan du växla '
                  f'mellan <b>Högst</b> och <b>Lägst engagemang</b> (filtrerat till ≥ {3000} visningar för '
                  f'stabilare siffror); för delningar, kommentarer m.m. visas flest. '
                  f'Klicka för att öppna på TikTok.</p><div id="rank"></div></section></div>')

    search = ('<section><h2>Sök &amp; filtrera</h2>'
              '<p class="muted">Sök på nyckelord och/eller filtrera på taggar – listar '
              'alla inlägg som matchar (följer segment- och periodvalet). Valen sparas '
              'i länken, så du kan ladda om eller dela utan att börja om.</p>'
              '<input id="searchbox" type="search" autocomplete="off" '
              'placeholder="t.ex. valborg, promille, tips … (valfritt)">'
              '<div class="searchbar" id="searchfilters"></div>'
              '<div id="searchinfo" class="muted"></div>'
              '<div id="searchres"></div></section>')

    sok_panel = f'<div class="tabpanel" data-tab="sok" hidden>{search}</div>'

    justering = ('<section><h2>Justering</h2>'
                 '<p class="muted">Gå igenom inläggen ett i taget och rätta taggar som blivit fel. '
                 'Ändringar sparas automatiskt. Filtrera på om de justerats manuellt eller inte, '
                 'bocka av dem du gått igenom, och hoppa vidare till nästa.</p>'
                 '<div class="flowbar"><span class="lbl">Visa</span>'
                 '<button class="pill mini active" data-fstatus="all">Alla</button>'
                 '<button class="pill mini" data-fstatus="unadj">Ej justerade</button>'
                 '<button class="pill mini" data-fstatus="adj">Justerade</button>'
                 '<label class="fhide"><input type="checkbox" id="fhide"> Dölj granskade</label></div>'
                 '<div class="flowbar"><span class="lbl">Fält</span>'
                 '<select id="ffield"></select><select id="fval" disabled></select>'
                 '<input id="fsearch" type="search" autocomplete="off" placeholder="Sök i beskrivning"></div>'
                 '<div id="flow"></div></section>')

    justering_panel = f'<div class="tabpanel" data-tab="justering" hidden>{justering}</div>'

    editor = ('<div id="editor" class="modal" hidden><div class="sheet">'
              '<div class="mh"><b>Ändra taggar</b>'
              '<button class="x" id="edClose">✕</button></div>'
              '<div id="edCap"></div><div id="edFields"></div>'
              '<div class="mfoot"><button class="pill" id="edCancel">Avbryt</button>'
              '<button class="pill dark" id="edSave">Spara</button></div>'
              '</div></div>')
    lightbox = ('<div id="lightbox" class="lb" hidden>'
                '<div class="lb-backdrop"></div>'
                '<div class="lb-inner">'
                '<button class="lb-x" id="lbClose" title="Stäng (Esc)">✕</button>'
                '<div class="lb-stage">'
                '<div class="lb-left">'
                '<div class="lb-frame" id="lbFrame"></div>'
                '<div class="lb-bar">'
                '<button type="button" class="lb-open" id="lbReload" data-lb="reload" hidden>↻ Ladda om</button>'
                '<a class="lb-open" id="lbOpen" target="_blank" rel="noopener">Öppna på TikTok ↗</a>'
                '</div>'
                '</div>'
                '<div class="lb-edit" id="lbEdit" hidden></div>'
                '</div>'
                '</div></div>')
    ovbar = ('<div class="ovbar" id="bulkbar" hidden></div>'
             '<div class="ovbar" id="ovbar" hidden></div>'
             '<div class="toast" id="toast"></div>')

    ov_js = json.dumps(ov, ensure_ascii=False).replace("</", "<\\/")
    edit_js = json.dumps(EDITABLE, ensure_ascii=False).replace("</", "<\\/")
    vu_js = json.dumps(video_urls, ensure_ascii=False).replace("</", "<\\/")

    doc = (f'<!doctype html><html lang="sv"><head><meta charset="utf-8">'
           f'<meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<meta name="robots" content="noindex, nofollow, noarchive, nosnippet">'
           f'<title>IQ × TikTok Dashboard</title>'
           f'<link rel="preconnect" href="https://fonts.googleapis.com">'
           f'<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
           f'<link rel="stylesheet" href="https://fonts.googleapis.com/css2?'
           f'family=Bricolage+Grotesque:opsz,wght@12..96,600;12..96,700;12..96,800'
           f'&family=Instrument+Sans:wght@400;500;600;700&display=swap">'
           f'<style>{css}</style>'
           f'</head><body><div class="wrap">'
           f'{header}'
           f'<main class="main">{seg}{tabs}{insikter_panel}{topp_panel}{sok_panel}{justering_panel}</main>'
           f'</div>{editor}{lightbox}{ovbar}'
           f'<script>window.POSTS={data_js};window.HAS_TONE={str(has_tone).lower()};'
           f'window.HAS_OCCASION={str(has_occasion).lower()};'
           f'window.OVERRIDES={ov_js};window.EDITABLE={edit_js};'
           f'window.VIDEOS={vu_js};</script>'
           f'<script>{APP_JS}</script></body></html>')
    with open(OUT_HTML, "w", encoding="utf-8") as f:
        f.write(doc)


if __name__ == "__main__":
    main()

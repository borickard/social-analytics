// Ladda upp de nedladdade videofilerna (iq_tiktok_data/videos/<id>.mp4) till
// Vercel Blob och skriv iq_tiktok_data/video_urls.csv (video_id,url). analyze.py
// bakar in den filen så dashboarden spelar videon från Blob i stället för att
// bädda in TikTok (ingen rate-limit, spelar direkt). Saknas en video i CSV:n
// faller dashboarden tillbaka på TikToks inbäddning.
//
// Körs på din dator (filerna ligger lokalt – de är gitignorade):
//   1) npm install @vercel/blob
//   2) Hämta token: Vercel → ditt projekt → Storage → (skapa/öppna en Blob-store,
//      access = public) → .env.local-fliken visar BLOB_READ_WRITE_TOKEN.
//        export BLOB_READ_WRITE_TOKEN=vercel_blob_rw_xxx
//      (eller: vercel env pull och läs ur .env.local)
//   3) node upload_videos_blob.mjs
//
// Idempotent/återupptagbar: redan uppladdade (finns i video_urls.csv) hoppas
// över, så avbryt och kör igen när du vill. Committa video_urls.csv + pusha
// efteråt så bakas URL:erna in i molnbygget.

import { put } from '@vercel/blob';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DATA_DIR = path.join(HERE, 'iq_tiktok_data');
const VIDEO_DIR = path.join(DATA_DIR, 'videos');
const MANIFEST = path.join(DATA_DIR, 'video_urls.csv');

const token = process.env.BLOB_READ_WRITE_TOKEN;
if (!token) {
  console.error('Sätt BLOB_READ_WRITE_TOKEN först (Vercel → Storage → din Blob-store → .env.local).');
  process.exit(1);
}
if (!fs.existsSync(VIDEO_DIR)) {
  console.error(`Hittar inte ${VIDEO_DIR} – kör scrapern först (den laddar ner videorna).`);
  process.exit(1);
}

const THUMB_DIR = path.join(DATA_DIR, 'thumbnails');
const THUMB_MANIFEST = path.join(DATA_DIR, 'thumb_urls.csv');
// Content-type per filändelse (video + bild).
const CT = { '.mp4': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime',
             '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp' };

function loadManifest(p) {
  const done = new Map(); // id -> url
  if (fs.existsSync(p)) {
    for (const line of fs.readFileSync(p, 'utf8').split(/\r?\n/).slice(1)) {
      const i = line.indexOf(','); if (i < 0) continue;
      const id = line.slice(0, i).trim(), url = line.slice(i + 1).trim();
      if (id && url) done.set(id, url);
    }
  }
  return done;
}
function writeManifest(p, done) {
  const rows = [...done.entries()].sort((a, b) => (a[0] < b[0] ? -1 : 1));
  fs.writeFileSync(p, ['video_id,url', ...rows.map(([id, u]) => `${id},${u}`)].join('\n') + '\n');
}

// Ladda upp alla filer i en mapp till <destPrefix>/<id>.<ext> och skriv manifestet.
// Idempotent: redan uppladdade (i manifestet) hoppas över.
async function uploadDir({ srcDir, destPrefix, manifestPath, label }) {
  if (!fs.existsSync(srcDir)) { console.log(`(${label}: hittar inte ${srcDir}, hoppar över)`); return; }
  const done = loadManifest(manifestPath);
  const files = fs.readdirSync(srcDir).filter(f => CT[path.extname(f).toLowerCase()]);
  const todo = files.filter(f => !done.has(path.basename(f, path.extname(f))));
  console.log(`\n${label}: ${files.length} filer lokalt, ${done.size} redan uppladdade, ${todo.length} att ladda upp.`);
  let n = 0, failed = 0;
  for (const f of todo) {
    const id = path.basename(f, path.extname(f));
    const ext = path.extname(f).toLowerCase();
    try {
      const body = fs.readFileSync(path.join(srcDir, f));
      const { url } = await put(`${destPrefix}/${id}${ext}`, body, {
        access: 'public', addRandomSuffix: false, allowOverwrite: true,
        contentType: CT[ext], token,
      });
      done.set(id, url); n++;
      if (n % 25 === 0) writeManifest(manifestPath, done);   // spara löpande
      console.log(`  [${n}/${todo.length}] ${id}`);
    } catch (e) {
      failed++;
      console.error(`  ! misslyckades för ${id}: ${e && e.message ? e.message : e}`);
    }
  }
  writeManifest(manifestPath, done);
  console.log(`${label}: klart – ${done.size} i ${path.basename(manifestPath)}${failed ? ` (${failed} misslyckades, kör igen för att ta dem)` : ''}.`);
}

await uploadDir({ srcDir: VIDEO_DIR, destPrefix: 'videos', manifestPath: MANIFEST, label: 'Videor' });
await uploadDir({ srcDir: THUMB_DIR, destPrefix: 'thumbnails', manifestPath: THUMB_MANIFEST, label: 'Thumbnails' });
console.log('\nNästa steg: git add iq_tiktok_data/video_urls.csv iq_tiktok_data/thumb_urls.csv && commit && push → bakas in i bygget.');

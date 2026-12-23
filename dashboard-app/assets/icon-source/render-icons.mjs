// Renders the dashboard and companion PNG icons from nous-mark.svg with headless Microsoft Edge (Node standard library
// only; Pillow, through `py -I`, crops to the exact size and sets the colour type). Run from dashboard-app:
//   node assets/icon-source/render-icons.mjs
// Then embed each printed recipe in its PNG as provenance:
//   .claude/skills/impeccable/scripts/impeccable embed-prompt <png> --prompt "<recipe>"
// EDGE overrides the browser path. The mark is drawn by hand: see the <desc> of nous-mark.svg.
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const APP = resolve(HERE, '..', '..');
const EDGE = process.env.EDGE ?? 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe';
const MASTER = readFileSync(join(HERE, 'nous-mark.svg'), 'utf-8');
const MARK = MASTER.match(/<path id="(?:n|ribbon)"[^>]*>/g)?.join('');
if (!MARK || !MARK.includes('id="n"') || !MARK.includes('id="ribbon"')) throw new Error('nous-mark.svg needs <path id="n"> and <path id="ribbon">');

const PLATE = '#12304f';

/** The mark on its plate: `view` units of the 108-unit canvas round its centre (54, 54), corner radius `rx` (0 = full bleed). */
function compose(rx, view, size) {
  const at = 54 - view / 2;
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${at} ${at} ${view} ${view}" width="${size}" height="${size}" style="display:block">` +
    `<rect x="${at}" y="${at}" width="${view}" height="${view}" rx="${rx}" fill="${PLATE}"/>${MARK}</svg>`;
}

/** any: the master (rounded plate, transparent corners, RGBA). maskable: full bleed, the mark inside the 80% safe circle,
 * opaque RGBA. apple: full bleed, opaque RGB (iOS fills transparency with black and rounds the corners itself). */
const KINDS = {
  any: { rx: 13.5, view: 72, mode: 'RGBA', note: 'rounded plate (13.5/72 corners), transparent corners, the mark 45/72 of the side' },
  maskable: { rx: 0, view: 90, mode: 'RGBA-opaque', note: 'full-bleed plate, the mark 45/90 of the side inside the 80% safe circle' },
  'apple-touch': { rx: 0, view: 80, mode: 'RGB', note: 'full-bleed opaque plate, the mark 45/80 of the side' },
};
export const TARGETS = [
  { file: 'public/icons/companion-192.png', size: 192, kind: 'any' },
  { file: 'public/icons/companion-512.png', size: 512, kind: 'any' },
  { file: 'public/icons/companion-maskable-192.png', size: 192, kind: 'maskable' },
  { file: 'public/icons/companion-maskable-512.png', size: 512, kind: 'maskable' },
  { file: 'public/icons/apple-touch-icon.png', size: 180, kind: 'apple-touch' },
];

const PILLOW = `
import sys
from PIL import Image
src, out, size, mode = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
im = Image.open(src)
if im.size[0] < size or im.size[1] < size:
    sys.exit(f'{src} is {im.size}, smaller than {size}x{size}')
im = im.crop((0, 0, size, size))
if mode == 'RGB':
    im = im.convert('RGB')
else:
    im = im.convert('RGBA')
    if mode == 'RGBA-opaque':
        lo = im.getchannel('A').getextrema()[0]
        if lo != 255:
            sys.exit(f'{out}: a full-bleed icon must be opaque, min alpha {lo}')
im.save(out, optimize=True)
`;

function main() {
  const edgeVersion = execFileSync(EDGE, ['--version'], { encoding: 'utf-8' }).trim();
  const work = mkdtempSync(join(tmpdir(), 'nous-icons-'));
  for (const t of TARGETS) {
    const k = KINDS[t.kind];
    const html = join(work, `${t.size}-${t.kind}.html`);
    const shot = join(work, `${t.size}-${t.kind}.png`);
    writeFileSync(html, `<!doctype html><html style="background:transparent"><body style="margin:0;background:transparent">${compose(k.rx, k.view, t.size)}</body></html>`);
    execFileSync(EDGE, ['--headless=new', '--disable-gpu', '--hide-scrollbars', '--default-background-color=00000000',
      '--force-device-scale-factor=1', `--user-data-dir=${join(work, 'edge-profile')}`, `--window-size=${t.size},${t.size}`,
      `--screenshot=${shot}`, pathToFileURL(html).href], { stdio: 'ignore' });
    execFileSync('py', ['-I', '-c', PILLOW, shot, join(APP, t.file), String(t.size), k.mode], { stdio: 'inherit' });
    const recipe = `Rendered by headless ${edgeVersion} from dashboard-app/assets/icon-source/nous-mark.svg at ${t.size}x${t.size} ` +
      `(${t.kind}: ${k.note}; cropped and saved as ${k.mode === 'RGB' ? 'RGB' : 'RGBA'} with Pillow). Mark: a capital N ` +
      `whose right leg is a bookmark ribbon, #eef2f3 and #f2b84b on ${PLATE}, drawn by hand after generated drafts, chosen by ` +
      'the owner on 2026-12-22; no font outline.';
    console.log(`${t.file}\t${recipe}`);
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) main();

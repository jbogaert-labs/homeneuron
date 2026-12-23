// The look of the app: light or dark (per browser), accent colour, background picture and logo (for everybody).
const root = document.documentElement;
const dark = matchMedia('(prefers-color-scheme: dark)');
let look = {};

// Kept per browser. A browser that blocks storage still gets a working page, it only forgets the choice.
export const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* not kept */ } },
};

export const MODES = ['auto', 'light', 'dark'];
export const mode = () => { const m = store.get('lai.mode'); return MODES.includes(m) ? m : 'auto'; };
export function setMode(m) { store.set('lai.mode', m); applyLook(look); }

const rgb = (hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
const hex = (c) => '#' + c.map((v) => Math.round(v).toString(16).padStart(2, '0')).join('');
const luminance = (c) => { const [r, g, b] = c.map((v) => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
const contrast = (a, b) => { const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

// Links in the chosen colour, made darker (or lighter on a dark page) until they can be read: 4.5 to 1.
export function readable(color, panel) {
  const end = luminance(panel) > 0.18 ? 0 : 255;
  for (let k = 0; k <= 1; k += 0.05) { const c = color.map((v) => v + (end - v) * k); if (contrast(c, panel) >= 4.5) return c; }
  return [end, end, end];
}

export function applyLook(next) {
  look = next || {};
  if (mode() === 'auto') root.removeAttribute('data-mode'); else root.dataset.mode = mode();
  const set = (k, v) => (v ? root.style.setProperty(k, v) : root.style.removeProperty(k));
  const c = look.accent ? rgb(look.accent) : null;
  const panel = mode() === 'dark' || (mode() === 'auto' && dark.matches) ? rgb('#171b21') : rgb('#f6f7f9'); // the least contrast of page and panel
  set('--accent', look.accent);
  set('--link', c && hex(readable(c, panel)));
  set('--on-accent', c && (contrast(c, [255, 255, 255]) >= contrast(c, [17, 17, 17]) ? '#ffffff' : '#111111'));
  const picture = look.background_on ? look.background : null;
  root.classList.toggle('pictured', !!picture);
  set('--picture', picture && `url("${picture}")`);
  set('--picture-strength', picture && String((look.background_strength ?? 100) / 100));
  document.querySelector('link[rel=icon]').href = look.logo || '/favicon.svg';
}
dark.addEventListener('change', () => applyLook(look));

// A picture as the server takes it: not larger than needed, and without what a camera adds (such as the place).
export async function shrink(file, size, type) {
  const img = await createImageBitmap(file);
  const k = Math.min(1, size / Math.max(img.width, img.height));
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(img.width * k)); canvas.height = Math.max(1, Math.round(img.height * k));
  canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
  return new Promise((ok, no) => canvas.toBlob((b) => (b ? ok(b) : no(new Error('image'))), type, 0.85));
}

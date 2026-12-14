/* Bộ vẽ biểu đồ của câu trả lời: spec (backend chọn mẫu, số lấy từ bảng kết quả) → SVG.
   Hàm thuần trả chuỗi SVG/HTML: dùng chung cho giao diện React và trang báo cáo đánh giá (đóng gói riêng).
   Màu, chữ lấy từ biến CSS của giao diện (--color-*, --series-*), nên tự theo theme sáng/tối.
   Rê chuột: mỗi điểm/cột có data-tip; vùng rê của biểu đồ đường hiện đường dóng và chấm của mọi chuỗi bằng CSS. */

import { formatValue } from "../format";

export interface ChartSeries { name: string; values: (number | null)[]; role?: string }
export interface ChartSpec {
  kind: string; title: string; subtitle?: string | null; note?: string | null; source?: string;
  x?: { label: string; kind: string; values?: string[]; format?: string | null; unit?: string | null };
  y?: { label: string; format: string | null; unit: string | null };
  series: ChartSeries[]; highlight: number[];
  threshold?: { value: number; label: string; axis?: string } | null;
  rows?: { label: string; values: string[] }; matrix?: (number | null)[][];
  points?: { label: string; x: number; y: number }[];
  bins?: { from: number; to: number; count: number }[];
  steps?: { label: string; value: number; type: "total" | "delta" }[];
  items?: { label: string; a: number; b: number }[]; a_name?: string; b_name?: string;
  delta?: { value: number; pct: number | null } | null;
}

const W = 720;
const SERIES = ["var(--series-1)", "var(--series-2)", "var(--series-3)", "var(--series-4)", "var(--series-5)"];
const MONO = "IBM Plex Mono, ui-monospace, monospace";

const esc = (s: unknown) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]!));
const r1 = (n: number) => Math.round(n * 10) / 10;

export function seriesColor(s: ChartSeries, i: number, n: number) {
  if (s.role === "other" || s.name.startsWith("Khác")) return "var(--series-other)";
  return n === 1 ? "var(--color-accent)" : SERIES[i % SERIES.length];
}

function fmt(v: number | null | undefined, f?: string | null, u?: string | null) {
  if (f === "rank") return v == null ? "—" : `hạng ${v}`;
  return formatValue(v, f ?? null, u ?? null);
}

/** Nhãn trục gọn: 1,2 Tr, 35 N, 12%. */
export function compact(v: number, f?: string | null) {
  if (f === "percent") return `${(v * 100).toLocaleString("vi-VN", { maximumFractionDigits: 1 })}%`;
  if (f === "rank") return String(v);
  const a = Math.abs(v);
  if (a >= 1e9) return `${r1(v / 1e9).toLocaleString("vi-VN")} tỷ`;
  if (a >= 1e6) return `${r1(v / 1e6).toLocaleString("vi-VN")} tr`;
  if (a >= 1e3) return `${r1(v / 1e3).toLocaleString("vi-VN")} N`;
  return v.toLocaleString("vi-VN", { maximumFractionDigits: 2 });
}

/** Vạch chia đẹp: 0, 50, 100… phủ [lo, hi]; trục số đo bắt đầu từ 0 trừ khi có số âm. */
function ticks(lo: number, hi: number, n = 4) {
  if (hi === lo) hi = lo + 1;
  const raw = (hi - lo) / n;
  const p = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * p).find((s) => s >= raw) ?? 10 * p;
  const a = Math.floor(lo / step) * step, b = Math.ceil(hi / step) * step;
  const out: number[] = [];
  for (let t = a; t <= b + step / 2; t += step) out.push(Math.abs(t) < step / 1e6 ? 0 : t);
  return out;
}

const tip = (title: string, lines: string[]) => `data-tip="${esc([title, ...lines].join("\n"))}"`;
const trunc = (s: string, n: number) => (s.length > n ? s.slice(0, n - 1) + "…" : s);

function legendHtml(items: { name: string; color: string; shape?: "line" | "dot" | "box" }[]) {
  if (items.length < 2) return "";
  return `<div class="lv-legend">${items.map((it) => `<span><i class="lv-sw lv-sw-${it.shape ?? "box"}" style="background:${it.color}"></i>${esc(it.name)}</span>`).join("")}</div>`;
}

interface Frame { svg: string; legend?: string; height: number }

// ------------------------------------------------------------------ đường, miền
function lineLike(s: ChartSpec): Frame {
  const xs = s.x?.values ?? [];
  const n = xs.length;
  const stacked = s.kind === "stacked_area";
  const area = s.kind === "area" || stacked;
  const multi = s.series.length > 1;
  const H = 260;
  const stackTop: number[][] = [];
  if (stacked) {
    const acc = new Array(n).fill(0);
    s.series.forEach((se) => { stackTop.push(se.values.map((v, i) => (acc[i] += v ?? 0))); });
  }
  const all = stacked ? stackTop.flat() : s.series.flatMap((x) => x.values.filter((v): v is number => v != null));
  if (s.threshold) all.push(s.threshold.value);
  const lo = Math.min(0, ...all), hiv = Math.max(0, ...all);
  const tk = ticks(lo, hiv);
  const y0 = tk[0], y1 = tk[tk.length - 1];
  const left = Math.max(...tk.map((t) => compact(t, s.y?.format).length)) * 6.6 + 14;
  const pad = { l: left, r: multi ? 112 : 24, t: 22, b: 30 };
  const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
  const X = (i: number) => pad.l + (n === 1 ? iw / 2 : (iw * i) / (n - 1));
  const Y = (v: number) => pad.t + ih * (1 - (v - y0) / (y1 - y0 || 1));
  const f = s.y?.format, u = s.y?.unit;
  let g = "";
  for (const t of tk) {
    g += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${Y(t)}" y2="${Y(t)}" class="${t === 0 ? "lv-base" : "lv-grid"}"/>`;
    g += `<text x="${pad.l - 10}" y="${Y(t) + 4}" text-anchor="end" class="lv-tick">${esc(compact(t, f))}</text>`;
  }
  const every = Math.max(1, Math.ceil(n / 9));
  const hl = new Set(s.highlight);
  xs.forEach((lab, i) => {
    if (i % every === 0 || hl.has(i) || i === n - 1 && n <= 24) g += `<text x="${X(i)}" y="${H - 9}" text-anchor="middle" class="lv-tick${hl.has(i) ? " lv-on" : ""}">${esc(trunc(lab, 10))}</text>`;
  });
  if (s.threshold) {
    g += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${Y(s.threshold.value)}" y2="${Y(s.threshold.value)}" class="lv-thr"/>`;
    g += `<text x="${W - pad.r}" y="${Y(s.threshold.value) - 6}" text-anchor="end" class="lv-thr-t">${esc(s.threshold.label)}</text>`;
  }
  // miền và đường
  s.series.forEach((se, si) => {
    const c = seriesColor(se, si, s.series.length);
    const top = stacked ? stackTop[si] : se.values;
    const bot = stacked ? (si ? stackTop[si - 1] : new Array(n).fill(0)) : null;
    const pts = top.map((v, i) => (v == null ? null : [X(i), Y(v)] as const));
    if (area) {
      const ok = pts.every((p) => p);
      if (ok && pts.length) {
        const upper = pts.map((p) => `${r1(p![0])},${r1(p![1])}`).join(" L");
        const lower = (bot ?? new Array(n).fill(Math.max(y0, 0))).map((v, i) => `${r1(X(i))},${r1(Y(v))}`).reverse().join(" L");
        g += `<path d="M${upper} L${lower} Z" fill="${c}" class="${stacked ? "lv-area-s" : "lv-area"}"/>`;
      }
    }
    let d = "";
    pts.forEach((p) => { d += p ? `${d && !d.endsWith("|") ? "L" : "M"}${r1(p[0])},${r1(p[1])}` : "|"; });
    d.split("|").filter(Boolean).forEach((seg) => { g += `<path d="${seg}" fill="none" stroke="${c}" class="lv-line"/>`; });
  });
  // điểm đánh dấu (một chuỗi): chấm + nhãn số; nhiều điểm cạnh nhau thì nhãn điểm trước nằm dưới
  if (!multi && s.series[0]) {
    const marks = [...s.highlight].sort((a, b) => a - b);
    marks.forEach((i, k) => {
      const v = s.series[0].values[i];
      if (v == null) return;
      const anchor = i > n * 0.82 ? "end" : i < n * 0.18 ? "start" : "middle";
      const ty = k < marks.length - 1 ? Y(v) + 20 : Y(v) - 12;
      g += `<circle cx="${X(i)}" cy="${Y(v)}" r="5" class="lv-dot"/>`;
      g += `<text x="${X(i)}" y="${ty}" text-anchor="${anchor}" class="lv-val">${esc(fmt(v, f, u))}</text>`;
    });
  }
  // nhãn cuối đường (nhiều chuỗi), dãn cách để không chồng
  if (multi) {
    const ends = s.series.map((se, si) => {
      const vals = stacked ? stackTop[si] : se.values;
      let k = vals.length - 1;
      while (k > 0 && vals[k] == null) k--;
      return { name: se.name, y: Y(vals[k] ?? 0), c: seriesColor(se, si, s.series.length) };
    }).sort((a, b) => a.y - b.y);
    for (let i = 1; i < ends.length; i++) ends[i].y = Math.max(ends[i].y, ends[i - 1].y + 14);
    ends.forEach((e) => { g += `<circle cx="${W - pad.r + 10}" cy="${e.y}" r="3.5" fill="${e.c}"/><text x="${W - pad.r + 18}" y="${e.y + 4}" class="lv-lab">${esc(trunc(e.name, 13))}</text>`; });
  }
  // vùng rê: đường dóng + chấm của mọi chuỗi tại kỳ đó
  const band = n > 1 ? iw / (n - 1) : iw;
  xs.forEach((lab, i) => {
    const lines = s.series.map((se) => `${s.series.length > 1 ? se.name + ": " : ""}${fmt(se.values[i], f, u)}`);
    let dots = "";
    s.series.forEach((se, si) => {
      const v = stacked ? stackTop[si][i] : se.values[i];
      if (v != null) dots += `<circle cx="${X(i)}" cy="${Y(v)}" r="4.5" fill="${seriesColor(se, si, s.series.length)}" class="lv-xd"/>`;
    });
    g += `<g class="lv-hz" ${tip(lab, lines)}><rect x="${X(i) - band / 2}" y="${pad.t}" width="${band}" height="${ih}" fill="transparent"/>`
      + `<line x1="${X(i)}" x2="${X(i)}" y1="${pad.t}" y2="${pad.t + ih}" class="lv-xh"/>${dots}</g>`;
  });
  const legend = multi ? legendHtml(s.series.map((se, si) => ({ name: se.name, color: seriesColor(se, si, s.series.length), shape: area ? "box" : "line" }))) : "";
  return { svg: g, legend, height: H };
}

// ------------------------------------------------------------------ cột đứng (đơn, nhóm, chồng, chồng 100%)
function columns(s: ChartSpec): Frame {
  const xs = s.x?.values ?? [];
  const n = xs.length;
  const mode = s.kind === "grouped_bar" ? "grouped" : s.kind === "stacked_bar" ? "stacked" : s.kind === "stacked_bar_100" ? "pct" : "single";
  const ns = s.series.length;
  const totals = xs.map((_, i) => s.series.reduce((a, se) => a + (se.values[i] ?? 0), 0));
  const val = (se: ChartSeries, i: number) => (mode === "pct" ? (totals[i] ? (se.values[i] ?? 0) / totals[i] : 0) : se.values[i]);
  const f = mode === "pct" ? "percent" : s.y?.format, u = mode === "pct" ? null : s.y?.unit;
  const all = mode === "stacked" ? totals : mode === "pct" ? [1] : s.series.flatMap((se) => se.values.filter((v): v is number => v != null));
  if (s.threshold) all.push(s.threshold.value);
  const tk = ticks(Math.min(0, ...all), Math.max(0, ...all));
  const y0 = tk[0], y1 = tk[tk.length - 1];
  const H = 260;
  const left = Math.max(...tk.map((t) => compact(t, f).length)) * 6.6 + 14;
  const pad = { l: left, r: 20, t: 26, b: 34 };
  const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
  const bandW = iw / n;
  const Y = (v: number) => pad.t + ih * (1 - (v - y0) / (y1 - y0 || 1));
  const hl = new Set(s.highlight);
  let g = "";
  for (const t of tk) {
    g += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${Y(t)}" y2="${Y(t)}" class="${t === 0 ? "lv-base" : "lv-grid"}"/>`;
    g += `<text x="${pad.l - 10}" y="${Y(t) + 4}" text-anchor="end" class="lv-tick">${esc(compact(t, f))}</text>`;
  }
  const maxLab = Math.max(4, Math.floor(bandW / 6.4));
  xs.forEach((lab, i) => {
    const cx = pad.l + bandW * (i + 0.5);
    g += `<text x="${cx}" y="${H - 12}" text-anchor="middle" class="lv-tick${hl.has(i) ? " lv-on" : ""}">${esc(trunc(lab, maxLab))}</text>`;
    const groupW = Math.min(bandW * 0.72, mode === "grouped" ? 30 * ns : 64);
    let acc = 0;
    s.series.forEach((se, si) => {
      const v = val(se, i);
      if (v == null) return;
      const w = mode === "grouped" ? groupW / ns - 2 : groupW;
      const x = mode === "grouped" ? cx - groupW / 2 + si * (groupW / ns) + 1 : cx - groupW / 2;
      const base = mode === "stacked" || mode === "pct" ? acc : 0;
      const top = base + v;
      acc = top;
      const yTop = Y(Math.max(top, base)), yBot = Y(Math.min(top, base));
      const h = Math.max(yBot - yTop, 1);
      const muted = mode === "single" && hl.size > 0 && !hl.has(i);
      const color = mode === "single" ? (muted ? "var(--color-accent-line)" : "var(--color-accent)") : seriesColor(se, si, ns);
      const rounded = mode === "single" || mode === "grouped" || si === ns - 1;
      const path = rounded && h > 4
        ? `M${x},${yBot} V${yTop + 4} q0,-4 4,-4 h${w - 8} q4,0 4,4 V${yBot} Z`
        : `M${x},${yBot} V${yTop} h${w} V${yBot} Z`;
      const lines = [`${ns > 1 ? se.name + ": " : ""}${fmt(se.values[i], s.y?.format, s.y?.unit)}`];
      if (mode === "pct" || mode === "stacked") lines.push(`${fmt(totals[i] ? (se.values[i] ?? 0) / totals[i] : 0, "percent", null)} của tổng`);
      g += `<path d="${path}" fill="${color}" class="lv-bar" ${tip(lab, lines)}/>`;
      if (mode === "single" && n <= 12) {
        g += `<text x="${x + w / 2}" y="${yTop - 7}" text-anchor="middle" class="lv-val${muted ? " lv-mute" : ""}">${esc(fmt(v, f, u))}</text>`;
      }
    });
  });
  if (s.threshold) {
    g += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${Y(s.threshold.value)}" y2="${Y(s.threshold.value)}" class="lv-thr"/>`;
    g += `<text x="${W - pad.r}" y="${Y(s.threshold.value) - 6}" text-anchor="end" class="lv-thr-t">${esc(s.threshold.label)}</text>`;
  }
  if (s.delta && n === 2 && s.delta.pct != null) {
    const up = s.delta.value >= 0;
    g += `<text x="${pad.l + bandW}" y="${pad.t + 4}" text-anchor="middle" class="lv-delta ${up ? "lv-up" : "lv-down"}">${up ? "▲" : "▼"} ${esc(Math.abs(s.delta.pct).toLocaleString("vi-VN", { maximumFractionDigits: 1 }))}%</text>`;
  }
  const legend = ns > 1 ? legendHtml(s.series.map((se, si) => ({ name: se.name, color: seriesColor(se, si, ns) }))) : "";
  return { svg: g, legend, height: H };
}

// ------------------------------------------------------------------ cột ngang xếp hạng
function hbars(s: ChartSpec): Frame {
  const xs = s.x?.values ?? [];
  const vals = s.series[0]?.values ?? [];
  const f = s.y?.format, u = s.y?.unit;
  const row = 26;
  const labW = Math.min(170, Math.max(...xs.map((x) => x.length)) * 6.8 + 12);
  const valW = Math.max(...vals.map((v) => fmt(v, f, u).length)) * 6.6 + 16;
  const H = xs.length * row + 18;
  const nums = vals.filter((v): v is number => v != null);
  const lo = Math.min(0, ...nums, s.threshold?.value ?? 0), hi = Math.max(0, ...nums, s.threshold?.value ?? 0);
  const x0 = labW + 8, x1 = W - valW;
  const X = (v: number) => x0 + ((v - lo) / (hi - lo || 1)) * (x1 - x0 - 8);
  const hl = new Set(s.highlight);
  let g = "";
  xs.forEach((lab, i) => {
    const v = vals[i];
    const y = 6 + i * row;
    const on = hl.size === 0 || hl.has(i);
    g += `<g class="lv-row" ${tip(lab, [fmt(v, f, u)])}><rect x="0" y="${y - 2}" width="${W}" height="${row}" class="lv-rowbg"/>`;
    g += `<text x="${labW}" y="${y + row / 2 + 2}" text-anchor="end" class="lv-cat${on && hl.size ? " lv-on" : ""}">${esc(trunc(lab, 26))}</text>`;
    if (v != null) {
      const a = X(Math.min(0, v)), b = X(Math.max(0, v));
      const w = Math.max(b - a, 2);
      g += `<rect x="${a}" y="${y + 4}" width="${w}" height="${row - 12}" rx="3" fill="${on ? "var(--color-accent)" : "var(--color-accent-line)"}" class="lv-bar"/>`;
      g += `<text x="${b + 8}" y="${y + row / 2 + 2}" class="lv-val${on ? "" : " lv-mute"}">${esc(fmt(v, f, u))}</text>`;
    }
    g += "</g>";
  });
  if (s.threshold) {
    const tx = X(s.threshold.value);
    g += `<line x1="${tx}" x2="${tx}" y1="0" y2="${H - 14}" class="lv-thr"/><text x="${tx + 4}" y="${H - 2}" class="lv-thr-t">${esc(s.threshold.label)}</text>`;
  }
  return { svg: g, height: H };
}

// ------------------------------------------------------------------ bản đồ nhiệt
function heatmap(s: ChartSpec): Frame {
  const xs = s.x?.values ?? [], ys = s.rows?.values ?? [];
  const m = s.matrix ?? [];
  const f = s.y?.format, u = s.y?.unit;
  const nums = m.flat().filter((v): v is number => v != null);
  const lo = Math.min(...nums), hi = Math.max(...nums);
  const labW = Math.min(150, Math.max(...ys.map((y) => y.length)) * 6.8 + 14);
  const top = 30;
  const cw = (W - labW - 10) / Math.max(xs.length, 1);
  const ch = Math.min(34, Math.max(22, cw * 0.62));
  const H = top + ys.length * ch + 40;
  const show = xs.length <= 12 && cw > 44;
  let g = "";
  xs.forEach((x, j) => { g += `<text x="${labW + cw * (j + 0.5)}" y="${top - 10}" text-anchor="middle" class="lv-tick">${esc(trunc(x, Math.max(3, Math.floor(cw / 6.4))))}</text>`; });
  ys.forEach((y, i) => {
    g += `<text x="${labW - 8}" y="${top + ch * i + ch / 2 + 4}" text-anchor="end" class="lv-cat">${esc(trunc(y, 22))}</text>`;
    xs.forEach((x, j) => {
      const v = m[i]?.[j];
      const t = v == null ? 0 : (v - lo) / (hi - lo || 1);
      const cx = labW + cw * j, cy = top + ch * i;
      g += `<g ${tip(`${y}, ${x}`, [fmt(v, f, u)])} class="lv-cellg"><rect x="${cx + 1}" y="${cy + 1}" width="${cw - 2}" height="${ch - 2}" rx="3"
        fill="${v == null ? "var(--color-sunk)" : "var(--color-accent)"}" fill-opacity="${v == null ? 1 : r1(0.1 + 0.9 * t)}" class="lv-cell"/>`;
      if (show && v != null) g += `<text x="${cx + cw / 2}" y="${cy + ch / 2 + 4}" text-anchor="middle" class="lv-cellt" fill="${t > 0.55 ? "#fff" : "var(--color-ink-2)"}">${esc(compact(v, f))}</text>`;
      g += "</g>";
    });
  });
  // thang màu
  const ly = H - 22, lx = labW, lw = 180;
  g += `<defs><linearGradient id="lvhm" x1="0" x2="1"><stop offset="0" stop-color="var(--color-accent)" stop-opacity="0.1"/><stop offset="1" stop-color="var(--color-accent)" stop-opacity="1"/></linearGradient></defs>`;
  g += `<rect x="${lx}" y="${ly}" width="${lw}" height="8" rx="4" fill="url(#lvhm)"/><text x="${lx}" y="${ly + 22}" class="lv-tick">${esc(compact(lo, f))}</text><text x="${lx + lw}" y="${ly + 22}" text-anchor="end" class="lv-tick">${esc(compact(hi, f))}</text>`;
  return { svg: g, height: H + 6 };
}

// ------------------------------------------------------------------ điểm phân tán
function scatter(s: ChartSpec): Frame {
  const pts = s.points ?? [];
  const fx = s.x?.format, ux = s.x?.unit, fy = s.y?.format, uy = s.y?.unit;
  const H = 300;
  const tx = ticks(Math.min(0, ...pts.map((p) => p.x)), Math.max(...pts.map((p) => p.x)));
  const ty = ticks(Math.min(0, ...pts.map((p) => p.y)), Math.max(...pts.map((p) => p.y)));
  const left = Math.max(...ty.map((t) => compact(t, fy).length)) * 6.6 + 16;
  const pad = { l: left, r: 24, t: 16, b: 44 };
  const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
  const X = (v: number) => pad.l + ((v - tx[0]) / (tx[tx.length - 1] - tx[0] || 1)) * iw;
  const Y = (v: number) => pad.t + ih * (1 - (v - ty[0]) / (ty[ty.length - 1] - ty[0] || 1));
  let g = "";
  ty.forEach((t) => { g += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${Y(t)}" y2="${Y(t)}" class="${t === 0 ? "lv-base" : "lv-grid"}"/><text x="${pad.l - 10}" y="${Y(t) + 4}" text-anchor="end" class="lv-tick">${esc(compact(t, fy))}</text>`; });
  tx.forEach((t) => { g += `<text x="${X(t)}" y="${pad.t + ih + 18}" text-anchor="middle" class="lv-tick">${esc(compact(t, fx))}</text>`; });
  g += `<text x="${pad.l + iw / 2}" y="${H - 6}" text-anchor="middle" class="lv-axis">${esc(s.x?.label)}</text>`;
  g += `<text x="${pad.l}" y="${pad.t - 4}" class="lv-axis">${esc(s.y?.label)}</text>`;
  const hl = new Set(s.highlight);
  // nhãn tên cho điểm nổi bật: điểm được nhắc, cao nhất theo mỗi trục
  const named = new Set<number>(hl);
  const byY = pts.map((_, i) => i).sort((a, b) => pts[b].y - pts[a].y);
  const byX = pts.map((_, i) => i).sort((a, b) => pts[b].x - pts[a].x);
  [byY[0], byY[1], byX[0], byX[1]].forEach((i) => i !== undefined && named.add(i));
  pts.forEach((p, i) => {
    const on = hl.size === 0 || hl.has(i);
    g += `<circle cx="${X(p.x)}" cy="${Y(p.y)}" r="${hl.has(i) ? 6 : 5}" class="lv-pt${on ? "" : " lv-pt-mute"}" ${tip(p.label, [`${s.x?.label}: ${fmt(p.x, fx, ux)}`, `${s.y?.label}: ${fmt(p.y, fy, uy)}`])}/>`;
    if (named.has(i) && p.label) g += `<text x="${X(p.x) + 8}" y="${Y(p.y) - 7}" class="lv-lab">${esc(trunc(p.label, 16))}</text>`;
  });
  return { svg: g, height: H };
}

// ------------------------------------------------------------------ histogram
function histogram(s: ChartSpec): Frame {
  const bins = s.bins ?? [];
  const f = s.x?.format, u = s.x?.unit;
  const H = 240;
  const ty = ticks(0, Math.max(...bins.map((b) => b.count)));
  const left = Math.max(...ty.map((t) => String(t).length)) * 6.6 + 16;
  const pad = { l: left, r: 20, t: 18, b: 40 };
  const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
  const lo = bins[0]?.from ?? 0, hi = bins[bins.length - 1]?.to ?? 1;
  const X = (v: number) => pad.l + ((v - lo) / (hi - lo || 1)) * iw;
  const Y = (v: number) => pad.t + ih * (1 - v / (ty[ty.length - 1] || 1));
  let g = "";
  ty.forEach((t) => { g += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${Y(t)}" y2="${Y(t)}" class="${t === 0 ? "lv-base" : "lv-grid"}"/><text x="${pad.l - 10}" y="${Y(t) + 4}" text-anchor="end" class="lv-tick">${t}</text>`; });
  bins.forEach((b) => {
    const x = X(b.from) + 1, w = Math.max(X(b.to) - X(b.from) - 2, 1);
    g += `<rect x="${x}" y="${Y(b.count)}" width="${w}" height="${Math.max(Y(0) - Y(b.count), 0)}" rx="2" fill="var(--color-accent)" class="lv-bar" ${tip(`${fmt(b.from, f, u)} – ${fmt(b.to, f, u)}`, [`${b.count.toLocaleString("vi-VN")} dòng`])}/>`;
  });
  const xt = ticks(lo, hi, 6).filter((t) => t >= lo && t <= hi);
  xt.forEach((t) => { g += `<text x="${X(t)}" y="${pad.t + ih + 18}" text-anchor="middle" class="lv-tick">${esc(compact(t, f))}</text>`; });
  g += `<text x="${pad.l + iw / 2}" y="${H - 4}" text-anchor="middle" class="lv-axis">${esc(s.x?.label)}</text>`;
  if (s.threshold) {
    const x = X(s.threshold.value);
    g += `<line x1="${x}" x2="${x}" y1="${pad.t}" y2="${pad.t + ih}" class="lv-thr"/><text x="${x + 5}" y="${pad.t + 10}" class="lv-thr-t">${esc(s.threshold.label)}</text>`;
  }
  return { svg: g, height: H };
}

// ------------------------------------------------------------------ dumbbell
function dumbbell(s: ChartSpec): Frame {
  const xs = s.x?.values ?? [];
  const [A, B] = s.series;
  const f = s.y?.format, u = s.y?.unit;
  const row = 28;
  const labW = Math.min(170, Math.max(...xs.map((x) => x.length)) * 6.8 + 12);
  const H = xs.length * row + 30;
  const nums = [...A.values, ...B.values].filter((v): v is number => v != null);
  const tk = ticks(Math.min(0, ...nums), Math.max(...nums));
  const x0 = labW + 14, x1 = W - 24;
  const X = (v: number) => x0 + ((v - tk[0]) / (tk[tk.length - 1] - tk[0] || 1)) * (x1 - x0);
  let g = "";
  tk.forEach((t) => { g += `<line x1="${X(t)}" x2="${X(t)}" y1="0" y2="${H - 24}" class="${t === 0 ? "lv-base" : "lv-grid"}"/><text x="${X(t)}" y="${H - 8}" text-anchor="middle" class="lv-tick">${esc(compact(t, f))}</text>`; });
  const hl = new Set(s.highlight);
  xs.forEach((lab, i) => {
    const a = A.values[i], b = B.values[i];
    const y = 6 + i * row + row / 2;
    g += `<g ${tip(lab, [`${A.name}: ${fmt(a, f, u)}`, `${B.name}: ${fmt(b, f, u)}`])} class="lv-row"><rect x="0" y="${y - row / 2}" width="${W}" height="${row}" class="lv-rowbg"/>`;
    g += `<text x="${labW}" y="${y + 4}" text-anchor="end" class="lv-cat${hl.has(i) ? " lv-on" : ""}">${esc(trunc(lab, 26))}</text>`;
    if (a != null && b != null) g += `<line x1="${X(a)}" x2="${X(b)}" y1="${y}" y2="${y}" class="lv-db"/>`;
    if (a != null) g += `<circle cx="${X(a)}" cy="${y}" r="6" fill="var(--series-2)" class="lv-ring"/>`;
    if (b != null) g += `<circle cx="${X(b)}" cy="${y}" r="6" fill="var(--series-1)" class="lv-ring"/>`;
    g += "</g>";
  });
  return { svg: g, legend: legendHtml([{ name: A.name, color: "var(--series-2)", shape: "dot" }, { name: B.name, color: "var(--series-1)", shape: "dot" }]), height: H };
}

// ------------------------------------------------------------------ thác nước
function waterfall(s: ChartSpec): Frame {
  const st = s.steps ?? [];
  const f = s.y?.format, u = s.y?.unit;
  let run = 0;
  const bars = st.map((x) => {
    if (x.type === "total") { run = x.value; return { ...x, a: 0, b: x.value }; }
    const a = run; run += x.value; return { ...x, a, b: run };
  });
  const all = bars.flatMap((b) => [b.a, b.b]);
  const tk = ticks(Math.min(0, ...all), Math.max(...all));
  const H = 280;
  const left = Math.max(...tk.map((t) => compact(t, f).length)) * 6.6 + 14;
  const pad = { l: left, r: 16, t: 26, b: 40 };
  const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
  const bw = iw / bars.length;
  const Y = (v: number) => pad.t + ih * (1 - (v - tk[0]) / (tk[tk.length - 1] - tk[0] || 1));
  let g = "";
  tk.forEach((t) => { g += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${Y(t)}" y2="${Y(t)}" class="${t === 0 ? "lv-base" : "lv-grid"}"/><text x="${pad.l - 10}" y="${Y(t) + 4}" text-anchor="end" class="lv-tick">${esc(compact(t, f))}</text>`; });
  bars.forEach((b, i) => {
    const x = pad.l + bw * i + bw * 0.16, w = bw * 0.68;
    const top = Y(Math.max(b.a, b.b)), bot = Y(Math.min(b.a, b.b));
    const color = b.type === "total" ? "var(--color-neutral-solid)" : b.value >= 0 ? "var(--series-1)" : "var(--series-2)";
    const label = b.type === "total" ? fmt(b.value, f, u) : `${b.value >= 0 ? "+" : "−"}${fmt(Math.abs(b.value), f, u)}`;
    g += `<rect x="${x}" y="${top}" width="${w}" height="${Math.max(bot - top, 1.5)}" rx="3" fill="${color}" class="lv-bar" ${tip(b.label, [label])}/>`;
    const short = b.type === "total" ? compact(b.value, f) : `${b.value >= 0 ? "+" : "−"}${compact(Math.abs(b.value), f)}`;
    g += `<text x="${x + w / 2}" y="${top - 7}" text-anchor="middle" class="lv-val lv-sm">${esc(short)}</text>`;
    g += `<text x="${x + w / 2}" y="${H - 22}" text-anchor="middle" class="lv-tick${b.type === "total" ? " lv-on" : ""}">${esc(trunc(b.label, Math.max(5, Math.floor(bw / 6.2))))}</text>`;
    if (i < bars.length - 1) g += `<line x1="${x + w}" x2="${x + bw}" y1="${Y(b.b)}" y2="${Y(b.b)}" class="lv-conn"/>`;
  });
  return { svg: g, legend: legendHtml([{ name: "Tăng", color: "var(--series-1)" }, { name: "Giảm", color: "var(--series-2)" }, { name: "Tổng kỳ", color: "var(--color-neutral-solid)" }]), height: H };
}

// ------------------------------------------------------------------ dốc thứ hạng
function slope(s: ChartSpec): Frame {
  const it = s.items ?? [];
  const maxRank = Math.max(...it.flatMap((x) => [x.a, x.b]), 2);
  const H = Math.max(200, Math.min(380, maxRank * 22 + 60));
  const xa = 250, xb = W - 250, top = 34, bot = H - 16;
  const Y = (r: number) => top + ((r - 1) / (maxRank - 1 || 1)) * (bot - top);
  const hl = new Set(s.highlight);
  let g = `<text x="${xa}" y="16" text-anchor="middle" class="lv-axis">${esc(s.a_name)}</text><text x="${xb}" y="16" text-anchor="middle" class="lv-axis">${esc(s.b_name)}</text>`;
  g += `<line x1="${xa}" x2="${xa}" y1="${top - 8}" y2="${bot + 6}" class="lv-grid"/><line x1="${xb}" x2="${xb}" y1="${top - 8}" y2="${bot + 6}" class="lv-grid"/>`;
  it.forEach((x, i) => {
    const on = hl.size === 0 || hl.has(i);
    const c = on ? (x.b < x.a ? "var(--series-1)" : x.b > x.a ? "var(--series-2)" : "var(--color-muted)") : "var(--color-accent-line)";
    g += `<g ${tip(x.label, [`${s.a_name}: hạng ${x.a}`, `${s.b_name}: hạng ${x.b}`])} class="lv-sl${on ? " lv-sl-on" : ""}">`;
    g += `<line x1="${xa}" x2="${xb}" y1="${Y(x.a)}" y2="${Y(x.b)}" stroke="${c}" class="lv-sline"/>`;
    g += `<circle cx="${xa}" cy="${Y(x.a)}" r="4.5" fill="${c}"/><circle cx="${xb}" cy="${Y(x.b)}" r="4.5" fill="${c}"/>`;
    g += `<text x="${xa - 10}" y="${Y(x.a) + 4}" text-anchor="end" class="lv-cat${on && hl.size ? " lv-on" : ""}">${esc(trunc(x.label, 24))}  ${x.a}</text>`;
    g += `<text x="${xb + 10}" y="${Y(x.b) + 4}" class="lv-cat${on && hl.size ? " lv-on" : ""}">${x.b}  ${esc(trunc(x.label, 24))}</text></g>`;
  });
  return { svg: g, legend: legendHtml([{ name: "Lên hạng", color: "var(--series-1)", shape: "line" }, { name: "Xuống hạng", color: "var(--series-2)", shape: "line" }]), height: H };
}

const RENDER: Record<string, (s: ChartSpec) => Frame> = {
  line: lineLike, area: lineLike, stacked_area: lineLike, bar: columns, grouped_bar: columns, stacked_bar: columns,
  stacked_bar_100: columns, hbar: hbars, heatmap, scatter, histogram, dumbbell, waterfall, slope,
};

export const KIND_VI: Record<string, string> = {
  line: "Xu hướng", area: "Xu hướng", stacked_area: "Cơ cấu theo thời gian", bar: "So sánh", grouped_bar: "So sánh theo nhóm",
  stacked_bar: "Cơ cấu", stacked_bar_100: "Tỷ trọng", hbar: "Xếp hạng", heatmap: "Hai chiều", scatter: "Tương quan",
  histogram: "Phân bố", dumbbell: "Chênh lệch", waterfall: "Đóng góp vào thay đổi", slope: "Đổi thứ hạng",
};

/** HTML của một biểu đồ (tiêu đề, chú giải, SVG). Kiểu lạ thì trả chuỗi rỗng. */
export function renderChart(spec: ChartSpec): string {
  const r = RENDER[spec.kind];
  if (!r) return "";
  let fr: Frame;
  try { fr = r(spec); } catch { return ""; }
  const sub = [spec.subtitle, spec.y?.unit && spec.y?.format === "currency" ? `đơn vị ${spec.y.unit}` : null].filter(Boolean).join(", ");
  return `<figure class="lv-chart" data-kind="${esc(spec.kind)}">
<figcaption class="lv-head"><div><span class="lv-kind">${esc(KIND_VI[spec.kind] ?? "")}</span><span class="lv-title">${esc(spec.title)}</span></div>
${sub || spec.note ? `<span class="lv-sub">${esc([sub, spec.note].filter(Boolean).join(". "))}</span>` : ""}</figcaption>
${fr.legend ?? ""}
<svg viewBox="0 0 ${W} ${fr.height}" class="lv-svg" role="img" aria-label="${esc(spec.title)}">${fr.svg}</svg>
<div class="lv-tip" hidden></div></figure>`;
}

/** Gắn tooltip cho một vùng chứa biểu đồ (rê chuột lên phần tử có data-tip). Trả hàm gỡ. */
export function attachTips(root: HTMLElement): () => void {
  const onMove = (e: MouseEvent) => {
    const fig = (e.target as Element).closest?.(".lv-chart") as HTMLElement | null;
    const host = (e.target as Element).closest?.("[data-tip]") as HTMLElement | null;
    root.querySelectorAll<HTMLElement>(".lv-tip").forEach((t) => { if (!fig || !fig.contains(t) || !host) t.hidden = true; });
    if (!fig || !host) return;
    const tipEl = fig.querySelector<HTMLElement>(".lv-tip");
    if (!tipEl) return;
    const [title, ...lines] = (host.getAttribute("data-tip") ?? "").split("\n");
    tipEl.innerHTML = `<b>${esc(title)}</b>${lines.map((l) => `<span>${esc(l)}</span>`).join("")}`;
    tipEl.hidden = false;
    const box = fig.getBoundingClientRect();
    const x = e.clientX - box.left, y = e.clientY - box.top;
    const tw = tipEl.offsetWidth;
    tipEl.style.left = `${Math.min(Math.max(x + 14, 4), box.width - tw - 4)}px`;
    tipEl.style.top = `${Math.max(y - tipEl.offsetHeight - 12, 4)}px`;
  };
  const onLeave = () => root.querySelectorAll<HTMLElement>(".lv-tip").forEach((t) => (t.hidden = true));
  root.addEventListener("mousemove", onMove);
  root.addEventListener("mouseleave", onLeave);
  return () => { root.removeEventListener("mousemove", onMove); root.removeEventListener("mouseleave", onLeave); };
}

/** CSS của biểu đồ (dùng chung giao diện và trang báo cáo). */
export const CHART_CSS = `
.lv-chart{position:relative;margin:0;display:flex;flex-direction:column;gap:10px;padding:16px 18px 12px;border:1px solid var(--color-line);border-radius:12px;background:var(--color-panel)}
.lv-head{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:4px 16px}
.lv-head>div{display:flex;flex-direction:column;gap:2px}
.lv-kind{font-size:11px;letter-spacing:.04em;text-transform:uppercase;color:var(--color-faint);font-family:${MONO}}
.lv-title{font-size:14px;font-weight:600;color:var(--color-ink)}
.lv-sub{font-size:12px;color:var(--color-dim)}
.lv-legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:12px;color:var(--color-muted)}
.lv-legend span{display:inline-flex;align-items:center;gap:6px}
.lv-sw{display:inline-block}.lv-sw-box{width:10px;height:10px;border-radius:3px}.lv-sw-line{width:14px;height:3px;border-radius:2px}.lv-sw-dot{width:10px;height:10px;border-radius:50%}
.lv-svg{width:100%;height:auto;overflow:visible;display:block}
.lv-grid{stroke:var(--color-line);stroke-width:1}.lv-base{stroke:var(--color-line-strong);stroke-width:1}
.lv-tick{font:11.5px ${MONO};fill:var(--color-faint)}.lv-tick.lv-on{fill:var(--color-ink);font-weight:600}
.lv-axis{font-size:11.5px;fill:var(--color-muted)}
.lv-cat{font-size:12.5px;fill:var(--color-ink-2)}.lv-cat.lv-on{fill:var(--color-ink);font-weight:600}
.lv-lab{font-size:12px;fill:var(--color-ink-2)}
.lv-val{font:12px ${MONO};fill:var(--color-ink)}.lv-val.lv-mute{fill:var(--color-faint)}.lv-sm{font-size:10.5px}
.lv-line{stroke-width:2.25;stroke-linejoin:round;stroke-linecap:round}
.lv-area{fill-opacity:.16}.lv-area-s{fill-opacity:.78;stroke:var(--color-panel);stroke-width:1}
.lv-dot{fill:var(--color-accent);stroke:var(--color-panel);stroke-width:2.5}
.lv-thr{stroke:var(--color-muted);stroke-dasharray:5 4;stroke-width:1.25}.lv-thr-t{font-size:11px;fill:var(--color-muted)}
.lv-bar{transition:opacity .12s}.lv-bar:hover{opacity:.82}
.lv-hz .lv-xh,.lv-hz .lv-xd{opacity:0;transition:opacity .08s}.lv-hz:hover .lv-xh,.lv-hz:hover .lv-xd{opacity:1}
.lv-xh{stroke:var(--color-edge);stroke-width:1}.lv-xd{stroke:var(--color-panel);stroke-width:2}
.lv-rowbg{fill:transparent}.lv-row:hover .lv-rowbg{fill:var(--color-hover-soft)}
.lv-cell{transition:stroke .1s}.lv-cellg:hover .lv-cell{stroke:var(--color-ink);stroke-width:1.5}.lv-cellt{font:10.5px ${MONO};pointer-events:none}
.lv-pt{fill:var(--color-accent);fill-opacity:.78;stroke:var(--color-panel);stroke-width:1.5}.lv-pt:hover{fill-opacity:1;stroke:var(--color-ink)}.lv-pt-mute{fill:var(--color-accent-line)}
.lv-db{stroke:var(--color-line-strong);stroke-width:3;stroke-linecap:round}.lv-ring{stroke:var(--color-panel);stroke-width:2}
.lv-conn{stroke:var(--color-edge);stroke-dasharray:3 3}
.lv-sline{stroke-width:2.25}.lv-sl{opacity:.9}.lv-sl:hover{opacity:1}.lv-sl:hover .lv-sline{stroke-width:3.5}
.lv-delta{font:600 13px ${MONO}}.lv-up{fill:var(--series-1)}.lv-down{fill:var(--series-2)}
.lv-tip{position:absolute;z-index:5;pointer-events:none;display:flex;flex-direction:column;gap:2px;min-width:120px;max-width:260px;padding:8px 10px;border-radius:8px;border:1px solid var(--color-line-strong);background:var(--color-surface);box-shadow:0 8px 24px rgba(0,0,0,.22);font-size:12px;color:var(--color-ink-2)}
.lv-tip[hidden]{display:none}.lv-tip b{font-weight:600;color:var(--color-ink)}.lv-tip span{font-family:${MONO}}
`;

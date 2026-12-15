#!/usr/bin/env node
// Pulls GitHub traffic (views + clones) for every public repo the account owns,
// accumulates it into .github/traffic-data.json (GitHub's API only exposes a
// rolling 14-day window, so history has to be persisted run over run), and
// regenerates the "Reach" section of README.md between the TRAFFIC markers.
//
// `node update-traffic.mjs --render-only` skips the API and redraws the README
// section and chart from the saved data (handy for checking a style change).

import { readFileSync, writeFileSync, existsSync, mkdirSync } from "node:fs";
import { dirname } from "node:path";

const USERNAME = process.env.GITHUB_USERNAME;
const TOKEN = process.env.TRAFFIC_TOKEN;
const DATA_PATH = ".github/traffic-data.json";
const README_PATH = "README.md";
const CHART_PATH = ".github/assets/traffic-chart.svg";
const FONT_DIR = ".github/assets/fonts";
const MIN_UNIQUE_VISITORS = 5;
const START_MARKER = "<!-- TRAFFIC:START -->";
const END_MARKER = "<!-- TRAFFIC:END -->";

const RENDER_ONLY = process.argv.includes("--render-only");

// The chart is a black card in the header's "noir" look, shown as-is on both
// GitHub themes. The lavender is the terminal accent (#b4a7d6) moved to the
// nearest step that passes the dataviz skill's validator on #000 (lightness
// band, chroma floor, 7.5:1 contrast). Text inks are 6:1 or more; grid and
// axis stay hairlines one step off the surface.
const CHART = {
  surface: "#000000",
  primaryInk: "#e6e6e6",
  secondaryInk: "#8a8a8a",
  gridline: "#262626",
  baseline: "#3a3a3a",
  series: "#a48fd6",
};

if (!RENDER_ONLY && !USERNAME) {
  console.error("Missing GITHUB_USERNAME env var.");
  process.exit(1);
}
if (!RENDER_ONLY && !TOKEN) {
  console.error("Missing TRAFFIC_TOKEN secret.");
  process.exit(1);
}

const headers = {
  Authorization: `Bearer ${TOKEN}`,
  Accept: "application/vnd.github+json",
  "X-GitHub-Api-Version": "2022-11-28",
  "User-Agent": `${USERNAME}-traffic-script`,
};

async function ghGet(url) {
  const res = await fetch(url, { headers });
  if (!res.ok) {
    throw new Error(`GET ${url} -> ${res.status} ${await res.text()}`);
  }
  return res.json();
}

async function listOwnedPublicRepos() {
  const repos = [];
  let page = 1;
  for (;;) {
    const batch = await ghGet(
      `https://api.github.com/user/repos?affiliation=owner&visibility=public&per_page=100&page=${page}`,
    );
    repos.push(...batch);
    if (batch.length < 100) break;
    page += 1;
  }
  return repos.filter((r) => !r.fork && r.owner.login === USERNAME);
}

function loadData() {
  if (existsSync(DATA_PATH)) {
    return JSON.parse(readFileSync(DATA_PATH, "utf8"));
  }
  return { startedAt: new Date().toISOString(), repos: {} };
}

// Each day's count/uniques from GitHub is an absolute value for that date, not
// a delta, so overwriting by date is idempotent no matter how often this runs.
function mergeDaily(target, entries, countKey, uniqueKey) {
  for (const e of entries) {
    const date = e.timestamp.slice(0, 10);
    target[date] = target[date] || { views: 0, uniqueViews: 0, clones: 0, uniqueClones: 0 };
    target[date][countKey] = e.count;
    target[date][uniqueKey] = e.uniques;
  }
}

function summarize(repoData) {
  let views = 0, uniqueViews = 0, clones = 0, uniqueClones = 0;
  for (const day of Object.values(repoData.daily)) {
    views += day.views || 0;
    uniqueViews += day.uniqueViews || 0;
    clones += day.clones || 0;
    uniqueClones += day.uniqueClones || 0;
  }
  return { views, uniqueViews, clones, uniqueClones };
}

function buildDailySeries(data) {
  const byDate = {};
  for (const repoData of Object.values(data.repos)) {
    for (const [date, day] of Object.entries(repoData.daily)) {
      byDate[date] = (byDate[date] || 0) + (day.uniqueViews || 0);
    }
  }
  return Object.keys(byDate)
    .sort()
    .map((date) => ({ date, value: byDate[date] }));
}

// Rounds up to a clean 1/2/2.5/5/10 step so the gridline reads as a round number.
function niceMax(value) {
  if (value <= 0) return 1;
  const exp = Math.floor(Math.log10(value));
  const base = 10 ** exp;
  const norm = value / base;
  const niceNorm = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10;
  return Math.max(1, niceNorm * base);
}

function fmtDateShort(iso) {
  return new Date(`${iso}T00:00:00Z`).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    timeZone: "UTC",
  });
}

// The header's font (a JetBrains Mono subset), embedded so the chart looks the
// same everywhere. If the files are missing the chart falls back to the
// system monospace font rather than failing the run.
function fontFaces() {
  const face = (weight, file) => {
    try {
      const data = readFileSync(`${FONT_DIR}/${file}`).toString("base64");
      return `@font-face{font-family:"JBM";font-weight:${weight};src:url(data:font/woff2;base64,${data}) format("woff2")}`;
    } catch {
      return "";
    }
  };
  return face(400, "jbm-nerd-mono-regular.woff2") + face(700, "jbm-nerd-mono-bold.woff2");
}

function escapeXml(text) {
  return String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

// One series, so no legend: a 2px line over a 10% wash, one gridline at a
// round number, and labels only where they say something (the peak and the
// latest day). Returns the SVG and an alt text that carries the same facts.
function buildChartSvg(series, totals, repoCount, fmt) {
  const c = CHART;
  const width = 1000;
  const height = 258;
  const padX = 24;
  const plotLeft = padX + 36;
  const plotRight = width - padX;
  const plotTop = 112;
  const plotBottom = 212;
  const plotW = plotRight - plotLeft;
  const plotH = plotBottom - plotTop;
  const mono = (n, px) => n * px * 0.6; // width of n characters at px

  const values = series.map((p) => p.value);
  const peak = Math.max(...values);
  const gridMax = niceMax(Math.max(1, peak));
  // 20% headroom above the gridline so the peak's label never crowds the title.
  const scaleMax = gridMax * 1.2;

  const xFor = (i) => (series.length === 1 ? plotLeft + plotW / 2 : plotLeft + (i / (series.length - 1)) * plotW);
  const yFor = (v) => plotBottom - (v / scaleMax) * plotH;
  const f1 = (n) => n.toFixed(1);

  const last = series.length - 1;
  const line = series.map((p, i) => `${i ? "L" : "M"}${f1(xFor(i))} ${f1(yFor(p.value))}`).join("");
  const area = `${line}L${f1(xFor(last))} ${plotBottom}L${f1(xFor(0))} ${plotBottom}Z`;
  const gridY = yFor(gridMax);

  const first = series[0];
  const latest = series[last];
  // The start always shows its year; once the data spans two years, every date does.
  const withYear = (iso) => `${fmtDateShort(iso)}, ${iso.slice(0, 4)}`;
  const dateLabel = first.date.slice(0, 4) === latest.date.slice(0, 4) ? fmtDateShort : withYear;
  const startLabel = withYear(first.date);
  const endLabel = dateLabel(latest.date);

  const marks = [];
  const lastX = xFor(last);
  const lastY = yFor(latest.value);
  const latestText = fmt(latest.value);
  marks.push(`<circle cx="${f1(lastX)}" cy="${f1(lastY)}" r="4" fill="${c.series}" stroke="${c.surface}" stroke-width="2"/>`);
  marks.push(`<text x="${f1(lastX - 9)}" y="${f1(lastY - 10)}" text-anchor="end" class="v halo">${latestText}</text>`);

  // The peak gets a label too, unless it is the latest day or sits so close to
  // it that the two labels would collide.
  const peakIdx = values.lastIndexOf(peak);
  const peakText = `peak ${fmt(peak)} · ${dateLabel(series[peakIdx].date)}`;
  const peakX = xFor(peakIdx);
  const peakHalf = mono(peakText.length, 13) / 2;
  if (peakIdx !== last && lastX - 9 - mono(latestText.length, 14) - (peakX + peakHalf) > 16) {
    const labelX = Math.min(Math.max(peakX, plotLeft + peakHalf), plotRight - peakHalf);
    marks.push(`<circle cx="${f1(peakX)}" cy="${f1(yFor(peak))}" r="4" fill="${c.series}" stroke="${c.surface}" stroke-width="2"/>`);
    marks.push(`<text x="${f1(labelX)}" y="${f1(yFor(peak) - 11)}" text-anchor="middle" class="s halo">${escapeXml(peakText)}</text>`);
  }

  const alt =
    `Line chart of unique visitors per day across ${repoCount} public repos, ${startLabel} to ${endLabel}: ` +
    `${fmt(totals.uniqueViews)} unique visitors and ${fmt(totals.views)} views in all, ` +
    `peak ${fmt(peak)} on ${dateLabel(series[peakIdx].date)}, ${latestText} on the latest day.`;

  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" role="img" aria-label="${escapeXml(alt)}">
<title>${escapeXml(alt)}</title>
<style>${fontFaces()}text{font-family:"JBM",ui-monospace,"SF Mono",Menlo,Consolas,monospace}.n{font-size:26px;font-weight:700;fill:${c.primaryInk}}.l{font-size:14px;fill:${c.secondaryInk}}.s{font-size:13px;fill:${c.secondaryInk}}.v{font-size:14px;font-weight:700;fill:${c.primaryInk}}.halo{paint-order:stroke;stroke:${c.surface};stroke-width:5px;stroke-linejoin:round}</style>
<rect width="${width}" height="${height}" fill="${c.surface}"/>
<text x="${padX}" y="52"><tspan class="n">${fmt(totals.uniqueViews)}</tspan><tspan class="l" dx="10">unique visitors</tspan><tspan class="n" dx="40">${fmt(totals.views)}</tspan><tspan class="l" dx="10">views</tspan><tspan class="n" dx="40">${fmt(repoCount)}</tspan><tspan class="l" dx="10">public repos</tspan></text>
<text x="${padX}" y="90" class="l">unique visitors per day</text>
<line x1="${plotLeft}" y1="${f1(gridY)}" x2="${plotRight}" y2="${f1(gridY)}" stroke="${c.gridline}" stroke-width="1"/>
<text x="${plotLeft - 10}" y="${f1(gridY + 4.5)}" text-anchor="end" class="s">${fmt(gridMax)}</text>
<line x1="${plotLeft}" y1="${plotBottom}" x2="${plotRight}" y2="${plotBottom}" stroke="${c.baseline}" stroke-width="1"/>
<path d="${area}" fill="${c.series}" fill-opacity="0.1"/>
<path d="${line}" fill="none" stroke="${c.series}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
${marks.join("\n")}
<text x="${plotLeft}" y="${height - 16}" class="s">${escapeXml(startLabel)}</text>
<text x="${plotRight}" y="${height - 16}" text-anchor="end" class="s">${escapeXml(endLabel)}</text>
</svg>
`;
  return { svg, alt };
}

function renderReadme(data) {
  const summaries = Object.entries(data.repos).map(([name, repoData]) => ({
    name,
    url: repoData.url,
    ...summarize(repoData),
  }));

  const totals = summaries.reduce(
    (acc, s) => ({
      views: acc.views + s.views,
      uniqueViews: acc.uniqueViews + s.uniqueViews,
      clones: acc.clones + s.clones,
      uniqueClones: acc.uniqueClones + s.uniqueClones,
    }),
    { views: 0, uniqueViews: 0, clones: 0, uniqueClones: 0 },
  );

  const qualifying = summaries
    .filter((s) => s.uniqueViews >= MIN_UNIQUE_VISITORS)
    .sort((a, b) => b.uniqueViews - a.uniqueViews);

  // Use the earliest date actually present in the data (GitHub backfills up to
  // ~14 days on the very first call) rather than the date this script first
  // ran, so the label doesn't understate how far back the numbers go.
  let startDate = null;
  for (const repoData of Object.values(data.repos)) {
    for (const date of Object.keys(repoData.daily)) {
      if (!startDate || date < startDate) startDate = date;
    }
  }
  startDate = startDate || data.startedAt.slice(0, 10);
  const updatedDate = data.lastUpdated.slice(0, 10);
  const fmt = (n) => n.toLocaleString("en-US");

  let section = `${START_MARKER}\n`;
  section += `### Reach\n\n`;

  if (summaries.length === 0) {
    section += `<i>Tracking starts once the traffic workflow runs for the first time, check back soon!</i>\n\n`;
  } else {
    const series = buildDailySeries(data);
    if (series.length >= 2) {
      const chart = buildChartSvg(series, totals, summaries.length, fmt);
      mkdirSync(dirname(CHART_PATH), { recursive: true });
      writeFileSync(CHART_PATH, chart.svg);
      section += `<img src="${CHART_PATH}" alt="${escapeXml(chart.alt)}" width="100%">\n\n`;
    } else {
      section += `<b>${fmt(totals.uniqueViews)}</b> unique visitors · <b>${fmt(totals.views)}</b> views across ${summaries.length} public repos\n\n`;
    }

    if (qualifying.length === 0) {
      section += `<i>Still gathering enough data to rank repos, check back soon.</i>\n\n`;
    } else {
      section += `<details>\n<summary>Per repo</summary>\n\n`;
      section += `| Repo | Unique visitors | Views | Unique cloners | Clones |\n`;
      section += `|:--|--:|--:|--:|--:|\n`;
      for (const s of qualifying) {
        section += `| [${s.name}](${s.url}) | ${fmt(s.uniqueViews)} | ${fmt(s.views)} | ${fmt(s.uniqueClones)} | ${fmt(s.clones)} |\n`;
      }
      section += `\n<sub>Repos with fewer than ${MIN_UNIQUE_VISITORS} unique visitors are left out. Tracking since ${startDate}, last updated ${updatedDate}.</sub>\n\n`;
      section += `</details>\n\n`;
    }
  }

  section += END_MARKER;

  const readme = readFileSync(README_PATH, "utf8");
  const startIdx = readme.indexOf(START_MARKER);
  const endIdx = readme.indexOf(END_MARKER);

  let updated;
  if (startIdx !== -1 && endIdx !== -1) {
    updated = readme.slice(0, startIdx) + section + readme.slice(endIdx + END_MARKER.length);
  } else {
    updated = readme.trimEnd() + `\n\n${section}\n`;
  }
  writeFileSync(README_PATH, updated);
}

async function main() {
  const data = loadData();
  if (RENDER_ONLY) {
    renderReadme(data);
    return;
  }
  const repos = await listOwnedPublicRepos();

  for (const repo of repos) {
    const name = repo.name;
    data.repos[name] = data.repos[name] || { daily: {} };
    data.repos[name].url = repo.html_url;

    try {
      const views = await ghGet(`https://api.github.com/repos/${USERNAME}/${name}/traffic/views`);
      mergeDaily(data.repos[name].daily, views.views, "views", "uniqueViews");
    } catch (err) {
      console.warn(`views fetch failed for ${name}: ${err.message}`);
    }

    try {
      const clones = await ghGet(`https://api.github.com/repos/${USERNAME}/${name}/traffic/clones`);
      mergeDaily(data.repos[name].daily, clones.clones, "clones", "uniqueClones");
    } catch (err) {
      console.warn(`clones fetch failed for ${name}: ${err.message}`);
    }
  }

  data.lastUpdated = new Date().toISOString();
  mkdirSync(dirname(DATA_PATH), { recursive: true });
  writeFileSync(DATA_PATH, JSON.stringify(data, null, 2) + "\n");

  renderReadme(data);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

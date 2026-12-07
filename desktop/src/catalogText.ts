// /catalog in the chat: every open-weight model grouped by what it's for, with whether it can plan,
// is installed, fits this machine, and what this project uses it for. Monospace, so columns line up.
type Item = {
  name: string; modality: string; runtime: string; disk_gb: number; quality_tier: number;
  can_plan?: string; installed?: boolean | null; fits?: boolean; problem?: string | null; in_use?: string[];
};

const GROUPS: [string, string][] = [
  ["coding", "CODING"], ["docs", "WRITING & DOCS"], ["general", "GENERAL"], ["judge", "DECISION / CHECKING"],
  ["image", "IMAGES"], ["video", "VIDEO"],
];

// "it needs about 21.8 GB of memory to run (...), but ... can use about 10.8 GB of that ..." -> short
function shortProblem(problem: string): string {
  const need = problem.match(/needs about ([\d.]+) GB of memory/);
  const can = problem.match(/can use about ([\d.]+) GB/);
  if (need && can) return `needs ~${need[1]} GB of memory, ~${can[1]} GB is free for models here`;
  const disk = problem.match(/download is about ([\d.]+) GB but only ([\d.]+) GB of disk is free/);
  if (disk) return `a ${disk[1]} GB download, only ${disk[2]} GB of disk free`;
  return problem.length > 90 ? problem.slice(0, 89) + "…" : problem;
}

export function catalogText(raw: unknown[]): string {
  const items = (Array.isArray(raw) ? raw : []) as Item[];
  if (!items.length) return "Model catalog: (empty)";
  const width = Math.min(28, Math.max(...items.map(i => i.name.length)));
  const pad = (s: string, n: number) => (s.length > n ? s.slice(0, n - 1) + "…" : s.padEnd(n));
  const line = (i: Item) => {
    const mark = i.in_use && i.in_use.length ? "●" : i.installed ? "✓" : i.fits === false ? "✗" : " ";
    const notes: string[] = [];
    if (i.in_use && i.in_use.length) notes.push(`used for ${i.in_use.join(", ")}`);
    else if (i.installed) notes.push("installed");
    if (i.fits !== false && i.can_plan === "yes") notes.push("can plan");
    if (i.fits !== false && i.can_plan === "small") notes.push("can plan (small: unreliable)");
    if (i.fits === false && i.problem) notes.push(`won't fit: ${shortProblem(i.problem)}`);
    if (i.runtime !== "ollama" && !notes.length) notes.push("local image/video models aren't supported yet");
    return `  ${mark} ${pad(i.name, width)}  ${String(i.disk_gb).padStart(5)} GB  tier ${i.quality_tier}  ${notes.join(" · ")}`.trimEnd();
  };
  const known = new Set(GROUPS.map(g => g[0]));
  const out = ["Model catalog  (● in use here  ✓ installed  ✗ won't fit this machine  · tier: quality, higher is better)"];
  for (const [modality, title] of GROUPS) {
    const group = items.filter(i => i.modality === modality).sort((a, b) => b.quality_tier - a.quality_tier || a.disk_gb - b.disk_gb);
    if (group.length) out.push("", title, ...group.map(line));
  }
  const other = items.filter(i => !known.has(i.modality));
  if (other.length) out.push("", "OTHER", ...other.map(line));
  const planners = [...new Set(items.filter(i => i.can_plan === "yes" && i.fits !== false).map(i => i.name))];
  out.push("", "CAN PLAN (be the orchestrator, free, on this machine)",
    planners.length ? "  " + planners.join(", ") : "  none of the catalog's models fit this machine well enough to plan",
    "  Paid planners (Claude, GPT, Gemini) are chosen under Change models… or /model.");
  return out.join("\n");
}

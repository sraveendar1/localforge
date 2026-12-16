// Per-viewer convenience only (which folders you've opened before, on this
// machine) -- never shared state, so localStorage is the right place for
// it rather than anything that goes through the backend.
const KEY = "wednesday.recentFolders";
const MAX = 10;

export function loadRecentFolders(): string[] {
  try {
    const raw = localStorage.getItem(KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter((f): f is string => typeof f === "string") : [];
  } catch {
    return [];
  }
}

export function addRecentFolder(path: string, existing: string[]): string[] {
  const next = [path, ...existing.filter(f => f !== path)].slice(0, MAX);
  try {
    localStorage.setItem(KEY, JSON.stringify(next));
  } catch {
    // Private window, disabled storage, etc. -- the folder still opens, it just won't be remembered.
  }
  return next;
}

export function removeRecentFolders(paths: string[], existing: string[]): string[] {
  const drop = new Set(paths);
  const next = existing.filter(f => !drop.has(f));
  try {
    localStorage.setItem(KEY, JSON.stringify(next));
  } catch {
    // storage unavailable: the list just isn't saved
  }
  return next;
}

const SEEDED = "wednesday.recentSeeded";

// Wednesday was LocalForge: the new app id starts with empty storage, so the first time the list is
// empty it is filled from the folders the user trusted (newest first). Done once; never overrides a
// list the user already has.
export async function seedRecentFolders(trusted: () => Promise<string[]>): Promise<string[] | null> {
  try {
    if (localStorage.getItem(SEEDED) || loadRecentFolders().length) return null;
    localStorage.setItem(SEEDED, "1");
  } catch {
    return null;
  }
  const folders = (await trusted().catch(() => [])).slice().reverse().slice(0, MAX);
  if (!folders.length) return null;
  try { localStorage.setItem(KEY, JSON.stringify(folders)); } catch { /* not remembered */ }
  return folders;
}

// Portability helpers for the Hub and other hosts. Pure functions with injected I/O, so the tests run on Windows too.
// No workstation path is hard-coded here: every host-specific value comes from the environment or a flag.
import { chmodSync, readdirSync, statSync } from "node:fs";
import { join, isAbsolute } from "node:path";

// ACC_CHROME_PATH: absolute path to a Chromium/Chrome binary. Unset means Playwright's managed Chromium
// (the default on the Hub). A relative or empty value is refused, so a stray value never launches a random binary.
export function resolveChromePath(env = process.env) {
  const raw = env.ACC_CHROME_PATH;
  if (raw === undefined || raw === "") return undefined;
  if (!isAbsolute(raw)) throw new Error("ACC_CHROME_PATH must be an absolute path (or unset to use Playwright's managed Chromium)");
  return raw;
}

// ACC_ALLOWED_ORIGINS: extra origins the page may reach (comma-separated), in addition to the local staff origin,
// the pinned SDK and the LiveKit host. Each entry must be an https origin (http only for 127.0.0.1 or localhost),
// with no path, query, credentials or wildcard. Anything else is refused before the run starts.
export function parseAllowedOrigins(raw) {
  const out = new Set();
  if (raw === undefined || raw === null || String(raw).trim() === "") return out;
  for (const part of String(raw).split(",")) {
    const item = part.trim();
    if (!item) continue;
    if (item.includes("*")) throw new Error("ACC_ALLOWED_ORIGINS does not accept wildcards");
    let u;
    try { u = new URL(item); } catch { throw new Error("ACC_ALLOWED_ORIGINS holds an entry that is not a URL"); }
    const localHttp = u.protocol === "http:" && (u.hostname === "127.0.0.1" || u.hostname === "localhost");
    if (u.protocol !== "https:" && !localHttp) throw new Error("ACC_ALLOWED_ORIGINS entries must be https (http only for 127.0.0.1 or localhost)");
    if (u.username || u.password) throw new Error("ACC_ALLOWED_ORIGINS entries must not carry credentials");
    if (u.search || u.hash || (u.pathname !== "/" && u.pathname !== "")) throw new Error("ACC_ALLOWED_ORIGINS entries must be bare origins (no path, query or fragment)");
    out.add(u.origin);
  }
  return out;
}

// Restricts a run folder to the owner. On POSIX: directories 700, files 600, applied recursively. On Windows the
// POSIX bits do not apply, so the step is a no-op that logs one notice; the Windows profile ACL is left to the OS.
// Returns a status string for the run summary. `chmod` and `walk` are injectable for the tests.
export function restrictRunFolder(dir, { platform = process.platform, log = console.log, chmod = chmodSync, walk = walkTree } = {}) {
  if (platform === "win32") {
    log("run folder permissions: POSIX chmod step skipped on Windows (no-op; the profile ACL applies)");
    return { status: "skipped-windows", files: 0, dirs: 0 };
  }
  let files = 0;
  let dirs = 0;
  for (const entry of walk(dir)) {
    if (entry.isDir) { chmod(entry.path, 0o700); dirs++; }
    else { chmod(entry.path, 0o600); files++; }
  }
  chmod(dir, 0o700);
  return { status: "posix-600-700", files, dirs };
}

// Lists every entry under dir (depth-first). Symlinks are not followed.
export function walkTree(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    const st = statSync(p, { throwIfNoEntry: false });
    if (!st || st.isSymbolicLink()) continue;
    if (st.isDirectory()) {
      out.push({ path: p, isDir: true });
      out.push(...walkTree(p));
    } else if (st.isFile()) {
      out.push({ path: p, isDir: false });
    }
  }
  return out;
}

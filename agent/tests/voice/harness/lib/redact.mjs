// Redaction for everything the harness writes. Secret values come from process env only.
const JWT = /[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/g;
const EMAIL = /[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g;

// Absolute paths never reach evidence: the operator's ledger, run root, env file, worker log and install folders are
// hidden by exact value (hidePaths), and any drive-letter or common POSIX absolute path left in text is masked as well.
const ABS_WIN = /(?<![A-Za-z])[A-Za-z]:[\\/][^\s"'`,;()<>]+/g;
const ABS_POSIX = /(?<![\w.])\/(?:home|Users|root|tmp|var|mnt|opt|srv|etc)\/[^\s"'`,;()<>]+/g;

export function makeRedactor(secretValues, { hidePaths = [] } = {}) {
  const secrets = [...new Set(secretValues.filter((s) => typeof s === "string" && s.length >= 6))]
    .sort((a, b) => b.length - a.length);
  // Each path is hidden as given and as it appears inside JSON text (backslashes doubled), since verdict.json is redacted as JSON.
  const paths = [...new Set(hidePaths.filter((p) => typeof p === "string" && p.length >= 2)
    .flatMap((p) => [p, JSON.stringify(p).slice(1, -1)]))]
    .sort((a, b) => b.length - a.length);
  let replacements = 0;
  const redact = (text) => {
    let out = String(text);
    for (const s of secrets) {
      const parts = out.split(s);
      if (parts.length > 1) {
        replacements += parts.length - 1;
        out = parts.join("[REDACTED]");
      }
    }
    for (const p of paths) {
      const parts = out.split(p);
      if (parts.length > 1) {
        replacements += parts.length - 1;
        out = parts.join("[PATH]");
      }
    }
    out = out.replace(ABS_WIN, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_POSIX, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(JWT, () => { replacements += 1; return "[JWT-REDACTED]"; });
    out = out.replace(EMAIL, () => { replacements += 1; return "[EMAIL]"; });
    return out;
  };
  // Throws if any secret value (or a token-shaped string) survives. Used before a bundle is sealed.
  const assertClean = (text, label) => {
    for (const s of secrets) {
      if (String(text).includes(s)) throw new Error(`secret value found in ${label}`);
    }
    if (JWT.test(String(text))) {
      JWT.lastIndex = 0;
      throw new Error(`token-shaped string found in ${label}`);
    }
    JWT.lastIndex = 0;
  };
  return { redact, assertClean, stats: () => ({ secretValues: secrets.length, replacements }) };
}

// Redaction for everything the harness writes. Secret values come from process env only.
const JWT = /[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/g;
const EMAIL = /[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g;

// Absolute paths never reach evidence: the operator's ledger, run root, env file, worker log, install folders and the
// Chromium executable are hidden by exact value (hidePaths), and any drive-letter or common POSIX absolute path left in
// text is masked as well. Windows paths may hold spaces and parentheses ("Program Files (x86)", "Private Project Notes.txt"):
//   - a string VALUE that is wholly a drive path is masked whole;
//   - a quoted drive path is masked from the drive letter to its closing quote (the quotes stay);
//   - otherwise the path is masked to the end of the line, commas and ';' included (over-masking is accepted).
//   Complete spans are matched before the registered prefixes, so a registered prefix never splits a longer path.
const WHOLE_WIN = /^[A-Za-z]:[\\/][^\r\n]*$/;
const ABS_WIN_DQ = /(?<=")[A-Za-z]:[\\/][^"\r\n]*(?=")/g;
const ABS_WIN_SQ = /(?<=')[A-Za-z]:[\\/][^'\r\n]*(?=')/g;
const ABS_WIN = /(?<![A-Za-z])[A-Za-z]:[\\/][^\r\n]*/g;
// POSIX spans mirror the Windows rules. Only absolute paths under the common roots that follow a quote, whitespace or the
// start of the line are paths (so URLs such as https://... never match). Quoted: to the closing quote. Unquoted: to end of line.
const POSIX_ROOTS = "(?:home|Users|root|tmp|var|mnt|opt|srv|etc)";
const ABS_POSIX_DQ = new RegExp(`(?<=")\\/${POSIX_ROOTS}\\/[^"\\r\\n]*(?=")`, "g");
const ABS_POSIX_SQ = new RegExp(`(?<=')\\/${POSIX_ROOTS}\\/[^'\\r\\n]*(?=')`, "g");
const ABS_POSIX_FREE = new RegExp(`(?<![^\\s"'])\\/${POSIX_ROOTS}\\/[^\\r\\n]*`, "g");

export function makeRedactor(secretValues, { hidePaths = [] } = {}) {
  const secrets = [...new Set(secretValues.filter((s) => typeof s === "string" && s.length >= 6))]
    .sort((a, b) => b.length - a.length);
  // Paths are registered as raw values. Redaction walks the object and works on string VALUES, so no JSON escaping
  // is involved: a path with backslashes or a quote inside a value can never break the serialised JSON.
  const paths = [...new Set(hidePaths.filter((p) => typeof p === "string" && p.length >= 2))]
    .sort((a, b) => b.length - a.length);
  let replacements = 0;
  const replaceAll = (text, needle, mask) => {
    const parts = text.split(needle);
    if (parts.length === 1) return text;
    replacements += parts.length - 1;
    return parts.join(mask);
  };
  const redactString = (text) => {
    let out = String(text);
    for (const s of secrets) out = replaceAll(out, s, "[REDACTED]");
    if (WHOLE_WIN.test(out)) { replacements += 1; return "[PATH]"; }
    // Complete spans first, so a registered prefix can never split a longer path; the registered paths are applied after.
    out = out.replace(ABS_WIN_DQ, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_WIN_SQ, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_WIN, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_POSIX_DQ, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_POSIX_SQ, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_POSIX_FREE, () => { replacements += 1; return "[PATH]"; });
    for (const p of paths) out = replaceAll(out, p, "[PATH]");
    out = out.replace(JWT, () => { replacements += 1; return "[JWT-REDACTED]"; });
    out = out.replace(EMAIL, () => { replacements += 1; return "[EMAIL]"; });
    return out;
  };
  // Walks a value and redacts every string in it (keys too). Objects with toJSON (for example Date) are reduced to their
  // JSON form first, so the result serialises exactly as the original would.
  const redactValue = (value) => {
    if (typeof value === "string") return redactString(value);
    if (value === null || typeof value !== "object") return value;
    if (typeof value.toJSON === "function") return redactValue(value.toJSON());
    if (Array.isArray(value)) return value.map(redactValue);
    const out = {};
    for (const [key, v] of Object.entries(value)) out[redactString(key)] = redactValue(v);
    return out;
  };
  // Plain text (transcripts, error messages). Structured data goes through redactObject or redactJsonText.
  const redact = (text) => (typeof text === "string" ? redactString(text) : redactValue(text));
  // Redacted copy of a structured value, ready for JSON.stringify.
  const redactObject = (value) => redactValue(value);
  // Redacts a JSON document by value. Text that does not parse as JSON is redacted as plain text.
  const redactJsonText = (text) => {
    let parsed;
    try { parsed = JSON.parse(String(text)); } catch { return redactString(text); }
    return JSON.stringify(redactValue(parsed), null, 2) + "\n";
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
  return { redact, redactObject, redactJsonText, assertClean, stats: () => ({ secretValues: secrets.length, replacements }) };
}

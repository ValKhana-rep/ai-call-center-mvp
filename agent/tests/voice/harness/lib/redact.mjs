// Redaction for everything the harness writes. Secret values come from process env only.
const JWT = /[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/g;
const EMAIL = /[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g;

// Network URL spans (http, https, ws, wss, up to whitespace or a quote) are found FIRST and replaced by placeholders. They
// are excluded from path matching and from registered-prefix replacement, so a path-looking part of a network URL is never
// masked. Secrets are masked before this step, so a secret inside a URL is still masked. Placeholders are restored at the end.
const URL_SPAN = /\b(?:https?|wss?):\/\/[^\s"']*/gi;
// A file:// URL carries a local path, so it is a path, not a URL: everything after file:// is masked (to the closing quote or
// the end of the line). The scheme stays visible: file://[PATH].
// The span end follows the SURROUNDING quote: a double-quoted span ends at the next double quote; a single-quoted span ends at
// a single quote followed by a delimiter (an apostrophe inside a file name, as in O'Connor, does not end it); an unquoted
// span runs to the end of the line. (A URL never contains a raw double quote.)
const FILE_URL_DQ = /(?<=")file:\/\/[^"\r\n]*(?=")/gi;
const FILE_URL_SQ = /(?<=')file:\/\/[^\r\n]*?(?='(?:\s|[,;)]|$))/gi;
// The unquoted rule must not match a span the quoted rules already masked (its own replacement starts with file://[PATH]).
const FILE_URL_FREE = /file:\/\/(?!\[PATH\])[^\r\n]*/gi;
const PLACEHOLDER = /\u0000(\d+)\u0000/g;

// Absolute paths never reach evidence: the operator's ledger, run root, env file, worker log, install folders and the
// Chromium executable are hidden by exact value (hidePaths), and path shapes left in text are masked as well.
//   - a string VALUE that is wholly a drive path is masked whole;
//   - a quoted path (Windows or POSIX) is masked from its start to the closing quote (the quotes stay);
//   - an unquoted path is masked to the end of the line, commas and other path punctuation included (over-masking is accepted);
//   - a POSIX path is an absolute "/" followed by a non-space character, after a quote, whitespace, '=', '(' or the start of
//     the line, under any root. The free-text spans stop at a URL placeholder, so a URL after a path is kept.
// Complete spans are matched first; the registered prefixes are applied afterwards, so they cannot split a longer path.
const WHOLE_WIN = /^[A-Za-z]:[\\/][^\r\n]*$/;
const ABS_WIN_DQ = /(?<=")[A-Za-z]:[\\/][^"\r\n\u0000]*(?=")/g;
const ABS_WIN_SQ = /(?<=')[A-Za-z]:[\\/][^'\r\n\u0000]*(?=')/g;
const ABS_WIN = /(?<![A-Za-z])[A-Za-z]:[\\/][^\r\n\u0000]*/g;
const ABS_POSIX_DQ = /(?<=")\/(?=\S)[^"\r\n\u0000]*(?=")/g;
const ABS_POSIX_SQ = /(?<=')\/(?=\S)[^'\r\n\u0000]*(?=')/g;
const ABS_POSIX_FREE = /(?<![^\s"'=(])\/(?=\S)[^\r\n\u0000]*/g;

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
    out = out.replace(FILE_URL_DQ, () => { replacements += 1; return "file://[PATH]"; });
    out = out.replace(FILE_URL_SQ, () => { replacements += 1; return "file://[PATH]"; });
    out = out.replace(FILE_URL_FREE, () => { replacements += 1; return "file://[PATH]"; });
    const urls = [];
    out = out.replace(URL_SPAN, (m) => { urls.push(m); return `\u0000${urls.length - 1}\u0000`; });
    out = out.replace(ABS_WIN_DQ, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_WIN_SQ, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_WIN, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_POSIX_DQ, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_POSIX_SQ, () => { replacements += 1; return "[PATH]"; });
    out = out.replace(ABS_POSIX_FREE, () => { replacements += 1; return "[PATH]"; });
    for (const p of paths) out = replaceAll(out, p, "[PATH]");
    out = out.replace(PLACEHOLDER, (_, i) => urls[Number(i)]);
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

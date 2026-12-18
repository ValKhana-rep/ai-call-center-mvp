// Redaction for everything the harness writes. Secret values come from process env only.
const JWT = /[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/g;
const EMAIL = /[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g;

// Network URL spans (http, https, ws, wss, up to whitespace or a quote) are replaced by placeholders before the UNQUOTED path
// rule runs. They are excluded from that rule and from registered-prefix replacement, so a path-looking part of a network
// URL in free text is never masked. A scheme glued to a preceding "/" or "\" is part of a path (/home/synthetic/http://x),
// never a URL. Secrets are masked before this step, so a secret inside a URL is still masked. Placeholders are restored at
// the end.
const URL_SPAN = /(?<![\/\\])\b(?:https?|wss?):\/\/[^\s"']*/gi;
const URL_HINT = /(?:https?|wss?):\/\//i;
// A file:// URL carries a local path, so it is a path, not a URL: everything after file:// is masked (to the closing quote or
// the end of the line). The scheme stays visible: file://[PATH].
// The span end follows the SURROUNDING quote. Only a double-quoted span ends at the next double quote (a URL never contains a
// raw double quote). Single-quoted and unquoted spans run to the end of the line: an apostrophe in a file name (O'Connor,
// Bob',Notes) makes a single quote unreliable as a closing quote, so over-masking is accepted.
const FILE_URL_DQ = /(?<=")file:\/\/[^"\r\n]*(?=")/gi;
// The unquoted rule must not match a span the quoted rules already masked (its own replacement starts with file://[PATH]).
const FILE_URL_FREE = /file:\/\/(?!\[PATH\])[^\r\n]*/gi;
const PLACEHOLDER = /\u0000(\d+)\u0000/g;

// Absolute paths never reach evidence: the operator's ledger, run root, env file, worker log, install folders and the
// Chromium executable are hidden by exact value (hidePaths), and path shapes left in text are masked as well.
// An absolute path START is one of (file:// is handled by the FILE_URL rules above):
//   - POSIX: "/" followed by a non-space character, after whitespace, a quote, '=', '(' or the start of the text, under any
//     root (so the "//" of "https://" and the "/" of "a/b" are not path starts);
//   - Windows drive: a letter, ":" and "\" or "/", not preceded by a letter;
//   - UNC: "\\" followed by a server-name character, after whitespace, a quote, '=', '(' or the start of the text.
// Masking, in this order:
//   1. a string VALUE that is wholly a drive or UNC path is masked whole;
//   2. SINGLE QUOTES: a path start anywhere after a single quote on the same line is masked to the END OF THE LINE. A file
//      name may itself hold an apostrophe (O'Connor), so no single quote can be trusted to close the span. This runs before
//      URL extraction, so nothing after the path start survives (over-masking is accepted);
//   3. DOUBLE QUOTES: a path start right after a double quote ends at the next double quote ONLY when that double quote is
//      the last one on the line (so the span itself holds no double quote). Any other double-quoted path start is masked to
//      the end of the line. Also before URL extraction;
//   4. an unquoted path is masked to the end of the line, commas and other path punctuation included (over-masking is
//      accepted). This free-text span stops at a URL placeholder, so a network URL after an unquoted path is kept.
// Complete spans are matched first; the registered prefixes are applied afterwards, so they cannot split a longer path.
const PATH_START_SRC = String.raw`(?:(?<![^\s"'=(])\/(?=\S)|(?<![A-Za-z])[A-Za-z]:[\\\/]|(?<![^\s"'=(])\\\\(?=[^\\\s]))`;
const PATH_START = new RegExp(PATH_START_SRC);
const WHOLE_WIN = /^(?:[A-Za-z]:[\\/]|\\\\(?=[^\\\s]))[^\r\n]*$/;
const LINE = /[^\r\n]+/g;
const DQ_CLOSED = new RegExp(String.raw`(?<=")${PATH_START_SRC}[^"\r\n]*(?="[^"\r\n]*(?:[\r\n]|$))`, "g");
const DQ_TO_EOL = new RegExp(String.raw`(?<=")${PATH_START_SRC}[^\r\n]*`, "g");
const FREE = new RegExp(String.raw`${PATH_START_SRC}[^\r\n\u0000]*`, "g");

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
    out = out.replace(FILE_URL_FREE, () => { replacements += 1; return "file://[PATH]"; });
    const mask = () => { replacements += 1; return "[PATH]"; };
    // 2. Per line: the first path start after the line's first single quote masks the rest of the line. Searching from
    // the quote (not a lookbehind over the whole line) keeps this linear in the line length.
    out = out.replace(LINE, (line) => {
      const q = line.indexOf("'");
      if (q < 0) return line;
      const m = PATH_START.exec(line.slice(q));
      return m ? line.slice(0, q + m.index) + mask() : line;
    });
    // 3. Double-quoted: closed by the last double quote on the line, otherwise to the end of the line.
    out = out.replace(DQ_CLOSED, mask);
    out = out.replace(DQ_TO_EOL, mask);
    // 4. Unquoted, with network URLs set aside. A whitespace-delimited token that starts an absolute path and contains a
    // network URL after that start is a path token: the path start takes precedence, so the whole rest of the token is
    // masked (error opening /tmp/foo-http://private-name.example/contact.wav -> error opening [PATH]). A standalone URL
    // token has no path start, so it keeps the URL handling below.
    // The masked span runs to the end of the line, as the unquoted path rule does (over-masking accepted).
    out = out.replace(LINE, (line) => {
      for (const m of line.matchAll(/\S+/g)) {
        const start = PATH_START.exec(m[0]);
        const url = URL_HINT.exec(m[0]);
        if (!start || !url || url.index <= start.index) continue;
        replacements += 1;
        return line.slice(0, m.index + start.index) + "[PATH]";
      }
      return line;
    });
    const urls = [];
    out = out.replace(URL_SPAN, (m) => { urls.push(m); return `\u0000${urls.length - 1}\u0000`; });
    out = out.replace(FREE, mask);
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

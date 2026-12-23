// Native Frappe REST client for the journeys. Uses the browser context's request object, so the session cookie
// lives in the context's cookie jar and never reaches disk. Every method returns { status, data } and does not
// throw on an HTTP status. Bodies and user names are never logged or recorded.

export class FrappeTransportError extends Error {
  constructor(pathOnly) {
    super(`transport failure on ${pathOnly}`);
    this.name = "FrappeTransportError";
    this.path = pathOnly;
  }
}

export class ReadOnlyViolation extends Error {
  constructor(method) {
    super(`read-only client refused ${method}`);
    this.name = "ReadOnlyViolation";
    this.method = method;
  }
}

const WRITE_METHODS = Object.freeze(["POST", "PUT", "DELETE"]);

export function unwrap(res) {
  return res?.data?.message ?? res?.data?.data ?? null;
}

function encodeArgs(args) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(args ?? {})) {
    params.set(key, typeof value === "object" && value !== null ? JSON.stringify(value) : String(value));
  }
  return params.toString();
}

export function makeFrappeClient(request, origin, { readOnly = false } = {}) {
  let csrf = null;

  async function send(method, path, { body = null, form = null, query = null, allowWrite = false } = {}) {
    if (readOnly && WRITE_METHODS.includes(method) && !allowWrite) throw new ReadOnlyViolation(method);
    const pathOnly = path.split("?")[0];
    const url = query ? `${origin}${path}${path.includes("?") ? "&" : "?"}${query}` : `${origin}${path}`;
    const headers = { Accept: "application/json" };
    if (WRITE_METHODS.includes(method) && csrf) headers["X-Frappe-CSRF-Token"] = csrf;
    // Redirects are not followed: a credential or session cookie is never re-sent to another address.
    const options = { headers, failOnStatusCode: false, maxRedirects: 0 };
    if (form) options.form = form;
    else if (body !== null) {
      options.data = body;
      headers["Content-Type"] = "application/json";
    }
    let response;
    try {
      const verb = method.toLowerCase();
      response = await request[verb](url, options);
    } catch {
      throw new FrappeTransportError(pathOnly);
    }
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    return { status: response.status(), data };
  }

  return {
    async login(usr, pwd) {
      return send("POST", "/api/method/login", { form: { usr, pwd }, allowWrite: true });
    },
    async whoami() {
      return send("GET", "/api/method/frappe.auth.get_logged_user");
    },
    setCsrf(token) {
      csrf = typeof token === "string" && token.length > 0 ? token : null;
    },
    async getDoc(doctype, name, fields) {
      const query = fields ? `fields=${encodeURIComponent(JSON.stringify(fields))}` : null;
      return send("GET", `/api/resource/${encodeURIComponent(doctype)}/${encodeURIComponent(name)}`, { query });
    },
    async list(doctype, { filters, fields = ["name"], limit = 20 } = {}) {
      const params = new URLSearchParams();
      params.set("fields", JSON.stringify(fields));
      params.set("limit_page_length", String(limit));
      if (filters) params.set("filters", JSON.stringify(filters));
      return send("GET", `/api/resource/${encodeURIComponent(doctype)}`, { query: params.toString() });
    },
    async call(method, args = {}, { http = "POST" } = {}) {
      const path = `/api/method/${encodeURIComponent(method)}`;
      if (http === "GET") return send("GET", path, { query: encodeArgs(args) });
      return send("POST", path, { body: args });
    },
    async docMethod(doctype, name, method, args = {}) {
      const path = `/api/v2/document/${encodeURIComponent(doctype)}/${encodeURIComponent(name)}/method/${encodeURIComponent(method)}`;
      return send("POST", path, { body: args });
    },
    async setValue(doctype, name, values) {
      return send("PUT", `/api/resource/${encodeURIComponent(doctype)}/${encodeURIComponent(name)}`, { body: values });
    },
    async addTag(doctype, name, tag) {
      return this.call("frappe.desk.doctype.tag.tag.add_tag", { dt: doctype, dn: name, tag });
    },
    async newPortalTicket(doc) {
      const res = await this.call("helpdesk.helpdesk.doctype.hd_ticket.api.new", { doc });
      return { status: res.status, data: res.data, name: res.data?.message?.name ?? null };
    },
  };
}

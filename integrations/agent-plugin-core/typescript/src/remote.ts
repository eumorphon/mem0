/** Dependency-free client for the self-hosted Python REST server. */
export type BackendSelection = "platform" | "self-hosted";
export interface ConnectionOptions {
  backend?: BackendSelection;
  baseUrl?: string;
}

export function resolveConnection(options: ConnectionOptions = {}): { backend: BackendSelection; baseUrl?: string } {
  const baseUrl = options.baseUrl ?? process.env.MEM0_BASE_URL;
  const backend = options.backend ?? process.env.MEM0_BACKEND ?? (baseUrl ? "self-hosted" : "platform");
  if (backend !== "platform" && backend !== "self-hosted") throw new Error("Mem0 backend must be platform or self-hosted");
  if (backend === "self-hosted" && !baseUrl) throw new Error("Self-hosted Mem0 requires baseUrl or MEM0_BASE_URL");
  if (baseUrl) {
    const parsed = new URL(baseUrl);
    if (!["http:", "https:"].includes(parsed.protocol) || parsed.username || parsed.password || parsed.search || parsed.hash) {
      throw new Error("Mem0 base URL must be an http(s) URL without credentials, query, or fragment");
    }
  }
  return { backend, baseUrl: baseUrl?.replace(/\/+$/, "") };
}

// Structural contract permits both the upstream SDK and this REST client.
export interface MemoryOperations {
  headers: Record<string, string>;
  add(messages: any[], options?: any): Promise<any>;
  search(query: string, options?: any): Promise<any>;
  getAll(options?: any): Promise<any>;
  get(id: string): Promise<any>;
  update(id: string, options: any): Promise<any>;
  delete(id: string): Promise<any>;
  deleteAll(options?: any): Promise<any>;
}

type Options = Record<string, any>;
const identifiers = ["user_id", "agent_id", "run_id"] as const;
const aliases: Record<string, string> = { userId: "user_id", agentId: "agent_id", runId: "run_id", appId: "app_id" };

export function ossFilters(value: any): any {
  if (Array.isArray(value)) return value.map(ossFilters);
  if (!value || typeof value !== "object") return value;
  const output: Options = {};
  for (const [key, item] of Object.entries(value)) {
    if (key === "metadata") Object.assign(output, ossFilters(item));
    else output[aliases[key] ?? key] = ossFilters(item);
  }
  return output;
}

function scope(options: Options): Options {
  const output: Options = {};
  for (const key of [...identifiers, "app_id"]) {
    const camel = Object.keys(aliases).find(alias => aliases[alias] === key)!;
    const value = options[key] ?? options[camel];
    if (value !== undefined) {
      if (typeof value !== "string" || !value.trim() || /^\*+$/.test(value)) throw new Error(`Invalid Mem0 scope ${key}`);
      output[key] = value;
    }
  }
  return output;
}

function filtersFor(options: Options): Options {
  const extra = scope(options);
  const filters = ossFilters(options.filters ?? {});
  return Object.keys(extra).length ? { AND: [extra, filters] } : filters;
}

function hasCategoryFilter(value: unknown): boolean {
  if (Array.isArray(value)) return value.some(hasCategoryFilter);
  return !!value && typeof value === "object" && Object.entries(value).some(([key, item]) =>
    key === "categories" || key === "category" || hasCategoryFilter(item));
}

function validateResults(value: any): any {
  const results = Array.isArray(value) ? value : value?.results;
  if (!Array.isArray(results) || results.some(item => !item || typeof item !== "object" || !item.id)) {
    throw new Error("Invalid OSS memory response");
  }
  return value;
}

function matches(item: Options, filter: Options): boolean {
  return Object.entries(filter).every(([key, predicate]) => {
    if (key === "AND") return Array.isArray(predicate) && predicate.every(part => matches(item, part));
    if (key === "OR") return Array.isArray(predicate) && predicate.some(part => matches(item, part));
    if (key === "NOT") return !matches(item, predicate);
    const value = key in item ? item[key] : item.metadata?.[key];
    if (predicate && typeof predicate === "object") {
      return Object.entries(predicate).every(([operator, expected]) => {
        if (operator === "eq") return value === expected;
        if (operator === "ne") return value !== expected;
        if (operator === "in") return Array.isArray(expected) && expected.includes(value);
        if (operator === "nin") return value !== undefined && Array.isArray(expected) && !expected.includes(value);
        if (["gt", "gte", "lt", "lte"].includes(operator)) {
          if (!((typeof value === "number" && typeof expected === "number") ||
                (typeof value === "string" && typeof expected === "string"))) return false;
          if (operator === "gt") return value > expected;
          if (operator === "gte") return value >= expected;
          if (operator === "lt") return value < expected;
          return value <= expected;
        }
        if (operator === "icontains") return typeof expected === "string" && (Array.isArray(value)
          ? value.some(entry => typeof entry === "string" && entry.toLowerCase() === expected.toLowerCase())
          : typeof value === "string" && value.toLowerCase().includes(expected.toLowerCase()));
        if (operator === "contains") return Array.isArray(value) ? value.includes(expected)
          : typeof value === "string" && typeof expected === "string" && value.includes(expected);
        throw new Error(`Unsupported OSS listing filter ${operator}`);
      });
    }
    return value === predicate;
  });
}

function clauses(filter: Options): Options[] {
  const merge = (left: Options, right: Options): Options => {
    for (const [key, value] of Object.entries(right)) {
      if (key in left && JSON.stringify(left[key]) !== JSON.stringify(value)) throw new Error("Conflicting OSS scope predicates");
    }
    return { ...left, ...right };
  };
  const product = (left: Options[], right: Options[]): Options[] => {
    if (left.length * right.length > 100) throw new Error("Too many OSS listing scopes");
    return left.flatMap(a => right.map(b => merge(a, b)));
  };
  let output: Options[] = [{}];
  for (const [key, value] of Object.entries(filter)) {
    let parts: Options[];
    if (key === "OR") {
      parts = [];
      for (const branch of value) {
        const addition = clauses(branch);
        if (parts.length + addition.length > 100) throw new Error("Too many OSS listing scopes");
        parts.push(...addition);
      }
    } else if (key === "AND") {
      parts = value.reduce((acc: Options[], part: Options) => product(acc, clauses(part)), [{}]);
    } else parts = [{ [key]: value }];
    if (key === "NOT") throw new Error("NOT filters are unavailable on the self-hosted backend");
    output = product(output, parts);
  }
  return output;
}

export class RemoteMemoryClient implements MemoryOperations {
  readonly backend = "self-hosted";
  readonly capabilities = { categories: false, events: false, entities: false, pagination: false };
  readonly headers: Record<string, string> = {};
  readonly telemetryId = undefined;
  private readonly baseUrl: string;
  private readonly options: { apiKey: string; baseUrl: string; timeoutMs?: number };

  constructor(options: { apiKey: string; baseUrl: string; timeoutMs?: number }) {
    this.options = options;
    this.baseUrl = resolveConnection({ backend: "self-hosted", baseUrl: options.baseUrl }).baseUrl!;
  }

  private async request(path: string, method = "GET", body?: Options): Promise<any> {
    try {
      const response = await fetch(this.baseUrl + path, {
        method, headers: { "Content-Type": "application/json", "X-API-Key": this.options.apiKey },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
        signal: AbortSignal.timeout(this.options.timeoutMs ?? 120_000), redirect: "error",
      });
      if (!response.ok) throw new Error(`OSS HTTP ${response.status}`);
      if (response.status === 204) return {};
      return await response.json();
    } catch (error) {
      // No response body, credentials, request data, or remote URL in diagnostics.
      const status = error instanceof Error && /^OSS HTTP \d+$/.test(error.message) ? error.message : "OSS request failed";
      throw new Error(status);
    }
  }

  async add(messages: any[], options: Options = {}): Promise<any> {
    const ids = scope(options);
    if (!identifiers.some(key => ids[key])) throw new Error("At least one Mem0 identifier is required");
    const { app_id, ...entity } = ids;
    const metadata = { ...options.metadata, ...(app_id ? { app_id } : {}) };
    const prompt = options.prompt ?? options.customInstructions ?? options.custom_instructions;
    const effective = options.infer === false && options.deduced_memories?.length
      ? options.deduced_memories.map((content: string) => ({ role: "user", content })) : messages;
    return validateResults(await this.request("/memories", "POST", {
      messages: effective, ...entity, metadata,
      ...(options.infer === undefined ? {} : { infer: options.infer }),
      ...(prompt ? { prompt } : {}),
      ...(options.expiration_date ? { expiration_date: options.expiration_date } : {}),
    }));
  }

  async search(query: string, options: Options = {}): Promise<any> {
    if (options.categories || options.category || hasCategoryFilter(options.filters)) {
      throw new Error("Categories are unavailable on the self-hosted backend");
    }
    const results = new Map<string, Options>();
    const topK = options.topK ?? options.top_k ?? options.limit ?? 10;
    for (const filters of clauses(filtersFor(options))) {
      if (!identifiers.some(key => typeof filters[key] === "string" && filters[key].trim() && !/^\*+$/.test(filters[key]))) {
        throw new Error("Refusing unscoped OSS memory search");
      }
      const raw = validateResults(await this.request("/search", "POST", {
        query, filters, top_k: topK,
        ...(options.threshold == null ? {} : { threshold: options.threshold }),
      }));
      for (const item of Array.isArray(raw) ? raw : raw.results) {
        if (!item.id) throw new Error("Invalid OSS memory response");
        if (matches(item, filters)) results.set(item.id, item);
      }
    }
    return { results: [...results.values()].sort((a, b) => (b.score ?? 0) - (a.score ?? 0)).slice(0, topK) };
  }

  private async enumerate(options: Options, deleting = false): Promise<{ results: Options[]; incomplete: boolean }> {
    if ((options.page ?? 1) !== 1) throw new Error("OSS memory listing does not support pagination");
    const filters = filtersFor(options);
    const results = new Map<string, Options>();
    let incomplete = false;
    const queries = new Set<string>();
    for (const clause of clauses(filters)) {
      const query = new URLSearchParams({ top_k: "1000", show_expired: String(deleting || (options.showExpired ?? options.show_expired ?? false)) });
      let scoped = false;
      for (const key of identifiers) {
        const value = clause[key];
        if (typeof value === "string" && value.trim() && !/^\*+$/.test(value)) {
          query.set(key, value); scoped = true;
        }
      }
      if (!scoped) throw new Error("Refusing unscoped OSS memory enumeration");
      if (queries.has(query.toString())) continue;
      queries.add(query.toString());
      const raw = await this.request(`/memories?${query}`);
      const items = Array.isArray(raw) ? raw : raw.results;
      if (!Array.isArray(items) || items.some(item => !item?.id)) throw new Error("Invalid OSS memory enumeration");
      incomplete ||= items.length >= 1000;
      for (const item of items) if (matches(item, filters)) results.set(item.id, item);
    }
    return { results: [...results.values()], incomplete };
  }

  async getAll(options: Options = {}): Promise<any> {
    const limit = options.topK ?? options.top_k ?? options.limit ?? options.pageSize ?? options.page_size;
    if (limit !== undefined && (!Number.isInteger(limit) || limit < 0)) throw new Error("Invalid OSS listing limit");
    const listing = await this.enumerate(options);
    return { ...listing, results: limit === undefined ? listing.results : listing.results.slice(0, limit) };
  }
  async get(id: string): Promise<any> { return this.request(`/memories/${encodeURIComponent(id)}`); }
  async update(id: string, options: Options | string): Promise<any> {
    return this.request(`/memories/${encodeURIComponent(id)}`, "PUT", typeof options === "string" ? { text: options } : options);
  }
  async delete(id: string): Promise<any> { return this.request(`/memories/${encodeURIComponent(id)}`, "DELETE"); }
  async history(id: string): Promise<any> { return this.request(`/memories/${encodeURIComponent(id)}/history`); }
  async deleteAll(options: Options = {}): Promise<any> {
    const listing = await this.enumerate(options, true);
    if (listing.incomplete) throw new Error("Refusing deletion: OSS enumeration is capped at 1000 and may be incomplete");
    for (const item of listing.results) await this.delete(item.id);
    return { deleted: listing.results.length };
  }
}

import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { RemoteMemoryClient, resolveConnection } from "../src/remote.ts";

const originalFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = originalFetch; });
const makeClient = () => new RemoteMemoryClient({ apiKey: "private-key", baseUrl: "https://memory.example/prefix/" });

test("remote writes normalize aliases and put app_id in metadata", async () => {
  const calls: any[] = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return Response.json({ results: [] });
  };
  await makeClient().add([{ role: "user", content: "A fact" }], {
    userId: "user", appId: "repo", runId: "session", customInstructions: "Extract facts", customCategories: ["automatic"],
  });
  assert.equal(calls[0].url, "https://memory.example/prefix/memories");
  assert.equal(calls[0].init.headers["X-API-Key"], "private-key");
  const body = JSON.parse(calls[0].init.body);
  assert.deepEqual(body.metadata, { app_id: "repo" });
  assert.equal(body.user_id, "user");
  assert.equal(body.run_id, "session");
  assert.equal(body.prompt, "Extract facts");
  assert.equal(body.custom_categories, undefined);
});

test("remote searches translate nested metadata and reject unsupported categories", async () => {
  globalThis.fetch = async (_url, init) => {
    assert.deepEqual(JSON.parse(init!.body as string).filters, { user_id: "user", app_id: "repo", label: "categories" });
    return Response.json({ results: [] });
  };
  await makeClient().search("fact", { filters: { user_id: "user", metadata: { app_id: "repo", label: "categories" } } });
  await assert.rejects(makeClient().search("fact", { filters: { categories: ["work"] } }), /Categories/);
});

test("bulk deletion enumerates and filters IDs before deleting", async () => {
  const deleted: string[] = [];
  globalThis.fetch = async (url, init) => {
    if (init?.method === "DELETE") { deleted.push(String(url)); return Response.json({ message: "deleted" }); }
    assert.match(String(url), /user_id=user/);
    return Response.json({ results: [
      { id: "own", user_id: "user", run_id: "session", metadata: { app_id: "repo" } },
      { id: "other-repo", user_id: "user", run_id: "session", metadata: { app_id: "other" } },
      { id: "other-session", user_id: "user", run_id: "old", metadata: { app_id: "repo" } },
    ] });
  };
  await makeClient().deleteAll({ userId: "user", appId: "repo", runId: "session" });
  assert.deepEqual(deleted, ["https://memory.example/prefix/memories/own"]);
});

test("capped and malformed enumerations refuse deletion", async () => {
  globalThis.fetch = async () => Response.json({ results: Array.from({ length: 1000 }, (_, i) => ({ id: String(i), user_id: "user" })) });
  await assert.rejects(makeClient().deleteAll({ userId: "user" }), /incomplete/);
  globalThis.fetch = async () => Response.json({ unexpected: true });
  await assert.rejects(makeClient().add([], { userId: "user" }), /Invalid OSS/);
  await assert.rejects(makeClient().search("fact", { userId: "user" }), /Invalid OSS/);
  globalThis.fetch = async () => Response.json({ results: [{}] });
  await assert.rejects(makeClient().add([], { userId: "user" }), /Invalid OSS/);
});

test("transport errors are redacted and never fall back", async () => {
  let count = 0;
  globalThis.fetch = async () => { count++; throw new Error("private-key https://memory.example"); };
  await assert.rejects(makeClient().search("fact", { userId: "user" }), { message: "OSS request failed" });
  assert.equal(count, 1);
});

test("explicit backend and URL override environment", () => {
  const original = process.env.MEM0_BASE_URL;
  process.env.MEM0_BASE_URL = "https://environment.example";
  try {
    assert.equal(resolveConnection().backend, "self-hosted");
    assert.deepEqual(resolveConnection({ backend: "platform", baseUrl: "https://explicit.example" }), {
      backend: "platform", baseUrl: "https://explicit.example",
    });
  } finally {
    if (original === undefined) delete process.env.MEM0_BASE_URL;
    else process.env.MEM0_BASE_URL = original;
  }
});

test("search keeps only the exact user, repository, session, and directory", async () => {
  const valid = { id: "valid", user_id: "u", run_id: "s", score: 1, metadata: { app_id: "repo", dirs: ["src"] } };
  globalThis.fetch = async () => Response.json({ results: [valid,
    { ...valid, id: "wrong-user", user_id: "other" },
    { ...valid, id: "wrong-run", run_id: "old" },
    { ...valid, id: "wrong-repo", metadata: { ...valid.metadata, app_id: "other" } },
    { ...valid, id: "sibling-dir", metadata: { ...valid.metadata, dirs: ["src-other"] } },
  ] });
  const found = await makeClient().search("fact", { userId: "u", runId: "s", appId: "repo", filters: { dirs: { contains: "src" } } });
  assert.deepEqual(found.results.map((item: any) => item.id), ["valid"]);
});

test("comparison filters retain matching returned memories", async () => {
  const cases = [
    ["gt", 1, 2, 0], ["gte", 2, 2, 1], ["lt", 2, 1, 2], ["lte", 2, 2, 3],
    ["nin", [3], 4, 3], ["icontains", "cobalt", "COBALT storage", "amber"],
  ];
  for (const [operator, expected, passing, failing] of cases) {
    globalThis.fetch = async () => Response.json({ results: [
      { id: "pass", user_id: "u", metadata: { value: passing } },
      { id: "fail", user_id: "u", metadata: { value: failing } },
    ] });
    const found = await makeClient().search("fact", { userId: "u", filters: { value: { [operator as string]: expected } } });
    assert.deepEqual(found.results.map((item: any) => item.id), ["pass"]);
  }
});

test("browsing limits and expiry do not truncate deletion enumeration", async () => {
  const deleted: string[] = [];
  const expiry: string[] = [];
  globalThis.fetch = async (url, init) => {
    if (init?.method === "DELETE") { deleted.push(String(url)); return Response.json({ message: "deleted" }); }
    expiry.push(new URL(String(url)).searchParams.get("show_expired")!);
    return Response.json({ results: [1, 2, 3].map(id => ({ id: String(id), user_id: "u" })) });
  };
  for (const name of ["topK", "top_k", "limit", "pageSize", "page_size"]) {
    const found = await makeClient().getAll({ userId: "u", [name]: 1 });
    assert.equal(found.results.length, 1);
  }
  await makeClient().deleteAll({ userId: "u", limit: 1 });
  assert.equal(deleted.length, 3);
  assert.deepEqual(expiry, ["false", "false", "false", "false", "false", "true"]);
});

test("clause bound prevents oversized intermediate allocations", async () => {
  const branches = (key: string) => ({ OR: Array.from({ length: 11 }, (_, i) => ({ [key]: i })) });
  const original = Array.prototype.flatMap;
  Array.prototype.flatMap = function(callback: any, thisArg?: any): any[] {
    const result = Reflect.apply(original, this, [callback, thisArg]);
    assert.ok(result.length <= 100, "Clause allocation exceeded bound");
    return result;
  };
  try {
    await assert.rejects(makeClient().search("fact", { filters: { AND: [branches("a"), branches("b"), branches("c")] } }), /Too many OSS/);
  } finally { Array.prototype.flatMap = original; }
});

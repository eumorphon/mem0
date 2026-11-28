import { afterEach, describe, expect, it, vi } from "vitest";
import { mem0ConfigSchema } from "../config.ts";
import { createProvider, providerToBackend } from "../providers.ts";
import { captureEvent } from "../telemetry.ts";

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

describe("remote OSS", () => {
  it("preserves upstream file fallback conditions for hosted and embedded modes", () => {
    const file = { apiKey: "file-key", baseUrl: "https://file.example" };
    const explicit = mem0ConfigSchema.parse({ apiKey: "plugin-key" }, file);
    expect(explicit.apiKey).toBe("plugin-key");
    expect(explicit.baseUrl).toBeUndefined();
    const fallback = mem0ConfigSchema.parse({ baseUrl: "https://plugin.example" }, file);
    expect(fallback.apiKey).toBe("file-key");
    expect(fallback.baseUrl).toBe("https://file.example");
    const embedded = mem0ConfigSchema.parse({ mode: "open-source" }, file);
    expect(embedded.apiKey).toBeUndefined();
    expect(embedded.baseUrl).toBeUndefined();
  });

  it("preserves legacy URL overrides and explicit configuration precedence", () => {
    expect(mem0ConfigSchema.parse({ apiKey: "key", baseUrl: "https://dedicated.example" }).mode).toBe("platform");
    expect(mem0ConfigSchema.parse({}, { apiKey: "key", baseUrl: "https://dedicated.example" }).mode).toBe("platform");
    vi.stubEnv("MEM0_BASE_URL", "https://environment.example");
    vi.stubEnv("MEM0_API_KEY", "environment-key");
    expect(mem0ConfigSchema.parse({}).mode).toBe("self-hosted");
    const config = mem0ConfigSchema.parse({ mode: "self-hosted", baseUrl: "https://explicit.example", apiKey: "explicit-key" });
    expect(config.baseUrl).toBe("https://explicit.example");
    expect(config.apiKey).toBe("explicit-key");
  });

  it("uses scoped OSS CRUD and probes connection without platform telemetry", async () => {
    const calls: Array<{ url: string; method?: string; body?: any }> = [];
    vi.stubGlobal("fetch", vi.fn(async (url, init) => {
      expect(String(url)).toMatch(/^https:\/\/memory.example\//);
      expect(init.headers["X-API-Key"]).toBe("server-key");
      const body = init.body ? JSON.parse(init.body) : undefined;
      calls.push({ url: String(url), method: init.method, body });
      if (String(url).endsWith("/search")) {
        expect(body.filters.user_id).toBe("user");
        return Response.json({ results: [] });
      }
      if (init.method === "POST") return Response.json({ results: [{ id: "one", memory: "fact", event: "ADD" }] });
      if (init.method === "GET") return Response.json({ results: [{ id: "one", user_id: "user", run_id: "run", metadata: { app_id: "repo" } }] });
      return Response.json({ message: "done" });
    }));
    const config = mem0ConfigSchema.parse({ mode: "self-hosted", apiKey: "server-key", baseUrl: "https://memory.example", userId: "user" });
    const provider = createProvider(config, {} as never);
    const backend = providerToBackend(provider, "user");
    await backend.add("fact", undefined, { appId: "repo", runId: "run", infer: false });
    expect(calls[0].body).toMatchObject({ user_id: "user", run_id: "run", metadata: { app_id: "repo" } });
    await backend.search("fact", { appId: "repo", runId: "run" });
    expect(calls[1].body.filters).toEqual({ user_id: "user", app_id: "repo", run_id: "run" });
    expect(await backend.status()).toMatchObject({ connected: true, backend: "self-hosted" });
    const before = calls.length;
    captureEvent("test", {}, { apiKey: "server-key", mode: "self-hosted" });
    expect(calls).toHaveLength(before);
    await backend.delete(undefined, { all: true, appId: "repo", runId: "run" });
    expect(calls.at(-1)).toMatchObject({ method: "DELETE", url: "https://memory.example/memories/one" });
    await expect(backend.listMemories({ category: "work" })).rejects.toThrow(/unavailable/);
    vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("offline"); }));
    await expect(backend.status()).rejects.toThrow("OSS request failed");
  });
});

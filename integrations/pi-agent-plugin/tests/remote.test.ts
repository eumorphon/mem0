import { afterEach, expect, it, vi } from "vitest";

vi.mock("../src/config/index.ts", () => ({
  CONFIG_DIR: "/unused-remote-telemetry",
  loadConfig: () => ({
    backend: "self-hosted", baseUrl: "https://memory.example", apiKey: "server-key", userId: "user",
    defaultScope: "project", autoCapture: true, contextInjection: true, searchThreshold: 0.3,
  }),
}));
import mem0Extension from "../src/entry.ts";

afterEach(() => vi.unstubAllGlobals());

it("routes Pi recall and capture through scoped remote OSS without telemetry", async () => {
  const listeners = new Map<string, (...args: any[]) => any>();
  const calls: any[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url, init) => {
    expect(String(url)).toMatch(/^https:\/\/memory.example\//);
    expect(init.headers["X-API-Key"]).toBe("server-key");
    calls.push({ url: String(url), body: JSON.parse(init.body) });
    return Response.json({ results: [] });
  }));
  mem0Extension({ on: (name, listener) => listeners.set(name, listener), registerTool: vi.fn(), registerCommand: vi.fn() } as never);
  await listeners.get("session_start")!({}, { cwd: process.cwd(), sessionManager: { getSessionFile: () => "/tmp/session.jsonl" } });
  await listeners.get("before_agent_start")!({ prompt: "How is the repository configured?", systemPrompt: "" }, {});
  await listeners.get("agent_end")!({ messages: [{ role: "user", content: "Remember this repository fact." }] });
  expect(calls).toHaveLength(2);
  expect(calls[0].body.filters).toMatchObject({ user_id: "user", app_id: expect.any(String) });
  expect(calls[1].body).toMatchObject({ user_id: "user", metadata: { app_id: calls[0].body.filters.app_id } });
  expect(calls[1].body.custom_categories).toBeUndefined();
});

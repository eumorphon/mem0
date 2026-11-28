import { expect, test } from "bun:test";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

test("remote plugin exposes OSS tools without hosted category setup or telemetry", () => {
  const home = mkdtempSync(join(tmpdir(), "mem0-opencode-remote-"));
  const script = `
    import plugin from './opencode-mem0.ts';
    import { mkdirSync, writeFileSync } from 'node:fs';
    mkdirSync(process.env.HOME + '/.mem0', { recursive: true });
    writeFileSync(process.env.HOME + '/.mem0/settings.json', JSON.stringify({ apiKey: 'stale-settings-key' }));
    const calls = [];
    globalThis.fetch = async (url, init) => {
      if (!String(url).startsWith('https://memory.example/')) throw new Error('Unexpected remote destination');
      if (init.headers['X-API-Key'] !== 'server-key') throw new Error('Missing OSS auth');
      calls.push({ url:String(url), body:JSON.parse(init.body) });
      return Response.json({ results:[] });
    };
    const shell = () => ({quiet:async()=>({stdout:Buffer.from('main')})});
    const hooks = await plugin({$:shell,client:{app:{log:async()=>{}}}});
    for (const name of ['delete_entities','list_entities','get_event_status']) if (name in hooks.tool) throw new Error('Hosted tool exposed');
    await hooks.tool.add_memory.execute({text:'A durable fact'},{});
    await hooks.tool.search_memories.execute({query:'durable fact'},{});
    if (calls.length !== 2) throw new Error('Unexpected hosted setup/telemetry call');
    if (calls[0].body.metadata.app_id !== 'repo') throw new Error('Missing repository metadata');
    if (calls[1].body.filters.user_id !== 'user' || calls[1].body.filters.app_id !== 'repo') throw new Error('Unscoped search');
    console.log('remote passed');
  `;
  try {
    const output = execFileSync(process.execPath, ["--eval", script], {
      cwd: import.meta.dir,
      env: { ...process.env, HOME: home, USERPROFILE: home, MEM0_BASE_URL: "https://memory.example", MEM0_BACKEND: "self-hosted", MEM0_API_KEY: "server-key", MEM0_APP_ID: "repo", MEM0_USER_ID: "user" },
      encoding: "utf8",
    });
    expect(output).toContain("remote passed");
  } finally { rmSync(home, { recursive: true, force: true }); }
});

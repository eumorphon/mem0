#!/usr/bin/env python3
"""Opt-in OSS smoke test. Only creates isolated fixtures and deletes their returned IDs."""
import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "integrations/agent-plugin-core/python"))
import memory_core as core  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--key-file", type=Path, help="Read a plain API key from this file only into memory")
    args = parser.parse_args()
    key = args.key_file.expanduser().read_text().strip() if args.key_file else os.environ.get("MEM0_API_KEY", "")
    if not key:
        raise SystemExit("An API key is required")
    os.environ.update(MEM0_BACKEND="self-hosted", MEM0_BASE_URL=args.base_url, MEM0_API_KEY=key)
    marker = "fork-smoke-" + uuid.uuid4().hex
    identifiers = []
    try:
        for lane in ("user_id", "agent_id"):
            response, _, _ = core._request_json(core.api_base_url() + "/memories", key, {
                lane: marker, "run_id": marker,
                "messages": [{"role": "user", "content": f"The {marker} verification fixture uses cobalt storage."}],
                "metadata": {"app_id": marker, "dirs": ["src"]}, "infer": False,
            }, 60)
            results = response.get("results", [])
            identifiers.extend(str(item["id"]) for item in results if item.get("id"))
            assert results, "OSS direct storage returned no fixtures"
            found, _, _ = core._remote_search_json(key, {
                "query": marker + " cobalt storage", "filters": {lane: marker, "app_id": marker}, "top_k": 10,
            }, 30)
            assert found["results"], "OSS scoped search did not return its fixture"
        javascript = r'''
import { RemoteMemoryClient } from './integrations/agent-plugin-core/typescript/src/remote.ts';
const client = new RemoteMemoryClient({ apiKey: process.env.MEM0_API_KEY, baseUrl: process.env.MEM0_BASE_URL });
const marker = process.env.MEM0_SMOKE_MARKER;
const ids = [];
try {
  const added = await client.add([{role:'user',content:`The ${marker} fixture prefers cobalt storage.`}], {userId:marker,appId:marker,runId:marker,infer:false});
  for (const item of added.results) if(item.id) ids.push(item.id);
  if (!ids.length) throw new Error('No TypeScript fixtures');
  const found = await client.search(marker+' cobalt storage',{filters:{AND:[{user_id:marker},{metadata:{app_id:marker}},{run_id:marker}]},topK:10,threshold:0});
  if (!found.results.length) throw new Error('TypeScript scoped search returned no fixtures');
  const item = await client.get(ids[0]);
  if (item.id !== ids[0]) throw new Error('TypeScript get failed');
  await client.update(ids[0],{text:`The ${marker} fixture now prefers amber storage.`});
  const listed=await client.getAll({userId:marker,appId:marker,runId:marker});
  if (listed.incomplete || !listed.results.some(item=>item.id===ids[0])) throw new Error('Scoped enumeration failed');
  console.log('TypeScript remote CRUD and scoped search passed');
} finally {
  for (const id of ids) await client.delete(id);
}
'''
        environment = {**os.environ, "MEM0_SMOKE_MARKER": marker + "-ts"}
        result = subprocess.run(["node", "--input-type=module", "-"], input=javascript, cwd=ROOT,
                                env=environment, text=True, capture_output=True)
        if result.returncode:
            raise RuntimeError("TypeScript live smoke failed; remote diagnostics suppressed")
        print(result.stdout.strip())
        print(json.dumps({"python_remote": "passed", "created_ids": len(identifiers), "fixture": marker}))
    finally:
        failed = [identifier for identifier in identifiers if not core._delete_memory(core.api_base_url(), key, identifier)]
        if failed:
            raise RuntimeError("Fixture cleanup failed for IDs: " + ", ".join(failed))


if __name__ == "__main__":
    main()

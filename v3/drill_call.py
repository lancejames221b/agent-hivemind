"""Tiny MCP-over-HTTP caller for the drill (stdlib only). Usage: drill_call.py <url> <tokenfile> <tool> '<json args>'"""
import json, sys, urllib.request

url, tokfile, tool, args = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4] if len(sys.argv) > 4 else "{}")
req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                              "params": {"name": tool, "arguments": args}}).encode(),
                             {"Authorization": "Bearer " + open(tokfile).read().strip(),
                              "Accept": "application/json, text/event-stream", "Content-Type": "application/json"})
body = urllib.request.urlopen(req, timeout=30).read().decode()  # JSON, or SSE: take the last data: line
res = json.loads(body if body.lstrip().startswith("{") else [x for x in body.splitlines() if x.startswith("data:")][-1][5:])["result"]
print(json.dumps(res.get("structuredContent", {}).get("result") or json.loads(res["content"][0]["text"]), indent=1))

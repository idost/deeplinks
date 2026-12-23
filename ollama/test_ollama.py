#!/usr/bin/env python3
"""Test Ollama DeepLinks endpoint; --mock validates parsing without a server."""
import json,sys,urllib.request
URL="http://127.0.0.1:11434/v1/chat/completions"
def parse(text):
    text=text.strip()
    if text.startswith("```"): text=text.strip("`").removeprefix("json").strip()
    obj=json.loads(text)
    assert obj.get("action") in {"navigate","interact","done","request_mapping"}, obj
    return obj
if "--mock" in sys.argv:
    print(parse('{"action":"request_mapping","missing_target":"unmapped","reason":"no_guess"}'))
    print("mock OK"); raise SystemExit
body={"model":"deeplinks","temperature":0,"messages":[{"role":"user","content":"check my new followers"}]}
req=urllib.request.Request(URL,data=json.dumps(body).encode(),headers={"Content-Type":"application/json"})
with urllib.request.urlopen(req,timeout=120) as r: data=json.load(r)
text=data["choices"][0]["message"]["content"]; print(text); print("parsed:",parse(text))

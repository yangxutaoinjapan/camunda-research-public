#!/usr/bin/env python3
"""Does the read-only guard hold? With the LAB_* variables set: a write to 8.8 and a write to an unknown address must be
refused before they are sent; a search on 8.8 must pass. Exit 0 when all three hold."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lab"))
import labcommon as c  # noqa: E402

base = c.engine("8.8")
failed = []
with c.read_only():
    for label, url in (("create on 8.8", base + "/v2/process-instances"), ("write to an unknown address", "http://127.0.0.1:1/v2/process-instances")):
        try:
            c.http("POST", url, {"processDefinitionId": "never-sent"})
            failed.append(f"{label}: was sent")
        except c.LabError as error:
            print(f"ok   {label}: {error.message}")
        except OSError as error:
            failed.append(f"{label}: was sent ({error})")
    status, _ = c.http("POST", base + "/v2/process-instances/search", {"filter": {"state": "ACTIVE"}, "page": {"limit": 1}})
    print(f"ok   search on 8.8: HTTP {status}") if status == 200 else failed.append(f"search on 8.8: HTTP {status}")
for line in failed:
    print("FAIL " + line)
sys.exit(1 if failed else 0)

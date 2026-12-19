#!/usr/bin/env python3
"""A stand-in for the `tailscale` CLI: `status --json` and `whois --json <ip>`, answered from the
JSON file named by FAKE_TAILSCALE_NODES:
  {"self_ip": "100.64.0.1",
   "nodes": {"100.64.0.1": {"id": "nOffice1", "name": "office-box", "tags": ["tag:server"]}}}
A node may set "domain" to sit in another tailnet (default example.ts.net; "" for none) and
"sharee": true to be shared in. "magicdns" sets this tailnet's MagicDNS suffix (default
example.ts.net; "" for none).
Device names are made up; the real tailnet is never asked."""
import json
import os
import sys

data = json.load(open(os.environ["FAKE_TAILSCALE_NODES"]))
args = sys.argv[1:]


def node(ip):
    n = data["nodes"].get(ip)
    if n is None:
        print(f"peer {ip} not found", file=sys.stderr)
        sys.exit(1)
    return n


def dns_name(n):
    domain = n.get("domain", "example.ts.net")
    return f"{n['name']}.{domain}." if domain else f"{n['name']}."


def status_entry(ip, n):
    return {"ID": n["id"], "TailscaleIPs": [ip], "DNSName": dns_name(n), "HostName": n["name"],
            "ShareeNode": bool(n.get("sharee"))}


if args[:2] == ["status", "--json"]:
    me = data["self_ip"]
    print(json.dumps({"MagicDNSSuffix": data.get("magicdns", "example.ts.net"),
                      "Self": status_entry(me, node(me)),
                      "Peer": {f"key-{ip}": status_entry(ip, n)
                               for ip, n in data["nodes"].items() if ip != me}}))
elif args[:2] == ["whois", "--json"] and len(args) == 3:
    n = node(args[2])
    print(json.dumps({"Node": {"StableID": n["id"],
                               "Name": dns_name(n),
                               "ComputedName": n["name"], "Tags": n.get("tags")},
                      "UserProfile": {"LoginName": "tagged-devices"}}))
else:
    print("fake tailscale: unsupported " + " ".join(args), file=sys.stderr)
    sys.exit(2)

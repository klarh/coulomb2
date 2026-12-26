#!/usr/bin/python
"""Before Caddy asks Let's Encrypt for certificates: does each name it will serve point at this
server? (A name that doesn't fails each request, and enough failures lock certificates out for
a while.) This server's addresses: its own (facts) and the one Ansible reached it at; a name's:
as Cloudflare has them where it says (a proxied name's origin), else what DNS answers here.
Reads only.
"""

from __future__ import annotations

import socket


def resolve(host: str) -> list[str]:
    try:
        got = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return []
    return sorted({addr[0].split("%")[0] for _, _, _, _, addr in got})


def check(p: dict, resolver=resolve) -> list[str]:
    """What's wrong: a line for each name that doesn't point here ([] if all do)."""
    server = {str(a).split("%")[0] for a in p.get("server_addresses") or []}
    if p.get("connect_host"):
        server |= set(resolver(p["connect_host"]))
    known = p.get("known") or {}
    wrong = []
    for name in p.get("names") or []:
        if not name:
            continue
        at = list(known.get(name) or []) or resolver(name)
        if not at:
            wrong.append(f"{name} doesn't resolve: give it an A (and AAAA) record for this server")
        elif not server & set(at):
            wrong.append(f"{name} points at {', '.join(at)}, not this server ({', '.join(sorted(server)) or '?'})")
    return wrong


def main():
    from ansible.module_utils.basic import AnsibleModule

    m = AnsibleModule(argument_spec={
        "names": {"type": "list", "elements": "str", "required": True},
        "server_addresses": {"type": "list", "elements": "str", "default": []},
        "connect_host": {"type": "str", "default": ""},
        "known": {"type": "dict", "default": {}},
    }, supports_check_mode=True)
    wrong = check(m.params)
    if wrong:
        m.fail_json(msg="DNS: " + "; ".join(wrong) + ". (Or coulomb_dns_check: false, if it's right as it is.)")
    m.exit_json(changed=False)


if __name__ == "__main__":
    main()

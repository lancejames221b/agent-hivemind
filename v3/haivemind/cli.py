"""haivemind-rooms CLI. Granting, approving and revoking access are here only, never in MCP,
and they refuse to run without a terminal: a person runs them."""
import argparse, datetime, getpass, json, os, sys


def person():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("refused: access changes need a person at a terminal")


def when(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def main(argv=None):
    p = argparse.ArgumentParser(prog="haivemind-rooms")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--host", default="127.0.0.1"); s.add_argument("--port", type=int, default=8910)
    r = sub.add_parser("room").add_subparsers(dest="act", required=True)
    c = r.add_parser("create"); c.add_argument("name"); c.add_argument("--owner", required=True)
    r.add_parser("list")
    for a in ("members", "archive"):
        r.add_parser(a).add_argument("room")
    for a in ("invite", "approve", "revoke", "renew"):
        x = r.add_parser(a); x.add_argument("room"); x.add_argument("member")
        if a == "invite":
            x.add_argument("--role", default="member", choices=["member", "reader"])
    sh = sub.add_parser("share").add_subparsers(dest="act", required=True)
    sh.add_parser("list").add_argument("room", nargs="?")
    for a in ("approve", "reject"):
        sh.add_parser(a).add_argument("pending_id")
    au = sub.add_parser("audit").add_subparsers(dest="act", required=True)
    au.add_parser("verify"); t = au.add_parser("tail"); t.add_argument("-n", type=int, default=20)
    a = p.parse_args(argv)

    if a.cmd == "serve":
        from .server import serve
        return serve(a.host, a.port)

    from .rooms import Denied, Rooms
    from .server import DATA, PUBLIC_URL
    R = Rooms(DATA)
    try:
        if a.cmd == "room":
            if a.act == "create":
                print(f"room {a.name} created, owner {a.owner}. Owner token file: {R.create_room(a.name, a.owner)}")
                print(f"Share policy: {R.dir / 'policy' / (a.name + '.toml')}")
            elif a.act == "list":
                for x in R.db.execute("select * from rooms"):
                    print(x["name"], "owner", x["owner"], "archived" if x["archived"] else "")
            elif a.act == "members":
                for m in R.members(a.room):
                    print(f"{m['name']:16} {m['role']:7} {m['status']:8} expires {when(m['expires'])}  last used {when(m['last_used'])} {m['last_src'] or ''}")
            elif a.act == "invite":
                person(); code = R.invite(a.room, a.member, a.role)
                print(f"One-time link for {a.member}, valid 24h. Send it over a channel you already trust:\n{PUBLIC_URL}/join/{code}")
                print(f"When they accept, they see a six-digit code. Get it from them, then: haivemind-rooms room approve {a.room} {a.member}")
            elif a.act == "approve":
                person(); R.approve(a.room, a.member, getpass.getpass(f"Code {a.member} reads to you: "))
                print(f"{a.member} is active in {a.room}")
            elif a.act == "revoke":
                person(); print(f"revoked {R.revoke(a.room, a.member)} seat(s)")
            elif a.act == "renew":
                person(); print(f"renewed {R.renew(a.room, a.member)} seat(s) for 90 days")
            elif a.act == "archive":
                person(); R.db.execute("update rooms set archived=strftime('%s','now') where name=?", (a.room,))
                R.audit("archive", a.room, "person"); print(f"{a.room} archived; every token for it is dead")
        elif a.cmd == "share":
            if a.act == "list":
                for x in R.pending_list(a.room):
                    print(f"\n{x['id']}  {x['room']}  {x['kind']} by {x['by_member']}  {when(x['created'])}  why: {', '.join(x['reasons'])}")
                    print(json.dumps(x["payload"], indent=2)[:4000])
            else:
                person(); print(R.pending_decide(a.pending_id, a.act == "approve") or "rejected")
        elif a.cmd == "audit":
            if a.act == "verify":
                ok, at = R.audit_verify(); print("audit chain ok, head " + at if ok else f"audit chain BROKEN at row {at}")
                return 0 if ok else 1
            for x in list(R.db.execute("select * from audit order by seq desc limit ?", (a.n,)))[::-1]:
                print(when(x["ts"]), x["room"] or "-", x["actor"] or "-", x["event"], x["detail"])
    except Denied as e:
        sys.exit(f"refused: {e}")


if __name__ == "__main__":
    sys.exit(main())

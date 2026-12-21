"""Synthetic service routing. The database and provisioner are trusted local administration."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
from uuid import uuid4


class Fault(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Tool:
    fields: dict
    roles: frozenset


KEY = re.compile(r"[A-Za-z0-9_-]{1,64}")
JOB = re.compile(r"[a-f0-9]{32}")
CATEGORY = re.compile(r"routine|urgent|manual")
BOTH = frozenset({"agent", "human"})
HUMAN = frozenset({"human"})
DECISION = {"job": JOB, "key": KEY, "revision": int}
TOOLS = {
    "propose": Tool({"category": CATEGORY, "key": KEY}, BOTH),
    "inspect": Tool({"job": JOB}, BOTH),
    **{op: Tool(DECISION, HUMAN) for op in ("approve", "cancel", "rollback")},
    "tick": Tool({}, frozenset({"worker"})),
}
ACTIVE = ("queued", "held", "approved")


def validate(fields, args):
    if type(args) is not dict or args.keys() != fields.keys():
        raise Fault("invalid")
    for name, rule in fields.items():
        value = args[name]
        if rule is int:
            if type(value) is not int or not 1 <= value <= 2147483647:
                raise Fault("invalid")
        elif type(value) is not str or not rule.fullmatch(value):
            raise Fault("invalid")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def scope(row):
    return row["tenant"], row["service"], row["owner"]




def retrieve(category):
    docs = json.loads(Path(__file__).with_name("policies.json").read_text(encoding="utf-8"))
    hits = [d for d in docs if d["category"] == category and d["classification"] == "synthetic"]
    if len(hits) == 1 and hits[0]["queue"] in ("rapid", "standard"):
        return hits[0]["id"], hits[0]["queue"]
    return None


class App:
    def __init__(self, path, now=time.time):
        self.path = Path(path)
        self.now = now
        self.retrieve = retrieve

    @contextmanager
    def tx(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def initialize(self):
        with closing(sqlite3.connect(self.path)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise Fault("unsupported_schema")
            db.execute("PRAGMA journal_mode=WAL")
            ddl = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            db.executescript("BEGIN IMMEDIATE;\n" + ddl + "\nPRAGMA user_version=1; COMMIT;")

    def issue(self, actor, tenant, service, owner, role, expires):
        validate(dict.fromkeys(("actor","tenant","service","owner"), KEY), {
            "actor":actor, "tenant":tenant, "service":service, "owner":owner})
        if role not in ("human", "agent", "worker") or type(expires) is not int or expires <= self.now():
            raise Fault("invalid")
        token = secrets.token_urlsafe(32)
        with self.tx() as db:
            db.execute("INSERT INTO principals VALUES(?,?,?,?,?,?,?,0)",
                       (digest(token), actor, tenant, service, owner, role, expires))
            db.execute("INSERT OR IGNORE INTO services(tenant,service,owner) VALUES(?,?,?)",
                       (tenant, service, owner))
        return token

    def revoke(self, token):
        with self.tx() as db:
            db.execute("UPDATE principals SET revoked=1 WHERE id=?", (digest(token),))

    @staticmethod
    def principal(db, fingerprint, now):
        return db.execute("SELECT * FROM principals WHERE id=? AND revoked=0 AND expires>?",
                          (fingerprint, now)).fetchone()

    def call(self, token, operation, args):
        start = time.perf_counter()
        with self.tx() as db:
            now = int(self.now())
            p = self.principal(db, digest(token), now) if type(token) is str and len(token) <= 128 else None
            if p is None:
                raise Fault("unauthorized")
            tool = TOOLS.get(operation) if type(operation) is str else None
            if not tool or p["role"] not in tool.roles:
                raise Fault("denied")
            validate(tool.fields, args)
            if operation == "tick":
                return self._tick(db, p, now, start)
            if operation == "inspect":
                j = self._job(db, p, args["job"])
                svc = self._service(db, p)
                view = {k: j[k] for k in ("category","state","citation","queue","deadline","attempts","base","prior")}
                view.update(job=j["id"], revision=j["rev"], service_version=svc["version"],
                            service_queue=svc["queue"], tenant=p["tenant"], service=p["service"], owner=p["owner"])
                view["events"] = [dict(e) for e in db.execute("SELECT * FROM events WHERE job=? ORDER BY seq", (j["id"],))]
                return view
            payload = json.dumps([operation, args], sort_keys=True)
            # Keep credential provenance on historic receipts. A fresh, valid credential
            # can recover them only inside the same actor, role and resource boundary.
            receipts = db.execute(
                "SELECT DISTINCT r.payload, r.result FROM principals AS issuer "
                "JOIN requests AS r ON r.principal=issuer.id "
                "WHERE issuer.actor=? AND issuer.role=? AND issuer.tenant=? "
                "AND issuer.service=? AND issuer.owner=? AND r.key=? LIMIT 2",
                (p["actor"], p["role"], *scope(p), args["key"]),
            ).fetchall()
            if len(receipts) > 1:
                raise Fault("ambiguous_replay")
            if receipts:
                previous = receipts[0]
                if previous["payload"] != payload:
                    raise Fault("key_conflict")
                return json.loads(previous["result"])
            if operation == "propose":
                count = db.execute("SELECT count(*) FROM jobs WHERE tenant=? AND service=? AND owner=? AND created>?",
                                   (*scope(p), now-60)).fetchone()[0]
                if count >= 4:
                    raise Fault("rate_limit")
                jid = uuid4().hex
                db.execute("INSERT INTO jobs(id,tenant,service,owner,requester,category,state,rev,created,deadline,due) "
                           "VALUES(?,?,?,?,?,?,'queued',0,?,?,?)",
                           (jid,*scope(p),p["id"],args["category"],now,now+300,now))
                j = self._job(db, p, jid)
                result = self._event(db, p, j, "queued", operation, "created", now, start)
            else:
                j = self._job(db, p, args["job"])
                if j["rev"] != args["revision"]:
                    raise Fault("stale")
                result = self._decision(db, p, j, operation, now, start)
            db.execute("INSERT INTO requests VALUES(?,?,?,?)", (p["id"],args["key"],payload,json.dumps(result)))
            return result

    def tick(self, token):
        return self.call(token, "tick", {})

    @staticmethod
    def _job(db, p, jid):
        j = db.execute("SELECT * FROM jobs WHERE id=? AND tenant=? AND service=? AND owner=?", (jid,*scope(p))).fetchone()
        if j is None:
            raise Fault("missing")
        return j

    @staticmethod
    def _service(db, p):
        return db.execute("SELECT * FROM services WHERE tenant=? AND service=? AND owner=?", scope(p)).fetchone()

    @staticmethod
    def _event(db, p, j, state, op, reason, now, start):
        rev = j["rev"] + 1
        db.execute("UPDATE jobs SET state=?,rev=? WHERE id=?", (state,rev,j["id"]))
        db.execute("INSERT INTO events(job,actor,role,operation,state,before_rev,after_rev,reason,timestamp,elapsed_ms) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?)", (j["id"],p["actor"],p["role"],op,state,j["rev"],rev,reason,
                                                   now,round(1000*(time.perf_counter()-start),3)))
        return {"job":j["id"],"revision":rev,"state":state}

    def _decision(self, db, p, j, op, now, start):
        if op == "cancel" and j["state"] in ACTIVE:
            state = "cancelled"
        elif op == "approve" and j["state"] == "held":
            if now >= j["deadline"]:
                raise Fault("deadline")
            db.execute("UPDATE jobs SET approver=? WHERE id=?", (p["id"],j["id"]))
            state = "approved"
        elif op == "rollback" and j["state"] == "applied":
            self._change(db, p, j["prior"], j["applied_version"])
            state = "rolled_back"
        else:
            raise Fault("wrong_state")
        return self._event(db, p, j, state, op, "human_decision", now, start)

    @staticmethod
    def _change(db, p, queue, version):
        changed = db.execute("UPDATE services SET queue=?,version=version+1 WHERE tenant=? AND service=? AND owner=? AND version=?",
                             (queue,*scope(p),version)).rowcount
        if not changed:
            raise Fault("service_conflict")

    def _tick(self, db, p, now, start):
        j = db.execute("SELECT * FROM jobs WHERE tenant=? AND service=? AND owner=? AND ((state IN ('queued','approved') AND due<=?) "
                       "OR (state IN ('queued','held','approved') AND deadline<=?)) ORDER BY due,created,rowid LIMIT 1",
                       (*scope(p),now,now)).fetchone()
        if j is None:
            return None
        state, reason = "escalated", "deadline"
        if now < j["deadline"]:
            if not self.principal(db, j["requester"], now) or (
                j["approver"] and not self.principal(db, j["approver"], now)
            ):
                reason = "authority_expired"
            elif j["state"] == "queued":
                state, reason = self._prepare(db, p, j, now)
            elif self._service(db, p)["version"] != j["base"]:
                reason = "service_conflict"
            else:
                self._change(db, p, j["queue"], j["base"])
                db.execute("UPDATE jobs SET applied_version=? WHERE id=?", (j["base"]+1,j["id"]))
                state, reason = "applied", "local_service_commit"
        return self._event(db, p, j, state, "tick", reason, now, start)

    def _prepare(self, db, p, j, now):
        try:
            match = self.retrieve(j["category"])
        except TimeoutError:
            attempt = j["attempts"]+1
            db.execute("UPDATE jobs SET attempts=?,due=? WHERE id=?", (attempt,now+2**attempt,j["id"]))
            return ("escalated","retry_limit") if attempt >= 3 else ("queued","retry_scheduled")
        if match is None:
            return "escalated", "no_unique_policy"
        citation, queue = match
        svc = self._service(db, p)
        db.execute("UPDATE jobs SET citation=?,queue=?,base=?,prior=? WHERE id=?",
                   (citation,queue,svc["version"],svc["queue"],j["id"]))
        return "held", "awaiting_human"


class JsonAdapter:
    def __init__(self, app, token):
        self.app = app
        self.token = token

    def invoke(self, name, args):
        return self.app.call(self.token, name, args)


def adk_tools(app, token):
    from google.adk.tools import FunctionTool

    def propose(category: str, key: str) -> dict:
        """Queue a synthetic policy lookup. Supply routine, urgent or manual and a stable retry key."""
        return app.call(token, "propose", {"category":category, "key":key})

    def inspect(job: str) -> dict:
        """Read the current scoped proposal and its audit timeline."""
        return app.call(token, "inspect", {"job":job})

    return {fn.__name__: FunctionTool(func=fn) for fn in (propose, inspect)}

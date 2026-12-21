CREATE TABLE IF NOT EXISTS principals(
 id TEXT PRIMARY KEY, actor TEXT NOT NULL, tenant TEXT NOT NULL, service TEXT NOT NULL,
 owner TEXT NOT NULL, role TEXT NOT NULL, expires INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS services(
 tenant TEXT, service TEXT, owner TEXT, queue TEXT NOT NULL DEFAULT 'default',
 version INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(tenant,service,owner)
);
CREATE TABLE IF NOT EXISTS jobs(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, service TEXT NOT NULL, owner TEXT NOT NULL,
 requester TEXT NOT NULL REFERENCES principals(id), approver TEXT REFERENCES principals(id),
 category TEXT NOT NULL, state TEXT NOT NULL, rev INTEGER NOT NULL, created INTEGER NOT NULL,
 deadline INTEGER NOT NULL, due INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 citation TEXT, queue TEXT, base INTEGER, prior TEXT, applied_version INTEGER
);
CREATE INDEX IF NOT EXISTS schedule ON jobs(tenant,service,owner,state,due);
CREATE INDEX IF NOT EXISTS quota ON jobs(tenant,service,owner,created);
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(id), actor TEXT NOT NULL,
 role TEXT NOT NULL, operation TEXT NOT NULL, state TEXT NOT NULL, before_rev INTEGER NOT NULL,
 after_rev INTEGER NOT NULL, reason TEXT NOT NULL, timestamp INTEGER NOT NULL, elapsed_ms REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS timeline ON events(job,seq);
CREATE TABLE IF NOT EXISTS requests(
 principal TEXT, key TEXT, payload TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(principal,key)
);

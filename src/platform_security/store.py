import hashlib
import json
import re
from datetime import datetime
from uuid import UUID, uuid4

from psycopg.rows import dict_row

from .migrations import MIGRATIONS

# At most 40 events per batch; the app's 8 KiB body limit applies on its own (about 26 events with 128-character
# keys and 64-character labels, 40 with the 32-character keys apikit sends).
MAX_AUDIT_BATCH=40

class Conflict(Exception):pass
class InvalidInput(ValueError):
    """Client-supplied data failed domain validation (HTTP 422). Any other ValueError is a bug."""

def identifier(value):
    if not isinstance(value,str) or not re.fullmatch(r'[a-z][a-z0-9_.-]{0,63}',value):raise InvalidInput('Invalid identifier')
    return value

def reference(provider,value):
    patterns={'env':r'[A-Z][A-Z0-9_]{0,127}','vault':r'[a-z][a-z0-9_/-]{0,199}','aws':r'[a-z][a-z0-9_/-]{0,199}'}
    if provider not in patterns or not isinstance(value,str) or not re.fullmatch(patterns[provider],value) or '..' in value:raise InvalidInput('Invalid reference')
    return value

class EnvironmentResolver:
    """Explicit application-only mapping. Never exposed by an HTTP route."""
    def __init__(self,allowed):self._allowed=dict(allowed)
    def resolve(self,name):
        reference('env',name)
        return self._allowed[name]

class SecurityStore:
    def __init__(self,database):self.db=database
    def put_reference(self,workspace,name,provider,ref,purpose,rotated_at):
        identifier(name);reference(provider,ref)
        if not isinstance(purpose,str) or not re.fullmatch(r'[A-Za-z0-9 .,()_-]{1,160}',purpose):raise InvalidInput('Invalid purpose')
        if rotated_at is not None and (not isinstance(rotated_at,datetime) or rotated_at.tzinfo is None):raise InvalidInput('Invalid rotation')
        with self.db.transaction(workspace) as conn, conn.cursor(row_factory=dict_row) as c:
            return c.execute('INSERT INTO secret_references VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(workspace_id,name) DO UPDATE SET provider=EXCLUDED.provider,reference=EXCLUDED.reference,purpose=EXCLUDED.purpose,rotated_at=EXCLUDED.rotated_at RETURNING name,provider,reference,purpose,rotated_at',(workspace,name,provider,ref,purpose,rotated_at)).fetchone()
    def list_references(self,workspace,limit=100,after=''):
        if not 1<=limit<=100:raise InvalidInput('Invalid limit')
        with self.db.transaction(workspace) as conn, conn.cursor(row_factory=dict_row) as c:
            return c.execute('SELECT name,provider,reference,purpose,rotated_at FROM secret_references WHERE name>%s ORDER BY name LIMIT %s',(after,limit)).fetchall()
    def append(self,workspace,actor,key,action,target):
        identifier(action);identifier(target)
        # The actor comes from the verified token, so a non-UUID is a server bug, not client input.
        if not isinstance(actor,UUID):raise TypeError('Invalid actor')
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',key):raise InvalidInput('Invalid event')
        fingerprint=hashlib.sha256(json.dumps([str(actor),action,target],separators=(',',':')).encode()).hexdigest()
        with self.db.transaction(workspace) as conn, conn.cursor(row_factory=dict_row) as c:
            c.execute('INSERT INTO security_audit(workspace_id,id,actor,event_key,fingerprint,action,target) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(workspace_id,event_key) DO NOTHING',(workspace,uuid4(),actor,key,fingerprint,action,target))
            row=c.execute('SELECT id,actor,action,target,created_at,fingerprint FROM security_audit WHERE event_key=%s',(key,)).fetchone()
            if row.pop('fingerprint')!=fingerprint:raise Conflict()
            return row
    def append_batch(self,workspace,actor,events):
        """Append 1..MAX_AUDIT_BATCH events in one transaction with the same idempotency rule as append().

        Each event is judged on its own: created, duplicate (same key, same content), conflict (same key, other
        content; the first stays) or rejected (invalid). One bad event never refuses the batch, so a producer's
        forwarder can always move on. Workspace and actor still come from the verified token only. Rows are
        written in key order, so two overlapping batches take their locks in the same order and cannot deadlock;
        results keep the request order.
        """
        if not isinstance(actor,UUID):raise TypeError('Invalid actor')
        if not isinstance(events,list) or not 1<=len(events)<=MAX_AUDIT_BATCH:raise InvalidInput('Invalid batch')
        results={}
        valid=[]
        for index,event in enumerate(events):
            try:
                if not isinstance(event,dict) or set(event)!={'idempotency_key','action','target'}:raise InvalidInput('Invalid event')
                key,action,target=event['idempotency_key'],identifier(event['action']),identifier(event['target'])
                if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',key):raise InvalidInput('Invalid event')
                valid.append((key,index,action,target))
            except InvalidInput:
                results[index]={'index':index,'status':'rejected'}
        with self.db.transaction(workspace) as conn, conn.cursor(row_factory=dict_row) as c:
            for key,index,action,target in sorted(valid):
                fingerprint=hashlib.sha256(json.dumps([str(actor),action,target],separators=(',',':')).encode()).hexdigest()
                inserted=c.execute('INSERT INTO security_audit(workspace_id,id,actor,event_key,fingerprint,action,target) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(workspace_id,event_key) DO NOTHING RETURNING id',(workspace,uuid4(),actor,key,fingerprint,action,target)).fetchone()
                if inserted is not None:
                    results[index]={'index':index,'status':'created'};continue
                row=c.execute('SELECT fingerprint FROM security_audit WHERE event_key=%s',(key,)).fetchone()
                results[index]={'index':index,'status':'duplicate' if row and row['fingerprint']==fingerprint else 'conflict'}
        ordered=[results[i] for i in range(len(events))]
        counts={k:sum(r['status']==k for r in ordered) for k in ('created','duplicate','conflict','rejected')}
        return {'counts':counts,'results':ordered}
    def list_audit(self,workspace,limit=100,after=None):
        if not 1<=limit<=100:raise InvalidInput('Invalid limit')
        with self.db.transaction(workspace) as conn, conn.cursor(row_factory=dict_row) as c:
            return c.execute('SELECT id,actor,action,target,created_at FROM security_audit WHERE (%s::uuid IS NULL OR id>%s::uuid) ORDER BY id LIMIT %s',(after,after,limit)).fetchall()
    def ready(self):
        with self.db.transaction(UUID(int=0)) as c:
            # Check every operation individually: a comma privilege list means ANY.
            required_permissions=c.execute("""SELECT has_schema_privilege(current_user,'public','USAGE')
                AND has_table_privilege(current_user,'public.platform_schema_migrations','SELECT')
                AND has_table_privilege(current_user,'public.secret_references','SELECT')
                AND has_table_privilege(current_user,'public.secret_references','INSERT')
                AND has_table_privilege(current_user,'public.secret_references','UPDATE')
                AND has_table_privilege(current_user,'public.security_audit','SELECT')
                AND has_table_privilege(current_user,'public.security_audit','INSERT')""").fetchone()[0]
            if not required_permissions:return False
            history=c.execute('SELECT version,checksum FROM platform_schema_migrations WHERE namespace=%s ORDER BY version',('security',)).fetchall()
            if history!=[(m.version,m.checksum) for m in MIGRATIONS]:return False
            c.execute('SELECT name,provider,reference,purpose,rotated_at FROM secret_references LIMIT 0')
            c.execute('SELECT id,actor,event_key,action,target FROM security_audit LIMIT 0')
            rows=c.execute("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid IN(to_regclass('secret_references'),to_regclass('security_audit'))").fetchall()
            immutable=c.execute("SELECT 1 FROM pg_trigger WHERE tgrelid=to_regclass('security_audit') AND tgname='immutable_audit' AND tgenabled='O'").fetchone()
            permissions=c.execute("SELECT has_table_privilege(current_user,'security_audit','UPDATE') OR has_table_privilege(current_user,'security_audit','DELETE') OR has_table_privilege(current_user,'security_audit','TRUNCATE')").fetchone()
            return len(rows)==2 and all(x[0] for x in rows) and bool(immutable) and not permissions[0]

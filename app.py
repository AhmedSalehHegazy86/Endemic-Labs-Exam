import os, io, re, json, sqlite3, hashlib, secrets, random, time, html, urllib.request, base64
import calendar
from datetime import datetime, timedelta, date, time as datetime_time
from zoneinfo import ZoneInfo
from contextlib import contextmanager
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
import qrcode


# --- Supabase/PostgreSQL compatibility layer (migration build) ----------------
# Configure SUPABASE_DB_URL as a Streamlit secret or environment variable.
# SQLite file import/export and local backup snapshots remain SQLite-only.
import os as _os
import re as _re

def _supabase_db_url():
    try:
        return st.secrets.get("SUPABASE_DB_URL", "") or _os.environ.get("SUPABASE_DB_URL", "")
    except Exception:
        return _os.environ.get("SUPABASE_DB_URL", "")

def _is_supabase_backend():
    return bool(_supabase_db_url())

class _PGRow(dict):
    """Mapping row that also supports SQLite-style numeric indexing."""
    def __init__(self, keys, values):
        super().__init__(zip(keys, values))
        self._values = tuple(values)
    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)

class _PGCursor:
    def __init__(self, cursor, lastrowid=None, columns=None, synthetic_rows=None):
        self._cursor = cursor
        self.lastrowid = lastrowid
        self._columns = columns or []
        self._synthetic_rows = synthetic_rows
    def fetchone(self):
        if self._synthetic_rows is not None:
            return self._synthetic_rows.pop(0) if self._synthetic_rows else None
        row = self._cursor.fetchone()
        if row is None: return None
        desc = self._cursor.description or []
        return _PGRow([d.name if hasattr(d, "name") else d[0] for d in desc], row)
    def fetchall(self):
        if self._synthetic_rows is not None:
            rows, self._synthetic_rows = self._synthetic_rows, []
            return rows
        rows = self._cursor.fetchall()
        desc = self._cursor.description or []
        keys = [d.name if hasattr(d, "name") else d[0] for d in desc]
        return [_PGRow(keys, row) for row in rows]
    def __iter__(self):
        return iter(self.fetchall())
    @property
    def rowcount(self): return getattr(self._cursor, "rowcount", -1)

@st.cache_resource(show_spinner=False)
def _get_supabase_pool(url):
    """Reuse a bounded, thread-safe PostgreSQL connection pool across Streamlit reruns.

    Keep direct-Postgres connections conservative. Supabase pooler URLs can safely
    use a somewhat larger client-side pool, subject to the project's server limits.
    DB_POOL_MAX_SIZE can override the default; values are deliberately bounded.
    """
    from psycopg.rows import tuple_row
    from psycopg_pool import ConnectionPool

    host_match = _re.search(r"@([^:/?]+)", str(url))
    host = host_match.group(1).lower() if host_match else ""
    is_pooler = "pooler.supabase.com" in host or "pooler" in host
    default_max = 12 if is_pooler else 8
    try:
        configured_max = int(_os.environ.get("DB_POOL_MAX_SIZE", default_max))
    except (TypeError, ValueError):
        configured_max = default_max
    # Avoid accidental connection storms or exceeding the direct connection budget.
    max_size = max(4, min(configured_max, 16 if is_pooler else 8))
    min_size = 2 if is_pooler else 1

    pool = ConnectionPool(
        conninfo=url,
        min_size=min_size,
        max_size=max_size,
        timeout=10,
        kwargs={"autocommit": False, "row_factory": tuple_row},
        open=False,
    )
    pool.open(wait=True, timeout=10)
    print(f"[PERF][DB_POOL_CONFIG] mode={'pooler' if is_pooler else 'direct'} max_size={max_size}")
    return pool


class _PGConnection:
    # Keep schema metadata per connection instance. A class-level cache could
    # hide columns added during a live deployment for the lifetime of the worker.
    def __init__(self, url):
        self._id_column_cache = {}
        self._table_info_cache = {}
        self._pool = None
        self._pool_cm = None
        try:
            import psycopg
            from psycopg.rows import tuple_row
            from psycopg_pool import ConnectionPool
            self._pool = _get_supabase_pool(url)
            _pool_wait_started = time.perf_counter()
            self._pool_cm = self._pool.connection(timeout=10)
            self._conn = self._pool_cm.__enter__()
            _pool_wait_elapsed = time.perf_counter() - _pool_wait_started
            if _pool_wait_elapsed >= 0.25:
                print(f"[PERF][DB_POOL_WAIT] {_pool_wait_elapsed:.2f}s waiting for a PostgreSQL connection")
            self._driver = "psycopg"
        except ImportError:
            try:
                import psycopg2
                self._conn = psycopg2.connect(url)
                self._driver = "psycopg2"
            except ImportError as exc:
                raise RuntimeError("أضف psycopg[binary]>=3 و psycopg-pool>=3 إلى requirements.txt لتشغيل Supabase.") from exc
        self._last_changes = 0
        self._has_writes = False
        self._written_tables = set()
    def execute(self, sql, params=()):
        raw = str(sql).strip()
        upper = raw.upper()
        # Track table-level writes. This is used only to invalidate short-lived read caches
        # after a successful commit; it never changes or skips the database operation.
        _write_match = None
        for _write_pattern in (
            r"^INSERT(?:\s+OR\s+\w+)?\s+INTO\s+([a-zA-Z_][\w]*)",
            r"^UPDATE\s+([a-zA-Z_][\w]*)",
            r"^DELETE\s+FROM\s+([a-zA-Z_][\w]*)",
            r"^(?:CREATE|ALTER|DROP)\s+(?:TABLE|INDEX|TRIGGER)\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?([a-zA-Z_][\w]*)",
            r"^TRUNCATE(?:\s+TABLE)?\s+([a-zA-Z_][\w]*)",
        ):
            _write_match = _re.match(_write_pattern, raw, _re.I)
            if _write_match:
                self._has_writes = True
                self._written_tables.add(_write_match.group(1).strip('"').lower())
                break
        if not _write_match and _re.match(r"^(?:INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|TRUNCATE|WITH)\b", raw, _re.I):
            # Unknown/CTE mutation shape: clear report caches conservatively after commit.
            if _re.match(r"^(?:INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|TRUNCATE)\b", raw, _re.I):
                self._has_writes = True
                self._written_tables.add("*")
        cur = self._conn.cursor()
        _query_started = time.perf_counter()
        # PRAGMA is SQLite-specific. If a SQLite-backed adapter is ever added, apply
        # foreign_keys there; this app's current _PGConnection is PostgreSQL-only, where
        # referential integrity is enforced by actual FOREIGN KEY constraints (including
        # ON DELETE CASCADE), not by a runtime PRAGMA. Never pretend a PostgreSQL PRAGMA
        # enabled constraints.
        if upper.startswith("PRAGMA FOREIGN_KEYS"):
            if getattr(self, "_driver", "") == "sqlite":
                cur.execute("PRAGMA foreign_keys=ON")
                return _PGCursor(cur)
            return _PGCursor(cur, synthetic_rows=[])
        if upper.startswith("PRAGMA JOURNAL_MODE"):
            return _PGCursor(cur, synthetic_rows=[])
        if upper.startswith("PRAGMA FOREIGN_KEY_CHECK"):
            return _PGCursor(cur, synthetic_rows=[])
        if re.match(r"^SELECT\s+CHANGES\(\)\s*$", raw, _re.I):
            return _PGCursor(cur, synthetic_rows=[_PGRow(["changes()"], (self._last_changes,))])
        # Metadata compatibility for the app's SQLite schema introspection.
        m = _re.match(r"PRAGMA\s+table_info\(([\w\"]+)\)", raw, _re.I)
        if m:
            table = m.group(1).strip('"').lower()
            keys = ["cid","name","type","notnull","dflt_value","pk"]
            cached_rows = self._table_info_cache.get(table)
            if cached_rows is None:
                cur.execute("""SELECT ordinal_position-1 AS cid, column_name AS name,
                                      data_type AS type, CASE WHEN is_nullable='NO' THEN 1 ELSE 0 END AS notnull,
                                      column_default AS dflt_value,
                                      CASE WHEN is_identity='YES' THEN 1 ELSE 0 END AS pk
                               FROM information_schema.columns
                               WHERE table_schema='public' AND table_name=%s
                               ORDER BY ordinal_position""", (table,))
                cached_rows = tuple(tuple(row) for row in cur.fetchall())
                self._table_info_cache[table] = cached_rows
            return _PGCursor(cur, synthetic_rows=[_PGRow(keys, row) for row in cached_rows])
        # SQLite table existence query compatibility.
        if "SQLITE_MASTER" in upper:
            table = None
            mt = _re.search(r"name\s*=\s*['\"]([^'\"]+)['\"]", raw, _re.I)
            if mt: table = mt.group(1)
            if table:
                cur.execute("SELECT table_name AS name FROM information_schema.tables WHERE table_schema='public' AND table_name=%s", (table,))
                rows = cur.fetchall()
                return _PGCursor(cur, synthetic_rows=[_PGRow(["name"], r) for r in rows])
            cur.execute("SELECT table_name AS name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'")
            rows = cur.fetchall()
            return _PGCursor(cur, synthetic_rows=[_PGRow(["name"], r) for r in rows])
        # sqlite_sequence maintenance: PostgreSQL identity sequences are not rows in a table.
        if "SQLITE_SEQUENCE" in upper:
            return _PGCursor(cur, synthetic_rows=[])
        # SQLite INSERT OR IGNORE -> PostgreSQL ON CONFLICT DO NOTHING.
        sql = _re.sub(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", raw, flags=_re.I)
        if sql != raw and not _re.search(r"\bON\s+CONFLICT\b", sql, _re.I):
            sql += " ON CONFLICT DO NOTHING"
        # PostgreSQL uses %s placeholders. Convert common SQLite-only syntax first.
        sql = sql.replace("?", "%s")
        # SQLite tolerates single-quoted column aliases; PostgreSQL treats them as
        # string literals and raises SyntaxError. Convert only AS "alias" forms
        # to quoted identifiers, preserving embedded doubled apostrophes.
        sql = _re.sub(
            r"\bAS\s+'((?:[^']|'')+)'",
            lambda m: 'AS "' + m.group(1).replace("''", "'") + '"',
            sql,
            flags=_re.I,
        )
        # SQLite's case-insensitive ordering collation has no portable PostgreSQL equivalent.
        sql = _re.sub(r"\s+COLLATE\s+NOCASE\b", "", sql, flags=_re.I)
        # SQLite date()/julianday() expressions used for expiry and report filters.
        sql = _re.sub(r"julianday\(([^()]*)\)", r"CAST(NULLIF(TRIM((\1)::text), '') AS TIMESTAMP)", sql, flags=_re.I)
        sql = _re.sub(r"\bdate\(([^()]*)\)", r"CAST(NULLIF(TRIM((\1)::text), '') AS DATE)", sql, flags=_re.I)
        # SQLite accepts MIN/MAX as scalar functions with multiple arguments;
        # PostgreSQL uses LEAST/GREATEST for the equivalent row-wise operation.
        sql = _re.sub(r"\bMIN\(([^(),]+),\s*([^()]+)\)", r"LEAST(\1, \2)", sql, flags=_re.I)
        sql = _re.sub(r"\bMAX\(([^(),]+),\s*([^()]+)\)", r"GREATEST(\1, \2)", sql, flags=_re.I)
        # Return generated id only for tables that actually have an id column.
        # Check metadata first; never roll back a user's transaction to probe SQL.
        lastrowid = None
        insert_match = _re.match(r"INSERT\s+INTO\s+([a-zA-Z_][\w]*)", sql, _re.I)
        if insert_match and not _re.search(r"\bRETURNING\b", sql, _re.I):
            table_name = insert_match.group(1).strip('"').lower()
            has_id = self._id_column_cache.get(table_name)
            if has_id is None:
                meta = self._conn.cursor()
                try:
                    meta.execute(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_schema='public' AND table_name=%s AND column_name='id' LIMIT 1",
                        (table_name,),
                    )
                    has_id = meta.fetchone() is not None
                    self._id_column_cache[table_name] = has_id
                finally:
                    meta.close()
            if has_id:
                cur.execute(sql + " RETURNING id", tuple(params or ()))
                row = cur.fetchone()
                if row:
                    lastrowid = row[0]
                self._last_changes = max(0, getattr(cur, "rowcount", 0) or 0)
                _query_elapsed = time.perf_counter() - _query_started
                if _query_elapsed >= 0.25:
                    _sql_preview = re.sub(r"\s+", " ", sql).strip()[:220]
                    print(f"[PERF][DB_QUERY] {_query_elapsed:.2f}s | {_sql_preview}")
                return _PGCursor(cur, lastrowid=lastrowid)
        cur.execute(sql, tuple(params or ()))
        _query_elapsed = time.perf_counter() - _query_started
        if _query_elapsed >= 0.25:
            # Keep SQL logging compact and never log parameter values (which may contain personal data).
            _sql_preview = re.sub(r"\s+", " ", sql).strip()[:220]
            print(f"[PERF][DB_QUERY] {_query_elapsed:.2f}s | {_sql_preview}")
        self._last_changes = max(0, getattr(cur, "rowcount", 0) or 0)
        return _PGCursor(cur, lastrowid=lastrowid)
    def executescript(self, script):
        # init_db uses a static DDL script; run statements in the current transaction.
        for statement in str(script).split(";"):
            statement = statement.strip()
            if not statement or not any(
                line.strip() and not line.lstrip().startswith("--")
                for line in statement.splitlines()
            ):
                continue
            statement = _re.sub(
                r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
                "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
                statement, flags=_re.I,
            )
            statement = _re.sub(r"\bAUTOINCREMENT\b", "", statement, flags=_re.I)
            self.execute(statement)
        return self
    def commit(self):
        _commit_started = time.perf_counter()
        self._conn.commit()
        _commit_elapsed = time.perf_counter() - _commit_started
        if _commit_elapsed >= 0.25:
            print(f"[PERF][DB_COMMIT] {_commit_elapsed:.2f}s")
        if self._has_writes:
            # A cache is invalidated only after PostgreSQL confirms the transaction commit.
            try:
                _invalidate_after_database_write(self._written_tables)
            except Exception as _cache_error:
                print(f"[PERF][CACHE_INVALIDATION_WARNING] {type(_cache_error).__name__}")
            self._has_writes = False
            self._written_tables.clear()
    def rollback(self): self._conn.rollback()
    def close(self):
        # Return the lease to the pool instead of forcing a new TCP/TLS connection.
        if self._pool_cm is not None:
            cm, self._pool_cm = self._pool_cm, None
            self._conn = None
            cm.__exit__(None, None, None)
        elif self._conn is not None:
            self._conn.close()
            self._conn = None




def _read_sql_query(sql, connection, params=None):
    """Run a SELECT through the app's SQLite/PostgreSQL adapter and return a DataFrame."""
    cursor = connection.execute(sql, tuple(params or ()))
    rows = cursor.fetchall()

    # PostgreSQL adapter rows are dict-compatible; SQLite rows are tuple-like.
    if rows and isinstance(rows[0], dict):
        return pd.DataFrame([dict(row) for row in rows])

    description = getattr(cursor, "description", None)
    if description is None:
        raw_cursor = getattr(cursor, "_cursor", None)
        description = getattr(raw_cursor, "description", None)

    columns = [
        col.name if hasattr(col, "name") else col[0]
        for col in (description or [])
    ]
    return pd.DataFrame(rows, columns=columns or None)

def format_12h(iso_str):
    """Format an ISO date/time string in Arabic-friendly 12-hour notation."""
    if not iso_str or "T" not in str(iso_str):
        return iso_str
    try:
        dt = datetime.fromisoformat(str(iso_str))
        return dt.strftime("%Y-%m-%d %I:%M %p").replace("AM", "صباحاً").replace("PM", "مساءً")
    except (TypeError, ValueError):
        return iso_str


def date_parts_input(label, initial_date, key_prefix):
    """Date selector that supports years back to 1900 without calendar navigation limits."""
    today = now_cairo().date() if "now_cairo" in globals() else date.today()
    try:
        initial_date = date.fromisoformat(str(initial_date)) if not isinstance(initial_date, date) else initial_date
    except Exception:
        initial_date = today
    initial_date = min(initial_date, today)
    st.markdown(f"**{label}**")
    # Keep the three date selectors on one horizontal row, including narrow/mobile screens.
    row_key = f"{key_prefix}_date_parts_row"
    st.markdown(
        f"""<style>
        /* Force the three date fields to share exactly the same row width. */
        .st-key-{row_key} {{
            width: 116% !important;
            max-width: none !important;
            margin-left: -10% !important;
            margin-right: -6% !important;
        }}
        .st-key-{row_key} [data-testid="stHorizontalBlock"] {{
            display: grid !important;
            grid-template-columns: repeat(3, minmax(0, 1fr)) !important;
            column-gap: 0.7rem !important;
            width: 100% !important;
            max-width: 100% !important;
            align-items: start !important;
            margin-left: auto !important;
            margin-right: auto !important;
        }}
        .st-key-{row_key} [data-testid="column"] {{
            display: block !important;
            box-sizing: border-box !important;
            width: 100% !important;
            min-width: 0 !important;
            max-width: 100% !important;
            flex: none !important;
        }}
        .st-key-{row_key} [data-testid="stSelectbox"],
        .st-key-{row_key} [data-testid="stSelectbox"] > div,
        .st-key-{row_key} [data-testid="stSelectbox"] [data-baseweb="select"],
        .st-key-{row_key} [data-testid="stSelectbox"] [role="combobox"] {{
            box-sizing: border-box !important;
            width: 100% !important;
            min-width: 0 !important;
            max-width: 100% !important;
            min-height: 3.15rem !important;
        }}
        .st-key-{row_key} [data-testid="stSelectbox"] label {{
            font-weight: 700 !important;
        }}
        </style>""",
        unsafe_allow_html=True,
    )
    years = list(range(1900, today.year + 1))
    with st.container(key=row_key):
        year_col, month_col, day_col = st.columns([1, 1, 1], gap="small")
        with year_col:
            year = st.selectbox("السنة", years, index=years.index(initial_date.year), key=f"{key_prefix}_year")
        with month_col:
            months = list(range(1, 13))
            month = st.selectbox("الشهر", months, index=initial_date.month - 1, format_func=lambda x: f"{x:02d}", key=f"{key_prefix}_month")
        max_day = calendar.monthrange(int(year), int(month))[1]
        # Keep one stable day key across reruns. A key containing year/month resets
        # the user's selection whenever either of those widgets changes.
        day_key = f"{key_prefix}_day"
        if day_key not in st.session_state:
            st.session_state[day_key] = min(int(initial_date.day), max_day)
        else:
            try:
                st.session_state[day_key] = max(1, min(int(st.session_state[day_key]), max_day))
            except (TypeError, ValueError, OverflowError):
                st.session_state[day_key] = min(int(initial_date.day), max_day)
        with day_col:
            day = st.selectbox(
                "اليوم", list(range(1, max_day + 1)),
                format_func=lambda x: f"{x:02d}", key=day_key
            )
    selected = date(int(year), int(month), int(day))
    if selected > today:
        st.warning("تاريخ استلام العمل لا يمكن أن يكون في المستقبل.")
        return today
    return selected



st.set_page_config(
    page_title="نظام تقييم واختبار العاملين بالأمراض المتوطنة 🪱🔬🐌💊 - System V1.0",
    layout="wide",
    initial_sidebar_state="collapsed",
)

BASE = os.path.dirname(os.path.abspath(__file__))
# Prefer the canonical database name. If the app was delivered alongside a numbered
# upload filename, use that existing database rather than silently creating an empty DB.
_CANONICAL_DB_PATH = os.path.join(BASE, "endemic_labs_exam_v1_0.db")
_NUMBERED_DB_FALLBACK = os.path.join(BASE, "endemic_labs_exam_v1_0 (10).db")
DB_PATH = (
    _CANONICAL_DB_PATH
    if os.path.isfile(_CANONICAL_DB_PATH)
    else _NUMBERED_DB_FALLBACK
    if os.path.isfile(_NUMBERED_DB_FALLBACK)
    else _CANONICAL_DB_PATH
)
BACKUP_DIR = os.path.join(BASE, "backups")
APP_VERSION = "1.2.2-supabase-streamlit-compat-training-details"  # UI compatibility and merged training details.

ROLES = {
    "admin": "مالك المنصة / مدير النظام",
    "exam_manager": "مسؤول الامتحانات",
    "viewer": "مراقب",
}

DIFF_AR = {"سهل": "سهل", "متوسط": "متوسط", "صعب": "صعب", "متنوع": "متنوع"}

STATUS_AR = {
    "pending": "في انتظار اعتماد الإدارة",
    "approved": "معتمد ومصرح بالدخول",
    "rejected": "مرفوض",
    "active": "اختبار جارٍ",
    "completed": "مكتمل"
}

os.makedirs(BACKUP_DIR, exist_ok=True)
os.makedirs(os.path.join(BASE, "assets"), exist_ok=True)

DEFAULT_LOGO = ""




CAIRO_TZ = ZoneInfo("Africa/Cairo")

# Keep a process-local Cairo time sample and advance it monotonically. Avoid external
# network calls in user interaction paths; exam timing must not depend on a third-party API.
_TIME_SYNC_CACHE = {"sampled_at": None, "sample_time": None}
_TIME_SYNC_TTL_SECONDS = 300

def get_online_network_time():
    monotonic_now = time.monotonic()
    sampled_at = _TIME_SYNC_CACHE["sampled_at"]
    sample_time = _TIME_SYNC_CACHE["sample_time"]
    if sampled_at is not None and sample_time is not None and monotonic_now - sampled_at < _TIME_SYNC_TTL_SECONDS:
        return sample_time + timedelta(seconds=monotonic_now - sampled_at)

    # Never block a user interaction waiting for a third-party time service.
    # Keep advancing the last good sample with monotonic time; if the process starts
    # without a sample, use the hosting server's local clock in Cairo timezone.
    if sampled_at is not None and sample_time is not None:
        return sample_time + timedelta(seconds=monotonic_now - sampled_at)
    local_time = datetime.now(CAIRO_TZ)
    _TIME_SYNC_CACHE["sampled_at"] = monotonic_now
    _TIME_SYNC_CACHE["sample_time"] = local_time
    return local_time

def now_cairo():
    return get_online_network_time()

def now():
    return now_cairo().isoformat(timespec="seconds")

def today_date():
    return now_cairo().date().isoformat()




st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;900&display=swap');
html, body, [class*="css"] {
    direction: rtl;
    text-align: right;
    font-family: 'Cairo', 'Noto Color Emoji', 'Apple Color Emoji', 'Segoe UI Emoji', 'Noto Emoji', 'Tahoma', sans-serif !important;
    font-weight: 700 !important;
    font-size: 16px;
    color-scheme: light !important;
    -webkit-user-select: none !important;
    -moz-user-select: none !important;
    -ms-user-select: none !important;
    user-select: none !important;
    -webkit-touch-callout: none !important;
}
/* خلفية سماوية صافية وسحب بيضاء ناعمة قريبة من التصميم المرجعي */
.stApp {
    position: relative !important; isolation: isolate !important; min-height: 100vh !important;
    background-color: #72c9f4 !important;
    background-image:
      radial-gradient(ellipse 22% 12% at 4% 9%, rgba(255,255,255,.98) 0%, rgba(255,255,255,.70) 35%, transparent 72%),
      radial-gradient(ellipse 28% 13% at 95% 15%, rgba(255,255,255,.95) 0%, rgba(255,255,255,.56) 38%, transparent 74%),
      radial-gradient(ellipse 30% 15% at 6% 50%, rgba(255,255,255,.78) 0%, rgba(255,255,255,.32) 38%, transparent 74%),
      radial-gradient(ellipse 26% 13% at 100% 68%, rgba(255,255,255,.84) 0%, rgba(255,255,255,.35) 40%, transparent 74%),
      radial-gradient(ellipse 35% 17% at 50% 100%, rgba(255,255,255,.78) 0%, rgba(255,255,255,.25) 45%, transparent 75%),
      linear-gradient(180deg, #48b5ef 0%, #8ed8fa 47%, #b7e9ff 100%) !important;
    background-attachment: fixed !important; background-size: cover !important;
}
.stApp::before {
    content: ""; position: fixed; inset: 0; z-index: -1; pointer-events: none;
    background:
      radial-gradient(ellipse 18% 5% at 0% 22%, rgba(255,255,255,.85) 0%, transparent 75%),
      radial-gradient(ellipse 24% 7% at 100% 37%, rgba(255,255,255,.7) 0%, transparent 75%),
      radial-gradient(ellipse 23% 7% at 0% 79%, rgba(255,255,255,.7) 0%, transparent 75%);
    filter: blur(12px); opacity: .9;
}
.stApp::after { content: none !important; }
@media (max-width: 768px) { .stApp { background-attachment: scroll !important; } }
.stApp, .stApp *, .stApp *::before, .stApp *::after {
    font-weight: 700 !important;
}
.stApp, .stApp p, .stApp label, .stApp [data-testid="stMarkdownContainer"] {
    font-size: 16px;
}
/* توحيد الخط العريض في جميع عناصر واجهة البرنامج مع الحفاظ على التصميم الأزرق */
.stApp,
.stApp p,
.stApp span,
.stApp label,
.stApp div,
.stApp li,
.stApp td,
.stApp th,
.stApp summary,
.stApp [data-testid="stMarkdownContainer"],
.stApp [data-testid="stWidgetLabel"],
.stApp [data-testid="stCaptionContainer"],
.stApp [data-testid="stAlert"],
.stApp input,
.stApp textarea,
.stApp select,
.stApp [role="combobox"],
.stApp button,
.stApp [data-baseweb="tag"],
.stApp [data-testid="stDataFrame"] {
    font-weight: 700 !important;
}
.stApp h1, .stApp h2, .stApp h3, .stApp h4, .stApp h5, .stApp h6,
.stApp strong, .stApp b,
.stApp .stButton > button,
.stApp [data-testid="stFormSubmitButton"] > button {
    font-weight: 800 !important;
}
.stApp h1 { font-size: 1.8rem !important; }
.stApp h2 { font-size: 1.55rem !important; }
.stApp h3 { font-size: 1.3rem !important; }
.stApp input, .stApp textarea, .stApp select, .stApp button {
    font-size: 15px !important;
}
.block-container {
    max-width: 1000px !important;
    margin: auto !important;
    padding-left: 2rem !important;
    padding-right: 2rem !important;
    padding-top: 1.6rem !important;
    padding-bottom: 7rem !important;
}
.card, .question, [data-testid="stForm"], [data-testid="stVerticalBlock"] > div {
    box-sizing: border-box !important;
}
.card, .question {
    background: #ffffff !important;
    color: #111827 !important;
    padding: 18px 24px;
    border-radius: 10px;
    margin-bottom: 18px;
    box-shadow: 0 1px 4px rgba(0,0,0,0.04);
    border-right: 6px solid #3d9eaf !important;
    width: 100% !important;
}
.metric {
    background: #ffffff !important;
    padding: 16px;
    border-radius: 10px;
    text-align: center;
    border-top: 4px solid #3d9eaf !important;
    box-shadow: 0 1px 4px rgba(0,0,0,0.04);
}
.metric .v {
    font-size: 24px;
    font-weight: 800;
    color: #347f91 !important;
}
.metric .l {
    color: #4b5563 !important;
    font-weight: 700;
    font-size: 13px;
}
[data-testid="stSidebar"], [data-testid="collapsedControl"] {
    display: none !important;
}
/* Keep the menu emoji and label together inside each navigation button. */
.stApp [data-testid="stButton"] > button {
    white-space: nowrap !important;
    overflow: hidden !important;
    text-overflow: ellipsis !important;
    display: flex !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 6px !important;
}
.stButton>button {
    background: linear-gradient(112deg, #087eae 0%, #079fd0 46%, #087fb2 100%) !important;
    color: #ffffff !important; border-radius: 22px !important;
    font-weight: 800 !important; min-height: 58px !important; padding: 10px 18px !important;
    border: 1.5px solid rgba(190,250,255,.98) !important; width: 100% !important;
    box-shadow: inset 0 2px 5px rgba(255,255,255,.62), inset 0 -5px 12px rgba(0,48,112,.22), 0 3px 8px rgba(0,96,150,.18) !important;
    transition: transform .18s ease, filter .18s ease;
}
.stButton>button:hover { filter: brightness(1.08) saturate(1.05); transform: translateY(-1px); color:#fff !important; }
.stButton>button:active { transform: translateY(1px); }

/* توحيد الأيقونات والتركيز مع لوحة الأزرق والنيلي */
    .stApp [data-testid="stMarkdownContainer"] svg,
    .stApp [data-testid="stWidgetLabel"] svg,
    .stApp [data-testid="stExpander"] svg,
    .stApp [data-testid="stSelectbox"] svg,
    .stApp [data-testid="stMultiSelect"] svg { color: #0a5b80 !important; fill: #0a5b80 !important; opacity: .82; }
    .stApp button:focus-visible, .stApp input:focus, .stApp textarea:focus, .stApp select:focus {
        outline: 2px solid #54b9bd !important;
        outline-offset: 2px !important;
        border-color: #54b9bd !important;
        box-shadow: 0 0 0 3px rgba(84,185,189,.24) !important;
    }
    /* تبويبات الأقسام الداخلية: ألوان مرحة وبطاقات ناعمة متناسقة مع أيقونات الترحيب */
    .stApp [data-testid="stTabs"] [role="tablist"] {
        gap: 8px !important;
        border-bottom: 2px solid #dbeafe !important;
        padding: 5px 3px 8px !important;
        flex-wrap: wrap !important;
    }
    .stApp [data-testid="stTabs"] button[role="tab"] {
        border: 1px solid #dbeafe !important;
        border-radius: 16px !important;
        padding: 9px 14px !important;
        margin: 0 !important;
        color: #164e63 !important;
        background: linear-gradient(145deg, #ffffff 0%, #f0f9ff 100%) !important;
        box-shadow: 0 3px 9px rgba(14,116,144,.10), inset 0 1px 0 rgba(255,255,255,.95) !important;
        transition: transform .16s ease, box-shadow .16s ease, background .16s ease !important;
    }
    .stApp [data-testid="stTabs"] button[role="tab"]:hover {
        transform: translateY(-1px) !important;
        background: linear-gradient(145deg, #ecfeff 0%, #dbeafe 100%) !important;
        box-shadow: 0 5px 12px rgba(14,116,144,.16) !important;
    }
    .stApp [data-testid="stTabs"] button[role="tab"][aria-selected="true"] {
        color: #ffffff !important;
        border-color: #67e8f9 !important;
        background: linear-gradient(125deg, #0891b2 0%, #2563eb 100%) !important;
        box-shadow: 0 5px 14px rgba(37,99,235,.23), inset 0 1px 0 rgba(255,255,255,.35) !important;
    }
    .stApp [data-testid="stTabs"] button[role="tab"] p {
        font-weight: 800 !important;
        line-height: 1.5 !important;
    }
    .stApp [data-testid="stTabs"] button[role="tab"] [data-testid="stIconMaterial"] {
        font-size: 1.25rem !important;
        vertical-align: middle !important;
        margin-inline-end: 5px !important;
        color: #0891b2 !important;
    }
    .stApp [data-testid="stTabs"] button[role="tab"][aria-selected="true"] [data-testid="stIconMaterial"] {
        color: #ffffff !important;
    }
    .stApp [data-testid="stTabs"] [data-baseweb="tab-highlight"] {
        background-color: #22d3ee !important;
        height: 3px !important;
        border-radius: 999px !important;
    }
    input, select, textarea {
    background-color: #ffffff !important;
    color: #111827 !important;
    border: 1px solid #cbd5e1 !important;
    border-radius: 6px !important;
}
.ownership-watermark {
    position: fixed;
    bottom: 0;
    right: 0;
    left: 0;
    background: linear-gradient(112deg, #087eae 0%, #079fd0 46%, #087fb2 100%);
    color: #ffffff;
    text-align: center;
    padding: 8px;
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 0.5px;
    z-index: 99999;
    box-shadow: 0 -2px 10px rgba(0,0,0,0.1);
    border: 1px solid #a9f4ff; border-top: 2px solid #bdfaff; border-radius: 16px 16px 0 0;
}
</style>
<script>
document.addEventListener("contextmenu", function(e) {
    e.preventDefault();
});
document.addEventListener("copy", function(e) {
    e.preventDefault();
    alert("⚠ عذراً، نسخ النصوص محظور حفاظاً على سرية الأسئلة والبيانات!");
});
document.addEventListener("keydown", function(e) {
    if (
        e.key === "PrintScreen" ||
        (e.ctrlKey && e.shiftKey && (e.key === "I" || e.key === "i" || e.key === "C" || e.key === "c" || e.key === "J" || e.key === "j")) ||
        (e.ctrlKey && (e.key === "u" || e.key === "U" || e.key === "s" || e.key === "S" || e.key === "p" || e.key === "P")) ||
        e.keyCode === 44
    ) {
        e.preventDefault();
        alert("⚠ تنبيه أمني: محاولة التقاط الشاشة أو نسخ محتوى النظام محظورة تماماً!");
        document.body.style.filter = "blur(15px)";
        setTimeout(function() {
            document.body.style.filter = "none";
        }, 3000);
        return false;
    }
});
function concealSensitiveView() {
    if (document.body) document.body.style.filter = "blur(14px)";
}
function revealSensitiveView() {
    if (document.body) document.body.style.filter = "none";
}
window.addEventListener("blur", concealSensitiveView);
window.addEventListener("focus", revealSensitiveView);
document.addEventListener("visibilitychange", function() {
    if (document.hidden) concealSensitiveView(); else revealSensitiveView();
});
window.addEventListener("pagehide", concealSensitiveView);
</script>
""", unsafe_allow_html=True)

st.markdown("""
<div class="ownership-watermark">
    جميع الحقوق محفوظة © 2026 | تصميم وتطوير: Dr/Ahmed.S.Hegazy
</div>
""", unsafe_allow_html=True)




def esc(x):
    return html.escape("" if x is None else str(x))


def split_image_question(raw_question):
    """Return (validated image data URI, question text), accepting legacy literal \n separators."""
    raw = str(raw_question or "")
    if not raw.startswith("IMAGE:"):
        return "", raw
    payload = raw[len("IMAGE:"):].strip()
    # Older records may contain the two characters \ and n instead of real newlines.
    match = re.search(r"\\r\\n\\r\\n|\\n\\n|\r?\n\r?\n", payload)
    if match:
        image_value = payload[:match.start()].strip()
        question_text = payload[match.end():].strip()
    else:
        # Defensive fallback for a legacy row where the separator was lost.
        image_value, question_text = payload, ""
    return _print_image_src(image_value), question_text


def workplace_last_level(value):
    """Return only the final named level from a stored administrative path."""
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    # Legacy trainee/workplace values may contain the full hierarchy path.
    parts = [part.strip() for part in re.split(r"\s*(?:→|➜|»|>|\||/|\\|؛|;|\n|\s+-\s+)\s*", text) if part.strip()]
    leaf = parts[-1] if parts else text
    leaf = re.sub(r"^(?:المديرية\s*/\s*الهيئة|المديرية|القسم بالمديرية|الإدارة|القسم بالإدارة|المنشأة|وحدة الأمراض المتوطنة\s*/\s*الجهة)\s*[:：-]\s*", "", leaf).strip()
    return leaf or text

def clean_question_text(q_text):
    if q_text is None:
        return ""
    cleaned = str(q_text).strip()
    patterns = [
        r"\(\s*نموذج\s*[^)]*\)",
        r"\[\s*نموذج\s*[^]]*\]",
        r"\(\s*النموذج\s*[^)]*\)",
        r"\[\s*النموذج\s*[^]]*\]",
        r"\(\s*مجموعة\s*[^)]*\)",
        r"\[\s*مجموعة\s*[^]]*\]",
        r"\(\s*سؤال\s*[^)]*\)",
        r"\[\s*سؤال\s*[^]]*\]",
        r"\(\s*رقم\s*\d+\s*[^)]*\)",
        r"\[\s*رقم\s*\d+\s*[^]]*\]",
        r"\(\s*رقم[^)]*\)",
    ]
    for pattern in patterns:
        cleaned = re.sub(pattern, "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^\s*(?:سؤال\s*(?:رقم|#)?\s*)?\d+\s*[\)\].:-]+\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\s+([،,:؛.)])", r"\1", cleaned)
    return cleaned.strip()

def normalize_text(x):
    x = "" if x is None else str(x)
    return re.sub(r"\s+", " ", x.strip()).lower()


def normalize_hierarchy_text(value):
    """Normalize Arabic spelling variants for exact hierarchy/profession comparisons.

    This is deliberately limited to matching keys; saved labels and database values
    remain unchanged. It does not use substring matching or remove meaningful words.
    """
    text = normalize_text(value)
    text = text.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ـ": ""}))
    return re.sub(r"\s+", " ", text).strip()

_DIGIT_TRANSLATION = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_EGYPT_PHONE_RE = re.compile(r"^01[0125]\d{8}$")
_VALID_NID_GOV_CODES = {"01", "02", "03", "04", "11", "12", "13", "14", "15", "16", "17", "18", "19", "21", "22", "23", "24", "25", "26", "27", "28", "29", "31", "32", "33", "34", "35", "88"}

def normalize_digits(value):
    """Translate Arabic/Persian digits to ASCII and keep digits only."""
    return re.sub(r"\D", "", str(value or "").translate(_DIGIT_TRANSLATION))

def normalize_national_id(value):
    return normalize_digits(value)

def normalize_egyptian_phone(value):
    """Canonicalize common Egyptian mobile formats to 01xxxxxxxxx."""
    raw = str(value or "").translate(_DIGIT_TRANSLATION).strip()
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("0020"):
        digits = digits[4:]
    elif digits.startswith("20") and len(digits) in (12, 13):
        digits = digits[2:]
    if len(digits) == 10 and digits.startswith("1"):
        digits = "0" + digits
    return digits

def is_valid_egyptian_mobile(value):
    return bool(_EGYPT_PHONE_RE.fullmatch(normalize_egyptian_phone(value)))

def is_valid_egyptian_national_id(value):
    nid = normalize_national_id(value)
    if len(nid) != 14 or nid[0] not in {"2", "3"}:
        return False
    try:
        century = 1900 if nid[0] == "2" else 2000
        year = century + int(nid[1:3])
        month = int(nid[3:5])
        day = int(nid[5:7])
        datetime(year, month, day)
    except (ValueError, OverflowError):
        return False
    return nid[7:9] in _VALID_NID_GOV_CODES and nid[9:].isdigit()

def trainee_matches_hierarchy(facility_value, hierarchy_row):
    """Match a trainee's stored full hierarchy path to a hierarchy row.

    Some hierarchy levels are stored as separate/shared rows (for example one
    row has the directorate section and another has the administration section).
    Therefore full-path matching must allow omitted levels in a row while still
    requiring every non-empty row component to match an exact path component in
    the correct order. This avoids false negatives without matching substrings.
    """
    value = str(facility_value or "").strip()
    h = dict(hierarchy_row)
    facility_name = str(h.get("facility_name") or "").strip()
    if facility_name and normalize_hierarchy_text(value) == normalize_hierarchy_text(facility_name):
        return True

    def parts(text):
        # Accept the common separators used by legacy and current hierarchy paths.
        # Each component is still matched exactly after Arabic spelling normalization.
        raw_parts = re.split(r"\s*(?:→|➜|»|>|\||/|\\|؛|;|\n|\s+-\s+)\s*", str(text or ""))
        return [normalize_hierarchy_text(x) for x in raw_parts if normalize_hierarchy_text(x)]

    value_parts = parts(value)
    if not value_parts:
        # Older records may contain a single facility label rather than a full path.
        return bool(facility_name and normalize_hierarchy_text(value) == normalize_hierarchy_text(facility_name))

    # Legacy trainee records are not consistent: some store only the facility name,
    # while others store a partial/full path. If the selected hierarchy row names a
    # facility, an exact path-component match is sufficient; do not require every
    # parent component to have been saved in the trainee record as well.
    if facility_name and normalize_hierarchy_text(facility_name) in value_parts:
        return True

    for keys in (
        ("authority", "directorate_section", "administration", "administration_section", "facility_name"),
        ("governorate", "authority", "directorate_section", "center", "administration", "administration_section", "facility_name"),
    ):
        expected = [normalize_hierarchy_text(h.get(k) or "") for k in keys if normalize_hierarchy_text(h.get(k) or "")]
        if not expected:
            continue
        # A full hierarchy path may contain additional levels absent from a
        # shared hierarchy row; match each row component in order.
        pos = 0
        matched = True
        for component in expected:
            try:
                pos = value_parts.index(component, pos) + 1
            except ValueError:
                matched = False
                break
        if matched:
            return True
    return False

def hierarchy_row_matches_scope(row, scope, allow_shared_section_rows=True):
    """Match a legacy hierarchy row using shared-section semantics consistently.

    A department is not duplicated for each directorate section, and a facility is
    not duplicated for each administration section. Thus blank section fields on a
    shared descendant are compatible with a selected section, while a row explicitly
    assigned to a different section is not.
    """
    try:
        data = dict(row)
    except Exception:
        data = row or {}
    scope = scope or {}
    if scope.get("_scope_denied") or any(str(v) == "__NO_ACCESS__" for v in scope.values()):
        return False
    if scope.get("scope_all") is True:
        return True
    mapping = (
        ("scope_governorate", "governorate"),
        ("scope_authority", "authority"),
        ("scope_center", "center"),
        ("scope_administration", "administration"),
        ("scope_facility", "facility_name"),
    )
    for scope_key, column in mapping:
        wanted = str(scope.get(scope_key) or "").strip()
        if wanted and normalize_hierarchy_text(data.get(column) or "") != normalize_hierarchy_text(wanted):
            return False
    for scope_key, column in (("scope_directorate_section", "directorate_section"), ("scope_administration_section", "administration_section")):
        wanted = str(scope.get(scope_key) or "").strip()
        actual = str(data.get(column) or "").strip()
        if wanted and normalize_hierarchy_text(actual) != normalize_hierarchy_text(wanted) and not (allow_shared_section_rows and not actual):
            return False
    return True


def hierarchy_filter_for_trainees(scope, trainee_alias="t"):
    """Filter trainees whose stored facility field is a full hierarchy path.

    Older records store a path ending at an administration section (not a facility
    name), while newer records may include a facility. Match each selected hierarchy
    label as a complete path component instead of requiring a facility_name join.
    This supports directorate sections, administrations, administration sections,
    and facilities without widening access to unrelated scopes.
    """
    keys = (
        ("scope_governorate", "المحافظة"),
        ("scope_authority", "المديرية / الجهة"),
        ("scope_directorate_section", "قسم المديرية"),
        ("scope_center", "المركز"),
        ("scope_administration", "الإدارة"),
        ("scope_administration_section", "قسم الإدارة"),
        ("scope_facility", "المنشأة"),
    )
    scope = scope or {}
    if scope.get("_scope_denied") or any(str(v) == "__NO_ACCESS__" for v in scope.values()):
        return "0=1", []
    if scope.get("scope_all") is True:
        return "1=1", []
    conditions, args = [], []
    # Add explicit path-component checks for every selected level. The surrounding
    # separators prevent partial-name matches (e.g. one facility name inside another).
    for key, _label in keys:
        value = str(scope.get(key) or "").strip()
        if not value:
            continue
        conditions.append(f"(' - ' || COALESCE({trainee_alias}.facility,'') || ' - ') LIKE ?")
        args.append("% - " + value + " - %")
    if not conditions:
        return "1=1", []
    return "(" + " AND ".join(conditions) + ")", args

def reindex_hierarchical_facilities():
    """Compact hierarchy IDs safely without losing row identity during the two-phase update.

    In SQLite, an INTEGER PRIMARY KEY is an alias for rowid. Updating id therefore
    changes rowid too; the second phase must target the temporary ID, not the old rowid.
    Hierarchy references elsewhere in this app are stored as names/paths, not this ID.
    """
    if _supabase_db_url():
        # PostgreSQL has no SQLite rowid; IDs must not be renumbered implicitly.
        return
    with db() as c:
        existing = {row["name"] for row in c.execute("PRAGMA table_info(hierarchical_facilities)").fetchall()}
        migrations = {
            "governorate": "TEXT NOT NULL DEFAULT ''", "authority": "TEXT NOT NULL DEFAULT ''",
            "center": "TEXT NOT NULL DEFAULT ''", "administration": "TEXT NOT NULL DEFAULT ''",
            "facility_name": "TEXT NOT NULL DEFAULT ''", "created_at": "TEXT NOT NULL DEFAULT ''",
            "hidden": "INTEGER NOT NULL DEFAULT 0",
            "directorate_section": "TEXT NOT NULL DEFAULT ''",
            "administration_section": "TEXT NOT NULL DEFAULT ''",
        }
        for column, definition in migrations.items():
            if column not in existing:
                c.execute(f"ALTER TABLE hierarchical_facilities ADD COLUMN {column} {definition}")
        existing = {row["name"] for row in c.execute("PRAGMA table_info(hierarchical_facilities)").fetchall()}
        if "id" not in existing:
            c.execute("ALTER TABLE hierarchical_facilities ADD COLUMN id INTEGER")
            c.execute("UPDATE hierarchical_facilities SET id=rowid WHERE id IS NULL")
        rows = c.execute("SELECT id AS old_id, rowid AS old_rowid FROM hierarchical_facilities ORDER BY id, rowid").fetchall()
        if not rows:
            try:
                c.execute("DELETE FROM sqlite_sequence WHERE name='hierarchical_facilities'")
            except sqlite3.OperationalError:
                pass
            return
        current_ids = [int(r["old_id"]) for r in rows if r["old_id"] is not None]
        temp_base = max([0] + [abs(v) for v in current_ids]) + len(rows) + 10000

        temporary_ids = []
        for idx, row in enumerate(rows, start=1):
            old_id = row["old_id"]
            temp_id = temp_base + idx
            if old_id is None:
                c.execute("UPDATE hierarchical_facilities SET id=? WHERE rowid=?", (temp_id, row["old_rowid"]))
            else:
                c.execute("UPDATE hierarchical_facilities SET id=? WHERE id=?", (temp_id, old_id))
            temporary_ids.append(temp_id)
        for new_id, temp_id in enumerate(temporary_ids, start=1):
            c.execute("UPDATE hierarchical_facilities SET id=? WHERE id=?", (new_id, temp_id))
        try:
            cur = c.execute("UPDATE sqlite_sequence SET seq=? WHERE name='hierarchical_facilities'", (len(rows),))
            if cur.rowcount == 0:
                c.execute("INSERT INTO sqlite_sequence(name, seq) VALUES('hierarchical_facilities', ?)", (len(rows),))
        except sqlite3.OperationalError:
            pass

def reindex_trainees():
    if _supabase_db_url():
        st.warning("إعادة ترقيم السجلات غير مفعلة على Supabase حفاظًا على المعرّفات والروابط الحالية.")
        return
    with db() as c:
        c.execute("PRAGMA foreign_keys=OFF;")
        rows = c.execute("SELECT id, facility, name, phone, national_id, profession, work_start_date, status, assigned_template_id, created_at, approved_at, updated_at, hidden FROM trainees ORDER BY id ASC").fetchall()
        c.execute("DELETE FROM trainees")
        c.execute("DELETE FROM sqlite_sequence WHERE name='trainees'")
        id_mapping = {}
        for new_id, r in enumerate(rows, start=1):
            old_id = r["id"]
            c.execute("INSERT INTO trainees(id, facility, name, phone, national_id, profession, work_start_date, status, assigned_template_id, created_at, approved_at, updated_at, hidden) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (new_id, r["facility"], r["name"], r["phone"], r["national_id"] if r["national_id"] is not None else "", r["profession"] if r["profession"] is not None else "", r["work_start_date"] if r["work_start_date"] is not None else "", r["status"], r["assigned_template_id"], r["created_at"], r["approved_at"], r["updated_at"], r["hidden"] if r["hidden"] is not None else 0))
            id_mapping[old_id] = new_id
        for old_id, new_id in id_mapping.items():
            c.execute("UPDATE exam_sessions SET trainee_id=? WHERE trainee_id=?", (new_id, old_id))
        c.execute("PRAGMA foreign_keys=ON;")

def reindex_questions():
    if _supabase_db_url():
        st.warning("إعادة ترقيم السجلات غير مفعلة على Supabase حفاظًا على المعرّفات والروابط الحالية.")
        return
    with db() as c:
        c.execute("PRAGMA foreign_keys=OFF;")
        # Keep the administrative bank assignment during ID compaction.
        # Older databases may not yet have scope columns; treat those rows as global.
        qcols = {r[1] for r in c.execute("PRAGMA table_info(questions)").fetchall()}
        has_scope_type = "scope_type" in qcols
        has_scope_id = "scope_id" in qcols
        select_cols = "id, difficulty, category, question, options_json, answer, explanation, reference, active, fingerprint, created_at"
        if has_scope_type: select_cols += ", scope_type"
        if has_scope_id: select_cols += ", scope_id"
        rows = c.execute(f"SELECT {select_cols} FROM questions ORDER BY id ASC").fetchall()
        c.execute("DELETE FROM questions")
        c.execute("DELETE FROM sqlite_sequence WHERE name='questions'")
        q_mapping = {}
        for new_id, r in enumerate(rows, start=1):
            old_id = r["id"]
            if has_scope_type and has_scope_id:
                c.execute("INSERT INTO questions(id, difficulty, category, question, options_json, answer, explanation, reference, active, fingerprint, created_at, scope_type, scope_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (new_id, r["difficulty"], r["category"], r["question"], r["options_json"], r["answer"], r["explanation"], r["reference"], r["active"], r["fingerprint"], r["created_at"], r["scope_type"] or "global", r["scope_id"]))
            else:
                c.execute("INSERT INTO questions(id, difficulty, category, question, options_json, answer, explanation, reference, active, fingerprint, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (new_id, r["difficulty"], r["category"], r["question"], r["options_json"], r["answer"], r["explanation"], r["reference"], r["active"], r["fingerprint"], r["created_at"]))
            q_mapping[old_id] = new_id
        for old_id, new_id in q_mapping.items():
            c.execute("UPDATE exam_questions SET question_id=? WHERE question_id=?", (new_id, old_id))
        c.execute("PRAGMA foreign_keys=ON;")

def reindex_templates():
    if _supabase_db_url():
        st.warning("إعادة ترقيم السجلات غير مفعلة على Supabase حفاظًا على المعرّفات والروابط الحالية.")
        return
    """Compact exam-template IDs from 1 while preserving every dependent reference.

    References are moved to temporary negative IDs first. This avoids collisions
    when an old ID becomes another template's new ID (for example 2 -> 1 and 5 -> 2).
    """
    with db() as c:
        c.execute("PRAGMA foreign_keys=OFF")
        rows = c.execute("SELECT id, name, exam_type, num_questions, duration_minutes, pass_percent, categories_json, start_time, end_time, active, created_at, scope_governorate, scope_authority, scope_center, scope_administration, scope_facility, profession, scope_directorate_section, scope_administration_section, question_bank_type, question_bank_ids_json FROM exam_templates ORDER BY id ASC").fetchall()
        schedule_rows = [dict(r) for r in c.execute("SELECT * FROM exam_schedules ORDER BY id ASC").fetchall()] if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='exam_schedules'").fetchone() else []
        old_ids = [int(r['id']) for r in rows]
        t_mapping = {old_id: new_id for new_id, old_id in enumerate(old_ids, start=1)}


        for old_id in old_ids:
            temp_id = -old_id
            c.execute("UPDATE exam_sessions SET template_id=? WHERE template_id=?", (temp_id, old_id))
            c.execute("UPDATE trainees SET assigned_template_id=? WHERE assigned_template_id=?", (temp_id, old_id))
            try:
                c.execute("UPDATE action_plans SET template_id=? WHERE template_id=?", (temp_id, old_id))
            except sqlite3.OperationalError:
                pass

        c.execute("DELETE FROM exam_templates")
        c.execute("DELETE FROM sqlite_sequence WHERE name='exam_templates'")
        for new_id, r in enumerate(rows, start=1):
            c.execute("""INSERT INTO exam_templates(id, name, exam_type, num_questions, duration_minutes, pass_percent, categories_json, start_time, end_time, active, created_at, scope_governorate, scope_authority, scope_center, scope_administration, scope_facility, profession, scope_directorate_section, scope_administration_section, question_bank_type, question_bank_ids_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (new_id, r["name"], r["exam_type"], r["num_questions"], r["duration_minutes"], r["pass_percent"], r["categories_json"], r["start_time"], r["end_time"], r["active"], r["created_at"], r["scope_governorate"] or "", r["scope_authority"] or "", r["scope_center"] or "", r["scope_administration"] or "", r["scope_facility"] or "", r["profession"] or "", r["scope_directorate_section"] or "", r["scope_administration_section"] or "", r["question_bank_type"] or "", r["question_bank_ids_json"] or "[]"))

        for old_id, new_id in t_mapping.items():
            temp_id = -old_id
            c.execute("UPDATE exam_sessions SET template_id=? WHERE template_id=?", (new_id, temp_id))
            c.execute("UPDATE trainees SET assigned_template_id=? WHERE assigned_template_id=?", (new_id, temp_id))
            try:
                c.execute("UPDATE action_plans SET template_id=? WHERE template_id=?", (new_id, temp_id))
            except sqlite3.OperationalError:
                pass


        if schedule_rows:
            c.execute("DELETE FROM exam_schedules")
            for sched in schedule_rows:
                mapped_template_id = t_mapping.get(int(sched["template_id"]))
                if mapped_template_id:
                    cols = {r[1] for r in c.execute("PRAGMA table_info(exam_schedules)").fetchall()}
                    if "stage" in cols:
                        c.execute("""INSERT INTO exam_schedules(id,template_id,scope_governorate,scope_authority,scope_center,scope_administration,scope_facility,start_time,end_time,profession,stage,active,created_at,updated_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (sched["id"], mapped_template_id, sched["scope_governorate"], sched["scope_authority"], sched["scope_center"], sched["scope_administration"], sched["scope_facility"], sched["start_time"], sched["end_time"], sched["profession"], sched.get("stage", ""), sched["active"], sched["created_at"], sched["updated_at"]))
                    else:
                        c.execute("""INSERT INTO exam_schedules(id,template_id,scope_governorate,scope_authority,scope_center,scope_administration,scope_facility,start_time,end_time,profession,active,created_at,updated_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""", (sched["id"], mapped_template_id, sched["scope_governorate"], sched["scope_authority"], sched["scope_center"], sched["scope_administration"], sched["scope_facility"], sched["start_time"], sched["end_time"], sched["profession"], sched["active"], sched["created_at"], sched["updated_at"]))

        c.execute("UPDATE sqlite_sequence SET seq=? WHERE name='exam_templates'", (len(rows),))
        if rows and c.execute("SELECT changes()").fetchone()[0] == 0:
            c.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('exam_templates',?)", (len(rows),))
        c.execute("PRAGMA foreign_keys=ON")

def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 210000)
    return salt.hex() + "$" + digest.hex()

def verify_password(password, stored):
    """Verify current PBKDF2 hashes and safely support legacy plaintext records for migration."""
    if not isinstance(stored, str):
        return False
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        salt = bytes.fromhex(salt_hex)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 210000)
        return secrets.compare_digest(digest.hex(), digest_hex)
    except Exception:


        return secrets.compare_digest(str(password), stored)

def _invalidate_after_database_write(tables):
    """Invalidate only lookup caches affected by committed writes.

    Exam-answer/session writes are frequent under load; report query results are allowed
    to age out after 60 seconds instead of flushing every cached query for every answer.
    Structural/configuration edits still invalidate their corresponding shared caches.
    """
    tables = {str(t).lower() for t in (tables or ())}
    if not tables:
        return
    all_tables = "*" in tables

    def clear_cache(name):
        fn = globals().get(name)
        if fn is not None and hasattr(fn, "clear"):
            try:
                fn.clear()
            except Exception as exc:
                print(f"[PERF][CACHE_CLEAR_WARNING] {name}: {type(exc).__name__}")

    # Streamlit's cache_data is shared across user sessions in this process. For
    # structural/configuration changes, invalidate the shared cache globally so no
    # other examiner/admin continues to see stale templates, hierarchy, or print data.
    # Deliberately exclude exam_questions-only writes: each answer is saved there and a
    # global flush on every answer would severely hurt performance under concurrent exams.
    global_invalidation_tables = {
        "action_plans", "training_plan_minutes", "training_minutes",
        "facility_real_assessments", "functional_staff",
        "exam_templates", "questions", "hierarchical_facilities", "directorates",
        "departments", "facilities", "directorate_sections",
        "administration_sections", "department_directorate_sections",
        "facility_administration_sections", "administration_section_departments",
        "exam_schedules", "print_settings", "role_labels",
    }
    if all_tables or tables.intersection(global_invalidation_tables):
        try:
            st.cache_data.clear()
        except Exception as exc:
            print(f"[PERF][CACHE_CLEAR_WARNING] st.cache_data.clear: {type(exc).__name__}")

    # Clear expensive report data only for writes that materially alter its contents.
    # exam_sessions is intentionally omitted because saving each answer writes that table.
    report_tables = {
        "action_plans", "training_plan_minutes", "training_minutes",
        "facility_real_assessments", "functional_staff",
        "exam_templates", "questions", "exam_questions",
        "hierarchical_facilities", "directorates", "departments", "facilities",
        "directorate_sections", "administration_sections",
        "department_directorate_sections", "facility_administration_sections",
        "administration_section_departments",
    }
    if all_tables or tables.intersection(report_tables):
        clear_cache("_cached_select_dict_rows")

    # Question text/options may include large Base64 images; invalidate this cache
    # only on an actual question-bank change, never on trainee/session/answer writes.
    if all_tables or "questions" in tables:
        clear_cache("_cached_exam_question_payload")

    if all_tables or tables.intersection({"trainees", "facility_real_assessments"}):
        clear_cache("_cached_profession_choices")

    if all_tables or "role_labels" in tables:
        clear_cache("get_role_labels")

    hierarchy_tables = {
        "hierarchical_facilities", "directorates", "departments", "facilities",
        "directorate_sections", "administration_sections",
        "department_directorate_sections", "facility_administration_sections",
        "administration_section_departments",
    }
    if all_tables or tables.intersection(hierarchy_tables):
        clear_cache("_load_hierarchical_data_rows")
        invalidate = globals().get("invalidate_hierarchy_projection_cache")
        if invalidate is not None:
            invalidate()

    if all_tables or "print_settings" in tables:
        clear_cache("_get_print_settings_cached")
    if all_tables or "hierarchy_print_logos" in tables:
        clear_cache("_cached_hierarchy_print_logos")

    if all_tables or tables.intersection({"exam_schedules", "exam_templates", "trainees", "hierarchical_facilities"}):
        clear_cache("_cached_active_schedule_rows")
        clear_cache("get_schedule_for_trainee")
        clear_cache("_cached_visible_hierarchy_rows")


@contextmanager
def db():
    """Use the single persistent Supabase database; never silently fall back to local SQLite."""
    url = _supabase_db_url()
    if not url:
        raise RuntimeError(
            "إعداد SUPABASE_DB_URL غير موجود. تم إيقاف عمليات قاعدة البيانات لحماية البيانات؛ "
            "لن يتم إنشاء قاعدة SQLite محلية بديلة."
        )
    conn = _PGConnection(url)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@st.cache_data(ttl=60, show_spinner=False, max_entries=32)
def _cached_select_dict_rows(database_url, sql, params=()):
    """Cache selected report/planning reads briefly; writes clear the cache on commit."""
    _started = time.perf_counter()
    with db() as c:
        rows = c.execute(sql, tuple(params or ())).fetchall()
    result = [dict(row) for row in rows]
    _elapsed = time.perf_counter() - _started
    if _elapsed >= 0.50:
        _preview = re.sub(r"\s+", " ", str(sql)).strip()[:180]
        print(f"[PERF][REPORT_FETCH] {_elapsed:.2f}s rows={len(result)} | {_preview}")
    return result


@st.cache_data(ttl=120, show_spinner=False, max_entries=16)
def _cached_excel_bytes(df):
    """Avoid rebuilding identical Excel workbooks on unrelated Streamlit reruns."""
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Report")
    return out.getvalue()


@st.cache_data(ttl=180, show_spinner=False, max_entries=16)
def _cached_profession_choices(database_url, include_assessments=False):
    """Short-lived cache for non-user-specific dropdown values used by reports/plans."""
    with db() as c:
        trainee_rows = c.execute(
            "SELECT DISTINCT profession FROM trainees "
            "WHERE COALESCE(hidden,0)=0 AND TRIM(COALESCE(profession,''))<>'' "
            "ORDER BY profession"
        ).fetchall()
        values = {str(r[0]).strip() for r in trainee_rows if str(r[0] or '').strip()}
        if include_assessments:
            assessment_rows = c.execute(
                "SELECT DISTINCT profession FROM facility_real_assessments "
                "WHERE TRIM(COALESCE(profession,''))<>'' ORDER BY profession"
            ).fetchall()
            values.update(str(r[0]).strip() for r in assessment_rows if str(r[0] or '').strip())
    return sorted(values)

ALL_MENU_MODULES = {
    "📊 لوحة التحكم": "لوحة المؤشرات العامة",
    "🏥 الهيكل الإداري": "الهيكل الإداري والمنشآت ورفع البيانات",
    "👥 إدارة المهن والوظائف": "تقسيم وإدارة المهن والوظائف بالأمراض المتوطنة",
    "⚙ إدارة الأسئلة": "إدارة الأسئلة الفردية وبنوك الأقسام الإدارية",
    "🧑‍🔬 المتدربين والنماذج": "اعتماد المتدربين والنماذج وطباعة النتائج",
    "📚 قاعدة بيانات المتدربين": "عرض وتعديل وطباعة وتصدير جميع بيانات المتدربين",
    "🧪 إنشاء و تعديل و حذف النماذج": "إنشاء وتعديل وحذف نماذج الاختبارات",
    "✍ التسجيل اليدوي للاختبارات و التقييم الواقعي": "التسجيل اليدوي للاختبارات و التقييم الواقعي للمنشآت",
    "🖨 ضبط اعدادات الطباعة و الهوامش": "إعدادات هوامش وترويسات التقارير العامة",
    "🎨 إعدادات الشهادات المخصصة": "صفحة مخصصة لضبط الشهادات بالكامل وطباعتها",
    "📊 التقارير": "التقارير وتحليل الأداء للأمراض المتوطنة",
    "📈 خطط العمل": "خطط العمل التدريبية للأمراض المتوطنة",
    "💾 النسخ الاحتياطي": "النسخ الاحتياطي لقاعدة البيانات",
    "👥 إدارة المستخدمين": "إدارة المستخدمين والصلاحيات",
    "🧾 سجل التدقيق": "سجل التدقيق والأحداث"
}

@st.cache_data(ttl=300, show_spinner=False, max_entries=8)
def get_role_labels():
    """Cache shared role labels briefly to avoid repeated DB reads on page reruns."""
    labels = dict(ROLES)
    try:
        with db() as c:
            rows = c.execute("SELECT role_key, role_label FROM role_labels").fetchall()
        for row in rows:
            if row["role_key"] and row["role_label"]:
                labels[str(row["role_key"])] = str(row["role_label"])
    except Exception:
        pass
    return labels

def role_label(role_key):
    return get_role_labels().get(str(role_key or ""), str(role_key or "غير محدد"))

@st.cache_data(ttl=120, show_spinner=False)
def _supabase_required_schema_missing(url):
    """Cache read-only schema verification; avoid a metadata query on every rerun."""
    required_tables = {
        "users", "role_labels", "hierarchical_facilities", "directorates",
        "departments", "facilities", "directorate_sections",
        "administration_sections", "department_directorate_sections",
        "facility_administration_sections", "administration_section_departments",
        "exam_templates", "exam_schedules", "trainees", "functional_staff",
        "profession_hierarchy_links", "questions", "exam_sessions",
        "exam_questions", "facility_certificates", "action_plans",
        "facility_real_assessments", "print_settings", "audit_logs",
        "training_minutes", "training_plan_minutes", "hierarchy_print_logos",
        "app_schema_migrations",
    }
    with db() as c:
        rows = c.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' AND table_type='BASE TABLE'"
        ).fetchall()
        existing = {str(row["table_name"]) for row in rows}
    return sorted(required_tables - existing)


def _ensure_supabase_exam_session_columns():
    """Apply and verify the narrowly scoped, additive exam-session migration.

    This migration only adds the two optional timer metadata columns. It never
    runs the SQLite bootstrap/seed schema against Supabase and never drops,
    resets, or rewrites existing data. Existing columns are accepted as-is.
    """
    required_columns = {"last_heartbeat_at", "schedule_deadline_at"}
    try:
        with db() as c:
            rows = c.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='exam_sessions' "
                "AND column_name IN ('last_heartbeat_at','schedule_deadline_at')"
            ).fetchall()
            existing = {str(row["column_name"]) for row in rows}
            if "last_heartbeat_at" not in existing:
                c.execute(
                    "ALTER TABLE public.exam_sessions "
                    "ADD COLUMN IF NOT EXISTS last_heartbeat_at TEXT"
                )
            if "schedule_deadline_at" not in existing:
                c.execute(
                    "ALTER TABLE public.exam_sessions "
                    "ADD COLUMN IF NOT EXISTS schedule_deadline_at TEXT"
                )
            # Verify after ALTER rather than silently starting with a broken schema.
            rows = c.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='exam_sessions' "
                "AND column_name IN ('last_heartbeat_at','schedule_deadline_at')"
            ).fetchall()
            verified = {str(row["column_name"]) for row in rows}
            missing = sorted(required_columns - verified)
            if missing:
                raise RuntimeError(
                    "تعذر تأكيد أعمدة جلسات الامتحان المطلوبة في Supabase: "
                    + ", ".join(missing)
                )
    except Exception as exc:
        raise RuntimeError(
            "فشل تحديث/التحقق من أعمدة توقيت الامتحان في Supabase. "
            "لم يتم تشغيل مخطط SQLite المحلي. تحقق من صلاحية ALTER TABLE ووجود جدول exam_sessions. "
            f"التفاصيل: {type(exc).__name__}: {exc}"
        ) from exc


def init_db():
    # Supabase is the persistent production database. The required-table check
    # and additive timer-column migration must run before returning. Keep this
    # early return: the large CREATE/seed block below is SQLite bootstrap logic
    # and must never be executed against production Supabase.
    if _supabase_db_url():
        # Validate required tables before applying the narrowly scoped additive
        # migration. No SQLite schema/seed statements below are run on Supabase.
        missing = _supabase_required_schema_missing(_supabase_db_url())
        if missing:
            raise RuntimeError(
                "قاعدة Supabase لا تحتوي على الجداول الأساسية المطلوبة: "
                + ", ".join(missing)
                + ". لم تُنفذ أي تعديلات على قاعدة البيانات."
            )
        _ensure_supabase_exam_session_columns()
        return

    with db() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                job_title TEXT NOT NULL DEFAULT '',
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'viewer',
                permissions_json TEXT NOT NULL DEFAULT '[]',
                hierarchy_scope_json TEXT NOT NULL DEFAULT '{}',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_login TEXT
            );
            CREATE TABLE IF NOT EXISTS role_labels (
                role_key TEXT PRIMARY KEY,
                role_label TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS hierarchical_facilities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                governorate TEXT NOT NULL,
                authority TEXT NOT NULL,
                center TEXT NOT NULL,
                administration TEXT NOT NULL,
                facility_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0
            );
            -- Normalized hierarchy tables: each level owns an independent ID sequence.
            CREATE TABLE IF NOT EXISTS directorates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                hidden INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS departments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                directorate_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT '',
                UNIQUE(directorate_id, name),
                FOREIGN KEY(directorate_id) REFERENCES directorates(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS facilities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                department_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT '',
                UNIQUE(department_id, name),
                FOREIGN KEY(department_id) REFERENCES departments(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_departments_directorate_id ON departments(directorate_id);
            CREATE INDEX IF NOT EXISTS idx_facilities_department_id ON facilities(department_id);
            CREATE TABLE IF NOT EXISTS directorate_sections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                directorate_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT '',
                UNIQUE(directorate_id, name),
                FOREIGN KEY(directorate_id) REFERENCES directorates(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS administration_sections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                department_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT '',
                UNIQUE(department_id, name),
                FOREIGN KEY(department_id) REFERENCES departments(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_directorate_sections_parent ON directorate_sections(directorate_id);
            CREATE INDEX IF NOT EXISTS idx_administration_sections_parent ON administration_sections(department_id);
            -- Explicit many-to-many visibility relationships: every administration under a
            -- directorate is visible through every section of that directorate; likewise,
            -- every facility under an administration is visible through every section of it.
            CREATE TABLE IF NOT EXISTS department_directorate_sections (
                department_id INTEGER NOT NULL,
                directorate_section_id INTEGER NOT NULL,
                PRIMARY KEY(department_id, directorate_section_id),
                FOREIGN KEY(department_id) REFERENCES departments(id) ON DELETE CASCADE,
                FOREIGN KEY(directorate_section_id) REFERENCES directorate_sections(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS facility_administration_sections (
                facility_id INTEGER NOT NULL,
                administration_section_id INTEGER NOT NULL,
                PRIMARY KEY(facility_id, administration_section_id),
                FOREIGN KEY(facility_id) REFERENCES facilities(id) ON DELETE CASCADE,
                FOREIGN KEY(administration_section_id) REFERENCES administration_sections(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS administration_section_departments (
                administration_section_id INTEGER NOT NULL,
                department_id INTEGER NOT NULL,
                PRIMARY KEY(administration_section_id, department_id),
                FOREIGN KEY(administration_section_id) REFERENCES administration_sections(id) ON DELETE CASCADE,
                FOREIGN KEY(department_id) REFERENCES departments(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_asd_department ON administration_section_departments(department_id);
            CREATE INDEX IF NOT EXISTS idx_fas_section ON facility_administration_sections(administration_section_id);
            CREATE TABLE IF NOT EXISTS exam_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                exam_type TEXT NOT NULL DEFAULT 'قبل التدريب',
                num_questions INTEGER NOT NULL DEFAULT 999999,
                duration_minutes INTEGER NOT NULL DEFAULT 60,
                pass_percent REAL NOT NULL DEFAULT 60,
                categories_json TEXT NOT NULL DEFAULT '[]',
                start_time TEXT,
                end_time TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                scope_governorate TEXT NOT NULL DEFAULT '',
                scope_authority TEXT NOT NULL DEFAULT '',
                scope_center TEXT NOT NULL DEFAULT '',
                scope_administration TEXT NOT NULL DEFAULT '',
                scope_facility TEXT NOT NULL DEFAULT '',
                scope_directorate_section TEXT NOT NULL DEFAULT '',
                scope_administration_section TEXT NOT NULL DEFAULT '',
                profession TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS exam_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                template_id INTEGER NOT NULL,
                scope_governorate TEXT NOT NULL DEFAULT '',
                scope_authority TEXT NOT NULL DEFAULT '',
                scope_center TEXT NOT NULL DEFAULT '',
                scope_administration TEXT NOT NULL DEFAULT '',
                scope_facility TEXT NOT NULL DEFAULT '',
                scope_directorate_section TEXT NOT NULL DEFAULT '',
                scope_administration_section TEXT NOT NULL DEFAULT '',
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                profession TEXT NOT NULL DEFAULT '',
                stage TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(template_id) REFERENCES exam_templates(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_exam_schedules_template ON exam_schedules(template_id, active);
            CREATE TABLE IF NOT EXISTS trainees (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                facility TEXT NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                national_id TEXT NOT NULL DEFAULT '',
                profession TEXT NOT NULL DEFAULT 'أخصائي الأمراض المتوطنة',
                work_start_date TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                assigned_template_id INTEGER,
                created_at TEXT NOT NULL,
                approved_at TEXT,
                updated_at TEXT NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(assigned_template_id) REFERENCES exam_templates(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS functional_staff (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                profession TEXT NOT NULL DEFAULT '',
                facility TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS profession_hierarchy_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profession TEXT NOT NULL,
                scope_authority TEXT NOT NULL DEFAULT '',
                scope_directorate_section TEXT NOT NULL DEFAULT '',
                scope_administration TEXT NOT NULL DEFAULT '',
                scope_administration_section TEXT NOT NULL DEFAULT '',
                scope_facility TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT '',
                UNIQUE(profession, scope_authority, scope_directorate_section, scope_administration, scope_administration_section, scope_facility)
            );
            CREATE INDEX IF NOT EXISTS idx_profession_hierarchy_links_profession
                ON profession_hierarchy_links(profession);
            CREATE INDEX IF NOT EXISTS idx_functional_staff_facility_profession
                ON functional_staff(facility, profession, active);
            CREATE TABLE IF NOT EXISTS questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                difficulty TEXT NOT NULL,
                category TEXT NOT NULL,
                question TEXT NOT NULL,
                options_json TEXT NOT NULL,
                answer INTEGER NOT NULL,
                explanation TEXT,
                reference TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                fingerprint TEXT UNIQUE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS exam_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trainee_id INTEGER NOT NULL,
                template_id INTEGER,
                started_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                submitted_at TEXT,
                review_expires_at TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                exam_stage TEXT NOT NULL DEFAULT '',
                score REAL,
                max_score REAL,
                percent REAL,
                passed INTEGER,
                certificate_id TEXT,
                FOREIGN KEY(trainee_id) REFERENCES trainees(id) ON DELETE CASCADE,
                FOREIGN KEY(template_id) REFERENCES exam_templates(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS exam_questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL,
                question_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                option_order_json TEXT NOT NULL,
                selected_option INTEGER,
                is_correct INTEGER,
                FOREIGN KEY(session_id) REFERENCES exam_sessions(id) ON DELETE CASCADE,
                FOREIGN KEY(question_id) REFERENCES questions(id) ON DELETE CASCADE
            );
            -- Targeted indexes for exam loading and answer-save checks under concurrent use.
            CREATE INDEX IF NOT EXISTS idx_exam_questions_session_position
                ON exam_questions(session_id, position);
            CREATE INDEX IF NOT EXISTS idx_exam_sessions_trainee_status
                ON exam_sessions(trainee_id, status);
            CREATE TABLE IF NOT EXISTS facility_certificates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                certificate_code TEXT NOT NULL UNIQUE,
                facility_name TEXT NOT NULL,
                session_ids_json TEXT NOT NULL DEFAULT '[]',
                average_percent REAL NOT NULL DEFAULT 0,
                issued_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS action_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_type TEXT NOT NULL,
                target_name TEXT NOT NULL,
                weakness_areas TEXT NOT NULL,
                action_steps TEXT NOT NULL,
                time_frame_type TEXT NOT NULL,
                start_date TEXT,
                end_date TEXT,
                created_at TEXT NOT NULL,
                scope_governorate TEXT NOT NULL DEFAULT '',
                scope_authority TEXT NOT NULL DEFAULT '',
                scope_center TEXT NOT NULL DEFAULT '',
                scope_administration TEXT NOT NULL DEFAULT '',
                scope_facility TEXT NOT NULL DEFAULT '',
                scope_directorate_section TEXT NOT NULL DEFAULT '',
                scope_administration_section TEXT NOT NULL DEFAULT '',
                template_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS facility_real_assessments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                visit_date TEXT NOT NULL,
                governorate TEXT NOT NULL DEFAULT '',
                authority TEXT NOT NULL DEFAULT '',
                administration TEXT NOT NULL DEFAULT '',
                facility TEXT NOT NULL DEFAULT '',
                profession TEXT NOT NULL DEFAULT '',
                responsible_person TEXT NOT NULL DEFAULT '',
                items_json TEXT NOT NULL DEFAULT '{}',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS print_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                header_text TEXT NOT NULL,
                margin_top TEXT NOT NULL,
                margin_bottom TEXT NOT NULL,
                margin_right TEXT NOT NULL,
                margin_left TEXT NOT NULL,
                line_spacing REAL NOT NULL DEFAULT 1.25,
                logo_base64 TEXT NOT NULL,
                logo2_base64 TEXT NOT NULL DEFAULT '',
                logo3_base64 TEXT NOT NULL DEFAULT '',
                bg_base64 TEXT NOT NULL DEFAULT '',
                frame_base64 TEXT NOT NULL DEFAULT '',
                default_cert_title TEXT NOT NULL DEFAULT 'شهادة',
                default_cert_notes TEXT NOT NULL DEFAULT 'تقرير أداء الأمراض المتوطنة والإشراف الفني المعتمد',
                trainee_prefix TEXT NOT NULL DEFAULT '',
                trainee_title TEXT NOT NULL DEFAULT '',
                trainee_profession TEXT NOT NULL DEFAULT '',
                professions_list_json TEXT NOT NULL DEFAULT '[]',
                cert_box_inset TEXT NOT NULL DEFAULT '13mm',
                cert_hierarchy_json TEXT NOT NULL DEFAULT '{}',
                report_hierarchy_json TEXT NOT NULL DEFAULT '{}',
                paper_print_settings_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT,
                action TEXT NOT NULL,
                entity TEXT,
                details TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS training_minutes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                template_id INTEGER UNIQUE,
                minutes_text TEXT NOT NULL,
                training_items TEXT NOT NULL DEFAULT '',
                training_goals TEXT NOT NULL DEFAULT '',
                training_date TEXT NOT NULL DEFAULT '',
                facility_name TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS training_plan_minutes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                template_id INTEGER UNIQUE,
                minutes_text TEXT NOT NULL DEFAULT '',
                training_items TEXT NOT NULL DEFAULT '',
                training_goals TEXT NOT NULL DEFAULT '',
                training_date TEXT NOT NULL DEFAULT '',
                facility_name TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
        """)

        print_cols = {row[1] for row in c.execute("PRAGMA table_info(print_settings)").fetchall()}
        if "cert_hierarchy_json" not in print_cols:
            c.execute("ALTER TABLE print_settings ADD COLUMN cert_hierarchy_json TEXT NOT NULL DEFAULT '{}'")
        if "report_hierarchy_json" not in print_cols:
            c.execute("ALTER TABLE print_settings ADD COLUMN report_hierarchy_json TEXT NOT NULL DEFAULT '{}'")



        facility_cert_cols = {row[1] for row in c.execute("PRAGMA table_info(facility_certificates)").fetchall()}
        if "verification_status" not in facility_cert_cols:
            c.execute("ALTER TABLE facility_certificates ADD COLUMN verification_status TEXT NOT NULL DEFAULT 'valid'")
        if "verification_notes" not in facility_cert_cols:
            c.execute("ALTER TABLE facility_certificates ADD COLUMN verification_notes TEXT NOT NULL DEFAULT ''")
        c.execute("CREATE INDEX IF NOT EXISTS idx_facility_certificates_code ON facility_certificates(certificate_code)")
        c.execute("CREATE TABLE IF NOT EXISTS app_schema_migrations (migration_key TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        c.execute("""CREATE TABLE IF NOT EXISTS hierarchy_print_logos (
            scope_key TEXT PRIMARY KEY, scope_json TEXT NOT NULL DEFAULT '{}',
            logo1_base64 TEXT NOT NULL DEFAULT '', logo2_base64 TEXT NOT NULL DEFAULT '',
            logo3_base64 TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT ''
        )""")
        c.execute("INSERT OR IGNORE INTO app_schema_migrations(migration_key, applied_at) VALUES(?,?)", ("secure_certificate_verification_v2", now()))

    for col_table, col_name, col_type in [
        ("questions", "scope_type", "TEXT NOT NULL DEFAULT 'global'"),
        ("questions", "scope_id", "INTEGER"),
        ("trainees", "hidden", "INTEGER NOT NULL DEFAULT 0"),
        ("trainees", "profession", "TEXT NOT NULL DEFAULT 'أخصائي الأمراض المتوطنة'"),
        ("trainees", "work_start_date", "TEXT NOT NULL DEFAULT ''"),
        ("trainees", "phone", "TEXT NOT NULL DEFAULT ''"),
        ("trainees", "national_id", "TEXT NOT NULL DEFAULT ''"),
        ("hierarchical_facilities", "hidden", "INTEGER NOT NULL DEFAULT 0"),
        ("hierarchical_facilities", "directorate_section", "TEXT NOT NULL DEFAULT ''"),
        ("hierarchical_facilities", "administration_section", "TEXT NOT NULL DEFAULT ''"),
        ("users", "permissions_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("users", "hierarchy_scope_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("exam_templates", "exam_type", "TEXT NOT NULL DEFAULT 'قبل التدريب'"),
        ("exam_templates", "start_time", "TEXT"),
        ("exam_templates", "end_time", "TEXT"),
        ("exam_templates", "scope_governorate", "TEXT NOT NULL DEFAULT ''"),
        ("exam_templates", "scope_authority", "TEXT NOT NULL DEFAULT ''"),
        ("exam_templates", "scope_center", "TEXT NOT NULL DEFAULT ''"),
        ("exam_templates", "scope_administration", "TEXT NOT NULL DEFAULT ''"),
        ("exam_templates", "scope_facility", "TEXT NOT NULL DEFAULT ''"),
        ("exam_templates", "scope_directorate_section", "TEXT NOT NULL DEFAULT ''"),
        ("exam_templates", "scope_administration_section", "TEXT NOT NULL DEFAULT ''"),
        ("exam_templates", "profession", "TEXT NOT NULL DEFAULT ''"),
        ("exam_templates", "question_bank_type", "TEXT NOT NULL DEFAULT ''"),
        ("exam_templates", "question_bank_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("exam_sessions", "exam_stage", "TEXT NOT NULL DEFAULT ''"),
        ("exam_schedules", "stage", "TEXT NOT NULL DEFAULT ''"),
        ("exam_schedules", "scope_directorate_section", "TEXT NOT NULL DEFAULT ''"),
        ("exam_schedules", "scope_administration_section", "TEXT NOT NULL DEFAULT ''"),
        ("action_plans", "scope_governorate", "TEXT NOT NULL DEFAULT ''"),
        ("action_plans", "scope_authority", "TEXT NOT NULL DEFAULT ''"),
        ("action_plans", "scope_center", "TEXT NOT NULL DEFAULT ''"),
        ("action_plans", "scope_administration", "TEXT NOT NULL DEFAULT ''"),
        ("action_plans", "scope_facility", "TEXT NOT NULL DEFAULT ''"),
        ("action_plans", "scope_directorate_section", "TEXT NOT NULL DEFAULT ''"),
        ("action_plans", "scope_administration_section", "TEXT NOT NULL DEFAULT ''"),
        ("action_plans", "profession", "TEXT NOT NULL DEFAULT ''"),
        ("action_plans", "template_id", "INTEGER"),
        ("action_plans", "start_date", "TEXT"),
        ("action_plans", "end_date", "TEXT"),
        ("exam_sessions", "review_expires_at", "TEXT"),
        ("exam_sessions", "last_heartbeat_at", "TEXT"),
        ("exam_sessions", "schedule_deadline_at", "TEXT"),
        ("print_settings", "line_spacing", "REAL NOT NULL DEFAULT 1.25"),
        ("print_settings", "logo2_base64", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "logo3_base64", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "bg_base64", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "frame_base64", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "default_cert_title", "TEXT NOT NULL DEFAULT 'شهادة'"),
        ("print_settings", "default_cert_notes", "TEXT NOT NULL DEFAULT 'تقرير أداء الأمراض المتوطنة والإشراف الفني المعتمد'"),
        ("print_settings", "trainee_prefix", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "trainee_title", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "trainee_profession", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "professions_list_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("print_settings", "cert_box_inset", "TEXT NOT NULL DEFAULT '13mm'"),
        ("print_settings", "cert_trainee_extra", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "cert_facility_extra", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "cert_facility_section", "TEXT NOT NULL DEFAULT ''"),
        ("print_settings", "paper_print_settings_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("training_minutes", "training_items", "TEXT NOT NULL DEFAULT ''"),
        ("training_minutes", "training_goals", "TEXT NOT NULL DEFAULT ''"),
        ("training_minutes", "training_date", "TEXT NOT NULL DEFAULT ''"),
        ("training_minutes", "facility_name", "TEXT NOT NULL DEFAULT ''")
    ]:
        try:
            with db() as c:
                c.execute(f"ALTER TABLE {col_table} ADD COLUMN {col_name} {col_type}")
        except sqlite3.OperationalError as exc:
            # Re-running migrations may encounter an already-added column; do not
            # silently swallow unrelated schema or database errors.
            if "duplicate column name" not in str(exc).lower():
                raise


    with db() as c:
        c.execute("CREATE INDEX IF NOT EXISTS idx_questions_scope ON questions(scope_type, scope_id, active)")

    # One-time legacy data migration. It must not run on every Streamlit rerun,
    # because clearing legacy scope/time columns repeatedly can affect newly edited data.
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS app_schema_migrations (migration_key TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        migration_key = "legacy_exam_schedule_and_scope_migration_v1"
        already_applied = c.execute("SELECT 1 FROM app_schema_migrations WHERE migration_key=?", (migration_key,)).fetchone()
        if not already_applied:
            legacy_rows = c.execute("SELECT * FROM exam_templates WHERE COALESCE(start_time,'')<>'' AND COALESCE(end_time,'')<>''").fetchall()
            for row in legacy_rows:
                scope = tuple((row[k] or "") for k in ("scope_governorate", "scope_authority", "scope_center", "scope_administration", "scope_facility"))
                exists = c.execute("SELECT id FROM exam_schedules WHERE template_id=? AND scope_governorate=? AND scope_authority=? AND scope_center=? AND scope_administration=? AND scope_facility=? LIMIT 1", (row["id"], *scope)).fetchone()
                if not exists:
                    c.execute("INSERT INTO exam_schedules(template_id,scope_governorate,scope_authority,scope_center,scope_administration,scope_facility,start_time,end_time,profession,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,1,?,?)", (row["id"], *scope, row["start_time"], row["end_time"], row["profession"] or "", now(), now()))

            c.execute("UPDATE exam_templates SET start_time=NULL, end_time=NULL")
            c.execute("UPDATE exam_templates SET scope_governorate='', scope_authority='', scope_center='', scope_administration='', scope_facility='' WHERE COALESCE(scope_governorate,'')<>'' OR COALESCE(scope_authority,'')<>'' OR COALESCE(scope_center,'')<>'' OR COALESCE(scope_administration,'')<>'' OR COALESCE(scope_facility,'')<>''")
            c.execute("UPDATE action_plans SET scope_governorate='', scope_center='' WHERE COALESCE(scope_governorate,'')<>'' OR COALESCE(scope_center,'')<>''")
            c.execute("INSERT INTO app_schema_migrations(migration_key, applied_at) VALUES(?,?)", (migration_key, now()))



    with db() as c:
        c.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_trainees_unique_phone_insert
            BEFORE INSERT ON trainees
            WHEN TRIM(COALESCE(NEW.phone,'')) <> '' AND EXISTS (SELECT 1 FROM trainees WHERE TRIM(phone)=TRIM(NEW.phone))
            BEGIN SELECT RAISE(ABORT, 'DUPLICATE_TRAINEE_PHONE'); END;
        """)
        c.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_trainees_unique_phone_update
            BEFORE UPDATE OF phone ON trainees
            WHEN TRIM(COALESCE(NEW.phone,'')) <> '' AND EXISTS (SELECT 1 FROM trainees WHERE TRIM(phone)=TRIM(NEW.phone) AND id<>NEW.id)
            BEGIN SELECT RAISE(ABORT, 'DUPLICATE_TRAINEE_PHONE'); END;
        """)
        c.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_trainees_unique_national_id_insert
            BEFORE INSERT ON trainees
            WHEN TRIM(COALESCE(NEW.national_id,'')) <> '' AND EXISTS (SELECT 1 FROM trainees WHERE TRIM(national_id)=TRIM(NEW.national_id))
            BEGIN SELECT RAISE(ABORT, 'DUPLICATE_TRAINEE_NATIONAL_ID'); END;
        """)
        c.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_trainees_unique_national_id_update
            BEFORE UPDATE OF national_id ON trainees
            WHEN TRIM(COALESCE(NEW.national_id,'')) <> '' AND EXISTS (SELECT 1 FROM trainees WHERE TRIM(national_id)=TRIM(NEW.national_id) AND id<>NEW.id)
            BEGIN SELECT RAISE(ABORT, 'DUPLICATE_TRAINEE_NATIONAL_ID'); END;
        """)

    with db() as c:
        cnt = c.execute("SELECT COUNT(*) FROM print_settings").fetchone()[0]
        if cnt == 0:
            default_header = "جمهورية مصر العربية<br>وزارة الصحة والسكان<br>مديرية الشئون الصحية بالشرقية<br>الإدارة الصحية بأولاد صقر"
            default_professions = [
                "أخصائي الأمراض المتوطنة",
                "طبيب بيطري",
                "أخصائي ميكروبيولوجي",
                "فني صحي متوطنة",
                "فني تمريض",
                "مسؤول وحدة متوطنة",
                "مراقب صحي",
                "أخصائي پاراتاسيتولوجي (طفيليات متوطنة)"
            ]
            c.execute("""INSERT INTO print_settings(header_text, margin_top, margin_bottom, margin_right, margin_left, line_spacing, logo_base64, logo2_base64, logo3_base64, bg_base64, frame_base64, default_cert_title, default_cert_notes, trainee_prefix, trainee_title, trainee_profession, professions_list_json, cert_box_inset) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (default_header, "12mm", "auto", "8mm", "8mm", 1.10, DEFAULT_LOGO, "", "", "", "", "شهادة", "تقرير أداء الأمراض المتوطنة والإشراف الفني المعتمد", "", "دكتور", "أخصائي الأمراض المتوطنة", json.dumps(default_professions, ensure_ascii=False), "13mm"))


        user_columns = {row[1] for row in c.execute("PRAGMA table_info(users)").fetchall()}
        if "display_name" not in user_columns:
            c.execute("ALTER TABLE users ADD COLUMN display_name TEXT NOT NULL DEFAULT ''")
        if "job_title" not in user_columns:
            c.execute("ALTER TABLE users ADD COLUMN job_title TEXT NOT NULL DEFAULT ''")
        c.execute("UPDATE users SET display_name=username WHERE display_name IS NULL OR TRIM(display_name)=''")


        c.execute("UPDATE users SET hierarchy_scope_json=? WHERE hierarchy_scope_json IS NULL OR TRIM(hierarchy_scope_json)='' OR hierarchy_scope_json='{}'", (json.dumps({"scope_all": True}),))

        cnt_tpl = c.execute("SELECT COUNT(*) FROM exam_templates").fetchone()[0]
        if cnt_tpl == 0:
            default_start = now_cairo().isoformat(timespec="seconds")
            default_end = (now_cairo() + timedelta(days=365)).isoformat(timespec="seconds")
            c.execute("""INSERT INTO exam_templates(name, exam_type, num_questions, duration_minutes, pass_percent, categories_json, start_time, end_time, active, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                      ("النموذج التقييمي العام للاستجابة والتدريب للأمراض المتوطنة", "قبل التدريب", 999999, 60, 60.0, '[]', default_start, default_end, 1, now()))

def prepare_safe_update():
    """Back up local SQLite only; Supabase production data is never changed here."""
    if _supabase_db_url():
        return None
    if not os.path.isfile(DB_PATH) or os.path.getsize(DB_PATH) == 0:
        return None

    old_version = "unknown"
    conn = sqlite3.connect(DB_PATH, timeout=20)
    try:
        has_state = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_update_state'").fetchone()
        if has_state:
            row = conn.execute("SELECT value FROM app_update_state WHERE key='app_version'").fetchone()
            if row and row[0]:
                old_version = str(row[0])
        if old_version == APP_VERSION:
            return None

        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.now(CAIRO_TZ).strftime("%Y%m%d_%H%M%S_%f")
        backup_name = f"upd_{datetime.now(CAIRO_TZ).strftime('%y%m%d_%H%M%S')}.db"
        backup_path = os.path.join(BACKUP_DIR, backup_name)
        backup_conn = sqlite3.connect(backup_path, timeout=20)
        try:
            conn.backup(backup_conn)
            check = backup_conn.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise RuntimeError("فشل التحقق من النسخة الاحتياطية قبل التحديث؛ أُوقف التشغيل لحماية البيانات.")
        finally:
            backup_conn.close()

        conn.execute("CREATE TABLE IF NOT EXISTS app_update_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.commit()
        return backup_path
    finally:
        conn.close()


def finish_safe_update():
    """Record local SQLite update state only; never create/update this marker in Supabase."""
    if _supabase_db_url():
        return
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS app_update_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c.execute("INSERT INTO app_update_state(key, value) VALUES('app_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (APP_VERSION,))


@st.cache_data(ttl=300, show_spinner=False)
def _supabase_readonly_validation_result(url):
    conn = _PGConnection(url)
    try:
        conn.execute("SELECT current_database() AS db_name").fetchone()
        tables = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' AND table_type='BASE TABLE'"
        ).fetchall()
        names = {str(r["table_name"]) for r in tables}
        required = {"users", "questions", "trainees", "hierarchical_facilities"}
        return sorted(required - names)
    finally:
        conn.close()


def _validate_supabase_readonly():
    """Verify Supabase connectivity and core tables without creating or changing data."""
    url = _supabase_db_url()
    if not url:
        return
    try:
        missing = _supabase_readonly_validation_result(url)
        if missing:
            raise RuntimeError("اتصال Supabase نجح، لكن جداول أساسية غير موجودة: " + ", ".join(missing))
        st.sidebar.caption("قاعدة البيانات: Supabase PostgreSQL")
    except Exception as exc:
        st.error("تعذر التحقق من اتصال Supabase أو من الجداول الأساسية. لم يتم إجراء أي تعديل على قاعدة البيانات.")
        st.code(str(exc))
        st.stop()


def invalidate_hierarchy_projection_cache():
    """Invalidate hierarchy data after hierarchy edits without touching stored records."""
    try:
        st.session_state.pop("_hierarchy_projection_session_cache", None)
    except Exception:
        pass
    try:
        _load_hierarchy_projection_source_rows.clear()
    except Exception:
        pass
    try:
        _load_hierarchy_level_sort_maps.clear()
    except Exception:
        pass


def sync_normalized_hierarchy():
    """Synchronize normalized hierarchy tables from legacy path rows without inventing parent links.

    Each row in hierarchical_facilities represents one valid path. Repeated administration
    or facility names across rows intentionally encode multiple parent-section relationships.
    """
    with db() as c:
        c.execute("PRAGMA foreign_keys=ON")
        rows = c.execute(
            "SELECT authority, directorate_section, administration, administration_section, "
            "facility_name, hidden, created_at FROM hierarchical_facilities ORDER BY id"
        ).fetchall()

        # Merge legacy paths into normalized tables without deleting normalized records.
        # The previous rebuild erased manually-created sections and explicit links on every
        # app startup whenever those sections had not yet been mirrored into legacy paths.
        # INSERT OR IGNORE below adds only entities/relationships evidenced by legacy paths.
        for r in rows:
            directorate = str(r["authority"] or "").strip()
            section = str(r["directorate_section"] or "").strip()
            admin = str(r["administration"] or "").strip()
            admin_section = str(r["administration_section"] or "").strip()
            facility = str(r["facility_name"] or "").strip()
            hidden, created_at = int(r["hidden"] or 0), str(r["created_at"] or "")
            if not directorate:
                continue
            c.execute("INSERT OR IGNORE INTO directorates(name, hidden, created_at) VALUES(?,?,?)",
                      (directorate, hidden, created_at))
            did = c.execute("SELECT id FROM directorates WHERE name=?", (directorate,)).fetchone()[0]
            c.execute("UPDATE directorates SET hidden=MIN(hidden, ?) WHERE id=?", (hidden, did))

            dsid = None
            if section:
                c.execute("INSERT OR IGNORE INTO directorate_sections(directorate_id,name,hidden,created_at) VALUES(?,?,?,?)",
                          (did, section, hidden, created_at))
                dsid = c.execute("SELECT id FROM directorate_sections WHERE directorate_id=? AND name=?",
                                 (did, section)).fetchone()[0]
                c.execute("UPDATE directorate_sections SET hidden=MIN(hidden, ?) WHERE id=?", (hidden, dsid))

            depid = None
            if admin:
                c.execute("INSERT OR IGNORE INTO departments(directorate_id,name,hidden,created_at) VALUES(?,?,?,?)",
                          (did, admin, hidden, created_at))
                depid = c.execute("SELECT id FROM departments WHERE directorate_id=? AND name=?",
                                  (did, admin)).fetchone()[0]
                c.execute("UPDATE departments SET hidden=MIN(hidden, ?) WHERE id=?", (hidden, depid))
                if dsid is not None:
                    c.execute("INSERT OR IGNORE INTO department_directorate_sections(department_id,directorate_section_id) VALUES(?,?)",
                              (depid, dsid))

            asid = None
            if admin and admin_section and depid is not None:
                c.execute("INSERT OR IGNORE INTO administration_sections(department_id,name,hidden,created_at) VALUES(?,?,?,?)",
                          (depid, admin_section, hidden, created_at))
                asid = c.execute("SELECT id FROM administration_sections WHERE department_id=? AND name=?",
                                 (depid, admin_section)).fetchone()[0]
                c.execute("UPDATE administration_sections SET hidden=MIN(hidden, ?) WHERE id=?", (hidden, asid))

            if admin and facility and depid is not None:
                c.execute("INSERT OR IGNORE INTO facilities(department_id,name,hidden,created_at) VALUES(?,?,?,?)",
                          (depid, facility, hidden, created_at))
                fid = c.execute("SELECT id FROM facilities WHERE department_id=? AND name=?",
                                (depid, facility)).fetchone()[0]
                c.execute("UPDATE facilities SET hidden=MIN(hidden, ?) WHERE id=?", (hidden, fid))
                if asid is not None:
                    c.execute("INSERT OR IGNORE INTO facility_administration_sections(facility_id,administration_section_id) VALUES(?,?)",
                              (fid, asid))

        fk_errors = c.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise sqlite3.IntegrityError(
                f"Normalized hierarchy foreign-key validation failed: {len(fk_errors)} issue(s)"
            )
    invalidate_hierarchy_projection_cache()

# Legacy SQLite startup synchronization can rewrite/insert rows. Do not run it
# automatically against an already-populated Supabase database.
if not _supabase_db_url():
    sync_normalized_hierarchy()
    with db() as _migrate_hierarchy_conn:
        _migrate_hierarchy_conn.execute("""
            INSERT OR IGNORE INTO administration_section_departments(administration_section_id, department_id)
            SELECT id, department_id FROM administration_sections
        """)

def default_paper_print_settings():
    """Independent, safe print profiles for each document family."""
    return {
        "reports": {"paper": "A4", "orientation": "portrait", "top": 28, "right": 8, "bottom": 18, "left": 8, "font_size": 9, "line_spacing": 1.15},
        "action_plans": {"paper": "A4", "orientation": "portrait", "top": 28, "right": 8, "bottom": 18, "left": 8, "font_size": 9, "line_spacing": 1.15},
        "training_minutes": {"paper": "A4", "orientation": "portrait", "top": 28, "right": 8, "bottom": 18, "left": 8, "font_size": 9, "line_spacing": 1.15},
        "exam_templates": {"paper": "A4", "orientation": "portrait", "top": 12, "right": 8, "bottom": 16, "left": 8, "font_size": 9, "line_spacing": 1.1},
        "answer_sheets": {"paper": "A4", "orientation": "portrait", "top": 12, "right": 8, "bottom": 16, "left": 8, "font_size": 10, "line_spacing": 1.2},
        "exam_results": {"paper": "A4", "orientation": "landscape", "top": 12, "right": 8, "bottom": 16, "left": 8, "font_size": 8, "line_spacing": 1.1},
        "trainee_database": {"paper": "A4", "orientation": "landscape", "top": 12, "right": 8, "bottom": 16, "left": 8, "font_size": 8, "line_spacing": 1.1},
    }


def normalized_paper_print_settings(raw=None):
    defaults = default_paper_print_settings()
    try:
        supplied = json.loads(raw or "{}") if isinstance(raw, str) else (raw or {})
    except Exception:
        supplied = {}
    if not isinstance(supplied, dict):
        supplied = {}
    for key, base in defaults.items():
        value = supplied.get(key, {})
        if not isinstance(value, dict):
            value = {}
        merged = dict(base)
        merged.update({k: value[k] for k in base if k in value})
        merged["paper"] = merged["paper"] if merged["paper"] in ("A4", "A3", "Letter") else base["paper"]
        merged["orientation"] = merged["orientation"] if merged["orientation"] in ("portrait", "landscape") else base["orientation"]
        # Reports, action plans, training minutes, and answer sheets must always
        # print portrait. Exam-results listings are intentionally landscape.
        if key in ("reports", "action_plans", "training_minutes", "answer_sheets"):
            merged["orientation"] = "portrait"
        elif key == "exam_results":
            merged["orientation"] = "landscape"
        for k, low, high in (("top", 0, 50), ("right", 0, 30), ("bottom", 0, 50), ("left", 0, 30), ("font_size", 6, 18), ("line_spacing", 0.8, 3.0)):
            try:
                merged[k] = min(high, max(low, float(merged[k])))
            except Exception:
                merged[k] = base[k]
        # Respect the user's selected margins for every document profile.
        defaults[key] = merged
    return defaults


@st.cache_data(ttl=3600, show_spinner=False, max_entries=8)
def _get_print_settings_cached(_db_url):
    with db() as c:
        row = c.execute("SELECT * FROM print_settings ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            res = dict(row)
            try:
                res["professions_list"] = json.loads(res.get("professions_list_json", "[]"))
            except (TypeError, ValueError):
                res["professions_list"] = ["أخصائي الأمراض المتوطنة", "طبيب بيطري", "أخصائي ميكروبيولوجي", "فني صحي متوطنة", "فني تمريض", "مسؤول وحدة متوطنة", "مراقب صحي", "أخصائي پاراتاسيتولوجي (طفيليات متوطنة)"]
            if "line_spacing" not in res or res["line_spacing"] is None:
                res["line_spacing"] = 1.10
            res["paper_print_settings"] = normalized_paper_print_settings(res.get("paper_print_settings_json", "{}"))
            return res
    return {
        "header_text": "جمهورية مصر العربية<br>وزارة الصحة والسكان<br>مديرية الشئون الصحية بالشرقية<br>الإدارة الصحية بأولاد صقر",
        "margin_top": "12mm",
        "margin_bottom": "auto",
        "margin_right": "8mm",
        "margin_left": "8mm",
        "line_spacing": 1.10,
        "paper_print_settings": default_paper_print_settings(),
        "logo_base64": DEFAULT_LOGO,
        "logo2_base64": "",
        "logo3_base64": "",
        "bg_base64": "",
        "frame_base64": "",
        "default_cert_title": "شهادة",
        "default_cert_notes": "تقرير أداء الأمراض المتوطنة والإشراف الفني المعتمد",
        "trainee_prefix": "",
        "trainee_title": "دكتور",
        "trainee_profession": "أخصائي الأمراض المتوطنة",
        "professions_list": ["أخصائي الأمراض المتوطنة", "طبيب بيطري", "أخصائي ميكروبيولوجي", "فني صحي متوطنة", "فني تمريض", "مسؤول وحدة متوطنة", "مراقب صحي", "أخصائي پاراتاسيتولوجي (طفيليات متوطنة)"]
    }


def get_print_settings():
    return dict(_get_print_settings_cached(_supabase_db_url() or "sqlite"))

def save_print_settings(h_text, m_top, m_bot, m_right, m_left, line_spacing, logo_data, logo2_data, logo3_data, bg_data, frame_data, def_title, def_notes, trainee_prefix, trainee_title, trainee_profession, professions_list, cert_box_inset="13mm", cert_trainee_extra=None, cert_facility_extra=None, cert_facility_section=None, cert_hierarchy=None, report_hierarchy=None, paper_print_settings=None):
    with db() as c:
        old_settings = c.execute("SELECT * FROM print_settings ORDER BY id DESC LIMIT 1").fetchone()
        old_cert = old_settings
        if cert_trainee_extra is None:
            cert_trainee_extra = old_cert["cert_trainee_extra"] if old_cert and "cert_trainee_extra" in old_cert.keys() else ""
        if cert_facility_extra is None:
            cert_facility_extra = old_cert["cert_facility_extra"] if old_cert and "cert_facility_extra" in old_cert.keys() else ""
        if cert_facility_section is None:
            cert_facility_section = old_cert["cert_facility_section"] if old_cert and "cert_facility_section" in old_cert.keys() else ""
        if cert_hierarchy is None:
            old_hierarchy = c.execute("SELECT cert_hierarchy_json FROM print_settings ORDER BY id DESC LIMIT 1").fetchone()
            cert_hierarchy = old_hierarchy["cert_hierarchy_json"] if old_hierarchy and "cert_hierarchy_json" in old_hierarchy.keys() else "{}"
        elif not isinstance(cert_hierarchy, str):
            cert_hierarchy = json.dumps(cert_hierarchy, ensure_ascii=False)
        if report_hierarchy is None:
            old_report_hierarchy = c.execute("SELECT report_hierarchy_json FROM print_settings ORDER BY id DESC LIMIT 1").fetchone()
            report_hierarchy = old_report_hierarchy["report_hierarchy_json"] if old_report_hierarchy and "report_hierarchy_json" in old_report_hierarchy.keys() else "{}"
        elif not isinstance(report_hierarchy, str):
            report_hierarchy = json.dumps(report_hierarchy, ensure_ascii=False)
        if paper_print_settings is None:
            old_paper_json = old_settings["paper_print_settings_json"] if old_settings and "paper_print_settings_json" in old_settings.keys() else "{}"
            paper_print_settings = normalized_paper_print_settings(old_paper_json)
        else:
            paper_print_settings = normalized_paper_print_settings(paper_print_settings)
        paper_json = json.dumps(paper_print_settings, ensure_ascii=False)
        c.execute("DELETE FROM print_settings")
        c.execute("INSERT INTO print_settings(header_text, margin_top, margin_bottom, margin_right, margin_left, line_spacing, logo_base64, logo2_base64, logo3_base64, bg_base64, frame_base64, default_cert_title, default_cert_notes, trainee_prefix, trainee_title, trainee_profession, professions_list_json, cert_box_inset, cert_hierarchy_json, report_hierarchy_json, paper_print_settings_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (h_text, m_top, "auto", m_right, m_left, float(line_spacing), logo_data, logo2_data, logo3_data, bg_data, frame_data, def_title, def_notes, trainee_prefix, trainee_title, trainee_profession, json.dumps(professions_list, ensure_ascii=False), cert_box_inset, cert_hierarchy or "{}", report_hierarchy or "{}", paper_json))
        c.execute("UPDATE print_settings SET cert_trainee_extra=?, cert_facility_extra=?, cert_facility_section=? WHERE id=(SELECT MAX(id) FROM print_settings)", (cert_trainee_extra or "", cert_facility_extra or "", cert_facility_section or ""))

def hierarchy_ordered_unique(values):
    """Return unique non-empty hierarchy names in the order supplied by normalized hierarchy IDs.

    Callers must pass rows already ordered by the independent ID for that hierarchy level;
    this preserves 1..N order across dropdowns instead of sorting Arabic names alphabetically.
    """
    result = []
    seen = set()
    for value in values:
        name = str(value or "").strip()
        if name and name not in seen:
            seen.add(name)
            result.append(name)
    return result

def hierarchy_level_codes(rows):
    """Build independent display codes for each hierarchy level, scoped to its parent.

    Returns five maps: directorates, directorate sections, administrations, administration
    sections, and facilities. These are display codes only; actual database primary keys remain
    the relationship keys and must not be rewritten to match display numbering.
    """
    clean = []
    for row in rows:
        clean.append({k: str(row.get(k) or "").strip() for k in (
            "authority", "directorate_section", "administration", "administration_section", "facility_name")})
    authorities = hierarchy_ordered_unique(r["authority"] for r in clean)
    auth_codes = {name: i for i, name in enumerate(authorities, 1)}
    directorate_section_codes = {}
    admin_codes = {}
    administration_section_codes = {}
    facility_codes = {}
    for authority in authorities:
        sections = hierarchy_ordered_unique(r["directorate_section"] for r in clean if r["authority"] == authority)
        for code, section in enumerate(sections, 1):
            directorate_section_codes[(authority, section)] = code
        admins = hierarchy_ordered_unique(r["administration"] for r in clean if r["authority"] == authority)
        for code, admin in enumerate(admins, 1):
            admin_codes[(authority, admin)] = code
            admin_rows = [r for r in clean if r["authority"] == authority and r["administration"] == admin]
            admin_sections = hierarchy_ordered_unique(r["administration_section"] for r in admin_rows)
            for section_code, section in enumerate(admin_sections, 1):
                administration_section_codes[(authority, admin, section)] = section_code
            facilities = hierarchy_ordered_unique(r["facility_name"] for r in admin_rows)
            for facility_code, facility in enumerate(facilities, 1):
                facility_codes[(authority, admin, facility)] = facility_code
    return auth_codes, directorate_section_codes, admin_codes, administration_section_codes, facility_codes

@st.cache_data(ttl=30, show_spinner=False)
def _load_hierarchy_level_sort_maps():
    """Cache shared, non-user-specific hierarchy ordering maps to avoid five DB reads per rerun."""
    with db() as c:
        directors = {str(r["name"] or "").strip(): int(r["id"]) for r in c.execute("SELECT id,name FROM directorates ORDER BY id ASC").fetchall()}
        sections = {(str(r["parent"] or "").strip(), str(r["name"] or "").strip()): int(r["id"]) for r in c.execute("SELECT d.name AS parent, s.name, s.id FROM directorate_sections s JOIN directorates d ON d.id=s.directorate_id ORDER BY s.id ASC").fetchall()}
        admins = {(str(r["parent"] or "").strip(), str(r["name"] or "").strip()): int(r["id"]) for r in c.execute("SELECT d.name AS parent, a.name, a.id FROM departments a JOIN directorates d ON d.id=a.directorate_id ORDER BY a.id ASC").fetchall()}
        admin_sections = {(str(r["authority"] or "").strip(), str(r["parent"] or "").strip(), str(r["name"] or "").strip()): int(r["id"]) for r in c.execute("SELECT d.name AS authority, a.name AS parent, s.name, s.id FROM administration_sections s JOIN departments a ON a.id=s.department_id JOIN directorates d ON d.id=a.directorate_id ORDER BY s.id ASC").fetchall()}
        facilities = {(str(r["authority"] or "").strip(), str(r["parent"] or "").strip(), str(r["name"] or "").strip()): int(r["id"]) for r in c.execute("SELECT d.name AS authority, a.name AS parent, f.name, f.id FROM facilities f JOIN departments a ON a.id=f.department_id JOIN directorates d ON d.id=a.directorate_id ORDER BY f.id ASC").fetchall()}
    return directors, sections, admins, admin_sections, facilities


def _sort_hierarchy_paths_by_level_ids(rows):
    """Sort hierarchy paths using cached independent IDs for each normalized level."""
    if not rows:
        return rows
    try:
        directors, sections, admins, admin_sections, facilities = _load_hierarchy_level_sort_maps()
        def key(row):
            authority = str(row.get("authority") or "").strip()
            administration = str(row.get("administration") or "").strip()
            return (
                directors.get(authority, 10**12),
                sections.get((authority, str(row.get("directorate_section") or "").strip()), 10**12),
                admins.get((authority, administration), 10**12),
                admin_sections.get((authority, administration, str(row.get("administration_section") or "").strip()), 10**12),
                facilities.get((authority, administration, str(row.get("facility_name") or "").strip()), 10**12),
                int(row.get("id") or 0) if str(row.get("id") or "").isdigit() else 0,
            )
        return sorted(rows, key=key)
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        return rows

def profession_hierarchy_mappings(profession):
    """Return saved hierarchy scopes assigned to a profession."""
    if not str(profession or "").strip():
        return []
    try:
        with db() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM profession_hierarchy_links WHERE profession=? ORDER BY id", (str(profession).strip(),)
            ).fetchall()]
    except sqlite3.Error:
        return []


def filter_hierarchy_rows_for_profession(rows, profession):
    """Restrict registration choices to hierarchy nodes linked to the chosen profession.

    With no configured mappings, preserve the current manual hierarchy selection for
    backwards compatibility. Multiple mappings are combined as an OR of saved scopes.
    """
    mappings = profession_hierarchy_mappings(profession)
    if not mappings:
        return list(rows or []), []
    key_to_col = {
        "scope_authority": "authority",
        "scope_directorate_section": "directorate_section",
        "scope_administration": "administration",
        "scope_administration_section": "administration_section",
        "scope_facility": "facility_name",
    }
    allowed = []
    for row in rows or []:
        for mapping in mappings:
            if all(not str(mapping.get(key) or "").strip() or
                   str(row.get(col) or "").strip() == str(mapping.get(key) or "").strip()
                   for key, col in key_to_col.items()):
                allowed.append(row)
                break
    # Keep hierarchy order and avoid duplicate paths produced by multiple mappings.
    seen = set()
    unique = []
    for row in allowed:
        marker = tuple(str(row.get(k) or "").strip() for k in
                       ("authority", "directorate_section", "administration", "administration_section", "facility_name"))
        if marker not in seen:
            seen.add(marker)
            unique.append(row)
    return unique, mappings


def _profession_mapping_scope_from_row(row, level):
    """Create a scope ending at the selected hierarchy level."""
    levels = {
        "المديرية / الجهة": ("scope_authority", "authority"),
        "قسم المديرية": ("scope_directorate_section", "directorate_section"),
        "الإدارة": ("scope_administration", "administration"),
        "قسم الإدارة": ("scope_administration_section", "administration_section"),
        "المنشأة": ("scope_facility", "facility_name"),
    }
    order = ["المديرية / الجهة", "قسم المديرية", "الإدارة", "قسم الإدارة", "المنشأة"]
    if level not in levels:
        return {}
    upto = order.index(level)
    scope = {key: "" for key in ("scope_authority", "scope_directorate_section", "scope_administration", "scope_administration_section", "scope_facility")}
    for label in order[:upto + 1]:
        key, col = levels[label]
        val = str(row.get(col) or "").strip()
        if val:
            scope[key] = val
    return scope


@st.cache_data(ttl=180, show_spinner=False, max_entries=8)
def _load_hierarchical_data_rows(include_hidden):
    """Cache shared hierarchy source rows briefly; user-specific filtering stays uncached."""
    with db() as c:
        q = "SELECT * FROM hierarchical_facilities"
        if not include_hidden:
            q += " WHERE hidden = 0"
        q += " ORDER BY id ASC"
        return [dict(r) for r in c.execute(q).fetchall()]


def get_hierarchical_data(include_hidden=False):
    """Return only hierarchy nodes within the logged-in user's assigned scope,
    consistently ordered by each normalized hierarchy level's independent ID."""
    rows = _load_hierarchical_data_rows(bool(include_hidden))
    if not rows:
        return []

    if st.session_state.get("logged_in") and not is_owner():
        scope = st.session_state.get("user_hierarchy_scope") or {}
        if scope.get("scope_all") is True:
            return rows
        keys = ("scope_governorate", "scope_authority", "scope_directorate_section", "scope_center", "scope_administration", "scope_administration_section", "scope_facility")
        if not any(str(scope.get(k) or "").strip() for k in keys):
            return []
        if any(str(scope.get(k) or "").strip() for k in keys):


            mapping = (("scope_governorate", "governorate"), ("scope_authority", "authority"), ("scope_center", "center"), ("scope_administration", "administration"), ("scope_facility", "facility_name"))
            rows = [r for r in rows if all(not str(scope.get(sk) or "").strip() or str(r.get(col) or "").strip() == str(scope.get(sk) or "").strip() for sk, col in mapping)]
            directorate_section = str(scope.get("scope_directorate_section") or "").strip()
            if directorate_section:
                rows = [r for r in rows if str(r.get("directorate_section") or "").strip() == directorate_section]
            administration_section = str(scope.get("scope_administration_section") or "").strip()
            if administration_section:
                rows = [r for r in rows if str(r.get("administration_section") or "").strip() == administration_section]
    return _sort_hierarchy_paths_by_level_ids(rows)

def current_user_trainee_scope():
    """Return the authenticated user's enforced hierarchy scope. Empty scope is fail-closed unless explicitly marked all."""
    if not st.session_state.get("logged_in") or is_owner():
        return {}
    scope = st.session_state.get("user_hierarchy_scope") or {}
    if scope.get("scope_all") is True:
        return {"scope_all": True}
    keys = ("scope_governorate", "scope_authority", "scope_directorate_section", "scope_center", "scope_administration", "scope_administration_section", "scope_facility")
    vals = {k: str(scope.get(k) or "").strip() for k in keys}
    return vals if any(vals.values()) else {**vals, "_scope_denied": True}

def user_can_access_trainee_id(trainee_id, conn=None):
    """Server-side authorization check; unauthenticated access fails closed."""
    if not st.session_state.get("logged_in"):
        return False
    if is_owner():
        return True
    scope = current_user_trainee_scope()
    if scope.get("scope_all") is True:
        return True
    pred, args = hierarchy_filter_for_trainees(scope, "t")
    own_conn = conn is None
    if own_conn:
        ctx = db()
        conn = ctx.__enter__()
    try:
        row = conn.execute(f"SELECT 1 FROM trainees t WHERE t.id=? AND {pred} LIMIT 1", (int(trainee_id), *args)).fetchone()
        return row is not None
    finally:
        if own_conn:
            ctx.__exit__(None, None, None)

def enforce_trainee_scope_or_raise(trainee_id, conn=None):
    if not user_can_access_trainee_id(trainee_id, conn):
        raise PermissionError("خارج نطاق الهيكل الإداري المخصص لهذا المستخدم")

def enforce_session_access_or_raise(session_id, conn=None):
    """Authorize a session by admin hierarchy scope or the public trainee's own identity."""
    own_conn = conn is None
    if own_conn:
        ctx = db()
        conn = ctx.__enter__()
    try:
        row = conn.execute("SELECT trainee_id FROM exam_sessions WHERE id=?", (int(session_id),)).fetchone()
        if not row:
            raise PermissionError("جلسة الاختبار غير موجودة أو غير متاحة.")
        trainee_id = int(row["trainee_id"])
        if st.session_state.get("logged_in"):
            if not is_owner():
                enforce_trainee_scope_or_raise(trainee_id, conn)
        else:

            current_tid = st.session_state.get("trainee_id")
            if not current_tid or int(current_tid) != trainee_id:
                raise PermissionError("لا يمكنك الوصول إلى جلسة اختبار تخص متدربًا آخر.")
        return True
    finally:
        if own_conn:
            ctx.__exit__(None, None, None)

def effective_hierarchy_scope(requested):
    assigned = current_user_trainee_scope()
    if assigned.get("scope_all") is True:
        return requested
    if assigned.get("_scope_denied"):
        return {"_scope_denied": True}

    out = dict(assigned)
    for key, value in (requested or {}).items():
        if value and not out.get(key):
            out[key] = value
        elif value and out.get(key) and str(value) != str(out[key]):

            out[key] = "__NO_ACCESS__"
    return out

@st.cache_data(ttl=180, show_spinner=False, max_entries=8)
def _load_hierarchy_projection_source_rows(include_hidden):
    """Cache read-only hierarchy rows briefly; caller applies user-specific permissions."""
    with db() as c:
        hidden_clause = "" if include_hidden else "WHERE hidden=0"
        flag = 1 if include_hidden else 0
        raw = [dict(r) for r in c.execute(f"SELECT * FROM hierarchical_facilities {hidden_clause} ORDER BY id").fetchall()]
        directorates = [dict(r) for r in c.execute("SELECT * FROM directorates WHERE (?=1 OR hidden=0) ORDER BY id", (flag,)).fetchall()]
        dir_sections = [dict(r) for r in c.execute("SELECT * FROM directorate_sections WHERE (?=1 OR hidden=0) ORDER BY id", (flag,)).fetchall()]
        departments = [dict(r) for r in c.execute("SELECT * FROM departments WHERE (?=1 OR hidden=0) ORDER BY id", (flag,)).fetchall()]
        admin_sections = [dict(r) for r in c.execute("SELECT * FROM administration_sections WHERE (?=1 OR hidden=0) ORDER BY id", (flag,)).fetchall()]
        facilities = [dict(r) for r in c.execute("SELECT * FROM facilities WHERE (?=1 OR hidden=0) ORDER BY id", (flag,)).fetchall()]
        dept_links = [tuple(r) for r in c.execute("SELECT department_id,directorate_section_id FROM department_directorate_sections").fetchall()]
        facility_links = [tuple(r) for r in c.execute("SELECT facility_id,administration_section_id FROM facility_administration_sections").fetchall()]
    return raw, directorates, dir_sections, departments, admin_sections, facilities, dept_links, facility_links


def get_hierarchy_linked_projection_rows(include_hidden=False):
    """Build display-only hierarchy paths from normalized links, with a tiny per-session cache.

    The cache is deliberately session-local and keyed by the current user's scope, so
    hierarchy rows can never leak between users with different permissions. A 20-second
    TTL avoids rebuilding a large projection on repeated widget reruns while keeping
    edits reasonably fresh; the underlying source-row cache remains separately bounded.
    """
    _scope_for_cache = st.session_state.get("user_hierarchy_scope") or {}
    try:
        _scope_signature = json.dumps(_scope_for_cache, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        _scope_signature = str(_scope_for_cache)
    _projection_key = (
        bool(include_hidden),
        bool(st.session_state.get("logged_in")),
        str(st.session_state.get("username") or ""),
        str(st.session_state.get("role") or ""),
        _scope_signature,
    )
    _projection_cache = st.session_state.get("_hierarchy_projection_session_cache")
    if isinstance(_projection_cache, dict):
        _cached_at, _cached_key, _cached_rows = _projection_cache.get("value", (0.0, None, None))
        if (
            _cached_key == _projection_key
            and isinstance(_cached_rows, list)
            and time.monotonic() - float(_cached_at or 0.0) < 60
        ):
            return [dict(row) for row in _cached_rows]

    raw, directorates, dir_sections, departments, admin_sections, facilities, dept_links, facility_links = _load_hierarchy_projection_source_rows(bool(include_hidden))

    assigned = {}
    if st.session_state.get("logged_in") and not is_owner():
        assigned = st.session_state.get("user_hierarchy_scope") or {}
        if assigned.get("scope_all") is not True:
            if not any(str(assigned.get(k) or "").strip() for k in ("scope_authority","scope_directorate_section","scope_administration","scope_administration_section","scope_facility","scope_governorate","scope_center")):
                return []
            def parent_ok(authority, admin="", facility=""):
                for key, val in (("scope_authority",authority),("scope_administration",admin),("scope_facility",facility)):
                    want=str(assigned.get(key) or "").strip()
                    if want and want != str(val or "").strip(): return False
                return True
            allowed_authorities={str(r.get("authority") or "").strip() for r in raw if parent_ok(r.get("authority"),r.get("administration"),r.get("facility_name"))}
            directorates=[d for d in directorates if d["name"] in allowed_authorities]

    wanted_ds = str(assigned.get("scope_directorate_section") or "").strip()
    wanted_admin = str(assigned.get("scope_administration") or "").strip()
    wanted_as = str(assigned.get("scope_administration_section") or "").strip()
    wanted_fac = str(assigned.get("scope_facility") or "").strip()
    if wanted_ds: dir_sections = [x for x in dir_sections if str(x.get("name") or "").strip() == wanted_ds]
    if wanted_admin: departments = [x for x in departments if str(x.get("name") or "").strip() == wanted_admin]
    if wanted_as: admin_sections = [x for x in admin_sections if str(x.get("name") or "").strip() == wanted_as]
    if wanted_fac: facilities = [x for x in facilities if str(x.get("name") or "").strip() == wanted_fac]
    sections_by_dir={d["id"]:[] for d in directorates}
    for x in dir_sections:
        if x["directorate_id"] in sections_by_dir: sections_by_dir[x["directorate_id"]].append(x)
    depts_by_dir={d["id"]:[] for d in directorates}
    for x in departments:
        if x["directorate_id"] in depts_by_dir: depts_by_dir[x["directorate_id"]].append(x)
    # كل أقسام المديرية تعرض جميع الإدارات التابعة للمديرية نفسها؛ لا تعتمد
    # الواجهات على اختيار يدوي قد يؤدي إلى اختلاف القوائم أو خلط الإدارات.
    dept_section_ids={}
    section_ids_by_directorate={}
    for section in dir_sections:
        section_ids_by_directorate.setdefault(section["directorate_id"], set()).add(section["id"])
    for department in departments:
        dept_section_ids[department["id"]] = set(section_ids_by_directorate.get(department["directorate_id"], set()))
    admin_sections_by_dept={d["id"]:[] for d in departments}
    for x in admin_sections:
        if x["department_id"] in admin_sections_by_dept: admin_sections_by_dept[x["department_id"]].append(x)
    # كل أقسام الإدارة الواحدة تعرض نفس منشآت الإدارة، بينما تظل منشآت
    # كل إدارة منفصلة عن منشآت الإدارات الأخرى.
    facility_section_ids={}
    section_ids_by_department={}
    for section in admin_sections:
        section_ids_by_department.setdefault(section["department_id"], set()).add(section["id"])
    facilities_by_admin_section = {section["id"]: [] for section in admin_sections}
    for facility in facilities:
        linked_section_ids = section_ids_by_department.get(facility["department_id"], set())
        facility_section_ids[facility["id"]] = set(linked_section_ids)
        for section_id in linked_section_ids:
            facilities_by_admin_section.setdefault(section_id, []).append(facility)
    facilities_by_dept={d["id"]:[] for d in departments}
    for x in facilities:
        if x["department_id"] in facilities_by_dept: facilities_by_dept[x["department_id"]].append(x)
    result=[]
    for d in directorates:
        auth=d["name"]
        base={"id":None,"governorate":"","authority":auth,"center":"","administration":"","facility_name":"","directorate_section":"","administration_section":"","hidden":d.get("hidden",0),"created_at":d.get("created_at","")}
        result.append(dict(base))
        # Shared-list rule: every directorate section exposes every administration under
        # that directorate; every administration section exposes every facility under its
        # administration. Storage remains normalized, with no duplicated entity records.
        sections = sections_by_dir.get(d["id"], [])
        for ds in sections:
            ds_name = ds["name"]
            section_row = dict(base)
            section_row.update(directorate_section=ds_name, id=f"ds:{ds['id']}", hidden=ds.get("hidden", 0))
            result.append(section_row)
            for dep in depts_by_dir.get(d["id"], []):
                if ds["id"] not in dept_section_ids.get(dep["id"], set()):
                    continue
                admin_base = dict(base)
                admin_base.update(administration=dep["name"], directorate_section=ds_name,
                                  id=f"dep:{dep['id']}", hidden=dep.get("hidden", 0))
                result.append(admin_base)
                department_admin_sections = admin_sections_by_dept.get(dep["id"], [])
                for asec in department_admin_sections:
                    as_name = asec["name"]
                    as_row = dict(admin_base)
                    as_row.update(administration_section=as_name, id=f"as:{asec['id']}", hidden=asec.get("hidden", 0))
                    result.append(as_row)
                    # Resolve facilities through the selected administration section only;
                    # a shared facility may be linked to sections under multiple administrations.
                    for fac in facilities_by_admin_section.get(asec["id"], []):
                        fac_row = dict(as_row)
                        fac_row.update(facility_name=fac["name"], id=f"fac:{fac['id']}", hidden=fac.get("hidden", 0))
                        result.append(fac_row)
                if not department_admin_sections:
                    # دعم الإدارات التي لم يُنشأ لها قسم إدارة: تظل المنشآت المرتبطة
                    # مباشرةً بالإدارة قابلة للاختيار والتسجيل لأول مرة.
                    for fac in facilities_by_dept.get(dep["id"], []):
                        fac_row = dict(admin_base)
                        fac_row.update(facility_name=fac["name"], id=f"fac:{fac['id']}", hidden=fac.get("hidden", 0))
                        result.append(fac_row)

    # Deliberately do not append unlinked legacy rows here. They remain visible in the
    # hierarchy maintenance screen so an administrator can repair their missing parent links,
    # but are not selectable by downstream workflows until the chain is valid.
    st.session_state["_hierarchy_projection_session_cache"] = {
        "value": (time.monotonic(), _projection_key, [dict(row) for row in result])
    }
    return result

def parent_ok_for_projection(raw_rows, authority, administration):
    return any(str(r.get("authority") or "").strip()==str(authority or "").strip() and str(r.get("administration") or "").strip()==str(administration or "").strip() for r in raw_rows)

def hierarchy_scope_widget(label="الهيكل الإداري المستهدف:", key="hier_scope", max_level=None):
    """Select a target through a validated, mandatory parent-to-child path."""
    rows = get_hierarchy_linked_projection_rows(include_hidden=False)
    scope = {"scope_governorate":"", "scope_authority":"", "scope_center":"", "scope_administration":"", "scope_facility":"", "scope_directorate_section":"", "scope_administration_section":""}
    # Do not implicitly expose all hierarchy data on first render. The user must
    # explicitly choose a scope before downstream fields and tables can populate.
    levels = ["— اختر الهيكل الإداري أولًا —", "كل الهيكل الإداري", "المديرية / الجهة", "قسم داخل المديرية", "الإدارة", "قسم داخل الإدارة", "المنشأة"]
    if max_level in levels:
        levels = levels[:levels.index(max_level) + 1]
    selected_level = st.selectbox(label, levels, key=f"{key}_level")
    # Preserve the exact stopping level so downstream screens (such as user
    # creation) can use professions linked to that level, without requiring
    # selection all the way down to a facility.
    _scope_level_by_label = {
        "كل الهيكل الإداري": "all",
        "المديرية / الجهة": "scope_authority",
        "قسم داخل المديرية": "scope_directorate_section",
        "الإدارة": "scope_administration",
        "قسم داخل الإدارة": "scope_administration_section",
        "المنشأة": "scope_facility",
    }
    if selected_level == "— اختر الهيكل الإداري أولًا —":
        st.caption("ستظل الحقول والجداول فارغة حتى تحدد نطاق الهيكل الإداري.")
        denied = {**scope, "_scope_denied": True}
        st.session_state["_last_hierarchy_scope"] = dict(denied)
        return denied
    scope["_scope_level"] = _scope_level_by_label.get(selected_level, "")
    if selected_level == "كل الهيكل الإداري":
        assigned_scope = current_user_trainee_scope()
        if assigned_scope.get("_scope_denied"):
            scope = {"_scope_denied": True}
        elif assigned_scope.get("scope_all") is True:
            scope = {"scope_all": True}
        elif any(str(v or "").strip() for k, v in assigned_scope.items() if k.startswith("scope_")):
            # A scoped user choosing "all" means all records within their own grant.
            scope = dict(assigned_scope)
        else:
            scope = {"scope_all": True}
        st.session_state["_last_hierarchy_scope"] = dict(scope)
        return scope

    authority_values = hierarchy_ordered_unique(r.get("authority") for r in rows if r.get("authority"))
    if not authority_values:
        st.warning("لا توجد مسارات إدارية مكتملة للاختيار. راجع ربط الإدارات بأقسام المديرية والمنشآت بأقسام الإدارة من صفحة الهيكل الإداري.")
        denied = effective_hierarchy_scope({"_scope_denied": True})
        st.session_state["_last_hierarchy_scope"] = dict(denied)
        return denied
    authority = st.selectbox("المديرية / الجهة", authority_values, key=f"{key}_authority")
    scope["scope_authority"] = authority
    directorate_rows = [r for r in rows if str(r.get("authority") or "").strip() == authority]
    if selected_level == "المديرية / الجهة":
        scope = effective_hierarchy_scope(scope)
        st.session_state["_last_hierarchy_scope"] = dict(scope)
        return scope

    directorate_sections = hierarchy_ordered_unique(r.get("directorate_section") for r in directorate_rows if r.get("directorate_section"))
    if not directorate_sections:
        st.warning("لا توجد أقسام مديرية مرتبطة بهذه المديرية. أضف قسمًا واربط الإدارات التابعة به أولًا.")
        denied = effective_hierarchy_scope({"_scope_denied": True})
        st.session_state["_last_hierarchy_scope"] = dict(denied)
        return denied
    directorate_section = st.selectbox("قسم المديرية", directorate_sections, key=f"{key}_directorate_section")
    scope["scope_directorate_section"] = directorate_section
    section_rows = [r for r in directorate_rows if str(r.get("directorate_section") or "").strip() == directorate_section]
    if selected_level == "قسم داخل المديرية":
        scope = effective_hierarchy_scope(scope)
        st.session_state["_last_hierarchy_scope"] = dict(scope)
        return scope

    admin_values = hierarchy_ordered_unique(r.get("administration") for r in section_rows if r.get("administration"))
    if not admin_values:
        st.warning("لا توجد إدارات مرتبطة بقسم المديرية المختار.")
        denied = effective_hierarchy_scope({"_scope_denied": True})
        st.session_state["_last_hierarchy_scope"] = dict(denied)
        return denied
    administration = st.selectbox("الإدارة", admin_values, key=f"{key}_administration")
    scope["scope_administration"] = administration
    admin_rows = [r for r in section_rows if str(r.get("administration") or "").strip() == administration]
    if selected_level == "الإدارة":
        scope = effective_hierarchy_scope(scope)
        st.session_state["_last_hierarchy_scope"] = dict(scope)
        return scope

    admin_sections = hierarchy_ordered_unique(r.get("administration_section") for r in admin_rows if r.get("administration_section"))
    if not admin_sections:
        st.warning("لا توجد أقسام إدارة مرتبطة بالإدارة المختارة. أضف قسمًا واربط المنشآت التابعة به أولًا.")
        denied = effective_hierarchy_scope({"_scope_denied": True})
        st.session_state["_last_hierarchy_scope"] = dict(denied)
        return denied
    administration_section = st.selectbox("قسم الإدارة", admin_sections, key=f"{key}_administration_section")
    scope["scope_administration_section"] = administration_section
    admin_section_rows = [r for r in admin_rows if str(r.get("administration_section") or "").strip() == administration_section]
    if selected_level == "قسم داخل الإدارة":
        scope = effective_hierarchy_scope(scope)
        st.session_state["_last_hierarchy_scope"] = dict(scope)
        return scope

    facility_values = hierarchy_ordered_unique(r.get("facility_name") for r in admin_section_rows if r.get("facility_name"))
    if not facility_values:
        st.warning("لا توجد منشآت مرتبطة بقسم الإدارة المختار.")
        denied = effective_hierarchy_scope({"_scope_denied": True})
        st.session_state["_last_hierarchy_scope"] = dict(denied)
        return denied
    scope["scope_facility"] = st.selectbox("المنشأة / وحدة الأمراض المتوطنة", facility_values, key=f"{key}_facility")
    scope = effective_hierarchy_scope(scope)
    st.session_state["_last_hierarchy_scope"] = dict(scope)
    return scope

def hierarchy_scope_sql(alias, scope):
    if (scope or {}).get("_scope_denied") or any(str(v) == "__NO_ACCESS__" for v in (scope or {}).values()):
        return "0=1", []
    if (scope or {}).get("scope_all") is True:
        return "1=1", []
    conditions, args = [], []


    mapping = [("scope_governorate","governorate"),("scope_authority","authority"),("scope_center","center"),("scope_administration","administration"),("scope_facility","facility_name")]
    scoped = False
    for scope_key, col in mapping:
        val = str(scope.get(scope_key) or "").strip()
        if val:
            scoped = True
            conditions.append(f"{alias}.{col}=?")
            args.append(val)
    for scope_key, col in (("scope_directorate_section", "directorate_section"), ("scope_administration_section", "administration_section")):
        val = str(scope.get(scope_key) or "").strip()
        if val:
            scoped = True
            conditions.append(f"COALESCE({alias}.{col},'')=?")
            args.append(val)
    if scoped:
        conditions.insert(0, f"COALESCE({alias}.hidden,0)=0")
    # Empty scope is not an implicit request for all records; fail closed until
    # the caller explicitly selects a hierarchy or the whole hierarchy.
    return (" AND ".join(conditions) if conditions else "0=1"), args

def trainee_hierarchy_scope_sql(scope):
    """Filter trainees by exact hierarchy path components; avoids partial-name matches."""
    return hierarchy_filter_for_trainees(scope, trainee_alias="t")


def template_scope_text(row):
    parts = [row.get("scope_authority"), row.get("scope_directorate_section"), row.get("scope_administration"), row.get("scope_administration_section"), row.get("scope_facility")]
    parts = [str(x).strip() for x in parts if str(x or "").strip()]
    profession_value = str(row.get("profession") or "").strip()
    label = "كل الهيكل الإداري" if not parts else " ← ".join(parts)
    # A blank hierarchy path does not mean every profession is eligible. Show the
    # template's profession restriction explicitly so the admin UI is not misleading.
    if profession_value:
        label += f" | المهنة: {professions_display(profession_value)}"
    try:
        extra_scopes = get_template_scopes(row.get("id")) if row.get("id") else []
        if extra_scopes:
            label += f" (+{len(extra_scopes)} أماكن إضافية)"
    except Exception:
        pass
    return label

def _logo_scope_values(scope):
    scope = dict(scope or {})
    keys = ("scope_governorate", "scope_authority", "scope_center", "scope_directorate_section", "scope_administration", "scope_administration_section", "scope_facility")
    aliases = {"scope_governorate": ("scope_governorate", "governorate"), "scope_authority": ("scope_authority", "authority"), "scope_center": ("scope_center", "center"), "scope_directorate_section": ("scope_directorate_section", "directorate_section"), "scope_administration": ("scope_administration", "administration"), "scope_administration_section": ("scope_administration_section", "administration_section"), "scope_facility": ("scope_facility", "facility_name", "facility")}
    out = {}
    for k in keys:
        out[k] = next((str(scope.get(a) or "").strip() for a in aliases[k] if str(scope.get(a) or "").strip()), "")
    return out

def _logo_scope_key(scope):
    return json.dumps(_logo_scope_values(scope), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _print_image_src(value):
    """Normalize uploaded image values to a clean data URI suitable for print HTML."""
    raw = str(value or "").strip().strip('"\'')
    if not raw:
        return ""
    if raw.startswith(("https://", "http://", "file:")):
        return raw
    if raw.startswith("data:") and "," in raw:
        header, payload = raw.split(",", 1)
        if ";base64" not in header.lower():
            return raw
        compact_payload = "".join(payload.split())
        try:
            decoded = base64.b64decode(compact_payload, validate=False)
        except Exception:
            return ""
        mime = header[5:].split(";", 1)[0].lower() or "image/png"
        if decoded.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif decoded.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif decoded[:6] in (b"GIF87a", b"GIF89a"):
            mime = "image/gif"
        elif decoded[:4] == b"RIFF" and decoded[8:12] == b"WEBP":
            mime = "image/webp"
        elif decoded.lstrip().startswith((b"<svg", b"<?xml")):
            mime = "image/svg+xml"
        if not decoded:
            return ""
        return f"data:{mime};base64,{base64.b64encode(decoded).decode('ascii')}"
    compact = "".join(raw.split())
    if compact.startswith("<svg") or compact.startswith("<?xml"):
        return "data:image/svg+xml;base64," + base64.b64encode(compact.encode("utf-8")).decode("ascii")
    try:
        decoded = base64.b64decode(compact, validate=False)
        if not decoded:
            return ""
        if decoded.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif decoded.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif decoded[:6] in (b"GIF87a", b"GIF89a"):
            mime = "image/gif"
        elif decoded[:4] == b"RIFF" and decoded[8:12] == b"WEBP":
            mime = "image/webp"
        elif decoded.lstrip().startswith((b"<svg", b"<?xml")):
            mime = "image/svg+xml"
        else:
            mime = "image/png"
        return f"data:{mime};base64,{base64.b64encode(decoded).decode('ascii')}"
    except Exception:
        return ""


@st.cache_data(ttl=3600, show_spinner=False, max_entries=4)
def _cached_hierarchy_print_logos(_database_url):
    """Cache administrative print logos; explicit writes invalidate this cache."""
    with db() as conn:
        rows = conn.execute(
            "SELECT scope_key, scope_json, logo1_base64, logo2_base64, logo3_base64 "
            "FROM hierarchy_print_logos"
        ).fetchall()
    return [dict(row) for row in rows]


def get_hierarchy_print_logos(scope):
    """Return logos for the selected administrative path, preferring the closest matching level."""
    values = _logo_scope_values(scope)

    def _norm(value):
        # Avoid false mismatches caused by whitespace differences in saved paths.
        return " ".join(str(value or "").replace("ـ", "").split()).strip()

    # Complete omitted ancestors from the normalized hierarchy projection.
    # Match the deepest explicitly selected node first, then validate all other
    # supplied levels to prevent similarly named nodes in other branches.
    try:
        if any(values.values()):
            hierarchy_rows = get_hierarchical_data(include_hidden=True)
            hierarchy_aliases = {
                "scope_governorate": "governorate", "scope_authority": "authority",
                "scope_center": "center", "scope_directorate_section": "directorate_section",
                "scope_administration": "administration",
                "scope_administration_section": "administration_section", "scope_facility": "facility_name",
            }
            supplied = [(k, _norm(v)) for k, v in values.items() if _norm(v)]
            matches = []
            for item in hierarchy_rows:
                row_values = {k: _norm(item.get(col)) for k, col in hierarchy_aliases.items()}
                if supplied and all(row_values.get(k, "") == v for k, v in supplied):
                    populated_count = sum(bool(v) for v in row_values.values())
                    matches.append((populated_count, row_values))
            if matches:
                matches.sort(key=lambda x: x[0], reverse=True)
                for key, value in matches[0][1].items():
                    if not _norm(values.get(key)) and value:
                        values[key] = value
    except Exception:
        pass

    # The most specific saved logo scope that is an ancestor/equal of the
    # selected scope wins. A saved descendant must not override a parent scope.
    level_order = (
        "scope_governorate", "scope_authority", "scope_center",
        "scope_directorate_section", "scope_administration",
        "scope_administration_section", "scope_facility",
    )
    selected_levels = [i for i, key in enumerate(level_order) if _norm(values.get(key))]
    selected_depth = max(selected_levels) if selected_levels else -1
    try:
        rows = _cached_hierarchy_print_logos(_supabase_db_url() or "sqlite")
        best = None
        best_score = -1
        for row in rows:
            try:
                saved_scope = json.loads(row["scope_json"] or "{}")
                saved_values = _logo_scope_values(saved_scope)
            except Exception:
                saved_values = {}
            populated = {k: _norm(v) for k, v in saved_values.items() if _norm(v)}
            if not populated:
                continue
            saved_depths = [level_order.index(k) for k in populated if k in level_order]
            if not saved_depths:
                continue
            # If the saved scope is deeper than the selected target, it belongs
            # to a child and must not be applied to its parent.
            if max(saved_depths) > selected_depth:
                continue
            # Every saved level must agree with the selected administrative path.
            if any(not _norm(values.get(k)) or _norm(values.get(k)) != v for k, v in populated.items()):
                continue
            score = len(populated)
            candidate = [row["logo1_base64"] or "", row["logo2_base64"] or "", row["logo3_base64"] or ""]
            if score > best_score and any(candidate):
                best, best_score = candidate, score
        if best is not None:
            return best
    except Exception:
        pass

    sett = get_print_settings()
    return [sett.get("logo_base64", "") or "", sett.get("logo2_base64", "") or "", sett.get("logo3_base64", "") or ""]

def save_hierarchy_print_logos(scope, logos):
    values = _logo_scope_values(scope)
    if not any(values.values()):
        raise ValueError("اختر مستوى إداريًا محددًا قبل حفظ الشعارات.")
    with db() as conn:
        conn.execute("""INSERT INTO hierarchy_print_logos(scope_key,scope_json,logo1_base64,logo2_base64,logo3_base64,updated_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(scope_key) DO UPDATE SET scope_json=excluded.scope_json,logo1_base64=excluded.logo1_base64,logo2_base64=excluded.logo2_base64,logo3_base64=excluded.logo3_base64,updated_at=excluded.updated_at""",
            (_logo_scope_key(values), json.dumps(values, ensure_ascii=False), *(logos + [""]*3)[:3], datetime.now(CAIRO_TZ).isoformat()))
    _cached_hierarchy_print_logos.clear()

def hierarchy_header_html(scope=None, facility_value=None):
    """Render the selected hierarchy's parent path in the top margin and its last selected level as target."""
    scope = dict(scope or {})
    if facility_value and not any(str(scope.get(k) or "").strip() for k in ("scope_facility", "facility_name")):
        scope["scope_facility"] = facility_value

    # Keep levels in parent-to-child order. The deepest populated level is the target;
    # only its ancestors belong in the top administrative margin.
    fields = [
        (("scope_authority", "authority"), "المديرية / الهيئة"),
        (("scope_directorate_section", "directorate_section"), "القسم بالمديرية"),
        (("scope_administration", "administration"), "الإدارة"),
        (("scope_administration_section", "administration_section"), "القسم بالإدارة"),
        (("scope_facility", "facility_name", "facility"), "المنشأة"),
    ]

    def selected_levels(source):
        result = []
        for keys, label in fields:
            value = next((str(source.get(k) or "").strip() for k in keys if str(source.get(k) or "").strip()), "")
            if value and (not result or result[-1][1] != value):
                result.append((label, value))
        return result

    selected = selected_levels(scope)
    if not selected:
        try:
            saved = get_print_settings().get("report_hierarchy_json", "{}")
            saved = json.loads(saved or "{}") if isinstance(saved, str) else (saved or {})
            if isinstance(saved, dict):
                selected = selected_levels(saved)
        except Exception:
            pass

    header_levels = selected[:-1] if selected else []
    target_level = selected[-1] if selected else None
    # In the top print margin, show the selected administrative names only;
    # omit explanatory level labels such as "المديرية / الهيئة:" or "الجهة المستهدفة:".
    hierarchy_html = "".join(
        f'<div class="print-hierarchy-line">{esc(value)}</div>'
        for _label, value in header_levels
    )
    # The top-margin header contains ancestor names only. The deepest selected
    # level is rendered separately beneath the document title where appropriate.
    logos = get_hierarchy_print_logos(scope)
    logo_html = "".join(
        f'<img src="{esc(_print_image_src(logo))}" alt="الشعار {i}" loading="eager" decoding="sync" style="width:13mm;height:13mm;max-width:13mm;object-fit:contain;display:block;visibility:visible;opacity:1;-webkit-print-color-adjust:exact;print-color-adjust:exact;" />'
        for i, logo in enumerate(logos, 1) if _print_image_src(logo)
    )
    return (f'<div class="print-admin-header" dir="ltr"><div class="print-admin-logos">{logo_html}</div><div class="print-admin-hierarchy" dir="rtl">{hierarchy_html}</div></div>' if (selected or logo_html) else "")


def hierarchy_target_html(scope=None, fallback_to_saved=False):
    """Render only the deepest selected hierarchy name as a target line, outside the top margin."""
    source = dict(scope or {})
    fields = (
        ("scope_authority", "authority"),
        ("scope_directorate_section", "directorate_section"),
        ("scope_administration", "administration"),
        ("scope_administration_section", "administration_section"),
        ("scope_facility", "facility_name", "facility"),
    )
    selected = ""
    for aliases in fields:
        value = next((str(source.get(key) or "").strip() for key in aliases if str(source.get(key) or "").strip()), "")
        if value:
            selected = workplace_last_level(value)
    if not selected and fallback_to_saved:
        try:
            saved = get_print_settings().get("report_hierarchy_json", "{}")
            saved = json.loads(saved or "{}") if isinstance(saved, str) else (saved or {})
            if isinstance(saved, dict):
                return hierarchy_target_html(saved, fallback_to_saved=False)
        except Exception:
            pass
    return f'<div class="print-target-line">{esc(selected)}</div>' if selected else ""

def certificate_target_level_value(scope=None, facility_value=None):
    """Return only the deepest selected administrative level for display below a certificate recipient."""
    source = dict(scope or {})
    keys = (
        ("scope_authority", "authority"),
        ("scope_directorate_section", "directorate_section"),
        ("scope_administration", "administration"),
        ("scope_administration_section", "administration_section"),
        ("scope_facility", "facility_name", "facility"),
    )
    selected = ""
    for aliases in keys:
        value = next((str(source.get(key) or "").strip() for key in aliases if str(source.get(key) or "").strip()), "")
        if value:
            selected = value
    if selected:
        return selected
    # Legacy trainee records may store the whole hierarchy path in t.facility.
    raw = str(facility_value or "").strip()
    if not raw:
        return ""
    parts = [part.strip() for part in re.split(r"\s*(?:→|➜|»|>|\||/|\\|؛|;|\n)\s*", raw) if part.strip()]
    # Remove common level labels when old data stores labels and values together.
    leaf = parts[-1] if parts else raw
    leaf = re.sub(r"^(?:المديرية\s*/\s*الهيئة|المديرية|القسم بالمديرية|الإدارة|القسم بالإدارة|المنشأة)\s*[:：-]\s*", "", leaf).strip()
    return leaf or raw


def certificate_hierarchy_header_html(scope=None, facility_value=None):
    """Certificate-specific header: ancestor levels stacked without labels; facility is shown below the name/title."""
    source = dict(scope or {})
    fields = [
        (("scope_authority", "authority"), "المديرية / الهيئة"),
        (("scope_directorate_section", "directorate_section"), "القسم بالمديرية"),
        (("scope_administration", "administration"), "الإدارة"),
        (("scope_administration_section", "administration_section"), "القسم بالإدارة"),
        (("scope_facility", "facility_name", "facility"), "المنشأة"),
    ]
    selected = []
    for keys, label in fields:
        value = next((str(source.get(k) or "").strip() for k in keys if str(source.get(k) or "").strip()), "")
        if value and (not selected or selected[-1][1] != value):
            selected.append((label, value))
    # The deepest selected level always belongs below the recipient/title;
    # only its ancestors are rendered in the upper margin.
    if selected:
        header_levels = selected[:-1]
    else:
        header_levels = []
    hierarchy_html = "".join(
        f'<div class="cert-hierarchy-line">{esc(value)}</div>' for _label, value in header_levels
    )
    # Certificate logos are rendered once by the dedicated certificate-logo block.
    # Keep only the hierarchy values in this block to avoid duplicate logos.
    return f'<div class="cert-admin-hierarchy" dir="rtl">{hierarchy_html}</div>' if hierarchy_html else ""


def hierarchy_margin_html(scope=None):
    """Compatibility alias for the administrative header in the top print area."""
    return hierarchy_header_html(scope)

def current_hierarchy_header():
    """Return the selected hierarchy header for the current printable document."""
    return hierarchy_header_html(st.session_state.get("_last_hierarchy_scope", {}))

def template_matches_scope(template_row, scope):
    """True when an exam template applies to at least one facility inside the chosen plan scope."""
    t = dict(template_row) if not isinstance(template_row, dict) else template_row
    t_scope = {"scope_authority": t.get("scope_authority") or "", "scope_administration": t.get("scope_administration") or "", "scope_facility": t.get("scope_facility") or ""}
    if not any(str(v).strip() for v in t_scope.values()):
        return True
    scope = dict(scope or {})
    rows = get_hierarchical_data(include_hidden=False)
    for item in rows:
        if scope.get("scope_authority") and item.get("authority") != scope.get("scope_authority"):
            continue
        if scope.get("scope_administration") and item.get("administration") != scope.get("scope_administration"):
            continue
        if scope.get("scope_facility") and item.get("facility_name") != scope.get("scope_facility"):
            continue
        if t_scope["scope_authority"] and item.get("authority") != t_scope["scope_authority"]:
            continue
        if t_scope["scope_administration"] and item.get("administration") != t_scope["scope_administration"]:
            continue
        if t_scope["scope_facility"] and item.get("facility_name") != t_scope["scope_facility"]:
            continue
        return True
    return False

def parse_professions(value):
    """Read legacy single-profession values or the newer JSON list of professions."""
    raw = str(value or "").strip()
    if not raw or normalize_text(raw) in {normalize_text("كل الوظائف"), normalize_text("جميع الوظائف")}:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return [raw]

def professions_display(value):
    items = parse_professions(value)
    return "، ".join(items) if items else "كل الوظائف"

def template_matches_profession(template_row, trainee_profession):
    """Blank profession means all professions; JSON lists and legacy single values are supported."""
    t = dict(template_row) if not isinstance(template_row, dict) else template_row
    # Use the same Arabic-aware normalization used by schedule/hierarchy matching.
    # This matters for common variants such as "فني" vs "فنى"; otherwise a valid
    # scheduled template can be rejected even though its profession is equivalent.
    required = {normalize_hierarchy_text(x) for x in parse_professions(t.get("profession") or "")}
    actual = normalize_hierarchy_text(trainee_profession or "")
    return not required or actual in required

@st.cache_data(ttl=120, show_spinner=False, max_entries=8)
def _cached_visible_hierarchy_rows(database_url):
    """Reuse shared hierarchy rows briefly; avoid downloading the full hierarchy on every portal rerun."""
    with db() as c:
        rows = c.execute(
            "SELECT * FROM hierarchical_facilities WHERE COALESCE(hidden,0)=0 ORDER BY id DESC"
        ).fetchall()
    return [dict(row) for row in rows]


@st.cache_data(ttl=60, show_spinner=False, max_entries=64)
def _cached_active_schedule_rows(database_url, template_id):
    """Cache active schedule rows briefly; date-window checks still use the current time."""
    with db() as c:
        rows = c.execute(
            "SELECT * FROM exam_schedules WHERE template_id=? AND active=1 ORDER BY id DESC",
            (int(template_id),),
        ).fetchall()
    return [dict(row) for row in rows]


@st.cache_data(ttl=30, show_spinner=False, max_entries=256)
def get_schedule_for_trainee(trainee_id, template_id, exam_stage=None):
    """Return the most-specific active schedule for a trainee/template/stage pair."""
    with db() as c:
        trainee = c.execute("SELECT facility, profession FROM trainees WHERE id=? AND hidden=0", (int(trainee_id),)).fetchone()
        if not trainee:
            return None






        # Do not stop at exact facility-name rows: some databases contain shared or
        # partial hierarchy rows with the same label but without all parent levels.
        # Collect every row that can represent this trainee's saved hierarchy path.
        all_facilities = _cached_visible_hierarchy_rows(_supabase_db_url())
        facility_candidates = [candidate for candidate in all_facilities if trainee_matches_hierarchy(trainee["facility"], candidate)]
        exact_facilities = [candidate for candidate in all_facilities if str(candidate["facility_name"] or "").strip() == str(trainee["facility"] or "").strip()]
        for candidate in exact_facilities:
            if candidate not in facility_candidates:
                facility_candidates.append(candidate)
        if not facility_candidates:
            return None
        rows = _cached_active_schedule_rows(_supabase_db_url(), int(template_id))
        keys = [("scope_governorate", "governorate"), ("scope_authority", "authority"), ("scope_directorate_section", "directorate_section"), ("scope_center", "center"), ("scope_administration", "administration"), ("scope_administration_section", "administration_section"), ("scope_facility", "facility_name")]
        matches = []
        wanted_stage = str(exam_stage or "").strip()
        current_time = now_cairo().astimezone(CAIRO_TZ)
        for row in rows:
            d = dict(row)
            row_stage = str(d.get("stage") or "").strip()
            # A single schedule for a "before and after training (same model)"
            # template must serve either selected attempt stage. Older schedule
            # rows may store the template's combined stage rather than the attempt stage.
            combined_stage_values = {
                normalize_text("قبل وبعد التدريب (نفس النموذج)"),
                normalize_text("قبل وبعد التدريب"),
                normalize_text("قبل وبعد التدريب بنفس النموذج"),
                normalize_text("نفس النموذج قبل وبعد التدريب"),
            }
            if wanted_stage and row_stage:
                if normalize_text(row_stage) != normalize_text(wanted_stage) and normalize_text(row_stage) not in combined_stage_values:
                    continue
            required_professions = {normalize_hierarchy_text(x) for x in parse_professions(d.get("profession") or "")}
            if required_professions and normalize_hierarchy_text(trainee["profession"] or "") not in required_professions:
                continue
            schedule_scope = {sk: str(d.get(sk) or "").strip() for sk, _ in keys}
            if not any(hierarchy_row_matches_scope(candidate, schedule_scope, allow_shared_section_rows=True) for candidate in facility_candidates):
                continue
            specificity = sum(bool((d.get(sk) or "").strip()) for sk, _ in keys)
            try:
                start_dt = datetime.fromisoformat(str(d.get("start_time") or ""))
                end_dt = datetime.fromisoformat(str(d.get("end_time") or ""))
                start_dt = start_dt.replace(tzinfo=CAIRO_TZ) if start_dt.tzinfo is None else start_dt.astimezone(CAIRO_TZ)
                end_dt = end_dt.replace(tzinfo=CAIRO_TZ) if end_dt.tzinfo is None else end_dt.astimezone(CAIRO_TZ)
                is_open = start_dt <= current_time <= end_dt
                is_future = current_time < start_dt
                start_stamp = start_dt.timestamp()
            except (TypeError, ValueError, OverflowError):
                is_open, is_future, start_stamp = False, False, float("inf")
            # With no requested stage (the portal's availability check), prefer an
            # actually-open schedule, then the next upcoming schedule. When a stage
            # is supplied by start_session, retain specificity as the primary rule.
            matches.append({"specificity": specificity, "row": d, "open": is_open,
                            "future": is_future, "start_stamp": start_stamp,
                            "id": int(d.get("id") or 0)})
        if not matches:
            return None

        # Apply the same time-window rule whether the caller is checking general
        # availability or a specific exam stage. Expired schedules must never be
        # returned just because their hierarchy/profession/stage matches.
        open_matches = [m for m in matches if m["open"]]
        if open_matches:
            return max(open_matches, key=lambda m: (m["specificity"], m["id"]))["row"]

        future_matches = [m for m in matches if m["future"]]
        if future_matches:
            return min(
                future_matches,
                key=lambda m: (m["start_stamp"], -m["specificity"], -m["id"]),
            )["row"]

        return None


def template_matches_trainee_hierarchy(template_row, trainee_id):
    """Strictly verify a template's saved hierarchy scope against one trainee path."""
    t = dict(template_row) if not isinstance(template_row, dict) else template_row
    scope = {
        "scope_governorate": t.get("scope_governorate") or "",
        "scope_authority": t.get("scope_authority") or "",
        "scope_center": t.get("scope_center") or "",
        "scope_administration": t.get("scope_administration") or "",
        "scope_facility": t.get("scope_facility") or "",
        "scope_directorate_section": t.get("scope_directorate_section") or "",
        "scope_administration_section": t.get("scope_administration_section") or "",
    }
    if not any(str(v).strip() for v in scope.values()):
        return True
    with db() as c:
        tr = c.execute("SELECT facility FROM trainees WHERE id=? AND COALESCE(hidden,0)=0", (int(trainee_id),)).fetchone()
        if not tr:
            return False
    rows = _cached_visible_hierarchy_rows(_supabase_db_url())
    candidates = [r for r in rows if trainee_matches_hierarchy(tr["facility"], r)]
    if not candidates:
        candidates = [r for r in rows if normalize_hierarchy_text(r["facility_name"] or "") == normalize_hierarchy_text(tr["facility"] or "")]
    return any(hierarchy_row_matches_scope(r, scope, allow_shared_section_rows=True) for r in candidates)


def find_scheduled_template_for_trainee(trainee_id, preferred_template_id=None):
    """Find an active template only when its profession, hierarchy and active schedule all match."""
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM exam_templates WHERE active=1 ORDER BY id DESC").fetchall()]
    # Keep the explicitly assigned model first, but do not let a stale assignment
    # hide a correctly scoped model that has an active schedule for this trainee.
    rows.sort(key=lambda r: (int(r.get("id") or 0) != int(preferred_template_id or -1), -int(r.get("id") or 0)))
    with db() as c:
        tr = c.execute("SELECT profession FROM trainees WHERE id=? AND COALESCE(hidden,0)=0", (int(trainee_id),)).fetchone()
    if not tr:
        return None
    for template in rows:
        if not template_matches_profession(template, tr["profession"]):
            continue
        if not template_matches_trainee_hierarchy(template, trainee_id):
            continue
        schedule = get_schedule_for_trainee(trainee_id, template["id"])
        if schedule:
            return template
    return None

def template_matches_facility(template_row, facility_name):
    """Check whether a template scope contains a facility, including shared-section descendants."""
    t = dict(template_row) if not isinstance(template_row, dict) else template_row
    scope = {
        "scope_authority": t.get("scope_authority") or "",
        "scope_directorate_section": t.get("scope_directorate_section") or "",
        "scope_administration": t.get("scope_administration") or "",
        "scope_administration_section": t.get("scope_administration_section") or "",
        "scope_facility": t.get("scope_facility") or "",
    }
    if not any(str(v or "").strip() for v in scope.values()):
        return True
    if scope["scope_facility"] and str(scope["scope_facility"]).strip() != str(facility_name or "").strip():
        return False
    with db() as c:
        candidates = c.execute(
            "SELECT * FROM hierarchical_facilities WHERE facility_name=? AND COALESCE(hidden,0)=0 ORDER BY id",
            (facility_name,),
        ).fetchall()
    return any(hierarchy_row_matches_scope(h, scope, allow_shared_section_rows=True) for h in candidates)


@st.cache_data(ttl=30, show_spinner=False)
def ensure_admin(database_url):
    """Cache the read-only production owner check across Streamlit widget reruns."""
    with db() as c:
        u = c.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()
        if not u and _supabase_db_url():
            raise RuntimeError("لا يوجد حساب مالك/مدير في قاعدة Supabase. أوقفت التشغيل بدل إنشاء حساب افتراضي أو تغيير بيانات الدخول تلقائيًا.")
        if not u:
            all_modules = list(ALL_MENU_MODULES.keys())
            c.execute(
                "INSERT INTO users(username,password_hash,role,permissions_json,active,created_at) VALUES(?,?,?,?,?,?)",
                ("admin", hash_password("admin"), "admin", json.dumps(all_modules, ensure_ascii=False), 1, now()),
            )

ensure_admin(_supabase_db_url())

def login_user(u, p):
    """Authenticate admin users without changing passwords or touching trainee data.

    Username matching is case-insensitive and ignores accidental spaces around the
    username; passwords remain exact and case-sensitive.
    """
    username = str(u or "").strip()
    password = str(p or "")
    st.session_state["admin_login_error"] = ""
    if not username or not password:
        st.session_state["admin_login_error"] = "أدخل اسم المستخدم وكلمة المرور أولاً."
        return None
    with db() as c:
        user = c.execute(
            "SELECT * FROM users WHERE lower(trim(username))=lower(?) LIMIT 1",
            (username,),
        ).fetchone()
        if not user:
            st.session_state["admin_login_error"] = "اسم المستخدم غير موجود في قاعدة البيانات الحالية. تأكد أنك تستخدم نسخة البرنامج وقاعدة البيانات الصحيحتين."
            return None
        if not int(user["active"] or 0):
            st.session_state["admin_login_error"] = "هذا الحساب موقوف. اطلب من مالك النظام تفعيله."
            return None
        if not verify_password(password, user["password_hash"]):
            st.session_state["admin_login_error"] = "اسم المستخدم موجود، لكن كلمة المرور لا تطابق كلمة المرور المحفوظة لهذا الحساب. لم يتم تغيير أي بيانات."
            return None

        if "$" not in str(user["password_hash"]):
            c.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(password), user["id"]))
        c.execute("UPDATE users SET last_login=? WHERE id=?", (now(), user["id"]))
        return dict(user)

def _find_duplicate_trainee_value(c, field, normalized_value, exclude_id=None):
    if field not in {"phone", "national_id"} or not normalized_value:
        return False
    rows = c.execute(f"SELECT id, {field} FROM trainees WHERE COALESCE({field},'')<>''").fetchall()
    normalizer = normalize_egyptian_phone if field == "phone" else normalize_national_id
    for row in rows:
        if exclude_id is not None and int(row["id"]) == int(exclude_id):
            continue
        if normalizer(row[field]) == normalized_value:
            return True
    return False

def create_trainee(facility, name, phone, national_id, profession, assigned_template_id=None, work_start_date=""):
    phone_norm = normalize_egyptian_phone(phone)
    nid_norm = normalize_national_id(national_id)
    if not is_valid_egyptian_mobile(phone_norm):
        raise ValueError("INVALID_TRAINEE_PHONE")
    if not is_valid_egyptian_national_id(nid_norm):
        raise ValueError("INVALID_TRAINEE_NATIONAL_ID")
    with db() as c:
        if _find_duplicate_trainee_value(c, "phone", phone_norm):
            raise ValueError("DUPLICATE_TRAINEE_PHONE")
        if _find_duplicate_trainee_value(c, "national_id", nid_norm):
            raise ValueError("DUPLICATE_TRAINEE_NATIONAL_ID")
        cur = c.execute("INSERT INTO trainees(facility,name,phone,national_id,profession,work_start_date,status,assigned_template_id,created_at,updated_at,hidden) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (facility.strip(), normalize_text(name), phone_norm, nid_norm, profession, str(work_start_date or ""), "pending", assigned_template_id, now(), now(), 0))
        return cur.lastrowid

def update_trainee_data(tid, facility, name, phone, national_id, profession, work_start_date=None):
    phone_norm = normalize_egyptian_phone(phone)
    nid_norm = normalize_national_id(national_id)
    if not is_valid_egyptian_mobile(phone_norm):
        raise ValueError("INVALID_TRAINEE_PHONE")
    if not is_valid_egyptian_national_id(nid_norm):
        raise ValueError("INVALID_TRAINEE_NATIONAL_ID")
    with db() as c:
        enforce_trainee_scope_or_raise(tid, c)
        if _find_duplicate_trainee_value(c, "phone", phone_norm, exclude_id=tid):
            raise ValueError("DUPLICATE_TRAINEE_PHONE")
        if _find_duplicate_trainee_value(c, "national_id", nid_norm, exclude_id=tid):
            raise ValueError("DUPLICATE_TRAINEE_NATIONAL_ID")
        if work_start_date is None:
            c.execute("UPDATE trainees SET facility=?, name=?, phone=?, national_id=?, profession=?, updated_at=? WHERE id=?",
                      (facility.strip(), normalize_text(name), phone_norm, nid_norm, profession, now(), int(tid)))
        else:
            c.execute("UPDATE trainees SET facility=?, name=?, phone=?, national_id=?, profession=?, work_start_date=?, updated_at=? WHERE id=?",
                      (facility.strip(), normalize_text(name), phone_norm, nid_norm, profession, str(work_start_date or ""), now(), int(tid)))

def trainee_by_credentials(name, facility):
    with db() as c:
        r = c.execute("SELECT * FROM trainees WHERE name=? AND facility=? AND status IN ('approved','active') AND hidden=0", (normalize_text(name), facility)).fetchone()
        return dict(r) if r else None

def trainee_by_national_id(national_id):
    """Find a visible trainee by canonicalized Egyptian national ID.

    Do not filter by status before lookup: otherwise a registered but pending/
    completed trainee is incorrectly reported AS "national ID not found" instead
    of receiving the appropriate status message in login_portal().
    """
    nid_norm = normalize_national_id(national_id)
    if not nid_norm or len(nid_norm) != 14:
        return None
    with db() as c:
        rows = c.execute(
            "SELECT * FROM trainees WHERE COALESCE(hidden, 0)=0 ORDER BY id DESC"
        ).fetchall()
        matches = [dict(r) for r in rows
                   if normalize_national_id(r["national_id"]) == nid_norm]
        # Never choose arbitrarily if duplicate IDs exist; let the caller fail
        # closed rather than potentially logging in as the wrong person.
        return matches[0] if len(matches) == 1 else None

def trainee_by_phone_and_national_id(phone, national_id):
    phone_norm = normalize_egyptian_phone(phone)
    nid_norm = normalize_national_id(national_id)
    if not phone_norm or not nid_norm:
        return None
    with db() as c:
        rows = c.execute("SELECT * FROM trainees WHERE status IN ('approved','active') AND hidden=0 ORDER BY id DESC").fetchall()
        matches = [dict(r) for r in rows if normalize_egyptian_phone(r["phone"]) == phone_norm and normalize_national_id(r["national_id"]) == nid_norm]
        return matches[0] if len(matches) == 1 else None

def trainee_by_phone(phone):
    phone_norm = normalize_egyptian_phone(phone)
    if not phone_norm:
        return None
    with db() as c:
        rows = c.execute("SELECT * FROM trainees WHERE status IN ('approved','active') AND hidden=0 ORDER BY id DESC").fetchall()
        matches = [dict(r) for r in rows if normalize_egyptian_phone(r["phone"]) == phone_norm]
        return matches[0] if len(matches) == 1 else None

def phone_exists(phone):
    phone_norm = normalize_egyptian_phone(phone)
    if not phone_norm:
        return False
    with db() as c:
        return _find_duplicate_trainee_value(c, "phone", phone_norm)

def set_trainee_status_and_template(tid, status, assigned_template_id):
    with db() as c:
        enforce_trainee_scope_or_raise(tid, c)
        c.execute("""UPDATE trainees SET status=?, assigned_template_id=?, updated_at=?, approved_at=CASE WHEN ?='approved' THEN ? ELSE approved_at END WHERE id=?""",
                  (status, assigned_template_id, now(), status, now(), tid))

def set_bulk_template_for_all(assigned_template_id):
    with db() as c:
        c.execute("""UPDATE trainees SET assigned_template_id=?, status=CASE WHEN status='pending' THEN 'approved' ELSE status END, approved_at=CASE WHEN status='pending' THEN ? ELSE approved_at END, updated_at=? WHERE hidden=0""",
                  (assigned_template_id, now(), now()))

def trainees_df(status=None, include_hidden=False):
    with db() as c:
        q = "SELECT id, facility, name, phone, national_id, profession, status, assigned_template_id, created_at, approved_at, hidden FROM trainees"
        conditions = []
        args = []
        if status:
            conditions.append("status=?")
            args.append(status)
        if not include_hidden:
            conditions.append("hidden=0")

        scope_pred, scope_args = hierarchy_filter_for_trainees(current_user_trainee_scope(), "trainees")
        if scope_pred != "1=1":
            conditions.append(scope_pred)
            args.extend(scope_args)
        if conditions:
            q += " WHERE " + " AND ".join(conditions)
        q += " ORDER BY id DESC"
        return _read_sql_query(q, c, params=args)

def _resolve_template_question_bank(c, scope):
    """Resolve the question bank from explicit template metadata or selected section scope."""
    data = dict(scope or {})
    explicit_type = str(data.get("question_bank_type") or "").strip()
    raw_ids = data.get("question_bank_ids_json", "[]") or "[]"
    try:
        explicit_ids = json.loads(raw_ids) if isinstance(raw_ids, str) else raw_ids
        if not isinstance(explicit_ids, list):
            explicit_ids = []
        explicit_ids = sorted({int(x) for x in explicit_ids if str(x).strip()})
    except (TypeError, ValueError, OverflowError):
        explicit_ids = []
    if explicit_type:
        return explicit_type, explicit_ids

    admin_section = str(data.get("scope_administration_section") or "").strip()
    administration = str(data.get("scope_administration") or "").strip()
    authority = str(data.get("scope_authority") or "").strip()
    directorate_section = str(data.get("scope_directorate_section") or "").strip()
    if admin_section:
        sql = "SELECT s.id FROM administration_sections s JOIN departments a ON a.id=s.department_id JOIN directorates d ON d.id=a.directorate_id WHERE s.name=? AND COALESCE(s.hidden,0)=0 AND COALESCE(a.hidden,0)=0 AND COALESCE(d.hidden,0)=0"
        args = [admin_section]
        if administration:
            sql += " AND a.name=?"; args.append(administration)
        if authority:
            sql += " AND d.name=?"; args.append(authority)
        return "administration_section", [int(r[0]) for r in c.execute(sql, args).fetchall()]
    if directorate_section:
        sql = "SELECT s.id FROM directorate_sections s JOIN directorates d ON d.id=s.directorate_id WHERE s.name=? AND COALESCE(s.hidden,0)=0 AND COALESCE(d.hidden,0)=0"
        args = [directorate_section]
        if authority:
            sql += " AND d.name=?"; args.append(authority)
        return "directorate_section", [int(r[0]) for r in c.execute(sql, args).fetchall()]
    return "global", []


def _resolve_template_question_bank_ids(c, scope):
    """Compatibility wrapper for callers that need only the selected bank IDs."""
    return _resolve_template_question_bank(c, scope)[1]


def template_question_bank_binding(c, template_or_scope):
    """Return the bank selected by template metadata or its administrative section."""
    return _resolve_template_question_bank(c, template_or_scope)


def _question_bank_where(bank_type, bank_ids, alias=""):
    """Return a parameterized SQL predicate for one bank; empty explicit scopes fail closed."""
    prefix = (str(alias).strip() + ".") if alias else ""
    bank_type = str(bank_type or "").strip()
    if bank_type == "global":
        return f"({prefix}scope_type IS NULL OR TRIM({prefix}scope_type)='' OR {prefix}scope_type='global')", []
    try:
        ids = sorted({int(x) for x in (bank_ids or [])})
    except (TypeError, ValueError, OverflowError):
        ids = []
    if not bank_type or not ids:
        return "1=0", []
    return f"{prefix}scope_type=? AND {prefix}scope_id IN ({','.join('?' for _ in ids)})", [bank_type, *ids]


def _hydrate_selected_question_payloads(question_rows):
    """Fetch full question text/images only for the small set selected for one exam."""
    selected = [dict(row) for row in (question_rows or [])]
    ids = []
    for row in selected:
        try:
            ids.append(int(row["id"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    if not ids:
        return selected
    unique_ids = sorted(set(ids))
    placeholders = ",".join("?" for _ in unique_ids)
    with db() as conn:
        payload_rows = conn.execute(
            f"SELECT id, question FROM questions WHERE id IN ({placeholders})",
            tuple(unique_ids),
        ).fetchall()
    payload_by_id = {int(row["id"]): row["question"] for row in payload_rows}
    for row in selected:
        try:
            row["question"] = payload_by_id.get(int(row["id"]), row.get("question") or "")
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    return selected


def choose_questions(t):
    """Select valid active questions from the configured bank, balanced across selected categories.

    When the image/shape category is selected, at least four valid image questions
    are mandatory. Finite exam templates are sampled as evenly as possible across
    each selected category; a shortage in one category is redistributed to others.
    """
    if not t:
        return []
    t_dict = dict(t)
    try:
        cats = json.loads(t_dict.get("categories_json", "[]") or "[]")
        if not isinstance(cats, list):
            return []
    except (TypeError, ValueError):
        return []

    bank_type = str(t_dict.get("question_bank_type") or "").strip()
    raw_bank_ids = t_dict.get("question_bank_ids_json", "[]") or "[]"
    try:
        bank_ids = json.loads(raw_bank_ids)
        if not isinstance(bank_ids, list):
            return []
        bank_ids = sorted({int(x) for x in bank_ids if str(x).strip()})
    except (TypeError, ValueError, OverflowError):
        return []

    if bank_type and bank_type != "global" and not bank_ids:
        return []
    try:
        limit_count = max(0, int(t_dict.get("num_questions", 999999)))
    except (TypeError, ValueError, OverflowError):
        return []
    if limit_count == 0:
        return []

    normalize_cat = lambda value: " ".join(str(value or "").replace("ـ", "").split()).casefold()
    image_category_name = "أسئلة الصور والأشكال المجهرية"
    image_category_selected = any(normalize_cat(cat) == normalize_cat(image_category_name) for cat in cats)

    with db() as c:
        clauses = ["COALESCE(active,0)=1"]
        args = []
        if bank_type == "global":
            clauses.append("(scope_type IS NULL OR TRIM(scope_type)='' OR scope_type='global')")
        elif bank_type and bank_ids:
            clauses.append("scope_type=? AND scope_id IN (%s)" % ",".join("?" for _ in bank_ids))
            args.extend([bank_type, *bank_ids])
        elif not bank_type and not bank_ids:
            clauses.append("1=1")
        else:
            return []

        if cats:
            regular_cats = [str(cat).strip() for cat in cats if normalize_cat(cat) != normalize_cat(image_category_name)]
            category_parts = []
            if regular_cats:
                actual_categories = [str(r[0] or "").strip() for r in c.execute(
                    "SELECT DISTINCT category FROM questions WHERE " + " AND ".join(clauses), args
                ).fetchall()]
                selected_normalized = {normalize_cat(x) for x in regular_cats}
                matched_categories = [x for x in actual_categories if normalize_cat(x) in selected_normalized]
                if matched_categories:
                    category_parts.append("TRIM(COALESCE(category,'')) IN (%s)" % ",".join("?" for _ in matched_categories))
                    args.extend(matched_categories)
            if image_category_selected:
                category_parts.append("question LIKE '%%IMAGE:%%'")
            if not category_parts:
                return []
            clauses.append("(" + " OR ".join(category_parts) + ")")
            if not image_category_selected:
                clauses.append("question NOT LIKE '%%IMAGE:%%'")

        # Image questions may contain multi-megabyte Base64 data URIs. Fetch only
        # a tiny IMAGE marker while selecting candidates; hydrate full image payloads
        # only for questions that are actually selected for this exam.
        rows = [dict(r) for r in c.execute(
            "SELECT id, difficulty, category, "
            "CASE WHEN question LIKE '%%IMAGE:%%' THEN 1 ELSE 0 END AS has_image, "
            "options_json, answer "
            "FROM questions WHERE " + " AND ".join(clauses) + " ORDER BY RANDOM()", args
        ).fetchall()]

    # Validate using lightweight metadata only. Large question text / Base64 images
    # are fetched later, in one batch, for the final selected IDs.
    valid_rows = []
    for q in rows:
        try:
            options = json.loads(q.get("options_json") or "[]")
            answer = int(q.get("answer"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not isinstance(options, list) or len(options) < 2 or answer < 0 or answer >= len(options):
            continue
        if not str(q.get("category") or "").strip():
            continue
        valid_rows.append(q)

    # The special image category is a separate pool, regardless of the original
    # subject category stored on each image question.
    if image_category_selected:
        image_rows = [q for q in valid_rows if bool(q.get("has_image"))]
        if len(image_rows) < 4 or limit_count < 4:
            return []
        text_rows = [q for q in valid_rows if not bool(q.get("has_image"))]
    else:
        image_rows = []
        text_rows = valid_rows

    # A full-bank/open template intentionally includes every valid selected question.
    # For a finite template, balance the selected categories as evenly as possible.
    if limit_count >= 999900:
        full_selection = (image_rows + text_rows) if image_category_selected else text_rows
        return _hydrate_selected_question_payloads(full_selection)

    groups = []
    if image_category_selected:
        groups.append((image_category_name, image_rows))
    regular_cats = [str(cat).strip() for cat in cats if normalize_cat(cat) != normalize_cat(image_category_name)]
    seen_group_cats = set()
    for cat in regular_cats:
        norm = normalize_cat(cat)
        if not norm or norm in seen_group_cats:
            continue
        seen_group_cats.add(norm)
        pool = [q for q in text_rows if normalize_cat(q.get("category")) == norm]
        if pool:
            groups.append((cat, pool))

    # Backward-compatible fallback for old templates whose category labels no longer
    # match stored labels exactly: retain all valid rows rather than losing questions.
    if not groups:
        fallback_selection = (image_rows + text_rows)[:limit_count] if image_category_selected else text_rows[:limit_count]
        return _hydrate_selected_question_payloads(fallback_selection)

    selected_by_group = {name: [] for name, _pool in groups}
    pools = {name: list(pool) for name, pool in groups}
    remaining = min(limit_count, sum(len(pool) for pool in pools.values()))

    # Reserve four image questions first, then repeatedly fill the least-populated
    # available group. This keeps category totals equal where the available bank allows.
    if image_category_selected:
        selected_by_group[image_category_name] = pools[image_category_name][:4]
        pools[image_category_name] = pools[image_category_name][4:]
        remaining -= 4

    while remaining > 0:
        eligible = [
            name for name, _pool in groups
            if len(selected_by_group[name]) < len(selected_by_group[name]) + len(pools[name])
            and pools[name]
        ]
        if not eligible:
            break
        # Prefer the currently least represented category; stable group order only
        # decides which category receives an unavoidable remainder.
        chosen_name = min(eligible, key=lambda name: len(selected_by_group[name]))
        selected_by_group[chosen_name].append(pools[chosen_name].pop(0))
        remaining -= 1

    selected_rows = []
    for name, _pool in groups:
        selected_rows.extend(selected_by_group[name])
    random.shuffle(selected_rows)
    return _hydrate_selected_question_payloads(selected_rows[:limit_count])

def _finalize_expired_active_session(conn, session_row, now_dt=None):
    """Finalize an expired active session once, preserving saved answers and certificate identity."""
    session = dict(session_row)
    if session.get("status") != "active":
        return False
    try:
        expiry = datetime.fromisoformat(str(session.get("expires_at") or ""))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=CAIRO_TZ)
        else:
            expiry = expiry.astimezone(CAIRO_TZ)
    except (TypeError, ValueError):
        # Unknown expiry must not be auto-finalized based on malformed data.
        return False
    try:
        schedule_deadline_raw = session.get("schedule_deadline_at")
        if schedule_deadline_raw:
            schedule_deadline = datetime.fromisoformat(str(schedule_deadline_raw))
            if schedule_deadline.tzinfo is None:
                schedule_deadline = schedule_deadline.replace(tzinfo=CAIRO_TZ)
            else:
                schedule_deadline = schedule_deadline.astimezone(CAIRO_TZ)
            expiry = min(expiry, schedule_deadline)
    except (TypeError, ValueError, OverflowError):
        pass
    now_dt = now_dt or now_cairo()
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=CAIRO_TZ)
    else:
        now_dt = now_dt.astimezone(CAIRO_TZ)
    if expiry > now_dt:
        return False

    answer_rows = conn.execute(
        """SELECT eq.selected_option, q.answer
           FROM exam_questions eq
           JOIN questions q ON q.id=eq.question_id
           WHERE eq.session_id=?""",
        (int(session["id"]),),
    ).fetchall()
    max_score = len(answer_rows)
    correct = 0
    for answer_row in answer_rows:
        try:
            selected = int(answer_row["selected_option"]) if answer_row["selected_option"] is not None else None
            expected = int(answer_row["answer"])
        except (TypeError, ValueError, OverflowError):
            continue
        if selected is not None and selected == expected:
            correct += 1
    # An empty/broken exam must never be submitted as a valid 0% attempt. Cancel the
    # unusable session without issuing a certificate, and release the trainee for retry
    # after the exam template is corrected by an administrator.
    if max_score == 0:
        submitted_str = now_dt.isoformat(timespec="seconds")
        conn.execute(
            "UPDATE exam_sessions SET status='cancelled', submitted_at=?, score=0, max_score=0, percent=0, passed=0, certificate_id=NULL WHERE id=? AND status='active'",
            (submitted_str, int(session["id"])),
        )
        conn.execute(
            "UPDATE trainees SET status='active', updated_at=? WHERE id=? AND status='active'",
            (submitted_str, session.get("trainee_id")),
        )
        return True
    percent = correct / max_score * 100.0
    template = conn.execute(
        "SELECT pass_percent, duration_minutes FROM exam_templates WHERE id=?",
        (session.get("template_id"),),
    ).fetchone()
    pass_percent = float((template["pass_percent"] if template else 60) or 60)
    passed = 1 if max_score and percent >= pass_percent else 0
    certificate_id = str(session.get("certificate_id") or "").strip()
    if not certificate_id:
        certificate_id = generate_individual_certificate_code(
            session["id"], session.get("trainee_id"), session.get("template_id"), conn=conn
        )
    submitted_dt = now_dt
    try:
        started_dt = datetime.fromisoformat(str(session.get("started_at") or ""))
        if started_dt.tzinfo is None:
            started_dt = started_dt.replace(tzinfo=CAIRO_TZ)
        else:
            started_dt = started_dt.astimezone(CAIRO_TZ)
        duration_minutes = max(1, int((expiry - started_dt).total_seconds() // 60))
    except (TypeError, ValueError, OverflowError):
        duration_minutes = max(1, int((template["duration_minutes"] if template else 60) or 60))
    submitted_str = submitted_dt.isoformat(timespec="seconds")
    review_expires = (submitted_dt + timedelta(minutes=duration_minutes)).isoformat(timespec="seconds")
    conn.execute(
        """UPDATE exam_sessions
           SET status='submitted', submitted_at=?, review_expires_at=?, score=?, max_score=?,
               percent=?, passed=?, certificate_id=?
           WHERE id=? AND status='active'""",
        (submitted_str, review_expires, correct, max_score, percent, passed, certificate_id, int(session["id"])),
    )
    conn.execute(
        "UPDATE trainees SET status='completed', updated_at=? WHERE id=? AND status='active'",
        (submitted_str, session.get("trainee_id")),
    )
    return True


def _exam_session_column_names(conn):
    """Return existing exam_sessions columns without attempting a production migration."""
    try:
        return {str(r[1]) for r in conn.execute("PRAGMA table_info(exam_sessions)").fetchall()}
    except Exception:
        return set()


def _heartbeat_exam_session(session_id):
    """Persist an exam heartbeat when supported by the deployed schema.

    Older Supabase schemas may not yet contain the optional heartbeat/deadline columns.
    Never let that mismatch crash the exam page; pause/resume becomes fully available
    after those two columns are added with the supplied safe, additive SQL migration.
    """
    now_dt = now_cairo().astimezone(CAIRO_TZ)
    with db() as c:
        available_columns = _exam_session_column_names(c)
        row = c.execute("SELECT * FROM exam_sessions WHERE id=?", (int(session_id),)).fetchone()
        if not row:
            return {"active": False, "expired": True, "expires_at": None}
        session = dict(row)
        if session.get("status") != "active":
            return {"active": False, "expired": True, "expires_at": session.get("expires_at")}

        try:
            expiry = datetime.fromisoformat(str(session.get("expires_at") or ""))
            expiry = expiry.replace(tzinfo=CAIRO_TZ) if expiry.tzinfo is None else expiry.astimezone(CAIRO_TZ)
        except (TypeError, ValueError):
            expiry = now_dt
        schedule_deadline = None
        try:
            if "schedule_deadline_at" in available_columns and session.get("schedule_deadline_at"):
                schedule_deadline = datetime.fromisoformat(str(session["schedule_deadline_at"]))
                schedule_deadline = schedule_deadline.replace(tzinfo=CAIRO_TZ) if schedule_deadline.tzinfo is None else schedule_deadline.astimezone(CAIRO_TZ)
        except (TypeError, ValueError):
            schedule_deadline = None

        # If heartbeat stopped because the browser/page was closed, add the gap back
        # to the exam timer. The saved schedule deadline remains an absolute hard stop.
        last_dt = None
        try:
            if "last_heartbeat_at" in available_columns and session.get("last_heartbeat_at"):
                last_dt = datetime.fromisoformat(str(session["last_heartbeat_at"]))
                last_dt = last_dt.replace(tzinfo=CAIRO_TZ) if last_dt.tzinfo is None else last_dt.astimezone(CAIRO_TZ)
        except (TypeError, ValueError):
            last_dt = None
        gap = (now_dt - last_dt).total_seconds() if last_dt else 0
        if gap > 12 and (schedule_deadline is None or now_dt < schedule_deadline):
            expiry += timedelta(seconds=max(0, gap))
            if schedule_deadline is not None:
                expiry = min(expiry, schedule_deadline)
            c.execute("UPDATE exam_sessions SET expires_at=? WHERE id=? AND status='active'",
                      (expiry.isoformat(timespec="seconds"), int(session_id)))
            session["expires_at"] = expiry.isoformat(timespec="seconds")

        hard_deadline_reached = schedule_deadline is not None and now_dt >= schedule_deadline
        expired = hard_deadline_reached or now_dt >= expiry
        if expired:
            # Keep the expiry aligned with the administrative hard stop so scoring
            # and the automatic finalizer use the correct cutoff.
            if hard_deadline_reached:
                c.execute("UPDATE exam_sessions SET expires_at=? WHERE id=? AND status='active'",
                          (schedule_deadline.isoformat(timespec="seconds"), int(session_id)))
                session["expires_at"] = schedule_deadline.isoformat(timespec="seconds")
            # Leave the row active for the normal exam_interface expiry path, which
            # calls submit_session() and displays the result to the trainee.
            return {"active": False, "expired": True, "expires_at": session.get("expires_at")}

        if "last_heartbeat_at" in available_columns:
            c.execute("UPDATE exam_sessions SET last_heartbeat_at=? WHERE id=? AND status='active'",
                      (now_dt.isoformat(timespec="seconds"), int(session_id)))
        return {"active": True, "expired": False, "expires_at": expiry.isoformat(timespec="seconds")}


def _render_exam_countdown(session_id, deadline_iso):
    """Render a sticky countdown and keep a server-side heartbeat while the exam page is open."""
    fragment = getattr(st, "fragment", None)
    if fragment is None:
        # Compatibility fallback for older Streamlit releases; server expiry remains enforced.
        remaining = max(0, int((datetime.fromisoformat(deadline_iso) - now_cairo()).total_seconds()))
        st.markdown(
            f"<div id='exam-countdown-bar' style='position:fixed;top:4.35rem;left:50%;transform:translateX(-50%);width:min(800px,calc(100vw - 24px));box-sizing:border-box;z-index:100000;background:#fff7ed;border:2px solid #ea580c;color:#9a3412;border-radius:10px;padding:10px;text-align:center;font-weight:900;box-shadow:0 3px 12px rgba(0,0,0,.15)'>⏱ الوقت المتبقي: <span id='exam-countdown'>{remaining // 60:02d}:{remaining % 60:02d}</span></div><div style='height:58px'></div>",
            unsafe_allow_html=True,
        )
        components.html(f"""<script>(function(){{const deadline=new Date({json.dumps(deadline_iso)}).getTime();function tick(){{const el=window.parent.document.getElementById('exam-countdown');if(!el)return;const left=Math.max(0,Math.ceil((deadline-Date.now())/1000));el.textContent=String(Math.floor(left/60)).padStart(2,'0')+':'+String(left%60).padStart(2,'0');if(left>0)setTimeout(tick,250);}}tick();}})();</script>""", height=0)
        return

    @fragment(run_every=30)
    def _timer_fragment():
        status = _heartbeat_exam_session(session_id)
        if status.get("expired"):
            st.rerun()
        try:
            live_deadline = datetime.fromisoformat(str(status.get("expires_at") or deadline_iso))
            if live_deadline.tzinfo is None:
                live_deadline = live_deadline.replace(tzinfo=CAIRO_TZ)
            left = max(0, int((live_deadline - now_cairo()).total_seconds()))
            live_iso = live_deadline.isoformat(timespec="seconds")
        except (TypeError, ValueError):
            left = 0
            live_iso = deadline_iso
        st.markdown(
            f"<div id='exam-countdown-bar' style='position:fixed;top:4.35rem;left:50%;transform:translateX(-50%);width:min(800px,calc(100vw - 24px));box-sizing:border-box;z-index:100000;background:#fff7ed;border:2px solid #ea580c;color:#9a3412;border-radius:10px;padding:10px;text-align:center;font-weight:900;box-shadow:0 3px 12px rgba(0,0,0,.15)'>⏱ الوقت المتبقي: <span id='exam-countdown'>{left // 60:02d}:{left % 60:02d}</span></div><div style='height:58px'></div>",
            unsafe_allow_html=True,
        )
        components.html(f"""<script>(function(){{const deadline=new Date({json.dumps(live_iso)}).getTime();function tick(){{const el=window.parent.document.getElementById('exam-countdown');if(!el)return;const left=Math.max(0,Math.ceil((deadline-Date.now())/1000));el.textContent=String(Math.floor(left/60)).padStart(2,'0')+':'+String(left%60).padStart(2,'0');if(left>0)setTimeout(tick,250);}}tick();}})();</script>""", height=0)
    _timer_fragment()


def start_session(trainee_id, template_id, exam_stage=None):

    if st.session_state.get("logged_in"):
        if not is_owner():
            enforce_trainee_scope_or_raise(trainee_id)
    else:
        current_tid = st.session_state.get("trainee_id")
        if not current_tid or int(current_tid) != int(trainee_id):
            raise PermissionError("يجب تسجيل دخول المتدرب نفسه قبل بدء الاختبار.")
    with db() as c:
        t = c.execute("SELECT * FROM exam_templates WHERE id=?", (template_id,)).fetchone()
        if not t:
            raise ValueError("نموذج الاختبار غير موجود.")
        t_dict = dict(t)
        trainee_row = c.execute("SELECT facility, profession FROM trainees WHERE id=? AND hidden=0", (trainee_id,)).fetchone()
        if not trainee_row:
            raise ValueError("المتدرب غير موجود أو غير متاح حالياً.")
        scope_values = {
            "governorate": t_dict.get("scope_governorate") or "",
            "authority": t_dict.get("scope_authority") or "",
            "center": t_dict.get("scope_center") or "",
            "administration": t_dict.get("scope_administration") or "",
            "facility_name": t_dict.get("scope_facility") or "",
            # Section-only templates must still trigger hierarchy validation.
            "directorate_section": t_dict.get("scope_directorate_section") or "",
            "administration_section": t_dict.get("scope_administration_section") or "",
        }
        if any(scope_values.values()):
            all_h_rows = c.execute("SELECT * FROM hierarchical_facilities WHERE COALESCE(hidden,0)=0 ORDER BY id DESC").fetchall()
            # Match the full saved hierarchy path across shared/partial rows as well
            # as exact facility-name rows; a partial exact row must not block a valid
            # ancestor/section match.
            h_rows = [r for r in all_h_rows if trainee_matches_hierarchy(trainee_row["facility"], r)]
            for r in all_h_rows:
                if str(r["facility_name"] or "").strip() == str(trainee_row["facility"] or "").strip() and r not in h_rows:
                    h_rows.append(r)
            _scope_for_match = {
                "scope_governorate": scope_values["governorate"],
                "scope_authority": scope_values["authority"],
                "scope_center": scope_values["center"],
                "scope_administration": scope_values["administration"],
                "scope_facility": scope_values["facility_name"],
                "scope_directorate_section": t_dict.get("scope_directorate_section") or "",
                "scope_administration_section": t_dict.get("scope_administration_section") or "",
            }
            if not any(hierarchy_row_matches_scope(h, _scope_for_match, allow_shared_section_rows=True) for h in h_rows):
                raise ValueError("هذا النموذج غير مخصص للجهة الإدارية التابعة لك.")
        stage_value = str(exam_stage or t_dict.get("exam_type") or "").strip()
        if stage_value == "قبل وبعد التدريب (نفس النموذج)":
            raise ValueError("اختر مرحلة الامتحان: قبل التدريب أو بعد التدريب.")
        schedule = get_schedule_for_trainee(trainee_id, template_id, stage_value)
        if not schedule:
            raise ValueError(
                "عذراً، لا يوجد موعد متاح لهذا الاختبار في الوقت الحالي. "
                "قد يكون الاختبار لم يبدأ بعد أو انتهى موعده بالفعل."
            )
        start_t_str = schedule.get("start_time")
        end_t_str = schedule.get("end_time")
        schedule_deadline_dt = None
        if start_t_str and end_t_str:
            dt_now = now_cairo()
            dt_start = datetime.fromisoformat(str(start_t_str))
            dt_end = datetime.fromisoformat(str(end_t_str))
            if dt_start.tzinfo is None:
                dt_start = dt_start.replace(tzinfo=CAIRO_TZ)
            else:
                dt_start = dt_start.astimezone(CAIRO_TZ)
            if dt_end.tzinfo is None:
                dt_end = dt_end.replace(tzinfo=CAIRO_TZ)
            else:
                dt_end = dt_end.astimezone(CAIRO_TZ)
            dt_now = dt_now.astimezone(CAIRO_TZ)
            schedule_deadline_dt = dt_end
            if dt_now < dt_start:
                raise ValueError(f"عذراً، لم يحن موعد الاختبار بعد. موعد البدء المحدد: {start_t_str.replace('T', ' الساعة ')}")
            if dt_now > dt_end:
                raise ValueError("عذراً، انتهى موعد هذا الاختبار ولم يعد متاحاً.")
        else:
            raise ValueError("عذراً، لم تقم الإدارة بتحديد موعد ساري لبدء ونهاية هذا الاختبار بعد.")

        active_rows = c.execute(
            "SELECT * FROM exam_sessions WHERE trainee_id=? AND status='active' ORDER BY id DESC",
            (trainee_id,),
        ).fetchall()
        active_not_expired = False
        finalized_any = False
        expiry_check_now = now_cairo()
        for active_row in active_rows:
            if _finalize_expired_active_session(c, active_row, expiry_check_now):
                finalized_any = True
            else:
                active_not_expired = True
        if finalized_any:
            # Persist closed sessions before the daily-attempt check can raise an error;
            # db() rolls back uncommitted work when an exception leaves the context.
            c.commit()
        if active_not_expired:
            # Commit any expired-session finalizations before refusing a parallel active
            # session; otherwise the context manager could roll those updates back.
            try:
                c.commit()
            except Exception:
                pass
            raise ValueError("لديك اختبار نشط بالفعل.")

        today_local = now_cairo().date()
        submitted_rows = c.execute(
            """SELECT started_at FROM exam_sessions
               WHERE trainee_id=? AND template_id=? AND status='submitted'
                 AND COALESCE(exam_stage,'')=?""",
            (trainee_id, template_id, stage_value),
        ).fetchall()
        completed_today = False
        for submitted_row in submitted_rows:
            try:
                started_dt = datetime.fromisoformat(str(submitted_row["started_at"] or ""))
                if started_dt.tzinfo is None:
                    started_dt = started_dt.replace(tzinfo=CAIRO_TZ)
                else:
                    started_dt = started_dt.astimezone(CAIRO_TZ)
                if started_dt.date() == today_local:
                    completed_today = True
                    break
            except (TypeError, ValueError):
                # Malformed legacy timestamps do not count as today's attempt.
                continue
        if completed_today:
            raise ValueError("عذراً، لا يمكنك أداء هذه المرحلة من الاختبار أكثر من مرة في نفس اليوم.")

        qs = choose_questions(t)
        # Always randomize question order per newly created exam session.
        # choose_questions() already shuffles finite selections, but full-bank templates
        # return early before that shuffle; shuffle here covers every template type.
        # The saved exam_questions.position makes this order stable for this session,
        # while a different session gets an independently randomized order.
        if qs:
            random.SystemRandom().shuffle(qs)
        # Fail closed before creating a session: a template with empty/mismatched
        # categories must never produce a valid-looking exam with zero questions.
        if not qs:
            try:
                configured_categories = json.loads(t_dict.get("categories_json", "[]") or "[]")
                if not isinstance(configured_categories, list):
                    configured_categories = []
            except (TypeError, ValueError):
                configured_categories = []
            normalize_category = lambda value: " ".join(
                str(value or "").replace("ـ", "").split()
            ).casefold()
            image_category_selected = any(
                normalize_category(category) == normalize_category("أسئلة الصور والأشكال المجهرية")
                for category in configured_categories
            )
            if image_category_selected:
                raise ValueError(
                    "تعذر فتح الامتحان لأن تصنيف «أسئلة الصور والأشكال المجهرية» محدد في النموذج، "
                    "ويشترط وجود 4 أسئلة صور نشطة وصالحة على الأقل في بنك الأسئلة، "
                    "مع اختيار عدد أسئلة لا يقل عن 4. أضف الأسئلة المطلوبة أو أزل التصنيف من النموذج."
                )
            raise ValueError(
                "لا توجد أسئلة نشطة تطابق تصنيفات بنك الأسئلة المحددة في هذا النموذج. "
                "راجع تصنيفات النموذج وتأكد من وجود أسئلة نشطة بها قبل بدء الاختبار."
            )
        # Validate the selected question payload before writing any session rows.
        # Malformed option JSON is tolerated with a safe binary fallback, but an
        # explicitly empty/non-list options payload is normalized as well.
        for q in qs:
            try:
                parsed_options = json.loads(q.get("options_json") or "[]")
            except (TypeError, ValueError):
                parsed_options = []
            if not isinstance(parsed_options, list) or not parsed_options:
                q["options_json"] = json.dumps(["نعم", "لا"], ensure_ascii=False)
        started = now_cairo()
        expires = started + timedelta(minutes=int(t_dict.get("duration_minutes", 60)))

        # The schedule window controls when a trainee may START the exam.
        # Once started, the full duration configured on the template applies,
        # even if the schedule's end time passes while the trainee is working.
        if expires <= started:
            raise ValueError("مدة الاختبار غير صالحة؛ راجع مدة النموذج المحددة عند إنشائه.")
        with db() as c:
            # Re-check authorization at the write boundary, not only before schedule
            # and question selection. This prevents a stale UI/rerun from creating a
            # session after the trainee's scope or login context has changed.
            if st.session_state.get("logged_in"):
                if not is_owner():
                    enforce_trainee_scope_or_raise(trainee_id, c)
            else:
                current_tid = st.session_state.get("trainee_id")
                if not current_tid or int(current_tid) != int(trainee_id):
                    raise PermissionError("يجب تسجيل دخول المتدرب نفسه قبل بدء الاختبار.")
            # Reconfirm that the trainee and template still exist and are usable
            # immediately before creating the session.
            current_trainee = c.execute(
                "SELECT 1 FROM trainees WHERE id=? AND COALESCE(hidden,0)=0",
                (int(trainee_id),),
            ).fetchone()
            current_template = c.execute(
                "SELECT 1 FROM exam_templates WHERE id=?",
                (int(template_id),),
            ).fetchone()
            if not current_trainee:
                raise ValueError("المتدرب غير موجود أو غير متاح حالياً.")
            if not current_template:
                raise ValueError("نموذج الاختبار غير موجود أو لم يعد متاحاً.")
            # Build the INSERT from columns that actually exist in production.
            # This prevents UndefinedColumn on older Supabase schemas while keeping
            # the optional pause/resume metadata when its additive migration is present.
            session_columns = ["trainee_id", "template_id", "started_at", "expires_at", "status", "exam_stage"]
            session_values = [trainee_id, template_id, started.isoformat(timespec="seconds"),
                              expires.isoformat(timespec="seconds"), "active", stage_value]
            available_columns = _exam_session_column_names(c)
            if "last_heartbeat_at" in available_columns:
                session_columns.append("last_heartbeat_at")
                session_values.append(started.isoformat(timespec="seconds"))
            if "schedule_deadline_at" in available_columns:
                session_columns.append("schedule_deadline_at")
                session_values.append(schedule_deadline_dt.isoformat(timespec="seconds") if schedule_deadline_dt else None)
            placeholders = ",".join("?" for _ in session_columns)
            cur = c.execute(
                f"INSERT INTO exam_sessions({','.join(session_columns)}) VALUES({placeholders})",
                tuple(session_values),
            )
            sid = cur.lastrowid
            for pos, q in enumerate(qs):
                try:
                    opts_parsed = json.loads(q["options_json"] or "[]")
                except (TypeError, ValueError):
                    opts_parsed = []
                if not isinstance(opts_parsed, list) or not opts_parsed:
                    opts_parsed = ["نعم", "لا"]
                order = list(range(len(opts_parsed)))
                random.shuffle(order)
                c.execute("INSERT INTO exam_questions(session_id,question_id,position,option_order_json) VALUES(?,?,?,?)",
                          (sid, q["id"], pos, json.dumps(order)))
            c.execute("UPDATE trainees SET status='active', updated_at=? WHERE id=?", (now(), trainee_id))
            return sid


def generate_short_certificate_code(conn=None):
    """Generate a unique eight-character code, reusing an existing transaction when supplied."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # omit easily confused characters
    for _attempt in range(100):
        candidate = "".join(secrets.choice(alphabet) for _ in range(8))
        if not any(ch.isalpha() for ch in candidate):
            continue
        if conn is not None:
            individual = conn.execute(
                "SELECT 1 FROM exam_sessions WHERE UPPER(COALESCE(certificate_id,''))=? LIMIT 1",
                (candidate,),
            ).fetchone()
            facility = conn.execute(
                "SELECT 1 FROM facility_certificates WHERE UPPER(COALESCE(certificate_code,''))=? LIMIT 1",
                (candidate,),
            ).fetchone()
            if not individual and not facility:
                return candidate
        else:
            with db() as c:
                individual = c.execute(
                    "SELECT 1 FROM exam_sessions WHERE UPPER(COALESCE(certificate_id,''))=? LIMIT 1",
                    (candidate,),
                ).fetchone()
                facility = c.execute(
                    "SELECT 1 FROM facility_certificates WHERE UPPER(COALESCE(certificate_code,''))=? LIMIT 1",
                    (candidate,),
                ).fetchone()
                if not individual and not facility:
                    return candidate
    raise RuntimeError("تعذر إنشاء كود شهادة قصير وفريد. حاول مرة أخرى.")

def generate_individual_certificate_code(session_id, trainee_id=None, template_id=None, conn=None):
    """Create a unique eight-character verification code for an individual certificate."""
    return generate_short_certificate_code(conn=conn)

def submit_session(sid):
    with db() as c:
        s = c.execute("SELECT * FROM exam_sessions WHERE id=?", (int(sid),)).fetchone()
        if not s:
            raise PermissionError("جلسة الاختبار غير موجودة أو غير متاحة.")

        enforce_session_access_or_raise(sid, c)
        if s["status"] != "active":
            return None
        rows = c.execute("SELECT eq.*, q.answer FROM exam_questions eq JOIN questions q ON q.id=eq.question_id WHERE eq.session_id=?", (sid,)).fetchall()
        max_score = len(rows)
        if max_score == 0:
            # Cancel and commit the invalid session first; raising inside db() without a
            # commit would roll the cancellation back and leave the trainee stuck.
            cancelled_at = now_cairo().isoformat(timespec="seconds")
            c.execute(
                "UPDATE exam_sessions SET status='cancelled', submitted_at=?, score=0, max_score=0, percent=0, passed=0, certificate_id=NULL WHERE id=? AND status='active'",
                (cancelled_at, int(sid)),
            )
            c.execute(
                "UPDATE trainees SET status='active', updated_at=? WHERE id=? AND status='active'",
                (cancelled_at, s["trainee_id"]),
            )
            c.commit()
            raise ValueError("تم إلغاء جلسة الاختبار لأنها لا تحتوي على أسئلة صالحة، ولم تُحتسب كمحاولة. يرجى مراجعة الإدارة قبل إعادة الاختبار.")
        correct = 0
        for answer_row in rows:
            try:
                selected = int(answer_row["selected_option"]) if answer_row["selected_option"] is not None else None
                expected = int(answer_row["answer"])
            except (TypeError, ValueError, OverflowError):
                continue
            if selected is not None and selected == expected:
                correct += 1
        percent = correct / max_score * 100
        t = c.execute("SELECT * FROM exam_templates WHERE id=?", (s["template_id"],)).fetchone()
        t_dict = dict(t) if t else {}
        pass_pct = float(t_dict.get("pass_percent", 60.0))
        passed = 1 if percent >= pass_pct else 0
        cert = generate_individual_certificate_code(sid, s["trainee_id"], s["template_id"], conn=c)
        submitted_dt = now_cairo()
        try:
            started_dt = datetime.fromisoformat(s["started_at"])
            expires_dt = datetime.fromisoformat(s["expires_at"])
            if started_dt.tzinfo is None:
                started_dt = started_dt.replace(tzinfo=CAIRO_TZ)
            if expires_dt.tzinfo is None:
                expires_dt = expires_dt.replace(tzinfo=CAIRO_TZ)
            exam_duration_minutes = max(1, int((expires_dt - started_dt).total_seconds() // 60))
        except Exception:
            exam_duration_minutes = max(1, int(t_dict.get("duration_minutes", 60)))
        review_expires = (submitted_dt + timedelta(minutes=exam_duration_minutes)).isoformat(timespec="seconds")
        submitted_str = submitted_dt.isoformat(timespec="seconds")
        c.execute("UPDATE exam_sessions SET status='submitted', submitted_at=?, review_expires_at=?, score=?, max_score=?, percent=?, passed=?, certificate_id=? WHERE id=?",
                  (submitted_str, review_expires, correct, max_score, percent, passed, cert, sid))
        c.execute("UPDATE trainees SET status='completed', updated_at=? WHERE id=?", (submitted_str, s["trainee_id"]))
        return {"score": correct, "max_score": max_score, "percent": percent, "passed": passed, "certificate_id": cert, "review_expires_at": review_expires}

def render_logos_html(scope=None):
    sett = get_print_settings()
    if scope and any(_logo_scope_values(scope).values()):
        scoped_logos = get_hierarchy_print_logos(scope)
        logos = scoped_logos if any(scoped_logos) else [sett.get("logo_base64", DEFAULT_LOGO) or DEFAULT_LOGO, sett.get("logo2_base64", "") or "", sett.get("logo3_base64", "") or ""]
    else:
        logos = [sett.get("logo_base64", DEFAULT_LOGO) or DEFAULT_LOGO, sett.get("logo2_base64", "") or "", sett.get("logo3_base64", "") or ""]
    logos_list_html = ""
    for i, logo in enumerate(logos, start=1):
        logo_src = _print_image_src(logo)
        if logo_src:
            logos_list_html += f'<img src="{esc(logo_src)}" loading="eager" decoding="sync" style="width:45px; height:45px; max-width:45px; object-fit:contain; display:block; visibility:visible; opacity:1; -webkit-print-color-adjust:exact; print-color-adjust:exact;" alt="Logo {i}">'
    return f"""
    <div style="display:flex; flex-direction:row; gap:8px; align-items:center; justify-content:flex-start; direction:ltr;">
        {logos_list_html}
    </div>
    """

def generate_qr_code_base64(data_text):
    qr = qrcode.QRCode(version=1, box_size=5, border=1)
    qr.add_data(data_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffered = io.BytesIO()
    img.save(buffered, format="PNG")
    return "data:image/png;base64," + __import__("base64").b64encode(buffered.getvalue()).decode("utf-8")

def _certificate_background_css(sett):
    """Return the certificate page background. Background image is the only frame source."""
    bg_data = sett.get("bg_base64", "") or ""
    if bg_data:
        return f"background-image:url('{bg_data}'); background-repeat:no-repeat; background-position:center center; background-size:100% 100%;"
    return "background:#ffffff; border:1.2mm solid #059669;"


def _certificate_inner_box_css(sett):
    """Return the adjustable inner content box, honoring the saved certificate top margin."""
    raw = sett.get("cert_box_inset", "13mm") or "13mm"
    try:
        value = float(str(raw).replace("mm", "").strip())
    except Exception:
        value = 13.0
    value = max(4.0, min(35.0, value))
    # Certificate pages use a full-bleed background (@page margin:0), so the
    # configured top margin must be applied to the content box, not the page box.
    try:
        profiles = normalized_paper_print_settings(sett.get("paper_print_settings_json", sett.get("paper_print_settings", {})))
        configured_top = float(profiles.get("certificates", {}).get("top", 12) or 12)
    except Exception:
        configured_top = 12.0
    top_value = max(value, min(35.0, configured_top))
    return f"top:{top_value:g}mm;right:{value:g}mm;bottom:{value:g}mm;left:{value:g}mm;"


def _certificate_common_html(inner_content, sett):
    bg_css = _certificate_background_css(sett)
    box_css = _certificate_inner_box_css(sett)
    return f"""
<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<style>
@import url('https://fonts.googleapis.com/css2?family=Cairo:wght@500;700;800;900&family=Reem+Kufi:wght@700&display=swap');
@page {{ size:A4 landscape; margin:0 !important; }}
html,body {{ margin:0 !important; padding:0 !important; width:297mm; height:210mm; }}
body {{ font-family:'Cairo','Tahoma',sans-serif; direction:rtl; overflow:hidden; -webkit-print-color-adjust:exact !important; print-color-adjust:exact !important; }}
.cert-page {{ width:297mm; height:210mm; position:relative; overflow:hidden; margin:0; padding:0; box-sizing:border-box; {bg_css} }}
.cert-inner-box {{ position:absolute; {box_css} box-sizing:border-box; display:flex; flex-direction:column; justify-content:flex-start; overflow:hidden; text-align:center; padding:4mm 7mm 3mm 7mm; }}
.cert-header {{ display:flex !important; flex:0 0 auto; width:100%; justify-content:space-between; align-items:flex-start; direction:rtl; min-height:18mm; margin:0 0 2mm 0; }}
.header-right {{ text-align:right; font-size:11pt; line-height:1.3; font-weight:900; color:#064e3b; max-width:72%; }}
.cert-admin-header {{ display:flex; flex-direction:row; align-items:flex-start; justify-content:space-between; gap:4mm; width:100%; direction:ltr; }}
.cert-admin-logos {{ display:flex; flex:0 0 auto; flex-direction:column; gap:1mm; }}
.cert-admin-hierarchy {{ display:flex; flex:1 1 auto; flex-direction:column; text-align:right; direction:rtl; font-size:9pt; line-height:1.3; font-weight:900; color:#064e3b; }}
.cert-hierarchy-line {{ display:block; width:100%; margin:0 0 0.8mm 0; }}
.cert-scope-target-line {{ margin-top:1mm; }}
.cert-logos {{ text-align:left; flex:0 0 auto; }}
.cert-body {{ flex:0 0 auto; min-height:0; width:100%; display:flex; flex-direction:column; justify-content:flex-start; align-items:center; overflow:hidden; }}
h1.cert-main-title {{ font-family:'Reem Kufi','Amiri','Cairo',serif; color:#047857; font-size:32pt; line-height:1.05; margin:0 0 2mm 0; font-weight:700; }}
.cert-prefix-line {{ font-size:18pt; line-height:1.2; color:#374151; font-weight:800; margin:1mm 0 2mm; min-height:7mm; }}
.cert-person-line {{ font-size:25pt; line-height:1.15; color:#064e3b; font-weight:900; margin:1mm 0 3mm; white-space:nowrap; }}
.cert-facility-line {{ font-size:20pt; line-height:1.2; color:#047857; font-weight:900; margin:1mm 0 3mm; white-space:nowrap; }}
.cert-profession-line {{ font-size:16pt; line-height:1.2; color:#374151; font-weight:800; margin:0.5mm 0 1.5mm; white-space:nowrap; min-height:0; }}
.cert-result-row {{ width:94%; display:flex; align-items:center; justify-content:center; gap:10mm; margin-top:2mm; margin-bottom:0; }}
.cert-result {{ font-size:15pt; line-height:1.35; color:#1f2937; font-weight:900; white-space:nowrap; }}
.cert-number {{ font-size:12pt; line-height:1.2; color:#064e3b; font-weight:900; white-space:nowrap; }}
.cert-qr {{ display:flex; align-items:center; gap:2mm; direction:ltr; flex:0 0 auto; }}
.cert-qr img {{ width:18mm; height:18mm; display:block; }}
.cert-code {{ font-size:8pt; font-weight:900; color:#064e3b; white-space:nowrap; }}
.cert-footer {{ flex:0 0 auto; width:100%; margin-top:4mm; }}
.credits-footer-row {{ width:100%; display:flex; justify-content:space-between; align-items:flex-end; direction:rtl; font-size:9.5pt; font-weight:900; color:#065f46; margin-top:2mm; line-height:1.2; }}
.ownership-footer-row {{ width:100%; text-align:center; font-size:8pt; font-weight:800; color:#047857; padding:1.5mm 0; margin-top:1mm; line-height:1.2; border-top:1.2px solid #047857; border-bottom:1.2px solid #047857; box-sizing:border-box; }}
</style>
</head>
<body>
<div class="cert-page">
  <div class="cert-inner-box">
    {inner_content}
  </div>
</div>
</body>
</html>
"""


def _certificate_footer_html():
    return """
<div class="cert-footer">
  <div class="ownership-footer-row">جميع الحقوق محفوظة © 2026 | تطوير Dr/Ahmed.S.Hegazy</div>
  <div class="credits-footer-row">
    <span>مسؤول التدريب</span><span>رئيس القسم</span><span>مدير المتوطنة</span><span>يعتمد: مدير عام الإدارة</span>
  </div>
</div>
"""


def generate_customizable_certificate_html(sid, custom_title=None, custom_notes=None, hierarchy_scope=None):
    """Generate one individual A4-landscape certificate."""
    sett = get_print_settings()
    title_val = "شَهَادَةُ حُضُورِ دَوْرَةٍ تَدْرِيبِيَّةٍ"
    prefix_val = (sett.get("trainee_prefix", "") or "").strip()
    title_role_val = (sett.get("trainee_title", "") or "").strip()

    with db() as c:
        r = c.execute("""SELECT s.*, t.name trainee_name, t.facility, t.profession trainee_profession,
                        e.name template_name, e.exam_type
                        FROM exam_sessions s
                        JOIN trainees t ON t.id=s.trainee_id
                        LEFT JOIN exam_templates e ON e.id=s.template_id
                        WHERE s.id=?""", (sid,)).fetchone()
        if r and not str(r["certificate_id"] or "").strip():
            stable_cert_no = generate_individual_certificate_code(
                sid, r["trainee_id"], r["template_id"], conn=c
            )
            c.execute(
                "UPDATE exam_sessions SET certificate_id=? WHERE id=? AND COALESCE(certificate_id,'')=''",
                (stable_cert_no, int(sid)),
            )
            # Re-read to respect a concurrent writer that may have assigned the code first.
            r = c.execute("""SELECT s.*, t.name trainee_name, t.facility, t.profession trainee_profession,
                            e.name template_name, e.exam_type
                            FROM exam_sessions s
                            JOIN trainees t ON t.id=s.trainee_id
                            LEFT JOIN exam_templates e ON e.id=s.template_id
                            WHERE s.id=?""", (sid,)).fetchone()
    if not r:
        return ""
    enforce_session_access_or_raise(sid)

    name = str(r["trainee_name"] or "").strip()
    prof = str(r["trainee_profession"] or sett.get("trainee_profession", "أخصائي الأمراض المتوطنة") or "").strip()
    facility = str(r["facility"] or "").strip()
    certificate_scope = hierarchy_scope or (json.loads(sett.get("cert_hierarchy_json", "{}") or "{}") if isinstance(sett.get("cert_hierarchy_json", "{}"), str) else (sett.get("cert_hierarchy_json") or {}))
    certificate_target = certificate_target_level_value(certificate_scope, facility)
    score = r["score"] or 0
    max_score = r["max_score"] or 0
    percent = float(r["percent"] or 0)
    status_text = "اجتاز الاختبار بنجاح" if r["passed"] else "لم يجتز الاختبار"
    cert_no = str(r["certificate_id"] or "").strip()
    if not cert_no:
        raise RuntimeError("تعذر حفظ رقم الشهادة؛ أعد المحاولة قبل الطباعة.")
    qr = generate_qr_code_base64(cert_no)


    prefix_html = f"<div class='cert-prefix-line'>{esc(prefix_val)}</div>" if prefix_val else ""
    person_label = " ".join(x for x in [title_role_val, name] if x)

    inner = f"""
<div class="cert-header">
  <div class="header-right">{certificate_hierarchy_header_html(scope=certificate_scope, facility_value=facility)}</div>
  <div class="cert-logos">{render_logos_html(certificate_scope)}</div>
</div>
<div class="cert-body">
  <h1 class="cert-main-title">{esc(title_val)}</h1>
  {prefix_html}
  <div class="cert-person-line" style="color:#b91c1c;">{esc(person_label)}</div>
  <div class="cert-facility-line cert-scope-target-line">{esc(certificate_target)}</div>
  <div class="cert-profession-line">الوظيفة: {esc(prof)}</div>
  <div class="cert-profession-line">{esc(str(sett.get("cert_trainee_extra", "") or "").strip())}</div>
  <div class="cert-result-row">
    <div class="cert-result">النتيجة: {score} / {max_score} ({percent:.1f}%) — {status_text}</div>
    <div class="cert-number">رقم الشهادة: {esc(cert_no)}</div>
    <div class="cert-qr"><img src="{qr}" alt="QR"><span class="cert-code">QR</span></div>
  </div>
</div>
{_certificate_footer_html()}
"""
    return _certificate_common_html(inner, sett)


def generate_facility_certificate_html(facility_name, session_ids, custom_title=None, hierarchy_scope=None):
    """Generate one A4-landscape certificate evaluating an entire facility from submitted reports."""
    sett = get_print_settings()
    title_val = (custom_title or "شهادة تقييم منشأة") or "شهادة تقييم منشأة"
    prefix_val = (sett.get("trainee_prefix", "") or "").strip()

    if not st.session_state.get("logged_in"):
        raise PermissionError("يجب تسجيل دخول الإدارة لإنشاء شهادة تقييم منشأة.")
    rows = []
    with db() as c:
        for sid in session_ids:
            row = c.execute("SELECT s.percent, s.trainee_id, t.facility FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id WHERE s.id=? AND s.status='submitted' AND t.hidden=0", (sid,)).fetchone()
            if row:
                if st.session_state.get("logged_in") and not is_owner():
                    enforce_trainee_scope_or_raise(row["trainee_id"], c)
                if str(row["facility"] or "").strip() != str(facility_name or "").strip():
                    continue
                rows.append(float(row["percent"] or 0))
    if not rows:
        return ""

    avg = sum(rows) / len(rows)

    issued_at = now()
    valid_session_ids = []
    with db() as c:
        for sid in session_ids:
            row = c.execute("SELECT s.id, s.trainee_id, t.facility FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id WHERE s.id=? AND s.status='submitted' AND COALESCE(t.hidden,0)=0", (sid,)).fetchone()
            if not row:
                continue
            # Re-check authorization at the point where session IDs are persisted.
            # The earlier average calculation is not sufficient: a repeated facility
            # name in another administrative branch must not enter this certificate.
            if st.session_state.get("logged_in") and not is_owner():
                enforce_trainee_scope_or_raise(row["trainee_id"], c)
            elif not st.session_state.get("logged_in"):
                raise PermissionError("يجب تسجيل دخول الإدارة لإنشاء شهادة تقييم منشأة.")
            if str(row["facility"] or "").strip() != str(facility_name or "").strip():
                continue
            valid_session_ids.append(int(row["id"]))
        facility_code = None
        for _attempt in range(20):
            candidate = generate_short_certificate_code()
            try:
                c.execute("INSERT INTO facility_certificates(certificate_code, facility_name, session_ids_json, average_percent, issued_at) VALUES(?,?,?,?,?)",
                          (candidate, str(facility_name), json.dumps(valid_session_ids), float(avg), issued_at))
                facility_code = candidate
                break
            except sqlite3.IntegrityError:
                continue
        if not facility_code:
            raise RuntimeError("تعذر إنشاء رقم شهادة منشأة فريد. حاول مرة أخرى.")
    qr = generate_qr_code_base64(facility_code)
    prefix_html = f"<div class='cert-prefix-line'>{esc(prefix_val)}</div>" if prefix_val else ""
    certificate_scope = hierarchy_scope or (json.loads(sett.get("cert_hierarchy_json", "{}") or "{}") if isinstance(sett.get("cert_hierarchy_json", "{}"), str) else (sett.get("cert_hierarchy_json") or {}))
    certificate_target = certificate_target_level_value(certificate_scope, facility_name) or str(facility_name or "").strip()

    inner = f"""
<div class="cert-header">
  <div class="header-right">{certificate_hierarchy_header_html(scope=certificate_scope, facility_value=facility_name)}</div>
  <div class="cert-logos">{render_logos_html(certificate_scope)}</div>
</div>
<div class="cert-body">
  <h1 class="cert-main-title">{esc(title_val)}</h1>
  {prefix_html}
  <div class="cert-profession-line" style="color:#b91c1c; font-size:16pt;">{esc(str(sett.get("cert_facility_section", "") or "").strip())}</div>
  <div class="cert-facility-line cert-scope-target-line" style="color:#b91c1c;">{esc(certificate_target)}</div>
  <div class="cert-profession-line">{esc(str(sett.get("cert_facility_extra", "") or "").strip())}</div>
  <div class="cert-result-row">
    <div class="cert-result">نتيجة تقييم المنشأة: {avg:.1f}%</div>
    <div class="cert-number">رقم الشهادة: {esc(facility_code)}</div>
    <div class="cert-qr"><img src="{qr}" alt="QR"><span class="cert-code">QR</span></div>
  </div>
</div>
{_certificate_footer_html()}
"""
    return _certificate_common_html(inner, sett)


def generate_certificates_batch_html(session_ids, custom_title=None, custom_notes=None, hierarchy_scope=None):
    """Create one print document containing one individual certificate per A4 page."""
    pages = []
    for sid in session_ids:
        one = generate_customizable_certificate_html(
            sid, custom_title, custom_notes, hierarchy_scope=hierarchy_scope
        )
        if not one:
            continue
        body_start = one.find('<body>')
        body_end = one.rfind('</body>')
        if body_start >= 0 and body_end >= 0:
            pages.append(one[body_start + len('<body>'):body_end])
    if not pages:
        return ""
    return f"""
<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="UTF-8">
<style>@page {{ size:A4 landscape; margin:0 !important; }} html,body {{margin:0!important;padding:0!important;width:297mm;}} body {{-webkit-print-color-adjust:exact!important;print-color-adjust:exact!important;}} .cert-page {{page-break-after:always!important;break-after:page!important;}} .cert-page:last-child {{page-break-after:avoid!important;break-after:avoid-page!important;}}</style></head><body>{''.join(pages)}</body></html>"""

def generate_trainee_exam_sheet_html(sid):
    if not st.session_state.get("logged_in"):
        raise PermissionError("طباعة نموذج الإجابة متاحة للإدارة المصرح لها فقط.")
    sett = get_print_settings()
    line_sp = sett.get("line_spacing", 1.25)
    with db() as c:
        s = c.execute("""SELECT s.*, t.name trainee_name, t.facility, t.profession trainee_profession, e.name template_name, COALESCE(NULLIF(s.exam_stage,''), e.exam_type) AS exam_type FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id LEFT JOIN exam_templates e ON e.id=s.template_id WHERE s.id=?""", (sid,)).fetchone()
        if not s:
            return ""
        # Server-side scope enforcement is mandatory before loading any result details.
        enforce_session_access_or_raise(sid, c)
        enforce_trainee_scope_or_raise(s["trainee_id"], c)
        rows = c.execute("""SELECT eq.*, q.question, q.options_json, q.answer FROM exam_questions eq JOIN questions q ON q.id=eq.question_id WHERE eq.session_id=? ORDER BY eq.position""", (sid,)).fetchall()
    q_html_content = ""
    for idx, r in enumerate(rows, start=1):
        try:
            opts = json.loads(r["options_json"])
        except (TypeError, ValueError):
            opts = ["نعم", "لا"]
        try:
            order = json.loads(r["option_order_json"])
        except (TypeError, ValueError):
            order = list(range(len(opts)))
        disp_opts = [opts[i] for i in order]
        selected_opt_idx = r["selected_option"]
        correct_ans_idx = r["answer"]
        is_correct = r["is_correct"]
        raw_q_text = r["question"]
        
        opts_html = '<table style="display:table!important;table-layout:fixed;border-collapse:separate;border-spacing:0 0.5mm;width:100%;"><tbody>'
        for o_idx, opt_text in enumerate(disp_opts):
            orig_opt_index = order[o_idx]
            is_selected = (selected_opt_idx is not None and orig_opt_index == int(selected_opt_idx))
            is_true_ans = (orig_opt_index == int(correct_ans_idx))
            style_bg = "#f8fafc"
            border_color = "#e2e8f0"
            icon_str = "🔲"
            if is_true_ans:
                style_bg = "#dcfce7"
                border_color = "#059669"
                icon_str = "✅"
            elif is_selected and not is_true_ans:
                style_bg = "#fee2e2"
                border_color = "#dc2626"
                icon_str = "❌"
            opts_html += f'<tr style="display:table-row!important;page-break-inside:avoid;"><td style="display:table-cell!important;box-sizing:border-box;width:100%;padding:0.5mm 1mm;background:{style_bg};border:1px solid {border_color};border-radius:2px;font-size:6pt;line-height:1.25;white-space:normal;overflow-wrap:anywhere;">{icon_str} {esc(opt_text)}</td></tr>'

        opts_html += '</tbody></table>'

        if str(raw_q_text or "").startswith("IMAGE:"):
            img_uri, q_text_clean = split_image_question(raw_q_text)
            if img_uri:
                content_inner_html = f'''
                <div style="display: flex; flex-direction: row; gap: 4mm; align-items: flex-start; width: 100%;">
                    <div style="flex: 1; min-width: 0;">{opts_html}</div>
                    <div style="width: 32mm; flex-shrink: 0; text-align: center;">
                        <img src="{esc(img_uri)}" loading="eager" decoding="sync" style="max-height: 18mm; max-width: 32mm; object-fit: contain; border-radius: 2px; border: 1px solid #cbd5e1; display: block; margin: auto;">
                    </div>
                </div>
                '''
            else:
                content_inner_html = opts_html
        else:
            q_text_clean = raw_q_text
            content_inner_html = opts_html

        q_text_clean = clean_question_text(q_text_clean)
        status_badge = '<span style="color: green; font-weight: bold;">صحيح</span>' if is_correct else '<span style="color: red; font-weight: bold;">خاطئ</span>'
        q_html_content += f"""
        <div style="margin: 0; padding: 0.6mm 1.2mm; background:#ffffff; border:1px solid #059669; border-radius:4px; box-sizing:border-box; width:100%; height:30mm; min-height:30mm; max-height:30mm; overflow:hidden; display:flex; flex-direction:column; justify-content:flex-start; page-break-inside:avoid; break-inside:avoid;">
            <div style="font-weight: bold; color: #065f46; margin-bottom: 0.3px; font-size: 6pt; line-height: 1.0; height: 7.5mm; overflow: hidden;">({idx}) {esc(q_text_clean)} | النتيجة: {status_badge}</div>
            <div style="margin-top: 0px; padding-right: 0px; flex-grow: 1;">{content_inner_html}</div>
        </div>
        """
    score_val, max_score_val, percent_val = s["score"] or 0, s["max_score"] or 0, s["percent"] or 0.0
    return f"""
    <!DOCTYPE html>
    <html lang="ar" dir="rtl">
    <head>
    <meta charset="UTF-8">
    <style>
    @page {{ size: A4 landscape; margin: 10mm 8mm 18mm 8mm !important; }}
    body {{ font-family: 'Cairo', 'Tahoma', sans-serif; background: #ffffff; color: #111827; margin: 0 !important; padding: 0 !important; direction: rtl; -webkit-print-color-adjust: exact; line-height: {line_sp}; }}
    .report-wrapper {{ width: 281mm; max-width: 281mm; margin: 0 auto !important; padding: 0 !important; position: relative; }}
    h2 {{ text-align: center; color: #047857; font-size: 9pt; margin: 0 0 2px 0 !important; padding-top: 0 !important; line-height: {line_sp}; }}
    .tpl-info {{ background: #f0fdf4; border: 1px dashed #059669; padding: 2mm 6px; border-radius: 4px; margin-top: 2mm !important; margin-bottom: 2mm; font-size: 6pt; font-weight: bold; color: #065f46; text-align: center; line-height: {line_sp}; }}
    .questions-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); grid-auto-rows: minmax(25mm, auto); align-items: stretch; gap: 2mm; width: 100%; }}
    .exam-question-card {{ display:flex !important; flex-direction:column; box-sizing:border-box; width:100%; min-width:0; min-height:25mm; height:100%; overflow:visible; padding:1.5mm; margin:0; background:#fff; border:1px solid #059669; border-radius:4px; page-break-inside:avoid; break-inside:avoid; }}
    .exam-question-text {{ display:block !important; flex:0 0 auto; width:100%; font-size:6pt; font-weight:900; line-height:1.25; color:#065f46; margin:0 0 1.2mm 0; white-space:normal; overflow-wrap:anywhere; }}
    .exam-question-answers {{ display:block !important; width:100%; min-width:0; }}
    .exam-answer-options {{ display:block !important; width:100% !important; max-width:100% !important; white-space:normal !important; }}
    .exam-answer-option {{ display:block !important; float:none !important; clear:both !important; position:static !important; box-sizing:border-box !important; width:100% !important; padding:0.5mm 1mm; margin:0 0 0.5mm 0 !important; background:#f8fafc; border:1px solid #e2e8f0; border-radius:2px; font-size:6pt; font-weight:700; line-height:1.25; white-space:normal !important; overflow-wrap:anywhere; break-inside:avoid; page-break-inside:avoid; }}
    .exam-answer-break {{ display:block !important; height:0; line-height:0; }}
    </style>
    </head>
    <body>
    <div class="report-wrapper">
        <h2>نتيجة امتحان المتدرب: {esc(s['trainee_name'])}</h2>
        <div class="tpl-info">
            اسم المتدرب: {esc(s['trainee_name'])} | الدرجة: {score_val} / {max_score_val} | النسبة: {percent_val:.1f}% | الحالة: {('مجتاز' if s['passed'] else 'غير مجتاز') if s['passed'] is not None else 'لم تحدد'}<br>
            الوظيفة: {esc(s['trainee_profession'] if s['trainee_profession'] is not None else '')} | النموذج: {esc(s['template_name'] or 'اختبار معتمد')}
        </div>
        <div class="questions-grid">
            {q_html_content}
        </div>
    </div>
    </body>
    </html>
    """

def generate_all_trainee_exam_sheets_html(session_ids):
    """Combine saved individual examinee sheets into one printable HTML document."""
    styles = []
    pages = []
    for session_id in session_ids:
        document = generate_trainee_exam_sheet_html(session_id)
        if not document:
            continue
        style_match = re.search(r"<style\b[^>]*>(.*?)</style>", document, flags=re.I | re.S)
        body_match = re.search(r"<body\b[^>]*>(.*?)</body>", document, flags=re.I | re.S)
        if style_match:
            styles.append(style_match.group(1))
        if body_match:
            pages.append(body_match.group(1))
    if not pages:
        return ""
    page_break = "<div style='page-break-after:always;break-after:page;'></div>"
    return (
        "<!DOCTYPE html><html lang='ar' dir='rtl'><head><meta charset='UTF-8'>"
        + "<style>" + "\n".join(styles) + "</style></head><body>"
        + page_break.join(pages)
        + "</body></html>"
    )


def generate_staff_signature_table_html(scope=None, title="كشف العاملين والتوقيع"):
    """Build a printable staff roster matching the selected administrative hierarchy."""
    scope = dict(scope or {})
    selected_keys = (
        ("scope_governorate", "governorate"),
        ("scope_authority", "authority"),
        ("scope_center", "center"),
        ("scope_administration", "administration"),
        ("scope_facility", "facility_name"),
    )
    with db() as c:
        staff_rows = [dict(r) for r in c.execute(
            "SELECT id, name, profession, facility FROM trainees "
            "WHERE COALESCE(hidden,0)=0 ORDER BY name COLLATE NOCASE"
        ).fetchall()]

    active_hierarchy = get_hierarchical_data(include_hidden=False)
    if any(str(scope.get(k) or "").strip() for k, _ in selected_keys):
        scoped_hierarchy = [
            h for h in active_hierarchy
            if all(
                not str(scope.get(scope_key) or "").strip()
                or str(h.get(hierarchy_key) or "").strip() == str(scope.get(scope_key) or "").strip()
                for scope_key, hierarchy_key in selected_keys
            )
        ]
        staff_rows = [
            person for person in staff_rows
            if any(trainee_matches_hierarchy(person.get("facility"), h) for h in scoped_hierarchy)
        ]

    body_rows = []
    for idx, person in enumerate(staff_rows, start=1):
        body_rows.append(
            "<tr>"
            f"<td>{idx}</td>"
            f"<td style='text-align:right'>{esc(person.get('name') or '')}</td>"
            f"<td>{esc(person.get('profession') or '')}</td>"
            "<td style='height:9mm'>&nbsp;</td>"
            "</tr>"
        )
    if not body_rows:
        body_rows.append(
            "<tr><td>1</td><td style='text-align:right;height:9mm'>&nbsp;</td>"
            "<td>&nbsp;</td><td style='height:9mm'>&nbsp;</td></tr>"
        )

    return f"""
    <section class="staff-signature-roster" style="margin-top:7mm; page-break-inside:auto; break-inside:auto;">
      <h3 style="text-align:center; margin:0 0 3mm; font-size:10pt; color:#047857;">{esc(title)}</h3>
      <table style="width:100%; border-collapse:collapse; font-size:8pt;">
        <thead><tr>
          <th style="border:1px solid #64748b; padding:5px; width:8%;">م</th>
          <th style="border:1px solid #64748b; padding:5px; width:38%;">اسم العامل</th>
          <th style="border:1px solid #64748b; padding:5px; width:29%;">الوظيفة</th>
          <th style="border:1px solid #64748b; padding:5px; width:25%;">التوقيع</th>
        </tr></thead>
        <tbody>{''.join(body_rows)}</tbody>
      </table>
    </section>
    """


def report_chart_html(title, labels, values, suffix="", compact=False):
    """Create a self-contained, printable vertical-column chart for report printouts."""
    safe_labels = list(labels or [])
    safe_values = list(values or [])
    count = min(len(safe_labels), len(safe_values))
    pairs = []
    for i in range(count):
        try:
            number = float(safe_values[i] or 0)
        except (TypeError, ValueError):
            number = 0.0
        # Chart labels should identify the actual target facility/unit, not its full hierarchy path.
        label = workplace_last_level(safe_labels[i])
        pairs.append((label, number))

    max_value = max([abs(value) for _, value in pairs] or [0.0])
    columns = []
    for label, value in pairs:
        height = 0.0 if max_value == 0 else min(100.0, abs(value) / max_value * 100.0)
        shown_value = f"{value:,.1f}" if value % 1 else f"{value:,.0f}"
        if compact:
            columns.append(
                "<div style='min-width:0;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;padding:1px;'>"
                f"<div style='font-weight:800;font-size:6pt;white-space:nowrap;margin-bottom:2px'>{esc(shown_value)}{esc(suffix)}</div>"
                "<div style='height:42px;width:100%;max-width:42px;display:flex;align-items:flex-end;justify-content:center;border-bottom:1px solid #64748b;'>"
                f"<div style='height:{height:.2f}%;width:70%;min-height:{'2px' if value else '0'};background:#059669;border-radius:3px 3px 0 0;'></div>"
                "</div>"
                f"<div style='font-weight:700;text-align:center;overflow-wrap:anywhere;word-break:break-word;font-size:5.2pt;line-height:1.05;margin-top:3px'>{esc(label)}</div>"
                "</div>"
            )
        else:
            columns.append(
                "<div style='min-width:0;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;'>"
                f"<div style='font-weight:800;font-size:8pt;white-space:nowrap;margin-bottom:4px'>{esc(shown_value)}{esc(suffix)}</div>"
                "<div style='height:180px;width:100%;max-width:72px;display:flex;align-items:flex-end;justify-content:center;border-bottom:1px solid #64748b;'>"
                f"<div style='height:{height:.2f}%;width:70%;min-height:{'2px' if value else '0'};background:#059669;border-radius:4px 4px 0 0;'></div>"
                "</div>"
                f"<div style='font-weight:700;text-align:center;overflow-wrap:anywhere;word-break:break-word;font-size:7pt;margin-top:7px'>{esc(label)}</div>"
                "</div>"
            )
    if not columns:
        chart_body = "<p style='text-align:center;color:#64748b'>لا توجد بيانات للرسم البياني.</p>"
    else:
        if compact:
            # Dense, fixed-column layout keeps the complete facilities chart on one A4 landscape page.
            chart_columns = min(8, max(1, count))
            chart_body = (
                f"<div style='display:grid;grid-template-columns:repeat({chart_columns},minmax(0,1fr));grid-auto-rows:76px;gap:3px 5px;align-items:stretch;padding:3px 2px 1px;'>"
                + "".join(columns)
                + "</div>"
            )
        else:
            chart_body = (
                "<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(90px,1fr));gap:12px;align-items:stretch;min-height:240px;padding:8px 4px 4px;'>"
                + "".join(columns)
                + "</div>"
            )
    if compact:
        return (
            "<div dir=\'rtl\' style=\"font-family:'Cairo','Tahoma',sans-serif;padding:5px 7px;border:1px solid #cbd5e1;border-radius:5px;page-break-inside:avoid;break-inside:avoid;\">"
            f"<h3 style='text-align:center;color:#047857;font-size:9pt;margin:0 0 3px'>{esc(title)}</h3>"
            f"{chart_body}</div>"
        )
    return (
        "<div dir=\'rtl\' style=\"font-family:'Cairo','Tahoma',sans-serif;padding:12px;border:1px solid #cbd5e1;border-radius:6px;\">"
        f"<h3 style='text-align:center;color:#047857;margin:0 0 14px'>{esc(title)}</h3>"
        f"{chart_body}</div>"
    )


def generate_general_report_html(title, content_html, target_pages=1, header_text=None, include_staff_signature=False, include_hierarchy_header=True):
    """Build a general printable report. Signature roster is opt-in, never appended to result tables by default."""
    sett = get_print_settings()
    line_sp = sett.get("line_spacing", 1.25)
    report_scope = st.session_state.get("_last_hierarchy_scope", {})
    if not isinstance(report_scope, dict) or not any(str(v or "").strip() for v in report_scope.values()):
        try:
            report_scope = json.loads(sett.get("report_hierarchy_json", "{}") or "{}")
        except Exception:
            report_scope = {}
    has_report_scope = isinstance(report_scope, dict) and any(str(v or "").strip() for v in report_scope.values())
    header_html = hierarchy_header_html(report_scope if (include_hierarchy_header and has_report_scope) else {})
    target_html = hierarchy_target_html(report_scope, fallback_to_saved=True) if include_hierarchy_header and has_report_scope else ""
    roster_html = generate_staff_signature_table_html(report_scope if has_report_scope else {}) if include_staff_signature else ""
    printable_content = content_html + roster_html
    return f"""
    <!DOCTYPE html>
    <html lang="ar" dir="rtl">
    <head>
    <meta charset="UTF-8">
    <style>
    @page {{ size: A4 landscape; margin: 10mm 8mm 18mm 8mm !important; }}
    body {{ font-family: 'Cairo', 'Tahoma', sans-serif; background: #ffffff; color: #111827; margin: 0 !important; padding: 0 !important; direction: rtl; -webkit-print-color-adjust: exact; line-height: {line_sp}; }}
    .report-wrapper {{ width: 281mm; max-width: 281mm; margin: 0 auto !important; padding: 0 !important; position: relative; }}
    .print-admin-header {{ display:flex; flex-direction:row; align-items:flex-start; justify-content:space-between; gap:5mm; width:100%; margin:0; padding:0; border:0; box-sizing:border-box; direction:ltr; }}
    .print-admin-logos {{ display:flex; flex:0 0 auto; flex-direction:row; align-items:flex-start; justify-content:flex-start; gap:2mm; min-width:16mm; }}
    .print-admin-hierarchy {{ flex:1; text-align:right; font-size:6.5pt; font-weight:700; line-height:1.25; color:#1f2937; }}
    .print-hierarchy-line {{ margin:0 0 0.5mm 0; }} .print-hierarchy-label {{ color:#475569; font-weight:900; }}
    .print-target-line {{ box-sizing:border-box; width:50%; margin:1.5mm auto 0 auto; padding:1.2mm 2mm; border:1px solid #065f46; border-radius:1.5mm; text-align:center; color:#065f46; font-size:8.5pt; font-weight:900; }}
    h2 {{ text-align: center; color: #047857; font-size: 10pt; margin: 0 0 2px 0 !important; padding-top: 0 !important; line-height: {line_sp}; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 2px; font-size: 6pt; }}
    th, td {{ border: 1px solid #cbd5e1; padding: 3px 5px; text-align: center; line-height: {line_sp}; page-break-inside: avoid; break-inside: avoid; }}
    th {{ background-color: #059669; color: white; font-weight: bold; }}
    tr {{ page-break-inside: avoid; break-inside: avoid; }}
    tr:nth-child(even) {{ background-color: #f0fdf4; }}
    </style>
    </head>
    <body>
    <div class="report-wrapper">
        {header_html}
        <h2>{esc(title)}</h2>
        {target_html}
        <div style="text-align: left; font-size: 6pt; color: #6b7280; margin-bottom: 2px;">تاريخ الإصدار: {now_cairo().strftime('%Y-%m-%d %I:%M %p')}</div>
        {printable_content}
    </div>
    </body>
    </html>
    """

def generate_action_plan_report_html(title, content_html, target_pages=1, header_text=None, hierarchy_scope=None):
    sett = get_print_settings()
    line_sp = sett.get("line_spacing", 1.25)
    plan_scope = hierarchy_scope or st.session_state.get("_last_hierarchy_scope", {}) or {}
    has_plan_scope = isinstance(plan_scope, dict) and any(str(v or "").strip() for v in plan_scope.values())
    header_html = hierarchy_header_html(plan_scope if has_plan_scope else {})
    target_html = hierarchy_target_html(plan_scope) if has_plan_scope else ""
    roster_html = generate_staff_signature_table_html(plan_scope if has_plan_scope else {})
    printable_content = content_html + roster_html
    return f"""
    <!DOCTYPE html>
    <html lang="ar" dir="rtl">
    <head>
    <meta charset="UTF-8">
    <style>
    @page {{ size: A4 landscape; margin: 10mm 8mm 18mm 8mm !important; }}
    body {{ font-family: 'Cairo', 'Tahoma', sans-serif; background: #ffffff; color: #111827; margin: 0 !important; padding: 0 !important; direction: rtl; -webkit-print-color-adjust: exact; line-height: {line_sp}; }}
    .report-wrapper {{ width: 281mm; max-width: 281mm; margin: 0 auto !important; padding: 0 !important; position: relative; }}
    .print-admin-header {{ display:flex; flex-direction:row; align-items:flex-start; justify-content:space-between; gap:5mm; width:100%; margin:0; padding:0; border:0; box-sizing:border-box; direction:ltr; }}
    .print-admin-logos {{ display:flex; flex:0 0 auto; flex-direction:row; align-items:flex-start; justify-content:flex-start; gap:2mm; min-width:16mm; }}
    .print-admin-hierarchy {{ flex:1; text-align:right; font-size:6.5pt; font-weight:700; line-height:1.25; color:#1f2937; }}
    .print-hierarchy-line {{ margin:0 0 0.5mm 0; }} .print-hierarchy-label {{ color:#475569; font-weight:900; }}
    .print-target-line {{ box-sizing:border-box; width:50%; margin:1.5mm auto 0 auto; padding:1.2mm 2mm; border:1px solid #065f46; border-radius:1.5mm; text-align:center; color:#065f46; font-size:8.5pt; font-weight:900; }}
    h2 {{ text-align: center; color: #047857; font-size: 10pt; margin: 0 0 2px 0 !important; padding-top: 0 !important; line-height: {line_sp}; }}
    </style>
    </head>
    <body>
    <div class="report-wrapper">
        {header_html}
        <h2>{esc(title)}</h2>
        {target_html}
        <div style="text-align: left; font-size: 6pt; color: #6b7280; margin-bottom: 2px;">تاريخ الإصدار: {now_cairo().strftime('%Y-%m-%d %I:%M %p')}</div>
        {printable_content}
    </div>
    </body>
    </html>
    """

def generate_exam_template_print_html(template_id, hierarchy_scope=None):
    if not st.session_state.get("logged_in"):
        raise PermissionError("طباعة نموذج الاختبار متاحة للإدارة المصرح لها فقط.")
    sett = get_print_settings()
    line_sp = sett.get("line_spacing", 1.25)
    with db() as c:
        tpl = c.execute("SELECT * FROM exam_templates WHERE id=?", (template_id,)).fetchone()
        if not tpl:
            return ""
        t_dict = dict(tpl)
    questions_list = choose_questions(t_dict)
    # Use the selected print scope for this exam template. Keep the existing
    # target-facility line, but show the parent hierarchy names without labels.
    exam_scope = dict(hierarchy_scope or {})
    if not any(str(v or "").strip() for v in exam_scope.values()):
        exam_scope = {k: t_dict.get(k, "") for k in (
            "scope_authority", "scope_directorate_section", "scope_administration",
            "scope_administration_section", "scope_facility", "scope_governorate", "scope_center"
        )}
    exam_header_html = hierarchy_header_html(exam_scope)
    # Remove the labels preceding each hierarchy name; preserve the target line as-is.
    exam_header_html = re.sub(r'<span class="print-hierarchy-label">.*?</span>\s*', '', exam_header_html)
    q_html_content = ""
    for idx, q in enumerate(questions_list, start=1):
        try:
            opts = json.loads(q["options_json"])
        except (TypeError, ValueError):
            opts = ["نعم", "لا"]
        raw_q_text = q["question"]
        
        # Normalize option data for template printing: remove blank/duplicate options
        # while preserving order, and cap the displayed choices at four.
        normalized_opts = []
        seen_opts = set()
        for opt in (opts if isinstance(opts, list) else []):
            opt_text = str(opt).strip()
            opt_key = re.sub(r"\s+", " ", opt_text).casefold()
            if not opt_text or opt_key in seen_opts:
                continue
            seen_opts.add(opt_key)
            normalized_opts.append(opt_text)
            if len(normalized_opts) >= 4:
                break
        # Each answer is a block-level row (not inline/flex/grid) to prevent
        # browsers from placing multiple answers on the same line when printing.
        # Use a one-column HTML table: unlike flex/grid or inline elements, table rows
        # remain separate lines in both browser rendering and print engines.
        opts_html = '<div class="exam-answer-options">' + "".join(
            f'<div class="exam-answer-option">🔲 {esc(opt)}</div>' for opt in normalized_opts
        ) + '</div>'
        
        if str(raw_q_text or "").startswith("IMAGE:"):
            img_uri, q_text_clean = split_image_question(raw_q_text)
            if img_uri:
                content_inner_html = f'''
                <div style="display: flex; flex-direction: row; gap: 4mm; align-items: flex-start; width: 100%;">
                    <div style="flex: 1; min-width: 0;">{opts_html}</div>
                    <div style="width: 32mm; flex-shrink: 0; text-align: center;">
                        <img src="{esc(img_uri)}" loading="eager" decoding="sync" style="max-height: 18mm; max-width: 32mm; object-fit: contain; border-radius: 2mm; border: 1px solid #cbd5e1; display: block; margin: auto;">
                    </div>
                </div>
                '''
            else:
                content_inner_html = opts_html
        else:
            q_text_clean = raw_q_text
            content_inner_html = opts_html

        q_text_clean = clean_question_text(q_text_clean)
        q_html_content += f"""
        <div class="exam-question-card">
            <div class="exam-question-text">({idx}) {esc(q_text_clean)}</div>
            <div class="exam-question-answers">{content_inner_html}</div>
        </div>
        """
    return f"""
    <!DOCTYPE html>
    <html lang="ar" dir="rtl">
    <head>
    <meta charset="UTF-8">
    <style>
    @page {{ size: A4 portrait; margin: 10mm 8mm 18mm 8mm !important; }}
    body {{ font-family: 'Cairo', 'Tahoma', sans-serif; background: #ffffff; color: #111827; margin: 0 !important; padding: 0 !important; direction: rtl; -webkit-print-color-adjust: exact; line-height: {line_sp}; }}
    .report-wrapper {{ width: 194mm; max-width: 194mm; margin: 0 auto !important; padding: 0 !important; position: relative; }}
    .print-admin-header {{ display:flex; flex-direction:row; align-items:flex-start; justify-content:space-between; gap:4mm; width:100%; margin:0 0 2mm 0; padding:0; box-sizing:border-box; direction:ltr; }}
    .print-admin-logos {{ display:flex; flex:0 0 auto; flex-direction:row; align-items:flex-start; justify-content:flex-start; gap:2mm; min-width:13mm; }}
    .print-admin-hierarchy {{ flex:1; text-align:right; font-size:6pt; font-weight:700; line-height:1.25; color:#1f2937; }}
    .print-hierarchy-line {{ margin:0 0 0.5mm 0; }}
    .print-target-line {{ box-sizing:border-box; width:50%; margin:1.5mm auto 0 auto; padding:1.2mm 2mm; border:1px solid #065f46; border-radius:1.5mm; text-align:center; color:#065f46; font-size:8.5pt; font-weight:900; }}
    h2 {{ text-align: center; color: #047857; font-size: 9pt; margin: 0 0 2px 0 !important; padding-top: 0 !important; line-height: {line_sp}; }}
    .tpl-info {{ background: #f0fdf4; border: 1px dashed #059669; padding: 2mm 6px; border-radius: 4px; margin-top: 2mm !important; margin-bottom: 2mm; font-size: 6pt; font-weight: bold; color: #065f46; text-align: center; line-height: {line_sp}; }}
    .questions-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); grid-auto-rows: minmax(25mm, auto); align-items: stretch; gap: 2mm; width: 100%; }}
    .exam-question-card {{ display:flex !important; flex-direction:column; box-sizing:border-box; width:100%; min-width:0; min-height:25mm; height:100%; overflow:visible; padding:1.5mm; margin:0; background:#fff; border:1px solid #059669; border-radius:4px; page-break-inside:avoid; break-inside:avoid; }}
    .exam-question-text {{ display:block !important; flex:0 0 auto; width:100%; font-size:6pt; font-weight:900; line-height:1.25; color:#065f46; margin:0 0 1.2mm 0; white-space:normal; overflow-wrap:anywhere; }}
    .exam-question-answers {{ display:block !important; width:100%; min-width:0; }}
    .exam-answer-options {{ display:block !important; width:100% !important; max-width:100% !important; white-space:normal !important; }}
    .exam-answer-option {{ display:block !important; float:none !important; clear:both !important; position:static !important; box-sizing:border-box !important; width:100% !important; padding:0.5mm 1mm; margin:0 0 0.5mm 0 !important; background:#f8fafc; border:1px solid #e2e8f0; border-radius:2px; font-size:6pt; font-weight:700; line-height:1.25; white-space:normal !important; overflow-wrap:anywhere; break-inside:avoid; page-break-inside:avoid; }}
    .exam-answer-break {{ display:block !important; height:0; line-height:0; }}
    </style>
    </head>
    <body>
    <div class="report-wrapper">
        {exam_header_html}
        <h2>{esc(t_dict['name'])}</h2>
        {hierarchy_target_html(exam_scope)}
        <div class="tpl-info">
            مدة الاختبار: {t_dict['duration_minutes']} د | نسبة النجاح: {t_dict['pass_percent']}% | إجمالي الأسئلة: {len(questions_list)}
        </div>
        <div class="questions-grid">
            {q_html_content}
        </div>
    </div>
    </body>
    </html>
    """

def render_print_button_only(html_content, label_prefix=""):
    print_sett = get_print_settings()
    is_cert = ("شهاد" in label_prefix) or ("certificate" in label_prefix.lower())


    label_lower = str(label_prefix or "").lower()
    paper_profiles = normalized_paper_print_settings(print_sett.get("paper_print_settings_json", print_sett.get("paper_print_settings", {})))
    if is_cert:
        profile_key = "certificates"
    elif "نموذج امتحان" in label_prefix or "نماذج الامتحان" in label_prefix:
        profile_key = "exam_templates"
    elif "محضر تدريب" in label_prefix:
        profile_key = "training_minutes"
    elif "خطة عمل" in label_prefix:
        profile_key = "action_plans"
    elif "قاعدة بيانات المتدربين" in label_prefix:
        profile_key = "trainee_database"
    elif any(term in label_prefix for term in ("تقرير نتيجة الممتحن", "نتائج جميع الممتحنين")):
        profile_key = "exam_results"
    elif any(term in label_prefix for term in ("نموذج إجابة الامتحان", "نموذج الإجابة", "نموذج الاجابة", "ورقة الإجابة", "ورقة الاجابة")):
        profile_key = "answer_sheets"
    else:
        profile_key = "reports"
    profile = paper_profiles.get(profile_key, default_paper_print_settings()["reports"])
    page_orientation = profile.get("orientation", "landscape")
    chosen_orient = "رأسي (Portrait)" if page_orientation == "portrait" else "أفقي (Landscape)"
    page_size = profile.get("paper", "A4")
    _top_mm = float(profile.get("top", 12) or 12)
    # Answer-sheet printing must retain a visible top margin even if an older
    # saved print profile accidentally stored zero after a previous CSS change.
    if profile_key == "answer_sheets":
        _top_mm = max(_top_mm, 12.0)
    m_top = f'{_top_mm:g}mm'
    m_right = f'{profile.get("right", 8)}mm'
    _bottom_mm = float(profile.get("bottom", 16) or 16)
    if profile_key == "answer_sheets":
        # The answer-sheet footer follows the final line in normal document flow,
        # so it does not need a large fixed-footer reservation at the page bottom.
        _bottom_mm = max(_bottom_mm, 12.0)
    m_bottom = f'{_bottom_mm:g}mm'
    m_left = f'{profile.get("left", 8)}mm'
    font_size = profile.get("font_size", 9)
    profile_line_spacing = profile.get("line_spacing", print_sett.get("line_spacing", 1.15))
    
    if is_cert:
        repeated_print_css = """
        <style>
        @page {
            size: A4 landscape;
            margin: 0 !important;
        }
        @media print {
            html, body, body * {
                font-weight: bold !important;
            }
            html, body {
                margin: 0 !important;
                padding: 0 !important;
                width: 297mm !important;
                height: 210mm !important;
                -webkit-print-color-adjust: exact !important;
                print-color-adjust: exact !important;
            }
            .cert-page {
                page-break-after: always !important;
                break-after: page !important;
            }
            .cert-page:last-child {
                page-break-after: avoid !important;
                break-after: avoid-page !important;
            }
        }
        </style>
        """
    else:
        repeated_print_css = f"""
        <style>
        @import url('https://fonts.googleapis.com/css2?family=Noto+Naskh+Arabic:wght@400;500;600;700&display=swap');
        html, body, body * {{
            font-family: 'Noto Naskh Arabic', 'Amiri', 'Traditional Arabic', serif !important;
        }}
        /* Make all printed text bold without changing the app interface. */
        html, body, body * {{ font-weight: bold !important; }}
        html, body {{ font-size: {font_size}pt !important; }}
        body {{ line-height: {profile_line_spacing} !important; }}
        p, li {{ font-size: {max(7, font_size - 0.5)}pt; }}
        table {{ font-size: {max(7, font_size - 0.5)}pt; }}
        th, td {{ line-height: {profile_line_spacing}; }}
        .report-wrapper {{ width: 100% !important; max-width: 100% !important; box-sizing: border-box !important; }}
        .print-admin-header {{ position:static !important; top:auto !important; left:auto !important; right:auto !important; display:flex !important; flex-direction:row !important; align-items:flex-start !important; justify-content:space-between !important; gap:5mm !important; width:100% !important; margin:0 0 2mm 0 !important; padding:0 !important; border:0 !important; box-sizing:border-box !important; direction:ltr !important; z-index:auto !important; page-break-inside:avoid; break-inside:avoid; }}
        .print-admin-logos {{ display:flex !important; visibility:visible !important; opacity:1 !important; flex:0 0 auto !important; flex-direction:row !important; align-items:flex-start !important; justify-content:flex-start !important; gap:2mm !important; min-width:16mm; }}
        .print-admin-hierarchy {{ visibility:visible !important; opacity:1 !important; flex:1 !important; text-align:right !important; direction:rtl !important; font-size:6.5pt !important; font-weight:700 !important; line-height:1.25 !important; color:#1f2937 !important; }}
        .print-hierarchy-line {{ margin:0 0 0.5mm 0 !important; }} .print-hierarchy-label {{ color:#475569 !important; font-weight:900 !important; }}
        .print-target-line {{ box-sizing:border-box !important; width:50% !important; margin:1.5mm auto 0 auto !important; padding:1.2mm 2mm !important; border:1px solid #065f46 !important; border-radius:1.5mm !important; text-align:center !important; color:#065f46 !important; font-size:8.5pt !important; font-weight:900 !important; }}
        .print-admin-logos img {{ width:13mm !important; height:13mm !important; object-fit:contain !important; display:block !important; visibility:visible !important; opacity:1 !important; }}
        @page {{
            size: {page_size} {page_orientation};
            /* !important is not valid for page-margin declarations in print CSS. */
            margin: {m_top} {m_right} {m_bottom} {m_left};
        }}
        @media print {{
            html, body {{
                margin: 0 !important;
                padding: 0 !important;
                -webkit-print-color-adjust: exact !important;
                print-color-adjust: exact !important;
            }}
            body {{
                counter-reset: page;
                margin-top: 0 !important;
            }}
            .report-wrapper {{
                margin-top: 0 !important;
                /* The hierarchy/logo block stays in normal document flow, so the title
                   automatically moves down when the block or the top page margin grows. */
                padding-top: 0 !important;
                box-sizing: border-box !important;
            }}
            .print-footer-dynamic {{
                position: fixed !important;
                left: 0 !important;
                right: 0 !important;
                bottom: 0 !important;
                inset-inline: 0 !important;
                display: block !important;
                width: 100% !important;
                background: #ffffff !important;
                border: 1px solid #a9f4ff; border-top: 2px solid #bdfaff; border-radius: 10px 10px 0 0;
                margin: 0 !important;
                padding: 3px 4px !important;
                font-family: 'Cairo', Tahoma, sans-serif;
                font-size: 7pt;
                font-weight: 900;
                color: #065f46;
                box-sizing: border-box;
                page-break-inside: avoid !important;
                break-inside: avoid !important;
            }}
            .print-footer-container {{
                display: block !important;
                position: fixed !important;
                left: 0 !important;
                right: 0 !important;
                bottom: 0 !important;
                margin: 0 !important;
                page-break-inside: avoid !important;
                break-inside: avoid !important;
            }}
            .report-wrapper {{
                margin-bottom: 0 !important;
                padding-bottom: 0 !important;
                overflow: visible !important;
                /* Let long reports flow across page boundaries instead of reserving
                   the remaining half-page for an oversized wrapper. */
                page-break-inside: auto !important;
                break-inside: auto !important;
                height: auto !important;
                min-height: 0 !important;
                max-height: none !important;
            }}
            /* Some report bodies are wrapped in sections or tables carrying an
               inherited/inline avoid-break rule. Those rules can push the entire
               remaining block to the next page and leave a large blank area. */
            .report-wrapper > section,
            .report-wrapper > article,
            .report-wrapper > table,
            .report-wrapper > form,
            .report-wrapper > main,
            .report-wrapper > .report-content,
            .report-wrapper > .report-body {{
                page-break-inside: auto !important;
                break-inside: auto !important;
                height: auto !important;
                min-height: 0 !important;
                max-height: none !important;
            }}
            .report-wrapper table {{
                page-break-inside: auto !important;
                break-inside: auto !important;
                max-height: none !important;
            }}
            .page-number-box {{
                counter-increment: page;
            }}
            .page-number-box::after {{
                content: "صفحة " counter(page);
            }}
            .print-footer-top-row {{
                display: flex !important;
                justify-content: space-between !important;
                align-items: center !important;
                width: 100% !important;
                direction: rtl !important;
                font-size: 7.5pt;
                font-weight: 800;
                color: #047857;
                border-bottom: 1px dotted #059669;
                padding-bottom: 2px;
                margin-bottom: 2px;
            }}
            .print-footer-bottom-row {{
                display: flex !important;
                justify-content: space-between !important;
                align-items: center !important;
                width: 100% !important;
                direction: rtl !important;
                font-size: 8pt;
                font-weight: 900;
                color: #065f46;
            }}
        }}
        .print-footer-dynamic {{
            position: static !important;
            inset: auto !important;
            width: 100% !important;
            background: #ffffff !important;
            border: 1px solid #a9f4ff; border-top: 2px solid #bdfaff; border-radius: 16px 16px 0 0;
            margin-top: 6mm;
            padding: 6px 4px;
            font-family: 'Cairo', Tahoma, sans-serif;
            font-size: 8pt;
            font-weight: 900;
            color: #065f46;
            box-sizing: border-box;
        }}
        .print-footer-top-row {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            width: 100%;
            direction: rtl;
            font-size: 7.5pt;
            font-weight: 800;
            color: #047857;
            border-bottom: 1px dotted #059669;
            padding-bottom: 2px;
            margin-bottom: 2px;
        }}
        .print-footer-bottom-row {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            width: 100%;
            direction: rtl;
            font-size: 8pt;
            font-weight: 900;
            color: #065f46;
        }}
        @media print {{
            /* Answer-sheet footer belongs after the final line of content, not at a
               fixed vertical position on every physical page. */
            .print-footer-container.answer-sheet-footer {{
                /* Keep answer-sheet footer in document flow, directly after the final text line. */
                position: static !important;
                inset: auto !important;
                top: auto !important; left: auto !important; right: auto !important; bottom: auto !important;
                float: none !important;
                clear: both !important;
                width: 100% !important;
                margin: 6mm 0 0 0 !important;
                z-index: auto !important; background: #fff !important;
                display: block !important; box-sizing: border-box !important;
                page-break-inside: avoid !important; break-inside: avoid !important;
            }}
            .print-footer-container.answer-sheet-footer .print-footer-dynamic {{
                position: static !important; inset: auto !important;
                margin: 0 !important; padding: 2px 4px !important;
                border-radius: 0 !important; font-size: 6pt !important; line-height: 1.1 !important;
                box-shadow: none !important;
            }}
            .print-footer-container.answer-sheet-footer .print-footer-top-row {{
                padding-bottom: 1px !important; margin-bottom: 1px !important; font-size: 6pt !important;
            }}
            .print-footer-container.answer-sheet-footer .print-footer-bottom-row {{
                font-size: 6pt !important; line-height: 1.1 !important;
            }}
            /* Explicit answer-sheet layout: preserve a real top print margin,
               keep the hierarchy/logo header in normal flow, and put the footer
               immediately after the final content line. */
            @page {{
                margin-top: 15mm;
                margin-bottom: 12mm;
            }}
            body:has(.print-footer-container.answer-sheet-footer) {{
                margin: 0 !important;
                padding: 0 !important;
            }}
            .report-wrapper:has(.print-admin-header) {{
                margin-top: 0 !important;
                padding-top: 0 !important;
            }}
            .print-admin-header {{
                display: flex !important;
                visibility: visible !important;
                opacity: 1 !important;
                position: static !important;
                top: auto !important; right: auto !important; bottom: auto !important; left: auto !important;
                margin: 0 0 4mm 0 !important;
                break-inside: avoid !important;
                page-break-inside: avoid !important;
            }}
            .print-footer-container.answer-sheet-footer {{
                position: static !important;
                top: auto !important; right: auto !important; bottom: auto !important; left: auto !important;
                inset: auto !important;
                display: block !important;
                float: none !important;
                clear: both !important;
                margin: 6mm 0 0 0 !important;
                break-inside: avoid !important;
                page-break-inside: avoid !important;
            }}
        }}
        </style>
        """
        if not is_cert and 'class="print-admin-header"' not in html_content:
            _scope_for_print_header = st.session_state.get("_last_hierarchy_scope", {}) or {}
            # On a print-only screen the active session scope may be empty; fall back
            # to the saved hierarchy so the administrative header does not disappear.
            if not any(str(v or "").strip() for v in _scope_for_print_header.values()):
                try:
                    _saved_print_scope = get_print_settings().get("report_hierarchy_json", "{}")
                    _saved_print_scope = json.loads(_saved_print_scope or "{}") if isinstance(_saved_print_scope, str) else (_saved_print_scope or {})
                    if isinstance(_saved_print_scope, dict):
                        _scope_for_print_header = _saved_print_scope
                except Exception:
                    pass
            _print_header_html = hierarchy_header_html(_scope_for_print_header)
            if _print_header_html:
                if '<div class="report-wrapper">' in html_content:
                    html_content = html_content.replace('<div class="report-wrapper">', '<div class="report-wrapper">' + _print_header_html, 1)
                elif "<body>" in html_content:
                    html_content = html_content.replace("<body>", "<body>" + _print_header_html, 1)

        footer_bar_html = f"""
        <div class="print-footer-container{' answer-sheet-footer' if profile_key == "answer_sheets" else ""}">
            <div class="print-footer-dynamic">
                <div class="print-footer-top-row">
                    <div style="text-align: center; width: 100%; font-size: 6pt;">جميع الحقوق محفوظة © 2026 | تطوير Dr/Ahmed.S.Hegazy</div>
                </div>
                <div class="print-footer-bottom-row">
                    <span>مسؤول التدريب</span>
                    <span>رئيس القسم</span>
                    <span>مدير المتوطنة</span>
                    <span>يعتمد: مدير عام الإدارة</span>
                </div>
            </div>
        </div>
        """
        if "</body>" in html_content:
            html_content = html_content.replace("</body>", footer_bar_html + "</body>")
        else:
            html_content += footer_bar_html

    if "</head>" in html_content:
        html_content = html_content.replace("</head>", repeated_print_css + "</head>", 1)
    else:
        html_content = repeated_print_css + html_content

    encoded_html = json.dumps(html_content)
    
    js_code = """
    <div style="margin: 4px 0;">
        <button onclick="printDoc()" style="width: 100%; background-color: #059669; color: white; padding: 8px 12px; border: none; border-radius: 6px; font-weight: bold; cursor: pointer; font-family: 'Cairo', sans-serif; font-size: 11pt;">
            🖨 طباعة / حفظ المستند (""" + page_size + """ """ + chosen_orient + """ - """ + label_prefix + """)
        </button>
    </div>
    <script>
    function printDoc() {
        var win = window.open('', '_blank');
        var styledHtml = """ + encoded_html + """;
        win.document.open();
        win.document.write(styledHtml);
        win.document.close();
        win.document.title = 'محضر وتقارير البرنامج';
        
        // عدد الصفحات يُحدد تلقائياً بواسطة محرك الطباعة حسب طول المحتوى.
        // لا يوجد أي حد ثابت لعدد الصفحات أو قص للمحتوى.

        win.focus();
        setTimeout(function(){
            win.print();
        }, 600);
    }
    </script>
    """
    components.html(js_code, height=100)




for k, v in {"logged_in": False, "username": "", "role": "", "permissions": [], "trainee_id": "", "trainee_name": "", "exam_session_id": None, "last_result_id": None, "form_key": 0, "add_success_msg": "", "active_admin_tab": "🏠 الرئيسية", "scanned_cert_code": ""}.items():
    if k not in st.session_state:
        st.session_state[k] = v

def header():
    header_html = f"""
    <style>
    .electric-box {{
        background: linear-gradient(145deg, rgba(0,188,231,.96) 0%, rgba(0,137,202,.97) 48%, rgba(0,103,177,.96) 100%);
        color: #ffffff; backdrop-filter: blur(12px) saturate(1.25); -webkit-backdrop-filter: blur(12px) saturate(1.25);
        width: 100%; max-width: 100%; padding: 20px 28px; border-radius: 28px; text-align: center;
        margin-bottom: 20px; font-family: 'Cairo', sans-serif; box-sizing: border-box;
        border: 2px solid #b8faff;
        box-shadow: inset 0 3px 10px rgba(255,255,255,.68), inset 0 -10px 18px rgba(0,54,120,.2), 0 0 0 3px rgba(50,226,255,.32), 0 5px 16px rgba(0,92,150,.22);
    }}
    </style>
    <div class="electric-box">
        <div style="display:flex;justify-content:center;align-items:center;gap:8px;flex-wrap:nowrap;margin:0 auto 12px;">
            <!-- دودة -->
            <span role="img" aria-label="دودة" title="دودة" style="width:44px;height:44px;min-width:44px;border-radius:14px;display:flex;align-items:center;justify-content:center;background:linear-gradient(145deg,#fff7ed,#ffedd5);border:1px solid rgba(255,255,255,.95);box-shadow:0 8px 18px rgba(0,52,100,.18),inset 0 1px 0 #fff;">
                <svg width="32" height="32" viewBox="0 0 48 48" aria-hidden="true" style="display:block" fill="none" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M6 32c3-8 8-10 13-6s8 7 12 2 5-12 11-11" stroke="#be185d" stroke-width="3" opacity=".22"/>
                    <path d="M7 31c2-5 5-7 8-6s4 5 8 6 6-1 8-5 5-8 10-8" stroke="#e11d48" stroke-width="10"/>
                    <path d="M7 31c2-5 5-7 8-6s4 5 8 6 6-1 8-5 5-8 10-8" stroke="#fb7185" stroke-width="7"/>
                    <path d="M14 25l-1 5M22 29l-1 5M31 25l3 3" stroke="#be123c" stroke-width="1.8"/>
                    <circle cx="41" cy="18" r="5.5" fill="#fb7185" stroke="#be123c" stroke-width="1.8"/>
                    <circle cx="42.5" cy="16.5" r="1" fill="#fff" stroke="none"/><circle cx="39.5" cy="16.5" r="1" fill="#fff" stroke="none"/>
                </svg>
            </span>
            <!-- ميكروسكوب -->
            <span role="img" aria-label="ميكروسكوب" title="ميكروسكوب" style="width:44px;height:44px;min-width:44px;border-radius:14px;display:flex;align-items:center;justify-content:center;background:linear-gradient(145deg,#ecfeff,#cffafe);border:1px solid rgba(255,255,255,.95);box-shadow:0 8px 18px rgba(0,52,100,.18),inset 0 1px 0 #fff;">
                <svg width="32" height="32" viewBox="0 0 48 48" aria-hidden="true" style="display:block" fill="none" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M17 8l7-3 9 15-7 4z" fill="#38bdf8" stroke="#075985" stroke-width="2.2"/>
                    <path d="M29 22l-5 3" stroke="#075985" stroke-width="3"/>
                    <path d="M25 25l-5 7a8 8 0 0 0 14 7l3-5" stroke="#0e7490" stroke-width="4.5"/>
                    <path d="M17 31h9M12 40h28" stroke="#075985" stroke-width="3.5"/>
                    <path d="M13 30a12 12 0 0 0 12 12" stroke="#22c55e" stroke-width="2.5"/>
                    <circle cx="18" cy="12" r="2" fill="#fff" stroke="none"/>
                </svg>
            </span>
            <!-- حلزون -->
            <span role="img" aria-label="حلزون" title="حلزون" style="width:44px;height:44px;min-width:44px;border-radius:14px;display:flex;align-items:center;justify-content:center;background:linear-gradient(145deg,#f5f3ff,#ede9fe);border:1px solid rgba(255,255,255,.95);box-shadow:0 8px 18px rgba(0,52,100,.18),inset 0 1px 0 #fff;">
                <svg width="32" height="32" viewBox="0 0 48 48" aria-hidden="true" style="display:block" fill="none" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M7 34c0-5 4-8 9-8h13c5 0 8 3 8 7v3H10c-2 0-3-1-3-2z" fill="#4ade80" stroke="#15803d" stroke-width="2.2"/>
                    <path d="M33 27l1-8M39 28l2-7" stroke="#15803d" stroke-width="2.4"/>
                    <circle cx="34" cy="18" r="2.4" fill="#fff" stroke="#15803d" stroke-width="1.4"/><circle cx="41" cy="20" r="2.2" fill="#fff" stroke="#15803d" stroke-width="1.4"/>
                    <path d="M10 28a12 12 0 1 1 24 0" fill="#fb923c" stroke="#9a3412" stroke-width="2.3"/>
                    <path d="M22 17a7 7 0 1 0 0 14 4 4 0 1 0-4-4" stroke="#fef3c7" stroke-width="2.8"/>
                    <path d="M15 37h24" stroke="#15803d" stroke-width="2.5"/>
                </svg>
            </span>
            <!-- قرص علاج -->
            <span role="img" aria-label="قرص علاج" title="قرص علاج" style="width:44px;height:44px;min-width:44px;border-radius:14px;display:flex;align-items:center;justify-content:center;background:linear-gradient(145deg,#fdf2f8,#fce7f3);border:1px solid rgba(255,255,255,.95);box-shadow:0 8px 18px rgba(0,52,100,.18),inset 0 1px 0 #fff;">
                <svg width="32" height="32" viewBox="0 0 48 48" aria-hidden="true" style="display:block" fill="none" stroke-linecap="round" stroke-linejoin="round">
                    <g transform="rotate(-38 24 24)">
                        <rect x="12" y="6" width="24" height="36" rx="12" fill="#fff" stroke="#be185d" stroke-width="2.4"/>
                        <path d="M12 24h24v6a12 12 0 0 1-24 0z" fill="#fb7185" stroke="none"/>
                        <path d="M12 24h24" stroke="#be185d" stroke-width="2"/>
                        <path d="M18 13h12" stroke="#f9a8d4" stroke-width="2.5"/>
                    </g>
                    <path d="M35 8l2-2M39 13h3M8 37l-2 2" stroke="#db2777" stroke-width="2.2"/>
                </svg>
            </span>
        </div>
        <div style="font-size: 19px; color: #ffffff; font-weight: 900; line-height: 1.3; margin-bottom: 4px; word-wrap: break-word;">مرحباً بك في بوابة تقييم واختبار العاملين بالأمراض المتوطنة</div>
        <div style="display: flex; justify-content: center; align-items: center; gap: 12px; flex-wrap: wrap;">
            <span style="font-size: 12px; font-weight: bold; background: rgba(255,255,255,0.2); color: #ffffff; padding: 2px 10px; border-radius: 12px;">System V1.0</span>
            <span id="live-clock-display" style="font-size: 13px; font-weight: bold; color: #e2e8f0;">جاري تحميل الوقت...</span>
        </div>
    </div>
    <script>
    function updateLiveClock() {{
        const options = {{ timeZone: 'Africa/Cairo', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true }};
        const formatter = new Intl.DateTimeFormat('ar-EG', options);
        try {{
            document.getElementById('live-clock-display').innerHTML = "" + formatter.format(new Date()) + "";
        }} catch(e) {{
            document.getElementById('live-clock-display').innerHTML = "" + new Date().toLocaleString() + "";
        }}
    }}
    updateLiveClock();
    setInterval(updateLiveClock, 1000);
    </script>
    """
    components.html(header_html, height=245, scrolling=False)

def decode_qr_from_camera_image(uploaded_image):
    """Decode a QR code from a photo captured with Streamlit's camera widget."""
    if uploaded_image is None:
        return None, ""
    try:
        from PIL import Image as PILImage
        pil_image = PILImage.open(uploaded_image).convert("RGB")

        try:
            import cv2
            import numpy as np
            detector = cv2.QRCodeDetector()
            decoded, points, _ = detector.detectAndDecode(np.array(pil_image))
            if decoded and decoded.strip():
                return decoded.strip(), ""
        except Exception:
            pass
        try:
            from pyzbar.pyzbar import decode
            found = decode(pil_image)
            if found:
                return found[0].data.decode("utf-8", errors="replace").strip(), ""
        except Exception:
            pass
        return None, "لم يتم التعرف على QR في الصورة. تأكد من وضوح الرمز وحاول مرة أخرى، أو أدخل الكود يدوياً."
    except Exception as exc:
        return None, f"تعذر قراءة الصورة: {exc}"


def verification_portal_view():
    header()
    st.markdown("### 🔍 صفحة التحقق الرقمي من صحة الشهادات والبيانات الواردة")
    st.info("وجّه كاميرا الجهاز إلى QR الخاص بالشهادة والتقط صورة واضحة، أو ارفع صورة محفوظة. سيتم استخراج الكود ثم التحقق منه في قاعدة البيانات.")
    camera_photo = st.camera_input("📷 مسح QR بالكاميرا")
    uploaded_qr_img = st.file_uploader("📥 أو ارفع صورة QR للشهادة:", type=["png", "jpg", "jpeg"], key="certificate_qr_upload")
    qr_image = camera_photo if camera_photo is not None else uploaded_qr_img
    if qr_image is not None:
        try:
            from PIL import Image as PILImage
            img_pil = PILImage.open(qr_image)
            st.image(img_pil, caption="الصورة الملتقطة / المرفوعة", width=200)
            decoded_code, decode_error = decode_qr_from_camera_image(qr_image)
            if decoded_code:

                parsed_code = decoded_code.strip()
                if parsed_code.lower().startswith(("http://", "https://")):
                    parsed_code = parsed_code.rstrip("/").split("/")[-1].split("?")[0]
                st.session_state["scanned_cert_code"] = parsed_code
                st.success("✅ تم مسح QR واستخراج كود الشهادة. جارٍ التحقق من قاعدة البيانات.")
            elif decode_error:
                st.warning(decode_error)
        except Exception as e:
            st.error(f"عذراً، تعذر فتح الصورة: {e}")
    search_cert_code = st.text_input("رقم الشهادة أو كود التحقق:", value=st.session_state.get("scanned_cert_code", ""), key="certificate_verification_code")
    cert_to_verify = None
    if search_cert_code.strip():
        cert_code_clean = search_cert_code.strip().upper()
        facility_cert_to_verify = None
        with db() as c:
            legacy_session_id = cert_code_clean.replace("ELX-", "").lstrip("0") or "0"
            cert_to_verify = c.execute("""SELECT s.*, t.name trainee_name, t.facility, t.profession trainee_profession, e.name template_name, COALESCE(NULLIF(s.exam_stage,''), e.exam_type) AS exam_type FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id LEFT JOIN exam_templates e ON e.id=s.template_id WHERE UPPER(COALESCE(s.certificate_id,''))=? AND t.hidden=0""", (cert_code_clean,)).fetchone()
            # Preserve compatibility with legacy numeric/ELX session-number lookups.
            if not cert_to_verify and (cert_code_clean.isdigit() or cert_code_clean.startswith("ELX-")):
                cert_to_verify = c.execute("""SELECT s.*, t.name trainee_name, t.facility, t.profession trainee_profession, e.name template_name, COALESCE(NULLIF(s.exam_stage,''), e.exam_type) AS exam_type FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id LEFT JOIN exam_templates e ON e.id=s.template_id WHERE s.id=? AND t.hidden=0""", (legacy_session_id,)).fetchone()
            if not cert_to_verify:
                facility_cert_to_verify = c.execute("SELECT * FROM facility_certificates WHERE UPPER(certificate_code)=? AND COALESCE(verification_status,'valid')='valid'", (cert_code_clean,)).fetchone()
        if facility_cert_to_verify:
            fr = facility_cert_to_verify
            try:
                session_ids_for_cert = json.loads(fr["session_ids_json"] or "[]")
            except Exception:
                session_ids_for_cert = []
            st.markdown(f"""
            <div style="background:#f0fdf4;border:2px solid #059669;padding:20px;border-radius:12px;margin-top:15px;">
              <h3 style="color:#065f46;margin-top:0;">✅ شهادة منشأة مسجلة وصحيحة</h3>
              <p style="font-size:9pt;color:#111827;line-height:1.8;">
                🏥 <b>اسم المنشأة:</b> {esc(fr['facility_name'])}<br>
                📊 <b>نتيجة تقييم المنشأة وقت الإصدار:</b> {float(fr['average_percent'] or 0):.1f}%<br>
                👥 <b>عدد نتائج التقييم المسجلة بالشهادة:</b> {len(session_ids_for_cert)}<br>
                🔖 <b>رقم الشهادة الرسمي:</b> {esc(fr['certificate_code'])}<br>
                ⏰ <b>تاريخ الإصدار:</b> {esc(fr['issued_at'])}
              </p>
            </div>
            """, unsafe_allow_html=True)
        elif cert_to_verify:
            r = cert_to_verify
            status_str = "معتمدة وصحيحة بنسبة 100%" if r["passed"] else "غير اجتياز / غير معتمدة"
            score_val, max_score_val, percent_val = r["score"] or 0, r["max_score"] or 0, r["percent"] or 0.0
            st.markdown(f"""
            <div style="background: #f0fdf4; border: 2px solid #059669; padding: 20px; border-radius: 12px; margin-top: 15px;">
                <h3 style="color: #065f46; margin-top: 0;">✅ نتيجة التحقق وصحة البيانات الواردة:</h3>
                <p style="font-size: 9pt; color: #111827; line-height: 1.6;">
                    👤 <b>اسم المتدرب:</b> {esc(r['trainee_name'])}<br>
                    🩺 <b>الوظيفة / التخصص:</b> {esc(r['trainee_profession'] if r['trainee_profession'] is not None else '')}<br>
                    🏥 <b>جهة العمل والمنشأة:</b> {esc(r['facility'])}<br>
                    📋 <b>اسم الاختبار:</b> {esc(r['template_name'] or 'اختبار معتمد')} ({esc(r['exam_type'] or 'قبل التدريب')})<br>
                    📊 <b>الدرجة والنسبة المئوية:</b> {score_val} / {max_score_val} ({percent_val:.1f}%)<br>
                    🏷 <b>حالة الاعتماد:</b> <b style="color: {'green' if r['passed'] else 'red'};">{status_str}</b><br>
                    🔖 <b>رقم الشهادة الرسمي:</b> <span style="font-weight: bold; color: #065f46;">{esc(r['certificate_id'] or '')}</span><br>
                    ⏰ <b>تاريخ إصدار الاعتماد:</b> {esc(r['submitted_at'] or r['started_at'] or '')}
                </p>
            </div>
            """, unsafe_allow_html=True)
            verification_doc_html = f"""
            <!DOCTYPE html>
            <html lang="ar" dir="rtl">
            <head>
            <meta charset="UTF-8">
            <style>
            @page {{ size: A4 landscape; margin: 15mm; }}
            body {{ font-family: 'Cairo', 'Tahoma', sans-serif; background: #ffffff; color: #111827; margin: 0; padding: 10mm; direction: rtl; -webkit-print-color-adjust: exact; }}
            .doc-wrapper {{ max-width: 200mm; margin: auto; border: 3px double #059669; padding: 15mm; border-radius: 10mm; position: relative; }}
            h2 {{ text-align: center; color: #047857; margin-bottom: 5px; }}
            .meta-table {{ width: 100%; border-collapse: collapse; margin-top: 15mm; font-size: 9pt; }}
            .meta-table th, .meta-table td {{ border: 1px solid #cbd5e1; padding: 8px 12px; text-align: right; }}
            .meta-table th {{ background-color: #059669; color: white; }}
            </style>
            </head>
            <body>
            <div class="doc-wrapper">
                <h2>وثيقة إثبات صحة البيانات والاعتماد الرسمي</h2>
                <div style="text-align: center; font-size: 7pt; color: #6b7280; margin-bottom: 15mm;">صادر عن نظام تقييم واختبار العاملين بالأمراض المتوطنة</div>
                <table class="meta-table">
                    <tr><th>اسم المتدرب</th><td>{esc(r['trainee_name'])}</td></tr>
                    <tr><th>الوظيفة / التخصص</th><td>{esc(r['trainee_profession'] if r['trainee_profession'] is not None else '')}</td></tr>
                    <tr><th>جهة العمل</th><td>{esc(workplace_last_level(r['facility']))}</td></tr>
                    <tr><th>اسم النموذج</th><td>{esc(r['template_name'] or 'اختبار معتمد')}</td></tr>
                    <tr><th>النتيجة والنسبة</th><td>{score_val} / {max_score_val} ({percent_val:.1f}%)</td></tr>
                    <tr><th>حالة التحقق</th><td style="color: green; font-weight: bold;">{status_str}</td></tr>
                    <tr><th>رقم الشهادة</th><td><span style="font-weight: bold; color: #065f46;">{r['certificate_id']}</span></td></tr>
                    <tr><th>تاريخ الاعتماد</th><td>{r['submitted_at'] or r['started_at']}</td></tr>
                </table>
            </div>
            </body>
            </html>
            """
            st.markdown("<br>", unsafe_allow_html=True)
            render_print_button_only(verification_doc_html, f"توثيق صحة شهادة {r['certificate_id']}")
        elif search_cert_code.strip():
            st.warning("⚠ عذراً، لم نتمكن من العثور على شهادة بهذا الكود. تأكد من صحة رقم الشهادة.")
    st.markdown("<br>", unsafe_allow_html=True)
    if st.button("العودة لتسجيل الدخول / الرئيسية"):
        st.session_state.show_verification_portal = False
        st.rerun()

def _reset_hier_admin_and_facility():
    st.session_state["hier_manage_administration"] = "-- اختر الإدارة --"
    st.session_state["hier_manage_facility_id"] = None

def _reset_hier_facility():
    st.session_state["hier_manage_facility_id"] = None

def login_portal():
    header()
    col_v_btn1, col_v_btn2 = st.columns([3, 1])
    with col_v_btn2:
        if st.button("🔍 التحقق من شهادة (QR)", use_container_width=True):
            st.session_state.show_verification_portal = True
            st.rerun()

    # Defer hierarchy and print-settings reads until registration is actually opened.
    # The public login page should not query large hierarchy tables just to show login fields.

    if "login_portal_section" not in st.session_state:
        st.session_state.login_portal_section = ""
    st.markdown("<style>div.stButton > button {min-height: 3.2rem; font-weight: 800 !important;} .portal-gap {height: 22px;}</style>", unsafe_allow_html=True)

    if st.button("🔐 تسجيل دخول الامتحان", key="portal_exam_button", use_container_width=True, type="primary" if st.session_state.login_portal_section == "exam" else "secondary"):
        st.session_state.login_portal_section = "" if st.session_state.login_portal_section == "exam" else "exam"
        st.rerun()
    if st.session_state.login_portal_section == "exam":
            st.markdown("### 🔐 التسجيل ودخول الامتحان")
            st.info("بعد اعتماد تسجيلك من الإدارة، أدخل الرقم القومي المسجل فقط.")
            with st.form("trainee_national_id_login", clear_on_submit=True):
                nid_login = st.text_input("الرقم القومي:", max_chars=14, placeholder="أدخل الرقم القومي المسجل")
                if st.form_submit_button("🚪 دخول الامتحان", use_container_width=True):
                    digits_nid = normalize_national_id(nid_login)
                    if not is_valid_egyptian_national_id(digits_nid):
                        st.error("❌ الرقم القومي غير صحيح. أدخل 14 رقماً صحيحة.")
                    else:
                        tr = trainee_by_national_id(digits_nid)
                        if not tr:
                            st.error("❌ لم يتم العثور على تسجيل بهذا الرقم القومي.")
                        elif str(tr.get("status") or "").strip().lower() not in {"approved", "active", "completed"}:
                            st.error("⏳ هذا الرقم القومي غير معتمد لدخول الامتحان حتى الآن. يرجى مراجعة الإدارة.")
                        elif not str(tr.get("facility") or "").strip() or not str(tr.get("profession") or "").strip():
                            st.error("❌ بيانات الرقم القومي غير مرتبطة بهيكل إداري ومهنة. يرجى مراجعة الإدارة لتصحيح التسجيل.")
                        else:
                            # Resume only if both the exam timer and administrative
                            # schedule deadline are still valid. Finalize expired sessions
                            # before discovering a new scheduled template.
                            active_session = None
                            resumable_session = None
                            with db() as c:
                                active_session = c.execute(
                                    "SELECT * FROM exam_sessions "
                                    "WHERE trainee_id=? AND status='active' ORDER BY id DESC LIMIT 1",
                                    (int(tr["id"]),),
                                ).fetchone()
                                if active_session:
                                    if not _finalize_expired_active_session(c, active_session):
                                        resumable_session = dict(active_session)
                                    else:
                                        # Commit finalization before continuing to new-template discovery.
                                        c.commit()
                            if resumable_session:
                                st.session_state.trainee_id = tr["id"]
                                st.session_state.trainee_name = tr["name"]
                                st.session_state.trainee_template_override = int(resumable_session["template_id"])
                                st.session_state.exam_session_id = int(resumable_session["id"])
                                st.session_state.last_result_id = None
                                st.rerun()
                                st.stop()
                            # No resumable session: discover the scheduled template from
                            # profession, hierarchy and schedule before creating a new attempt.
                            matched_template = find_scheduled_template_for_trainee(
                                tr["id"], tr.get("assigned_template_id")
                            )
                            if not matched_template:
                                st.error("❌ لا يوجد نموذج امتحان مخصص ومجدول لمطابقة هيكلك الإداري ومهنتك في الوقت الحالي. إذا كنت بدأت امتحاناً بالفعل، راجع الإدارة لاستعادة الجلسة.")
                            else:
                                st.session_state.trainee_id = tr["id"]
                                st.session_state.trainee_name = tr["name"]
                                st.session_state.trainee_template_override = int(matched_template["id"])
                                st.session_state.exam_session_id = None
                                st.session_state.last_result_id = None
                                st.rerun()


    st.markdown('<div class="portal-gap"></div>', unsafe_allow_html=True)
    if st.button("📝 تسجيل أول مرة", key="portal_register_button", use_container_width=True, type="primary" if st.session_state.login_portal_section == "register" else "secondary"):
        st.session_state.login_portal_section = "" if st.session_state.login_portal_section == "register" else "register"
        st.rerun()
    if st.session_state.login_portal_section == "register":
            # These datasets are needed only for the registration cascade, not admin login
            # or trainee exam login. Keep the projection cached by its own short-lived helper.
            hier_data = get_hierarchy_linked_projection_rows(include_hidden=False)
            print_st = get_print_settings()
            professions_list = print_st.get("professions_list", ["أخصائي الأمراض المتوطنة", "طبيب بيطري", "أخصائي ميكروبيولوجي", "فني صحي متوطنة", "فني تمريض", "مسؤول وحدة متوطنة", "مراقب صحي", "أخصائي پاراتاسيتولوجي (طفيليات متوطنة)"])
            st.markdown("### 📝 تسجيل الممتحن لأول مرة")
            st.markdown("""<style>
            div[data-testid="stVerticalBlock"]:has(> div [data-testid="stForm"]#trainee_first_registration) {gap: 1rem;}
            .st-key-trainee_first_registration [data-testid="stTextInput"] input {min-height: 3rem; font-size: 1rem;}
            .st-key-trainee_first_registration [data-testid="stFormSubmitButton"] button {min-height: 3.25rem; font-size: 1.05rem; font-weight: 800;}
            </style>""", unsafe_allow_html=True)
            st.info("اختر موقع العمل من مستويات الهيكل الإداري بالترتيب. ستظهر المهن والأفراد وفقًا للمسار الإداري المختار ومستوى الربط المحفوظ.")
            # اختيار الهيكل الإداري تدريجيًا من الأعلى إلى الأسفل.
            st.markdown("##### 📍 1. اختر الهيكل الإداري من الأعلى إلى الأسفل:")
            st.text_input("جمهورية مصر العربية", value="جمهورية مصر العربية", disabled=True, key="reg_country_fixed")
            st.text_input("وزارة الصحة والسكان", value="وزارة الصحة والسكان", disabled=True, key="reg_ministry_fixed")
            sel_auth = sel_dir_section = sel_admin = sel_admin_section = sel_fac = ""
            selected_hierarchy_row = None
            selected_path = {}
            facility_final_str = ""
            if not hier_data:
                st.warning("⚠ لا توجد بيانات مسجلة في الهيكل الإداري حاليًا. يرجى إضافتها من لوحة التحكم أولًا.")
            else:
                _reg_rows = [dict(x) for x in hier_data]
                _reg_levels = [
                    ("authority", "المديرية / الجهة", "reg_cascade_authority_v2"),
                    ("directorate_section", "قسم المديرية", "reg_cascade_directorate_section_v2"),
                    ("administration", "الإدارة", "reg_cascade_administration_v2"),
                    ("administration_section", "قسم الإدارة", "reg_cascade_administration_section_v2"),
                    ("facility_name", "المنشأة", "reg_cascade_facility_v2"),
                ]
                for _field, _label, _base_key in _reg_levels:
                    _values = hierarchy_ordered_unique(
                        str(r.get(_field) or "").strip() for r in _reg_rows
                        if str(r.get(_field) or "").strip()
                    )
                    # اربط حالة كل قائمة بالمسار الأب المختار حتى لا تحتفظ
                    # قائمة فرعية باختيار قديم عند تغيير المديرية/الإدارة.
                    _parent_signature = tuple((k, selected_path.get(k, "")) for k in selected_path)
                    _widget_key = f"{_base_key}_{abs(hash(_parent_signature))}"
                    _chosen = st.selectbox(_label + ":", ["— اختر —"] + _values, key=_widget_key)
                    if _chosen == "— اختر —":
                        break
                    selected_path[_field] = _chosen
                    _reg_rows = [r for r in _reg_rows if str(r.get(_field) or "").strip() == _chosen]
                    if not _reg_rows:
                        break
                sel_auth = selected_path.get("authority", "")
                sel_dir_section = selected_path.get("directorate_section", "")
                sel_admin = selected_path.get("administration", "")
                sel_admin_section = selected_path.get("administration_section", "")
                sel_fac = selected_path.get("facility_name", "")
                if selected_path and _reg_rows:
                    # يقبل التسجيل عند أي مستوى إداري اختاره المستخدم؛ لا يشترط
                    # النزول حتى المنشأة، مع حفظ المسار المختار كما هو.
                    selected_hierarchy_row = dict(_reg_rows[0])
                    selected_hierarchy_parts = [selected_path.get(k, "") for k in (
                        "authority", "directorate_section", "administration",
                        "administration_section", "facility_name"
                    ) if selected_path.get(k, "")]
                    facility_final_str = " - ".join(
                        ["جمهورية مصر العربية", "وزارة الصحة والسكان"] + selected_hierarchy_parts
                    )
                    st.caption("سيتم تسجيلك على المستوى الإداري المحدد، دون اشتراط استكمال المستويات التابعة حتى المنشأة.")
            # اعرض فقط المهن التي تتقاطع نطاقاتها المحفوظة مع مسار الهيكل المختار.
            hierarchy_field_to_scope = {
                "authority": "scope_authority",
                "directorate_section": "scope_directorate_section",
                "administration": "scope_administration",
                "administration_section": "scope_administration_section",
                "facility_name": "scope_facility",
            }
            _selected_level_order = ["authority", "directorate_section", "administration", "administration_section", "facility_name"]
            selected_depth = max((_selected_level_order.index(k) for k in selected_path), default=-1)
            with db() as c:
                all_profession_links = [dict(r) for r in c.execute("SELECT * FROM profession_hierarchy_links ORDER BY profession, id").fetchall()]
            # ضمّ المهن المحفوظة في روابط الهيكل إلى قاموس المهن؛ فقد تكون المهنة
            # مربوطة إداريًا لكنها غير موجودة في قائمة إعدادات الطباعة القديمة.
            _linked_professions = hierarchy_ordered_unique(
                str(x.get("profession") or "").strip() for x in all_profession_links
                if str(x.get("profession") or "").strip()
            )
            _profession_options = hierarchy_ordered_unique(list(professions_list) + _linked_professions)
            if not all_profession_links:
                # Strict hierarchy filtering: never expose the global profession list
                # when no hierarchy mappings exist. This was the fallback that caused
                # every profession to appear regardless of the selected hierarchy.
                available_professions = []
                st.warning("لا توجد روابط مهن محفوظة بالهيكل الإداري حتى الآن. اربط كل مهنة بمستواها من صفحة «إدارة المهن والوظائف» أولًا؛ لن تظهر المهن العامة دون ربط.")
            elif not selected_path:
                available_professions = []
                st.caption("اختر مستوى واحدًا على الأقل من الهيكل الإداري أولًا لعرض المهن المتاحة فيه.")
            else:
                available_professions = []
                for _profession in _profession_options:
                    _links = [x for x in all_profession_links if str(x.get("profession") or "").strip() == str(_profession).strip()]
                    _is_available = False
                    for _link in _links:
                        # لا تظهر إلا المهنة المربوطة مباشرةً بآخر مستوى اختاره المستخدم.
                        _matches = True
                        _scope_fields = [
                            f for f in _selected_level_order
                            if str(_link.get(hierarchy_field_to_scope[f]) or "").strip()
                        ]
                        _scope_depth = max((_selected_level_order.index(f) for f in _scope_fields), default=-1)
                        if _scope_depth != selected_depth or selected_depth < 0:
                            continue
                        # يجب أن تتطابق كل قيم الربط المحددة مع المسار المختار؛ لا يوجد توريث من مستوى أعلى.
                        for _scope_field in _scope_fields:
                            _scope_value = str(_link.get(hierarchy_field_to_scope[_scope_field]) or "").strip()
                            if _scope_field not in selected_path or _scope_value != selected_path[_scope_field]:
                                _matches = False
                                break
                        if _matches:
                            for _field, _chosen in selected_path.items():
                                _scope_value = str(_link.get(hierarchy_field_to_scope[_field]) or "").strip()
                                if _scope_value and _scope_value != _chosen:
                                    _matches = False
                                    break
                        if _matches:
                            _is_available = True
                            break
                    if _is_available:
                        available_professions.append(_profession)
            st.markdown("##### 👷 2. المهنة / التخصص المتاح في الهيكل المختار:")
            if available_professions:
                _profession_path_key = abs(hash(tuple((k, selected_path.get(k, "")) for k in _selected_level_order if k in selected_path)))
                selected_profession = st.selectbox(
                    "المهنة / التخصص:",
                    available_professions,
                    key=f"reg_profession_after_hierarchy_{_profession_path_key}",
                )
            else:
                selected_profession = ""
                st.warning("لا توجد مهن مرتبطة بمسار الهيكل الإداري المختار. راجع ربط المهنة بالمستوى الصحيح من صفحة إدارة المهن والوظائف، ثم أعد اختيار الهيكل.")
            work_start_date = date_parts_input("📅 تاريخ استلام العمل:", now_cairo().date(), "first_reg_work_date")
            with st.form("trainee_first_registration", clear_on_submit=True):
                name = st.text_input("الاسم الرباعي:")
                national_id = st.text_input("الرقم القومي:", max_chars=14, help="يجب أن يكون 14 رقماً.")
                phone = st.text_input("رقم الهاتف:", help="رقم الهاتف هو المعرف الرئيسي والفريد بعد اعتماد التسجيل.")
                if st.form_submit_button("📨 إرسال طلب التسجيل", use_container_width=True):
                    digits_nid = normalize_national_id(national_id)
                    phone_norm = normalize_egyptian_phone(phone)
                    if not selected_path or not facility_final_str:
                        st.warning("⚠ اختر مستوى إداريًا واحدًا على الأقل من الهيكل الإداري.")
                    elif not selected_profession:
                        st.warning("⚠ لا توجد مهنة متاحة للنطاق الإداري المختار؛ راجع ربط المهن بالهيكل.")
                    elif not name.strip() or not phone_norm or not digits_nid:
                        st.warning("⚠ يرجى إدخال الاسم والرقم القومي ورقم الهاتف.")
                    elif not is_valid_egyptian_national_id(digits_nid):
                        st.warning("⚠ الرقم القومي غير صحيح. تأكد من 14 رقماً وتاريخ الميلاد وكود المحافظة.")
                    elif not is_valid_egyptian_mobile(phone_norm):
                        st.warning("⚠ أدخل رقم موبايل مصري صحيحاً مثل 01012345678 أو +201012345678.")
                    elif phone_exists(phone_norm):
                        st.error("❌ رقم الهاتف مستخدم بالفعل لممتحن مسجل. رقم الهاتف يجب أن يكون فريداً.")
                    else:
                        with db() as c:
                            nid_exists = c.execute("SELECT 1 FROM trainees WHERE national_id=? LIMIT 1", (digits_nid,)).fetchone()
                        if nid_exists:
                            st.error("❌ الرقم القومي مستخدم بالفعل في تسجيل سابق.")
                        else:
                            try:
                                tid = create_trainee(
                                    facility_final_str, name, phone_norm, digits_nid,
                                    selected_profession, None, work_start_date.isoformat()
                                )
                                st.success(f"✅ تم إرسال طلب التسجيل بنجاح. رقم الطلب: {tid}. انتظر اعتماد الإدارة.")
                            except ValueError as e:
                                msg = {"DUPLICATE_TRAINEE_PHONE": "رقم الهاتف مستخدم بالفعل.", "DUPLICATE_TRAINEE_NATIONAL_ID": "الرقم القومي مستخدم بالفعل.", "INVALID_TRAINEE_PHONE": "رقم الموبايل المصري غير صحيح.", "INVALID_TRAINEE_NATIONAL_ID": "الرقم القومي غير صحيح."}.get(str(e), str(e))
                                st.error("❌ " + msg)

    with st.expander("🔐 تسجيل دخول الإدارة"):
        with st.form("admin_login_form_hidden", clear_on_submit=True):
            u = st.text_input("اسم المستخدم", value="")
            p = st.text_input("كلمة المرور", type="password", value="")
            if st.form_submit_button("دخول لوحة التحكم", use_container_width=True):
                user = login_user(u, p)
                if user:
                    st.session_state.logged_in = True
                    st.session_state.username = user["username"]
                    st.session_state.role = user["role"]
                    try:
                        stored_permissions = json.loads(user["permissions_json"]) if user["permissions_json"] else []
                    except (TypeError, ValueError):
                        stored_permissions = []

                    st.session_state.permissions = list(ALL_MENU_MODULES.keys()) if user["role"] == "admin" else stored_permissions
                    # Require replacing the well-known bootstrap password after its first successful use.
                    st.session_state.must_change_default_password = bool(
                        user["role"] == "admin" and verify_password("admin", str(user.get("password_hash") or ""))
                    )
                    try:
                        st.session_state.user_hierarchy_scope = json.loads(user.get("hierarchy_scope_json") or "{}") if hasattr(user, "get") else json.loads(user["hierarchy_scope_json"] or "{}")
                    except Exception:
                        st.session_state.user_hierarchy_scope = {}
                    st.rerun()
                else:
                    st.error(st.session_state.get("admin_login_error") or "تعذر تسجيل الدخول. راجع بيانات الحساب.")

def is_owner():
    """المالك/مدير النظام يمتلك صلاحية عليا على جميع أجزاء البرنامج."""
    return str(st.session_state.get("role", "")).strip().lower() == "admin"

def has_permission(module_key):
    """فحص مركزي للصلاحيات: المالك يتجاوز أي قائمة صلاحيات محفوظة."""
    if is_owner():
        return True
    perms = st.session_state.get("permissions") or []
    return module_key in perms or any(subtab_permission_key(module_key, label) in perms for label in SUBTAB_PERMISSION_CATALOG.get(module_key, []))

SUBTAB_PERMISSION_CATALOG = {'📊 لوحة التحكم': ['👥 تحليل التخصصات والوظائف', '🏥 توزيع وحدات الأمراض المتوطنة', '📚 تفاصيل بنك الأسئلة والصعوبة'], '🎨 إعدادات الشهادات المخصصة': ['⚙ إعدادات وتصميم الشهادة', '🖨 طباعة الشهادات بناءً على التقارير (فرد / منشأة)'], '🏥 الهيكل الإداري': ['✍ إضافة يدوية', '📥 رفع الملفات', '📋 استعراض وإخفاء/إظهار/حذف'], '⚙ إدارة الأسئلة': ['➕ إضافة وتعديل وحذف فردي', '📥 استيراد ودمج أسئلة البنك', '📤 تصدير أسئلة البنك', '🗑 تفريغ بنك القسم'], '🧑\u200d🔬 المتدربين والنماذج': ['🆕 قبول المسجلين الجدد', 'جميع المتدربين (إدارة وإخفاء/إظهار/حذف)', '📝 طباعة نموذج امتحان الممتحن'], '✍ التسجيل اليدوي للاختبارات و التقييم الواقعي': ['📝 التسجيل اليدوي للاختبارات', '🏥 التقييم الواقعي للمنشآت'], '📊 التقارير': ['👤 تقرير فردي (لمتدرب مع فلترة ومقارنة فترات)', '🏢 تقرير جماعي (لوحدة متوطنة مع فلترة ومقارنة فترات)', '📋 تقرير النتائج الشامل', '📈 تقرير أداء الجهات', '🏆 عرض النتائج والفلترة والأعلى تقييماً', '🏥 تقارير التقييم الواقعي ومقارنة الفترات'], '📈 خطط العمل': ['➕ إنشاء وتحديث خطة عمل ذكية', '📋 استعراض وإدارة خطط العمل المسجلة', '📄 محاضر التدريب', '📋 محاضر تدريب خطط العمل'], '👥 إدارة المستخدمين': ['➕ إضافة مستخدم', '⚙ الصلاحيات والحذف', '🔑 تعديل اسم وكلمة المرور', '🛠 إدارة أسماء الصلاحيات']}

def subtab_permission_key(module_key, tab_label):
    return "@tab|" + str(module_key) + "|" + str(tab_label)

def has_subtab_permission(module_key, tab_label):
    if is_owner():
        return True
    perms = st.session_state.get("permissions") or []

    return module_key in perms or subtab_permission_key(module_key, tab_label) in perms

def require_permission(module_key):
    """منع الوصول المباشر لأي قسم عند عدم امتلاك الصلاحية."""
    if has_permission(module_key):
        return True
    st.error("⛔ ليس لديك صلاحية للوصول إلى هذا القسم.")
    return False

def record_user_admin_audit(action, entity, details=""):
    """Record user/permission administration changes without storing credentials."""
    try:
        with db() as c:
            c.execute(
                "INSERT INTO audit_logs(actor, action, entity, details, created_at) VALUES(?,?,?,?,?)",
                (str(st.session_state.get("username") or "system"), str(action), str(entity), str(details)[:2000], now()),
            )
    except Exception:
        # Auditing must not crash a successful user-management operation.
        pass


def refresh_current_user_access():
    """Refresh access data while treating transient DB outages differently from revocation.

    A temporary Supabase timeout must not erase a valid Streamlit login session.
    Missing/inactive users still get logged out immediately when the database responds.
    """
    if not st.session_state.get("logged_in"):
        return True
    username = str(st.session_state.get("username") or "").strip()
    if not username:
        st.session_state.logged_in = False
        st.session_state.permissions = []
        st.session_state.user_hierarchy_scope = {"_scope_denied": True}
        return False

    # Avoid a user-table round trip on every widget rerun. Permission changes are
    # refreshed at most 15 seconds later; explicit logout still takes effect at once.
    checked_at = st.session_state.get("_access_checked_monotonic", 0.0)
    if time.monotonic() - float(checked_at or 0.0) < 15:
        return True
    try:
        with db() as c:
            row = c.execute("SELECT username, role, permissions_json, hierarchy_scope_json, active FROM users WHERE lower(trim(username))=lower(?) LIMIT 1", (username,)).fetchone()
        if not row or not int(row["active"] or 0):
            st.session_state.logged_in = False
            st.session_state.username = ""
            st.session_state.role = ""
            st.session_state.permissions = []
            st.session_state.user_hierarchy_scope = {"_scope_denied": True}
            st.session_state.active_admin_tab = "🏠 الرئيسية"
            st.session_state.pop("_access_checked_monotonic", None)
            return False
        st.session_state.username = row["username"]
        st.session_state.role = row["role"]
        try:
            perms = json.loads(row["permissions_json"] or "[]")
            if not isinstance(perms, list):
                perms = []
        except Exception:
            perms = []
        st.session_state.permissions = list(ALL_MENU_MODULES.keys()) if row["role"] == "admin" else perms
        try:
            scope = json.loads(row["hierarchy_scope_json"] or "{}")
            st.session_state.user_hierarchy_scope = scope if isinstance(scope, dict) else {"_scope_denied": True}
        except Exception:
            st.session_state.user_hierarchy_scope = {"_scope_denied": True}
        st.session_state["_access_checked_monotonic"] = time.monotonic()
        st.session_state.pop("_access_check_warning", None)
        return True
    except Exception as exc:
        # Preserve the existing session on a transient network/database failure.
        # The page warns the operator; the next rerun retries verification.
        st.session_state["_access_check_warning"] = True
        st.session_state["_access_check_error"] = str(exc)[:300]
        return True


@st.cache_data(ttl=15, show_spinner=False)
def _get_dashboard_user_profile(username):
    """Cache non-sensitive header fields briefly to avoid repeated DB reads on reruns."""
    with db() as c:
        row = c.execute(
            "SELECT display_name, job_title FROM users WHERE username=? LIMIT 1",
            (str(username or ""),),
        ).fetchone()
    if not row:
        return ("", "")
    return (str(row["display_name"] or ""), str(row["job_title"] or ""))


def _admin_dashboard_impl():
    if not refresh_current_user_access():
        st.warning("تم إيقاف الجلسة لأن الحساب غير موجود أو غير نشط. سجّل الدخول مرة أخرى.")
        st.rerun()
    if st.session_state.pop("_access_check_warning", False):
        st.warning("تعذر الاتصال بقاعدة البيانات للتحقق من الصلاحيات مؤقتًا. احتفظنا بجلسة الدخول الحالية؛ جرّب مرة أخرى بعد استقرار الاتصال.")

    # A default bootstrap password is convenient for first setup but must not remain active.
    if st.session_state.get("must_change_default_password"):
        header()
        st.warning("لأمان النظام، يجب تغيير كلمة المرور الافتراضية قبل استخدام لوحة الإدارة.")
        with st.form("force_change_default_admin_password"):
            new_password = st.text_input("كلمة المرور الجديدة (10 أحرف على الأقل)", type="password")
            confirm_password = st.text_input("تأكيد كلمة المرور الجديدة", type="password")
            submitted = st.form_submit_button("حفظ كلمة المرور الجديدة", use_container_width=True)
        if submitted:
            if len(new_password) < 10:
                st.error("كلمة المرور يجب ألا تقل عن 10 أحرف.")
            elif new_password == "admin":
                st.error("لا يمكن استخدام كلمة المرور الافتراضية مرة أخرى.")
            elif new_password != confirm_password:
                st.error("كلمتا المرور غير متطابقتين.")
            else:
                with db() as c:
                    c.execute(
                        "UPDATE users SET password_hash=? WHERE lower(trim(username))=lower(?) AND role='admin'",
                        (hash_password(new_password), str(st.session_state.get("username") or "admin")),
                    )
                st.session_state.must_change_default_password = False
                st.success("تم تغيير كلمة المرور. سجّل الدخول مرة أخرى بكلمة المرور الجديدة.")
                st.session_state.logged_in = False
                st.session_state.username = ""
                st.session_state.role = ""
                st.session_state.permissions = []
                st.rerun()
        return

    header()
    c_info, c_btn = st.columns([4, 1])
    with c_info:
        _profile_name, _profile_job_title = _get_dashboard_user_profile(st.session_state.username)
        _display_name = _profile_name or st.session_state.username
        _job_title = _profile_job_title or role_label(st.session_state.role)
        st.write(f"**المستخدم:** {_display_name} | **اسم الدخول:** {st.session_state.username} | **الوظيفة:** {_job_title} | **الصلاحية:** {role_label(st.session_state.role)}")
        st.caption("🗄️ قاعدة الحفظ المعتمدة: Supabase PostgreSQL. عمليات الحفظ داخل db() تُعتمد عند نجاح commit؛ وعند فشل العملية يتم التراجع عنها ولا يُفترض نجاح الحفظ.")
    with c_btn:
        if st.button("تسجيل الخروج", use_container_width=True):
            st.session_state.logged_in = False
            st.session_state.username = ""
            st.session_state.role = ""
            st.session_state.permissions = []
            st.rerun()
    all_modules_list = list(ALL_MENU_MODULES.keys())

    if is_owner():
        available_menus = all_modules_list
    else:
        available_menus = [m for m in all_modules_list if has_permission(m) or any(subtab_permission_key(m, label) in (st.session_state.get("permissions") or []) for label in SUBTAB_PERMISSION_CATALOG.get(m, []))]
    if not available_menus:
        st.warning("⚠ لا توجد صلاحيات مصرحة.")
        return
    selected_menu = st.session_state.active_admin_tab
    # الصفحة الرئيسية تعرض قائمة الأقسام فقط؛ عند فتح قسم تختفي القائمة ويظهر القسم كصفحة مستقلة.
    if selected_menu == "🏠 الرئيسية":
        st.markdown("### الصفحة الرئيسية — اختر القسم المطلوب")
        menu_keys = available_menus
        # Render SVG icons directly beside each Streamlit button. This avoids relying on
        # pseudo-elements/CSS key selectors, which can vary across Streamlit versions.
        _menu_svg_paths = [
            "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
            "M3 10.5 12 3l9 7.5 M5 9v12h14V9 M9 21v-7h6v7",
            "M16 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2 M10 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8 M16 3.2a4 4 0 0 1 0 7.6 M20 21v-2a4 4 0 0 0-3-3.87",
            "M12 8v4l3 2 M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0",
            "M8 2h8v4H8z M5 6h14v15H5z M9 11h6 M9 15h6",
            "M4 4h16v16H4z M8 8h8 M8 12h8 M8 16h5",
            "M4 7h16 M7 4v6 M17 4v6 M5 10h14v10H5z",
            "M4 5h16v14H4z M8 9h8 M8 13h5",
            "M3 6h18v12H3z M7 10h4 M7 14h10",
            "M12 3v18 M3 12h18 M5.6 5.6l12.8 12.8 M18.4 5.6 5.6 18.4",
            "M4 4h16v16H4z M8 8h8v8H8z",
            "M3 18l6-6 4 3 8-9 M15 6h6v6",
            "M5 3h14v18H5z M8 7h8 M8 11h8 M8 15h5",
            "M4 4h16v16H4z M8 8h8v8H8z",
            "M12 3 14.8 8.7 21 9.6 16.5 14l1.1 6.2L12 17.3 6.4 20.2 7.5 14 3 9.6l6.2-.9z",
        ]
        _menu_icon_colors = [
            "#0EA5E9", "#16A34A", "#7C3AED", "#F97316", "#DB2777",
            "#0891B2", "#D97706", "#2563EB", "#059669", "#E11D48",
            "#9333EA", "#0284C7", "#65A30D", "#C026D3", "#EA580C",
        ]
        for i, m_key in enumerate(menu_keys):
            # Keep the original colored emoji INSIDE the button, before its label.
            # This prevents the icon from appearing in a separate column outside the button.
            with st.container():
                if st.button(m_key, use_container_width=True, key=f"btn_menu_{i}"):
                    st.session_state.active_admin_tab = m_key
                    st.rerun()
        return

    if selected_menu not in available_menus:
        selected_menu = available_menus[0]
        st.session_state.active_admin_tab = selected_menu
    # Match the menu-visibility rule above: a user granted a specific subtab
    # must be allowed to enter its parent module so the authorized subtab can render.
    _has_any_granted_subtab = any(
        subtab_permission_key(selected_menu, label) in (st.session_state.get("permissions") or [])
        for label in SUBTAB_PERMISSION_CATALOG.get(selected_menu, [])
    )
    if not (has_permission(selected_menu) or _has_any_granted_subtab):
        st.error("⛔ لا تملك صلاحية الوصول إلى هذا القسم.")
        st.session_state.active_admin_tab = "🏠 الرئيسية"
        return

    nav_back, nav_title = st.columns([1, 4])
    with nav_back:
        if st.button("⬅ العودة للرئيسية", use_container_width=True, key="back_to_admin_home"):
            st.session_state.active_admin_tab = "🏠 الرئيسية"
            st.rerun()
    with nav_title:
        st.markdown(f"### {selected_menu}")
    st.markdown("---")

    if selected_menu == "📊 لوحة التحكم":
        st.subheader("📊 لوحة المؤشرات العامة والتحليلات الشاملة للأمراض المتوطنة")
        dash_scope = current_user_trainee_scope()
        dash_pred, dash_args = hierarchy_filter_for_trainees(dash_scope, "t")
        with db() as c:
            cnts = c.execute(f"""SELECT 
                (SELECT COUNT(*) FROM trainees t WHERE t.hidden=0 AND {dash_pred}) tr,
                (SELECT COUNT(*) FROM trainees t WHERE t.status='pending' AND t.hidden=0 AND {dash_pred}) pend,
                (SELECT COUNT(*) FROM trainees t WHERE t.status='approved' AND t.hidden=0 AND {dash_pred}) appr,
                (SELECT COUNT(*) FROM trainees t WHERE t.status='completed' AND t.hidden=0 AND {dash_pred}) comp,
                (SELECT COUNT(*) FROM questions WHERE active=1) qs,
                (SELECT COUNT(*) FROM exam_templates WHERE active=1) tpls,
                (SELECT COUNT(*) FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id WHERE s.status='submitted' AND t.hidden=0 AND {dash_pred}) ex,
                (SELECT COALESCE(AVG(s.percent),0) FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id WHERE s.status='submitted' AND t.hidden=0 AND {dash_pred}) avgp,
                (SELECT COUNT(*) FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id WHERE s.status='submitted' AND s.passed=1 AND t.hidden=0 AND {dash_pred}) passed_cnt,
                (SELECT COUNT(DISTINCT TRIM(authority)) FROM hierarchical_facilities WHERE hidden=0 AND COALESCE(TRIM(authority),'')<>'') authorities_cnt,
                (SELECT COUNT(DISTINCT TRIM(authority) || '||' || TRIM(administration)) FROM hierarchical_facilities WHERE hidden=0 AND COALESCE(TRIM(authority),'')<>'' AND COALESCE(TRIM(administration),'')<>'') administrations_cnt,
                (SELECT COUNT(DISTINCT TRIM(authority) || '||' || TRIM(administration) || '||' || TRIM(facility_name)) FROM hierarchical_facilities WHERE hidden=0 AND COALESCE(TRIM(authority),'')<>'' AND COALESCE(TRIM(administration),'')<>'' AND COALESCE(TRIM(facility_name),'')<>'') facilities_cnt
            """, tuple(dash_args * 7)).fetchone()
        total_tr = cnts["tr"] or 1
        passed_cnt = cnts["passed_cnt"] or 0
        pass_ratio = (passed_cnt / total_tr) * 100
        st.markdown("##### 🚀 المؤشرات الرئيسية (KPIs):")
        cols = st.columns(5)
        metrics_data = [
            ("إجمالي المتدربين", cnts["tr"]),
            ("الطلبات المعلقة", cnts["pend"]),
            ("المتدربين المعتمدين", cnts["appr"]),
            ("الاختبارات المكتملة", cnts["comp"]),
            ("بنك الأسئلة الشامل", cnts["qs"])
        ]
        for box, (l, v) in zip(cols, metrics_data):
            box.markdown(f'<div class="metric"><div class="v">{v}</div><div class="l">{l}</div></div>', unsafe_allow_html=True)
        st.markdown("<br>", unsafe_allow_html=True)
        cols_sub = st.columns(4)
        sub_metrics = [
            ("النماذج المتاحة", cnts["tpls"]),
            ("متوسط النسبة العام", f"{cnts['avgp']:.1f}%"),
            ("نسبة النجاح العامة", f"{pass_ratio:.1f}%")
        ]
        for box, (l, v) in zip([cols_sub[0], cols_sub[2], cols_sub[3]], sub_metrics):
            box.markdown(f'<div class="metric"><div class="v">{v}</div><div class="l">{l}</div></div>', unsafe_allow_html=True)
        cols_sub[1].markdown(f'<div class="metric"><div class="v">{cnts["facilities_cnt"]}</div><div class="l">المنشآت</div></div>', unsafe_allow_html=True)
        st.markdown("##### 🏥 توزيع الهيكل الإداري:")
        hierarchy_cols = st.columns(3)
        hierarchy_metrics = [
            ("مديريات / هيئات", cnts["authorities_cnt"]),
            ("إدارات", cnts["administrations_cnt"]),
            ("منشآت", cnts["facilities_cnt"]),
        ]
        for box, (label, value) in zip(hierarchy_cols, hierarchy_metrics):
            box.markdown(f'<div class="metric"><div class="v">{value}</div><div class="l">{label}</div></div>', unsafe_allow_html=True)
        st.markdown("---")
        st.markdown("### 📈 تحليلات إضافية وتفصيلية:")
        _dash_detail_labels = [
            ":material/groups: تحليل التخصصات والوظائف",
            ":material/medical_services: توزيع وحدات الأمراض المتوطنة",
            ":material/menu_book: تفاصيل بنك الأسئلة والصعوبة",
            ":material/domain: مؤشرات حسب الهيكل الإداري",
        ]
        _dash_detail_selected = st.radio(
            "اختر التحليل المطلوب:",
            _dash_detail_labels,
            horizontal=True,
            key="dashboard_detail_selected_v2",
            label_visibility="collapsed",
        )
        if _dash_detail_selected == _dash_detail_labels[0]:
            if has_subtab_permission('📊 لوحة التحكم', '👥 تحليل التخصصات والوظائف'):
                with db() as c:
                    dash_pred_prof, dash_args_prof = hierarchy_filter_for_trainees(current_user_trainee_scope(), "t")
                    df_prof_analysis = _read_sql_query(f"""
                        SELECT t.profession AS "الوظيفة / التخصص", COUNT(t.id) AS "إجمالي العاملين",
                               SUM(CASE WHEN t.status='completed' THEN 1 ELSE 0 END) AS "المكتملين للاختبار",
                               SUM(CASE WHEN t.status='pending' THEN 1 ELSE 0 END) AS "قيد الانتظار"
                        FROM trainees t WHERE t.hidden=0 AND {dash_pred_prof} GROUP BY t.profession ORDER BY COUNT(t.id) DESC
                    """, c, params=dash_args_prof)
                if df_prof_analysis.empty:
                    st.info("لا توجد بيانات متدربين مسجلة لتحليلها.")
                else:
                    st.dataframe(df_prof_analysis, use_container_width=True, hide_index=True)
        elif _dash_detail_selected == _dash_detail_labels[1]:
            if has_subtab_permission('📊 لوحة التحكم', '🏥 توزيع وحدات الأمراض المتوطنة'):
                with db() as c:
                    dash_pred_fac, dash_args_fac = hierarchy_filter_for_trainees(current_user_trainee_scope(), "t")
                    df_fac_analysis = _read_sql_query(f"""
                        SELECT t.facility AS "وحدة الأمراض المتوطنة / المنشأة", COUNT(t.id) AS "عدد العاملين",
                               SUM(CASE WHEN s.passed=1 THEN 1 ELSE 0 END) AS "عدد المجتازين",
                               COALESCE(AVG(s.percent), 0) AS "متوسط نسبة النجاح %"
                        FROM trainees t LEFT JOIN exam_sessions s ON s.trainee_id=t.id AND s.status='submitted'
                        WHERE t.hidden=0 AND {dash_pred_fac} GROUP BY t.facility ORDER BY COUNT(t.id) DESC
                    """, c, params=dash_args_fac)
                if df_fac_analysis.empty:
                    st.info("لا توجد بيانات منشآت مسجلة.")
                else:
                    st.dataframe(df_fac_analysis, use_container_width=True, hide_index=True)
        elif _dash_detail_selected == _dash_detail_labels[3]:
            if has_subtab_permission('📊 لوحة التحكم', '🏢 مؤشرات حسب الهيكل الإداري') or is_owner():
                st.markdown("#### 🏢 مؤشرات الهيكل الإداري")
                st.caption("الأعداد التالية مستقاة من الهيكل الإداري المسجل، مع عرض كل مستوى على حدة وبالتسلسل الإداري.")
                with db() as c:
                    df_authorities = _read_sql_query("""
                        SELECT TRIM(authority) AS "المديرية / الهيئة", COUNT(DISTINCT NULLIF(TRIM(administration),'')) AS "عدد الإدارات",
                               COUNT(DISTINCT CASE WHEN TRIM(COALESCE(facility_name,''))<>'' THEN TRIM(authority)||'|'||TRIM(administration)||'|'||TRIM(facility_name) END) AS "عدد المنشآت"
                        FROM hierarchical_facilities
                        WHERE hidden=0 AND TRIM(COALESCE(authority,''))<>''
                        GROUP BY TRIM(authority) ORDER BY MIN(id)
                    """, c)
                    df_administrations = _read_sql_query("""
                        SELECT TRIM(authority) AS "المديرية / الهيئة", TRIM(administration) AS "الإدارة",
                               COUNT(DISTINCT CASE WHEN TRIM(COALESCE(facility_name,''))<>'' THEN TRIM(facility_name) END) AS "عدد المنشآت"
                        FROM hierarchical_facilities
                        WHERE hidden=0 AND TRIM(COALESCE(authority,''))<>'' AND TRIM(COALESCE(administration,''))<>''
                        GROUP BY TRIM(authority), TRIM(administration) ORDER BY MIN(id)
                    """, c)
                    df_facilities = _read_sql_query("""
                        SELECT TRIM(authority) AS "المديرية / الهيئة", TRIM(administration) AS "الإدارة", TRIM(facility_name) AS "المنشأة"
                        FROM hierarchical_facilities
                        WHERE hidden=0 AND TRIM(COALESCE(authority,''))<>'' AND TRIM(COALESCE(administration,''))<>'' AND TRIM(COALESCE(facility_name,''))<>''
                        GROUP BY TRIM(authority), TRIM(administration), TRIM(facility_name) ORDER BY MIN(id)
                    """, c)
                st.markdown("##### المديريات / الهيئات")
                st.metric("إجمالي المديريات / الهيئات", len(df_authorities))
                if df_authorities.empty:
                    st.info("لا توجد مديريات أو هيئات مسجلة.")
                else:
                    st.dataframe(df_authorities, use_container_width=True, hide_index=True)
                st.markdown("##### الإدارات")
                st.metric("إجمالي الإدارات", len(df_administrations))
                if df_administrations.empty:
                    st.info("لا توجد إدارات مسجلة.")
                else:
                    st.dataframe(df_administrations, use_container_width=True, hide_index=True)
                st.markdown("##### المنشآت")
                st.metric("إجمالي المنشآت", len(df_facilities))
                if df_facilities.empty:
                    st.info("لا توجد منشآت مسجلة.")
                else:
                    st.dataframe(df_facilities, use_container_width=True, hide_index=True)
            else:
                st.info("لا تتوفر لديك صلاحية عرض مؤشرات الهيكل الإداري.")
        elif _dash_detail_selected == _dash_detail_labels[2]:
            if has_subtab_permission('📊 لوحة التحكم', '📚 تفاصيل بنك الأسئلة والصعوبة'):
                with db() as c:
                    df_q_analysis = _read_sql_query("""
                        SELECT difficulty AS "مستوى الصعوبة", category AS "المجال / القسم", COUNT(id) AS "عدد الأسئلة"
                        FROM questions WHERE active=1 GROUP BY difficulty, category ORDER BY COUNT(id) DESC
                    """, c)
                    df_q_category = _read_sql_query("""
                        SELECT COALESCE(NULLIF(TRIM(category), ''), 'غير مصنف') AS "التصنيف / القسم",
                               COUNT(id) AS "عدد الأسئلة"
                        FROM questions
                        WHERE active=1
                        GROUP BY COALESCE(NULLIF(TRIM(category), ''), 'غير مصنف')
                        ORDER BY COUNT(id) DESC, 'التصنيف / القسم' ASC
                    """, c)
                if df_q_analysis.empty:
                    st.info("بنك الأسئلة فارغ حالياً.")
                else:
                    st.markdown("#### 📚 توزيع بنك الأسئلة حسب مستوى الصعوبة والتصنيف:")
                    st.dataframe(df_q_analysis, use_container_width=True, hide_index=True)

                    st.markdown("---")
                    st.markdown("#### 🗂️ عدد الأسئلة في كل تصنيف داخل بنك الأسئلة:")
                    st.caption("يتم الحساب من الأسئلة النشطة فقط، مع تجميع كل الأسئلة التي تحمل نفس اسم التصنيف.")

                    total_category_questions = int(df_q_category['عدد الأسئلة'].sum())
                    category_count = len(df_q_category)
                    c1, c2 = st.columns(2)
                    c1.metric("إجمالي الأسئلة المصنفة", total_category_questions)
                    c2.metric("عدد التصنيفات", category_count)

                    st.dataframe(df_q_category, use_container_width=True, hide_index=True)


    elif selected_menu == "👥 إدارة المهن والوظائف":
        st.subheader("👥 مركز إدارة المهن والوظائف")
        st.caption("إدارة موحّدة لتعريف المهن، وربط كل مهنة بمستوى إداري محدد، ومراجعة الروابط قبل اعتمادها في التسجيل والامتحانات والتقييم.")
        st.info("قاعدة العمل: تعريف المهنة شيء، وتحديد نطاقها الإداري شيء آخر. لا يُفترض أن تكون المهنة متاحة لكل الجهات لمجرد وجود اسمها في القائمة.")
        curr_p_set = get_print_settings()
        current_prof_list = curr_p_set.get("professions_list", [])
        st.markdown("### 1) تعريف المهن")
        col_add_prof, col_list_prof = st.columns([1, 1.35])
        with col_add_prof:
            with st.form("add_new_profession_form", clear_on_submit=True):
                st.markdown("#### ➕ إضافة مهنة")
                new_prof_input = st.text_input("اسم الوظيفة أو التخصص:", value="")
                if st.form_submit_button("💾 حفظ وإضافة الوظيفة", use_container_width=True):
                    clean_p = new_prof_input.strip()
                    if clean_p:
                        if clean_p not in current_prof_list:
                            current_prof_list.append(clean_p)
                            save_print_settings(
                                curr_p_set["header_text"], curr_p_set["margin_top"], curr_p_set["margin_bottom"],
                                curr_p_set["margin_right"], curr_p_set["margin_left"], curr_p_set.get("line_spacing", 1.25),
                                curr_p_set["logo_base64"], curr_p_set.get("logo2_base64", ""), curr_p_set.get("logo3_base64", ""),
                                curr_p_set.get("bg_base64", ""), curr_p_set.get("frame_base64", ""),
                                curr_p_set["default_cert_title"], curr_p_set["default_cert_notes"],
                                curr_p_set["trainee_prefix"], curr_p_set["trainee_title"], curr_p_set["trainee_profession"], current_prof_list
                            )
                            st.success(f"✅ تمت إضافة الوظيفة ({clean_p}) بنجاح للقائمة المنسدلة!")
                            st.rerun()
                        else:
                            st.warning("⚠ هذه الوظيفة موجودة مسبقاً في القائمة.")
                    else:
                        st.warning("الرجاء إدخال اسم الوظيفة.")
        with col_list_prof:
            with st.form("delete_profession_form", clear_on_submit=True):
                st.markdown("#### 🗑 حذف مهنة من القائمة")
                sel_del_prof = st.selectbox("اختر الوظيفة للحذف:", ["-- اختر الوظيفة --"] + current_prof_list)
                if st.form_submit_button("حذف الوظيفة المحددة", use_container_width=True):
                    if sel_del_prof != "-- اختر الوظيفة --":
                        if sel_del_prof in current_prof_list:
                            current_prof_list.remove(sel_del_prof)
                            save_print_settings(
                                curr_p_set["header_text"], curr_p_set["margin_top"], curr_p_set["margin_bottom"],
                                curr_p_set["margin_right"], curr_p_set["margin_left"], curr_p_set.get("line_spacing", 1.25),
                                curr_p_set["logo_base64"], curr_p_set.get("logo2_base64", ""), curr_p_set.get("logo3_base64", ""),
                                curr_p_set.get("bg_base64", ""), curr_p_set.get("frame_base64", ""),
                                curr_p_set["default_cert_title"], curr_p_set["default_cert_notes"],
                                curr_p_set["trainee_prefix"], curr_p_set["trainee_title"], curr_p_set["trainee_profession"], current_prof_list
                            )
                            st.success(f"✅ تم حذف الوظيفة ({sel_del_prof}) بنجاح!")
                            st.rerun()
                    else:
                        st.warning("الرجاء اختيار وظيفة صحيحة للحذف.")
            st.markdown("#### 📋 قاموس المهن الحالي")
            for idx, p_name in enumerate(current_prof_list, start=1):
                st.write(f"{idx}. {p_name}")
        st.markdown("---")
        st.markdown("### 2) ربط المهن بالهيكل الإداري")
        st.caption("ابدأ من المديرية، ثم اختر المستوى التابع المتاح. احفظ الربط عند المستوى الذي يحدد الاختصاص فعلًا؛ فالربط عند مستوى أعلى يشمل الجهات التابعة، أما ربط القسم فيظل خاصًا بهذا القسم ولا يمتد إلى الأقسام الشقيقة.")
        mapping_hierarchy_rows = get_hierarchy_linked_projection_rows(include_hidden=False)
        with st.expander("➕ إضافة مهنة وربطها في خطوة واحدة", expanded=False):
            st.caption("لإنشاء مهنة جديدة وربطها مباشرة بنطاقها الإداري دون الرجوع إلى نموذجين منفصلين.")
            new_scoped_profession = st.text_input("اسم المهنة الجديدة:", key="new_scoped_profession_name")
            if mapping_hierarchy_rows:
                _new_map_rows = list(mapping_hierarchy_rows)
                _new_map_path = {}
                _new_map_level_by_field = {"authority":"المديرية / الجهة", "directorate_section":"قسم المديرية", "administration":"الإدارة", "administration_section":"قسم الإدارة", "facility_name":"المنشأة"}
                _new_levels = [
                    ("authority", "المديرية / الجهة", False),
                    ("directorate_section", "قسم المديرية", True),
                    ("administration", "الإدارة", False),
                    ("administration_section", "قسم الإدارة", True),
                    ("facility_name", "المنشأة", True),
                ]
                _new_target_level = st.selectbox(
                    "المستوى الذي ستُسجّل عليه المهنة:",
                    list(_new_map_level_by_field.values()),
                    key="new_scoped_profession_target_level_v2",
                    help="اختر المستوى النهائي للمهنة؛ ستظهر اختيارات هذا المستوى فقط بعد تحديد الآباء التابعين له."
                )
                _new_target_field = next(k for k, v in _new_map_level_by_field.items() if v == _new_target_level)
                _new_parent_path = []
                for _nf, _nl, _optional in _new_levels:
                    _nopts = list(dict.fromkeys(str(_r.get(_nf) or "").strip() for _r in _new_map_rows if str(_r.get(_nf) or "").strip()))
                    if not _nopts:
                        if _nf == _new_target_field:
                            st.warning(f"لا توجد خيارات متاحة لمستوى {_nl} ضمن الاختيارات الحالية.")
                        break
                    _parent_sig = abs(hash(tuple(_new_parent_path)))
                    _nchoices = ["— اختر —"] + (["— تخطي هذا المستوى —"] if _optional else []) + _nopts
                    _nsel = st.selectbox(_nl + (" (اختياري)" if _optional else ""), _nchoices, key=f"new_scoped_profession_{_nf}_v2_{_parent_sig}")
                    if _nsel == "— اختر —":
                        break
                    if _optional and _nsel == "— تخطي هذا المستوى —":
                        continue
                    _new_map_path[_nf] = _nsel
                    _new_parent_path.append((_nf, _nsel))
                    _new_map_rows = [r for r in _new_map_rows if str(r.get(_nf) or "").strip() == _nsel]
                    if _nf == _new_target_field:
                        break
                if _new_target_field not in _new_map_path:
                    st.caption("أكمل اختيار المستويات بالتتابع حتى تصل إلى المستوى الذي اخترته لتسجيل المهنة.")
                if st.button("💾 حفظ المهنة وربطها بالمستوى المحدد", key="save_new_scoped_profession", use_container_width=True):
                    _new_name = new_scoped_profession.strip()
                    if not _new_name:
                        st.error("اكتب اسم المهنة أولًا.")
                    elif not _new_map_path or _new_target_field not in _new_map_path:
                        st.error("أكمل اختيار الهيكل بالتتابع حتى المستوى المحدد لتسجيل المهنة.")
                    else:
                        _deepest = _new_target_field
                        # Build the saved scope from the exact choices the administrator made.
                        # Never infer a skipped section from the first matching projection row.
                        _scope_field_map = {
                            "authority": "scope_authority",
                            "directorate_section": "scope_directorate_section",
                            "administration": "scope_administration",
                            "administration_section": "scope_administration_section",
                            "facility_name": "scope_facility",
                        }
                        _scope = {v: "" for v in _scope_field_map.values()}
                        _level_order_fields = ["authority", "directorate_section", "administration", "administration_section", "facility_name"]
                        _target_pos = _level_order_fields.index(_deepest)
                        for _scope_field in _level_order_fields[:_target_pos + 1]:
                            if _scope_field in _new_map_path:
                                _scope[_scope_field_map[_scope_field]] = str(_new_map_path[_scope_field]).strip()
                        _settings = get_print_settings()
                        _profs = list(_settings.get("professions_list", []))
                        if not any(str(v or "").strip() for v in _scope.values()):
                            st.error("تعذر تحديد نطاق المهنة؛ اختر مسارًا إداريًا صحيحًا حتى المستوى المطلوب.")
                            st.stop()
                        if _new_name not in _profs:
                            _profs.append(_new_name)
                            save_print_settings(_settings["header_text"], _settings["margin_top"], _settings["margin_bottom"], _settings["margin_right"], _settings["margin_left"], _settings.get("line_spacing", 1.25), _settings["logo_base64"], _settings.get("logo2_base64", ""), _settings.get("logo3_base64", ""), _settings.get("bg_base64", ""), _settings.get("frame_base64", ""), _settings["default_cert_title"], _settings["default_cert_notes"], _settings["trainee_prefix"], _settings["trainee_title"], _settings["trainee_profession"], _profs)
                        with db() as c:
                            c.execute("""INSERT OR IGNORE INTO profession_hierarchy_links (profession,scope_authority,scope_directorate_section,scope_administration,scope_administration_section,scope_facility,created_at) VALUES(?,?,?,?,?,?,?)""", (_new_name, _scope.get("scope_authority", ""), _scope.get("scope_directorate_section", ""), _scope.get("scope_administration", ""), _scope.get("scope_administration_section", ""), _scope.get("scope_facility", ""), now()))
                        st.success(f"تم تسجيل المهنة ({_new_name}) وربطها بالهيكل الإداري المحدد.")
                        st.rerun()
        if not mapping_hierarchy_rows:
            st.warning("لا توجد مستويات في الهيكل الإداري لربط المهن بها. أضف الهيكل أولًا.")
        else:
            st.markdown("**الهيكل الإداري المرجعي للربط الفردي**")
            st.caption("المديرية / الجهة ← قسم المديرية ← الإدارة ← قسم الإدارة ← المنشأة. راجع المسار كاملًا قبل اختيار أي مستوى؛ الحقول التالية متسلسلة لتقليل الخلط بين الأسماء المتشابهة.")
            map_profession = st.selectbox("المهنة المراد ربطها:", current_prof_list, key="profession_hierarchy_map_profession_v3")
            hierarchy_levels = [
                ("authority", "المديرية / الجهة", "المديرية / الجهة"),
                ("directorate_section", "قسم المديرية", "قسم المديرية"),
                ("administration", "الإدارة", "الإدارة"),
                ("administration_section", "قسم الإدارة", "قسم الإدارة"),
                ("facility_name", "المنشأة", "المنشأة"),
            ]
            filtered_map_rows = list(mapping_hierarchy_rows)
            selected_map_path = {}
            map_all_facilities = False
            all_facilities_choice = "★ كل المنشآت التابعة للمستوى المحدد ★"
            for field, label, _level_name in hierarchy_levels:
                # عرض مسار موحد قبل كل حقل، مع توضيح الاختيارات السابقة.
                _path_labels = ["المديرية / الجهة", "قسم المديرية", "الإدارة", "قسم الإدارة", "المنشأة"]
                _path_values = [str(selected_map_path.get(k) or "— غير محدد —") for k in ("authority", "directorate_section", "administration", "administration_section", "facility_name")]
                st.caption("المسار الإداري الكامل: " + " ← ".join(f"{lab}: {val}" for lab, val in zip(_path_labels, _path_values)))
                # لا نعرض المستوى التالي إلا بعد اختيار المستوى الحالي.
                options = list(dict.fromkeys(
                    str(row.get(field) or "").strip()
                    for row in filtered_map_rows
                    if str(row.get(field) or "").strip()
                ))
                if not options:
                    break
                # يمكن ربط المهنة بكل المنشآت الواقعة تحت المسار المختار دفعة واحدة.
                if field == "facility_name":
                    options = [all_facilities_choice] + options
                selected = st.selectbox(
                    label,
                    ["— اختر —"] + options,
                    key=f"profession_hierarchy_cascade_{field}_v4",
                    help=("اختر هذا الخيار لربط المهنة بكل المنشآت التابعة للمستوى الإداري المختار." if field == "facility_name" else "اختيار هذا المستوى يعرض المستوى التابع له. يمكنك التوقف هنا لربط المهنة بهذا المستوى.")
                )
                if selected == "— اختر —":
                    break
                if field == "facility_name" and selected == all_facilities_choice:
                    map_all_facilities = True
                    break
                selected_map_path[field] = selected
                filtered_map_rows = [
                    row for row in filtered_map_rows
                    if str(row.get(field) or "").strip() == selected
                ]

            save_map_label = "💾 حفظ ربط المهنة بكل المنشآت التابعة للمستوى المحدد" if map_all_facilities else "💾 حفظ ربط المهنة عند آخر مستوى مختار"
            if st.button(save_map_label, key="profession_hierarchy_map_save_v4", use_container_width=True):
                if not selected_map_path:
                    st.error("اختر مستوى واحدًا على الأقل من الهيكل الإداري.")
                else:
                    level_by_field = {
                        "authority": "المديرية / الجهة",
                        "directorate_section": "قسم المديرية",
                        "administration": "الإدارة",
                        "administration_section": "قسم الإدارة",
                        "facility_name": "المنشأة",
                    }
                    deepest_field = next(reversed(selected_map_path))
                    map_level = level_by_field[deepest_field]
                    # احفظ المسار الذي اختاره المسؤول حرفيًا؛ لا تستنتج الأقسام من صف عشوائي.
                    scope_field_by_path = {
                        "authority": "scope_authority",
                        "directorate_section": "scope_directorate_section",
                        "administration": "scope_administration",
                        "administration_section": "scope_administration_section",
                        "facility_name": "scope_facility",
                    }
                    if map_all_facilities:
                        # واجهة التسجيل لا تورّث المهنة من مستوى أعلى إلى المنشأة؛
                        # لذلك أنشئ رابطًا مباشرًا مستقلًا لكل منشأة داخل المسار المختار.
                        _descendant_rows = [
                            dict(row) for row in filtered_map_rows
                            if str(row.get("facility_name") or "").strip()
                            and all(str(row.get(k) or "").strip() == str(v).strip()
                                    for k, v in selected_map_path.items())
                        ]
                        _saved = 0
                        with db() as c:
                            try:
                                for _desc in _descendant_rows:
                                    _scope = {
                                        "scope_authority": str(_desc.get("authority") or "").strip(),
                                        "scope_directorate_section": str(_desc.get("directorate_section") or "").strip(),
                                        "scope_administration": str(_desc.get("administration") or "").strip(),
                                        "scope_administration_section": str(_desc.get("administration_section") or "").strip(),
                                        "scope_facility": str(_desc.get("facility_name") or "").strip(),
                                    }
                                    cur = c.execute("""INSERT OR IGNORE INTO profession_hierarchy_links
                                        (profession,scope_authority,scope_directorate_section,scope_administration,scope_administration_section,scope_facility,created_at)
                                        VALUES(?,?,?,?,?,?,?)""", (
                                        map_profession, _scope["scope_authority"],
                                        _scope["scope_directorate_section"], _scope["scope_administration"],
                                        _scope["scope_administration_section"], _scope["scope_facility"], now()
                                    ))
                                    _saved += max(cur.rowcount, 0)
                            except sqlite3.Error as e:
                                st.error(f"تعذر حفظ الربط: {e}")
                                st.stop()
                        st.success(f"تم إنشاء {_saved} رابطًا مباشرًا للمهنة ({map_profession}) على المنشآت التابعة للمستوى المحدد.")
                    else:
                        scope_values = {value: "" for value in scope_field_by_path.values()}
                        for path_field, path_value in selected_map_path.items():
                            scope_values[scope_field_by_path[path_field]] = str(path_value).strip()
                        if not any(scope_values.values()):
                            st.error("تعذر إنشاء الربط؛ راجع اختيارات الهيكل الإداري.")
                        else:
                            with db() as c:
                                try:
                                    c.execute("""INSERT OR IGNORE INTO profession_hierarchy_links
                                        (profession,scope_authority,scope_directorate_section,scope_administration,scope_administration_section,scope_facility,created_at)
                                        VALUES(?,?,?,?,?,?,?)""", (
                                        map_profession,
                                        scope_values.get("scope_authority", ""),
                                        scope_values.get("scope_directorate_section", ""),
                                        scope_values.get("scope_administration", ""),
                                        scope_values.get("scope_administration_section", ""),
                                        scope_values.get("scope_facility", ""),
                                        now()
                                    ))
                                except sqlite3.Error as e:
                                    st.error(f"تعذر حفظ الربط: {e}")
                                    st.stop()
                            st.success(f"تم حفظ ربط المهنة عند مستوى: {map_level}.")
                    st.rerun()
            st.markdown("---")
            st.markdown("### 3) الربط الجماعي بالأقسام")
            st.caption("الهيكل الإداري المرجعي الكامل: المديرية / الجهة ← قسم المديرية ← الإدارة ← قسم الإدارة ← المنشأة. راجع المسار قبل تحديد النطاق. قسم المديرية يربط المهنة بأقسام المديرية فقط، وقسم الإدارة بأقسام الإدارة فقط، أما مستوى المنشآت فيحفظ رابطًا مباشرًا لكل منشأة مع مسارها الكامل.")
            batch_profession = st.selectbox("المهنة للربط الجماعي:", current_prof_list, key="profession_hierarchy_batch_prof_v3")
            batch_level = st.radio("مستوى الربط الجماعي:", ["قسم المديرية", "قسم الإدارة", "المنشآت"], horizontal=True, key="profession_hierarchy_batch_level_v3")
            batch_selected_sections = []
            batch_parent = "— اختر —"
            batch_rows = []
            if batch_level == "قسم المديرية":
                st.caption("مسار هذا الربط: المديرية / الجهة ← قسم المديرية ← (لا يشمل الإدارات أو المنشآت)")
                parent_values = sorted(set(str(r.get("authority") or "").strip() for r in mapping_hierarchy_rows if str(r.get("authority") or "").strip()))
                batch_parent = st.selectbox("اختر المديرية / الجهة:", ["— اختر —"] + parent_values, key="profession_hierarchy_batch_authority_v3")
                batch_rows = [r for r in mapping_hierarchy_rows if str(r.get("authority") or "").strip() == batch_parent] if batch_parent != "— اختر —" else []
                batch_sections = sorted(set(str(r.get("directorate_section") or "").strip() for r in batch_rows if str(r.get("directorate_section") or "").strip()))
                batch_selected_sections = st.multiselect("اختر قسمًا أو عدة أقسام بالمديرية:", batch_sections, key="profession_hierarchy_batch_sections_v3")
                st.info("سيُحفظ كل اختيار كرابط (المهنة + المديرية + قسم المديرية) فقط.")
            elif batch_level == "قسم الإدارة":
                st.caption("مسار هذا الربط: المديرية / الجهة ← قسم المديرية ← الإدارة ← قسم الإدارة (لا يشمل المنشآت). اختر الإدارة بعد مراجعة مسارها الإداري الكامل.")
                _admin_parent_paths = sorted(set(" ← ".join(str(r.get(k) or "").strip() for k in ("authority", "directorate_section", "administration") if str(r.get(k) or "").strip()) for r in mapping_hierarchy_rows if str(r.get("administration") or "").strip()))
                st.caption("المسارات المتاحة: " + ("؛ ".join(_admin_parent_paths[:30]) if _admin_parent_paths else "لا توجد مسارات"))
                parent_values = sorted(set(str(r.get("administration") or "").strip() for r in mapping_hierarchy_rows if str(r.get("administration") or "").strip()))
                batch_parent = st.selectbox("اختر الإدارة:", ["— اختر —"] + parent_values, key="profession_hierarchy_batch_administration_v3")
                batch_rows = [r for r in mapping_hierarchy_rows if str(r.get("administration") or "").strip() == batch_parent] if batch_parent != "— اختر —" else []
                batch_sections = sorted(set(str(r.get("administration_section") or "").strip() for r in batch_rows if str(r.get("administration_section") or "").strip()))
                batch_selected_sections = st.multiselect("اختر قسمًا أو عدة أقسام بالإدارة:", batch_sections, key="profession_hierarchy_batch_admin_sections_v3")
                st.info("سيُحفظ كل اختيار كرابط (المهنة + الإدارة + قسم الإدارة) فقط.")
            else:
                st.caption("مسار ربط المنشأة: المديرية / الجهة ← قسم المديرية ← الإدارة ← قسم الإدارة ← المنشأة. ستُحفظ المنشأة مع القيم الكاملة المتاحة لمسارها، وليس باسمها وحده.")
                _auth_values = sorted(set(str(r.get("authority") or "").strip() for r in mapping_hierarchy_rows if str(r.get("authority") or "").strip()))
                _facility_authority = st.selectbox("المديرية / الجهة:", ["— الكل —"] + _auth_values, key="profession_hierarchy_batch_fac_auth_v3")
                _rows_fac = [r for r in mapping_hierarchy_rows if _facility_authority == "— الكل —" or str(r.get("authority") or "").strip() == _facility_authority]
                _admin_values = sorted(set(str(r.get("administration") or "").strip() for r in _rows_fac if str(r.get("administration") or "").strip()))
                _facility_admin = st.selectbox("الإدارة:", ["— الكل —"] + _admin_values, key="profession_hierarchy_batch_fac_admin_v3")
                if _facility_admin != "— الكل —":
                    _rows_fac = [r for r in _rows_fac if str(r.get("administration") or "").strip() == _facility_admin]
                _section_values = sorted(set(str(r.get("administration_section") or "").strip() for r in _rows_fac if str(r.get("administration_section") or "").strip()))
                _facility_section = st.selectbox("قسم الإدارة:", ["— الكل —"] + _section_values, key="profession_hierarchy_batch_fac_section_v3")
                if _facility_section != "— الكل —":
                    _rows_fac = [r for r in _rows_fac if str(r.get("administration_section") or "").strip() == _facility_section]
                _facility_options = sorted(set(str(r.get("facility_name") or "").strip() for r in _rows_fac if str(r.get("facility_name") or "").strip()))
                _selected_facilities = st.multiselect("اختر المنشأة أو المنشآت المطلوب ربطها بالمهنة:", _facility_options, key="profession_hierarchy_batch_facilities_v3")
                st.info("سيُحفظ رابط مباشر لكل منشأة مختارة مع مسارها الإداري الكامل، ولن تُربط المنشآت الأخرى تلقائيًا.")
            if st.button("💾 حفظ ربط المهنة المحدد دفعة واحدة", key="profession_hierarchy_batch_save_v2", use_container_width=True):
                if batch_level in ("قسم المديرية", "قسم الإدارة") and (batch_parent == "— اختر —" or not batch_selected_sections):
                    st.error("اختر المستوى الإداري وحدد قسمًا واحدًا على الأقل.")
                elif batch_level == "المنشآت" and not _selected_facilities:
                    st.error("اختر منشأة واحدة على الأقل لربطها بالمهنة.")
                else:
                    saved_count = 0
                    with db() as c:
                        if batch_level in ("قسم المديرية", "قسم الإدارة"):
                            for section_name in batch_selected_sections:
                                scope_values = {key: "" for key in ("scope_authority", "scope_directorate_section", "scope_administration", "scope_administration_section", "scope_facility")}
                                if batch_level == "قسم المديرية":
                                    scope_values["scope_authority"] = batch_parent
                                    scope_values["scope_directorate_section"] = section_name
                                else:
                                    scope_values["scope_administration"] = batch_parent
                                    scope_values["scope_administration_section"] = section_name
                                cur = c.execute("""INSERT OR IGNORE INTO profession_hierarchy_links
                                    (profession,scope_authority,scope_directorate_section,scope_administration,scope_administration_section,scope_facility,created_at)
                                    VALUES(?,?,?,?,?,?,?)""", (batch_profession, scope_values["scope_authority"], scope_values["scope_directorate_section"], scope_values["scope_administration"], scope_values["scope_administration_section"], "", now()))
                                saved_count += max(cur.rowcount, 0)
                        else:
                            for facility_name in _selected_facilities:
                                for row in _rows_fac:
                                    if str(row.get("facility_name") or "").strip() != facility_name:
                                        continue
                                    scope_values = {
                                        "scope_authority": str(row.get("authority") or "").strip(),
                                        "scope_directorate_section": str(row.get("directorate_section") or "").strip(),
                                        "scope_administration": str(row.get("administration") or "").strip(),
                                        "scope_administration_section": str(row.get("administration_section") or "").strip(),
                                        "scope_facility": facility_name,
                                    }
                                    cur = c.execute("""INSERT OR IGNORE INTO profession_hierarchy_links
                                        (profession,scope_authority,scope_directorate_section,scope_administration,scope_administration_section,scope_facility,created_at)
                                        VALUES(?,?,?,?,?,?,?)""", (batch_profession, scope_values["scope_authority"], scope_values["scope_directorate_section"], scope_values["scope_administration"], scope_values["scope_administration_section"], scope_values["scope_facility"], now()))
                                    saved_count += max(cur.rowcount, 0)
                    st.success(f"تم حفظ الربط الجماعي. عدد الروابط الجديدة: {saved_count}.")
                    st.rerun()
            with db() as c:
                saved_profession_links = [dict(r) for r in c.execute("SELECT * FROM profession_hierarchy_links ORDER BY profession, id").fetchall()]
            st.markdown("---")
            st.markdown("### 4) مراجعة الروابط المحفوظة")
            if saved_profession_links:
                st.caption(f"إجمالي الروابط المحفوظة: {len(saved_profession_links)}. استخدم القوائم المنسدلة لمراجعة الربط حسب المهنة والمسار الإداري.")
                _review_links = list(saved_profession_links)
                _review_professions = sorted(set(str(x.get("profession") or "").strip() for x in _review_links if str(x.get("profession") or "").strip()))
                _review_profession = st.selectbox("1) المهنة:", ["— كل المهن —"] + _review_professions, key="profession_hierarchy_review_profession_v2")
                if _review_profession != "— كل المهن —":
                    _review_links = [x for x in _review_links if str(x.get("profession") or "").strip() == _review_profession]
                _review_levels = [
                    ("scope_authority", "2) المديرية / الجهة"),
                    ("scope_directorate_section", "3) قسم المديرية"),
                    ("scope_administration", "4) الإدارة"),
                    ("scope_administration_section", "5) قسم الإدارة"),
                    ("scope_facility", "6) المنشأة"),
                ]
                _review_filter_path = [("profession", _review_profession)]
                for _field, _label in _review_levels:
                    _values = sorted(set(str(x.get(_field) or "").strip() for x in _review_links if str(x.get(_field) or "").strip()))
                    _review_parent_key = abs(hash(tuple(_review_filter_path)))
                    _picked = st.selectbox(
                        _label,
                        ["— الكل —"] + _values,
                        key=f"profession_hierarchy_review_{_field}_{_review_parent_key}_v3",
                    )
                    if _picked != "— الكل —":
                        _review_links = [x for x in _review_links if str(x.get(_field) or "").strip() == _picked]
                    _review_filter_path.append((_field, _picked))
                if _review_links:
                    _review_choice_map = {}
                    for _link in _review_links:
                        _path = " ← ".join(str(_link.get(k) or "").strip() for k in ("scope_authority", "scope_directorate_section", "scope_administration", "scope_administration_section", "scope_facility") if str(_link.get(k) or "").strip()) or "نطاق غير محدد"
                        _label = f"{_link.get('profession')} | {_path} | رقم الربط {_link.get('id')}"
                        _review_choice_map[_label] = int(_link["id"])
                    st.markdown("**الروابط المطابقة للاختيارات:**")
                    _selected_review_link = st.selectbox("تفاصيل الربط:", ["— اختر ربطًا للمراجعة أو الحذف —"] + list(_review_choice_map), key="profession_hierarchy_review_selected_link_v2")
                    if _selected_review_link != "— اختر ربطًا للمراجعة أو الحذف —":
                        _selected_id = _review_choice_map[_selected_review_link]
                        _selected_record = next((x for x in _review_links if int(x["id"]) == _selected_id), {})
                        _detail_cols = st.columns(2)
                        _detail_labels = [("scope_authority", "المديرية / الجهة"), ("scope_directorate_section", "قسم المديرية"), ("scope_administration", "الإدارة"), ("scope_administration_section", "قسم الإدارة"), ("scope_facility", "المنشأة")]
                        for _i, (_field, _label) in enumerate(_detail_labels):
                            with _detail_cols[_i % 2]:
                                st.text_input(_label, value=str(_selected_record.get(_field) or "— غير محدد —"), disabled=True, key=f"profession_hierarchy_review_detail_{_field}_v2")
                        if st.button("🗑 حذف ربط المهنة المحدد", key="profession_hierarchy_delete_btn_v2"):
                            with db() as c:
                                c.execute("DELETE FROM profession_hierarchy_links WHERE id=?", (_selected_id,))
                            st.success("تم حذف الربط المحدد.")
                            st.rerun()
                else:
                    st.info("لا توجد روابط تطابق عوامل التصفية المختارة.")
        st.markdown("---")
        st.markdown("### 5) إحصائيات العاملين حسب المهنة")
        with db() as c:
            prof_scope_pred, prof_scope_args = hierarchy_filter_for_trainees(current_user_trainee_scope(), "t")
            df_prof_stats = _read_sql_query(f"""
                SELECT t.profession AS "الوظيفة / التخصص", COUNT(t.id) AS "إجمالي العاملين",
                       SUM(CASE WHEN t.status='completed' THEN 1 ELSE 0 END) AS "المكتملين للاختبار"
                FROM trainees t WHERE t.hidden=0 AND {prof_scope_pred} GROUP BY t.profession ORDER BY COUNT(t.id) DESC
            """, c, params=prof_scope_args)
        if df_prof_stats.empty:
            st.info("لا توجد بيانات متدربين مسجلة حتى الآن.")
        else:
            df_prof_stats.columns = ["الوظيفة / التخصص", "إجمالي العاملين", "المكتملين للاختبار"]
            st.dataframe(df_prof_stats, use_container_width=True, hide_index=True)
            out_prof_bytes = io.BytesIO()
            with pd.ExcelWriter(out_prof_bytes, engine='openpyxl') as writer:
                df_prof_stats.to_excel(writer, index=False, sheet_name='ProfessionsBreakdown')
            st.download_button("📥 تحميل تقرير وتوزيع التخصصات (.xlsx)", data=out_prof_bytes.getvalue(), file_name="professions_breakdown.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    elif selected_menu == "🖨 ضبط اعدادات الطباعة و الهوامش":
        st.subheader("🖨 إعدادات الطباعة العامة والهيكل الإداري")
        current_set = get_print_settings()
        hierarchy_rows_for_reports = get_hierarchical_data()
        def _report_hierarchy_label(item):
            parts = [str(item.get(k) or "").strip() for k in ("authority", "directorate_section", "administration", "administration_section", "facility_name") if str(item.get(k) or "").strip()]
            return " — ".join(parts) if parts else "هيكل إداري غير محدد"
        hierarchy_options_for_reports = {"كل الهيكل الإداري (بدون تحديد جهة مستهدفة)": {}}
        for _hrow in hierarchy_rows_for_reports:
            _report_label = _report_hierarchy_label(_hrow)
            if _report_label in hierarchy_options_for_reports:
                _report_label += f" (سجل {_hrow.get('id', '')})"
            hierarchy_options_for_reports[_report_label] = {k: _hrow.get(k, "") or "" for k in ("governorate", "authority", "center", "directorate_section", "administration", "administration_section", "facility_name")}
        try:
            saved_report_hierarchy = json.loads(current_set.get("report_hierarchy_json", "{}") or "{}")
        except Exception:
            saved_report_hierarchy = {}
        saved_report_label = next((lab for lab, val in hierarchy_options_for_reports.items() if val == saved_report_hierarchy), "كل الهيكل الإداري (بدون تحديد جهة مستهدفة)")
        st.markdown("#### 🏢 نطاق الجهة المستهدفة في المطبوعات العامة")
        report_hierarchy_label = st.selectbox("اختر الجهة أو المستوى الإداري:", list(hierarchy_options_for_reports.keys()), index=list(hierarchy_options_for_reports.keys()).index(saved_report_label), key="print_report_hierarchy_select", help="يُستخدم الاختيار لتحديد الجهة المستهدفة وتسلسل الهيكل في المطبوعات العامة.")
        report_hierarchy_val = hierarchy_options_for_reports[report_hierarchy_label]
        st.markdown("---")
        st.markdown("#### 🏷️ شعارات الهيكل الإداري")
        st.caption("ارفع شعارات الجهة المحددة هنا. تُحفظ لكل مستوى إداري بصورة مستقلة وتُستخدم تلقائيًا في المطبوعات العامة التي تستهدف هذا المستوى، دون التأثير على شعارات الجهات الأخرى. إعدادات الشهادات تبقى منفصلة.")
        logo_scope_options = {label: value for label, value in hierarchy_options_for_reports.items() if value}
        if logo_scope_options:
            logo_scope_labels = list(logo_scope_options.keys())
            default_logo_label = report_hierarchy_label if report_hierarchy_label in logo_scope_options else logo_scope_labels[0]
            logo_scope_label = st.selectbox("الجهة التي تريد إدارة شعاراتها:", logo_scope_labels, index=logo_scope_labels.index(default_logo_label), key="hierarchy_logo_scope_select")
            logo_scope = logo_scope_options[logo_scope_label]
            scope_for_logo = {"scope_governorate": logo_scope.get("governorate", ""), "scope_authority": logo_scope.get("authority", ""), "scope_center": logo_scope.get("center", ""), "scope_directorate_section": logo_scope.get("directorate_section", ""), "scope_administration": logo_scope.get("administration", ""), "scope_administration_section": logo_scope.get("administration_section", ""), "scope_facility": logo_scope.get("facility_name", "")}
            existing_logos = get_hierarchy_print_logos(scope_for_logo)
            # Load exact-scope logos rather than inherited fallback logos, so one level never overwrites another.
            try:
                with db() as _logo_conn:
                    _saved_logo_row = _logo_conn.execute("SELECT logo1_base64,logo2_base64,logo3_base64 FROM hierarchy_print_logos WHERE scope_key=?", (_logo_scope_key(scope_for_logo),)).fetchone()
                exact_logos = list(_saved_logo_row) if _saved_logo_row else ["", "", ""]
            except Exception:
                exact_logos = ["", "", ""]
            logo_cols = st.columns(3)
            uploaded_logos = []
            for _idx, (_col, _label) in enumerate(zip(logo_cols, ("الشعار الأول", "الشعار الثاني", "الشعار الثالث"))):
                with _col:
                    if exact_logos[_idx]:
                        st.image(exact_logos[_idx], caption=f"{_label} الحالي", width=110)
                    _upload = st.file_uploader(f"رفع {_label}", type=["png", "jpg", "jpeg", "webp"], key=f"hierarchy_logo_upload_{_idx}_{hash(_logo_scope_key(scope_for_logo))}")
                    uploaded_logos.append(_upload)
            _save_col, _delete_col = st.columns(2)
            with _save_col:
                if st.button("💾 حفظ شعارات الجهة المحددة", use_container_width=True, key="save_hierarchy_logos_button"):
                    new_logos = list(exact_logos)
                    for _idx, _upload in enumerate(uploaded_logos):
                        if _upload is not None:
                            new_logos[_idx] = "data:" + _upload.type + ";base64," + base64.b64encode(_upload.getvalue()).decode("ascii")
                    save_hierarchy_print_logos(scope_for_logo, new_logos)
                    st.success("تم حفظ الشعارات لهذا المستوى الإداري فقط، وستُستخدم تلقائيًا في المطبوعات.")
                    st.rerun()
            with _delete_col:
                if st.button("🗑️ حذف شعارات الجهة المحددة", use_container_width=True, key="delete_hierarchy_logos_button"):
                    with db() as _logo_conn:
                        _logo_conn.execute("DELETE FROM hierarchy_print_logos WHERE scope_key=?", (_logo_scope_key(scope_for_logo),))
                    st.success("تم حذف الشعارات الخاصة بهذا المستوى فقط.")
                    st.rerun()
        else:
            st.info("أضف أجزاء الهيكل الإداري أولًا حتى تتمكن من تخصيص الشعارات لكل جهة.")
        st.markdown("---")
        st.markdown("#### ⚙️ إعداد عام")
        line_spacing_val = st.number_input("تباعد الأسطر الأساسي للمستندات غير المحدد لها إعداد خاص:", min_value=0.8, max_value=3.0, value=float(current_set.get("line_spacing", 1.25)), step=0.05, key="print_general_line_spacing")
        if st.button("💾 حفظ إعدادات الطباعة العامة", use_container_width=True, key="save_general_print_settings"):
            save_print_settings(
                "", "12mm", "auto", "8mm", "8mm", line_spacing_val,
                current_set.get("logo_base64", DEFAULT_LOGO) or "", current_set.get("logo2_base64", "") or "", current_set.get("logo3_base64", "") or "",
                current_set.get("bg_base64", ""), current_set.get("frame_base64", ""),
                current_set["default_cert_title"], current_set["default_cert_notes"],
                current_set["trainee_prefix"], current_set["trainee_title"], current_set["trainee_profession"],
                current_set.get("professions_list", []), cert_hierarchy=current_set.get("cert_hierarchy_json", "{}"), report_hierarchy=report_hierarchy_val,
                paper_print_settings=current_set.get("paper_print_settings_json", current_set.get("paper_print_settings", {}))
            )
            st.success("تم حفظ إعدادات الطباعة العامة والجهة المستهدفة.")
            st.rerun()

    elif selected_menu == "🎨 إعدادات الشهادات المخصصة":
        st.subheader("🎨 صفحة إدارة وضبط الشهادات المخصصة وطباعتها")
        selected_cert_subtab = st.selectbox(
            "اختر قسم الشهادات:",
            [":material/settings: إعدادات وتصميم الشهادة", ":material/print: طباعة الشهادات بناءً على التقارير (فرد / منشأة)"],
            key="cert_subtab_selector_v1",
        )
        if selected_cert_subtab == ":material/settings: إعدادات وتصميم الشهادة":
            if has_subtab_permission('🎨 إعدادات الشهادات المخصصة', '⚙ إعدادات وتصميم الشهادة'):
                st.markdown("#### 🏥 تحديد الهيكل الإداري لإعدادات الشهادة")
                cert_settings_scope = hierarchy_scope_widget("اختر الهيكل الإداري أولًا:", "cert_settings_scope_v1")
                if cert_settings_scope.get("_scope_denied"):
                    st.info("اختر الهيكل الإداري أولًا لعرض حقول إعدادات الشهادة. ستظل الحقول فارغة حتى تحديد النطاق.")
                else:
                    st.info("💡 هذه الصفحة مخصصة لضبط تصميم الشهادة والألقاب والمسافات والخلفية والشعارات.")
                    current_set = get_print_settings()
                    professions_options_list = current_set.get("professions_list", [
                        "أخصائي الأمراض المتوطنة", "طبيب بيطري", "أخصائي ميكروبيولوجي", "فني صحي متوطنة", "فني تمريض", "مسؤول وحدة متوطنة", "مراقب صحي", "أخصائي پاراتاسيتولوجي (طفيليات متوطنة)"
                    ])
                    # Legacy database field retained for compatibility; no certificate print header is used.
                    cert_hierarchy_val = {}
                    with st.form("dedicated_certificate_settings_form", clear_on_submit=False):
                        st.markdown("#### 🏷️ إعدادات الألقاب والوظيفة في الشهادة:")
                        col_p1, col_p2, col_p3 = st.columns(3)
                        with col_p1:
                            trainee_prefix_val = st.text_input("1. البادئة قبل الاسم (مثل: الزميل / الأستاذ):", value=current_set.get("trainee_prefix", ""))
                        with col_p2:
                            trainee_title_val = st.text_input("2. اللقب (يظهر أمام الاسم مباشرة):", value=current_set.get("trainee_title", "دكتور"))
                        with col_p3:
                            curr_prof = current_set.get("trainee_profession", "أخصائي الأمراض المتوطنة")
                            prof_idx = professions_options_list.index(curr_prof) if curr_prof in professions_options_list else 0
                            trainee_profession_val = st.selectbox("3. اختيار الوظيفة الافتراضية للشهادات:", professions_options_list, index=prof_idx)
                        cert_trainee_extra_val = st.text_input(
                            "4. نص إضافي لشهادة المتدرب (يظهر بعد سطر الوظيفة والمنشأة):",
                            value=current_set.get("cert_trainee_extra", ""),
                            placeholder="مثال: أتم حضور الدورة التدريبية بنجاح"
                        )
                        cert_facility_extra_val = st.text_input(
                            "5. نص إضافي لشهادة المنشأة (يظهر بعد سطر اسم المنشأة):",
                            value=current_set.get("cert_facility_extra", ""),
                            placeholder="مثال: اجتازت المنشأة متطلبات التقييم"
                        )
                        cert_facility_section_val = st.text_input(
                            "6. تصنيف القسم في شهادة المنشأة (يظهر قبل اسم المنشأة):",
                            value=current_set.get("cert_facility_section", ""),
                            placeholder="مثال: قسم المتوطنة"
                        )
                        st.markdown("#### 📐 التحكم بالمسافات بين الأسطر وتخطيط الشهادة:")
                        line_spacing_val = st.number_input("المسافة بين الأسطر داخل الشهادة:", min_value=0.8, max_value=3.0, value=float(current_set.get("line_spacing", 1.25)), step=0.05)
                        cert_box_inset_val = st.number_input(
                            "📐 حجم مربع محتوى الشهادة داخل صورة الخلفية (المسافة من الإطار):",
                            min_value=4.0, max_value=35.0,
                            value=float(str(current_set.get("cert_box_inset", "13mm")).replace("mm", "").strip() or 13),
                            step=0.5,
                            help="كلما زادت القيمة صغر مربع المحتوى وابتعد عن إطار الصورة. كلما قلت كبر مربع المحتوى واقترب من الإطار."
                        )
                        cert_box_inset_css = f"{cert_box_inset_val:g}mm"
                
                        st.markdown("#### 🖼 شعارات الشهادات المخصصة:")
                        col_logo1, col_logo2, col_logo3 = st.columns(3)
                        with col_logo1:
                            uploaded_logo1 = st.file_uploader("الشعار الأول (أعلى يمين - 1):", type=["png", "jpg", "jpeg"], key="cert_logo1")
                            remove_logo1 = st.checkbox("حذف الشعار الأول", key="c_rem1")
                        with col_logo2:
                            uploaded_logo2 = st.file_uploader("الشعار الثاني (أعلى يمين - 2):", type=["png", "jpg", "jpeg"], key="cert_logo2")
                            remove_logo2 = st.checkbox("حذف الشعار الثاني", key="c_rem2")
                        with col_logo3:
                            uploaded_logo3 = st.file_uploader("الشعار الثالث (أعلى يسار الشهادة):", type=["png", "jpg", "jpeg"], key="cert_logo3")
                            remove_logo3 = st.checkbox("حذف الشعار الثالث", key="c_rem3")
                
                        st.markdown("#### 🖼 خلفية الشهادة:")
                        uploaded_bg = st.file_uploader("رفع خلفية الشهادة (صورة):", type=["png", "jpg", "jpeg"], key="cert_bg")
                        remove_bg = st.checkbox("حذف الخلفية الحالية", key="c_rem_bg")
                
                        current_logo1_val = current_set["logo_base64"]
                        if remove_logo1:
                            current_logo1_val = DEFAULT_LOGO
                        elif uploaded_logo1 is not None:
                            current_logo1_val = f"data:image/{uploaded_logo1.type.split('/')[-1]};base64," + __import__("base64").b64encode(uploaded_logo1.read()).decode("utf-8")
                
                        current_logo2_val = current_set.get("logo2_base64", "")
                        if remove_logo2:
                            current_logo2_val = ""
                        elif uploaded_logo2 is not None:
                            current_logo2_val = f"data:image/{uploaded_logo2.type.split('/')[-1]};base64," + __import__("base64").b64encode(uploaded_logo2.read()).decode("utf-8")
                
                        current_logo3_val = current_set.get("logo3_base64", "")
                        if remove_logo3:
                            current_logo3_val = ""
                        elif uploaded_logo3 is not None:
                            current_logo3_val = f"data:image/{uploaded_logo3.type.split('/')[-1]};base64," + __import__("base64").b64encode(uploaded_logo3.read()).decode("utf-8")
                
                        current_bg_val = current_set.get("bg_base64", "")
                        if remove_bg:
                            current_bg_val = ""
                        elif uploaded_bg is not None:
                            current_bg_val = f"data:image/{uploaded_bg.type.split('/')[-1]};base64," + __import__("base64").b64encode(uploaded_bg.read()).decode("utf-8")
                
                        current_frame_val = current_set.get("frame_base64", "")
                
                        if st.form_submit_button("💾 حفظ إعدادات الشهادة المخصصة", use_container_width=True):
                            save_print_settings(
                                current_set["header_text"], current_set["margin_top"], "auto",
                                current_set["margin_right"], current_set["margin_left"], line_spacing_val,
                                current_logo1_val, current_logo2_val, current_logo3_val,
                                current_bg_val, current_frame_val,
                                current_set["default_cert_title"], current_set["default_cert_notes"],
                                trainee_prefix_val, trainee_title_val, trainee_profession_val, professions_options_list,
                                cert_box_inset_css, cert_trainee_extra_val, cert_facility_extra_val, cert_facility_section_val,
                                cert_hierarchy_val
                            )
                            st.success("✅ تم تحديث وحفظ ضبط الشهادات المخصصة بنجاح!")
                            st.rerun()

        if selected_cert_subtab == ":material/print: طباعة الشهادات بناءً على التقارير (فرد / منشأة)":
            if has_subtab_permission('🎨 إعدادات الشهادات المخصصة', '🖨 طباعة الشهادات بناءً على التقارير (فرد / منشأة)'):
                st.markdown("#### 🖨 طباعة الشهادات بناءً على التقارير")
                st.info("اختر طباعة شهادة فردية لمتدرب، أو شهادة تقييم للمنشأة بناءً على نتائج التقارير المعتمدة.")
                st.markdown("#### 🏥 تحديد نطاق الشهادات حسب الهيكل الإداري")
                cert_scope = hierarchy_scope_widget("نطاق الشهادات:", "cert_scope_v12")
                if cert_scope.get("_scope_denied"):
                    st.info("اختر الهيكل الإداري أولًا لعرض المتدربين والنتائج وخيارات طباعة الشهادات. ستظل البيانات فارغة حتى تحديد النطاق.")
                else:
                    cert_scope_sql, cert_scope_args = hierarchy_scope_sql("h", cert_scope)

                    # Support both legacy records and full hierarchy paths.
                    trainee_scope_sql, trainee_scope_args = hierarchy_filter_for_trainees(cert_scope, "t")

                    hierarchy_match_sql = (
                        "EXISTS (SELECT 1 FROM hierarchical_facilities h "
                        f"WHERE h.facility_name = t.facility AND ({cert_scope_sql}))"
                    )

                    combined_scope_sql = f"(({hierarchy_match_sql}) OR ({trainee_scope_sql}))"
                    combined_scope_args = tuple(cert_scope_args) + tuple(trainee_scope_args)

                    with db() as c:
                        all_facilities_list = [row[0] for row in c.execute(
                            f"SELECT DISTINCT t.facility FROM trainees t WHERE t.facility IS NOT NULL AND t.facility != '' AND t.hidden=0 AND {combined_scope_sql} ORDER BY t.facility",
                            combined_scope_args
                        ).fetchall()]
                    with db() as c:
                        all_facilities_list = [row[0] for row in c.execute(
                            f"""SELECT DISTINCT t.facility 
                                FROM exam_sessions s
                                JOIN trainees t ON t.id=s.trainee_id
                                LEFT JOIN exam_templates e ON e.id=s.template_id
                                WHERE s.status='submitted' AND t.facility IS NOT NULL AND t.facility != '' AND t.hidden=0 AND {combined_scope_sql} 
                                ORDER BY t.facility""",
                            combined_scope_args
                        ).fetchall()]
                        
                        sessions_full_list = c.execute("""SELECT DISTINCT s.id, t.name trainee_name, t.facility, t.profession trainee_profession,
                            s.score, s.max_score, s.percent, s.passed, e.name as tpl_name, e.exam_type
                            FROM exam_sessions s
                            JOIN trainees t ON t.id=s.trainee_id
                            LEFT JOIN exam_templates e ON e.id=s.template_id
                            WHERE s.status='submitted' AND t.hidden=0 AND {combined_scope_sql} ORDER BY s.id DESC""".format(combined_scope_sql=combined_scope_sql), combined_scope_args).fetchall()

                    if not sessions_full_list:
                        st.info("لا توجد اختبارات مكتملة أو معتمدة للمتدربين الظاهرين حتى الآن.")
                    else:
                        cert_print_type = st.radio(
                            "اختر نوع الشهادة:",
                            ["شهادة فردية (لمتدرب محدد)", "شهادة تقييم منشأة"],
                            horizontal=True
                        )
                        curr_sett = get_print_settings()

                        if cert_print_type == "شهادة فردية (لمتدرب محدد)":
                            sess_choices = {
                                f"متدرب: {s['trainee_name']} | الوظيفة: {s['trainee_profession']} | الجهة: {s['facility']} | النتيجة: {s['percent']}%": s['id']
                                for s in sessions_full_list
                            }
                            sel_sess_lbl = st.selectbox("اختر المتدرب للطباعة الفردية:", list(sess_choices.keys()))
                            chosen_sid_val = sess_choices[sel_sess_lbl]
                            cert_html_ind = generate_customizable_certificate_html(
                                chosen_sid_val,
                                curr_sett.get("default_cert_title"),
                                None,
                                hierarchy_scope=cert_scope
                            )
                            render_print_button_only(cert_html_ind, f"شهادة متدرب رقم {chosen_sid_val}")

                        else:
                            if not all_facilities_list:
                                st.info("لا توجد منشآت مسجلة.")
                            else:
                                sel_fac_print = st.selectbox("اختر المنشأة لإصدار شهادة تقييم لها:", all_facilities_list)
                                fac_filtered_sessions = [s for s in sessions_full_list if s['facility'] == sel_fac_print]
                                st.write(f"📊 عدد النتائج المعتمدة للمنشأة: **{len(fac_filtered_sessions)}**")
                                if fac_filtered_sessions:
                                    facility_html = generate_facility_certificate_html(
                                        sel_fac_print,
                                        [s['id'] for s in fac_filtered_sessions],
                                        "شهادة تقييم منشأة",
                                        hierarchy_scope=cert_scope
                                    )
                                    render_print_button_only(facility_html, f"شهادة تقييم منشأة {sel_fac_print}")
                                else:
                                    st.warning("⚠ لا توجد نتائج معتمدة لهذه المنشأة.")

    elif selected_menu == "🏥 الهيكل الإداري":
        st.subheader("🏥 إدارة الهيكل الإداري (مديرية / جهة ⬅ قسم المديرية ⬅ إدارة ⬅ قسم الإدارة ⬅ منشأة)")
        selected_hierarchy_subtab = st.selectbox(
            "اختر قسم الهيكل الإداري:",
            [":material/edit_note: إضافة يدوية", ":material/link: ربط الأقسام", ":material/upload_file: رفع الملفات", ":material/assignment: استعراض وإخفاء/إظهار/حذف"],
            key="hierarchy_subtab_selector_v1",
        )
        if selected_hierarchy_subtab == ":material/edit_note: إضافة يدوية":
            if has_subtab_permission('🏥 الهيكل الإداري', '✍ إضافة يدوية'):
                # Audit actual normalized links, not legacy path rows. A legacy path may
                # remain incomplete after the same administration/facility has already
                # been linked correctly through the hierarchy editor; it must not trigger
                # a false warning in that case.
                with db() as _audit_conn:
                    _missing_admin_rows = _audit_conn.execute("""
                        SELECT d.name AS administration, dr.name AS authority
                        FROM departments d
                        JOIN directorates dr ON dr.id=d.directorate_id
                        WHERE COALESCE(d.hidden,0)=0 AND COALESCE(dr.hidden,0)=0
                          AND NOT EXISTS (
                            SELECT 1 FROM department_directorate_sections l
                            JOIN directorate_sections ds ON ds.id=l.directorate_section_id
                            WHERE l.department_id=d.id AND COALESCE(ds.hidden,0)=0
                          )
                        ORDER BY dr.id,d.id
                    """).fetchall()
                    _missing_facility_rows = _audit_conn.execute("""
                        SELECT dr.name AS authority, d.name AS administration, f.name AS facility
                        FROM facilities f
                        JOIN departments d ON d.id=f.department_id
                        JOIN directorates dr ON dr.id=d.directorate_id
                        WHERE COALESCE(f.hidden,0)=0 AND COALESCE(d.hidden,0)=0 AND COALESCE(dr.hidden,0)=0
                          AND NOT EXISTS (
                            SELECT 1 FROM facility_administration_sections l
                            JOIN administration_sections a ON a.id=l.administration_section_id
                            WHERE l.facility_id=f.id AND a.department_id=d.id AND COALESCE(a.hidden,0)=0
                          )
                        ORDER BY dr.id,d.id,f.id
                    """).fetchall()
                _missing_directorate_section = hierarchy_ordered_unique(
                    f"{_r['authority']} — {_r['administration']}" for _r in _missing_admin_rows
                )
                _missing_admin_section = hierarchy_ordered_unique(
                    f"{_r['authority']} — {_r['administration']} — {_r['facility']}" for _r in _missing_facility_rows
                )
                if _missing_directorate_section or _missing_admin_section:
                    with st.expander("⚠️ مراجعة اكتمال روابط الهيكل الإداري", expanded=True):
                        st.warning("توجد سجلات قديمة لا تستكمل سلسلة التبعية المطلوبة؛ ستظل محفوظة في الإدارة، لكنها لن تظهر كاختيارات صالحة في الصفحات التابعة حتى ربطها بالأقسام الصحيحة.")
                        if _missing_directorate_section:
                            st.markdown("**إدارات تحتاج ربطًا بقسم مديرية:**")
                            st.write("، ".join(_missing_directorate_section))
                        if _missing_admin_section:
                            st.markdown("**منشآت تحتاج ربطًا بقسم إدارة:**")
                            st.write("، ".join(_missing_admin_section))
                        st.caption("لربط سجل موجود، أضف قسم المديرية/الإدارة أولًا، ثم أضف الإدارة/المنشأة نفسها مرة أخرى مع اختيار القسم الصحيح. سيُضاف الارتباط دون حذف ارتباطاتها الأخرى.")
                with st.expander("🌐 إضافة قسم مشترك لكل المديريات أو لكل الإدارات", expanded=False):
                    st.caption("ينشئ قسمًا بالاسم نفسه تحت كل مديرية/إدارة موجودة، مع إنشاء روابط مستقلة صحيحة لكل عنصر. لا تُنشأ نسخ مكررة داخل الجهة نفسها، ولا تُحذف الروابط الحالية.")
                    shared_kind = st.radio(
                        "نطاق القسم المشترك:",
                        ["قسم مشترك لكل المديريات", "قسم مشترك لكل الإدارات"],
                        horizontal=True,
                        key="hier_shared_section_kind_v1",
                    )
                    shared_name = st.text_input("اسم القسم المشترك:", key="hier_shared_section_name_v1", max_chars=160)
                    if st.button("➕ إنشاء القسم المشترك وربطه", key="hier_shared_section_create_v1", use_container_width=True):
                        shared_name = shared_name.strip()
                        if not shared_name:
                            st.warning("اكتب اسم القسم أولًا.")
                        else:
                            made = 0
                            linked = 0
                            stamp = now()
                            try:
                                with db() as _ssc:
                                    _ssc.execute("PRAGMA foreign_keys=ON")
                                    if shared_kind == "قسم مشترك لكل المديريات":
                                        _parents = _ssc.execute("SELECT id,name,hidden,created_at FROM directorates ORDER BY id").fetchall()
                                        for _parent in _parents:
                                            _did = int(_parent["id"])
                                            _ssc.execute("INSERT OR IGNORE INTO directorate_sections(directorate_id,name,hidden,created_at) VALUES(?,?,0,?)", (_did, shared_name, stamp))
                                            _sid_row = _ssc.execute("SELECT id FROM directorate_sections WHERE directorate_id=? AND name=?", (_did, shared_name)).fetchone()
                                            if not _sid_row:
                                                continue
                                            _sid = int(_sid_row[0])
                                            made += 1
                                            _deps_here = _ssc.execute("SELECT id FROM departments WHERE directorate_id=?", (_did,)).fetchall()
                                            for _dep in _deps_here:
                                                _depid = int(_dep[0])
                                                _cur = _ssc.execute("INSERT OR IGNORE INTO department_directorate_sections(department_id,directorate_section_id) VALUES(?,?)", (_depid, _sid))
                                                linked += max(0, _cur.rowcount)
                                                _ssc.execute("INSERT OR IGNORE INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden,directorate_section,administration_section) SELECT '', d.name, '', p.name, '', ?, COALESCE(p.hidden,0), ?, '' FROM departments p JOIN directorates d ON d.id=p.directorate_id WHERE p.id=? AND NOT EXISTS (SELECT 1 FROM hierarchical_facilities h WHERE h.authority=d.name AND h.administration=p.name AND h.directorate_section=? AND COALESCE(h.facility_name,'')='')", (stamp, shared_name, _depid, shared_name))
                                                if not _deps_here:
                                                    _ssc.execute("INSERT OR IGNORE INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden,directorate_section,administration_section) VALUES(?,?,?,?,?,?,?,?,?)", ("", str(_parent["name"]), "", "", "", stamp, 0, shared_name, ""))
                                    else:
                                        _parents = _ssc.execute("SELECT id,directorate_id,name,hidden,created_at FROM departments ORDER BY id").fetchall()
                                        for _parent in _parents:
                                            _depid = int(_parent["id"])
                                            _ssc.execute("INSERT OR IGNORE INTO administration_sections(department_id,name,hidden,created_at) VALUES(?,?,0,?)", (_depid, shared_name, stamp))
                                            _sid_row = _ssc.execute("SELECT id FROM administration_sections WHERE department_id=? AND name=?", (_depid, shared_name)).fetchone()
                                            if not _sid_row:
                                                continue
                                            _sid = int(_sid_row[0])
                                            made += 1
                                            _ssc.execute("INSERT OR IGNORE INTO administration_section_departments(administration_section_id,department_id) VALUES(?,?)", (_sid, _depid))
                                            _facs_here = _ssc.execute("SELECT id,name,hidden FROM facilities WHERE department_id=?", (_depid,)).fetchall()
                                            for _fac in _facs_here:
                                                _fid = int(_fac["id"])
                                                _cur = _ssc.execute("INSERT OR IGNORE INTO facility_administration_sections(facility_id,administration_section_id) VALUES(?,?)", (_fid, _sid))
                                                linked += max(0, _cur.rowcount)
                                                _ssc.execute("INSERT OR IGNORE INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden,directorate_section,administration_section) SELECT '', d.name, '', p.name, ?, ?, COALESCE(f.hidden,0), '', ? FROM departments p JOIN directorates d ON d.id=p.directorate_id JOIN facilities f ON f.department_id=p.id WHERE p.id=? AND f.id=? AND NOT EXISTS (SELECT 1 FROM hierarchical_facilities h WHERE h.authority=d.name AND h.administration=p.name AND h.facility_name=f.name AND h.administration_section=?)", (str(_fac["name"]), stamp, shared_name, _depid, _fid, shared_name))
                                            if not _facs_here:
                                                _ssc.execute("INSERT OR IGNORE INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden,directorate_section,administration_section) SELECT '', d.name, '', p.name, '', ?, COALESCE(p.hidden,0), '', ? FROM departments p JOIN directorates d ON d.id=p.directorate_id WHERE p.id=? AND NOT EXISTS (SELECT 1 FROM hierarchical_facilities h WHERE h.authority=d.name AND h.administration=p.name AND h.administration_section=? AND COALESCE(h.facility_name,'')='')", (stamp, shared_name, _depid, shared_name))
                                reindex_hierarchical_facilities()
                                sync_normalized_hierarchy()
                                st.success(f"تمت معالجة القسم «{shared_name}» بنجاح عبر {made} جهة/إدارة. أُضيف {linked} رابطًا جديدًا دون تكرار الروابط الموجودة.")
                                st.rerun()
                            except Exception as _shared_error:
                                st.error(f"تعذر إنشاء القسم المشترك: {_shared_error}")
                st.markdown("##### 📌 إضافة مستوى جديد تحت الجهة الأعلى")
                current_hier = get_hierarchical_data(include_hidden=True)
                add_level = st.selectbox("المستوى المراد إضافته:", ["مديرية / جهة", "قسم داخل المديرية", "إدارة", "قسم داخل الإدارة", "منشأة / وحدة الأمراض المتوطنة"], key="hier_add_level")
                auth_values = hierarchy_ordered_unique(r.get("authority") for r in current_hier)
                parent_sections = []
                parent_admin_sections = []
                if add_level == "مديرية / جهة":
                    parent_auth = ""
                    parent_admin = ""
                else:
                    if not auth_values:
                        st.info("أضف المديرية / الجهة أولًا حتى يمكنك إضافة المستويات التابعة لها.")
                    parent_auth = st.selectbox("اختر المديرية / الجهة الأعلى:", auth_values, key="hier_add_parent_authority") if auth_values else ""
                    rows_for_authority = [r for r in current_hier if str(r.get("authority") or "").strip() == parent_auth]
                    admin_values = hierarchy_ordered_unique(r.get("administration") for r in rows_for_authority if str(r.get("administration") or "").strip())
                    directorate_section_values = hierarchy_ordered_unique(r.get("directorate_section") for r in rows_for_authority if str(r.get("directorate_section") or "").strip())
                    if add_level == "إدارة":
                        parent_sections = st.multiselect("اختر قسم المديرية أو الأقسام التابعة لها هذه الإدارة (إلزامي):", directorate_section_values, key="hier_add_parent_sections")
                    if add_level == "قسم داخل المديرية":
                        parent_admin = ""
                    elif add_level in ("قسم داخل الإدارة", "منشأة / وحدة الأمراض المتوطنة"):
                        parent_admin = st.selectbox("اختر الإدارة التابعة لها:", admin_values, key="hier_add_parent_admin") if admin_values else ""
                        if not admin_values:
                            st.info("أضف إدارة تحت المديرية المختارة أولًا.")
                        if add_level == "منشأة / وحدة الأمراض المتوطنة" and parent_admin:
                            rows_for_admin = [r for r in rows_for_authority if str(r.get("administration") or "").strip() == parent_admin]
                            admin_section_values = hierarchy_ordered_unique(r.get("administration_section") for r in rows_for_admin if str(r.get("administration_section") or "").strip())
                            parent_admin_sections = st.multiselect("اختر قسم الإدارة أو الأقسام التابعة لها المنشأة (إلزامي):", admin_section_values, key="hier_add_parent_admin_sections")
                    else:
                        parent_admin = ""
                with st.form("manual_hierarchical_form", clear_on_submit=True):
                    st.text_input("جمهورية مصر العربية", value="جمهورية مصر العربية", disabled=True, key="hier_country_fixed")
                    st.text_input("وزارة الصحة والسكان", value="وزارة الصحة والسكان", disabled=True, key="hier_ministry_fixed")
                    label_map = {"مديرية / جهة":"اسم المديرية / الجهة الجديدة:", "قسم داخل المديرية":"اسم القسم داخل المديرية:", "إدارة":"اسم الإدارة الجديدة:", "قسم داخل الإدارة":"اسم القسم داخل الإدارة:", "منشأة / وحدة الأمراض المتوطنة":"اسم المنشأة / وحدة الأمراض المتوطنة الجديدة:"}
                    new_node_name = st.text_input(label_map[add_level])
                    if st.form_submit_button("💾 إضافة المستوى التابع", use_container_width=True):
                        node = new_node_name.strip()
                        if not node:
                            st.warning("اكتب اسم المستوى الجديد أولًا.")
                        elif add_level != "مديرية / جهة" and not parent_auth:
                            st.warning("اختر المديرية / الجهة الأعلى أولًا.")
                        elif add_level in ("قسم داخل الإدارة", "منشأة / وحدة الأمراض المتوطنة") and not parent_admin:
                            st.warning("اختر الإدارة الأعلى أولًا.")
                        elif add_level == "إدارة" and not parent_sections:
                            st.warning("اختر قسمًا واحدًا على الأقل من أقسام المديرية التابعة لها الإدارة.")
                        elif add_level == "منشأة / وحدة الأمراض المتوطنة" and not parent_admin_sections:
                            st.warning("اختر قسمًا واحدًا على الأقل من أقسام الإدارة التابعة لها المنشأة.")
                        else:
                            auth_value = node if add_level == "مديرية / جهة" else parent_auth
                            admin_value = node if add_level == "إدارة" else (parent_admin if add_level in ("قسم داخل الإدارة", "منشأة / وحدة الأمراض المتوطنة") else "")
                            facility_value = node if add_level == "منشأة / وحدة الأمراض المتوطنة" else ""
                            directorate_section_value = node if add_level == "قسم داخل المديرية" else ""
                            administration_section_value = node if add_level == "قسم داخل الإدارة" else ""
                            path_sections = parent_sections if add_level == "إدارة" else [""]
                            path_admin_sections = parent_admin_sections if add_level == "منشأة / وحدة الأمراض المتوطنة" else [""]
                            inserted = False
                            with db() as c:
                                if add_level == "مديرية / جهة":
                                    exists = c.execute("SELECT 1 FROM hierarchical_facilities WHERE authority=? AND COALESCE(directorate_section,'')='' AND COALESCE(administration,'')='' AND COALESCE(facility_name,'')='' LIMIT 1", (auth_value,)).fetchone()
                                elif add_level == "قسم داخل المديرية":
                                    exists = c.execute("SELECT 1 FROM hierarchical_facilities WHERE authority=? AND directorate_section=? LIMIT 1", (auth_value, node)).fetchone()
                                elif add_level == "إدارة":
                                    existing_sections = {str(r[0]) for r in c.execute("SELECT directorate_section FROM hierarchical_facilities WHERE authority=? AND administration=? AND COALESCE(administration,'')<>''", (auth_value, admin_value)).fetchall()}
                                    exists = all(str(s) in existing_sections for s in path_sections)
                                elif add_level == "قسم داخل الإدارة":
                                    exists = c.execute("SELECT 1 FROM hierarchical_facilities WHERE authority=? AND administration=? AND administration_section=? LIMIT 1", (auth_value, admin_value, node)).fetchone()
                                else:
                                    existing_sections = {str(r[0]) for r in c.execute("SELECT administration_section FROM hierarchical_facilities WHERE authority=? AND administration=? AND facility_name=?", (auth_value, admin_value, facility_value)).fetchall()}
                                    exists = all(str(s) in existing_sections for s in path_admin_sections)
                                if not exists:
                                    if add_level == "إدارة":
                                        for section_name in path_sections:
                                            c.execute("INSERT INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden,directorate_section,administration_section) VALUES(?,?,?,?,?,?,?,?,?)", ("", auth_value, "", admin_value, "", now(), 0, section_name, ""))
                                    elif add_level == "منشأة / وحدة الأمراض المتوطنة":
                                        for section_name in path_admin_sections:
                                            c.execute("INSERT INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden,directorate_section,administration_section) VALUES(?,?,?,?,?,?,?,?,?)", ("", auth_value, "", admin_value, facility_value, now(), 0, "", section_name))
                                    else:
                                        c.execute("INSERT INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden,directorate_section,administration_section) VALUES(?,?,?,?,?,?,?,?,?)", ("", auth_value, "", admin_value, facility_value, now(), 0, directorate_section_value, administration_section_value))
                                    inserted = True
                            if not inserted:
                                st.warning("هذا المستوى مسجل بالفعل بالارتباطات المحددة.")
                            else:
                                reindex_hierarchical_facilities()
                                sync_normalized_hierarchy()
                                st.success("تمت إضافة المستوى الإداري وربطه بالارتباطات المحددة بنجاح.")
                                st.rerun()
        if selected_hierarchy_subtab == ":material/link: ربط الأقسام":
            st.markdown("### 🔗 ربط الهيكل الإداري من المستوى الأعلى إلى المستويات التابعة")
            st.caption("المديرية ← أقسام المديرية ← الإدارات ← أقسام الإدارات ← المنشآت. يتم حفظ كل علاقة في جدول الربط الخاص بها دون حذف سجلات العناصر.")
            with db() as _hc:
                _dirs = _hc.execute("SELECT id,name FROM directorates WHERE COALESCE(hidden,0)=0 ORDER BY id").fetchall()
                _deps = _hc.execute("SELECT id,name,directorate_id FROM departments WHERE COALESCE(hidden,0)=0 ORDER BY id").fetchall()
                _dsecs = _hc.execute("SELECT id,name,directorate_id FROM directorate_sections WHERE COALESCE(hidden,0)=0 ORDER BY id").fetchall()
                _asecs = _hc.execute("SELECT id,name,department_id FROM administration_sections WHERE COALESCE(hidden,0)=0 ORDER BY id").fetchall()
                _facs = _hc.execute("SELECT id,name,department_id FROM facilities WHERE COALESCE(hidden,0)=0 ORDER BY id").fetchall()
                _dep_dsec = {}
                for _r in _hc.execute("SELECT department_id,directorate_section_id FROM department_directorate_sections").fetchall():
                    _dep_dsec.setdefault(int(_r['directorate_section_id']), []).append(int(_r['department_id']))
                _dep_asec = {}
                for _r in _hc.execute("SELECT department_id,administration_section_id FROM administration_section_departments").fetchall():
                    _dep_asec.setdefault(int(_r['department_id']), []).append(int(_r['administration_section_id']))
                _asec_fac = {}
                for _r in _hc.execute("SELECT facility_id,administration_section_id FROM facility_administration_sections").fetchall():
                    _asec_fac.setdefault(int(_r['administration_section_id']), []).append(int(_r['facility_id']))
            _dir_name = {int(x['id']): str(x['name']) for x in _dirs}
            _dep_name = {int(x['id']): str(x['name']) for x in _deps}
            _dsec_name = {int(x['id']): str(x['name']) for x in _dsecs}
            _asec_name = {int(x['id']): str(x['name']) for x in _asecs}
            _fac_name = {int(x['id']): str(x['name']) for x in _facs}
            _dsec_labels = {int(x['id']): f"{x['name']} — المديرية: {_dir_name.get(int(x['directorate_id']), 'غير محددة')} (#{int(x['id'])})" for x in _dsecs}
            _asec_labels = {int(x['id']): f"{x['name']} — الإدارة: {_dep_name.get(int(x['department_id']), 'غير محددة')} (#{int(x['id'])})" for x in _asecs}
            _dep_labels = {int(x['id']): f"{x['name']} — المديرية الأصلية: {_dir_name.get(int(x['directorate_id']), 'غير محددة')} (#{int(x['id'])})" for x in _deps}
            _fac_labels = {int(x['id']): f"{x['name']} (#{int(x['id'])})" for x in _facs}
            _new_dep_dsec, _new_dep_asec, _new_asec_fac = {}, {}, {}
            # واجهة ربط منظمة على هيئة مجموعات قابلة للطي لكل مديرية وإدارة.
            with st.form("hierarchy_relationships_parent_first_form", clear_on_submit=False):
                st.markdown("### 🔗 خريطة الربط الإداري")
                st.caption("افتح المجموعة المطلوبة فقط. تظهر العناصر مرتبة حسب المعرّف، وتظل المنشآت محصورة في الإدارة التابعة لها.")
                _counts = st.columns(5)
                _counts[0].metric("المديريات", len(_dirs))
                _counts[1].metric("أقسام المديريات", len(_dsecs))
                _counts[2].metric("الإدارات", len(_deps))
                _counts[3].metric("أقسام الإدارات", len(_asecs))
                _counts[4].metric("المنشآت", len(_facs))
                _new_dep_dsec, _new_dep_asec, _new_asec_fac = {}, {}, {}

                with st.expander("① أقسام كل مديرية والإدارات التابعة", expanded=True):
                    st.info("كل قسم مديرية يتبع مديرية واحدة، وتظهر له الإدارات التابعة للمديرية نفسها.")
                    for _d in _dirs:
                        _parent_id = int(_d['id'])
                        _d_sections = [x for x in _dsecs if int(x['directorate_id']) == _parent_id]
                        _d_departments = [x for x in _deps if int(x['directorate_id']) == _parent_id]
                        with st.container(border=True):
                            st.markdown(f"**المديرية رقم {_parent_id}: {_d['name']}**")
                            st.caption(f"{len(_d_sections)} قسم مديرية · {len(_d_departments)} إدارة")
                            if _d_sections:
                                st.write("أقسام المديرية: " + "، ".join(f"{x['name']} (#{int(x['id'])})" for x in _d_sections))
                            else:
                                st.caption("لا توجد أقسام مسجلة لهذه المديرية.")
                            for _dsec in _d_sections:
                                _sid = int(_dsec['id'])
                                _eligible = _d_departments
                                _opts = [_dep_labels[int(x['id'])] for x in _eligible]
                                _to_id = {_dep_labels[int(x['id'])]: int(x['id']) for x in _eligible}
                                _sel = st.multiselect(
                                    f"الإدارات التابعة للقسم #{_sid} — {_dsec['name']}",
                                    _opts, default=_opts, key=f"hier_dsec_departments_{_sid}"
                                )
                                _new_dep_dsec[_sid] = [_to_id[x] for x in _sel if x in _to_id]

                with st.expander("② أقسام كل إدارة", expanded=False):
                    st.caption("تُعرض الأقسام تحت إدارتها فقط، وبترتيب المعرّف.")
                    for _dep in _deps:
                        _did = int(_dep['id'])
                        _eligible = [x for x in _asecs if int(x['department_id']) == _did]
                        _opts = [_asec_labels[int(x['id'])] for x in _eligible]
                        _to_id = {_asec_labels[int(x['id'])]: int(x['id']) for x in _eligible}
                        _cur = [_asec_labels[x] for x in _dep_asec.get(_did, []) if x in _to_id]
                        with st.container(border=True):
                            st.markdown(f"**الإدارة رقم {_did}: {_dep['name']}**")
                            st.multiselect(
                                f"الأقسام التابعة ({len(_eligible)})", _opts, default=_cur,
                                key=f"hier_dep_asections_{_did}"
                            )
                            # Read widget value from session state after render to retain selected IDs.
                            _sel = st.session_state.get(f"hier_dep_asections_{_did}", _cur)
                            _new_dep_asec[_did] = [_to_id[x] for x in _sel if x in _to_id]

                with st.expander("③ منشآت كل قسم إدارة", expanded=False):
                    st.caption("كل قسم إدارة يعرض منشآت إدارته فقط. يمكن ربط منشأة بأكثر من قسم دون تكرار سجلها.")
                    for _dep in _deps:
                        _parent_dep_id = int(_dep['id'])
                        _dep_sections = [x for x in _asecs if int(x['department_id']) == _parent_dep_id]
                        _dep_facilities = [x for x in _facs if int(x['department_id']) == _parent_dep_id]
                        with st.container(border=True):
                            st.markdown(f"**الإدارة #{_parent_dep_id} — {_dep['name']}** · {len(_dep_sections)} قسم · {len(_dep_facilities)} منشأة")
                            if not _dep_sections:
                                st.caption("لا توجد أقسام إدارة لهذه الإدارة.")
                            for _asec in _dep_sections:
                                _asid = int(_asec['id'])
                                _linked_facility_ids = set(_asec_fac.get(_asid, []))
                                _eligible_facilities = [x for x in _dep_facilities if int(x['id']) in _linked_facility_ids or int(x['department_id']) == _parent_dep_id]
                                _opts = [_fac_labels[int(x['id'])] for x in _eligible_facilities]
                                _to_id = {_fac_labels[int(x['id'])]: int(x['id']) for x in _eligible_facilities}
                                _sel = st.multiselect(
                                    f"قسم الإدارة #{_asid}: {_asec['name']} — المنشآت",
                                    _opts, default=_opts, key=f"hier_asec_facilities_{_asid}"
                                )
                                _new_asec_fac[_asid] = [_to_id[x] for x in _sel if x in _to_id]

                _save_hierarchy_relationships = st.form_submit_button("💾 حفظ علاقات الهيكل", use_container_width=True, type="primary")
            if _save_hierarchy_relationships:
                with db() as _sc:
                    _sc.execute("PRAGMA foreign_keys=ON")
                    _sc.execute("BEGIN")
                    for _table in ("department_directorate_sections", "administration_section_departments", "facility_administration_sections"):
                        _sc.execute(f"DELETE FROM {_table}")
                    for _sid, _ids in _new_dep_dsec.items():
                        for _did in _ids:
                            _sc.execute("INSERT OR IGNORE INTO department_directorate_sections(department_id,directorate_section_id) VALUES(?,?)", (_did, _sid))
                    for _did, _ids in _new_dep_asec.items():
                        for _asid in _ids:
                            _sc.execute("INSERT OR IGNORE INTO administration_section_departments(department_id,administration_section_id) VALUES(?,?)", (_did, _asid))
                    for _asid, _ids in _new_asec_fac.items():
                        for _fid in _ids:
                            _sc.execute("INSERT OR IGNORE INTO facility_administration_sections(facility_id,administration_section_id) VALUES(?,?)", (_fid, _asid))
                st.success("تم حفظ العلاقات: قسم المديرية ← الإدارات، الإدارة ← أقسامها، وقسم الإدارة ← المنشآت.")
                st.rerun()

        if selected_hierarchy_subtab == ":material/upload_file: رفع الملفات":
            if has_subtab_permission('🏥 الهيكل الإداري', '📥 رفع الملفات'):
                st.markdown("## 📥 رفع ملفات الهيكل الإداري")
                st.markdown("**أدوات رفع المستويات الأساسية:** مديريات / جهات ← إدارات حسب المديرية المختارة ← منشآت حسب الإدارة المختارة. ويمكن إضافة أقسام المديرية وأقسام الإدارة من الإضافة اليدوية.")
                st.caption("ارفع المستويات الأساسية على حدة. لإضافة قسم داخل المديرية أو داخل الإدارة استخدم الإضافة اليدوية مع تحديد المستوى الأب. يقبل الرفع ملفات Excel وCSV، وكل صف يمثل اسماً واحداً.")

                def _hierarchy_names_from_upload(uploaded_file, accepted_columns):
                    """Read a one-column hierarchy file, accepting common Arabic/English headers."""
                    if uploaded_file is None:
                        return []
                    uploaded_file.seek(0)
                    frame = pd.read_csv(uploaded_file) if uploaded_file.name.lower().endswith('.csv') else pd.read_excel(uploaded_file)
                    if frame.empty:
                        return []
                    chosen = next((col for col in accepted_columns if col in frame.columns), None)
                    if chosen is None:

                        if len(frame.columns) == 1:
                            chosen = frame.columns[0]
                        else:
                            raise ValueError("لم أجد عمود الأسماء المطلوب. استخدم عنوان العمود الموضح أسفل أداة الرفع أو ارفع ملفاً بعمود واحد فقط.")
                    names = []
                    for value in frame[chosen].tolist():
                        if pd.isna(value):
                            continue
                        name = str(value).strip()
                        if name and name.lower() not in {"nan", "none"}:
                            names.append(name)

                    return list(dict.fromkeys(names))

                current_upload_hierarchy = get_hierarchical_data(include_hidden=True)
                upload_authorities = hierarchy_ordered_unique(r.get("authority") for r in current_upload_hierarchy)
                upload_admin_rows = [r for r in current_upload_hierarchy if str(r.get("administration") or "").strip()]

                with st.expander("1️⃣ رفع المديريات / الجهات", expanded=True):
                    st.caption("عنوان العمود المقترح: المديرية / الجهة — أو ارفع ملفاً بعمود واحد للأسماء.")
                    upload_authorities_file = st.file_uploader("ملف المديريات / الجهات (.xlsx أو .xls أو .csv)", type=["xlsx", "xls", "csv"], key="hier_upload_authorities_file")
                    if st.button("⬆️ استيراد المديريات / الجهات", key="hier_import_authorities_btn", use_container_width=True, disabled=upload_authorities_file is None):
                        try:
                            names = _hierarchy_names_from_upload(upload_authorities_file, ["المديرية / الجهة", "المديرية", "الجهة", "authority", "Authority", "اسم المديرية", "اسم الجهة"])
                            added = 0
                            with db() as c:
                                for name in names:
                                    exists = c.execute("SELECT 1 FROM hierarchical_facilities WHERE authority=? AND COALESCE(administration,'')='' AND COALESCE(facility_name,'')='' LIMIT 1", (name,)).fetchone()
                                    if not exists:
                                        c.execute("INSERT INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden) VALUES(?,?,?,?,?,?,?)", ("", name, "", "", "", now(), 0))
                                        added += 1
                            reindex_hierarchical_facilities()
                            sync_normalized_hierarchy()
                            st.success(f"تم استيراد {added} مديرية / جهة جديدة. تم تجاهل الأسماء الموجودة مسبقاً.")
                            st.rerun()
                        except Exception as e:
                            st.error(f"تعذر استيراد المديريات / الجهات: {e}")

                with st.expander("2️⃣ رفع الإدارات التابعة لأقسام مديرية محددة", expanded=True):
                    upload_parent_authority = st.selectbox("اختر المديرية / الجهة التي ستتبعها الإدارات:", upload_authorities, key="hier_upload_admin_parent", placeholder="اختر المديرية / الجهة") if upload_authorities else None
                    upload_parent_rows = [r for r in current_upload_hierarchy if str(r.get("authority") or "").strip() == str(upload_parent_authority or "")]
                    upload_parent_sections = hierarchy_ordered_unique(r.get("directorate_section") for r in upload_parent_rows if str(r.get("directorate_section") or "").strip())
                    upload_admin_parent_sections = st.multiselect("اختر قسمًا واحدًا أو أكثر تتبعها هذه الإدارات (إلزامي):", upload_parent_sections, key="hier_upload_admin_parent_sections")
                    st.caption("عنوان العمود المقترح: الإدارة — أو ارفع ملفاً بعمود واحد لأسماء الإدارات.")
                    upload_admins_file = st.file_uploader("ملف الإدارات (.xlsx أو .xls أو .csv)", type=["xlsx", "xls", "csv"], key="hier_upload_admins_file")
                    if not upload_authorities:
                        st.info("ارفع المديريات / الجهات أولاً حتى تظهر هنا.")
                    if st.button("⬆️ استيراد الإدارات للمديرية المختارة", key="hier_import_admins_btn", use_container_width=True, disabled=(upload_admins_file is None or not upload_parent_authority or not upload_admin_parent_sections)):
                        try:
                            names = _hierarchy_names_from_upload(upload_admins_file, ["الإدارة", "اسم الإدارة", "administration", "Administration", "department", "Department"])
                            added = 0
                            with db() as c:
                                for name in names:
                                    existing_sections = {str(r[0] or "") for r in c.execute("SELECT directorate_section FROM hierarchical_facilities WHERE authority=? AND administration=?", (upload_parent_authority, name)).fetchall()}
                                    missing_sections = [section_name for section_name in upload_admin_parent_sections if section_name not in existing_sections]
                                    if missing_sections:
                                        for section_name in missing_sections:
                                            c.execute("INSERT INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden,directorate_section,administration_section) VALUES(?,?,?,?,?,?,?,?,?)", ("", upload_parent_authority, "", name, "", now(), 0, section_name, ""))
                                        added += 1
                            reindex_hierarchical_facilities()
                            sync_normalized_hierarchy()
                            st.success(f"تم استيراد {added} إدارة جديدة تحت {upload_parent_authority}.")
                            st.rerun()
                        except Exception as e:
                            st.error(f"تعذر استيراد الإدارات: {e}")

                with st.expander("3️⃣ رفع المنشآت التابعة لإدارة محددة", expanded=True):
                    upload_facility_authority = st.selectbox("اختر المديرية / الجهة:", upload_authorities, key="hier_upload_facility_authority", placeholder="اختر المديرية / الجهة") if upload_authorities else None
                    upload_facility_admins = hierarchy_ordered_unique(r.get("administration") for r in upload_admin_rows if str(r.get("authority") or "").strip() == str(upload_facility_authority or ""))
                    upload_facility_admin = st.selectbox("اختر الإدارة التي ستتبعها المنشآت:", upload_facility_admins, key="hier_upload_facility_admin", placeholder="اختر الإدارة") if upload_facility_admins else None
                    upload_facility_admin_rows = [r for r in current_upload_hierarchy if str(r.get("authority") or "").strip() == str(upload_facility_authority or "") and str(r.get("administration") or "").strip() == str(upload_facility_admin or "")]
                    upload_facility_admin_sections = hierarchy_ordered_unique(r.get("administration_section") for r in upload_facility_admin_rows if str(r.get("administration_section") or "").strip())
                    upload_facility_parent_sections = st.multiselect("اختر قسمًا واحدًا أو أكثر تتبعها المنشآت (إلزامي):", upload_facility_admin_sections, key="hier_upload_facility_parent_sections")
                    st.caption("عنوان العمود المقترح: المنشأة / وحدة الأمراض المتوطنة — أو ارفع ملفاً بعمود واحد لأسماء المنشآت.")
                    upload_facilities_file = st.file_uploader("ملف المنشآت (.xlsx أو .xls أو .csv)", type=["xlsx", "xls", "csv"], key="hier_upload_facilities_file")
                    if upload_facility_authority and not upload_facility_admins:
                        st.info("لا توجد إدارات تحت المديرية المختارة. ارفع الإدارات أولاً.")
                    if st.button("⬆️ استيراد المنشآت للإدارة المختارة", key="hier_import_facilities_btn", use_container_width=True, disabled=(upload_facilities_file is None or not upload_facility_authority or not upload_facility_admin or not upload_facility_parent_sections)):
                        try:
                            names = _hierarchy_names_from_upload(upload_facilities_file, ["المنشأة / وحدة الأمراض المتوطنة", "المنشأة", "وحدة الأمراض المتوطنة", "اسم المنشأة", "facility_name", "Facility", "facility"])
                            added = 0
                            with db() as c:
                                for name in names:
                                    existing_sections = {str(r[0] or "") for r in c.execute("SELECT administration_section FROM hierarchical_facilities WHERE authority=? AND administration=? AND facility_name=?", (upload_facility_authority, upload_facility_admin, name)).fetchall()}
                                    missing_sections = [section_name for section_name in upload_facility_parent_sections if section_name not in existing_sections]
                                    if missing_sections:
                                        for section_name in missing_sections:
                                            c.execute("INSERT INTO hierarchical_facilities(governorate,authority,center,administration,facility_name,created_at,hidden,directorate_section,administration_section) VALUES(?,?,?,?,?,?,?,?,?)", ("", upload_facility_authority, "", upload_facility_admin, name, now(), 0, "", section_name))
                                        added += 1
                            reindex_hierarchical_facilities()
                            sync_normalized_hierarchy()
                            st.success(f"تم استيراد {added} منشأة جديدة تحت إدارة {upload_facility_admin}.")
                            st.rerun()
                        except Exception as e:
                            st.error(f"تعذر استيراد المنشآت: {e}")

                st.markdown("---")
                st.markdown("##### 📄 تنزيل نموذج هيكل إداري فارغ للتعبئة وإعادة الرفع")
                st.caption("يمكنك تعبئة المستويات الإدارية: المديرية / الجهة، قسم المديرية، الإدارة، قسم الإدارة، والمنشأة / وحدة الأمراض المتوطنة. اترك صف العناوين كما هو. يمكن ربط الإدارة بأكثر من قسم مديرية، والمنشأة بأكثر من قسم إدارة؛ سجّل صفًا لكل ارتباط مطلوب.")
                hierarchy_template = pd.DataFrame(columns=["المديرية / الجهة", "قسم المديرية", "الإدارة", "قسم الإدارة", "المنشأة / وحدة الأمراض المتوطنة"])
                hierarchy_template_bytes = io.BytesIO()
                with pd.ExcelWriter(hierarchy_template_bytes, engine="openpyxl") as writer:
                    hierarchy_template.to_excel(writer, index=False, sheet_name="HierarchicalFacilities")
                st.download_button(
                    "📥 تحميل نموذج الهيكل الإداري الفارغ (.xlsx)",
                    data=hierarchy_template_bytes.getvalue(),
                    file_name="hierarchical_facilities_template.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                    key="download_empty_hierarchy_template",
                )
                st.markdown("---")
                st.info("استخدم أدوات الرفع الثلاثة أعلاه حسب المستوى المطلوب. تم إخفاء أداة الرفع العامة القديمة لتجنب رفع البيانات في المستوى الخطأ.")
                st.markdown("---")
                st.markdown("##### 📥 تحميل شيت إكسيل الهيكل الإداري الحالي:")
                # Export each hierarchy level from its own normalized table. IDs are
                # independent within each level; legacy path-row IDs are never shown as entity IDs.
                with db() as _exp_c:
                    _dir_rows = _exp_c.execute("SELECT id, name, hidden, created_at FROM directorates ORDER BY id").fetchall()
                    _dsec_rows = _exp_c.execute("SELECT s.id, d.name AS directorate, s.name, s.hidden, s.created_at FROM directorate_sections s JOIN directorates d ON d.id=s.directorate_id ORDER BY s.id").fetchall()
                    _dep_rows = _exp_c.execute("SELECT p.id, d.name AS directorate, p.name, p.hidden, p.created_at FROM departments p JOIN directorates d ON d.id=p.directorate_id ORDER BY p.id").fetchall()
                    _asec_rows = _exp_c.execute("SELECT s.id, d.name AS administration, s.name, s.hidden, s.created_at FROM administration_sections s JOIN departments d ON d.id=s.department_id ORDER BY s.id").fetchall()
                    _fac_rows = _exp_c.execute("SELECT f.id, d.name AS administration, f.name, f.hidden, f.created_at FROM facilities f JOIN departments d ON d.id=f.department_id ORDER BY f.id").fetchall()
                if any((_dir_rows, _dsec_rows, _dep_rows, _asec_rows, _fac_rows)):
                    _sheets = {
                        'المديريات': pd.DataFrame([dict(r) for r in _dir_rows]).rename(columns={'id':'معرّف المديرية','name':'اسم المديرية','hidden':'مخفية','created_at':'تاريخ الإنشاء'}),
                        'أقسام المديرية': pd.DataFrame([dict(r) for r in _dsec_rows]).rename(columns={'id':'معرّف قسم المديرية','directorate':'المديرية','name':'اسم القسم','hidden':'مخفي','created_at':'تاريخ الإنشاء'}),
                        'الإدارات': pd.DataFrame([dict(r) for r in _dep_rows]).rename(columns={'id':'معرّف الإدارة','directorate':'المديرية','name':'اسم الإدارة','hidden':'مخفية','created_at':'تاريخ الإنشاء'}),
                        'أقسام الإدارة': pd.DataFrame([dict(r) for r in _asec_rows]).rename(columns={'id':'معرّف قسم الإدارة','administration':'الإدارة','name':'اسم القسم','hidden':'مخفي','created_at':'تاريخ الإنشاء'}),
                        'المنشآت': pd.DataFrame([dict(r) for r in _fac_rows]).rename(columns={'id':'معرّف المنشأة','administration':'الإدارة','name':'اسم المنشأة','hidden':'مخفية','created_at':'تاريخ الإنشاء'}),
                    }
                    output_hier = io.BytesIO()
                    with pd.ExcelWriter(output_hier, engine='openpyxl') as writer:
                        for _sheet_name, _frame in _sheets.items():
                            if _frame.empty:
                                _frame = pd.DataFrame(columns=list(_frame.columns))
                            _frame.to_excel(writer, index=False, sheet_name=_sheet_name[:31])
                    st.download_button("📥 تحميل الهيكل الإداري — سجلات مستقلة لكل مستوى (.xlsx)", data=output_hier.getvalue(), file_name="hierarchy_independent_levels.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", use_container_width=True)
                    st.caption("كل مستوى له جدول وسلسلة معرّفات مستقلة: مديريات، أقسام مديرية، إدارات، أقسام إدارة، ومنشآت. علاقات الأقسام محفوظة في جداول الربط ولا تُنشأ نسخ مكررة من الكيان.")
                else:
                    st.info("لا توجد بيانات مسجلة في الهيكل الإداري للتحميل حالياً.")
        if selected_hierarchy_subtab == ":material/assignment: استعراض وإخفاء/إظهار/حذف":
            if has_subtab_permission('🏥 الهيكل الإداري', '📋 استعراض وإخفاء/إظهار/حذف'):
                hier_rows_all = get_hierarchical_data(include_hidden=True)
                st.markdown("##### ♻️ تفريغ الهيكل الإداري وإعادة بدء التكويد")
                st.warning("هذا الإجراء يحذف جميع المديريات والإدارات والمنشآت من جدول الهيكل الإداري نهائيًا. لا يحذف المتدربين أو الأسئلة أو النماذج، لكن أي تقارير أو صلاحيات تعتمد على أسماء الهيكل قد لا تعود مرتبطة بمستويات محذوفة.")
                clear_hierarchy_confirm = st.checkbox(
                    "أؤكد أنني أريد حذف الهيكل الإداري بالكامل، وأفهم أن العملية نهائية.",
                    key="confirm_clear_entire_hierarchy_v1",
                )
                clear_hierarchy_phrase = st.text_input(
                    "للتأكيد اكتب: تفريغ الهيكل الإداري",
                    key="clear_entire_hierarchy_phrase_v1",
                    placeholder="تفريغ الهيكل الإداري",
                )
                if st.button(
                    "🗑️ تفريغ الهيكل الإداري وإعادة بدء IDs من 1",
                    key="clear_entire_hierarchy_button_v1",
                    disabled=not (clear_hierarchy_confirm and clear_hierarchy_phrase.strip() == "تفريغ الهيكل الإداري"),
                    use_container_width=True,
                ):
                    with db() as c:
                        c.execute("PRAGMA foreign_keys=ON")
                        # Clear relationship tables first, then each normalized level.
                        for _table in ("facility_administration_sections", "department_directorate_sections", "administration_section_departments"):
                            try:
                                c.execute(f"DELETE FROM {_table}")
                            except sqlite3.OperationalError:
                                pass
                        for _table in ("facilities", "administration_sections", "departments", "directorate_sections", "directorates", "hierarchical_facilities"):
                            c.execute(f"DELETE FROM {_table}")
                        for _table in ("facilities", "administration_sections", "departments", "directorate_sections", "directorates", "hierarchical_facilities"):
                            try:
                                c.execute("DELETE FROM sqlite_sequence WHERE name=?", (_table,))
                            except sqlite3.OperationalError:
                                pass

                    for state_key in list(st.session_state.keys()):
                        if state_key.startswith(("hier_", "manual_exam_hierarchy", "real_assessment_hierarchy", "training_minutes_scope", "trainee_schedule_scope")):
                            st.session_state.pop(state_key, None)
                    st.success("تم تفريغ الهيكل الإداري بالكامل. سيبدأ ID الداخلي من 1 عند إضافة السجل التالي، وستبدأ أكواد العرض من 1 لكل مستوى.")
                    st.rerun()
                st.markdown("---")
                if not hier_rows_all:
                    st.info("لا توجد بيانات مسجلة.")
                else:
                    st.markdown("##### استعراض الهيكل: المديرية ← قسم المديرية ← الإدارة ← قسم الإدارة ← المنشأة")
                    manage_auth_codes, manage_directorate_section_codes, manage_admin_codes, manage_administration_section_codes, manage_facility_codes = hierarchy_level_codes(hier_rows_all)
                    manage_auths = hierarchy_ordered_unique(r.get("authority") for r in hier_rows_all)
                    sel_manage_auth = st.selectbox("المديرية / الجهة:", manage_auths, format_func=lambda value: value, key="hier_manage_authority", on_change=_reset_hier_admin_and_facility)
                    manage_auth_rows = [r for r in hier_rows_all if str(r.get("authority") or "").strip() == sel_manage_auth]
                    manage_admins = hierarchy_ordered_unique(r.get("administration") for r in manage_auth_rows)
                    sel_manage_admin = st.selectbox("الإدارة:", ["-- اختر الإدارة --"] + manage_admins, format_func=lambda value: value, key="hier_manage_administration", on_change=_reset_hier_facility)
                    manage_admin_rows = [r for r in manage_auth_rows if sel_manage_admin != "-- اختر الإدارة --" and str(r.get("administration") or "").strip() == sel_manage_admin]


                    st.markdown("##### 🗑️ حذف أي مستوى من الهيكل الإداري وإعادة ترقيم الـ ID")
                    delete_kind = st.selectbox(
                        "حدد نوع الجزء المراد حذفه:",
                        ["مديرية / جهة كاملة", "قسم مديرية", "إدارة بكل منشآتها", "قسم إدارة", "منشأة محددة فقط"],
                        key="hier_delete_any_kind_v3",
                    )
                    delete_target = ""
                    delete_count = 0
                    delete_fac_options = {}
                    if delete_kind == "مديرية / جهة كاملة":
                        delete_target = sel_manage_auth
                        delete_count = sum(1 for r in hier_rows_all if str(r.get("authority") or "").strip() == delete_target)
                    elif delete_kind == "قسم مديرية":
                        _dsec_options = hierarchy_ordered_unique(r.get("directorate_section") for r in manage_auth_rows if str(r.get("directorate_section") or "").strip())
                        if _dsec_options:
                            delete_target = st.selectbox("قسم المديرية المراد حذفه:", _dsec_options, key="hier_delete_any_directorate_section_v3")
                            delete_count = sum(1 for r in manage_auth_rows if str(r.get("directorate_section") or "").strip() == delete_target)
                        else:
                            st.info("لا توجد أقسام مديرية تحت الجهة المختارة.")
                    elif delete_kind == "إدارة بكل منشآتها":
                        if manage_admins:
                            delete_target = st.selectbox("الإدارة المراد حذفها:", manage_admins, key="hier_delete_any_admin_v3")
                            delete_count = sum(1 for r in hier_rows_all if str(r.get("authority") or "").strip() == sel_manage_auth and str(r.get("administration") or "").strip() == delete_target)
                        else:
                            st.info("لا توجد إدارات مسجلة تحت المديرية / الجهة المختارة.")
                    elif delete_kind == "قسم إدارة":
                        if sel_manage_admin != "-- اختر الإدارة --":
                            _asec_options = hierarchy_ordered_unique(r.get("administration_section") for r in manage_admin_rows if str(r.get("administration_section") or "").strip())
                            if _asec_options:
                                delete_target = st.selectbox("قسم الإدارة المراد حذفه:", _asec_options, key="hier_delete_any_administration_section_v3")
                                delete_count = sum(1 for r in manage_admin_rows if str(r.get("administration_section") or "").strip() == delete_target)
                            else:
                                st.info("لا توجد أقسام داخل الإدارة المختارة.")
                        else:
                            st.info("اختر الإدارة أولًا من قائمة استعراض الهيكل.")
                    else:
                        delete_fac_rows = [r for r in manage_admin_rows if str(r.get("facility_name") or "").strip()]
                        delete_fac_options = {int(r["id"]): str(r.get("facility_name") or "") for r in delete_fac_rows}
                        if delete_fac_options:
                            delete_fac_id = st.selectbox("المنشأة المراد حذفها:", list(delete_fac_options), format_func=lambda value: delete_fac_options[value], key="hier_delete_any_facility_v3")
                            delete_target = delete_fac_id
                            delete_count = 1
                        else:
                            st.info("لا توجد منشآت مسجلة تحت الإدارة المختارة.")
                    if delete_target and delete_count:
                        confirm_any_delete = st.checkbox(
                            f"أؤكد الحذف النهائي لـ «{delete_target if delete_kind != 'منشأة محددة فقط' else delete_fac_options[delete_target]}» وحذف {delete_count} سجل/سجلات تابعة له.",
                            key="hier_delete_any_confirm_v2",
                        )
                        if st.button("🗑️ حذف المستوى المحدد وإعادة ترقيم IDs من 1", key="hier_delete_any_button_v2", disabled=not confirm_any_delete, use_container_width=True):
                            with db() as c:
                                if delete_kind == "مديرية / جهة كاملة":
                                    c.execute("DELETE FROM hierarchical_facilities WHERE authority=?", (delete_target,))
                                    c.execute("DELETE FROM directorates WHERE name=?", (delete_target,))
                                elif delete_kind == "قسم مديرية":
                                    c.execute("UPDATE hierarchical_facilities SET directorate_section='' WHERE authority=? AND directorate_section=?", (sel_manage_auth, delete_target))
                                    c.execute("DELETE FROM directorate_sections WHERE name=? AND directorate_id=(SELECT id FROM directorates WHERE name=?)", (delete_target, sel_manage_auth))
                                elif delete_kind == "إدارة بكل منشآتها":
                                    c.execute("DELETE FROM hierarchical_facilities WHERE authority=? AND administration=?", (sel_manage_auth, delete_target))
                                    c.execute("DELETE FROM departments WHERE name=? AND directorate_id=(SELECT id FROM directorates WHERE name=?)", (delete_target, sel_manage_auth))
                                elif delete_kind == "قسم إدارة":
                                    c.execute("UPDATE hierarchical_facilities SET administration_section='' WHERE authority=? AND administration=? AND administration_section=?", (sel_manage_auth, sel_manage_admin, delete_target))
                                    c.execute("DELETE FROM administration_sections WHERE name=? AND department_id=(SELECT d.id FROM departments d JOIN directorates a ON a.id=d.directorate_id WHERE a.name=? AND d.name=?)", (delete_target, sel_manage_auth, sel_manage_admin))
                                else:
                                    c.execute("DELETE FROM hierarchical_facilities WHERE id=?", (delete_target,))
                            reindex_hierarchical_facilities()
                            sync_normalized_hierarchy()
                            st.success("تم حذف الجزء المحدد. أُعيد احتساب أكواد العرض المستقلة لكل مستوى؛ ومعرّفات قاعدة البيانات تُستخدم داخليًا لربط السجلات.")
                            st.rerun()



                    st.markdown("##### ✏️ تعديل أسماء الأقسام")
                    st.caption("يمكنك تغيير اسم قسم المديرية أو قسم الإدارة، وسيُحدَّث الاسم في كل المسارات التابعة له داخل الهيكل.")
                    section_edit_level = st.selectbox(
                        "نوع القسم المراد تعديل اسمه:",
                        ["قسم المديرية", "قسم الإدارة"],
                        key="hier_section_edit_level_v1",
                    )
                    section_candidates = []
                    if section_edit_level == "قسم المديرية":
                        section_candidates = hierarchy_ordered_unique(
                            r.get("directorate_section") for r in manage_auth_rows
                            if str(r.get("directorate_section") or "").strip()
                        )
                    elif sel_manage_admin != "-- اختر الإدارة --":
                        section_candidates = hierarchy_ordered_unique(
                            r.get("administration_section") for r in manage_admin_rows
                            if str(r.get("administration_section") or "").strip()
                        )
                    if section_candidates:
                        section_old_name = st.selectbox(
                            "القسم الحالي:", section_candidates,
                            key="hier_section_edit_old_name_v1",
                        )
                        section_new_name = st.text_input(
                            "الاسم الجديد للقسم:", value=section_old_name,
                            key="hier_section_edit_new_name_v1",
                        )
                        if st.button("💾 حفظ اسم القسم", key="hier_section_edit_save_v1", use_container_width=True):
                            section_new_name = section_new_name.strip()
                            if not section_new_name:
                                st.error("اكتب اسم القسم الجديد.")
                            elif section_new_name == section_old_name:
                                st.info("الاسم لم يتغير.")
                            else:
                                with db() as c:
                                    if section_edit_level == "قسم المديرية":
                                        duplicate = c.execute(
                                            "SELECT 1 FROM directorate_sections WHERE directorate_id=(SELECT id FROM directorates WHERE name=?) AND name=? LIMIT 1",
                                            (sel_manage_auth, section_new_name),
                                        ).fetchone()
                                        if duplicate:
                                            st.error("يوجد قسم بهذا الاسم بالفعل داخل المديرية المختارة.")
                                        else:
                                            c.execute(
                                                "UPDATE hierarchical_facilities SET directorate_section=? WHERE authority=? AND directorate_section=?",
                                                (section_new_name, sel_manage_auth, section_old_name),
                                            )
                                            st.success("تم تعديل اسم قسم المديرية في جميع المسارات التابعة له.")
                                    else:
                                        duplicate = c.execute(
                                            "SELECT 1 FROM administration_sections WHERE department_id=(SELECT d.id FROM departments d JOIN directorates a ON a.id=d.directorate_id WHERE a.name=? AND d.name=?) AND name=? LIMIT 1",
                                            (sel_manage_auth, sel_manage_admin, section_new_name),
                                        ).fetchone()
                                        if duplicate:
                                            st.error("يوجد قسم بهذا الاسم بالفعل داخل الإدارة المختارة.")
                                        else:
                                            c.execute(
                                                "UPDATE hierarchical_facilities SET administration_section=? WHERE authority=? AND administration=? AND administration_section=?",
                                                (section_new_name, sel_manage_auth, sel_manage_admin, section_old_name),
                                            )
                                            st.success("تم تعديل اسم قسم الإدارة في جميع المسارات التابعة له.")
                                sync_normalized_hierarchy()
                                st.rerun()
                    else:
                        st.info("لا توجد أقسام مسجلة لهذا المستوى ضمن الاختيار الحالي.")

                    manage_facilities = [r for r in manage_admin_rows if str(r.get("facility_name") or "").strip()]
                    manage_facility_labels = {
                        int(r["id"]): (
                            f"{str(r.get('facility_name') or '').strip()} "
                            f"— {'مخفي' if int(r.get('hidden') or 0) else 'ظاهر'}"
                        )
                        for r in manage_facilities
                    }



                    if not manage_facility_labels:
                        st.info("لا توجد منشآت مسجلة تحت الإدارة المختارة. يمكنك إضافتها من تبويب (إضافة يدوية).")
                        facility_options = [None]
                    else:
                        facility_options = [None] + list(manage_facility_labels.keys())
                    selected_manage_facility_id = st.selectbox(
                        "استعراض المنشآت التابعة للإدارة المختارة:", facility_options,
                        format_func=lambda value: "-- اختر منشأة للاستعراض والتعديل --" if value is None else manage_facility_labels.get(int(value), "-- اختر منشأة للاستعراض والتعديل --"),
                        key="hier_manage_facility_id"
                    )
                    if manage_facility_labels:
                        st.markdown("##### 📋 قائمة المنشآت التابعة للإدارة المختارة")
                        st.dataframe(
                            [{"اسم المنشأة": str(r.get("facility_name") or "").strip(),
                              "الحالة": "مخفي" if int(r.get("hidden") or 0) else "ظاهر"}
                             for r in manage_facilities],
                            use_container_width=True, hide_index=True
                        )
                    if selected_manage_facility_id is not None:
                            target_id = int(selected_manage_facility_id)
                            target_row = next((r for r in manage_facilities if int(r["id"]) == target_id), None)
                            if target_row:
                                st.markdown("##### ✏️ تعديل بيانات الهيكل الإداري")
                                st.caption("تعديل المديرية يطبق على كل الإدارات والمنشآت التابعة لها، وتعديل الإدارة يطبق على كل منشآتها، وتعديل اسم المنشأة يخص المنشأة المحددة فقط.")
                                with st.form(f"edit_hierarchy_node_{target_id}"):
                                    edit_auth = st.text_input("المديرية / الجهة:", value=str(target_row.get("authority") or ""))
                                    edit_admin = st.text_input("الإدارة:", value=str(target_row.get("administration") or ""))
                                    edit_fac = st.text_input("المنشأة / وحدة الأمراض المتوطنة:", value=str(target_row.get("facility_name") or ""))
                                    edit_hierarchy_submit = st.form_submit_button("💾 حفظ تعديلات الهيكل الإداري", use_container_width=True)
                                if edit_hierarchy_submit:
                                    edit_auth, edit_admin, edit_fac = edit_auth.strip(), edit_admin.strip(), edit_fac.strip()
                                    if not (edit_auth and edit_admin and edit_fac):
                                        st.warning("يجب إدخال المديرية والإدارة واسم المنشأة.")
                                    else:
                                        with db() as c:
                                            old = c.execute("SELECT * FROM hierarchical_facilities WHERE id=?", (target_id,)).fetchone()
                                            if not old:
                                                st.error("تعذر العثور على السجل المطلوب.")
                                            else:
                                                duplicate = c.execute("SELECT 1 FROM hierarchical_facilities WHERE authority=? AND administration=? AND facility_name=? AND id<>? LIMIT 1", (edit_auth, edit_admin, edit_fac, target_id)).fetchone()
                                                if duplicate:
                                                    st.warning("يوجد سجل بنفس المديرية والإدارة واسم المنشأة بالفعل.")
                                                else:
                                                    old_auth, old_admin = str(old["authority"] or ""), str(old["administration"] or "")
                                                    if edit_auth != old_auth:
                                                        c.execute("UPDATE hierarchical_facilities SET authority=? WHERE authority=?", (edit_auth, old_auth))
                                                    if edit_admin != old_admin:
                                                        c.execute("UPDATE hierarchical_facilities SET administration=? WHERE authority=? AND administration=?", (edit_admin, edit_auth, old_admin))
                                                    c.execute("UPDATE hierarchical_facilities SET facility_name=? WHERE id=?", (edit_fac, target_id))
                                                    reindex_hierarchical_facilities()
                                                    sync_normalized_hierarchy()
                                                    st.success("تم تعديل بيانات الهيكل الإداري بنجاح.")
                                                    st.rerun()
                                st.markdown("##### 🗑️ حذف جزء من الهيكل الإداري")
                                delete_level = st.selectbox("مستوى الحذف:", ["المنشأة المحددة فقط", "الإدارة بكل منشآتها", "المديرية بكل إداراتها ومنشآتها"], key=f"hier_delete_level_{target_id}")
                                delete_phrase = {"المنشأة المحددة فقط": str(target_row.get("facility_name") or ""), "الإدارة بكل منشآتها": str(target_row.get("administration") or ""), "المديرية بكل إداراتها ومنشآتها": str(target_row.get("authority") or "")}[delete_level]
                                confirm_delete = st.checkbox(f"أؤكد حذف «{delete_phrase}» وكل السجلات التابعة للمستوى المحدد", key=f"confirm_hier_delete_{target_id}")
                                if st.button("🗑️ تأكيد حذف المستوى المحدد", key=f"delete_hier_level_{target_id}", disabled=not confirm_delete, use_container_width=True):
                                    with db() as c:
                                        if delete_level == "المنشأة المحددة فقط":
                                            c.execute("DELETE FROM hierarchical_facilities WHERE id=?", (target_id,))
                                        elif delete_level == "الإدارة بكل منشآتها":
                                            c.execute("DELETE FROM hierarchical_facilities WHERE authority=? AND administration=?", (target_row.get("authority"), target_row.get("administration")))
                                        else:
                                            c.execute("DELETE FROM hierarchical_facilities WHERE authority=?", (target_row.get("authority"),))
                                    reindex_hierarchical_facilities()
                                    sync_normalized_hierarchy()
                                    st.success("تم حذف المستوى الإداري المحدد والسجلات التابعة له.")
                                    st.rerun()
                            with st.form("manage_single_hier_form", clear_on_submit=True):
                                c_hide_btn, c_show_btn, c_del_btn = st.columns(3)
                                with c_hide_btn:
                                    hide_fac_submit = st.form_submit_button("👁🗨️ إخفاء المنشأة", use_container_width=True)
                                with c_show_btn:
                                    show_fac_submit = st.form_submit_button("✅ إظهار المنشأة", use_container_width=True)
                                with c_del_btn:
                                    single_del = st.form_submit_button("🗑 حذف نهائي", use_container_width=True)
                            if hide_fac_submit:
                                with db() as c:
                                    c.execute("UPDATE hierarchical_facilities SET hidden=1 WHERE id=?", (target_id,))
                                sync_normalized_hierarchy()
                                st.success("✅ تم إخفاء المنشأة من التقارير بنجاح!")
                                st.rerun()
                            if show_fac_submit:
                                with db() as c:
                                    c.execute("UPDATE hierarchical_facilities SET hidden=0 WHERE id=?", (target_id,))
                                sync_normalized_hierarchy()
                                st.success("✅ تم إظهار المنشأة في التقارير بنجاح!")
                                st.rerun()
                            if single_del:
                                with db() as c:
                                    c.execute("DELETE FROM hierarchical_facilities WHERE id=?", (target_id,))
                                reindex_hierarchical_facilities()
                                sync_normalized_hierarchy()
                                st.success("✅ تم حذف المنشأة وإعادة الترتيب التسلسلي للـ ID بنجاح!")
                                st.rerun()
                    df_hier = pd.DataFrame(hier_rows_all)
                    df_hier["hidden"] = df_hier["hidden"].apply(lambda x: "مخفي 👁‍🗨" if x==1 else "ظاهر ✅")
                    for col in ("directorate_section", "administration_section"):
                        if col not in df_hier.columns: df_hier[col] = ""
                    df_hier = df_hier[["id", "authority", "directorate_section", "administration", "administration_section", "facility_name", "created_at", "hidden"]]
                    df_hier.columns = ["ID السجل", "المديرية / الجهة", "قسم المديرية", "الإدارة", "قسم الإدارة", "المنشأة / وحدة الأمراض المتوطنة", "تاريخ الإنشاء", "حالة الإخفاء"]
                    st.dataframe(df_hier, use_container_width=True, hide_index=True)
                    st.markdown("##### 🌳 عرض مسارات الربط الفعلية للأقسام المشتركة")
                    linked_preview = get_hierarchy_linked_projection_rows(include_hidden=True)
                    preview_rows = []
                    for rr in linked_preview:
                        if str(rr.get("directorate_section") or "").strip() or str(rr.get("administration_section") or "").strip():
                            preview_rows.append({"المديرية":rr.get("authority",""),"قسم المديرية":rr.get("directorate_section",""),"الإدارة المشتركة":rr.get("administration",""),"قسم الإدارة":rr.get("administration_section",""),"المنشأة المشتركة":rr.get("facility_name","")})
                    if preview_rows:
                        st.dataframe(pd.DataFrame(preview_rows).drop_duplicates(), use_container_width=True, hide_index=True)
                    else:
                        st.info("أضف أقسام المديرية وأقسام الإدارة لتظهر مسارات الربط هنا.")

    elif selected_menu == "⚙ إدارة الأسئلة":
        st.subheader("⚙ إدارة بنك الأسئلة العام")
        st.caption("يوجد بنك أسئلة عام مشترك. نطاق استخدام نموذج الامتحان يُحدد من إعدادات النموذج، لذلك لا حاجة لاختيار الهيكل الإداري داخل شاشة إدارة البنك.")
        with db() as c:
            global_bank = [dict(r) for r in c.execute("SELECT id,difficulty,category,question,options_json,answer,active FROM questions WHERE scope_type IS NULL OR scope_type='' OR scope_type='global' ORDER BY category COLLATE NOCASE, id").fetchall()]
        categories_list_opts = sorted({str(r.get("category") or "").strip() for r in global_bank if str(r.get("category") or "").strip()}, key=str.casefold)
        image_category_virtual = "أسئلة الصور والأشكال المجهرية"
        if image_category_virtual not in categories_list_opts:
            categories_list_opts.append(image_category_virtual)
        st.metric("إجمالي أسئلة البنك العام", len(global_bank))

        if global_bank:
            global_display_rows = []
            for r in global_bank:
                try:
                    _opts = json.loads(r.get("options_json") or "[]")
                except Exception:
                    _opts = []
                _ans = r.get("answer")
                _correct = str(_opts[_ans]) if isinstance(_ans, int) and 0 <= _ans < len(_opts) else ""
                _q = str(r.get("question") or "")
                if _q.startswith("IMAGE:"):
                    _q = "🖼️ سؤال مصحوب بصورة — " + clean_question_text(split_image_question(_q)[1])
                else:
                    _q = clean_question_text(_q)
                global_display_rows.append({"ID": r["id"], "التصنيف": r.get("category", ""), "المستوى": r.get("difficulty", ""), "السؤال": _q, "الاختيارات": "\n".join(f"{chr(65+i)}. {v}" for i,v in enumerate(_opts)), "الإجابة الصحيحة": _correct})
            st.dataframe(pd.DataFrame(global_display_rows), use_container_width=True, hide_index=True)
        else:
            st.info("البنك العام لا يحتوي على أسئلة حاليًا. يمكنك رفع ملف بنك الأسئلة أو إضافة الأسئلة يدويًا.")

        if has_subtab_permission("⚙ إدارة الأسئلة", "📥 استيراد ودمج أسئلة البنك"):
            st.markdown("#### 📥 استيراد بنك الأسئلة العام")
            global_excel = st.file_uploader("اختر ملف بنك الأسئلة Excel أو CSV:", type=["xlsx", "xls", "csv"], key="global_question_bank_upload")
            if global_excel is not None:
                try:
                    global_import_df = pd.read_csv(global_excel) if global_excel.name.lower().endswith(".csv") else pd.read_excel(global_excel)
                    st.caption(f"الملف يحتوي على {len(global_import_df)} صفًا. يجب أن يحتوي على السؤال والتصنيف والاختيارات ورقم الإجابة الصحيحة.")
                    global_import_mode = st.radio("طريقة الرفع:", ["استبدال البنك العام الحالي", "دمج الأسئلة مع البنك الحالي"], horizontal=True, key="global_question_bank_mode")
                    st.dataframe(global_import_df.head(5), use_container_width=True, hide_index=True)
                    if st.button("🚀 استيراد البنك العام", key="global_question_bank_import_btn", use_container_width=True):
                        parsed_questions, invalid_rows = [], 0
                        for _, row in global_import_df.iterrows():
                            def _global_val(*names, default=""):
                                for name in names:
                                    value = row.get(name, None)
                                    if value is not None and not pd.isna(value) and str(value).strip() not in ("", "nan", "None"):
                                        return value
                                return default
                            diff = str(_global_val("difficulty", "الصعوبة", "المستوى", default="متوسط")).strip()
                            cat = str(_global_val("category", "التصنيف", "المجال", default="غير مصنف")).strip()
                            qt = str(_global_val("question", "السؤال", default="")).strip()
                            raw_opts = _global_val("options_json", "الاختيارات", "الخيارات", default="[]")
                            try:
                                opts = json.loads(raw_opts) if isinstance(raw_opts, str) and raw_opts.strip().startswith("[") else [x.strip() for x in str(raw_opts).split(",") if x.strip()]
                                if not isinstance(opts, list): opts = []
                            except Exception:
                                opts = []
                            opts = [str(x).strip() for x in opts if str(x).strip()]
                            raw_ans = _global_val("answer", "رقم الإجابة الصحيحة", "الإجابة الصحيحة", default=0)
                            try:
                                ans = opts.index(raw_ans.strip()) if isinstance(raw_ans, str) and not raw_ans.strip().lstrip("-+").isdigit() and raw_ans.strip() in opts else int(float(raw_ans))
                            except Exception:
                                ans = 0
                            if not qt or not opts:
                                invalid_rows += 1
                                continue
                            ans = max(0, min(ans, len(opts)-1))
                            parsed_questions.append((diff, cat, qt, json.dumps(opts, ensure_ascii=False), ans))
                        if not parsed_questions:
                            st.error("لم يتم استيراد أي سؤال. راجع الملف؛ لم يتم مسح البنك الحالي.")
                        else:
                            added = skipped = 0
                            with db() as c:
                                if global_import_mode == "استبدال البنك العام الحالي":
                                    c.execute("DELETE FROM questions WHERE scope_type IS NULL OR scope_type='' OR scope_type='global'")
                                for diff, cat, qt, opts_json, ans in parsed_questions:
                                    opts = json.loads(opts_json)
                                    fp = hashlib.sha256((qt+"|"+"|".join(opts)+"|global").encode("utf-8")).hexdigest()
                                    try:
                                        c.execute("INSERT INTO questions(difficulty,category,question,options_json,answer,active,fingerprint,created_at,scope_type,scope_id) VALUES(?,?,?,?,?,?,?,?,?,NULL)", (diff,cat,qt,opts_json,ans,1,fp,now(),"global"))
                                        added += 1
                                    except sqlite3.IntegrityError:
                                        skipped += 1
                            st.success(f"تم استيراد {added} سؤالًا. المكرر المتجاهل: {skipped}. الصفوف غير الصالحة: {invalid_rows}.")
                            st.rerun()
                except Exception as e:
                    st.error(f"تعذر قراءة ملف البنك: {e}. لم يتم مسح البنك الحالي.")

        st.markdown("#### ➕ إضافة سؤال إلى البنك العام")
        with st.form("global_question_add_form", clear_on_submit=True):
            add_cat_options = categories_list_opts or [image_category_virtual]
            _new_category_choice = "➕ إضافة تصنيف جديد"
            _category_choices = add_cat_options + ([_new_category_choice] if _new_category_choice not in add_cat_options else [])
            new_cat = st.selectbox("التصنيف:", _category_choices, key="global_add_category")
            new_cat_custom = ""
            if new_cat == _new_category_choice:
                new_cat_custom = st.text_input("اسم التصنيف الجديد:", key="global_add_category_custom")
            new_diff = st.selectbox("مستوى الصعوبة:", ["سهل", "متوسط", "صعب"], index=1, key="global_add_difficulty")
            uploaded_question_image = st.file_uploader(
                "🖼️ رفع صورة السؤال (اختياري):",
                type=["png", "jpg", "jpeg", "webp"],
                key="global_add_question_image",
                help="ارفع صورة ميكروسكوبية أو شكلًا توضيحيًا لإرفاقها بالسؤال."
            )
            if uploaded_question_image is not None:
                st.image(uploaded_question_image, caption="معاينة صورة السؤال", width=220)
            new_q = st.text_area("نص السؤال:", key="global_add_question")
            new_opts = [st.text_input(f"الاختيار {i+1}:", key=f"global_add_option_{i}") for i in range(4)]
            new_ans = st.text_input("الإجابة الصحيحة (اكتبها كما في أحد الاختيارات):", key="global_add_answer")
            if st.form_submit_button("💾 إضافة السؤال"):
                opts = [x.strip() for x in new_opts if x.strip()]
                cat = new_cat_custom.strip() if new_cat == _new_category_choice else new_cat
                question_text_to_save = new_q.strip()
                if uploaded_question_image is not None:
                    image_mime = uploaded_question_image.type or "image/png"
                    image_base64 = base64.b64encode(uploaded_question_image.getvalue()).decode("ascii")
                    image_data_uri = f"data:{image_mime};base64,{image_base64}"
                    question_text_to_save = f"IMAGE:{image_data_uri}\n\n{question_text_to_save}"
                if new_q.strip() and len(opts) >= 2 and new_ans.strip() and cat:
                    if new_ans.strip() not in opts:
                        st.error("الإجابة الصحيحة يجب أن تطابق أحد الاختيارات.")
                    else:
                        fp = hashlib.sha256((question_text_to_save+"|"+"|".join(opts)+"|global").encode("utf-8")).hexdigest()
                        try:
                            with db() as c:
                                c.execute("INSERT INTO questions(difficulty,category,question,options_json,answer,active,fingerprint,created_at,scope_type,scope_id) VALUES(?,?,?,?,?,?,?,?,?,NULL)", (new_diff,cat,question_text_to_save,json.dumps(opts,ensure_ascii=False),opts.index(new_ans.strip()),1,fp,now(),"global"))
                            st.success("تمت إضافة السؤال إلى البنك العام.")
                            st.rerun()
                        except sqlite3.IntegrityError:
                            st.error("هذا السؤال مسجل بالفعل في البنك العام.")
                else:
                    st.error("أدخل نص السؤال واختيارين على الأقل والإجابة الصحيحة.")

        st.markdown("#### ✏️ تعديل أو 🗑️ حذف سؤال من البنك العام")
        if global_bank:
            edit_map = {f"سؤال {r['id']} — {clean_question_text(str(r.get('question') or '').split(chr(10)+chr(10), 1)[-1])[:80]}": int(r["id"]) for r in global_bank}
            edit_label = st.selectbox("اختر السؤال:", list(edit_map), key="global_question_edit_pick")
            edit_id = edit_map[edit_label]
            edit_row = next(r for r in global_bank if int(r["id"]) == edit_id)
            try:
                edit_opts = json.loads(edit_row.get("options_json") or "[]")
            except Exception:
                edit_opts = []
            while len(edit_opts) < 4:
                edit_opts.append("")
            raw_q = str(edit_row.get("question") or "")
            edit_q_text = split_image_question(raw_q)[1] if raw_q.startswith("IMAGE:") else raw_q
            edit_cat_opts = list(dict.fromkeys(categories_list_opts + [str(edit_row.get("category") or "")]))
            with st.form(f"global_question_edit_form_{edit_id}"):
                edit_cat = st.selectbox("التصنيف:", edit_cat_opts, index=edit_cat_opts.index(str(edit_row.get("category") or "")) if str(edit_row.get("category") or "") in edit_cat_opts else 0, key=f"global_edit_category_{edit_id}")
                edit_diff = st.selectbox("مستوى الصعوبة:", ["سهل", "متوسط", "صعب"], index=["سهل", "متوسط", "صعب"].index(edit_row.get("difficulty")) if edit_row.get("difficulty") in ["سهل", "متوسط", "صعب"] else 1, key=f"global_edit_difficulty_{edit_id}")
                edit_q = st.text_area("نص السؤال:", value=edit_q_text, key=f"global_edit_question_{edit_id}")
                edit_new_opts = [st.text_input(f"الاختيار {i+1}:", value=str(edit_opts[i]), key=f"global_edit_option_{i}_{edit_id}") for i in range(4)]
                old_ans = str(edit_opts[edit_row["answer"]]) if isinstance(edit_row.get("answer"), int) and 0 <= edit_row["answer"] < len(edit_opts) else ""
                edit_ans = st.text_input("الإجابة الصحيحة:", value=old_ans, key=f"global_edit_answer_{edit_id}")
                if st.form_submit_button("💾 حفظ التعديلات"):
                    opts = [x.strip() for x in edit_new_opts if x.strip()]
                    if edit_q.strip() and len(opts) >= 2 and edit_ans.strip():
                        if edit_ans.strip() not in opts:
                            st.error("الإجابة الصحيحة يجب أن تطابق أحد الاختيارات.")
                        else:
                            prefix = "IMAGE:" + split_image_question(raw_q)[0] + "\n\n" if raw_q.startswith("IMAGE:") else ""
                            qtext = prefix + edit_q.strip()
                            fp = hashlib.sha256((qtext+"|"+"|".join(opts)+"|global").encode("utf-8")).hexdigest()
                            with db() as c:
                                c.execute("UPDATE questions SET category=?,difficulty=?,question=?,options_json=?,answer=?,fingerprint=? WHERE id=? AND (scope_type IS NULL OR scope_type='' OR scope_type='global')", (edit_cat,edit_diff,qtext,json.dumps(opts,ensure_ascii=False),opts.index(edit_ans.strip()),fp,edit_id))
                            st.success("تم تعديل السؤال في البنك العام.")
                            st.rerun()
                    else:
                        st.error("أدخل نص السؤال واختيارين على الأقل والإجابة الصحيحة.")
            if st.button("🗑️ حذف السؤال المحدد من البنك العام", key=f"global_question_delete_{edit_id}"):
                with db() as c:
                    c.execute("DELETE FROM questions WHERE id=? AND (scope_type IS NULL OR scope_type='' OR scope_type='global')", (edit_id,))
                st.success("تم حذف السؤال من البنك العام.")
                st.rerun()

        if global_bank:
            export_rows = []
            for r in global_bank:
                try: opts = json.loads(r.get("options_json") or "[]")
                except Exception: opts = []
                ans = r.get("answer")
                correct = str(opts[ans]) if isinstance(ans, int) and 0 <= ans < len(opts) else ""
                export_rows.append({"التصنيف":r.get("category", ""),"المستوى":r.get("difficulty", ""),"السؤال":clean_question_text(r.get("question", "")),"الاختيارات":json.dumps(opts,ensure_ascii=False),"الإجابة الصحيحة":correct,"answer":ans})
            out = io.BytesIO()
            with pd.ExcelWriter(out, engine="openpyxl") as writer:
                pd.DataFrame(export_rows).to_excel(writer, index=False, sheet_name="بنك الأسئلة العام")
            st.download_button("📤 تصدير البنك العام Excel", data=out.getvalue(), file_name="بنك_الأسئلة_العام.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="global_question_bank_export")

        if has_subtab_permission("⚙ إدارة الأسئلة", "🗑 تفريغ بنك القسم"):
            with st.form("global_question_bank_clear_form", clear_on_submit=True):
                clear_confirm = st.text_input("لتفريغ البنك العام فقط اكتب: تفريغ البنك العام", key="global_question_bank_clear_confirm")
                if st.form_submit_button("🗑 تفريغ البنك العام"):
                    if clear_confirm.strip() == "تفريغ البنك العام":
                        with db() as c:
                            c.execute("DELETE FROM questions WHERE scope_type IS NULL OR scope_type='' OR scope_type='global'")
                        st.success("تم تفريغ البنك العام فقط.")
                        st.rerun()
                    else:
                        st.warning("اكتب عبارة التأكيد كما هي لتفريغ البنك العام.")

    elif selected_menu == "🧑‍🔬 المتدربين والنماذج":
        st.subheader("🧑🔬 إدارة واعتماد المتدربين والنماذج المرتبطة بهم")
        with db() as c:
            all_tpls_records = c.execute("SELECT * FROM exam_templates WHERE active=1 ORDER BY name ASC").fetchall()
        if all_tpls_records:
            tpl_names_list = [f"{row['name']} ({row['exam_type'] or 'قبل التدريب'}) | المهنة: {professions_display(row['profession'])} | {template_scope_text(dict(row))}" for row in all_tpls_records]
            tpl_map_dict = {f"{row['name']} ({row['exam_type'] or 'قبل التدريب'}) | المهنة: {professions_display(row['profession'])} | {template_scope_text(dict(row))}": row["id"] for row in all_tpls_records}
        else:
            tpl_names_list = ["لا توجد نماذج اختبارات مسجلة"]
            tpl_map_dict = {}
        selected_trainees_subtab = st.selectbox(
            "اختر قسم المتدربين والنماذج:",
            [":material/calendar_month: مواعيد الامتحانات والهيكل الإداري", ":material/fiber_new: قبول المسجلين الجدد", "جميع المتدربين (إدارة وإخفاء/إظهار/حذف)", ":material/edit_document: طباعة نموذج امتحان الممتحن"],
            key="trainees_subtab_selector_v1",
        )
        if selected_trainees_subtab == ":material/calendar_month: مواعيد الامتحانات والهيكل الإداري":
            st.markdown("#### 📅 تحديد مواعيد الامتحانات وربطها بالهيكل الإداري")
            st.caption("يُحفظ الموعد لكل نموذج ولكل نطاق إداري بصورة مستقلة. واجهة الممتحن تعتمد هذه المواعيد تلقائياً؛ لن يظهر الاختبار قبل وقت البدء أو بعد وقت الانتهاء، ويُراعى الهيكل الإداري ومهنة المتدرب.")
            with db() as c:
                schedule_templates = [dict(r) for r in c.execute("SELECT * FROM exam_templates WHERE active=1 ORDER BY name ASC, id ASC").fetchall()]
            if not schedule_templates:
                st.info("أنشئ نموذج امتحان أولاً من تبويب «إنشاء و تعديل و حذف النماذج».")
            else:
                schedule_template_map = {f"{t['name']} [{t.get('exam_type') or 'قبل التدريب'}] — رقم {t['id']}": t for t in schedule_templates}
                schedule_template_label = st.selectbox("نموذج الامتحان:", list(schedule_template_map.keys()), key="trainee_schedule_template_v1")
                schedule_template = schedule_template_map[schedule_template_label]
                if str(schedule_template.get("exam_type") or "") == "قبل وبعد التدريب (نفس النموذج)":
                    schedule_stage = st.selectbox("مرحلة هذا الموعد:", ["قبل التدريب", "بعد التدريب"], key=f"trainee_sched_stage_{schedule_template['id']}")
                else:
                    schedule_stage = str(schedule_template.get("exam_type") or "قبل التدريب")
                    st.caption(f"مرحلة النموذج: {schedule_stage}")
                schedule_scope = hierarchy_scope_widget("الهيكل الإداري المستهدف للامتحان:", f"trainee_schedule_scope_{schedule_template['id']}")
                schedule_scope_keys = ("scope_governorate", "scope_authority", "scope_directorate_section", "scope_center", "scope_administration", "scope_administration_section", "scope_facility")
                schedule_scope_values = {k: str(schedule_scope.get(k) or "").strip() for k in schedule_scope_keys}
                with db() as c:
                    schedules_for_template = [dict(r) for r in c.execute("SELECT * FROM exam_schedules WHERE template_id=? AND active=1 ORDER BY id DESC", (schedule_template['id'],)).fetchall()]
                matched_schedule = next((r for r in schedules_for_template if str(r.get('stage') or '') == schedule_stage and all(str(r.get(k) or '').strip() == schedule_scope_values[k] for k in schedule_scope_keys)), None)
                def _trainee_schedule_dt(value, fallback):
                    try:
                        dt = datetime.fromisoformat(str(value))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=CAIRO_TZ)
                        return dt.astimezone(CAIRO_TZ)
                    except Exception:
                        return fallback
                schedule_now = now_cairo()
                start_default = _trainee_schedule_dt(matched_schedule.get('start_time') if matched_schedule else None, schedule_now + timedelta(days=1))
                end_default = _trainee_schedule_dt(matched_schedule.get('end_time') if matched_schedule else None, schedule_now + timedelta(days=1, hours=1))
                with st.form(f"trainee_schedule_form_{schedule_template['id']}", clear_on_submit=False):
                    st.markdown("##### بداية إتاحة الامتحان")
                    sc1, sc2 = st.columns(2)
                    def _time12_controls(label, dt_value, key_prefix):
                        st.markdown(f"**{label} (نظام 12 ساعة)**")
                        hour24 = dt_value.hour
                        hour12_default = hour24 % 12 or 12
                        ampm_default = "مساءً" if hour24 >= 12 else "صباحًا"
                        tc1, tc2, tc3 = st.columns([1, 1, 1])
                        with tc1:
                            h12 = st.selectbox("الساعة", list(range(1, 13)), index=hour12_default-1, key=f"{key_prefix}_h")
                        with tc2:
                            minute = st.selectbox("الدقيقة", list(range(0, 60)), index=dt_value.minute, format_func=lambda x: f"{x:02d}", key=f"{key_prefix}_m")
                        with tc3:
                            ampm = st.selectbox("الفترة", ["صباحًا", "مساءً"], index=["صباحًا", "مساءً"].index(ampm_default), key=f"{key_prefix}_ampm")
                        h24 = (h12 % 12) + (12 if ampm == "مساءً" else 0)
                        return datetime_time(hour=h24, minute=minute)
                    with sc1:
                        schedule_start_date = st.date_input("تاريخ البدء", value=start_default.date(), key=f"trainee_sched_sd_{schedule_template['id']}")
                        schedule_start_time = _time12_controls("وقت البدء", start_default, f"trainee_sched_st_{schedule_template['id']}")
                    with sc2:
                        schedule_end_date = st.date_input("تاريخ الانتهاء", value=end_default.date(), key=f"trainee_sched_ed_{schedule_template['id']}")
                        schedule_end_time = _time12_controls("وقت الانتهاء", end_default, f"trainee_sched_et_{schedule_template['id']}")
                    schedule_profession_options = list(get_print_settings().get("professions_list", ["أخصائي الأمراض المتوطنة", "طبيب بيطري", "أخصائي ميكروبيولوجي", "فني صحي متوطنة", "فني تمريض", "مسؤول وحدة متوطنة", "مراقب صحي", "أخصائي پاراتاسيتولوجي (طفيليات متوطنة)"]))
                    for _existing_prof in parse_professions(matched_schedule.get('profession') if matched_schedule else ""):
                        if _existing_prof not in schedule_profession_options:
                            schedule_profession_options.append(_existing_prof)
                    selected_schedule_professions = st.multiselect("المهن المسموح لها بأداء الامتحان (اتركها فارغة لكل المهن):", schedule_profession_options, default=parse_professions(matched_schedule.get('profession') if matched_schedule else ""), key=f"trainee_sched_prof_{schedule_template['id']}")
                    save_schedule = st.form_submit_button("💾 حفظ / تحديث موعد الامتحان", use_container_width=True)
                if save_schedule:
                    if not any(schedule_scope_values.values()):
                        st.error("اختر هيكلاً إدارياً محدداً قبل حفظ الموعد.")
                    else:
                        start_iso = datetime.combine(schedule_start_date, schedule_start_time, tzinfo=CAIRO_TZ).isoformat(timespec="seconds")
                        end_iso = datetime.combine(schedule_end_date, schedule_end_time, tzinfo=CAIRO_TZ).isoformat(timespec="seconds")
                        if datetime.fromisoformat(end_iso) <= datetime.fromisoformat(start_iso):
                            st.error("تاريخ ووقت الانتهاء يجب أن يكونا بعد تاريخ ووقت البدء.")
                        else:
                            profession_json = json.dumps(selected_schedule_professions, ensure_ascii=False) if selected_schedule_professions else ""
                            with db() as c:
                                current_match = c.execute("SELECT id FROM exam_schedules WHERE template_id=? AND active=1 AND stage=? AND scope_governorate=? AND scope_authority=? AND scope_center=? AND scope_administration=? AND scope_facility=? AND scope_directorate_section=? AND scope_administration_section=? ORDER BY id DESC LIMIT 1", (schedule_template['id'], schedule_stage, schedule_scope_values.get("scope_governorate", ""), schedule_scope_values.get("scope_authority", ""), schedule_scope_values.get("scope_center", ""), schedule_scope_values.get("scope_administration", ""), schedule_scope_values.get("scope_facility", ""), schedule_scope_values.get("scope_directorate_section", ""), schedule_scope_values.get("scope_administration_section", ""))).fetchone()
                                if current_match:
                                    c.execute("UPDATE exam_schedules SET start_time=?, end_time=?, profession=?, stage=?, scope_directorate_section=?, scope_administration_section=?, updated_at=? WHERE id=?", (start_iso, end_iso, profession_json, schedule_stage, schedule_scope_values.get("scope_directorate_section", ""), schedule_scope_values.get("scope_administration_section", ""), now(), current_match['id']))
                                else:
                                    c.execute("INSERT INTO exam_schedules(template_id,scope_governorate,scope_authority,scope_center,scope_administration,scope_facility,scope_directorate_section,scope_administration_section,start_time,end_time,profession,stage,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)", (schedule_template['id'], schedule_scope_values.get("scope_governorate", ""), schedule_scope_values.get("scope_authority", ""), schedule_scope_values.get("scope_center", ""), schedule_scope_values.get("scope_administration", ""), schedule_scope_values.get("scope_facility", ""), schedule_scope_values.get("scope_directorate_section", ""), schedule_scope_values.get("scope_administration_section", ""), start_iso, end_iso, profession_json, schedule_stage, now(), now()))
                            st.success("تم حفظ موعد الامتحان وربطه بالنموذج والهيكل الإداري المحددين.")
                            st.rerun()
                if schedules_for_template:
                    st.markdown("##### المواعيد المسجلة لهذا النموذج")
                    for sched in schedules_for_template:
                        scope_desc = " / ".join(str(sched.get(k) or "").strip() for k in schedule_scope_keys if str(sched.get(k) or "").strip()) or "غير محدد"
                        def _schedule_display_dt(value):
                            try:
                                parsed = datetime.fromisoformat(str(value))
                                if parsed.tzinfo is None:
                                    parsed = parsed.replace(tzinfo=CAIRO_TZ)
                                return parsed.astimezone(CAIRO_TZ).strftime("%Y-%m-%d %I:%M %p").replace("AM", "صباحاً").replace("PM", "مساءً")
                            except Exception:
                                return str(value or "غير محدد")
                        start_display = _schedule_display_dt(sched.get('start_time'))
                        end_display = _schedule_display_dt(sched.get('end_time'))
                        st.markdown(f"**{scope_desc}** — من <span dir='ltr'>{esc(start_display)}</span> إلى <span dir='ltr'>{esc(end_display)}</span> — المرحلة: {esc(sched.get('stage') or 'غير محددة')} — المهن: {esc(professions_display(sched.get('profession')) if sched.get('profession') else 'كل المهن')}", unsafe_allow_html=True)
                        if st.button("🗑 حذف هذا الموعد", key=f"delete_trainee_schedule_{sched['id']}"):
                            with db() as c:
                                c.execute("DELETE FROM exam_schedules WHERE id=?", (sched['id'],))
                            st.success("تم حذف الموعد المحدد.")
                            st.rerun()

        if selected_trainees_subtab == ":material/fiber_new: قبول المسجلين الجدد":
            if has_subtab_permission('🧑\u200d🔬 المتدربين والنماذج', '🆕 قبول المسجلين الجدد'):
                st.markdown("#### 🆕 قبول المسجلين الجدد وتعديل بياناتهم")
                st.caption("يمكن البحث بالرقم القومي، تعديل بيانات الطلب قبل الاعتماد، ثم اختيار نموذج الاختبار وفق الهيكل الإداري.")
                search_nid = st.text_input("🔎 بحث عن متدرب بالرقم القومي:", value="", max_chars=14, key="pending_nid_search")
                search_digits = normalize_national_id(search_nid)
                if search_digits:
                    search_scope_pred, search_scope_args = hierarchy_filter_for_trainees(current_user_trainee_scope(), "t")
                    with db() as c:
                        search_rows = c.execute(f"SELECT t.* FROM trainees t WHERE t.national_id=? AND {search_scope_pred} ORDER BY t.id DESC", (search_digits, *search_scope_args)).fetchall()
                    if search_rows:
                        st.success(f"تم العثور على {len(search_rows)} سجل مطابق للرقم القومي.")
                        for sr in search_rows:
                            st.info(f"ID: {sr['id']} | الاسم: {sr['name']} | الهاتف: {sr['phone']} | الحالة: {sr['status']} | الجهة: {sr['facility']}")
                    elif len(search_digits) == 14:
                        st.warning("لا يوجد متدرب مسجل بهذا الرقم القومي.")

                df_pend = trainees_df("pending", include_hidden=False)
                if df_pend.empty:
                    st.info("لا توجد طلبات تسجيل جديدة معلقة حالياً.")
                else:
                    for _, r in df_pend.iterrows():
                        with st.container(border=True):
                            st.markdown(f"### 👤 طلب تسجيل رقم {int(r['id'])}")
                            with st.form(f"approve_edit_form_{int(r['id'])}", clear_on_submit=True):
                                edit_name = st.text_input("اسم المتدرب:", value=str(r.get('name') or ''), key=f"pend_name_{int(r['id'])}")
                                ec1, ec2 = st.columns(2)
                                with ec1:
                                    edit_nid = st.text_input("الرقم القومي:", value=str(r.get('national_id') or ''), max_chars=14, key=f"pend_nid_{int(r['id'])}")
                                with ec2:
                                    edit_phone = st.text_input("رقم الهاتف / المعرف الرئيسي:", value=str(r.get('phone') or ''), key=f"pend_phone_{int(r['id'])}")
                                ec3, ec4 = st.columns(2)
                                with ec3:
                                    edit_prof = st.text_input("الوظيفة:", value=str(r.get('profession') or 'أخصائي الأمراض المتوطنة'), key=f"pend_prof_{int(r['id'])}")
                                with ec4:
                                    edit_facility = st.text_input("جهة العمل / المنشأة:", value=str(r.get('facility') or ''), key=f"pend_fac_{int(r['id'])}")
                                applicable_tpls = [t for t in all_tpls_records if template_matches_facility(t, edit_facility)]
                                applicable_labels = [f"{t['name']} ({t['exam_type'] or 'قبل التدريب'}) | {template_scope_text(dict(t))}" for t in applicable_tpls] or ["لا يوجد نموذج ضمن نطاق هذه الجهة"]
                                applicable_map = {f"{t['name']} ({t['exam_type'] or 'قبل التدريب'}) | {template_scope_text(dict(t))}": t['id'] for t in applicable_tpls}
                                chosen_tpl = st.selectbox("نموذج الاختبار المخصص حسب الهيكل الإداري:", applicable_labels, key=f"app_tpl_{int(r['id'])}")
                                bc1, bc2, bc3 = st.columns(3)
                                with bc1:
                                    save_data_btn = st.form_submit_button("💾 حفظ تعديل البيانات", use_container_width=True)
                                with bc2:
                                    app_btn = st.form_submit_button("✅ اعتماد", use_container_width=True)
                                with bc3:
                                    rej_btn = st.form_submit_button("❌ رفض", use_container_width=True)
                                if save_data_btn or app_btn:
                                    digits_nid = normalize_national_id(edit_nid)
                                    phone_norm = normalize_egyptian_phone(edit_phone)
                                    if not edit_name.strip() or not phone_norm or not edit_facility.strip():
                                        st.error("⚠ يجب استكمال الاسم والهاتف وجهة العمل.")
                                    elif not is_valid_egyptian_national_id(digits_nid):
                                        st.error("⚠ الرقم القومي غير صحيح؛ راجع 14 رقماً وتاريخ الميلاد وكود المحافظة.")
                                    elif not is_valid_egyptian_mobile(phone_norm):
                                        st.error("⚠ رقم الموبايل المصري غير صحيح.")
                                    else:
                                        try:
                                            update_trainee_data(int(r['id']), edit_facility.strip(), edit_name.strip(), phone_norm, digits_nid, edit_prof.strip())
                                            if app_btn:
                                                if applicable_map and chosen_tpl in applicable_map:
                                                    set_trainee_status_and_template(int(r['id']), "approved", applicable_map[chosen_tpl])
                                                    st.success("✅ تم حفظ البيانات واعتماد المتدرب بنجاح.")
                                                    st.rerun()
                                                else:
                                                    st.warning("⚠ تم حفظ البيانات، لكن يجب تحديد نموذج اختبار صحيح للاعتماد.")
                                            else:
                                                st.success("✅ تم حفظ تعديلات بيانات المتدرب بنجاح.")
                                                st.rerun()
                                        except ValueError as e:
                                            if str(e) == "DUPLICATE_TRAINEE_PHONE":
                                                st.error("❌ رقم الهاتف مستخدم بالفعل لمتدرب آخر، ولا يمكن تكراره.")
                                            elif str(e) == "DUPLICATE_TRAINEE_NATIONAL_ID":
                                                st.error("❌ الرقم القومي مستخدم بالفعل لمتدرب آخر، ولا يمكن تكراره.")
                                            elif str(e) == "INVALID_TRAINEE_PHONE":
                                                st.error("❌ رقم الموبايل المصري غير صحيح.")
                                            elif str(e) == "INVALID_TRAINEE_NATIONAL_ID":
                                                st.error("❌ الرقم القومي غير صحيح.")
                                            else:
                                                st.error(f"تعذر حفظ البيانات: {e}")
                                if rej_btn:
                                    set_trainee_status_and_template(int(r['id']), "rejected", r.get('assigned_template_id'))
                                    st.warning("تم رفض طلب التسجيل.")
                                    st.rerun()
        if selected_trainees_subtab == "جميع المتدربين (إدارة وإخفاء/إظهار/حذف)":
            if has_subtab_permission('🧑\u200d🔬 المتدربين والنماذج', 'جميع المتدربين (إدارة وإخفاء/إظهار/حذف)'):
                st.markdown("#### 🏢 تحديد الهيكل الإداري للمتدربين المستوردين")
                st.caption("اختر نطاق الهيكل الإداري أولًا. سيتم إسناد كل المتدربين في الملف إلى هذا المسار، بدل الاعتماد على نص جهة العمل المكتوب داخل الشيت.")
                trainee_import_scope = hierarchy_scope_widget("الهيكل الإداري للمتدربين الجدد:", "trainees_bulk_import_scope_v1")
                _trainee_scope_parts = [str(trainee_import_scope.get(k) or "").strip() for k in ("scope_governorate", "scope_authority", "scope_directorate_section", "scope_center", "scope_administration", "scope_administration_section", "scope_facility")]
                _trainee_import_facility = " - ".join(part for part in _trainee_scope_parts if part)
                _trainee_import_scope_ready = bool(_trainee_import_facility) and not trainee_import_scope.get("_scope_denied") and not trainee_import_scope.get("_scope_denied") is True and not trainee_import_scope.get("scope_all")
                if trainee_import_scope.get("scope_all"):
                    st.warning("لاستيراد المتدربين يجب تحديد مستوى إداري محدد ومساره، وليس اختيار كل الهيكل الإداري.")
                elif not _trainee_import_scope_ready:
                    st.info("لن يتم الاستيراد حتى تحدد الهيكل الإداري المستهدف.")
                st.markdown("#### 📥 نموذج Excel فارغ لاستيراد المتدربين")
                st.caption("حمّل النموذج، واملأ بيانات كل متدرب في صف مستقل. سيتم تحديد جهة العمل من الهيكل الإداري الذي اخترته أعلاه. الأعمدة المطلوبة: الاسم، الهاتف، الرقم القومي، المهنة. لا تضع بيانات في عمود رقم المتدرب؛ سيُنشأ تلقائيًا.")
                trainee_template_df = pd.DataFrame(columns=["اسم المتدرب", "رقم الهاتف", "الرقم القومي", "المهنة", "تاريخ بدء العمل"])
                trainee_template_bytes = io.BytesIO()
                with pd.ExcelWriter(trainee_template_bytes, engine="openpyxl") as writer:
                    trainee_template_df.to_excel(writer, index=False, sheet_name="Trainees")
                    ws = writer.sheets["Trainees"]
                    ws.freeze_panes = "A2"
                    ws.auto_filter.ref = "A1:E1"
                    for col, width in {"A":28,"B":20,"C":20,"D":28,"E":20}.items():
                        ws.column_dimensions[col].width = width
                st.download_button("📥 تحميل نموذج المتدربين الفارغ (.xlsx)", data=trainee_template_bytes.getvalue(), file_name="نموذج_استيراد_المتدربين.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="download_blank_trainees_template")
                trainee_import_file = st.file_uploader("📤 ارفع ملف المتدربين المعبأ (.xlsx أو .csv)", type=["xlsx", "csv"], key="trainees_bulk_import_file")
                if trainee_import_file is not None:
                    if st.button("🚀 استيراد المتدربين من الملف", key="trainees_bulk_import_btn", use_container_width=True, disabled=not _trainee_import_scope_ready):
                        try:
                            if trainee_import_file.name.lower().endswith(".csv"):
                                import_df = pd.read_csv(trainee_import_file, dtype=str).fillna("")
                            else:
                                import_df = pd.read_excel(trainee_import_file, dtype=str).fillna("")
                            import_aliases = {
                                "اسم المتدرب": ["اسم المتدرب", "الاسم", "name"],
                                "رقم الهاتف": ["رقم الهاتف", "الهاتف", "الموبايل", "phone"],
                                "الرقم القومي": ["الرقم القومي", "رقم قومي", "national_id"],
                                "المهنة": ["المهنة", "الوظيفة", "profession"],
                                "جهة العمل / المنشأة": ["جهة العمل / المنشأة", "جهة العمل", "المنشأة", "facility"],
                                "تاريخ بدء العمل": ["تاريخ بدء العمل", "تاريخ التعيين", "work_start_date"],
                            }
                            normalized_columns = {str(col).strip().casefold(): col for col in import_df.columns}
                            resolved = {}
                            for target, aliases in import_aliases.items():
                                for alias in aliases:
                                    if alias.casefold() in normalized_columns:
                                        resolved[target] = normalized_columns[alias.casefold()]
                                        break
                            required_cols = ["اسم المتدرب", "رقم الهاتف", "الرقم القومي", "المهنة"]
                            missing_cols = [col for col in required_cols if col not in resolved]
                            if missing_cols:
                                st.error("الأعمدة التالية غير موجودة في الملف: " + "، ".join(missing_cols) + ". استخدم النموذج الذي تم تنزيله.")
                            else:
                                imported, skipped, errors = 0, 0, []
                                for row_idx, row in import_df.iterrows():
                                    vals = {target: str(row[src] or "").strip() for target, src in resolved.items()}
                                    if not any(vals.values()):
                                        continue
                                    if any(not vals.get(k, "") for k in required_cols):
                                        errors.append(f"الصف {row_idx + 2}: توجد بيانات أساسية ناقصة")
                                        continue
                                    try:
                                        create_trainee(_trainee_import_facility, vals["اسم المتدرب"], vals["رقم الهاتف"], vals["الرقم القومي"], vals["المهنة"], assigned_template_id=None, work_start_date=vals.get("تاريخ بدء العمل", ""))
                                        imported += 1
                                    except ValueError as exc:
                                        skipped += 1
                                        error_messages = {
                                            "INVALID_TRAINEE_PHONE": "رقم الهاتف غير صحيح",
                                            "INVALID_TRAINEE_NATIONAL_ID": "الرقم القومي غير صحيح",
                                            "DUPLICATE_TRAINEE_PHONE": "رقم الهاتف مكرر في قاعدة البيانات",
                                            "DUPLICATE_TRAINEE_NATIONAL_ID": "الرقم القومي مكرر في قاعدة البيانات",
                                        }
                                        errors.append(f"الصف {row_idx + 2}: {error_messages.get(str(exc), str(exc))}")
                                    except Exception as exc:
                                        skipped += 1
                                        errors.append(f"الصف {row_idx + 2}: {exc}")
                                st.success(f"اكتمل الاستيراد: تمت إضافة {imported} متدرب، وتعذر استيراد {skipped} سجل.")
                                if errors:
                                    st.warning("تفاصيل السجلات التي لم تُستورد:\n" + "\n".join(errors[:50]))
                                if imported:
                                    st.rerun()
                        except Exception as exc:
                            st.error(f"تعذر قراءة ملف المتدربين: {exc}")
                st.divider()
                st.markdown("#### 🏥 فلترة المتدربين حسب الهيكل الإداري")
                tr_scope_manage = hierarchy_scope_widget("نطاق المتدربين:", "trainees_manage_scope_v1")
                tr_scope_pred, tr_scope_args = hierarchy_filter_for_trainees(tr_scope_manage, "t")
                with db() as c:
                    scoped_ids = [r[0] for r in c.execute(f"SELECT t.id FROM trainees t WHERE {tr_scope_pred}", tuple(tr_scope_args)).fetchall()]
                df_all_tr = trainees_df(include_hidden=True)
                # Always apply the server-side scope result, including an empty result
                # for users without an assigned hierarchy scope. Never leave the full
                # trainee table visible just because the selected scope is blank.
                if not df_all_tr.empty:
                    df_all_tr = df_all_tr[df_all_tr["id"].isin(scoped_ids)]
                if df_all_tr.empty:
                    st.info("لا توجد بيانات متدربين مسجلة.")
                else:
                    st.dataframe(df_all_tr[['id', 'name', 'profession', 'facility', 'status']], use_container_width=True, hide_index=True)
                    with st.form("manage_trainee_action_form", clear_on_submit=True):
                        tr_map_options = {f"ID ({row['id']}) - {row['name']} [{row['status']}]": row['id'] for _, row in df_all_tr.iterrows()}
                        selected_tr_label = st.selectbox("اختر المتدرب للإدارة والتعديل:", list(tr_map_options.keys()))
                        target_tr_id = tr_map_options[selected_tr_label]
                        target_chosen_tpl = st.selectbox("تعديل نموذج الاختبار للمتدرب:", tpl_names_list, key="mod_tr_tpl_sel")
                        col_u1, col_u2, col_u3, col_u4 = st.columns(4)
                        with col_u1:
                            upd_t_btn = st.form_submit_button("💾 تحديث", use_container_width=True)
                        with col_u2:
                            hide_t_btn = st.form_submit_button("👁🗨 إخفاء", use_container_width=True)
                        with col_u3:
                            show_t_btn = st.form_submit_button("✅ إظهار", use_container_width=True)
                        with col_u4:
                            del_t_btn = st.form_submit_button("🗑 حذف", use_container_width=True)
                        if upd_t_btn:
                            if tpl_map_dict and target_chosen_tpl in tpl_map_dict:
                                set_trainee_status_and_template(int(target_tr_id), "approved", tpl_map_dict[target_chosen_tpl])
                                st.success("✅ تم تحديث نموذج المتدرب بنجاح!")
                                st.rerun()
                        if hide_t_btn:
                            with db() as c:
                                enforce_trainee_scope_or_raise(int(target_tr_id), c)
                                c.execute("UPDATE trainees SET hidden=1 WHERE id=?", (int(target_tr_id),))
                            st.success("✅ تم إخفاء المتدرب بنجاح!")
                            st.rerun()
                        if show_t_btn:
                            with db() as c:
                                enforce_trainee_scope_or_raise(int(target_tr_id), c)
                                c.execute("UPDATE trainees SET hidden=0 WHERE id=?", (int(target_tr_id),))
                            st.success("✅ تم إظهار المتدرب بنجاح!")
                            st.rerun()
                        if del_t_btn:
                            with db() as c:
                                # Enforce the assigned hierarchy at the write boundary too;
                                # do not rely only on the UI's filtered selection list.
                                enforce_trainee_scope_or_raise(int(target_tr_id), c)
                                c.execute("PRAGMA foreign_keys=OFF;")
                                c.execute("DELETE FROM trainees WHERE id=?", (int(target_tr_id),))
                                c.execute("DELETE FROM exam_sessions WHERE trainee_id=?", (int(target_tr_id),))
                                c.execute("PRAGMA foreign_keys=ON;")
                            # Keep stable trainee IDs: reindexing rewrites identifiers across
                            # related records and can invalidate external references/certificates.
                            st.success("✅ تم حذف المتدرب وسجلات جلساته المرتبطة بنجاح، مع الحفاظ على أرقام السجلات الأخرى.")
                            st.rerun()
        if selected_trainees_subtab == ":material/edit_document: طباعة نموذج امتحان الممتحن":
            if has_subtab_permission('🧑\u200d🔬 المتدربين والنماذج', '📝 طباعة نموذج امتحان الممتحن'):
                st.markdown("#### 📝 طباعة نموذج امتحان الإجابة والأسئلة لممتحن أدى الامتحان على البرنامج:")
                exam_print_scope = hierarchy_scope_widget("نطاق طباعة نماذج الإجابة:", "exam_print_scope_v1")
                exam_scope_pred, exam_scope_args = hierarchy_filter_for_trainees(exam_print_scope, "t")
                with db() as c:
                    completed_sessions = c.execute(f"""
                        SELECT s.id, s.template_id, t.name trainee_name, t.facility, t.profession trainee_profession,
                               s.submitted_at, s.started_at, e.name template_name, e.exam_type
                        FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id LEFT JOIN exam_templates e ON e.id=s.template_id
                        WHERE s.status='submitted' AND t.hidden=0 AND {exam_scope_pred}
                        ORDER BY e.name ASC, s.id DESC
                    """, tuple(exam_scope_args)).fetchall()
                if not completed_sessions:
                    st.info("لا توجد اختبارات مكتملة مسجلة للممتحنين الظاهرين حتى الآن.")
                else:
                    # First choose the exam template; both the individual and bulk
                    # print actions below are then restricted to this exact template.
                    template_map = {}
                    for row in completed_sessions:
                        template_id = row["template_id"]
                        template_label = (
                            f"{row['template_name'] or 'نموذج غير محدد'} "
                            f"[{row['exam_type'] or 'قبل التدريب'}] — رقم النموذج: {template_id}"
                        )
                        template_map[template_label] = template_id
                    selected_exam_template_label = st.selectbox(
                        "اختر نموذج الاختبار المطلوب طباعة نماذج ممتحنيه:",
                        list(template_map.keys()),
                        key="exam_print_template_selector_v2",
                    )
                    selected_exam_template_id = template_map[selected_exam_template_label]
                    template_sessions = [
                        row for row in completed_sessions
                        if row["template_id"] == selected_exam_template_id
                    ]
                    st.caption(
                        f"عدد الممتحنين الذين أكملوا هذا النموذج ضمن النطاق المحدد: {len(template_sessions)}"
                    )

                    if st.button(
                        "🖨 طباعة نماذج جميع الممتحنين لهذا النموذج",
                        key="print_all_examinees_for_selected_template_v1",
                        use_container_width=True,
                    ):
                        all_sheets_html = generate_all_trainee_exam_sheets_html(
                            [row["id"] for row in template_sessions]
                        )
                        if all_sheets_html:
                            st.session_state["_prepared_template_examinee_sheets"] = {
                                "template_id": selected_exam_template_id,
                                "html": all_sheets_html,
                                "count": len(template_sessions),
                            }
                        else:
                            st.warning("تعذر تجهيز نماذج الممتحنين لهذا النموذج.")

                    prepared_sheets = st.session_state.get("_prepared_template_examinee_sheets") or {}
                    if prepared_sheets.get("template_id") == selected_exam_template_id and prepared_sheets.get("html"):
                        render_print_button_only(
                            prepared_sheets["html"],
                            f"نموذج إجابة الامتحان لجميع ممتحني النموذج رقم {selected_exam_template_id}",
                        )

                    st.markdown("---")
                    exam_records_map = {
                        f"المتدرب: {row['trainee_name']} | الوظيفة: {row['trainee_profession']} | "
                        f"الجهة: {row['facility']} | التاريخ: {row['submitted_at'] or row['started_at']} "
                        f"(ID: {row['id']})": row["id"]
                        for row in template_sessions
                    }
                    sel_exam_rec_label = st.selectbox(
                        "أو اختر ممتحنًا واحدًا للطباعة الفردية:",
                        list(exam_records_map.keys()),
                        key="exam_print_single_session_v2",
                    )
                    chosen_exam_session_id = exam_records_map[sel_exam_rec_label]
                    trainee_exam_sheet_html = generate_trainee_exam_sheet_html(chosen_exam_session_id)
                    render_print_button_only(
                        trainee_exam_sheet_html,
                        f"نموذج إجابة الامتحان للممتحن رقم {chosen_exam_session_id}",
                    )

    elif selected_menu == "🧪 إنشاء و تعديل و حذف النماذج":
        st.subheader("🧪 إنشاء و تعديل و حذف النماذج")
        sub_tpl_mode = st.radio("القسم:", ["📋 عرض النماذج وطباعة الأسئلة", "➕ إنشاء نموذج جديد", "✏️ تعديل نموذج", "🗑 حذف نموذج"], horizontal=True)
        if sub_tpl_mode == "📋 عرض النماذج وطباعة الأسئلة":
            st.markdown("#### 🏥 فلترة طباعة النماذج حسب الهيكل الإداري")
            tpl_print_scope = hierarchy_scope_widget("نطاق طباعة نماذج الاختبار:", "template_print_scope_v1")
            scope_keys = ("scope_governorate", "scope_authority", "scope_directorate_section", "scope_center", "scope_administration", "scope_administration_section", "scope_facility")
            scope_values = [str(tpl_print_scope.get(k) or "").strip() for k in scope_keys]
            with db() as c:
                all_tpl_rows = [dict(r) for r in c.execute("SELECT * FROM exam_templates ORDER BY name ASC, id ASC").fetchall()]
            # Match template and selected scope by compatible hierarchy paths.
            # Requiring both scopes to match one projection row hid facility-level
            # templates when projection rows represented shared sections differently.
            # Empty levels act as ancestors/wildcards; conflicting populated levels
            # mean the template belongs to a different branch.
            def _template_in_print_scope(template_row):
                selected_scope = tpl_print_scope or {}
                if selected_scope.get("_scope_denied") or any(str(v) == "__NO_ACCESS__" for v in selected_scope.values()):
                    return False
                if selected_scope.get("scope_all") is True or not any(scope_values):
                    return True
                template_scope = {k: str(template_row.get(k) or "").strip() for k in scope_keys}
                if not any(template_scope.values()):
                    # Legacy/global templates remain available from a chosen scope.
                    return True
                # Compare all shared levels. This includes the parent chain saved
                # with facility templates, preventing same-name facilities under
                # different administrations from being mixed together.
                for key in scope_keys:
                    selected_value = str(selected_scope.get(key) or "").strip()
                    template_value = str(template_scope.get(key) or "").strip()
                    if selected_value and template_value and selected_value != template_value:
                        return False
                return True
            tpls = [t for t in all_tpl_rows if _template_in_print_scope(t)]
            if not tpls:
                st.info("لا توجد نماذج اختبارات مسجلة حتى الآن.")
            else:
                tpl_dropdown_map = {f"نموذج ({t['id']}) - {t['name']} [{t['exam_type']}] | {template_scope_text(dict(t))}": t for t in tpls}
                selected_dropdown_label = st.selectbox("🔍 اختر نموذج الاختبار من القائمة المنسدلة لعرضه وطباعته:", list(tpl_dropdown_map.keys()))
                if selected_dropdown_label:
                    t_dict = dict(tpl_dropdown_map[selected_dropdown_label])
                    num_q_display = "مفتوح" if int(t_dict.get('num_questions', 999999)) >= 999900 else t_dict.get('num_questions')
                    s_t = t_dict.get('start_time') or "غير محدد"
                    e_t = t_dict.get('end_time') or "غير محدد"
                    exam_type_badge = t_dict.get('exam_type', 'قبل التدريب')
                    with st.container(border=True):
                        st.markdown(f"#### 🏷 نموذج ({int(t_dict.get('id') or 0)}): {esc(t_dict.get('name') or '')} &nbsp;|&nbsp; <span style='color: #059669; font-size: 14px;'>[{esc(exam_type_badge or '')}]</span>", unsafe_allow_html=True)
                        st.write(f"🔹 البدء: `{format_12h(s_t)}` | 🔸 النهاية: `{format_12h(e_t)}` | 📝 الأسئلة: {num_q_display}")
                        st.info(f"👷 المهنة المخصصة: **{professions_display(t_dict.get('profession'))}**  \n\n🏥 نطاق الهيكل الإداري للنموذج: **{template_scope_text(t_dict)}**")
                        exam_template_html_out = generate_exam_template_print_html(t_dict.get('id'), hierarchy_scope=tpl_print_scope)
                        render_print_button_only(exam_template_html_out, f"نموذج امتحان رقم {t_dict.get('id')}")
        elif sub_tpl_mode == "➕ إنشاء نموذج جديد":
            categories_pool_opts = [
                "الاستراتيجية العامة ومكافحة البلهارسيا", "البلهارسيا", "علاج البلهارسيا", "الفاشيولا", "علاج الفاشيولا", "الهتروفيس", "التينيا", "هيمنولبس نانا", "الإسكارس", "الأنكلستوما", "الأكسيورس", "تركيورس تركيورا", "Strongyloides stercoralis", "Entamoeba histolytica", "Giardia lamblia", "الفحوصات الطفيلية والتشخيصية", "فحص البول (بلهارسيا المجاري البولية)", "فحص البراز (طفيليات المعوية)", "طرق فحص البراز المعتمدة", "الترسيب", "التعويم", "اللطخة المباشرة", "التصفية الغشائية", "Kato-Katz", "تحضير وعزل العينات", "أسئلة الصور والأشكال المجهرية"
            ]
            tpl_profession_options = ["كل الوظائف"] + list(get_print_settings().get("professions_list", ["أخصائي الأمراض المتوطنة", "طبيب بيطري", "أخصائي ميكروبيولوجي", "فني صحي متوطنة", "فني تمريض", "مسؤول وحدة متوطنة", "مراقب صحي", "أخصائي پاراتاسيتولوجي (طفيليات متوطنة)"]))

            # اختيار النطاق خارج النموذج حتى تتحدث القوائم التابعة فور تغيير المستوى الإداري.
            new_tpl_scope = hierarchy_scope_widget("اربط نموذج الامتحان ببنك الأسئلة والهيكل الإداري:", "create_template_bank_scope_v1")
            # نموذج الاختبار مرتبط بالهيكل الإداري لتحديد من يراه، لكن الأسئلة
            # تُسحب دائمًا من البنك العام المشترك، وليس من بنك القسم المحدد.
            new_tpl_bank_type, new_tpl_bank_ids = "global", []
            with db() as c:
                bank_where, bank_args = _question_bank_where(new_tpl_bank_type, new_tpl_bank_ids)
                new_tpl_bank_count = int(c.execute(f"SELECT COUNT(*) FROM questions WHERE active=1 AND {bank_where}", bank_args).fetchone()[0])
                categories_pool_opts = [str(r[0]).strip() for r in c.execute(
                    f"SELECT DISTINCT TRIM(category) FROM questions WHERE active=1 AND {bank_where} AND TRIM(COALESCE(category,''))<>'' ORDER BY TRIM(category) COLLATE NOCASE", bank_args
                ).fetchall() if str(r[0] or '').strip()]
                if "أسئلة الصور والأشكال المجهرية" not in categories_pool_opts:
                    categories_pool_opts.append("أسئلة الصور والأشكال المجهرية")
            if new_tpl_bank_count <= 0:
                st.warning("البنك العام لا يحتوي على أسئلة نشطة. ارفع بنك الأسئلة العام أولًا من إدارة الأسئلة.")
            else:
                st.info(f"البنك العام المشترك: **{new_tpl_bank_count} سؤالًا نشطًا**. سيستخدمه كل مستخدم بعد اختيار الهيكل الإداري الخاص بنموذجه.")

            with st.form("create_template_schedule_form", clear_on_submit=False):
                new_tpl_name = st.text_input("اسم النموذج:", value="")
                new_tpl_professions = st.multiselect("المهن المسموح لها بأداء هذا الاختبار:", tpl_profession_options, default=["كل الوظائف"], help="يمكن اختيار أكثر من مهنة. اختيار «كل الوظائف» يتيح النموذج لجميع المهن.")
                st.markdown("#### 🎯 تحديد تصنيف نموذج الاختبار:")
                new_exam_type = st.radio("نوع النموذج:", ["قبل التدريب", "بعد التدريب", "تقييم شامل", "قبل وبعد التدريب (نفس النموذج)"], horizontal=True, help="اختيار قبل وبعد يتيح للمتدرب أداء النموذج نفسه في المرحلتين، وتُحفظ كل محاولة بمرحلتها.")
                is_open_questions = st.checkbox("عدد أسئلة مفتوح (كامل البنك)", value=True)
                new_tpl_num_q = st.number_input("عدد الأسئلة:", min_value=1, max_value=5000, value=50)
                new_tpl_duration = st.number_input("المدة (بالدقائق):", min_value=5, max_value=300, value=60)
                new_tpl_pass = st.number_input("نسبة النجاح %:", min_value=0.0, max_value=100.0, value=60.0, step=1.0, help="استخدم + و− لزيادة أو تقليل نسبة النجاح من 0 إلى 100%.")
                image_category_label = "أسئلة الصور والأشكال المجهرية"
                new_tpl_cats = st.multiselect("المجالات / الأقسام:", categories_pool_opts, default=[cat for cat in categories_pool_opts if cat != image_category_label], help="تُحدد تصنيفات البنك تلقائيًا. يوزّع النموذج الأسئلة بالتساوي قدر الإمكان بين التصنيفات المختارة. اختر «أسئلة الصور والأشكال المجهرية» لإدراج الصور بشكل مستقل؛ وعند اختيارها يشترط وجود ٤ أسئلة مصورة نشطة على الأقل، ويجب أن يحتوي النموذج على ٤ أسئلة على الأقل.")
                if st.form_submit_button("💾 حفظ النموذج", use_container_width=True):
                    if not new_tpl_name.strip():
                        st.warning("اكتب اسم النموذج أولًا.")
                    else:
                        with db() as c:
                            bank_scope_where, bank_scope_args = _question_bank_where(new_tpl_bank_type, new_tpl_bank_ids)
                            bank_where = "active=1 AND " + bank_scope_where
                            bank_args = list(bank_scope_args)
                            normalize_tpl_cat = lambda value: " ".join(str(value or "").replace("ـ", "").split()).casefold()
                            image_category_selected = any(normalize_tpl_cat(cat) == normalize_tpl_cat("أسئلة الصور والأشكال المجهرية") for cat in new_tpl_cats)
                            regular_tpl_cats = [cat for cat in new_tpl_cats if not image_category_selected or normalize_tpl_cat(cat) != normalize_tpl_cat("أسئلة الصور والأشكال المجهرية")]
                            if regular_tpl_cats:
                                cat_placeholders = ",".join("?" for _ in regular_tpl_cats)
                                bank_where += f" AND category IN ({cat_placeholders})"
                                bank_args.extend(regular_tpl_cats)
                            scoped_question_count = int(c.execute(f"SELECT COUNT(*) FROM questions WHERE {bank_where}", bank_args).fetchone()[0])
                            img_q_cnt = int(c.execute(f"SELECT COUNT(*) FROM questions WHERE active=1 AND {bank_scope_where} AND question LIKE '%%IMAGE:%%'", bank_scope_args).fetchone()[0])
                            if image_category_selected:
                                scoped_question_count += img_q_cnt

                        if not new_tpl_cats:
                            st.error("اختر تصنيفًا واحدًا على الأقل قبل إنشاء النموذج. لن يتم إنشاء نموذج يسحب البنك بالكامل تلقائيًا.")
                        elif scoped_question_count == 0:
                            st.error("لا توجد أسئلة نشطة في بنك الأسئلة المرتبط بالنطاق المحدد ضمن التصنيفات المختارة. راجع بنك القسم أو غيّر التصنيفات.")
                        elif image_category_selected and not is_open_questions and int(new_tpl_num_q) < 4:
                            st.error("لا يمكن إنشاء نموذج الصور والأشكال بأقل من 4 أسئلة.")
                        elif image_category_selected and img_q_cnt < 4:
                            st.warning(f"⚠ لا يمكن إنشاء النموذج: المتاح في تصنيف الصور والأشكال هو ({img_q_cnt}) سؤالًا مصورًا فقط. يجب توفير 4 أسئلة مصورة نشطة على الأقل في البنك العام.")
                        else:
                            final_num_q = 999999 if is_open_questions else int(new_tpl_num_q)
                            try:
                                with db() as c:
                                    insert_cursor = c.execute("""INSERT INTO exam_templates(
                                        name, exam_type, num_questions, duration_minutes, pass_percent, categories_json,
                                        start_time, end_time, active, created_at, scope_governorate, scope_authority, scope_center,
                                        scope_administration, scope_facility, scope_directorate_section, scope_administration_section, profession,
                                        question_bank_type, question_bank_ids_json
                                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                              (new_tpl_name.strip(), new_exam_type, final_num_q, int(new_tpl_duration), float(new_tpl_pass),
                                               json.dumps(new_tpl_cats, ensure_ascii=False), None, None, 1, now(),
                                               str(new_tpl_scope.get("scope_governorate") or ""), str(new_tpl_scope.get("scope_authority") or ""),
                                               str(new_tpl_scope.get("scope_center") or ""), str(new_tpl_scope.get("scope_administration") or ""),
                                               str(new_tpl_scope.get("scope_facility") or ""), str(new_tpl_scope.get("scope_directorate_section") or ""),
                                               str(new_tpl_scope.get("scope_administration_section") or ""),
                                               "" if not new_tpl_professions or "كل الوظائف" in new_tpl_professions else json.dumps(new_tpl_professions, ensure_ascii=False),
                                               new_tpl_bank_type, json.dumps(new_tpl_bank_ids, ensure_ascii=False)))
                                    created_template_id = getattr(insert_cursor, "lastrowid", None)
                                # Confirm the committed row exists before telling the user it was saved.
                                with db() as c:
                                    if created_template_id is not None:
                                        saved_template = c.execute("SELECT id, active FROM exam_templates WHERE id=?", (created_template_id,)).fetchone()
                                    else:
                                        saved_template = c.execute("SELECT id, active FROM exam_templates WHERE name=? AND exam_type=? ORDER BY id DESC LIMIT 1", (new_tpl_name.strip(), new_exam_type)).fetchone()
                                if not saved_template or int(saved_template["active"] or 0) != 1:
                                    st.error("لم يتم تأكيد حفظ النموذج في قاعدة البيانات. لم يتم مسح البيانات المدخلة؛ حاول مرة أخرى أو راجع سجل التطبيق.")
                                else:
                                    st.success(f"✅ تم حفظ النموذج وتأكيد ظهوره في قاعدة البيانات (رقم {saved_template['id']}). حدّد موعد إتاحته من تبويب المتدربين والنماذج.")
                                    st.rerun()
                            except Exception as save_error:
                                # Keep the form values on failure and surface a useful, non-secret error.
                                st.error(f"تعذر حفظ نموذج الامتحان في قاعدة البيانات: {type(save_error).__name__}: {save_error}")
                                st.info("احتفظ بالمدخلات كما هي، ولا تعِد تهيئة قاعدة البيانات. راجع رسالة الخطأ لتحديد سبب المشكلة.")
        elif sub_tpl_mode == "✏️ تعديل نموذج":
            with db() as c:
                editable_templates = [dict(r) for r in c.execute("SELECT * FROM exam_templates ORDER BY name ASC, id ASC").fetchall()]
            if not editable_templates:
                st.info("لا توجد نماذج لتعديلها. أنشئ نموذجًا أولاً.")
            else:
                edit_tpl_map = {f"نموذج ({t['id']}) - {t['name']} [{t['exam_type']}]": t for t in editable_templates}
                chosen_edit_label = st.selectbox("اختر النموذج المراد تعديله:", list(edit_tpl_map.keys()), key="edit_template_pick_v1")
                edit_tpl = edit_tpl_map[chosen_edit_label]
                # جميع النماذج تستخدم البنك العام المشترك؛ نطاق الهيكل الإداري
                # يظل محفوظًا للنموذج للتحكم في إتاحته للممتحنين فقط.
                edit_bank_type, edit_bank_ids = "global", []
                with db() as c:
                    edit_bank_where, edit_bank_args = _question_bank_where(edit_bank_type, edit_bank_ids)
                    categories_pool_opts = [str(r[0]).strip() for r in c.execute(
                        f"SELECT DISTINCT TRIM(category) FROM questions WHERE active=1 AND {edit_bank_where} AND TRIM(COALESCE(category,''))<>'' ORDER BY TRIM(category) COLLATE NOCASE", edit_bank_args
                    ).fetchall() if str(r[0] or '').strip()]
                    if "أسئلة الصور والأشكال المجهرية" not in categories_pool_opts:
                        categories_pool_opts.append("أسئلة الصور والأشكال المجهرية")
                tpl_profession_options = ["كل الوظائف"] + list(get_print_settings().get("professions_list", ["أخصائي الأمراض المتوطنة", "طبيب بيطري", "أخصائي ميكروبيولوجي", "فني صحي متوطنة", "فني تمريض", "مسؤول وحدة متوطنة", "مراقب صحي", "أخصائي پاراتاسيتولوجي (طفيليات متوطنة)"]))
                try:
                    saved_categories = json.loads(edit_tpl.get("categories_json") or "[]")
                except Exception:
                    saved_categories = []
                try:
                    saved_professions = json.loads(edit_tpl.get("profession") or "[]") if edit_tpl.get("profession") else ["كل الوظائف"]
                except Exception:
                    saved_professions = ["كل الوظائف"]
                saved_professions = [p for p in saved_professions if p in tpl_profession_options]
                if not saved_professions:
                    saved_professions = ["كل الوظائف"]
                try:
                    saved_num_q = int(edit_tpl.get("num_questions") or 50)
                except Exception:
                    saved_num_q = 50
                is_open_saved = saved_num_q >= 999900
                with st.form("edit_exam_template_form_v1", clear_on_submit=False):
                    edit_tpl_name = st.text_input("اسم النموذج:", value=str(edit_tpl.get("name") or ""))
                    edit_tpl_professions = st.multiselect("المهن المسموح لها بأداء هذا الاختبار:", tpl_profession_options, default=saved_professions, help="يمكن اختيار أكثر من مهنة. اختيار «كل الوظائف» يتيح النموذج لجميع المهن.")
                    exam_types = ["قبل التدريب", "بعد التدريب", "تقييم شامل", "قبل وبعد التدريب (نفس النموذج)"]
                    current_exam_type = edit_tpl.get("exam_type") if edit_tpl.get("exam_type") in exam_types else "قبل التدريب"
                    edit_exam_type = st.radio("نوع النموذج:", exam_types, index=exam_types.index(current_exam_type), horizontal=True)
                    edit_is_open = st.checkbox("عدد أسئلة مفتوح (كامل البنك)", value=is_open_saved)
                    edit_num_q = st.number_input("عدد الأسئلة:", min_value=1, max_value=5000, value=min(5000, max(1, saved_num_q if not is_open_saved else 50)))
                    edit_duration = st.number_input("المدة (بالدقائق):", min_value=5, max_value=300, value=min(300, max(5, int(edit_tpl.get("duration_minutes") or 60))))
                    edit_pass = st.number_input("نسبة النجاح %:", min_value=0.0, max_value=100.0, value=min(100.0, max(0.0, float(edit_tpl.get("pass_percent") or 60))), step=1.0)
                    edit_cats = st.multiselect("المجالات / الأقسام:", categories_pool_opts, default=[x for x in saved_categories if x in categories_pool_opts])
                    if st.form_submit_button("💾 حفظ تعديلات النموذج", use_container_width=True):
                        if not edit_tpl_name.strip():
                            st.warning("اكتب اسم النموذج أولاً.")
                        elif not edit_tpl_professions:
                            st.warning("اختر مهنة واحدة على الأقل أو اختر كل الوظائف.")
                        else:
                            with db() as c:
                                # عند الحفظ ثبّت مصدر الأسئلة على البنك العام دون تغيير نطاق النموذج الإداري.
                                edit_bank_type, edit_bank_ids = "global", []
                                edit_bank_where, edit_bank_args = _question_bank_where(edit_bank_type, edit_bank_ids)
                                selected_where = "active=1 AND " + edit_bank_where
                                selected_args = list(edit_bank_args)
                                if True:
                                    normalize_edit_cat = lambda value: " ".join(str(value or "").replace("ـ", "").split()).casefold()
                                    image_category_name = "أسئلة الصور والأشكال المجهرية"
                                    edit_image_category_selected = any(normalize_edit_cat(cat) == normalize_edit_cat(image_category_name) for cat in edit_cats)
                                    regular_edit_cats = [cat for cat in edit_cats if normalize_edit_cat(cat) != normalize_edit_cat(image_category_name)]
                                    regular_count = 0
                                    if regular_edit_cats:
                                        cat_ph = ",".join("?" for _ in regular_edit_cats)
                                        regular_args = [*selected_args, *regular_edit_cats]
                                        regular_count = int(c.execute(
                                            f"SELECT COUNT(*) FROM questions WHERE {selected_where} AND TRIM(category) IN ({cat_ph})",
                                            regular_args
                                        ).fetchone()[0])
                                    edit_img_q_cnt = int(c.execute(f"SELECT COUNT(*) FROM questions WHERE {selected_where} AND question LIKE '%%IMAGE:%%'", selected_args).fetchone()[0])
                                    selected_q_count = regular_count + (edit_img_q_cnt if edit_image_category_selected else 0)
                                else:
                                    selected_q_count = 0
                                    edit_image_category_selected = False
                                    edit_img_q_cnt = 0
                                if not edit_cats:
                                    st.error("اختر تصنيفًا واحدًا على الأقل قبل حفظ النموذج.")
                                elif selected_q_count == 0:
                                    st.error("لا توجد أسئلة نشطة في بنك الأسئلة المرتبط بالنموذج ضمن التصنيفات المختارة. اختر تصنيفًا موجودًا أو راجع بنك القسم.")
                                elif edit_image_category_selected and not edit_is_open and int(edit_num_q) < 4:
                                    st.error("لا يمكن حفظ نموذج الصور والأشكال بأقل من 4 أسئلة.")
                                elif edit_image_category_selected and edit_img_q_cnt < 4:
                                    st.error(f"لا يمكن حفظ النموذج: المتاح في تصنيف الصور والأشكال هو ({edit_img_q_cnt}) سؤالًا مصورًا فقط. يجب توفير 4 أسئلة مصورة نشطة على الأقل في البنك العام.")
                                else:
                                    final_edit_num_q = 999999 if edit_is_open else int(edit_num_q)
                                    profession_value = "" if "كل الوظائف" in edit_tpl_professions else json.dumps(edit_tpl_professions, ensure_ascii=False)
                                    c.execute("""UPDATE exam_templates SET name=?, exam_type=?, num_questions=?, duration_minutes=?, pass_percent=?, categories_json=?, profession=?, question_bank_type=?, question_bank_ids_json=? WHERE id=?""",
                                              (edit_tpl_name.strip(), edit_exam_type, final_edit_num_q, int(edit_duration), float(edit_pass), json.dumps(edit_cats, ensure_ascii=False), profession_value, edit_bank_type, json.dumps(edit_bank_ids, ensure_ascii=False), int(edit_tpl["id"])))
                            st.success("تم حفظ تعديلات نموذج الاختبار بنجاح.")
                            st.rerun()
        else:
            with db() as c:
                tpls_del = c.execute("SELECT id, name, exam_type FROM exam_templates ORDER BY name ASC, id ASC").fetchall()
            if tpls_del:
                tpl_map = {f"نموذج رقم {t['id']} - {t['name']} [{t['exam_type']}] | {template_scope_text(dict(t))}": t['id'] for t in tpls_del}
                with st.form("delete_template_form", clear_on_submit=True):
                    selected_tpl_label = st.selectbox("اختر النموذج للحذف:", list(tpl_map.keys()))
                    if st.form_submit_button("🗑 حذف نموذج الاختبار وإعادة الترتيب", use_container_width=True):
                        with db() as c:
                            c.execute("PRAGMA foreign_keys=OFF;")
                            c.execute("DELETE FROM exam_templates WHERE id=?", (tpl_map[selected_tpl_label],))
                            c.execute("PRAGMA foreign_keys=ON;")
                        reindex_templates()
                        st.success("✅ تم الحذف وإعادة الترتيب التلقائي بنجاح!")
                        st.rerun()

    elif selected_menu in ("✍ تسجيل نتيجة يدوي", "✍ التسجيل اليدوي للاختبارات و التقييم الواقعي"):
        st.subheader("✍ التسجيل اليدوي للاختبارات و التقييم الواقعي")
        selected_manual_subtab = st.selectbox(
            "اختر قسم التسجيل والتقييم:",
            [":material/edit_document: التسجيل اليدوي للاختبارات", ":material/medical_services: التقييم الواقعي للمنشآت"],
            key="manual_exam_subtab_selector_v1",
        )

        if selected_manual_subtab == ":material/edit_document: التسجيل اليدوي للاختبارات":
            st.markdown("#### 🏢 تحديد الهيكل الإداري والوظيفي للاختبار")
            manual_scope = hierarchy_scope_widget("الهيكل الإداري للمتدرب:", "manual_exam_hierarchy_v1")
            if manual_scope.get("_scope_denied"):
                st.info("اختر الهيكل الإداري أولًا؛ ستظل حقول التسجيل والجداول فارغة حتى يتم تحديد النطاق.")
            else:
                manual_profession_list = get_print_settings().get("professions_list", ["أخصائي الأمراض المتوطنة", "طبيب بيطري"])
                manual_profession = st.selectbox("الوظيفة / التخصص:", manual_profession_list, key="manual_exam_profession_v1")
                hier_data = get_hierarchical_data(include_hidden=False)
                def _scope_matches_row(row, scope):
                    return hierarchy_row_matches_scope(row, scope, allow_shared_section_rows=True)
                matching_hier = [h for h in hier_data if _scope_matches_row(h, manual_scope)]
                facility_choices = hierarchy_ordered_unique(h.get("facility_name") for h in matching_hier)
                if facility_choices:
                    selected_manual_facility = st.selectbox("المنشأة:", facility_choices, key="manual_exam_facility_choice_v2")
                else:
                    selected_manual_facility = str(manual_scope.get("scope_facility") or "")
                # Manual registration must be filtered by the selected hierarchy scope,
                # not merely by the logged-in user's broader permission scope.
                user_scope_pred, user_scope_args = hierarchy_filter_for_trainees(manual_scope, "t")
                with db() as c:
                    facility_trainees = [dict(r) for r in c.execute(f"SELECT t.id,t.name,t.facility,t.profession,t.status FROM trainees t WHERE COALESCE(t.hidden,0)=0 AND {user_scope_pred} ORDER BY t.name COLLATE NOCASE", tuple(user_scope_args)).fetchall()]
                eligible_manual_trainees = [t for t in facility_trainees if (not selected_manual_facility or str(t.get("facility") or "").strip() == selected_manual_facility) and (not manual_profession or str(t.get("profession") or "").strip() == manual_profession)]
                manual_trainee_labels = {f"{t['name']} — {t['profession']} (#{t['id']})": t["id"] for t in eligible_manual_trainees}
                manual_roster = [{"رقم": t["id"], "اسم المتدرب": t["name"], "الوظيفة": t["profession"], "المنشأة": t["facility"], "الحالة": t["status"]} for t in eligible_manual_trainees]
                manual_roster_print = [dict(row, **{"المنشأة": workplace_last_level(row.get("المنشأة"))}) for row in manual_roster]
                manual_roster_html = pd.DataFrame(manual_roster_print, columns=["رقم", "اسم المتدرب", "الوظيفة", "المنشأة", "الحالة"]).to_html(index=False, border=1, classes="table")
                render_print_button_only(generate_general_report_html("كشف المتدربين حسب الهيكل الإداري المختار", manual_roster_html), "🖨 طباعة كشف المتدربين")
                manual_selected_label = st.selectbox("اسم المتدرب (إجباري من قاعدة البيانات):", ["-- اختر متدربًا --"] + list(manual_trainee_labels.keys()), key="manual_exam_trainee_required_v3", help="يتم اختيار الاسم من المتدربين المسجلين المطابقين للهيكل الإداري والمنشأة والمهنة فقط.")
                default_fac_str = selected_manual_facility or str(manual_scope.get("scope_facility") or (hier_data[0]["facility_name"] if hier_data else ""))
                print_st_m = get_print_settings()
                prof_manual_list = print_st_m.get("professions_list", ["أخصائي الأمراض المتوطنة", "طبيب بيطري"])
                with db() as c:
                    all_tpls_records = c.execute("SELECT id, name, exam_type, profession FROM exam_templates ORDER BY name ASC").fetchall()
                scope_tpls = []
                for row in all_tpls_records:
                    rowd = dict(row)
                    if rowd.get("profession") and rowd.get("profession") != manual_profession:
                        continue
                    scope_tpls.append(rowd)
                manual_tpl_choices = {f"{row['name']} ({row['exam_type']})": row["id"] for row in scope_tpls} if scope_tpls else {}
                manual_tpl_keys = list(manual_tpl_choices.keys()) if manual_tpl_choices else ["لا توجد نماذج اختبارات متوافقة مع الوظيفة"]
                with st.form("manual_score_form_enhanced", clear_on_submit=True):
                    m_trainee_name = st.text_input("اسم المتدرب:", value=(manual_selected_label.split(" — ")[0] if manual_selected_label != "-- اختر متدربًا --" else ""), disabled=True)
                    m_facility_name = st.text_input("وحدة الأمراض المتوطنة / جهة العمل:", value=default_fac_str, disabled=True)
                    m_profession = st.text_input("الوظيفة / التخصص:", value=manual_profession, disabled=True)
                    selected_manual_tpl_name = st.selectbox("اختر قالب/نموذج الاختبار:", manual_tpl_keys)
                    c1, c2 = st.columns(2)
                    with c1:
                        manual_score = st.number_input("الدرجة الحاصل عليها:", min_value=0, max_value=9999, value=45)
                    with c2:
                        manual_max = st.number_input("الدرجة الكلية:", min_value=1, max_value=9999, value=50)
                    manual_passed = st.radio("الحالة:", ["اجتزت بنجاح", "لم تجتز الاختبار"])
                    calc_pct = (manual_score / manual_max) * 100 if manual_max > 0 else 0
                    st.info(f"📊 النسبة المئوية المحسوبة: **{calc_pct:.1f}%**")
                    with db() as c:
                        all_questions_db = c.execute("SELECT id, question, category FROM questions WHERE active=1").fetchall()
                    selected_wrong_q_ids = []
                    if calc_pct < 100.0 and all_questions_db:
                        st.markdown("---")
                        st.markdown("#### ❌ حدد الأسئلة التي أخطأ فيها المتدرب (لضمان دقة خطط العمل وتقارير الضعف):")
                        q_options_dict = {f"سؤال ({q['id']}) - [{q['category']}] {q['question'][:50]}...": q['id'] for q in all_questions_db}
                        selected_wrong_labels = st.multiselect("اختر الأسئلة الخاطئة من القائمة:", list(q_options_dict.keys()))
                        selected_wrong_q_ids = [q_options_dict[lbl] for lbl in selected_wrong_labels]
                    if st.form_submit_button("💾 حفظ النتيجة وتسجيل تفاصيل الأخطاء بدقة", use_container_width=True):
                        if manual_selected_label == "-- اختر متدربًا --" or manual_selected_label not in manual_trainee_labels:
                            st.warning("⚠ يجب اختيار متدرب موجود من القائمة المرتبطة بالهيكل الإداري.")
                        elif not manual_tpl_choices:
                            st.warning("⚠ يرجى إنشاء نموذج اختبار متوافق مع الوظيفة أولاً.")
                        else:
                            with db() as c:
                                tpl_id_val = manual_tpl_choices.get(selected_manual_tpl_name)
                                selected_ids = [manual_trainee_labels[manual_selected_label]]

                                selected_row = c.execute("SELECT id,name,facility,profession,hidden FROM trainees WHERE id=?", (selected_ids[0],)).fetchone()
                                if not selected_row or selected_row["hidden"] or selected_row["facility"] != (selected_manual_facility or str(manual_scope.get("scope_facility") or "")) or selected_row["profession"] != manual_profession:
                                    st.error("❌ المتدرب المختار لا يطابق الهيكل الإداري أو المنشأة أو المهنة المحددة.")
                                    st.stop()
                                passed_flag = 1 if manual_passed == "اجتزت بنجاح" else 0
                                cert_codes = []
                                for selected_tid in selected_ids:
                                    c.execute("UPDATE trainees SET status='completed', assigned_template_id=?, updated_at=? WHERE id=?", (tpl_id_val, now(), selected_tid))
                                    cur_sess = c.execute("INSERT INTO exam_sessions(trainee_id,template_id,started_at,expires_at,submitted_at,status,score,max_score,percent,passed) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                                         (selected_tid, tpl_id_val, now(), now(), now(), "submitted", manual_score, manual_max, calc_pct, passed_flag))
                                    new_sid = cur_sess.lastrowid
                                    cert_code = generate_individual_certificate_code(new_sid, selected_tid, tpl_id_val)
                                    cert_codes.append(cert_code)
                                    c.execute("UPDATE exam_sessions SET certificate_id=? WHERE id=?", (cert_code, new_sid))
                                    all_bank_qs = c.execute("SELECT id, answer FROM questions WHERE active=1").fetchall()
                                    for pos, q_item in enumerate(all_bank_qs):
                                        q_id, correct_ans = q_item["id"], q_item["answer"]
                                        is_wrong = q_id in selected_wrong_q_ids
                                        selected_option = (correct_ans + 1) % 4 if is_wrong else correct_ans
                                        c.execute("INSERT INTO exam_questions(session_id, question_id, position, option_order_json, selected_option, is_correct) VALUES(?,?,?,?,?,?)",
                                                  (new_sid, q_id, pos, json.dumps([0,1,2,3]), selected_option, 0 if is_wrong else 1))
                            st.success(f"✅ تم تسجيل نتيجة {len(selected_ids)} متدرب/متدربين بنجاح. أرقام الشهادات: **{', '.join(cert_codes)}**")
                            manual_print_rows = "".join(
                                f"<tr><td>{esc(tid)}</td><td>{esc(next((t['name'] for t in facility_trainees if t['id']==tid), m_trainee_name))}</td><td>{esc(m_profession)}</td><td>{esc(workplace_last_level(m_facility_name))}</td><td>{manual_score}/{manual_max}</td><td>{calc_pct:.1f}%</td><td>{esc(manual_passed)}</td></tr>"
                                for tid in selected_ids
                            )
                            manual_print_html = f"<table class='table' style='width:100%;border-collapse:collapse' border='1'><thead><tr><th>رقم</th><th>الاسم</th><th>الوظيفة</th><th>المنشأة</th><th>الدرجة</th><th>النسبة</th><th>الحالة</th></tr></thead><tbody>{manual_print_rows}</tbody></table>"
                            render_print_button_only(generate_general_report_html("التسجيل اليدوي لنتائج الاختبارات", manual_print_html), "🖨 طباعة نتائج التسجيل اليدوي")

        if selected_manual_subtab == ":material/medical_services: التقييم الواقعي للمنشآت":
            st.markdown("#### 🏥 نموذج التقييم الواقعي للمنشآت")
            st.caption("اختر الهيكل الإداري والوظيفة أولاً، ثم قيّم عناصر الزيارة الميدانية وفق النموذج.")
            assessment_scope = hierarchy_scope_widget("الهيكل الإداري للمنشأة:", "real_assessment_hierarchy_v1")
            if assessment_scope.get("_scope_denied"):
                st.info("اختر الهيكل الإداري أولًا؛ ستظل حقول التقييم والجداول فارغة حتى يتم تحديد النطاق.")
            else:
                assessment_professions = get_print_settings().get("professions_list", ["أخصائي الأمراض المتوطنة", "طبيب بيطري"])
                assessment_profession = st.selectbox("الوظيفة / التخصص المسؤول عن التقييم:", assessment_professions, key="real_assessment_profession_v1")
                assessment_hier = get_hierarchical_data(include_hidden=False)
                assessment_matching_hier = [h for h in assessment_hier if hierarchy_row_matches_scope(h, assessment_scope, allow_shared_section_rows=True)]
                assessment_facility_choices = hierarchy_ordered_unique(h.get("facility_name") for h in assessment_matching_hier)
                assessment_facility_default = str(assessment_scope.get("scope_facility") or "")
                if assessment_facility_choices:
                    default_idx = assessment_facility_choices.index(assessment_facility_default) if assessment_facility_default in assessment_facility_choices else 0
                    assessment_facility_default = st.selectbox("المنشأة محل التقييم:", assessment_facility_choices, index=default_idx, key="real_assessment_facility_choice_v2")
                elif not assessment_facility_default and assessment_hier:
                    assessment_facility_default = str(assessment_hier[0].get("facility_name") or "")

                # Build trainee list from the selected hierarchy scope, then apply the chosen facility.
                trainee_scope = dict(assessment_scope)
                if assessment_facility_default:
                    trainee_scope["scope_facility"] = assessment_facility_default
                assessment_scope_pred, assessment_scope_args = hierarchy_filter_for_trainees(trainee_scope, "t")
                with db() as c:
                    assessment_trainees = [dict(r) for r in c.execute(
                        f"SELECT t.id,t.name,t.profession,t.facility FROM trainees t WHERE COALESCE(t.hidden,0)=0 AND {assessment_scope_pred} ORDER BY t.name COLLATE NOCASE",
                        tuple(assessment_scope_args)
                    ).fetchall()]
                # Legacy trainee records may store only part of the hierarchy path; match the selected facility as a path component.
                if assessment_facility_default:
                    facility_label = str(assessment_facility_default).strip()
                    assessment_trainees = [t for t in assessment_trainees if f" - {facility_label} - " in f" - {str(t.get('facility') or '').strip()} - "]
                trainee_labels = [f"{t['name']} — {t['profession']}" for t in assessment_trainees]
                trainee_ids_by_label = {f"{t['name']} — {t['profession']}": t['id'] for t in assessment_trainees}
                selected_trainee_labels = st.multiselect(
                    "المتدربون المسجلون بهذه المنشأة (اختياري):", trainee_labels,
                    key="real_assessment_trainees_v2",
                    help="تظهر أسماء المتدربين المرتبطين بالهيكل الإداري والمنشأة المحددين."
                )
                assessment_items = [
                    "توافر أدوات ومستلزمات الفحص",
                    "الالتزام بإجراءات جمع العينات",
                    "الالتزام بإجراءات الفحص المعملي",
                    "تطبيق قواعد مكافحة العدوى",
                    "تسجيل النتائج وحفظ السجلات",
                    "تطبيق إجراءات ضبط الجودة",
                    "توافر العاملين المدربين",
                    "تنفيذ التوصيات السابقة",
                ]
                with st.form("facility_real_assessment_form_v1", clear_on_submit=True):
                    visit_date = st.date_input("تاريخ الزيارة:", value=date.today(), key="real_assessment_date_v1")
                    st.markdown("##### تقييم عناصر الزيارة")
                    item_results = {}
                    for i, item in enumerate(assessment_items):
                        left, right = st.columns([3, 2])
                        with left:
                            st.write(item)
                        with right:
                            item_results[item] = st.selectbox("الحالة", ["مطابق", "غير مطابق", "يحتاج إلى تحسين", "لا ينطبق"], key=f"real_assess_item_{i}", label_visibility="collapsed")
                    assessment_notes = st.text_area("الملاحظات والتوصيات:", key="real_assessment_notes_v1")
                    if st.form_submit_button("💾 حفظ التقييم الواقعي للمنشأة", use_container_width=True):
                        if not assessment_facility_default.strip():
                            st.error("يرجى تحديد المنشأة من الهيكل الإداري.")
                        else:
                            with db() as c:
                                c.execute("INSERT INTO facility_real_assessments(visit_date,governorate,authority,administration,facility,profession,responsible_person,items_json,notes,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                          (visit_date.isoformat(), assessment_scope.get("scope_governorate", ""), assessment_scope.get("scope_authority", ""), assessment_scope.get("scope_administration", ""), assessment_facility_default, assessment_profession, "", json.dumps(item_results, ensure_ascii=False), assessment_notes, now()))
                            st.success("تم حفظ التقييم الواقعي للمنشأة بنجاح.")

                # Print control is intentionally below the full assessment form and prints the entered evaluation.
                selected_trainee_rows = "".join(
                    f"<tr><td>{idx}</td><td>{esc(label.split(' — ', 1)[0])}</td><td>{esc(label.split(' — ', 1)[1] if ' — ' in label else '')}</td></tr>"
                    for idx, label in enumerate(selected_trainee_labels, 1)
                )
                if not selected_trainee_rows:
                    selected_trainee_rows = "<tr><td colspan='3'>لم يتم تحديد متدربين</td></tr>"
                assessment_print_rows = "".join(
                    f"<tr><td>{esc(item)}</td><td>{esc(item_results.get(item, ''))}</td></tr>" for item in assessment_items
                )
                assessment_print_html = (
                    f"<p><b>تاريخ الزيارة:</b> {esc(visit_date.strftime('%d/%m/%Y'))}</p>"
                    f"<p><b>المنشأة:</b> {esc(assessment_facility_default)}</p>"
                    f"<p><b>الوظيفة / التخصص:</b> {esc(assessment_profession)}</p>"
                    f"<h3>المتدربون المحددون</h3>"
                    f"<table class='table' style='width:100%;border-collapse:collapse' border='1'><thead><tr><th>م</th><th>اسم المتدرب</th><th>الوظيفة</th></tr></thead><tbody>{selected_trainee_rows}</tbody></table>"
                    f"<h3>تقييم عناصر الزيارة</h3>"
                    f"<table class='table' style='width:100%;border-collapse:collapse' border='1'><thead><tr><th>عنصر التقييم</th><th>الحالة</th></tr></thead><tbody>{assessment_print_rows}</tbody></table>"
                    f"<p><b>الملاحظات والتوصيات:</b> {esc(assessment_notes)}</p>"
                )
                render_print_button_only(generate_general_report_html("نموذج التقييم الواقعي للمنشأة", assessment_print_html), "🖨 طباعة نموذج التقييم الكامل")
                with db() as c:
                    saved_assessments = c.execute(
                        "SELECT * FROM facility_real_assessments WHERE (? = 1 OR (authority = ? AND (? = '' OR administration = ?) AND (? = '' OR facility = ?))) ORDER BY id DESC LIMIT 100",
                        (1 if assessment_scope.get("scope_all") else 0,
                         str(assessment_scope.get("scope_authority") or ""),
                         str(assessment_scope.get("scope_administration") or ""), str(assessment_scope.get("scope_administration") or ""),
                         str(assessment_scope.get("scope_facility") or ""), str(assessment_scope.get("scope_facility") or ""))
                    ).fetchall()
                if saved_assessments:
                    st.markdown("#### 📋 التقييمات الواقعية المسجلة")
                    saved_assessment_view = [{"التاريخ": r["visit_date"], "المديرية / الجهة": r["authority"], "الإدارة": r["administration"], "المنشأة": r["facility"], "الوظيفة": r["profession"], "مسؤول التقييم": r["responsible_person"]} for r in saved_assessments]
                    st.dataframe(saved_assessment_view, use_container_width=True, hide_index=True)
                    assessment_print_view = [dict(row, **{"المنشأة": workplace_last_level(row.get("المنشأة"))}) for row in saved_assessment_view]
                    assess_table_html = pd.DataFrame(assessment_print_view).to_html(index=False, border=1, classes="table")
                    render_print_button_only(generate_general_report_html("التقييمات الواقعية المسجلة", assess_table_html), "🖨 طباعة التقييمات الواقعية")


    elif selected_menu == "📊 التقارير":
        st.subheader("📊 تقارير أداء وحدات الأمراض المتوطنة وتحليل النتائج (تستبعد المخفيين تلقائياً)")

        st.markdown("#### 🏥 تحديد نطاق التقارير حسب الهيكل الإداري")
        rep_scope = hierarchy_scope_widget("نطاق التقارير:", "reports_scope_v12")
        rep_scope_sql, rep_scope_args = trainee_hierarchy_scope_sql(rep_scope)
        report_professions = _cached_profession_choices(_supabase_db_url(), include_assessments=True)
        rep_profession_filter = st.selectbox("فلترة التقارير حسب الوظيفة:", ["كل الوظائف"] + report_professions, key="reports_profession_filter_v1")
        if rep_profession_filter != "كل الوظائف":
            rep_scope_sql = f"({rep_scope_sql}) AND COALESCE(t.profession,'')=?"
            rep_scope_args = list(rep_scope_args) + [rep_profession_filter]
        st.caption("جميع تقارير الاختبارات ستلتزم بالهيكل الإداري والوظيفة المحددين. اختر «كل الوظائف» لعرض جميع الوظائف داخل النطاق.")

        # Global exam-template filter: applied consistently to every exam-based report.
        _report_templates = _cached_select_dict_rows(
            _supabase_db_url(),
            "SELECT id, name FROM exam_templates ORDER BY name",
            (),
        )
        _template_labels = {
            f"{r.get('name') or 'نموذج بدون اسم'} (ID: {r.get('id')})": r.get('id')
            for r in _report_templates if r.get('id') is not None
        }
        rep_template_mode = st.radio(
            "نطاق نماذج الاختبار للتقارير:",
            ["كل النماذج", "نموذج اختبار واحد", "عدة نماذج اختبار"],
            horizontal=True, key="reports_template_mode_v1",
        )
        rep_selected_template_ids = []
        if rep_template_mode == "نموذج اختبار واحد":
            if _template_labels:
                _one_template = st.selectbox("اختر نموذج الاختبار:", list(_template_labels), key="reports_one_template_v1")
                rep_selected_template_ids = [_template_labels[_one_template]]
            else:
                st.info("لا توجد نماذج اختبارات مسجلة حالياً.")
        elif rep_template_mode == "عدة نماذج اختبار":
            if _template_labels:
                _many_templates = st.multiselect("اختر نماذج الاختبار المطلوب إدراجها:", list(_template_labels), key="reports_many_templates_v1")
                rep_selected_template_ids = [_template_labels[x] for x in _many_templates]
                if not rep_selected_template_ids:
                    st.warning("اختر نموذج اختبار واحداً على الأقل، أو غيّر النطاق إلى كل النماذج.")
            else:
                st.info("لا توجد نماذج اختبارات مسجلة حالياً.")
        rep_template_filter_active = rep_template_mode == "كل النماذج" or bool(rep_selected_template_ids)
        rep_exam_filter_sql = ""
        rep_exam_filter_args = []
        if rep_selected_template_ids:
            rep_exam_filter_sql = " AND s.template_id IN (" + ",".join("?" for _ in rep_selected_template_ids) + ")"
            rep_exam_filter_args = list(rep_selected_template_ids)
        st.caption("سيتم تطبيق اختيار نموذج الاختبار أو مجموعة النماذج على جميع تقارير الاختبارات، بما فيها التقارير الفردية والجماعية والشاملة وتقارير أداء الجهات والنتائج.")

        selected_report_subtab = st.selectbox(
            "اختر التقرير المطلوب (يتم تحميل التقرير المختار فقط):",
            [
                ":material/person: تقرير فردي (لمتدرب مع فلترة ومقارنة فترات)",
                ":material/domain: تقرير جماعي (لوحدة متوطنة مع فلترة ومقارنة فترات)",
                ":material/assignment: تقرير النتائج الشامل",
                ":material/trending_up: تقرير أداء الجهات",
                ":material/emoji_events: عرض النتائج والفلترة والأعلى تقييماً",
                ":material/medical_services: تقارير التقييم الواقعي ومقارنة الفترات"
            ],
            key="reports_subtab_selector_v1",
        )
        _last_reports_subtab = st.session_state.get("_last_reports_subtab")
        if _last_reports_subtab != selected_report_subtab:
            st.session_state.pop("_prepared_full_results_report", None)
            st.session_state.pop("_prepared_all_exam_sheets", None)
            st.session_state["_last_reports_subtab"] = selected_report_subtab


        def _report_date_ok(d1, d2):
            if d1 > d2:
                st.warning("⚠️ تاريخ البداية يجب أن يكون قبل أو مساوياً لتاريخ النهاية.")
                return False
            return True

        def _pct(v):
            try:
                return float(v or 0.0)
            except Exception:
                return 0.0

        def _status(v):
            return "اجتزت بنجاح" if v == 1 else ("لم تجتز" if v is not None else "لا توجد نتيجة")

        def _excel_download(df, label, filename, key):
            # Workbook is cached by DataFrame content; download generation no longer
            # recreates the same XLSX file on every widget interaction.
            st.download_button(
                label, data=_cached_excel_bytes(df), file_name=filename,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=key
            )

        if not rep_template_filter_active:
            st.info("يرجى اختيار نموذج اختبار واحد على الأقل لتشغيل التقارير.")
        elif selected_report_subtab == ":material/person: تقرير فردي (لمتدرب مع فلترة ومقارنة فترات)":
            if has_subtab_permission('📊 التقارير', '👤 تقرير فردي (لمتدرب مع فلترة ومقارنة فترات)'):
                st.markdown("#### 👤 التقرير الفردي للمتدرب (مع تحديد المدى الزمني ومقارنة فترتين)")
                _tr_list_sql = (
                    f"SELECT DISTINCT t.id, t.name, t.facility, t.profession FROM trainees t "
                    f"WHERE COALESCE(t.hidden,0)=0 AND {rep_scope_sql} ORDER BY t.id DESC"
                )
                tr_list_rep = _cached_select_dict_rows(_supabase_db_url(), _tr_list_sql, tuple(rep_scope_args))

                if not tr_list_rep:
                    st.info("لا توجد بيانات متدربين ظاهرة متاحة.")
                else:
                    tr_choices_rep = {
                        f"متدرب: {t['name'] or ''} - الوظيفة: {t['profession'] or ''} - "
                        f"الجهة: {t['facility'] or ''} (ID: {t['id']})": t['id']
                        for t in tr_list_rep
                    }
                    sel_tr_rep_label = st.selectbox(
                        "اختر المتدرب لاستعراض تقريره الفردي:",
                        list(tr_choices_rep.keys()), key="sel_ind_tr_rep_v7"
                    )
                    chosen_tr_id = tr_choices_rep[sel_tr_rep_label]
                    enforce_trainee_scope_or_raise(chosen_tr_id)
                    today = now_cairo().date()

                    c1, c2 = st.columns(2)
                    with c1:
                        st.markdown("##### 📅 الفترة الأولى (التقرير الأساسي)")
                        d_start_1 = st.date_input("من تاريخ الفترة الأولى", today-timedelta(days=30), key="rep_ds1_v7")
                        d_end_1 = st.date_input("إلى تاريخ الفترة الأولى", today, key="rep_de1_v7")
                    with c2:
                        st.markdown("##### 📅 الفترة الثانية (للمقارنة)")
                        d_start_2 = st.date_input("من تاريخ الفترة الثانية", today-timedelta(days=60), key="rep_ds2_v7")
                        d_end_2 = st.date_input("إلى تاريخ الفترة الثانية", today-timedelta(days=31), key="rep_de2_v7")

                    if _report_date_ok(d_start_1, d_end_1) and _report_date_ok(d_start_2, d_end_2):
                        _ind_tr_rows = _cached_select_dict_rows(
                            _supabase_db_url(),
                            "SELECT id,name,facility,profession FROM trainees WHERE id=? AND COALESCE(hidden,0)=0",
                            (chosen_tr_id,),
                        )
                        ind_tr_data = _ind_tr_rows[0] if _ind_tr_rows else None
                        q = """
                            SELECT s.id,s.score,s.max_score,s.percent,s.passed,s.submitted_at,
                                   e.name AS tpl_name,e.exam_type
                            FROM exam_sessions s
                            LEFT JOIN exam_templates e ON e.id=s.template_id
                            WHERE s.trainee_id=? AND s.status='submitted'
                              AND date(s.submitted_at)>=date(?) AND date(s.submitted_at)<=date(?)
                        """ + rep_exam_filter_sql + " ORDER BY s.id DESC LIMIT 1"
                        _s_q1_rows = _cached_select_dict_rows(
                            _supabase_db_url(), q,
                            tuple([chosen_tr_id,d_start_1.isoformat(),d_end_1.isoformat()] + rep_exam_filter_args),
                        )
                        _s_q2_rows = _cached_select_dict_rows(
                            _supabase_db_url(), q,
                            tuple([chosen_tr_id,d_start_2.isoformat(),d_end_2.isoformat()] + rep_exam_filter_args),
                        )
                        s_q1 = _s_q1_rows[0] if _s_q1_rows else None
                        s_q2 = _s_q2_rows[0] if _s_q2_rows else None

                        if ind_tr_data:
                            def _score_text(row):
                                if not row or row["score"] is None:
                                    return "لا توجد نتيجة في هذه الفترة"
                                return (
                                    f"{row['score'] or 0}/{row['max_score'] or 0} "
                                    f"({_pct(row['percent']):.1f}%) — "
                                    f"{row['tpl_name'] or 'اختبار معتمد'} "
                                    f"({row['exam_type'] or 'قبل التدريب'})"
                                )

                            p1_score = _score_text(s_q1)
                            p2_score = _score_text(s_q2)
                            p1_status = _status(s_q1["passed"] if s_q1 else None)
                            p2_status = _status(s_q2["passed"] if s_q2 else None)
                            p1_pct = _pct(s_q1["percent"] if s_q1 else 0)
                            p2_pct = _pct(s_q2["percent"] if s_q2 else 0)
                            individual_delta = p2_pct - p1_pct
                            individual_delta_text = f"{individual_delta:+.1f} نقطة مئوية (الفترة الثانية − الأولى)"

                            individual_report_html = f"""
                            <div style="font-family:'Cairo',sans-serif;direction:rtl;padding:10px;">
                                <p style="margin:4px 0 8px;text-align:center;font-size:9pt;"><b>اسم المتدرب:</b> {esc(ind_tr_data['name'] or '')}</p>
                                <p><b>الوظيفة:</b> {esc(ind_tr_data['profession'] or '')} |
                                   <b>جهة العمل:</b> {esc(workplace_last_level(ind_tr_data['facility'] or ''))}</p>
                                <table style="width:100%;border-collapse:collapse;margin-top:15px;font-size:8pt;">
                                    <tr><th style="border:1px solid #cbd5e1;padding:8px;background:#059669;color:white;">فترة المقارنة</th>
                                        <th style="border:1px solid #cbd5e1;padding:8px;background:#059669;color:white;">النتيجة والنسبة والتصنيف</th>
                                        <th style="border:1px solid #cbd5e1;padding:8px;background:#059669;color:white;">حالة الاجتياز</th></tr>
                                    <tr><td style="border:1px solid #cbd5e1;padding:8px;font-weight:bold;">الفترة الأولى ({d_start_1} إلى {d_end_1})</td>
                                        <td style="border:1px solid #cbd5e1;padding:8px;">{p1_score}</td>
                                        <td style="border:1px solid #cbd5e1;padding:8px;">{p1_status}</td></tr>
                                    <tr><td style="border:1px solid #cbd5e1;padding:8px;font-weight:bold;">الفترة الثانية ({d_start_2} إلى {d_end_2})</td>
                                        <td style="border:1px solid #cbd5e1;padding:8px;">{p2_score}</td>
                                        <td style="border:1px solid #cbd5e1;padding:8px;">{p2_status}</td></tr>
                                    <tr><td colspan="3" style="border:1px solid #059669;padding:8px;background:#ecfdf5;font-weight:900;color:#065f46;text-align:center;">الفارق بين الفترتين: {individual_delta_text}</td></tr>
                                </table>
                            </div>"""
                            st.markdown(individual_report_html, unsafe_allow_html=True)
                            st.markdown("##### 📊 الرسم البياني لمقارنة الفترتين")
                            chart_ind = pd.DataFrame({"الفترة": ["الفترة الأولى", "الفترة الثانية"], "النسبة %": [_pct(s_q1["percent"] if s_q1 else 0), _pct(s_q2["percent"] if s_q2 else 0)]}).set_index("الفترة")
                            st.bar_chart(chart_ind, use_container_width=True)
                            chart_ind_html = report_chart_html("مقارنة أداء المتدرب — الفترتان", ["الفترة الأولى", "الفترة الثانية"], [p1_pct, p2_pct], "%")
                            chart_ind_html = chart_ind_html.replace(
                                "</h3>",
                                f"</h3><p style='text-align:center;font-size:9pt;font-weight:700;margin:4px 0 10px;'><b>اسم المتدرب:</b> {esc(ind_tr_data['name'] or '')}</p>",
                                1,
                            )
                            render_print_button_only(generate_general_report_html("الرسم البياني لمقارنة أداء المتدرب", chart_ind_html), f"طباعة رسم مقارنة المتدرب {chosen_tr_id}")

                            df_ind = pd.DataFrame([{
                                "اسم المتدرب": ind_tr_data["name"] or "",
                                "الوظيفة": ind_tr_data["profession"] or "",
                                "جهة العمل": workplace_last_level(ind_tr_data["facility"] or ""),
                                "الفترة الأولى": f"{d_start_1} إلى {d_end_1}",
                                "نتيجة الفترة الأولى": p1_score,
                                "حالة الفترة الأولى": p1_status,
                                "الفترة الثانية": f"{d_start_2} إلى {d_end_2}",
                                "نتيجة الفترة الثانية": p2_score,
                                "حالة الفترة الثانية": p2_status,
                                "الفارق بين الفترتين (الثانية - الأولى)": f"{individual_delta:+.1f} نقطة مئوية"
                            }])
                            _excel_download(df_ind,"📥 تحميل التقرير الفردي (.xlsx)",f"individual_report_{chosen_tr_id}.xlsx","dl_ind_report_v7")
                            render_print_button_only(
                                generate_general_report_html("مقارنة أداء المتدرب", individual_report_html),
                                f"مقارنة فترات المتدرب {chosen_tr_id}"
                            )

        if rep_template_filter_active and selected_report_subtab == ":material/domain: تقرير جماعي (لوحدة متوطنة مع فلترة ومقارنة فترات)":
            if has_subtab_permission('📊 التقارير', '🏢 تقرير جماعي (لوحدة متوطنة مع فلترة ومقارنة فترات)'):
                st.markdown("#### 🏢 التقرير الجماعي لوحدة الأمراض المتوطنة (مقارنة فترتين)")
                _facilities_report_sql = (
                    f"SELECT DISTINCT t.facility AS facility FROM trainees t "
                    f"WHERE t.facility IS NOT NULL AND TRIM(t.facility)<>'' AND COALESCE(t.hidden,0)=0 AND {rep_scope_sql} ORDER BY t.facility"
                )
                _fac_rows_rep = _cached_select_dict_rows(_supabase_db_url(), _facilities_report_sql, tuple(rep_scope_args))
                facs_list_rep = [r.get("facility") for r in _fac_rows_rep if r.get("facility")]
                _report_hier_rows = get_hierarchical_data(include_hidden=False)
                _report_facility_order = hierarchy_ordered_unique(r.get("facility_name") for r in _report_hier_rows)
                _report_facility_set = set(facs_list_rep)
                facs_list_rep = [f for f in _report_facility_order if f in _report_facility_set] + [
                    f for f in hierarchy_ordered_unique(facs_list_rep) if f not in _report_facility_order
                ]
                if not facs_list_rep:
                    st.info("لا توجد وحدات أو جهات ظاهرة مسجلة.")
                else:
                    sel_fac_rep = st.selectbox("اختر الوحدة الصحية / جهة العمل:", facs_list_rep, key="sel_group_fac_rep_v7")
                    today = now_cairo().date()
                    g1,g2=st.columns(2)
                    with g1:
                        gf_start_1=st.date_input("من تاريخ الفترة الأولى",today-timedelta(days=30),key="gfs1_v7")
                        gf_end_1=st.date_input("إلى تاريخ الفترة الأولى",today,key="gfe1_v7")
                    with g2:
                        gf_start_2=st.date_input("من تاريخ الفترة الثانية",today-timedelta(days=60),key="gfs2_v7")
                        gf_end_2=st.date_input("إلى تاريخ الفترة الثانية",today-timedelta(days=31),key="gfe2_v7")

                    if _report_date_ok(gf_start_1,gf_end_1) and _report_date_ok(gf_start_2,gf_end_2):
                        sql="""
                            SELECT COUNT(DISTINCT t.id) AS total_tr,
                                   COUNT(s.id) AS exams,
                                   COALESCE(AVG(s.percent),0) AS avg_pct,
                                   COALESCE(SUM(CASE WHEN s.passed=1 THEN 1 ELSE 0 END),0) AS passed_cnt
                            FROM trainees t JOIN exam_sessions s ON s.trainee_id=t.id
                            WHERE s.status='submitted' AND COALESCE(t.hidden,0)=0 AND t.facility=?
                              AND {rep_scope_sql}
                              AND date(s.submitted_at)>=date(?) AND date(s.submitted_at)<=date(?)
                        """.format(rep_scope_sql=rep_scope_sql) + rep_exam_filter_sql
                        _p1_rows = _cached_select_dict_rows(
                            _supabase_db_url(), sql,
                            tuple([sel_fac_rep] + rep_scope_args + [gf_start_1.isoformat(),gf_end_1.isoformat()] + rep_exam_filter_args),
                        )
                        _p2_rows = _cached_select_dict_rows(
                            _supabase_db_url(), sql,
                            tuple([sel_fac_rep] + rep_scope_args + [gf_start_2.isoformat(),gf_end_2.isoformat()] + rep_exam_filter_args),
                        )
                        p1 = _p1_rows[0] if _p1_rows else {"total_tr": 0, "exams": 0, "avg_pct": 0, "passed_cnt": 0}
                        p2 = _p2_rows[0] if _p2_rows else {"total_tr": 0, "exams": 0, "avg_pct": 0, "passed_cnt": 0}

                        def _stat(row):
                            return (int(row["total_tr"] or 0),int(row["exams"] or 0),int(row["passed_cnt"] or 0),_pct(row["avg_pct"]))
                        a=_stat(p1); b=_stat(p2)
                        group_delta_pct = b[3] - a[3]
                        group_delta_tr = b[0] - a[0]
                        group_delta_exams = b[1] - a[1]
                        group_delta_passed = b[2] - a[2]
                        group_compare_html=f"""
                        <div style="font-family:'Cairo',sans-serif;direction:rtl;padding:10px;">
                        <h3 style="color:#047857;text-align:center;">تقرير مقارنة أداء وحدة الأمراض المتوطنة: {esc(sel_fac_rep)}</h3>
                        <table style="width:100%;border-collapse:collapse;font-size:8pt;">
                        <tr><th>الفترة</th><th>إجمالي المتدربين</th><th>الاختبارات</th><th>المجتازون</th><th>متوسط النسبة %</th></tr>
                        <tr><td>{gf_start_1} إلى {gf_end_1}</td><td>{a[0]}</td><td>{a[1]}</td><td>{a[2]}</td><td>{a[3]:.1f}%</td></tr>
                        <tr><td>{gf_start_2} إلى {gf_end_2}</td><td>{b[0]}</td><td>{b[1]}</td><td>{b[2]}</td><td>{b[3]:.1f}%</td></tr>
                        <tr><td colspan="5" style="border:1px solid #059669;padding:7px;background:#ecfdf5;font-weight:900;color:#065f46;text-align:center;">الفارق (الثانية − الأولى): المتدربون {group_delta_tr:+d} | الاختبارات {group_delta_exams:+d} | المجتازون {group_delta_passed:+d} | متوسط النسبة {group_delta_pct:+.1f} نقطة مئوية</td></tr>
                        </table></div>"""
                        st.markdown(group_compare_html,unsafe_allow_html=True)
                        st.markdown("##### 📊 الرسم البياني لمقارنة أداء الوحدة")
                        chart_group = pd.DataFrame({"الفترة": ["الفترة الأولى", "الفترة الثانية"], "متوسط النسبة %": [a[3], b[3]]}).set_index("الفترة")
                        st.bar_chart(chart_group, use_container_width=True)
                        chart_group_html = report_chart_html("الرسم البياني — مقارنة أداء الوحدة", ["الفترة الأولى", "الفترة الثانية"], [a[3], b[3]], "%")
                        render_print_button_only(generate_general_report_html("الرسم البياني لمقارنة أداء الوحدة", chart_group_html), f"طباعة رسم مقارنة الوحدة {sel_fac_rep}")
                        df_group=pd.DataFrame([
                            {"وحدة الأمراض المتوطنة":sel_fac_rep,"الفترة":f"{gf_start_1} إلى {gf_end_1}","إجمالي المتدربين":a[0],"الاختبارات":a[1],"المجتازون":a[2],"متوسط النسبة %":f"{a[3]:.1f}%"},
                            {"وحدة الأمراض المتوطنة":sel_fac_rep,"الفترة":f"{gf_start_2} إلى {gf_end_2}","إجمالي المتدربين":b[0],"الاختبارات":b[1],"المجتازون":b[2],"متوسط النسبة %":f"{b[3]:.1f}%","الفارق (الثانية - الأولى)":f"{group_delta_pct:+.1f} نقطة مئوية"}
                        ])
                        _excel_download(df_group,"📥 تحميل التقرير الجماعي للوحدة (.xlsx)",f"facility_report_{sel_fac_rep}.xlsx","dl_group_report_v7")
                        render_print_button_only(generate_general_report_html(f"مقارنة أداء وحدة الأمراض المتوطنة: {sel_fac_rep}",group_compare_html),f"مقارنة فترات وحدة {sel_fac_rep}")

        if rep_template_filter_active and selected_report_subtab == ":material/assignment: تقرير النتائج الشامل":
            if has_subtab_permission('📊 التقارير', '📋 تقرير النتائج الشامل'):
                st.markdown("#### 📋 التقرير الشامل لجميع نتائج المتدربين الظاهرين")
                with db() as c:
                    # Check schema first: the old code fetched the full report and then
                    # fetched it a second time when certificate_id existed.
                    cols=[r[1] for r in c.execute("PRAGMA table_info(exam_sessions)").fetchall()]
                    has_cert="certificate_id" in cols
                if has_cert:
                    _all_results_sql = """
                        SELECT t.id,t.name,t.profession,t.facility,s.score,s.max_score,s.percent,s.passed,
                               s.certificate_id,s.submitted_at,e.exam_type,e.name AS template_name
                        FROM trainees t
                        LEFT JOIN exam_sessions s ON s.trainee_id=t.id AND s.status='submitted'{exam_filter}
                        LEFT JOIN exam_templates e ON e.id=s.template_id
                        WHERE COALESCE(t.hidden,0)=0 AND {scope_sql}
                        ORDER BY t.id DESC,s.id DESC
                    """.format(scope_sql=rep_scope_sql, exam_filter=rep_exam_filter_sql)
                else:
                    _all_results_sql = """
                        SELECT t.id,t.name,t.profession,t.facility,s.score,s.max_score,s.percent,s.passed,
                               s.submitted_at,e.exam_type,e.name AS template_name
                        FROM trainees t
                        LEFT JOIN exam_sessions s ON s.trainee_id=t.id AND s.status='submitted'{exam_filter}
                        LEFT JOIN exam_templates e ON e.id=s.template_id
                        WHERE COALESCE(t.hidden,0)=0 AND {scope_sql}
                        ORDER BY t.id DESC,s.id DESC
                    """.format(scope_sql=rep_scope_sql, exam_filter=rep_exam_filter_sql)
                rows = _cached_select_dict_rows(_supabase_db_url(), _all_results_sql, tuple(rep_exam_filter_args + rep_scope_args))

                data=[]
                for r in rows:
                    data.append({
                        "مسلسل":r["id"],"اسم المتدرب":r["name"] or "","الوظيفة":r["profession"] or "",
                        "وحدة الأمراض المتوطنة":r["facility"] or "","تصنيف الاختبار":r["exam_type"] or "-",
                        "الدرجة":f"{r['score'] or 0}/{r['max_score'] or 0}" if r["score"] is not None else "-",
                        "النسبة المئوية %":f"{_pct(r['percent']):.1f}%" if r["percent"] is not None else "-",
                        "الحالة":_status(r["passed"]),"رقم الشهادة":(r["certificate_id"] or "-") if has_cert else "-",
                        "التاريخ":r["submitted_at"] or "-"
                    })
                df_rep=pd.DataFrame(data)
                if df_rep.empty: st.info("لا توجد بيانات متدربين ظاهرة لعرضها في التقرير.")
                else:
                    st.dataframe(df_rep,use_container_width=True,hide_index=True)
                    st.markdown("##### 📊 الرسم البياني لحالة النتائج")
                    pass_count = int(sum(1 for r in data if r["الحالة"] == "اجتزت بنجاح"))
                    fail_count = int(sum(1 for r in data if r["الحالة"] == "لم تجتز"))
                    no_result_count = int(sum(1 for r in data if r["الحالة"] == "لا توجد نتيجة"))
                    chart_all = pd.DataFrame({"الحالة": ["اجتزت بنجاح", "لم تجتز", "لا توجد نتيجة"], "العدد": [pass_count, fail_count, no_result_count]}).set_index("الحالة")
                    st.bar_chart(chart_all, use_container_width=True)
                    chart_all_html = report_chart_html("الرسم البياني — حالة النتائج", ["اجتاز بنجاح", "لم يجتز", "لا توجد نتيجة"], [pass_count, fail_count, no_result_count], "")
                    render_print_button_only(generate_general_report_html("الرسم البياني لحالة النتائج", chart_all_html), "طباعة رسم حالة النتائج")
                    _excel_download(df_rep,"📥 تحميل تقرير النتائج الشامل (.xlsx)","all_trainees_results.xlsx","dl_all_results_v7")
                    if st.button("🖨 تجهيز نسخة الطباعة الكاملة (عند الحاجة)", key="prepare_full_results_report_v1", use_container_width=True):
                        st.session_state["_prepared_full_results_report"] = True
                    if st.session_state.get("_prepared_full_results_report"):
                        df_rep_print = df_rep.copy()
                        if "وحدة الأمراض المتوطنة" in df_rep_print.columns:
                            df_rep_print["وحدة الأمراض المتوطنة"] = df_rep_print["وحدة الأمراض المتوطنة"].map(workplace_last_level)
                        table_html = df_rep_print.to_html(index=False, border=0, classes="table")
                        render_print_button_only(generate_general_report_html("تقرير نتائج المتدربين الشامل", f"<div>{table_html}</div>", include_staff_signature=False), "تقرير النتائج الشامل")
                    else:
                        st.caption("تم تأجيل تجهيز صفحة الطباعة الكبيرة لتسريع فتح التقرير؛ اضغط زر تجهيز الطباعة عند الحاجة.")

        if rep_template_filter_active and selected_report_subtab == ":material/trending_up: تقرير أداء الجهات":
            if has_subtab_permission('📊 التقارير', '📈 تقرير أداء الجهات'):
                st.markdown("#### 📈 تحليل أداء جميع الجهات والوحدات")
                _facility_perf_sql = """
                    SELECT t.facility AS facility,
                           COUNT(DISTINCT t.id) AS trainees_count,
                           COUNT(s.id) AS exams_count,
                           COALESCE(SUM(CASE WHEN s.passed=1 THEN 1 ELSE 0 END),0) AS passed_count,
                           COALESCE(AVG(s.percent),0) AS avg_pct
                    FROM trainees t
                    LEFT JOIN exam_sessions s ON s.trainee_id=t.id AND s.status='submitted'{exam_filter}
                    WHERE COALESCE(t.hidden,0)=0 AND t.facility IS NOT NULL AND TRIM(t.facility)<>'' AND {scope_sql}
                    GROUP BY t.facility ORDER BY avg_pct DESC,t.facility
                """.format(scope_sql=rep_scope_sql, exam_filter=rep_exam_filter_sql)
                rows = _cached_select_dict_rows(_supabase_db_url(), _facility_perf_sql, tuple(rep_exam_filter_args + rep_scope_args))
                df_fac=pd.DataFrame([{
                    "وحدة الأمراض المتوطنة / الجهة":r["facility"] or "",
                    "إجمالي المتدربين":int(r["trainees_count"] or 0),
                    "إجمالي الاختبارات":int(r["exams_count"] or 0),
                    "المجتازون":int(r["passed_count"] or 0),
                    "متوسط النسبة %":round(_pct(r["avg_pct"]),1)
                } for r in rows])
                if df_fac.empty: st.info("لا توجد بيانات جهات أو وحدات لتحليلها.")
                else:
                    st.dataframe(df_fac,use_container_width=True,hide_index=True)
                    st.markdown("##### 📊 الرسم البياني لمتوسط أداء الجهات")
                    chart_fac = df_fac[["وحدة الأمراض المتوطنة / الجهة", "متوسط النسبة %"]].set_index("وحدة الأمراض المتوطنة / الجهة")
                    st.bar_chart(chart_fac, use_container_width=True)
                    chart_fac_html = report_chart_html("الرسم البياني — متوسط أداء الجهات", df_fac["وحدة الأمراض المتوطنة / الجهة"].tolist(), df_fac["متوسط النسبة %"].tolist(), "%", compact=True)
                    render_print_button_only(generate_general_report_html("الرسم البياني لمتوسط أداء الجهات", chart_fac_html), "طباعة رسم أداء الجهات")
                    _excel_download(df_fac,"📥 تحميل تقرير أداء الجهات ووحدات المتوطنة (.xlsx)","facilities_performance_report.xlsx","dl_fac_report_v7")
                    df_fac_print = df_fac.copy()
                    if "وحدة الأمراض المتوطنة / الجهة" in df_fac_print.columns:
                        df_fac_print["وحدة الأمراض المتوطنة / الجهة"] = df_fac_print["وحدة الأمراض المتوطنة / الجهة"].map(workplace_last_level)
                    table_fac_html=df_fac_print.to_html(index=False,border=0,classes="table")
                    render_print_button_only(generate_general_report_html("تقرير أداء وحدات الأمراض المتوطنة والجهات",f"<div>{table_fac_html}</div>"),"تقرير أداء الجهات")

        if rep_template_filter_active and selected_report_subtab == ":material/emoji_events: عرض النتائج والفلترة والأعلى تقييماً":
            if has_subtab_permission('📊 التقارير', '🏆 عرض النتائج والفلترة والأعلى تقييماً'):
                st.markdown("#### 🏆 عرض نتائج الاختبارات مع الفلترة والطباعة الفردية والجماعية")
                _all_sessions_sql = """
                    SELECT s.id AS session_id,t.name AS trainee_name,t.facility,t.profession AS trainee_profession,
                           s.score,s.max_score,s.percent,s.passed,e.name AS template_name,e.exam_type,s.submitted_at
                    FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id
                    LEFT JOIN exam_templates e ON e.id=s.template_id
                    WHERE s.status='submitted' AND COALESCE(t.hidden,0)=0 AND {scope_sql}{exam_filter}
                    ORDER BY COALESCE(s.percent,0) DESC,s.id DESC
                """.format(scope_sql=rep_scope_sql, exam_filter=rep_exam_filter_sql)
                all_sessions_results = _cached_select_dict_rows(_supabase_db_url(), _all_sessions_sql, tuple(rep_scope_args + rep_exam_filter_args))
                if not all_sessions_results:
                    st.info("لا توجد اختبارات مكتملة أو نتائج مسجلة حتى الآن.")
                else:
                    st.markdown("##### 📊 الرسم البياني العام للنتائج")
                    chart_results_base = pd.DataFrame([{
                        "الفئة": "مجتازون",
                        "العدد": int(sum(1 for r in all_sessions_results if r["passed"] == 1))
                    }, {
                        "الفئة": "غير مجتازين",
                        "العدد": int(sum(1 for r in all_sessions_results if r["passed"] == 0))
                    }]).set_index("الفئة")
                    st.bar_chart(chart_results_base, use_container_width=True)
                    chart_results_html = report_chart_html("الرسم البياني — النتائج العامة", ["مجتازون", "غير مجتازين"], [int(sum(1 for r in all_sessions_results if r["passed"] == 1)), int(sum(1 for r in all_sessions_results if r["passed"] == 0))], "")
                    render_print_button_only(generate_general_report_html("الرسم البياني العام للنتائج", chart_results_html), "طباعة الرسم البياني العام")
                    filter_mode=st.radio("فلترة النتائج:",["عرض الكل (مرتبة تنازلياً)","فقط الأعلى تقييماً (النسبة >= 85%)","فقط المجتازين بنجاح"],horizontal=True,key="rep_filter_mode_v7")
                    filtered_sessions=[]
                    for r in all_sessions_results:
                        pct=_pct(r["percent"]); passed=(r["passed"]==1)
                        if "الأعلى تقييماً" in filter_mode and pct<85: continue
                        if "المجتازين بنجاح" in filter_mode and not passed: continue
                        filtered_sessions.append(r)
                    st.write(f"📊 عدد النتائج المعروضة بعد الفلترة: **{len(filtered_sessions)}** نتيجة.")
                    if filtered_sessions:
                        df_res=pd.DataFrame([{
                            "مسلسل":idx,
                            "رقم الاختبار":r["session_id"],"المتدرب":r["trainee_name"] or "","الوظيفة":r["trainee_profession"] or "",
                            "وحدة الأمراض المتوطنة":workplace_last_level(r["facility"] or ""),"الاختبار":f"{r['template_name'] or 'اختبار معتمد'} ({r['exam_type'] or 'قبل التدريب'})",
                            "الدرجة":f"{r['score'] or 0}/{r['max_score'] or 0}","النسبة %":f"{_pct(r['percent']):.1f}%",
                            "الحالة":_status(r["passed"]),"التاريخ":r["submitted_at"] or "-"
                        } for idx, r in enumerate(filtered_sessions, start=1)])
                        st.dataframe(df_res,use_container_width=True,hide_index=True)
                        _excel_download(df_res,"📥 تحميل النتائج المفلترة (.xlsx)","filtered_results.xlsx","dl_filtered_results_v7")

                        st.markdown("---")
                        print_choice_mode=st.radio("اختر نوع طباعة النتائج:",["طباعة نتيجة ممتحن فردي محدد (مختصر)","طباعة كشف مختصر لجميع الممتحنين الظاهرين"],horizontal=True,key="rep_print_mode_v8")
                        # Result printing is intentionally a concise summary table; it must
                        # never call generate_trainee_exam_sheet_html (which prints the exam paper).
                        if "فردي محدد" in print_choice_mode:
                            single_map={f"المتدرب: {r['trainee_name'] or ''} | النسبة: {_pct(r['percent']):.1f}% | الجهة: {r['facility'] or ''} (ID: {r['session_id']})":r["session_id"] for r in filtered_sessions}
                            sel_single=st.selectbox("اختر الممتحن لطباعة ملخص نتيجته:",list(single_map.keys()),key="rep_print_session_v8")
                            summary_row = df_res[df_res["رقم الاختبار"] == single_map[sel_single]].drop(columns=["رقم الاختبار"], errors="ignore")
                            summary_html = summary_row.to_html(index=False, border=0, classes="table")
                            render_print_button_only(
                                generate_general_report_html("ملخص نتيجة الممتحن", f"<div>{summary_html}</div>"),
                                f"طباعة ملخص نتيجة الممتحن {single_map[sel_single]}"
                            )
                        else:
                            if st.button("🖨 تجهيز كشف النتائج المختصر لجميع الممتحنين", key="prepare_all_exam_summaries_v2", use_container_width=True):
                                st.session_state["_prepared_all_exam_summaries"] = True
                            if st.session_state.get("_prepared_all_exam_summaries"):
                                summary_table_html = df_res.drop(columns=["رقم الاختبار"], errors="ignore").to_html(index=False, border=0, classes="table")
                                summary_count = len(df_res)
                                summary_intro = f"<p style='text-align:center;font-size:8pt;font-weight:700;margin:3px 0 6px;'>إجمالي النتائج المعروضة: {summary_count}</p>"
                                render_print_button_only(
                                    generate_general_report_html("كشف مختصر لنتائج جميع الممتحنين", summary_intro + f"<div>{summary_table_html}</div>", target_pages=0),
                                    "طباعة كشف النتائج المختصر لجميع الممتحنين"
                                )
                            else:
                                st.caption("سيتم تجهيز كشف النتائج المختصر عند الطلب؛ ولن تُطبع أوراق الامتحانات أو الأسئلة.")
                    else:
                        st.warning("⚠️ لا توجد نتائج تطابق شروط الفلترة المحددة.")

        if selected_report_subtab == ":material/medical_services: تقارير التقييم الواقعي ومقارنة الفترات":
            if has_subtab_permission('📊 التقارير', '🏥 تقارير التقييم الواقعي ومقارنة الفترات'):
                st.markdown("#### 🏥 حساب التقييم الواقعي للفرد أو المجموعة أو المنشأة")
                today_assess = now_cairo().date()
                scope_assess_report = hierarchy_scope_widget("نطاق التقييم الواقعي:", "real_assessment_report_scope_v1")
                profession_filter = rep_profession_filter
                _assessment_sql = "SELECT * FROM facility_real_assessments WHERE 1=1"
                _assessment_args = []
                for _scope_key, _column in (("scope_governorate", "governorate"), ("scope_authority", "authority"), ("scope_administration", "administration"), ("scope_facility", "facility")):
                    _scope_value = str(scope_assess_report.get(_scope_key) or "").strip()
                    if _scope_value:
                        _assessment_sql += f" AND COALESCE({_column},'')=?"
                        _assessment_args.append(_scope_value)
                if profession_filter != "كل الوظائف":
                    _assessment_sql += " AND COALESCE(profession,'')=?"
                    _assessment_args.append(profession_filter)
                _assessment_sql += " ORDER BY visit_date, id"
                filtered_assessments = _cached_select_dict_rows(_supabase_db_url(), _assessment_sql, tuple(_assessment_args))
                report_kind = st.radio("نوع التقرير:", ["منشأة", "فرد / مسؤول تقييم", "مجموعة منشآت"], horizontal=True, key="real_assess_report_kind_v1")
                if report_kind == "منشأة":

                    _hierarchy_order_rows = get_hierarchical_data(include_hidden=False)
                    _hierarchy_facility_order = hierarchy_ordered_unique(
                        r.get("facility_name") for r in _hierarchy_order_rows
                    )
                    _assessment_facilities = {str(r.get("facility") or "").strip() for r in filtered_assessments if str(r.get("facility") or "").strip()}
                    facility_options = [f for f in _hierarchy_facility_order if f in _assessment_facilities]
                    facility_options += [f for f in hierarchy_ordered_unique(r.get("facility", "") for r in filtered_assessments) if f not in facility_options]
                    chosen_facility = st.selectbox("اختر المنشأة:", facility_options or ["لا توجد منشآت مسجلة"], key="real_assess_report_fac_v1")
                    filtered_assessments = [r for r in filtered_assessments if r.get("facility") == chosen_facility]
                elif report_kind == "فرد / مسؤول تقييم":
                    person_options = sorted({r.get("responsible_person", "") for r in filtered_assessments if r.get("responsible_person")})
                    chosen_person = st.selectbox("اختر الفرد / مسؤول التقييم:", person_options or ["لا توجد أسماء مسجلة"], key="real_assess_report_person_v1")
                    filtered_assessments = [r for r in filtered_assessments if r.get("responsible_person") == chosen_person]
                else:
                    st.caption("سيتم تجميع التقييمات لكل المنشآت المطابقة للهيكل الإداري المختار.")
                st.markdown("##### 📅 تحديد فترة التقرير")
                ad1, ad2 = st.columns(2)
                with ad1:
                    assess_from = st.date_input("من تاريخ:", today_assess - timedelta(days=30), key="real_assess_report_from_v1")
                with ad2:
                    assess_to = st.date_input("إلى تاريخ:", today_assess, key="real_assess_report_to_v1")
                def _assessment_summary(records):
                    counts = {"مطابق": 0, "غير مطابق": 0, "يحتاج إلى تحسين": 0, "لا ينطبق": 0}
                    total = 0
                    for rec in records:
                        try: items = json.loads(rec.get("items_json") or "{}")
                        except Exception: items = {}
                        for status in items.values():
                            if status in counts: counts[status] += 1
                            if status in ("مطابق", "غير مطابق", "يحتاج إلى تحسين"): total += 1
                    score = (counts["مطابق"] / total * 100) if total else 0.0
                    return counts, total, score
                def _assessment_table_html(records, title):
                    rows_html = []
                    for rec in records:
                        try: items = json.loads(rec.get("items_json") or "{}")
                        except Exception: items = {}
                        cts = {"مطابق": 0, "غير مطابق": 0, "يحتاج إلى تحسين": 0, "لا ينطبق": 0}
                        for value in items.values():
                            if value in cts: cts[value] += 1
                        denom = cts["مطابق"] + cts["غير مطابق"] + cts["يحتاج إلى تحسين"]
                        pct = cts["مطابق"] * 100 / denom if denom else 0
                        rows_html.append(f"<tr><td>{esc(rec.get('visit_date'))}</td><td>{esc(rec.get('authority'))}</td><td>{esc(rec.get('administration'))}</td><td>{esc(rec.get('facility'))}</td><td>{esc(rec.get('profession'))}</td><td>{cts['مطابق']}</td><td>{cts['غير مطابق']}</td><td>{cts['يحتاج إلى تحسين']}</td><td>{pct:.1f}%</td><td>{esc(rec.get('responsible_person'))}</td></tr>")
                    return f"<h3>{esc(title)}</h3><table class='table' style='width:100%;border-collapse:collapse' border='1'><thead><tr><th>التاريخ</th><th>الجهة</th><th>الإدارة</th><th>المنشأة</th><th>الوظيفة</th><th>مطابق</th><th>غير مطابق</th><th>تحسين</th><th>النسبة</th><th>مسؤول التقييم</th></tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
                if assess_from > assess_to:
                    st.warning("تاريخ البداية يجب ألا يتجاوز تاريخ النهاية.")
                else:
                    period_records = [r for r in filtered_assessments if str(assess_from) <= str(r.get("visit_date") or "") <= str(assess_to)]
                    if not period_records:
                        st.info("لا توجد تقييمات واقعية في الفترة المحددة وضمن الفلاتر المختارة.")
                    else:
                        counts, denominator, score = _assessment_summary(period_records)
                        m1, m2, m3, m4 = st.columns(4)
                        m1.metric("عدد التقييمات", len(period_records))
                        m2.metric("متوسط نسبة المطابقة", f"{score:.1f}%")
                        m3.metric("عناصر مطابقة", counts["مطابق"])
                        m4.metric("عناصر غير مطابقة", counts["غير مطابق"])
                        view_html = _assessment_table_html(period_records, f"تقرير التقييم الواقعي من {assess_from} إلى {assess_to}")
                        view_rows = []
                        for rec in period_records:
                            try: items = json.loads(rec.get("items_json") or "{}")
                            except Exception: items = {}
                            cc = {"مطابق": 0, "غير مطابق": 0, "يحتاج إلى تحسين": 0, "لا ينطبق": 0}
                            for value in items.values():
                                if value in cc: cc[value] += 1
                            den = cc["مطابق"] + cc["غير مطابق"] + cc["يحتاج إلى تحسين"]
                            view_rows.append({"التاريخ":rec.get("visit_date"),"الجهة":rec.get("authority"),"الإدارة":rec.get("administration"),"المنشأة":rec.get("facility"),"الوظيفة":rec.get("profession"),"مطابق":cc["مطابق"],"غير مطابق":cc["غير مطابق"],"يحتاج إلى تحسين":cc["يحتاج إلى تحسين"],"نسبة المطابقة %":round(cc["مطابق"]*100/den,1) if den else 0,"مسؤول التقييم":rec.get("responsible_person")})
                        st.dataframe(pd.DataFrame(view_rows), use_container_width=True, hide_index=True)
                        render_print_button_only(generate_general_report_html("تقرير التقييم الواقعي", view_html), "🖨 طباعة تقرير التقييم الواقعي")
                        _excel_download(pd.DataFrame(view_rows), "📥 تحميل تقرير التقييم الواقعي Excel", "real_assessment_report.xlsx", "dl_real_assess_report_v1")
                st.markdown("---")
                st.markdown("#### 📊 مقارنة التقييم الواقعي بين فترتين")
                p1, p2 = st.columns(2)
                with p1:
                    compare_from_1 = st.date_input("بداية الفترة الأولى:", today_assess - timedelta(days=60), key="real_assess_cmp_from1_v1")
                    compare_to_1 = st.date_input("نهاية الفترة الأولى:", today_assess - timedelta(days=31), key="real_assess_cmp_to1_v1")
                with p2:
                    compare_from_2 = st.date_input("بداية الفترة الثانية:", today_assess - timedelta(days=30), key="real_assess_cmp_from2_v1")
                    compare_to_2 = st.date_input("نهاية الفترة الثانية:", today_assess, key="real_assess_cmp_to2_v1")
                if compare_from_1 > compare_to_1 or compare_from_2 > compare_to_2:
                    st.warning("يرجى التأكد من أن بداية كل فترة تسبق نهايتها.")
                else:
                    recs1 = [r for r in filtered_assessments if str(compare_from_1) <= str(r.get("visit_date") or "") <= str(compare_to_1)]
                    recs2 = [r for r in filtered_assessments if str(compare_from_2) <= str(r.get("visit_date") or "") <= str(compare_to_2)]
                    c1s, n1, score1 = _assessment_summary(recs1)
                    c2s, n2, score2 = _assessment_summary(recs2)
                    comp_df = pd.DataFrame([
                        {"المؤشر": "عدد التقييمات", "الفترة الأولى": len(recs1), "الفترة الثانية": len(recs2), "التغير": len(recs2)-len(recs1)},
                        {"المؤشر": "نسبة المطابقة %", "الفترة الأولى": round(score1,1), "الفترة الثانية": round(score2,1), "التغير": round(score2-score1,1)},
                        {"المؤشر": "عناصر مطابقة", "الفترة الأولى": c1s["مطابق"], "الفترة الثانية": c2s["مطابق"], "التغير": c2s["مطابق"]-c1s["مطابق"]},
                        {"المؤشر": "عناصر غير مطابقة", "الفترة الأولى": c1s["غير مطابق"], "الفترة الثانية": c2s["غير مطابق"], "التغير": c2s["غير مطابق"]-c1s["غير مطابق"]},
                        {"المؤشر": "يحتاج إلى تحسين", "الفترة الأولى": c1s["يحتاج إلى تحسين"], "الفترة الثانية": c2s["يحتاج إلى تحسين"], "التغير": c2s["يحتاج إلى تحسين"]-c1s["يحتاج إلى تحسين"]},
                    ])
                    st.dataframe(comp_df, use_container_width=True, hide_index=True)
                    comp_html = comp_df.to_html(index=False, border=1, classes="table")
                    render_print_button_only(generate_general_report_html("مقارنة التقييم الواقعي بين فترتين", comp_html), "🖨 طباعة مقارنة الفترتين")
                    _excel_download(comp_df, "📥 تحميل مقارنة الفترتين Excel", "real_assessment_period_comparison.xlsx", "dl_real_assess_cmp_v1")

    elif selected_menu == "📈 خطط العمل":
        st.subheader("📈 خطط العمل التدريبية ومعالجة نقاط الضعف بالأمراض المتوطنة (مع إمكانية الحذف)")
        selected_plan_subtab = st.selectbox(
            "اختر قسم خطط العمل (يتم تحميل القسم المختار فقط):",
            [":material/description: محاضر التدريب", ":material/add_circle: إنشاء وتحديث خطة عمل ذكية", ":material/assignment: استعراض وإدارة خطط العمل المسجلة", ":material/assignment: محاضر تدريب خطط العمل"],
            key="action_plans_subtab_selector_v1",
        )
        if selected_plan_subtab == ":material/add_circle: إنشاء وتحديث خطة عمل ذكية":
            st.markdown("#### 🏥 تحديد نطاق خطة العمل حسب الهيكل الإداري والوظيفة")
            plan_scope = hierarchy_scope_widget("نطاق خطة العمل:", "plan_scope_create_v1")
            plan_scope_sql, plan_scope_args = trainee_hierarchy_scope_sql(plan_scope)
            plan_professions = _cached_profession_choices(_supabase_db_url())
            plan_profession_filter = st.selectbox("الوظيفة المستهدفة في خطة العمل:", ["كل الوظائف"] + plan_professions, key="action_plan_profession_filter_create_v1")
            if plan_profession_filter != "كل الوظائف":
                plan_scope_sql = f"({plan_scope_sql}) AND COALESCE(t.profession,'')=?"
                plan_scope_args = list(plan_scope_args) + [plan_profession_filter]
            if has_subtab_permission('📈 خطط العمل', '➕ إنشاء وتحديث خطة عمل ذكية'):
                _plan_trainees_sql = f"SELECT DISTINCT t.id, t.name, t.facility, t.profession FROM trainees t WHERE COALESCE(t.hidden,0)=0 AND {plan_scope_sql} ORDER BY t.id ASC"
                all_tr_list = _cached_select_dict_rows(_supabase_db_url(), _plan_trainees_sql, tuple(plan_scope_args))
                _plan_facilities_sql = f"SELECT DISTINCT t.facility FROM trainees t WHERE t.facility IS NOT NULL AND TRIM(t.facility)<>'' AND COALESCE(t.hidden,0)=0 AND {plan_scope_sql} ORDER BY t.facility"
                all_fac_rows = _cached_select_dict_rows(_supabase_db_url(), _plan_facilities_sql, tuple(plan_scope_args))
                all_fac_list = [r.get("facility") for r in all_fac_rows if r.get("facility")]
                with st.form("create_action_plan_form", clear_on_submit=True):
                    target_category = st.radio("نطاق الخطة:", ["فرد (متدرب محدد)", "جماعة (وحدة الأمراض المتوطنة بالكامل)"], horizontal=True)
                    auto_weakness_text = ""
                    auto_steps_text = ""
                    if "فرد" in target_category:
                        if not all_tr_list:
                            st.warning("⚠ لا توجد بيانات متدربين ظاهرة مسجلة بعد.")
                            target_name = ""
                        else:
                            tr_choices = {f"{t['name']} - الوظيفة: {t['profession']} - الجهة: {t['facility']} (ID: {t['id']})": t for t in all_tr_list}
                            sel_tr_label = st.selectbox("اختر المتدرب لاستخراج نقاط ضعفه تلقائياً:", list(tr_choices.keys()))
                            chosen_tr_obj = tr_choices[sel_tr_label]
                            target_name = chosen_tr_obj['name']
                            incorrect_qs = _cached_select_dict_rows(
                                _supabase_db_url(),
                                """SELECT DISTINCT q.category
                                   FROM exam_questions eq JOIN questions q ON q.id=eq.question_id
                                   JOIN exam_sessions s ON s.id=eq.session_id
                                   WHERE s.trainee_id=? AND eq.is_correct=0""",
                                (chosen_tr_obj['id'],),
                            )
                            if incorrect_qs:
                                failed_cats = list(dict.fromkeys(str(r['category'] or 'موضوعات عامة').strip() for r in incorrect_qs if str(r['category'] or '').strip()))[:13]
                                auto_weakness_text = "\n".join(failed_cats)
                                auto_steps_text = "\n".join(f"{cat}" for cat in failed_cats)
                            else:
                                auto_weakness_text = "لم تُرصد نقاط ضعف في النتائج المتاحة."
                                auto_steps_text = ""
                    else:
                        if not all_fac_list:
                            st.warning("⚠ لا توجد وحدات أو جهات ظاهرة مسجلة بعد.")
                            target_name = ""
                        else:
                            target_name = st.selectbox("اختر وحدة الأمراض المتوطنة المستهدفة:", all_fac_list)
                            fac_incorrect = _cached_select_dict_rows(
                                _supabase_db_url(),
                                """SELECT DISTINCT q.category FROM exam_questions eq
                                   JOIN questions q ON q.id=eq.question_id
                                   JOIN exam_sessions s ON s.id=eq.session_id
                                   JOIN trainees t ON t.id=s.trainee_id
                                   WHERE t.facility=? AND t.hidden=0 AND eq.is_correct=0
                                     AND (?='كل الوظائف' OR COALESCE(t.profession,'')=?)""",
                                (target_name, plan_profession_filter, plan_profession_filter),
                            )
                            if fac_incorrect:
                                fac_cats = list(dict.fromkeys(str(r['category'] or 'موضوعات عامة').strip() for r in fac_incorrect if str(r['category'] or '').strip()))[:13]
                                auto_weakness_text = "\n".join(fac_cats)
                                auto_steps_text = "\n".join(f"{cat}" for cat in fac_cats)
                            else:
                                auto_weakness_text = "لم تُرصد نقاط ضعف متكررة في النتائج المتاحة."
                                auto_steps_text = ""
                    st.markdown("---")
                    st.markdown("#### 🎯 نقاط الضعف (تم استنتاجها وتحليلها تلقائياً):")
                    weak_areas = st.text_area("أبرز نقاط الضعف والأقسام المرصودة:", value=auto_weakness_text)
                    st.markdown("#### 🛠 الخطوات الإجرائية والبرنامج التدريبي المقترح:")
                    action_steps = st.text_area("الخطوات العلاجية:", value=auto_steps_text)
                    st.markdown("---")
                    current_online_dt = now_cairo().date()
                    st.markdown("#### 📅 تحديد الإطار الزمني للخطة (من تاريخ إلى تاريخ):")
                    col_d1, col_d2 = st.columns(2)
                    with col_d1:
                        plan_start_date = st.date_input("من تاريخ البدء:", current_online_dt)
                    with col_d2:
                        plan_end_date = st.date_input("إلى تاريخ النهاية:", current_online_dt + timedelta(days=30))
                    all_plan_templates = _cached_select_dict_rows(
                        _supabase_db_url(),
                        "SELECT * FROM exam_templates WHERE active=1 ORDER BY name ASC",
                        ())
                    applicable_plan_templates = [t for t in all_plan_templates if template_matches_scope(t, plan_scope)]
                    plan_template_options = {"بدون نموذج اختبار محدد": None}
                    for t in applicable_plan_templates:
                        plan_template_options[f"{t['name']} ({t.get('exam_type') or 'اختبار'}) — {template_scope_text(t)} | رقم {t['id']}"] = int(t['id'])
                    selected_plan_template_label = st.selectbox("نموذج الاختبار المرتبط بخطة العمل:", list(plan_template_options.keys()), key="action_plan_template_choice")
                    selected_plan_template_id = plan_template_options[selected_plan_template_label]
                    if st.form_submit_button("💾 حفظ وإنشاء خطة العمل الذكية", use_container_width=True):
                        if not target_name.strip() or not weak_areas.strip():
                            st.warning("⚠ يرجى استكمال البيانات.")
                        else:
                            with db() as c:
                                c.execute("""INSERT INTO action_plans(
                                    target_type, target_name, weakness_areas, action_steps, time_frame_type, start_date, end_date, created_at,
                                    scope_governorate, scope_authority, scope_center, scope_administration, scope_facility, scope_directorate_section, scope_administration_section, template_id, profession
                                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                          (target_category, target_name, weak_areas.strip(), action_steps.strip(), "من تاريخ إلى تاريخ",
                                           plan_start_date.isoformat(), plan_end_date.isoformat(), now(),
                                           plan_scope.get("scope_governorate", ""), plan_scope.get("scope_authority", ""), plan_scope.get("scope_center", ""),
                                           plan_scope.get("scope_administration", ""), plan_scope.get("scope_facility", ""), plan_scope.get("scope_directorate_section", ""), plan_scope.get("scope_administration_section", ""), selected_plan_template_id,
                                           "" if plan_profession_filter == "كل الوظائف" else plan_profession_filter))
                            st.success("✅ تم حفظ خطة العمل بناءً على التحليل التلقائي بنجاح!")
                            st.rerun()
        if selected_plan_subtab == ":material/assignment: استعراض وإدارة خطط العمل المسجلة":
            st.markdown("#### 🏥 فلترة خطط العمل المسجلة حسب الهيكل الإداري والوظيفة")
            plan_scope = hierarchy_scope_widget("نطاق خطط العمل المسجلة:", "plan_scope_saved_v1")
            plan_professions = _cached_profession_choices(_supabase_db_url())
            plan_profession_filter = st.selectbox("الوظيفة المستهدفة:", ["كل الوظائف"] + plan_professions, key="action_plan_profession_filter_saved_v1")
            if has_subtab_permission('📈 خطط العمل', '📋 استعراض وإدارة خطط العمل المسجلة'):
                _plan_scope_keys = ("scope_governorate", "scope_authority", "scope_center", "scope_administration", "scope_facility", "scope_directorate_section", "scope_administration_section")
                _plans_sql = "SELECT * FROM action_plans WHERE 1=1"
                _plans_args = []
                if plan_scope.get("_scope_denied") or any(str(v) == "__NO_ACCESS__" for v in plan_scope.values()):
                    plans_list = []
                elif plan_scope.get("scope_all") is True:
                    if plan_profession_filter != "كل الوظائف":
                        _plans_sql += " AND COALESCE(profession,'')=?"
                        _plans_args.append(plan_profession_filter)
                    _plans_sql += " ORDER BY id DESC"
                    plans_list = _cached_select_dict_rows(_supabase_db_url(), _plans_sql, tuple(_plans_args))
                else:
                    _chosen_scope = {k: str(plan_scope.get(k) or "").strip() for k in _plan_scope_keys if str(plan_scope.get(k) or "").strip()}
                    if not _chosen_scope:
                        plans_list = []
                    else:
                        # Keep legacy plans with no recorded hierarchy hidden, matching
                        # the original access rule, and filter before rows leave PostgreSQL.
                        _any_scope_sql = " OR ".join(f"COALESCE({k},'')<>''" for k in _plan_scope_keys)
                        _plans_sql += f" AND ({_any_scope_sql})"
                        for _scope_col, _scope_value in _chosen_scope.items():
                            _plans_sql += f" AND COALESCE({_scope_col},'')=?"
                            _plans_args.append(_scope_value)
                        if plan_profession_filter != "كل الوظائف":
                            _plans_sql += " AND COALESCE(profession,'')=?"
                            _plans_args.append(plan_profession_filter)
                        _plans_sql += " ORDER BY id DESC"
                        plans_list = _cached_select_dict_rows(_supabase_db_url(), _plans_sql, tuple(_plans_args))
                if not plans_list:
                    st.info("لا توجد خطط عمل مسجلة حتى الآن.")
                else:
                    plan_map = {f"خطة رقم ({p['id']}) - [{p['target_type']}] المستهدف: {p['target_name']} | الوظيفة: {p.get('profession') or 'كل الوظائف'} | الهيكل: {template_scope_text(dict(p))} (من {p['start_date']} إلى {p['end_date']})": p['id'] for p in plans_list}
                    sel_plan_label = st.selectbox("اختر خطة العمل للمعاينة والطباعة الذكية:", list(plan_map.keys()))
                    chosen_plan_id = plan_map[sel_plan_label]
                    # بيانات الخطة موجودة بالفعل في نتيجة القائمة المفلترة؛ أعد استخدامها
                    # بدل فتح اتصالين إضافيين بقاعدة البيانات مع كل تغيير في عناصر الصفحة.
                    p_data = next((dict(p) for p in plans_list if str(p.get("id")) == str(chosen_plan_id)), None)
                    if p_data is None:
                        st.warning("تعذر العثور على الخطة المختارة ضمن النطاق الحالي. حدّث القائمة وحاول مرة أخرى.")
                        st.stop()
                    # إتاحة مراجعة وتعديل جميع بيانات خطة العمل بعد الاستخلاص التلقائي،
                    # مع تحديث السجل الحالي فقط ودون إنشاء جداول أو تعديل هيكل قاعدة البيانات.
                    with st.expander("✏️ تعديل خطة العمل يدويًا بعد الاستخلاص التلقائي", expanded=False):
                        with st.form(f"edit_action_plan_form_{chosen_plan_id}"):
                            st.caption("يمكنك تعديل أي بند أو تفصيل أو إجراء أو تاريخ قبل إعادة المعاينة والطباعة.")
                            _edit_target_type = st.selectbox(
                                "نوع المستهدف:",
                                ["فرد (متدرب محدد)", "جماعة (وحدة الأمراض المتوطنة بالكامل)"],
                                index=0 if "فرد" in str(p_data.get("target_type") or "") else 1,
                                key=f"edit_plan_type_{chosen_plan_id}",
                            )
                            _edit_target_name = st.text_input("اسم المستهدف / الوحدة:", value=str(p_data.get("target_name") or ""), key=f"edit_plan_target_{chosen_plan_id}")
                            _edit_profession = st.text_input("الوظيفة المستهدفة:", value=str(p_data.get("profession") or ""), key=f"edit_plan_profession_{chosen_plan_id}")
                            _edit_weakness = st.text_area("نقاط الضعف والبنود المستخلصة:", value=str(p_data.get("weakness_areas") or ""), height=150, key=f"edit_plan_weakness_{chosen_plan_id}")
                            _edit_steps = st.text_area("الخطوات الإجرائية والبرنامج التدريبي:", value=str(p_data.get("action_steps") or ""), height=180, key=f"edit_plan_steps_{chosen_plan_id}")
                            _edit_date_col1, _edit_date_col2 = st.columns(2)
                            with _edit_date_col1:
                                _edit_start_date = st.text_input("تاريخ البدء:", value=str(p_data.get("start_date") or ""), key=f"edit_plan_start_{chosen_plan_id}")
                            with _edit_date_col2:
                                _edit_end_date = st.text_input("تاريخ النهاية:", value=str(p_data.get("end_date") or ""), key=f"edit_plan_end_{chosen_plan_id}")
                            _save_action_plan = st.form_submit_button("💾 حفظ التعديلات على خطة العمل", use_container_width=True)
                        if _save_action_plan:
                            if not _edit_target_name.strip():
                                st.warning("يرجى إدخال اسم المستهدف أو الوحدة.")
                            elif not _edit_weakness.strip():
                                st.warning("يرجى إدخال نقاط الضعف أو توضيح عدم وجود نقاط ضعف.")
                            elif any(v.strip() and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v.strip()) for v in (_edit_start_date, _edit_end_date)):
                                st.warning("اكتب التاريخ بالصيغة سنة-شهر-يوم، مثل 2026-11-04.")
                            elif _edit_start_date.strip() and _edit_end_date.strip() and _edit_start_date.strip() > _edit_end_date.strip():
                                st.warning("تاريخ النهاية يجب ألا يسبق تاريخ البدء.")
                            else:
                                with db() as c:
                                    c.execute(
                                        "UPDATE action_plans SET target_type=?, target_name=?, weakness_areas=?, action_steps=?, start_date=?, end_date=?, profession=? WHERE id=?",
                                        (_edit_target_type, _edit_target_name.strip(), _edit_weakness.strip(), _edit_steps.strip(),
                                         _edit_start_date.strip(), _edit_end_date.strip(), _edit_profession.strip(), chosen_plan_id),
                                    )
                                st.success("تم حفظ التعديلات اليدوية على خطة العمل.")
                                st.rerun()

                    plan_tpl_name = "بدون نموذج اختبار محدد"
                    if p_data.get("template_id"):
                        _plan_tpl_rows = _cached_select_dict_rows(
                            _supabase_db_url(),
                            "SELECT id, name, exam_type FROM exam_templates WHERE id=?",
                            (p_data["template_id"],),
                        )
                        if _plan_tpl_rows:
                            plan_tpl_row = _plan_tpl_rows[0]
                            plan_tpl_name = f"{plan_tpl_row['name']} ({plan_tpl_row['exam_type'] or 'اختبار'})"
                    _is_individual_plan = "فرد" in str(p_data.get("target_type") or "")
                    _plan_target_name = str(p_data.get("target_name") or "").strip()
                    _plan_name_line = (f"<p style=\"font-size:9pt;font-weight:700;text-align:center;margin:4px 0 8px;\"><b>اسم المتدرب:</b> {esc(_plan_target_name)}</p>" if _is_individual_plan and _plan_target_name else "")
                    _plan_target_label = ("<b>نوع النطاق:</b> جماعة (وحدة الأمراض المتوطنة بالكامل)" if _is_individual_plan else f"<b>نوع النطاق:</b> {esc(p_data['target_type'])} | <b>المستهدف:</b> {esc(p_data['target_name'])}")
                    _plan_weakness_text = str(p_data.get('weakness_areas') or '')
                    _plan_steps_text = str(p_data.get('action_steps') or '')
                    if _is_individual_plan and _plan_target_name:
                        _plan_weakness_text = _plan_weakness_text.replace(_plan_target_name, "المتدرب")
                        _plan_steps_text = _plan_steps_text.replace(_plan_target_name, "المتدرب")
                    # عرض نقاط الضعف كقائمة مختصرة، والإجراءات كخطوات مرقمة تلقائيًا.
                    _weak_lines = [re.sub(r'^\s*(?:[٠-٩]+|[0-9]+)[\s.)،:-]*', '', x).strip(' -•\t')
                                   for x in _plan_weakness_text.splitlines() if x.strip()]
                    _weak_unique = []
                    _weak_seen = set()
                    for _line in _weak_lines:
                        _sig = normalize_text(_line)
                        if _sig and _sig not in _weak_seen:
                            _weak_seen.add(_sig)
                            _weak_unique.append(_line)
                        if len(_weak_unique) >= 15:
                            break
                    _plan_weakness_text = '\n'.join(
                        f"{str(i).translate(str.maketrans('0123456789', '٠١٢٣٤٥٦٧٨٩'))}. {line}"
                        for i, line in enumerate(_weak_unique, 1)
                    )
                    _step_lines = [re.sub(r'^\s*(?:[٠-٩]+|[0-9]+)[\s.)،:-]*', '', x).strip(' -•\t')
                                   for x in _plan_steps_text.splitlines() if x.strip()]
                    _step_unique = []
                    _step_seen = set()
                    for _line in _step_lines:
                        _sig = normalize_text(_line)
                        if _sig and _sig not in _step_seen:
                            _step_seen.add(_sig)
                            _step_unique.append(_line)
                        if len(_step_unique) >= 15:
                            break
                    _plan_steps_text = '\n'.join(
                        f"{str(i).translate(str.maketrans('0123456789', '٠١٢٣٤٥٦٧٨٩'))}. {line}"
                        for i, line in enumerate(_step_unique, 1)
                    )
                    plan_detail_html = f"""
                    <div style="font-family: 'Cairo', sans-serif; direction: rtl; padding: 5px; page-break-inside: avoid; break-inside: avoid;">
                        {_plan_name_line}
                        <p style="font-size: 7.5pt; margin: 4px 0;">{_plan_target_label} | <b>الوظيفة:</b> {esc(p_data.get('profession') or 'كل الوظائف')} | <b>الهيكل الإداري:</b> {esc(template_scope_text(p_data))} | <b>نموذج الاختبار:</b> {esc(plan_tpl_name)} | <b>الفترة الزمنية:</b> من {esc(p_data['start_date'])} إلى {esc(p_data['end_date'])}</p>
                        <div style="background: #f0fdf4; border: 1px solid #059669; padding: 8px; border-radius: 6px; margin: 10px 0; page-break-inside: avoid; break-inside: avoid;">
                            <h4 style="color: #065f46; margin-top: 0; font-size: 8.5pt;">🎯 نقاط الضعف المرصودة (بناءً على التقييم الآلي):</h4>
                            <p style="white-space: pre-wrap; margin-bottom: 0; font-size: 7.5pt;">{esc(_plan_weakness_text)}</p>
                        </div>
                        <div style="background: #ffffff; border: 1px solid #cbd5e1; padding: 8px; border-radius: 6px; margin: 10px 0; page-break-inside: avoid; break-inside: avoid;">
                            <h4 style="color: #065f46; margin-top: 0; font-size: 8.5pt;">🛠 الخطوات الإجرائية والبرنامج العلاجي والتدريبي:</h4>
                            <p style="white-space: pre-wrap; margin-bottom: 0; font-size: 7.5pt;">{esc(_plan_steps_text)}</p>
                        </div>
                    </div>
                    """
                    st.markdown(plan_detail_html, unsafe_allow_html=True)
                    full_plan_print_html = generate_action_plan_report_html("خطة عمل لعلاج نقاط الضعف وتحسين الأداء", plan_detail_html, header_text=hierarchy_header_html(p_data), hierarchy_scope=p_data)
                    render_print_button_only(full_plan_print_html, f"خطة عمل رقم {chosen_plan_id}")
                    if st.button("🗑 حذف خططة العمل المحددة", use_container_width=True):
                        with db() as c:
                            c.execute("DELETE FROM action_plans WHERE id=?", (chosen_plan_id,))
                        st.success("✅ تم حذف خطة العمل بنجاح!")
                        st.rerun()

        if selected_plan_subtab == ":material/description: محاضر التدريب":
            if has_subtab_permission('📈 خطط العمل', '📄 محاضر التدريب'):
                st.markdown("#### 📄 طباعة وتعديل محضر التدريب:")

                minutes_scope = hierarchy_scope_widget("الهيكل الإداري لمحضر التدريب:", "training_minutes_scope_v1")
                all_tpls_for_minutes = _cached_select_dict_rows(
                    _supabase_db_url(), "SELECT * FROM exam_templates ORDER BY name ASC", ()
                )
                all_tpls_for_minutes = [t for t in all_tpls_for_minutes if template_matches_scope(t, minutes_scope)]
                if not all_tpls_for_minutes:
                    st.info("لا توجد نماذج اختبارات مسجلة تطابق الهيكل الإداري المحدد.")
                else:
                    minutes_tpl_map = {f"نموذج ({t['id']}) - {t['name']} [{t['exam_type']}]": t['id'] for t in all_tpls_for_minutes}
                    sel_min_tpl_label = st.selectbox("اختر نموذج الاختبار لإنشاء أو تعديل محضر التدريب الخاص به:", list(minutes_tpl_map.keys()), key="sel_min_tpl")
                    chosen_min_tpl_id = minutes_tpl_map[sel_min_tpl_label]

                    _existing_min_rows = _cached_select_dict_rows(
                        _supabase_db_url(), "SELECT * FROM training_minutes WHERE template_id=?", (chosen_min_tpl_id,)
                    )
                    existing_min = _existing_min_rows[0] if _existing_min_rows else None
                    tpl_rec = next(
                        (t for t in all_tpls_for_minutes if str(t.get("id")) == str(chosen_min_tpl_id)),
                        None,
                    )
                    tpl_dict_for_minutes = dict(tpl_rec) if tpl_rec else {}

                    # سجل مستقل للعاملين بالهيكل الوظيفي؛ لا يشترط تسجيلهم كمتدربين.
                    hierarchy_rows_minutes = get_hierarchical_data(include_hidden=False)
                    staff_scope_rows = [h for h in hierarchy_rows_minutes
                        if (not minutes_scope.get('scope_authority') or h.get('authority') == minutes_scope.get('scope_authority'))
                        and (not minutes_scope.get('scope_administration') or h.get('administration') == minutes_scope.get('scope_administration'))
                        and (not minutes_scope.get('scope_facility') or h.get('facility_name') == minutes_scope.get('scope_facility'))
                        and (not minutes_scope.get('scope_directorate_section') or h.get('directorate_section') == minutes_scope.get('scope_directorate_section'))
                        and (not minutes_scope.get('scope_administration_section') or h.get('administration_section') == minutes_scope.get('scope_administration_section'))]
                    staff_facilities = sorted({str(h.get('facility_name') or '').strip() for h in staff_scope_rows if str(h.get('facility_name') or '').strip()})
                    if staff_facilities:
                        with st.expander('👥 إدارة أفراد الهيكل الوظيفي لكشف التوقيعات (لا يشترط تسجيلهم كمتدربين)', expanded=False):
                            with st.form('functional_staff_add_form_v1', clear_on_submit=True):
                                fs_name = st.text_input('اسم العامل')
                                fs_profession = st.text_input('الوظيفة / التخصص', value=professions_display(tpl_dict_for_minutes.get('profession') or '') if tpl_dict_for_minutes.get('profession') else '')
                                fs_facility = st.selectbox('المنشأة التابعة', staff_facilities, key='functional_staff_facility_v1')
                                fs_submit = st.form_submit_button('➕ إضافة العامل للهيكل الوظيفي', use_container_width=True)
                            if fs_submit:
                                if not fs_name.strip() or not fs_profession.strip():
                                    st.warning('اكتب اسم العامل والوظيفة قبل الحفظ.')
                                else:
                                    with db() as c:
                                        c.execute('INSERT INTO functional_staff(name, profession, facility, active, created_at) VALUES(?,?,?,?,?)',
                                                  (fs_name.strip(), fs_profession.strip(), fs_facility, 1, datetime.now().isoformat(timespec='seconds')))
                                    st.success('تمت إضافة العامل إلى الهيكل الوظيفي، وسيظهر في كشف التوقيعات المطابق.')
                                    st.rerun()
                            scoped_staff = _cached_select_dict_rows(
                                _supabase_db_url(),
                                'SELECT id, name, profession, facility FROM functional_staff WHERE active=1 ORDER BY facility, name COLLATE NOCASE',
                                (),
                            )
                            scoped_staff = [r for r in scoped_staff if r['facility'] in staff_facilities]
                            if scoped_staff:
                                st.caption(f'عدد العاملين المسجلين في الهيكل الوظيفي ضمن النطاق الحالي: {len(scoped_staff)}')
                                del_choices = {f"{r['name']} — {r['profession']} — {r['facility']} (رقم {r['id']})": r['id'] for r in scoped_staff}
                                selected_staff_del = st.selectbox('حذف عامل من الهيكل الوظيفي (اختياري)', ['— بدون حذف —'] + list(del_choices), key='functional_staff_delete_choice_v1')
                                if st.button('🗑 حذف العامل المحدد', key='functional_staff_delete_btn_v1', use_container_width=True) and selected_staff_del != '— بدون حذف —':
                                    with db() as c:
                                        c.execute('UPDATE functional_staff SET active=0 WHERE id=?', (del_choices[selected_staff_del],))
                                    st.success('تم حذف العامل من قائمة الهيكل الوظيفي.')
                                    st.rerun()
                    # اجعل النطاق المختار لمحضر التدريب هو الافتراضي في حقل الطباعة، بما يشمل الأقسام.
                    _minute_scope_keys = ('scope_authority', 'scope_directorate_section', 'scope_administration', 'scope_administration_section', 'scope_facility')
                    minute_scope_parts = [str(minutes_scope.get(k) or '').strip() for k in _minute_scope_keys]
                    minute_scope_parts = [x for x in minute_scope_parts if x]
                    if not minute_scope_parts:
                        minute_scope_parts = [str(tpl_dict_for_minutes.get(k) or '').strip() for k in _minute_scope_keys]
                        minute_scope_parts = [x for x in minute_scope_parts if x]
                    default_facility_val = " - ".join(minute_scope_parts) if minute_scope_parts else "كل الهيكل الإداري"
                    # توليد بنود وأهداف محضر التدريب من موضوعات الأسئلة الفعلية المرتبطة بالنموذج المحدد؛ لا يُدرج اسم النموذج في النص.
                    profession_label = str(tpl_dict_for_minutes.get('profession') or '').strip() or 'العاملين المستهدفين'
                    default_min_text = (
                        "في إطار رفع كفاءة العاملين بوحدات الأمراض المتوطنة، عُقدت جلسة تدريبية لمراجعة "
                        "وتطبيق الموضوعات الفنية والإجرائية المرتبطة بمهام العمل، ومناقشة الإجابات الصحيحة "
                        "والأخطاء الشائعة، وتوضيح التطبيق العملي للإجراءات المعتمدة."
                    )
                    try:
                        selected_categories = json.loads(tpl_dict_for_minutes.get('categories_json') or '[]')
                        if not isinstance(selected_categories, list):
                            selected_categories = []
                    except Exception:
                        selected_categories = []
                    # هذا القسم فقط يقرأ بيانات الأسئلة المطلوبة لمحضر التدريب.
                    # نخزن القراءات القصيرة مؤقتًا، ونبطل الكاش عند حفظ/تعديل الأسئلة أو النماذج.
                    # لا نفتح اتصالًا إضافيًا هنا: نتيجة ربط البنك كانت غير مستخدمة في
                    # الاستعلامات التالية، التي تلتزم بالفعل ببنك الأسئلة العام كما كان سابقًا.
                    _bank_where_minutes = "(scope_type IS NULL OR TRIM(COALESCE(scope_type,''))='' OR scope_type='global')"
                    _bank_args_minutes = []
                    _available_category_rows_minutes = _cached_select_dict_rows(
                        _supabase_db_url(),
                        f"SELECT DISTINCT category FROM questions WHERE active=1 AND {_bank_where_minutes} ORDER BY category",
                        tuple(_bank_args_minutes),
                    )
                    _available_categories_minutes = [
                        str(r.get('category') or '') for r in _available_category_rows_minutes if r.get('category')
                    ]
                    # طابق التصنيفات دون حساسية لاختلاف المسافات/حالة الحروف،
                    # ولا توسّع النطاق إلى بنك القسم كله إذا لم تتطابق تصنيفات النموذج.
                    _available_by_norm_minutes = {normalize_text(x): x for x in _available_categories_minutes}
                    _categories_for_minutes = [
                        _available_by_norm_minutes[normalize_text(x)]
                        for x in selected_categories
                        if normalize_text(x) in _available_by_norm_minutes
                    ]
                    _categories_for_minutes = list(dict.fromkeys(_categories_for_minutes))
                    if _categories_for_minutes:
                        _cat_marks_minutes = ','.join(['?'] * len(_categories_for_minutes))
                        question_rows_minutes = _cached_select_dict_rows(
                            _supabase_db_url(),
                            f"SELECT category, question, options_json, answer FROM questions WHERE active=1 AND {_bank_where_minutes} AND category IN ({_cat_marks_minutes}) ORDER BY category, id",
                            tuple([*_bank_args_minutes, *_categories_for_minutes]),
                        )
                    else:
                        question_rows_minutes = []
                    question_topics_by_category = {}
                    # التصنيف هو عنوان البند، والتفصيل يؤخذ من أسئلة التصنيف نفسه فقط.
                    # لا نضيف معلومات أو موضوعات خارج النموذج.
                    for qr in question_rows_minutes:
                        category = str(qr.get('category') or '').strip()
                        if not category or normalize_text(category) in ('غير مصنف', 'موضوعات فنية عامة'):
                            continue
                        # التفصيل في المحضر هو نص الإجابة الصحيحة نفسها، وليس صياغة السؤال.
                        try:
                            _opts = json.loads(qr.get('options_json') or '[]')
                            _answer_index = int(qr.get('answer'))
                            qtext = str(_opts[_answer_index]).strip() if isinstance(_opts, list) and 0 <= _answer_index < len(_opts) else ''
                        except Exception:
                            qtext = ''
                        qtext = re.sub(r'\s+', ' ', qtext).strip(' ؟?؛;:.،')
                        if not qtext:
                            continue
                        bucket = question_topics_by_category.setdefault(category, [])
                        qsig = normalize_text(qtext)
                        if all(normalize_text(existing) != qsig for existing in bucket):
                            bucket.append(qtext)

                    # توحيد أسماء التصنيفات لمنع تكرار البند عند اختلاف المسافات أو الكتابة.
                    _canonical_category_topics = {}
                    for _category_name, _topic_list in question_topics_by_category.items():
                        _category_sig = re.sub(r"[\W_]+", "", normalize_text(_category_name), flags=re.UNICODE)
                        if not _category_sig:
                            continue
                        _canonical_category_topics.setdefault(_category_sig, {"name": _category_name.strip(), "topics": []})
                        for _topic in _topic_list:
                            _topic_sig = re.sub(r"[\W_]+", "", normalize_text(_topic), flags=re.UNICODE)
                            if _topic_sig and all(re.sub(r"[\W_]+", "", normalize_text(_old_topic), flags=re.UNICODE) != _topic_sig for _old_topic in _canonical_category_topics[_category_sig]["topics"]):
                                _canonical_category_topics[_category_sig]["topics"].append(_topic)
                    category_names = [entry["name"] for entry in sorted(_canonical_category_topics.values(), key=lambda entry: normalize_text(entry["name"])) if entry["name"]]
                    generated_items = []
                    generated_goals = []
                    # الحد الأقصى 12 بندًا، وكل بند يبدأ بالتصنيف ثم يأتي التفصيل تحته
                    # في سطر واحد كحد أقصى، ولا تُعامل أسطر التفصيل كبنود مستقلة.
                    for category in category_names[:12]:
                        _category_sig = re.sub(r"[\W_]+", "", normalize_text(category), flags=re.UNICODE)
                        details = _canonical_category_topics.get(_category_sig, {}).get("topics", [])
                        topic_parts = []
                        for raw_detail in details:
                            part = re.sub(r'\s+', ' ', str(raw_detail or '')).strip(' ؟?؛;:.،,-')
                            if not part:
                                continue
                            if all(normalize_text(part) != normalize_text(existing) for existing in topic_parts):
                                topic_parts.append(part)
                            # دمج عدة تفاصيل صحيحة تحت البند نفسه بدل الاكتفاء بأول إجابة.
                            if len(topic_parts) >= 5:
                                break
                        # دمج التفاصيل مباشرة بعد عنوان البند في نفس السطر.
                        inline_details = '؛ '.join(topic_parts[:5])
                        item_text = category + (f': {inline_details}' if inline_details else '')
                        generated_items.append(item_text)
                        if len(generated_goals) < 6:
                            generated_goals.append(f'تنفيذ {category} بصورة صحيحة')

                    if generated_items:
                        default_items_text = '\n\n'.join(f'{i}. {item}' for i, item in enumerate(generated_items[:12], 1))
                        default_goals_text = '\n'.join(f'{i}. {goal}' for i, goal in enumerate(generated_goals[:6], 1))
                    else:
                        default_items_text = ''
                        default_goals_text = ''
                    default_date_val = now_cairo().strftime('%Y-%m-%d')

                    cur_min_text = existing_min["minutes_text"] if existing_min and existing_min["minutes_text"] else default_min_text
                    cur_items_text = existing_min["training_items"] if existing_min and existing_min["training_items"] else default_items_text
                    cur_goals_text = existing_min["training_goals"] if existing_min and existing_min["training_goals"] else default_goals_text
                    # تحديث النصوص الآلية القديمة التي كانت فقرة واحدة طويلة بدل بنود منفصلة.
                    if existing_min and existing_min["training_items"]:
                        saved_items = str(existing_min["training_items"] or "")
                        saved_item_lines = [x for x in saved_items.splitlines() if x.strip()]
                        # تحديث النسخ الآلية الطويلة/المجمعة حتى تظهر البنود المختصرة الجديدة.
                        if (len(saved_item_lines) > 24
                                or any(line.strip().startswith('مراجعة وتطبيق:') for line in saved_item_lines)):
                            cur_items_text = default_items_text
                    if existing_min and existing_min["training_goals"]:
                        saved_goals = str(existing_min["training_goals"] or "")
                        saved_goal_lines = [x for x in saved_goals.splitlines() if x.strip()]
                        if (len(saved_goal_lines) > 12
                                or any('وفق متطلبات النموذج' in line or 'نموذج الاختبار' in line for line in saved_goal_lines)
                                or any(len(line.strip().split()) > 12 for line in saved_goal_lines)):
                            cur_goals_text = default_goals_text
                    # تحديث النصوص الافتراضية القديمة تلقائيًا فقط؛ لا نمسّ أي محتوى كتبه المستخدم يدويًا.
                    if existing_min and existing_min["training_items"] and ("التعريف بأهداف ومتطلبات نموذج الاختبار" in existing_min["training_items"] or "نموذج الاختبار (" in existing_min["training_items"] or "مراجعة دورة العمل والإجراءات القياسية" in existing_min["training_items"]):
                        cur_items_text = default_items_text
                    if existing_min and existing_min["training_goals"] and ("وفق متطلبات النموذج" in existing_min["training_goals"] or "نموذج الاختبار" in existing_min["training_goals"] or "أن يطبق المشارك دورة العمل والإجراءات القياسية" in existing_min["training_goals"]):
                        cur_goals_text = default_goals_text
                    if existing_min and existing_min["minutes_text"] and (
                        "وبناءً على نموذج الاختبار (" in existing_min["minutes_text"]
                        or "ضمن النطاق الإداري:" in existing_min["minutes_text"]
                    ):
                        cur_min_text = default_min_text
                    cur_date_val = existing_min["training_date"] if existing_min and existing_min["training_date"] else default_date_val
                    if st.session_state.get(f"training_minutes_regenerated_{chosen_min_tpl_id}"):
                        st.caption(f"آخر توليد للبنود: {st.session_state[f'training_minutes_regenerated_{chosen_min_tpl_id}']} — عدد المحاور المستخلصة حاليًا: {len(generated_items)}")

                    cur_facility_val = default_facility_val

                    # اجعل حقل الهيكل في المحضر يعكس تلقائيًا آخر مستوى اختاره المستخدم
                    # في محدد الهيكل بالأعلى، حتى لو لم يكن هذا المستوى منشأة كاملة.
                    # نطابق الاختيار مع المسارات الفعلية، ونستخدم المسار الجزئي عند اختيار مستوى أعلى.
                    _selected_scope_parts = [
                        str(minutes_scope.get(k) or '').strip()
                        for k in ('scope_authority', 'scope_directorate_section', 'scope_administration', 'scope_administration_section', 'scope_facility')
                        if str(minutes_scope.get(k) or '').strip()
                    ]
                    if _selected_scope_parts:
                        _scope_label = " - ".join(_selected_scope_parts)
                        cur_facility_val = _scope_label

                    # زر صريح لتحديث المحضر المحفوظ؛ لا نعتمد على قيمة value الافتراضية
                    # في Streamlit لأن حالة عناصر الواجهة قد تحتفظ بالنص القديم.
                    if st.button(
                        "🔄 استخلاص البنود والأهداف من أسئلة النموذج المرتبطة فقط",
                        key=f"regenerate_training_minutes_{chosen_min_tpl_id}",
                        use_container_width=True,
                    ):
                        with db() as c:
                            c.execute(
                                """INSERT INTO training_minutes(template_id, minutes_text, training_items, training_goals, training_date, facility_name, updated_at)
                                   VALUES(?,?,?,?,?,?,?)
                                   ON CONFLICT(template_id) DO UPDATE SET
                                     training_items=excluded.training_items,
                                     training_goals=excluded.training_goals,
                                     facility_name=excluded.facility_name,
                                     updated_at=excluded.updated_at""",
                                (
                                    chosen_min_tpl_id,
                                    str(existing_min["minutes_text"] or default_min_text) if existing_min else default_min_text,
                                    default_items_text,
                                    default_goals_text,
                                    str(existing_min["training_date"] or default_date_val) if existing_min else default_date_val,
                                    default_facility_val,
                                    now(),
                                ),
                            )
                        # تفريغ حالة عناصر النموذج حتى تظهر القيم التي أُعيد توليدها فورًا.
                        # امسح حالة الحقول المرتبطة بالمحضر قبل إعادة العرض، حتى لا تطغى
                        # قيم Streamlit القديمة على النصوص التي حُفظت للتو في قاعدة البيانات.
                        for _widget_key in list(st.session_state.keys()):
                            if _widget_key in (
                                f"minutes_items_{chosen_min_tpl_id}",
                                f"minutes_goals_{chosen_min_tpl_id}",
                            ) or _widget_key.startswith(f"minutes_items_{chosen_min_tpl_id}_") or _widget_key.startswith(f"minutes_goals_{chosen_min_tpl_id}_"):
                                st.session_state.pop(_widget_key, None)
                        st.session_state[f"training_minutes_regenerated_{chosen_min_tpl_id}"] = now()
                        if generated_items:
                            st.success(f"تم توليد {len(generated_items)} بندًا تدريبيًا من مضمون أسئلة النموذج وتحديث المحضر.")
                        else:
                            st.warning("لم يتم العثور على أسئلة نشطة ضمن تصنيفات النموذج المحدد؛ راجع تصنيفات النموذج وحالة الأسئلة.")
                        st.rerun()

                    hierarchy_rows_for_minutes = get_hierarchical_data(include_hidden=False)
                    hierarchy_paths_for_minutes = []
                    for hr in hierarchy_rows_for_minutes:
                        path_parts = [str(hr.get(k) or '').strip() for k in ('authority', 'directorate_section', 'administration', 'administration_section', 'facility_name') if str(hr.get(k) or '').strip()]
                        path_label = " - ".join(path_parts)
                        if path_label and path_label not in hierarchy_paths_for_minutes:
                            hierarchy_paths_for_minutes.append(path_label)
                    if not hierarchy_paths_for_minutes:
                        hierarchy_paths_for_minutes = [cur_facility_val or "كل الهيكل الإداري"]
                    if cur_facility_val not in hierarchy_paths_for_minutes and cur_facility_val != "كل الهيكل الإداري":
                        hierarchy_paths_for_minutes.insert(0, cur_facility_val)
                    facility_default_index = hierarchy_paths_for_minutes.index(cur_facility_val) if cur_facility_val in hierarchy_paths_for_minutes else 0
                    # اجعل مفتاح عنصر الهيكل مرتبطًا بالاختيار الحالي في محدد الهيكل بالأعلى.
                    # تغيير المفتاح يجبر Streamlit على اعتماد القيمة الافتراضية الجديدة بدل حالة قديمة محفوظة.
                    _scope_widget_signature = str(abs(hash(cur_facility_val or "كل الهيكل الإداري")))
                    _facility_widget_key = f"minutes_facility_hierarchy_{chosen_min_tpl_id}_{_scope_widget_signature}"
                    with st.form(f"edit_training_minutes_form_{chosen_min_tpl_id}", clear_on_submit=True):
                        st.markdown("##### ✏ مراجعة وتعديل محضر التدريب يدويًا بعد الاستخلاص:")
                        edited_facility_input = st.selectbox("الهيكل الإداري / المنشأة:", hierarchy_paths_for_minutes, index=facility_default_index, key=_facility_widget_key)
                        edited_date_input = st.text_input("تاريخ محضر التدريب:", value=cur_date_val)
                        edited_minutes_input = st.text_area("1. محضر التدريب:", value=cur_min_text, height=120)
                        edited_items_input = st.text_area("2. بنود التدريب:", value=cur_items_text, height=140, key=f"minutes_items_{chosen_min_tpl_id}")
                        edited_goals_input = st.text_area("3. الأهداف من التدريب:", value=cur_goals_text, height=140, key=f"minutes_goals_{chosen_min_tpl_id}")

                        if st.form_submit_button("💾 حفظ التعديلات على محضر التدريب", use_container_width=True):
                            with db() as c:
                                c.execute("""INSERT INTO training_minutes(template_id, minutes_text, training_items, training_goals, training_date, facility_name, updated_at) VALUES(?,?,?,?,?,?,?)
                                           ON CONFLICT(template_id) DO UPDATE SET minutes_text=excluded.minutes_text, training_items=excluded.training_items, training_goals=excluded.training_goals, training_date=excluded.training_date, facility_name=excluded.facility_name, updated_at=excluded.updated_at""",
                                          (chosen_min_tpl_id, edited_minutes_input.strip(), edited_items_input.strip(), edited_goals_input.strip(), edited_date_input.strip(), edited_facility_input.strip(), now()))
                            st.success("✅ تم حفظ وتعديل محضر التدريب بنجاح!")
                            st.rerun()

                    st.markdown("---")
                    st.markdown("##### 🖨 معاينة وطباعة محضر التدريب:")
                    print_sett_m = get_print_settings()

                    line_sp_m = print_sett_m.get('line_spacing', 1.25)


                    # طبّق نطاق المستخدم الأمني ونطاق الهيكل المختار مباشرة على مسار المنشأة
                    # المخزن للمتدرب، بدل الاعتماد على ربط صفوف الهيكل التي قد تكون مشتركة/ناقصة.
                    user_scope_pred, user_scope_args = hierarchy_filter_for_trainees(current_user_trainee_scope(), "t")
                    _minutes_scope_keys = (
                        'scope_governorate', 'scope_authority', 'scope_directorate_section',
                        'scope_center', 'scope_administration', 'scope_administration_section', 'scope_facility'
                    )
                    minutes_has_scope = any(str(minutes_scope.get(k) or '').strip() for k in _minutes_scope_keys)
                    minutes_scope_pred, minutes_scope_args = hierarchy_filter_for_trainees(minutes_scope, "t")
                    _minutes_predicates = [f"({user_scope_pred})"]
                    _minutes_args = list(user_scope_args)
                    if minutes_has_scope:
                        _minutes_predicates.append(f"({minutes_scope_pred})")
                        _minutes_args.extend(minutes_scope_args)
                    _matching_minutes_sql = (
                        "SELECT t.id, t.name, t.profession, t.facility, t.assigned_template_id FROM trainees t "
                        "WHERE COALESCE(t.hidden,0)=0 AND " + " AND ".join(_minutes_predicates) +
                        " ORDER BY t.name COLLATE NOCASE"
                    )
                    matching_minutes_trainees = _cached_select_dict_rows(
                        _supabase_db_url(), _matching_minutes_sql, tuple(_minutes_args)
                    )
                    hierarchy_rows_minutes = get_hierarchical_data(include_hidden=False)
                    matching_scope_rows = [hrow for hrow in hierarchy_rows_minutes
                        if hierarchy_row_matches_scope(hrow, minutes_scope)] if minutes_has_scope else []
                    # كشف التوقيع يتبع الهيكل الإداري المختار؛ لا يُحجب المتدرب بسبب اختلاف
                    # المسمى الوظيفي في النموذج أو تعيينه لنموذج آخر.

                    # اربط كشف التوقيعات بسجل العاملين الفعلي في الهيكل الوظيفي، بمن فيهم غير المسجلين كمتدربين.
                    functional_staff_rows = _cached_select_dict_rows(
                        _supabase_db_url(),
                        "SELECT id, name, profession, facility FROM functional_staff WHERE active=1 ORDER BY name COLLATE NOCASE",
                        (),
                    )
                    for staff_row in functional_staff_rows:
                        if not template_matches_profession(tpl_dict_for_minutes, staff_row.get('profession')):
                            continue
                        if not minutes_has_scope or any(trainee_matches_hierarchy(staff_row.get('facility'), hrow) for hrow in matching_scope_rows):
                            matching_minutes_trainees.append(staff_row)

                    # إزالة التكرار إذا كان العامل موجودًا في سجل المتدربين والهيكل الوظيفي معًا.
                    unique_minutes_people = []
                    seen_minutes_people = set()
                    for person in matching_minutes_trainees:
                        person_key = (normalize_text(person.get('name')), normalize_text(person.get('profession')), normalize_text(person.get('facility')))
                        if person_key not in seen_minutes_people:
                            seen_minutes_people.add(person_key)
                            unique_minutes_people.append(person)
                    matching_minutes_trainees = unique_minutes_people

                    final_min_t = edited_minutes_input if 'edited_minutes_input' in locals() else cur_min_text
                    final_items_t = edited_items_input if 'edited_items_input' in locals() else cur_items_text
                    # إعادة ترقيم بنود التدريب المعروضة في المحضر تلقائيًا من ١ حتى آخر بند،
                    # مع الحفاظ على نص كل بند وترتيبه، ودون تعديل المحتوى المحفوظ في قاعدة البيانات.
                    if final_items_t:
                        numbered_items = []
                        item_number = 0
                        detail_count = 0
                        for raw_item_line in final_items_t.splitlines():
                            item_line = raw_item_line.strip()
                            if not item_line:
                                continue
                            item_line = re.sub(r'^\s*(?:[٠-٩]+|[0-9]+)[\s.)、،:-]*', '', item_line).strip()
                            if not item_line:
                                continue
                            # السماح بخمسة أسطر تفاصيل تحت كل بند، دون ترقيمها كبنود مستقلة.
                            if item_line.startswith('التفصيل:'):
                                if item_number > 0 and detail_count < 5:
                                    numbered_items.append('   ' + item_line)
                                    detail_count += 1
                                continue
                            if item_number >= 12:
                                continue
                            item_number += 1
                            detail_count = 0
                            arabic_number = str(item_number).translate(str.maketrans('0123456789', '٠١٢٣٤٥٦٧٨٩'))
                            numbered_items.append(f'{arabic_number}. {item_line}')
                        final_items_t = '\n'.join(numbered_items)
                    final_goals_t = edited_goals_input if 'edited_goals_input' in locals() else cur_goals_text
                    # ترقيم الأهداف تلقائيًا مع الالتزام بحد أقصى 6 أهداف.
                    if final_goals_t:
                        numbered_goals = []
                        for goal_line in final_goals_t.splitlines():
                            goal_line = goal_line.strip()
                            if not goal_line:
                                continue
                            goal_line = re.sub(r'^\s*(?:[٠-٩]+|[0-9]+)[\s.)、،:-]*', '', goal_line).strip()
                            if goal_line and len(numbered_goals) < 6:
                                goal_number = len(numbered_goals) + 1
                                arabic_goal_number = str(goal_number).translate(str.maketrans('0123456789', '٠١٢٣٤٥٦٧٨٩'))
                                numbered_goals.append(f'{arabic_goal_number}. {goal_line}')
                        final_goals_t = '\n'.join(numbered_goals)
                    final_date_t = edited_date_input if 'edited_date_input' in locals() else cur_date_val
                    final_fac_path = edited_facility_input if 'edited_facility_input' in locals() else cur_facility_val
                    # حقل المنشأة المستهدفة يعرض آخر مستوى فقط، لا المسار الإداري كاملًا.
                    final_fac_t = str(final_fac_path or '').strip().split(' - ')[-1].strip() or 'كل الهيكل الإداري'
                    final_profession_t = professions_display(tpl_dict_for_minutes.get('profession') or '').strip()

                    days_ar = {
                        'Monday': 'الإثنين', 'Tuesday': 'الثلاثاء', 'Wednesday': 'الأربعاء',
                        'Thursday': 'الخميس', 'Friday': 'الجمعة', 'Saturday': 'السبت', 'Sunday': 'الأحد'
                    }
                    day_name_str = ""
                    try:
                        parsed_dt = datetime.strptime(final_date_t.strip(), "%Y-%m-%d")
                        eng_day = parsed_dt.strftime("%A")
                        day_name_str = days_ar.get(eng_day, "")
                    except (TypeError, ValueError):
                        pass
                
                    date_display_block = (f"<b>اليوم:</b> {day_name_str}<br>" if day_name_str else "") + f"<b>التاريخ:</b> {final_date_t}"

                    def build_minutes_signature_rows(trainee_slice, start_index):
                        """إنشاء صف توقيع لكل فرد مطابق، دون حد ثابت لعدد الصفوف."""
                        rows_html = ""
                        for offset, trainee_row in enumerate(trainee_slice):
                            row_num = start_index + offset
                            trainee_name = esc(trainee_row.get('name') or '')
                            rows_html += f"""
                            <tr>
                                <td style="border: 1px solid #059669; padding: 3px; text-align: center; font-size: 8pt; width: 12%;">{row_num}</td>
                                <td style="border: 1px solid #059669; padding: 3px; text-align: right; font-size: 8pt; width: 50%;">{trainee_name}</td>
                                <td style="border: 1px solid #059669; padding: 3px; text-align: right; font-size: 8pt; width: 38%;">&nbsp;</td>
                            </tr>
                            """
                        return rows_html

                    # تقسيم جميع الأفراد المطابقين على الكشفين (أ) و(ب)، مع إنشاء صف لكل فرد.
                    # بذلك يزيد عدد الصفوف تلقائيًا حسب عدد العاملين/المتدربين في النطاق الوظيفي المحدد.
                    signature_split_at = (len(matching_minutes_trainees) + 1) // 2
                    signatures_rows_html = build_minutes_signature_rows(matching_minutes_trainees[:signature_split_at], 1)
                    signatures_rows_b_html = build_minutes_signature_rows(matching_minutes_trainees[signature_split_at:], signature_split_at + 1)
                    if matching_minutes_trainees:
                        st.caption(f"تم العثور على {len(matching_minutes_trainees)} فردًا مطابقًا للهيكل الإداري والمهنة ونموذج الاختبار. سيظهر جميع الأفراد في كشف التوقيع تلقائيًا.")
                    else:
                        st.info("لا توجد أسماء متدربين مطابقة لنطاق هذا النموذج ومهنته؛ سيظل كشف التوقيع فارغًا ويمكن تعبئته يدويًا.")

                    side_by_side_tables_html = f"""
                    <div style="display: flex; flex-direction: row; align-items:flex-start; gap: 4mm; width: 100%; margin-top: 3mm; margin-bottom: 3mm;">
                        <div style="flex: 1;">
                            <div style="font-weight: bold; color: #047857; font-size: 8.5pt; margin-bottom: 1mm; text-align: center;">كشف توقيع المتدربين (أ)</div>
                            <table style="width: 100%; border-collapse: collapse;">
                                <thead>
                                    <tr style="background-color: #059669; color: white;">
                                        <th style="border: 1px solid #059669; padding: 5px; font-size: 8pt; text-align: center;">م</th>
                                        <th style="border: 1px solid #059669; padding: 5px; font-size: 8pt; text-align: center;">اسم المتدرب</th>
                                        <th style="border: 1px solid #059669; padding: 5px; font-size: 8pt; text-align: center;">التوقيع</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {signatures_rows_html}
                                </tbody>
                            </table>
                        </div>
                        <div style="flex: 1;">
                            <div style="font-weight: bold; color: #047857; font-size: 8.5pt; margin-bottom: 1mm; text-align: center;">كشف توقيع المتدربين (ب)</div>
                            <table style="width: 100%; border-collapse: collapse;">
                                <thead>
                                    <tr style="background-color: #059669; color: white;">
                                        <th style="border: 1px solid #059669; padding: 5px; font-size: 8pt; text-align: center;">م</th>
                                        <th style="border: 1px solid #059669; padding: 5px; font-size: 8pt; text-align: center;">اسم المتدرب</th>
                                        <th style="border: 1px solid #059669; padding: 5px; font-size: 8pt; text-align: center;">التوقيع</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {signatures_rows_b_html}
                                </tbody>
                            </table>
                        </div>
                    </div>
                    """

                    minutes_print_html = f"""
                    <!DOCTYPE html>
                    <html lang="ar" dir="rtl">
                    <head>
                    <meta charset="UTF-8">
                    <style>
                    @page {{ size: A4 landscape; margin: 10mm 8mm 18mm 8mm !important; }}
                    body {{ font-family: 'Cairo', 'Tahoma', sans-serif; background: #ffffff; color: #111827; margin: 0 !important; padding: 0 !important; direction: rtl; -webkit-print-color-adjust: exact; line-height: {line_sp_m}; }}
                    .report-wrapper {{ width: 281mm; max-width: 281mm; margin: 0 auto !important; padding: 0 !important; position: relative; box-sizing: border-box; }}
                    .print-admin-header {{ display:flex; flex-direction:row; align-items:flex-start; justify-content:space-between; gap:5mm; width:100%; margin:0; padding:0; border:0; box-sizing:border-box; direction:ltr; }}
                    .print-admin-logos {{ display:flex; flex:0 0 auto; flex-direction:row; align-items:flex-start; justify-content:flex-start; gap:2mm; min-width:16mm; }}
                    .print-admin-hierarchy {{ flex:1; text-align:right; font-size:6.5pt; font-weight:700; line-height:1.25; color:#1f2937; }}
                    .print-hierarchy-line {{ margin:0 0 0.5mm 0; }} .print-hierarchy-label {{ color:#475569; font-weight:900; }} .print-target-line {{ box-sizing:border-box; width:50%; margin:1.5mm auto 0 auto; padding:1.2mm 2mm; border:1px solid #065f46; border-radius:1.5mm; text-align:center; color:#065f46; font-size:8.5pt; font-weight:900; }}
                    h2 {{ text-align: center; color: #047857; font-size: 14pt; margin: 0 0 2mm 0 !important; }}
                    .meta-info {{ display: flex; flex-direction: row; direction: ltr; justify-content: space-between; align-items: center; font-size: 9.5pt; font-weight: bold; color: #065f46; background: #f0fdf4; border: 1px solid #059669; padding: 2.5mm 5mm; border-radius: 4px; margin-bottom: 3mm; }}
                    .meta-info .meta-entity {{ direction: rtl; text-align: left; width: 50%; box-sizing: border-box; }}
                    .meta-info .meta-date {{ direction: rtl; text-align: right; width: 50%; box-sizing: border-box; }}
                    .section-box {{ background: #f8fafc; border: 1px solid #059669; padding: 4mm; border-radius: 5px; font-size: 10pt; white-space: pre-wrap; line-height: 1.5; margin-bottom: 3mm; }}
                    .section-title {{ font-weight: bold; color: #047857; font-size: 11pt; margin-bottom: 1mm; border-bottom: 1px dashed #059669; padding-bottom: 1mm; }}
                    </style>
                    </head>
                    <body>
                    <div class="report-wrapper">
                        {hierarchy_header_html(st.session_state.get("_last_hierarchy_scope", {}))}
                        <h2>محضر تدريب</h2>
                        <div class="meta-info">
                            <div class="meta-entity">الجهة المستهدفة: {esc(final_fac_t)}<br><b>وظيفة المتدرب:</b> {esc(final_profession_t or 'غير محددة')}</div>
                            <div class="meta-date">{date_display_block}</div>
                        </div>
                    
                        <div class="section-title">1. محضر التدريب</div>
                        <div class="section-box">{esc(final_min_t)}</div>

                        <div class="section-title">2. بنود التدريب</div>
                        <div class="section-box">{esc(final_items_t)}</div>

                        <div class="section-title">3. الأهداف من التدريب</div>
                        <div class="section-box">{esc(final_goals_t)}</div>

                        {side_by_side_tables_html}
                    </div>
                    </body>
                    </html>
                    """
                    render_print_button_only(minutes_print_html, f"محضر تدريب نموذج رقم {chosen_min_tpl_id}")


        if selected_plan_subtab == ":material/assignment: محاضر تدريب خطط العمل":
            st.markdown("#### 📋 محاضر تدريب خطط العمل")
            st.caption("قسم مستقل لمحاضر التدريب المستخلصة من خطط العمل فقط؛ يمكنك تعديل نص المحضر والتاريخ والجهة والبنود والأهداف يدويًا قبل الحفظ والطباعة، ولا يغيّر محاضر التدريب المعتمدة على أسئلة نماذج الاختبار.")
            # تهيئة النطاق قبل فحص الصلاحية لتجنب UnboundLocalError في أي مسار تشغيل.
            plan_minutes_scope = {}
            if has_subtab_permission('📈 خطط العمل', '📄 محاضر التدريب'):
                plan_minutes_scope = hierarchy_scope_widget("الهيكل الإداري لمحضر خطة العمل:", "plan_minutes_scope_v1") or {}
                plan_minutes_templates = _cached_select_dict_rows(
                    _supabase_db_url(), "SELECT * FROM exam_templates ORDER BY name ASC", ())
                plan_minutes_templates = [t for t in plan_minutes_templates if template_matches_scope(t, plan_minutes_scope)]
                if not plan_minutes_templates:
                    st.info("لا توجد نماذج تطابق الهيكل الإداري المحدد.")
                else:
                    plan_minutes_map = {f"نموذج ({t['id']}) - {t['name']} [{t.get('exam_type') or ''}]": t for t in plan_minutes_templates}
                    plan_minutes_label = st.selectbox("النموذج المرتبط بمحضر خطة العمل:", list(plan_minutes_map.keys()), key="plan_minutes_template_v1")
                    plan_minutes_tpl = plan_minutes_map[plan_minutes_label]
                    plan_minutes_tpl_id = int(plan_minutes_tpl['id'])
                    _saved_plan_minutes_rows = _cached_select_dict_rows(
                        _supabase_db_url(), "SELECT * FROM training_plan_minutes WHERE template_id=?", (plan_minutes_tpl_id,)
                    )
                    saved_plan_minutes = _saved_plan_minutes_rows[0] if _saved_plan_minutes_rows else None
                    _plan_minutes_sql = """SELECT id, target_type, target_name, weakness_areas, action_steps,
                        scope_authority, scope_directorate_section, scope_administration,
                        scope_administration_section, scope_facility, template_id, created_at
                        FROM action_plans WHERE template_id=? ORDER BY id DESC"""
                    plan_rows = _cached_select_dict_rows(_supabase_db_url(), _plan_minutes_sql, (plan_minutes_tpl_id,))
                    scope_keys = ('scope_authority','scope_directorate_section','scope_administration','scope_administration_section','scope_facility')
                    matched_plan_rows = []
                    for pr in plan_rows:
                        # لا نخلط خطة غير مرتبطة بنموذج أو مرتبطة بنموذج آخر.
                        try:
                            _linked_template_id = int(pr.get('template_id')) if pr.get('template_id') not in (None, '') else None
                        except (TypeError, ValueError):
                            _linked_template_id = None
                        if _linked_template_id != plan_minutes_tpl_id:
                            continue
                        # كل مستوى محدد في فلتر المحضر يجب أن يطابق الخطة نفسها.
                        if all(
                            not str(plan_minutes_scope.get(k) or '').strip()
                            or str(pr.get(k) or '').strip() == str(plan_minutes_scope.get(k) or '').strip()
                            for k in scope_keys
                        ):
                            matched_plan_rows.append(pr)
                    # مصدر بنود محضر خطة العمل هو تصنيفات الأسئلة المرتبطة بالنموذج؛
                    # التفصيل هو نص الإجابة الصحيحة، ولا تُستخدم نقاط الضعف كعناوين بديلة.
                    try:
                        _pm_categories = json.loads(plan_minutes_tpl.get('categories_json') or '[]')
                        if not isinstance(_pm_categories, list):
                            _pm_categories = []
                    except Exception:
                        _pm_categories = []
                    _pm_question_rows = []
                    with db() as c:
                        _pm_bank_type, _pm_bank_ids = template_question_bank_binding(c, plan_minutes_tpl)
                    if _pm_categories:
                        _pm_bank_where = "(scope_type IS NULL OR TRIM(scope_type)='' OR scope_type='global')"
                        _pm_bank_args = []
                        _pm_available_rows = _cached_select_dict_rows(
                            _supabase_db_url(),
                            f"SELECT DISTINCT category FROM questions WHERE active=1 AND {_pm_bank_where} ORDER BY category",
                            tuple(_pm_bank_args))
                        _pm_available = [str(r.get("category") or "") for r in _pm_available_rows if r.get("category")]
                        _pm_by_norm = {normalize_text(x): x for x in _pm_available}
                        _pm_resolved = list(dict.fromkeys(_pm_by_norm[normalize_text(x)] for x in _pm_categories if normalize_text(x) in _pm_by_norm))
                        if _pm_resolved:
                            _pm_cat_marks = ','.join(['?'] * len(_pm_resolved))
                            _pm_question_rows = _cached_select_dict_rows(
                                _supabase_db_url(),
                                f"SELECT category, options_json, answer FROM questions WHERE active=1 AND {_pm_bank_where} AND category IN ({_pm_cat_marks}) ORDER BY category, id",
                                tuple([*_pm_bank_args, *_pm_resolved]))
                    if st.button("🔄 استخلاص بنود وأهداف من خطط العمل المطابقة", key=f"build_plan_minutes_{plan_minutes_tpl_id}", use_container_width=True):
                        generated_plan_items = []
                        generated_plan_goals = []
                        seen_plan_items = set()
                        seen_plan_goals = set()

                        def _plan_lines(value):
                            output = []
                            local_seen = set()
                            for raw_line in re.split(r"[\n\r;؛•]+", str(value or "")):
                                line = re.sub(r"^\s*(?:[-*•]|[٠-٩0-9]+[.)،:-])\s*", "", raw_line).strip()
                                line = re.sub(r"\s+", " ", line).strip(" ؛،,.:-")
                                signature = re.sub(r"[\W_]+", "", normalize_text(line), flags=re.UNICODE)
                                if len(line.split()) >= 2 and signature and signature not in local_seen:
                                    output.append(line)
                                    local_seen.add(signature)
                            return output

                        def _plan_signature(value):
                            return re.sub(r"[\W_]+", "", normalize_text(value), flags=re.UNICODE)

                        # كل تصنيف يظهر كبند واحد مرقّم، والإجابة الصحيحة تظهر
                        # كسطر تفصيل غير مرقّم تحته.
                        _pm_topics = {}
                        for _pm_q in _pm_question_rows:
                            _pm_cat = str(_pm_q.get('category') or '').strip()
                            if not _pm_cat or normalize_text(_pm_cat) in ('غير مصنف', 'موضوعات فنية عامة'):
                                continue
                            try:
                                _pm_opts = json.loads(_pm_q.get('options_json') or '[]')
                                _pm_ans = int(_pm_q.get('answer'))
                                _pm_detail = str(_pm_opts[_pm_ans]).strip() if isinstance(_pm_opts, list) and 0 <= _pm_ans < len(_pm_opts) else ''
                            except Exception:
                                _pm_detail = ''
                            if _pm_detail:
                                _bucket = _pm_topics.setdefault(_pm_cat, [])
                                if all(normalize_text(_pm_detail) != normalize_text(x) for x in _bucket):
                                    _bucket.append(_pm_detail)
                        for _pm_cat in sorted(_pm_topics, key=normalize_text):
                            # دمج حتى خمسة تفاصيل فريدة لكل بند تدريبي من الإجابات الصحيحة.
                            _details = _pm_topics[_pm_cat][:5]
                            _inline_details = []
                            for _detail in _details:
                                _detail = re.sub(r'\s+', ' ', str(_detail or '')).strip()
                                if len(_detail) > 230:
                                    _detail = _detail[:227].rsplit(' ', 1)[0].rstrip(' ؛،,.:-') + '…'
                                if _detail:
                                    _inline_details.append(_detail)
                            # يظهر عنوان البند وتفاصيله متصلين في سطر واحد.
                            generated_plan_items.append(_pm_cat + (': ' + '؛ '.join(_inline_details) if _inline_details else ''))
                            generated_plan_goals.append(f'معالجة {_pm_cat} بالإجراء المناسب')
                            if len(generated_plan_items) >= 12:
                                break

                        if not matched_plan_rows:
                            st.warning("لا توجد خطط عمل مرتبطة بالنموذج المحدد ومطابقة للهيكل الإداري. راجع ربط النموذج داخل خطة العمل.")
                        elif not generated_plan_items and not generated_plan_goals:
                            st.warning("الخطط المرتبطة لا تحتوي نقاط ضعف أو خطوات تنفيذ قابلة للاستخلاص.")
                        else:
                            items = "\n\n".join(
                                f"{i}. {item}" for i, item in enumerate(generated_plan_items[:12], 1)
                            )
                            goals = "\n".join(
                                f"{i}. {goal}" for i, goal in enumerate(generated_plan_goals[:12], 1)
                            )
                            scope_parts = [str(plan_minutes_scope.get(k) or '').strip() for k in scope_keys if str(plan_minutes_scope.get(k) or '').strip()]
                            facility_name = " - ".join(scope_parts) or "كل الهيكل الإداري"
                            old = dict(saved_plan_minutes) if saved_plan_minutes else {}
                            with db() as c:
                                c.execute("""INSERT INTO training_plan_minutes(template_id, minutes_text, training_items, training_goals, training_date, facility_name, updated_at)
                                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(template_id) DO UPDATE SET training_items=excluded.training_items,
                                    training_goals=excluded.training_goals, facility_name=excluded.facility_name, updated_at=excluded.updated_at""",
                                    (plan_minutes_tpl_id, old.get('minutes_text','محضر تدريب قائم على خطط العمل'), items, goals,
                                     old.get('training_date', date.today().isoformat()), facility_name, now()))
                            st.success(f"تم توليد {len(generated_plan_items)} بندًا و{len(generated_plan_goals)} هدفًا من {len(matched_plan_rows)} خطة مرتبطة بالنموذج المحدد، بعد إزالة التكرار.")
                            for _widget_key in (f"plan_minutes_items_{plan_minutes_tpl_id}", f"plan_minutes_goals_{plan_minutes_tpl_id}"):
                                st.session_state.pop(_widget_key, None)
                            st.rerun()
                    _saved_plan_minutes_rows = _cached_select_dict_rows(
                        _supabase_db_url(), "SELECT * FROM training_plan_minutes WHERE template_id=?", (plan_minutes_tpl_id,)
                    )
                    saved_plan_minutes = _saved_plan_minutes_rows[0] if _saved_plan_minutes_rows else None
                    pm = dict(saved_plan_minutes) if saved_plan_minutes else {}
                    with st.form(f"edit_plan_minutes_{plan_minutes_tpl_id}"):
                        pm_text = st.text_area("محضر التدريب:", value=pm.get('minutes_text') or 'محضر تدريب قائم على خطط العمل', height=100)
                        pm_date = st.text_input("تاريخ المحضر:", value=pm.get('training_date') or date.today().isoformat())
                        pm_facility = st.text_input("الهيكل الإداري المستهدف:", value=pm.get('facility_name') or " - ".join(str(plan_minutes_scope.get(k) or '').strip() for k in scope_keys if str(plan_minutes_scope.get(k) or '').strip()))
                        pm_items = st.text_area("بنود التدريب المستخلصة من خطط العمل:", value=pm.get('training_items') or '', height=160)
                        pm_goals = st.text_area("الأهداف التفصيلية:", value=pm.get('training_goals') or '', height=160)
                        pm_save = st.form_submit_button("💾 حفظ محضر تدريب خطط العمل", use_container_width=True)
                    if pm_save:
                        with db() as c:
                            c.execute("""INSERT INTO training_plan_minutes(template_id, minutes_text, training_items, training_goals, training_date, facility_name, updated_at)
                                VALUES(?,?,?,?,?,?,?) ON CONFLICT(template_id) DO UPDATE SET minutes_text=excluded.minutes_text,
                                training_items=excluded.training_items, training_goals=excluded.training_goals, training_date=excluded.training_date,
                                facility_name=excluded.facility_name, updated_at=excluded.updated_at""",
                                (plan_minutes_tpl_id, pm_text.strip(), pm_items.strip(), pm_goals.strip(), pm_date.strip(), pm_facility.strip(), now()))
                        st.success("تم حفظ محضر تدريب خطط العمل بصورة مستقلة.")
                        st.rerun()
                    # اجعل المستهدف في الطباعة اسم الفرد فقط إذا كانت الخطة فردية؛ أما خطة الجماعة
                    # فيظهر آخر مستوى إداري محدد فقط دون تكرار المسار الكامل.
                    _plan_target_person = ""
                    for _pr in matched_plan_rows:
                        if "فرد" in str(_pr.get("target_type") or ""):
                            _plan_target_person = str(_pr.get("target_name") or "").strip()
                            if _plan_target_person:
                                break
                    if _plan_target_person:
                        plan_target_display = _plan_target_person
                    else:
                        _pm_scope_text = str(pm.get('facility_name') or '').strip()
                        if not _pm_scope_text:
                            _pm_scope_text = " - ".join(str(plan_minutes_scope.get(k) or '').strip() for k in scope_keys if str(plan_minutes_scope.get(k) or '').strip())
                        plan_target_display = _pm_scope_text.split(' - ')[-1].strip() if _pm_scope_text else 'كل الهيكل الإداري'

                    # بناء كشف التوقيعات بنفس منطق وتنسيق محاضر التدريب الأساسية.
                    plan_minutes_people = []
                    _plan_hierarchy_rows = get_hierarchical_data(include_hidden=False)
                    _plan_scope_keys = ('scope_authority','scope_directorate_section','scope_administration','scope_administration_section','scope_facility')
                    _plan_scope_active = any(str(plan_minutes_scope.get(k) or '').strip() for k in _plan_scope_keys)
                    _plan_profession = str(plan_minutes_tpl.get('profession') or '').strip()
                    _plan_trainees = _cached_select_dict_rows(
                        _supabase_db_url(),
                        "SELECT id, name, profession, facility, assigned_template_id FROM trainees WHERE COALESCE(hidden,0)=0 ORDER BY name COLLATE NOCASE",
                        (),
                    )
                    _plan_staff = _cached_select_dict_rows(
                        _supabase_db_url(),
                        "SELECT id, name, profession, facility FROM functional_staff WHERE active=1 ORDER BY name COLLATE NOCASE",
                        (),
                    )
                    _plan_scope_map = {
                        'scope_authority': 'authority',
                        'scope_directorate_section': 'directorate_section',
                        'scope_administration': 'administration',
                        'scope_administration_section': 'administration_section',
                        'scope_facility': 'facility_name',
                    }
                    _matching_hrows = [h for h in _plan_hierarchy_rows
                        if hierarchy_row_matches_scope(h, plan_minutes_scope)] if _plan_scope_active else []
                    # في كشف توقيع خطة العمل، معيار السحب هو الهيكل الإداري المختار؛
                    # لا نقصر القائمة على المهنة المحفوظة في نموذج الاختبار.
                    for _person in _plan_trainees + _plan_staff:
                        if _plan_scope_active and not any(trainee_matches_hierarchy(_person.get('facility'), h) for h in _matching_hrows):
                            # المسارات القديمة قد لا تتطابق مع صف الهيكل حرفيًا؛ افحص
                            # كل مكونات النطاق المختار مباشرة كحل احتياطي.
                            _person_path = ' - ' + str(_person.get('facility') or '').strip() + ' - '
                            _scope_labels = [str(plan_minutes_scope.get(k) or '').strip() for k in _plan_scope_keys if str(plan_minutes_scope.get(k) or '').strip()]
                            if not _scope_labels or not all((' - ' + label + ' - ') in _person_path for label in _scope_labels):
                                continue
                        plan_minutes_people.append(_person)
                    _unique_plan_people = []
                    _seen_plan_people = set()
                    for _person in plan_minutes_people:
                        _person_key = (normalize_text(_person.get('name')), normalize_text(_person.get('profession')), normalize_text(_person.get('facility')))
                        if _person_key not in _seen_plan_people:
                            _seen_plan_people.add(_person_key)
                            _unique_plan_people.append(_person)
                    plan_minutes_people = _unique_plan_people

                    def build_plan_minutes_signature_rows(people_slice, start_index):
                        rows_html = ""
                        for offset, person in enumerate(people_slice):
                            row_num = start_index + offset
                            rows_html += f"""<tr>
                                <td style="border: 1px solid #059669; padding: 3px; text-align: center; font-size: 8pt; width: 12%;">{row_num}</td>
                                <td style="border: 1px solid #059669; padding: 3px; text-align: right; font-size: 8pt; width: 50%;">{esc(person.get('name') or '')}</td>
                                <td style="border: 1px solid #059669; padding: 3px; text-align: right; font-size: 8pt; width: 38%;">&nbsp;</td>
                            </tr>"""
                        return rows_html
                    _plan_split = (len(plan_minutes_people) + 1) // 2
                    _plan_sign_a = build_plan_minutes_signature_rows(plan_minutes_people[:_plan_split], 1)
                    _plan_sign_b = build_plan_minutes_signature_rows(plan_minutes_people[_plan_split:], _plan_split + 1)
                    plan_signatures_html = f"""
                    <div style="display:flex; flex-direction:row; align-items:flex-start; gap:4mm; width:100%; margin-top:3mm; margin-bottom:3mm;">
                      <div style="flex:1;"><div style="font-weight:bold; color:#047857; font-size:8.5pt; margin-bottom:1mm; text-align:center;">كشف توقيع المتدربين (أ)</div>
                        <table style="width:100%; border-collapse:collapse;"><thead><tr style="background-color:#059669; color:white;">
                          <th style="border:1px solid #059669; padding:5px; font-size:8pt; text-align:center;">م</th><th style="border:1px solid #059669; padding:5px; font-size:8pt; text-align:center;">اسم المتدرب</th><th style="border:1px solid #059669; padding:5px; font-size:8pt; text-align:center;">التوقيع</th>
                        </tr></thead><tbody>{_plan_sign_a}</tbody></table>
                      </div>
                      <div style="flex:1;"><div style="font-weight:bold; color:#047857; font-size:8.5pt; margin-bottom:1mm; text-align:center;">كشف توقيع المتدربين (ب)</div>
                        <table style="width:100%; border-collapse:collapse;"><thead><tr style="background-color:#059669; color:white;">
                          <th style="border:1px solid #059669; padding:5px; font-size:8pt; text-align:center;">م</th><th style="border:1px solid #059669; padding:5px; font-size:8pt; text-align:center;">اسم المتدرب</th><th style="border:1px solid #059669; padding:5px; font-size:8pt; text-align:center;">التوقيع</th>
                        </tr></thead><tbody>{_plan_sign_b}</tbody></table>
                      </div>
                    </div>"""
                    if plan_minutes_people:
                        st.caption(f"كشف التوقيع لمحضر خطة العمل: {len(plan_minutes_people)} فردًا مطابقًا للنطاق المحدد.")

                    # نفس تنسيق المتن وهوامش الصفحة وترويسة الهيكل الإداري لمحاضر التدريب الأساسية.
                    _plan_print_date = str(pm.get('training_date') or date.today().isoformat()).strip()
                    _plan_day_names = {'Monday':'الإثنين','Tuesday':'الثلاثاء','Wednesday':'الأربعاء','Thursday':'الخميس','Friday':'الجمعة','Saturday':'السبت','Sunday':'الأحد'}
                    _plan_day = ''
                    try:
                        _plan_day = _plan_day_names.get(datetime.strptime(_plan_print_date, '%Y-%m-%d').strftime('%A'), '')
                    except Exception:
                        pass
                    _plan_date_block = (f"<b>اليوم:</b> {_plan_day}<br>" if _plan_day else '') + f"<b>التاريخ:</b> {esc(_plan_print_date)}"
                    _plan_items_print = esc(pm.get('training_items') or '').replace('\n', '<br>')
                    _plan_goals_print = esc(pm.get('training_goals') or '').replace('\n', '<br>')
                    _plan_minutes_print = esc(pm.get('minutes_text') or '').replace('\n', '<br>')
                    print_settings_pm = get_print_settings()
                    line_sp_pm = print_settings_pm.get('line_spacing', 1.25)
                    print_html = f"""
                    <!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="UTF-8"><style>
                    @page {{ size:A4 landscape; margin:10mm 8mm 18mm 8mm !important; }}
                    body {{ font-family:'Cairo','Tahoma',sans-serif; background:#fff; color:#111827; margin:0 !important; padding:0 !important; direction:rtl; -webkit-print-color-adjust:exact; line-height:{line_sp_pm}; }}
                    .report-wrapper {{ width:281mm; max-width:281mm; margin:0 auto !important; padding:0 !important; position:relative; box-sizing:border-box; }}
                    .print-admin-header {{ display:flex; flex-direction:row; align-items:flex-start; justify-content:space-between; gap:5mm; width:100%; margin:0; padding:0; border:0; box-sizing:border-box; direction:ltr; }}
                    .print-admin-logos {{ display:flex; flex:0 0 auto; flex-direction:row; align-items:flex-start; justify-content:flex-start; gap:2mm; min-width:16mm; }}
                    .print-admin-hierarchy {{ flex:1; text-align:right; font-size:6.5pt; font-weight:700; line-height:1.25; color:#1f2937; }}
                    .print-hierarchy-line {{ margin:0 0 0.5mm 0; }} .print-hierarchy-label {{ color:#475569; font-weight:900; }} .print-target-line {{ box-sizing:border-box; width:50%; margin:1.5mm auto 0 auto; padding:1.2mm 2mm; border:1px solid #065f46; border-radius:1.5mm; text-align:center; color:#065f46; font-size:8.5pt; font-weight:900; }}
                    h2 {{ text-align:center; color:#047857; font-size:14pt; margin:0 0 2mm 0 !important; }}
                    .meta-info {{ display:flex; flex-direction:row; direction:ltr; justify-content:space-between; align-items:center; font-size:9.5pt; font-weight:bold; color:#065f46; background:#f0fdf4; border:1px solid #059669; padding:2.5mm 5mm; border-radius:4px; margin-bottom:3mm; }}
                    .meta-info .meta-entity {{ direction:rtl; text-align:left; width:50%; box-sizing:border-box; }} .meta-info .meta-date {{ direction:rtl; text-align:right; width:50%; box-sizing:border-box; }}
                    .section-box {{ background:#f8fafc; border:1px solid #059669; padding:4mm; border-radius:5px; font-size:10pt; white-space:pre-wrap; line-height:1.5; margin-bottom:3mm; }}
                    .section-title {{ font-weight:bold; color:#047857; font-size:11pt; margin-bottom:1mm; border-bottom:1px dashed #059669; padding-bottom:1mm; }}
                    </style></head><body><div class="report-wrapper">
                    {hierarchy_header_html(st.session_state.get("_last_hierarchy_scope", {}))}
                    <h2>محضر تدريب خطط العمل</h2>
                    <div class="meta-info"><div class="meta-entity">الجهة المستهدفة: {esc(plan_target_display)}<br><b>الوظيفة المستهدفة:</b> {esc(_plan_profession or 'غير محددة')}</div><div class="meta-date">{_plan_date_block}</div></div>
                    <div class="section-title">1. محضر التدريب</div><div class="section-box">{_plan_minutes_print}</div>
                    <div class="section-title">2. بنود التدريب</div><div class="section-box">{_plan_items_print}</div>
                    <div class="section-title">3. الأهداف من التدريب</div><div class="section-box">{_plan_goals_print}</div>
                    {plan_signatures_html}
                    </div></body></html>"""
                    render_print_button_only(print_html, "🖨 طباعة محضر تدريب خطط العمل")
            else:
                st.warning("ليست لديك صلاحية الوصول إلى محاضر التدريب.")

    elif selected_menu == "📚 قاعدة بيانات المتدربين":
        st.subheader("📚 قاعدة بيانات المتدربين — عرض وتعديل وطباعة وتصدير")
        st.warning("تحتوي هذه الصفحة على بيانات شخصية حساسة. استخدمها للمخولين فقط، وتأكد من مراجعة البيانات قبل تصديرها أو طباعتها.")
        all_scope = hierarchy_scope_widget("فلترة البيانات حسب الهيكل الإداري:", "trainee_db_scope_v1")
        all_scope_pred, all_scope_args = hierarchy_filter_for_trainees(all_scope, "t")
        with db() as c:
            rows = c.execute(f"SELECT t.* FROM trainees t WHERE {all_scope_pred} ORDER BY t.id DESC", tuple(all_scope_args)).fetchall()
            templates_db_all = [dict(r) for r in c.execute("SELECT id, name, exam_type, scope_governorate, scope_authority, scope_center, scope_administration, scope_facility, scope_directorate_section, scope_administration_section FROM exam_templates ORDER BY name").fetchall()]
        # Only expose templates compatible with the selected (already user-constrained) hierarchy.
        _template_scope_keys = ("scope_governorate", "scope_authority", "scope_directorate_section", "scope_center", "scope_administration", "scope_administration_section", "scope_facility")
        def _template_allowed_in_trainee_db_scope(template_row):
            if all_scope.get("_scope_denied") or any(str(v) == "__NO_ACCESS__" for v in all_scope.values()):
                return False
            if all_scope.get("scope_all") is True:
                return True
            for _key in _template_scope_keys:
                _selected = str(all_scope.get(_key) or "").strip()
                _template_value = str(template_row.get(_key) or "").strip()
                if _selected and _template_value and _selected != _template_value:
                    return False
            # Legacy templates without a saved scope are global/legacy and remain selectable.
            return True
        templates_db = [t for t in templates_db_all if _template_allowed_in_trainee_db_scope(t)]
        df_db = pd.DataFrame([dict(r) for r in rows])
        if df_db.empty:
            st.info("لا توجد بيانات متدربين ضمن النطاق المحدد.")
        else:
            search_db = st.text_input("🔎 بحث بالاسم أو الرقم القومي أو الهاتف أو رقم السجل:", key="trainee_db_search_v1")
            status_options = ["الكل"] + sorted({str(x) for x in df_db.get("status", pd.Series(dtype=str)).dropna().tolist()})
            status_db = st.selectbox("حالة التسجيل:", status_options, key="trainee_db_status_v1")
            if status_db != "الكل":
                df_db = df_db[df_db["status"].astype(str) == status_db]
            if search_db.strip():
                q_norm = normalize_text(search_db)
                q_digits = normalize_digits(search_db)
                mask = df_db.apply(lambda row: (
                    q_norm in normalize_text(row.get("name", ""))
                    or (bool(q_digits) and q_digits in normalize_national_id(row.get("national_id", "")))
                    or (bool(q_digits) and q_digits in normalize_egyptian_phone(row.get("phone", "")))
                    or q_norm == str(row.get("id", ""))
                ), axis=1)
                df_db = df_db[mask]
            status_labels = {"pending":"في انتظار اعتماد الإدارة", "approved":"معتمد ومصرح بالدخول", "active":"اختبار جارٍ", "completed":"مكتمل", "rejected":"مرفوض"}
            display_columns = [
                ("id", "رقم السجل"), ("name", "الاسم"), ("national_id", "الرقم القومي"), ("phone", "رقم الهاتف"),
                ("profession", "الوظيفة / التخصص"), ("facility", "الجهة الإدارية / المنشأة"),
                ("work_start_date", "تاريخ استلام العمل"), ("status", "حالة التسجيل"),
                ("assigned_template_id", "رقم نموذج الاختبار"), ("created_at", "تاريخ التسجيل"),
                ("approved_at", "تاريخ الاعتماد"), ("updated_at", "آخر تحديث"), ("hidden", "مخفي")
            ]
            export_df = df_db.copy()
            for col, label in display_columns:
                if col not in export_df.columns:
                    export_df[col] = ""
            export_df = export_df[[c for c, _ in display_columns]].rename(columns={c: label for c, label in display_columns})
            if "حالة التسجيل" in export_df.columns:
                export_df["حالة التسجيل"] = export_df["حالة التسجيل"].map(lambda x: status_labels.get(str(x), x))
            st.caption(f"عدد السجلات المطابقة: {len(export_df)}")
            st.dataframe(export_df, use_container_width=True, hide_index=True)
            dl1, dl2 = st.columns(2)
            with dl1:
                csv_data = export_df.to_csv(index=False).encode("utf-8-sig")
                st.download_button("📥 تصدير CSV", data=csv_data, file_name="trainees_database.csv", mime="text/csv", use_container_width=True, key="trainees_db_csv_v1")
            with dl2:
                xlsx_out = io.BytesIO()
                with pd.ExcelWriter(xlsx_out, engine="openpyxl") as writer:
                    export_df.to_excel(writer, index=False, sheet_name="Trainees")
                st.download_button("📥 تصدير Excel", data=xlsx_out.getvalue(), file_name="trainees_database.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", use_container_width=True, key="trainees_db_xlsx_v1")
            print_export_df = export_df.copy()
            workplace_col = "الجهة الإدارية / المنشأة"
            if workplace_col in print_export_df.columns:
                print_export_df[workplace_col] = print_export_df[workplace_col].map(workplace_last_level)
            printable_rows = "".join("<tr>" + "".join(f"<td style='border:1px solid #bbb;padding:5px'>{esc('' if pd.isna(v) else str(v))}</td>" for v in row) + "</tr>" for row in print_export_df.fillna("").itertuples(index=False, name=None))
            printable_headers = "".join(f"<th style='border:1px solid #bbb;padding:6px;background:#e5e7eb'>{esc(str(col))}</th>" for col in export_df.columns)
            printable_html = generate_general_report_html("قاعدة بيانات المتدربين", f"<table style='border-collapse:collapse;width:100%;font-size:6pt'><thead><tr>{printable_headers}</tr></thead><tbody>{printable_rows}</tbody></table>", target_pages=0)
            render_print_button_only(printable_html, "طباعة قاعدة بيانات المتدربين")

            st.markdown("---")
            st.markdown("#### ✏️ تعديل بيانات متدرب")
            row_choices = {f"سجل {int(r['id'])} — {r.get('name','')} — {r.get('phone','')}": int(r["id"]) for _, r in df_db.iterrows()}
            if row_choices:
                selected_record_label = st.selectbox("اختر المتدرب للتعديل:", list(row_choices.keys()), key="trainee_db_edit_pick_v1")
                selected_record_id = row_choices[selected_record_label]
                selected_record = df_db[df_db["id"].astype(int) == selected_record_id].iloc[0].to_dict()
                try:
                    current_work_date = date.fromisoformat(str(selected_record.get("work_start_date") or ""))
                except Exception:
                    current_work_date = now_cairo().date()
                current_status = str(selected_record.get("status") or "pending")
                current_template = selected_record.get("assigned_template_id")
                template_labels = ["بدون نموذج"] + [f"{t['name']} ({t['exam_type'] or 'قبل التدريب'}) — ID {t['id']}" for t in templates_db]
                template_ids = [None] + [int(t["id"]) for t in templates_db]
                current_template_index = template_ids.index(int(current_template)) if current_template is not None and int(current_template) in template_ids else 0
                ed_work_date = date_parts_input("تاريخ استلام العمل:", current_work_date, f"trainee_edit_work_date_{selected_record_id}")
                with st.form("trainee_db_edit_form_v1", clear_on_submit=True):
                    ed_name = st.text_input("الاسم:", value=str(selected_record.get("name") or ""))
                    ed_nid = st.text_input("الرقم القومي:", value=str(selected_record.get("national_id") or ""), max_chars=14)
                    ed_phone = st.text_input("رقم الهاتف:", value=str(selected_record.get("phone") or ""))
                    ed_prof = st.text_input("الوظيفة / التخصص:", value=str(selected_record.get("profession") or ""))
                    ed_facility = st.text_input("الجهة الإدارية / المنشأة:", value=str(selected_record.get("facility") or ""))
                    status_values = ["pending", "approved", "active", "completed", "rejected"]
                    status_labels_list = [status_labels[x] for x in status_values]
                    status_index = status_values.index(current_status) if current_status in status_values else 0
                    ed_status_label = st.selectbox("حالة التسجيل:", status_labels_list, index=status_index)
                    ed_template_label = st.selectbox("نموذج الاختبار المخصص:", template_labels, index=current_template_index)
                    ed_hidden = st.checkbox("إخفاء السجل من القوائم العامة", value=bool(selected_record.get("hidden", 0)))
                    save_trainee_db = st.form_submit_button("💾 حفظ جميع التعديلات", use_container_width=True)
                if save_trainee_db:
                    if not user_can_access_trainee_id(selected_record_id):
                        st.error("⛔ لا يمكنك تعديل متدرب خارج نطاق الهيكل الإداري المخصص لك.")
                        st.stop()
                    ed_nid_norm = normalize_national_id(ed_nid)
                    ed_phone_norm = normalize_egyptian_phone(ed_phone)
                    if not ed_name.strip() or not ed_facility.strip():
                        st.error("أدخل الاسم وجهة العمل.")
                    elif not is_valid_egyptian_national_id(ed_nid_norm):
                        st.error("الرقم القومي غير صحيح؛ راجع 14 رقماً وتاريخ الميلاد وكود المحافظة.")
                    elif not is_valid_egyptian_mobile(ed_phone_norm):
                        st.error("رقم الموبايل المصري غير صحيح.")
                    else:
                        try:
                            chosen_status = status_values[status_labels_list.index(ed_status_label)]
                            chosen_tpl_id = template_ids[template_labels.index(ed_template_label)]
                            # Re-check the selected template at write time; UI filtering alone is not authorization.
                            with db() as c:
                                enforce_trainee_scope_or_raise(selected_record_id, c)
                                if chosen_tpl_id is not None:
                                    _tpl = c.execute("SELECT scope_governorate, scope_authority, scope_center, scope_administration, scope_facility, scope_directorate_section, scope_administration_section FROM exam_templates WHERE id=? AND active=1", (int(chosen_tpl_id),)).fetchone()
                                    if not _tpl:
                                        raise ValueError("نموذج الاختبار المحدد غير موجود أو غير نشط.")
                                    _tpl_scope = dict(_tpl)
                                    for _key in _template_scope_keys:
                                        _selected = str(all_scope.get(_key) or "").strip()
                                        _template_value = str(_tpl_scope.get(_key) or "").strip()
                                        if _selected and _template_value and _selected != _template_value:
                                            raise PermissionError("لا يمكن إسناد نموذج اختبار خارج نطاق الهيكل الإداري المحدد.")
                            update_trainee_data(selected_record_id, ed_facility, ed_name, ed_phone_norm, ed_nid_norm, ed_prof, ed_work_date.isoformat())
                            with db() as c:
                                enforce_trainee_scope_or_raise(selected_record_id, c)
                                c.execute("UPDATE trainees SET status=?, assigned_template_id=?, hidden=?, updated_at=? WHERE id=?", (chosen_status, chosen_tpl_id, int(ed_hidden), now(), selected_record_id))
                            st.success("تم حفظ بيانات المتدرب بنجاح.")
                            st.rerun()
                        except (ValueError, PermissionError) as e:
                            errors = {"DUPLICATE_TRAINEE_PHONE":"رقم الهاتف مستخدم في سجل آخر.", "DUPLICATE_TRAINEE_NATIONAL_ID":"الرقم القومي مستخدم في سجل آخر.", "INVALID_TRAINEE_PHONE":"رقم الهاتف غير صحيح.", "INVALID_TRAINEE_NATIONAL_ID":"الرقم القومي غير صحيح."}
                            st.error(errors.get(str(e), f"تعذر حفظ البيانات: {e}"))

    elif selected_menu == "💾 النسخ الاحتياطي":
        st.subheader("💾 النسخ الاحتياطي واستعادة قاعدة البيانات والدمج")
        if _supabase_db_url():
            st.warning("قاعدة البيانات الحالية هي Supabase. أدوات النسخ والاستعادة والدمج والتصفير هنا تعتمد على ملفات SQLite، لذلك تم تعطيلها لحماية بياناتك. استخدم نسخة احتياطية من Supabase قبل أي تغييرات.")
        else:
            st.warning("⚠️ تصفير شامل: سيحذف جميع بيانات التشغيل والإعدادات والهيكل الإداري والمستخدمين غير المالك والأسئلة والنماذج والنتائج والشهادات والسجلات. سيُحتفظ بحساب المالك فقط، وستُنشأ نسخة احتياطية تلقائيًا قبل الحذف.")
            with st.form("owner_confirm_full_database_reset_v2", clear_on_submit=False):
                reset_owner_username = st.text_input("اسم دخول المالك للتأكيد:", value="", key="reset_owner_username_v2")
                reset_owner_password = st.text_input("كلمة مرور المالك الحالية:", type="password", value="", key="reset_owner_password_v2")
                reset_phrase = st.text_input("اكتب العبارة التالية كما هي: تصفير قاعدة البيانات", value="", key="reset_phrase_v2")
                reset_submit = st.form_submit_button("🗑️ تأكيد تصفير قاعدة البيانات بالكامل", use_container_width=True)
            if reset_submit:
                if not is_owner():
                    st.error("هذه العملية متاحة لحساب المالك فقط.")
                elif reset_phrase.strip() != "تصفير قاعدة البيانات":
                    st.error("اكتب عبارة التأكيد المطلوبة بشكل صحيح.")
                elif normalize_text(reset_owner_username) != normalize_text(st.session_state.get("username", "")):
                    st.error("اسم الدخول يجب أن يطابق حساب المالك المسجل دخوله حاليًا.")
                else:
                    with db() as c:
                        owner_row = c.execute("SELECT * FROM users WHERE username=? AND role='admin' AND active=1", (st.session_state.get("username", ""),)).fetchone()
                        if not owner_row or not verify_password(reset_owner_password, owner_row["password_hash"]):
                            st.error("كلمة مرور المالك غير صحيحة؛ لم يتم حذف أي بيانات.")
                        else:

                            # Create a recoverable snapshot before deleting any user data.
                            backup_name = f"rst_{datetime.now(CAIRO_TZ).strftime('%y%m%d_%H%M%S')}.db"
                            backup_path = os.path.join(BACKUP_DIR, backup_name)
                            src_conn = sqlite3.connect(DB_PATH)
                            backup_conn = sqlite3.connect(backup_path)
                            backup_ok = False
                            try:
                                src_conn.backup(backup_conn)
                                integrity_row = backup_conn.execute("PRAGMA integrity_check").fetchone()
                                backup_ok = bool(integrity_row and integrity_row[0] == "ok")
                            finally:
                                backup_conn.close()
                                src_conn.close()
                            if not backup_ok:
                                try:
                                    if os.path.exists(backup_path):
                                        os.remove(backup_path)
                                except OSError:
                                    pass
                                st.error("تعذر التحقق من سلامة النسخة الاحتياطية؛ تم إلغاء التصفير ولم تُحذف أي بيانات.")
                                st.stop()

                            # Keep only the users table (with the current owner account) and
                            # schema migrations. Clear every other app table, including settings,
                            # hierarchy, staff, questions, exams, results, certificates, and logs.
                            c.execute("PRAGMA foreign_keys=OFF")
                            protected_tables = {"users", "app_schema_migrations"}
                            table_names = [
                                row[0] for row in c.execute(
                                    "SELECT name FROM sqlite_master WHERE type='table' "
                                    "AND name NOT LIKE 'sqlite_%'"
                                ).fetchall()
                            ]
                            for table in table_names:
                                if table not in protected_tables:
                                    safe_table = table.replace('"', '""')
                                    c.execute(f'DELETE FROM "{safe_table}"')
                            # Keep exactly the owner account that authenticated this reset,
                            # not every account whose role happens to be admin.
                            c.execute("DELETE FROM users WHERE id<>?", (int(owner_row["id"]),))
                            try:
                                c.execute("DELETE FROM sqlite_sequence")
                            except sqlite3.OperationalError:
                                pass
                            c.execute("PRAGMA foreign_keys=ON")
                            st.success("تم تصفير بيانات البرنامج بالكامل. تم الاحتفاظ بحساب المالك فقط، وحُفظت نسخة احتياطية قبل التصفير.")
                            st.rerun()
            col_bk1, col_bk2 = st.columns(2)
            with col_bk1:
                # Use SQLite's online backup API instead of copying the live .db file.
                # The app runs in WAL mode, so raw file reads can omit committed WAL data.
                download_snapshot_path = os.path.join(
                    BACKUP_DIR,
                    f"download_snapshot_{datetime.now(CAIRO_TZ).strftime('%Y%m%d_%H%M%S_%f')}.db",
                )
                snapshot_src = None
                snapshot_dst = None
                try:
                    snapshot_src = sqlite3.connect(DB_PATH, timeout=20)
                    snapshot_dst = sqlite3.connect(download_snapshot_path, timeout=20)
                    snapshot_src.backup(snapshot_dst)
                    integrity = snapshot_dst.execute("PRAGMA integrity_check").fetchone()
                    if not integrity or integrity[0] != "ok":
                        raise RuntimeError("فشل فحص سلامة النسخة الاحتياطية.")
                    snapshot_dst.close()
                    snapshot_dst = None
                    snapshot_src.close()
                    snapshot_src = None
                    with open(download_snapshot_path, "rb") as f:
                        db_bytes = f.read()
                    st.download_button("📥 تحميل النسخة (.db)", data=db_bytes, file_name="endemic_labs_exam_v1_0.db", mime="application/octet-stream", use_container_width=True)
                except Exception as backup_download_error:
                    st.error(f"تعذر تجهيز نسخة احتياطية قابلة للتنزيل: {backup_download_error}")
                finally:
                    if snapshot_dst is not None:
                        snapshot_dst.close()
                    if snapshot_src is not None:
                        snapshot_src.close()
                    if os.path.exists(download_snapshot_path):
                        try:
                            os.remove(download_snapshot_path)
                        except OSError:
                            pass
            with col_bk2:
                uploaded_db_file = st.file_uploader("رفع ملف قاعدة بيانات (.db):", type=["db"], key="restore_db_uploader")
                if uploaded_db_file is not None:
                    c_btn_res, c_btn_merge = st.columns(2)
                    with c_btn_res:
                        st.warning("قبل الاستبدال، سيُحفظ ملف القاعدة الحالية تلقائيًا داخل مجلد backups. لا ترفع إلا ملف قاعدة بيانات موثوقًا، وتأكد من خروج باقي المستخدمين من البرنامج أثناء الاستعادة.")
                        restore_confirm_phrase = st.text_input(
                            "لتأكيد الاستبدال اكتب: استبدال قاعدة البيانات",
                            key="restore_database_confirm_phrase",
                        )
                        if st.button("⚠ استبدال القاعدة الحالية بالكامل", use_container_width=True):
                            temp_upload_path = None
                            staged_restore_path = None
                            try:
                                if restore_confirm_phrase.strip() != "استبدال قاعدة البيانات":
                                    st.error("اكتب عبارة التأكيد المطلوبة قبل استبدال قاعدة البيانات.")
                                else:
                                    # Validate the uploaded SQLite database before touching the live DB.
                                    restore_stamp = datetime.now(CAIRO_TZ).strftime('%Y%m%d_%H%M%S_%f')
                                    temp_upload_path = os.path.join(BASE, f".restore_upload_{restore_stamp}.db")
                                    staged_restore_path = os.path.join(BASE, f".restore_staged_{restore_stamp}.db")
                                    with open(temp_upload_path, "wb") as f_out:
                                        f_out.write(uploaded_db_file.getvalue())
                                        f_out.flush()
                                        os.fsync(f_out.fileno())

                                    validation_conn = sqlite3.connect(temp_upload_path, timeout=20)
                                    try:
                                        integrity_rows = validation_conn.execute("PRAGMA integrity_check").fetchall()
                                        if not integrity_rows or any(row[0] != "ok" for row in integrity_rows):
                                            raise ValueError("ملف قاعدة البيانات تالف أو لم يجتز فحص السلامة.")
                                        uploaded_tables = {row[0] for row in validation_conn.execute(
                                            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                                        ).fetchall()}
                                        required_tables = {"users", "questions"}
                                        missing_tables = required_tables - uploaded_tables
                                        if missing_tables:
                                            raise ValueError("الملف لا يحتوي على الجداول الأساسية المطلوبة: " + ", ".join(sorted(missing_tables)))
                                        user_columns = {row[1] for row in validation_conn.execute("PRAGMA table_info(users)").fetchall()}
                                        if not {"id", "username", "role", "password_hash"}.issubset(user_columns):
                                            raise ValueError("جدول المستخدمين في الملف لا يتوافق مع البنية المطلوبة.")
                                        question_columns = {row[1] for row in validation_conn.execute("PRAGMA table_info(questions)").fetchall()}
                                        if not {"id", "question", "options_json", "answer"}.issubset(question_columns):
                                            raise ValueError("جدول الأسئلة في الملف لا يتوافق مع البنية المطلوبة.")
                                    finally:
                                        validation_conn.close()

                                    # Build a clean staged SQLite file, checkpoint the live WAL,
                                    # and create a verified backup before replacing anything.
                                    staged_src = sqlite3.connect(temp_upload_path, timeout=20)
                                    staged_dst = sqlite3.connect(staged_restore_path, timeout=20)
                                    try:
                                        staged_src.backup(staged_dst)
                                    finally:
                                        staged_dst.close()
                                        staged_src.close()

                                    backup_name = f"bkp_{datetime.now(CAIRO_TZ).strftime('%y%m%d_%H%M%S')}.db"
                                    backup_path = os.path.join(BACKUP_DIR, backup_name)
                                    current_conn = sqlite3.connect(DB_PATH, timeout=20)
                                    backup_conn = sqlite3.connect(backup_path, timeout=20)
                                    try:
                                        current_conn.backup(backup_conn)
                                        check = backup_conn.execute("PRAGMA integrity_check").fetchone()
                                        if not check or check[0] != "ok":
                                            raise RuntimeError("تعذر التحقق من النسخة الاحتياطية الحالية؛ لم يتم الاستبدال.")
                                    finally:
                                        backup_conn.close()
                                        try:
                                            current_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                                        finally:
                                            current_conn.close()

                                    # Remove stale WAL sidecars only after all live DB handles are closed.
                                    for sidecar in (DB_PATH + "-wal", DB_PATH + "-shm"):
                                        if os.path.exists(sidecar):
                                            os.remove(sidecar)
                                    os.replace(staged_restore_path, DB_PATH)
                                    staged_restore_path = None
                                    st.success("✅ تمت الاستعادة بعد التحقق من سلامة الملف. تم حفظ نسخة من قاعدة البيانات السابقة.")
                                    st.rerun()
                            except Exception as e:
                                st.error(f"تعذرت الاستعادة، ولم يتم اعتماد الملف المرفوع: {e}")
                            finally:
                                for cleanup_path in (temp_upload_path, staged_restore_path):
                                    if cleanup_path and os.path.exists(cleanup_path):
                                        try:
                                            os.remove(cleanup_path)
                                        except OSError:
                                            pass
                    with c_btn_merge:
                        if st.button("🔄 دمج البيانات المرفوعة بالبرنامج", use_container_width=True):
                            src_conn = None
                            temp_db_path = os.path.join(BASE, f"temp_merge_{secrets.token_hex(8)}.db")
                            try:
                                with open(temp_db_path, "wb") as f_out:
                                    f_out.write(uploaded_db_file.getbuffer())
                                # Reject corrupt or unrelated uploads before opening a write transaction.
                                # A file extension alone does not prove this is a valid application database.
                                src_conn = sqlite3.connect(temp_db_path, timeout=20)
                                src_conn.row_factory = sqlite3.Row
                                try:
                                    integrity_rows = src_conn.execute("PRAGMA integrity_check").fetchall()
                                    if not integrity_rows or any(row[0] != "ok" for row in integrity_rows):
                                        raise ValueError("ملف الدمج تالف أو لم يجتز فحص سلامة SQLite.")
                                    src_tables = {r[0] for r in src_conn.execute(
                                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                                    ).fetchall()}
                                    required_merge_tables = {"questions", "hierarchical_facilities"}
                                    missing_merge_tables = required_merge_tables - src_tables
                                    if missing_merge_tables:
                                        raise ValueError("ملف الدمج لا يحتوي على الجداول المطلوبة: " + ", ".join(sorted(missing_merge_tables)))
                                    src_question_columns = {r[1] for r in src_conn.execute("PRAGMA table_info(questions)").fetchall()}
                                    # The merge routine reads these columns directly below. Validate the
                                    # complete contract up front so older/unrelated SQLite files fail
                                    # before any destination rows are inserted.
                                    required_question_columns = {
                                        "difficulty", "category", "question", "options_json", "answer",
                                        "explanation", "reference", "active", "fingerprint", "created_at"
                                    }
                                    missing_question_columns = required_question_columns - src_question_columns
                                    if missing_question_columns:
                                        raise ValueError("بنية جدول الأسئلة في ملف الدمج غير متوافقة؛ الأعمدة الناقصة: " + ", ".join(sorted(missing_question_columns)))
                                    src_hierarchy_columns = {r[1] for r in src_conn.execute("PRAGMA table_info(hierarchical_facilities)").fetchall()}
                                    required_hierarchy_columns = {"governorate", "authority", "center", "administration", "facility_name", "created_at", "hidden"}
                                    missing_hierarchy_columns = required_hierarchy_columns - src_hierarchy_columns
                                    if missing_hierarchy_columns:
                                        raise ValueError("بنية جدول الهيكل الإداري في ملف الدمج غير متوافقة؛ الأعمدة الناقصة: " + ", ".join(sorted(missing_hierarchy_columns)))
                                except Exception:
                                    src_conn.close()
                                    if os.path.exists(temp_db_path):
                                        os.remove(temp_db_path)
                                    raise
                                with db() as dest_conn:
                                    src_q_cols = {r[1] for r in src_conn.execute("PRAGMA table_info(questions)").fetchall()}
                                    dest_q_cols = {r[1] for r in dest_conn.execute("PRAGMA table_info(questions)").fetchall()}
                                    src_qs = src_conn.execute("SELECT * FROM questions").fetchall()
                                    merged_q_count = 0
                                    skipped_scoped_q_count = 0
                                    for q in src_qs:
                                        scope_type = (q["scope_type"] if "scope_type" in src_q_cols else "global") or "global"
                                        scope_id = q["scope_id"] if "scope_id" in src_q_cols else None
                                        # Source section IDs are not portable between databases. Resolve
                                        # by section name + parent name; never silently turn scoped items global.
                                        if scope_type == "directorate_section" and scope_id is not None:
                                            sr = src_conn.execute("SELECT ds.name, d.name AS parent_name FROM directorate_sections ds JOIN directorates d ON d.id=ds.directorate_id WHERE ds.id=?", (scope_id,)).fetchone() if "directorate_sections" in {x[0] for x in src_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} else None
                                            if sr:
                                                dr = dest_conn.execute("SELECT ds.id FROM directorate_sections ds JOIN directorates d ON d.id=ds.directorate_id WHERE ds.name=? AND d.name=?", (sr["name"], sr["parent_name"])).fetchone()
                                                if dr: scope_id = dr["id"]
                                                else: skipped_scoped_q_count += 1; continue
                                            else: skipped_scoped_q_count += 1; continue
                                        elif scope_type == "administration_section" and scope_id is not None:
                                            sr = src_conn.execute("SELECT s.name, a.name AS parent_name, d.name AS authority_name FROM administration_sections s JOIN departments a ON a.id=s.department_id JOIN directorates d ON d.id=a.directorate_id WHERE s.id=?", (scope_id,)).fetchone() if "administration_sections" in {x[0] for x in src_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} else None
                                            if sr:
                                                dr = dest_conn.execute("SELECT s.id FROM administration_sections s JOIN departments a ON a.id=s.department_id JOIN directorates d ON d.id=a.directorate_id WHERE s.name=? AND a.name=? AND d.name=?", (sr["name"], sr["parent_name"], sr["authority_name"])).fetchone()
                                                if dr: scope_id = dr["id"]
                                                else: skipped_scoped_q_count += 1; continue
                                            else: skipped_scoped_q_count += 1; continue
                                        try:
                                            if "scope_type" in dest_q_cols and "scope_id" in dest_q_cols:
                                                dest_conn.execute("INSERT INTO questions(difficulty, category, question, options_json, answer, explanation, reference, active, fingerprint, created_at, scope_type, scope_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                                                  (q["difficulty"], q["category"], q["question"], q["options_json"], q["answer"], q["explanation"], q["reference"], q["active"], q["fingerprint"], q["created_at"], scope_type, scope_id))
                                            else:
                                                dest_conn.execute("INSERT INTO questions(difficulty, category, question, options_json, answer, explanation, reference, active, fingerprint, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                                                  (q["difficulty"], q["category"], q["question"], q["options_json"], q["answer"], q["explanation"], q["reference"], q["active"], q["fingerprint"], q["created_at"]))
                                            merged_q_count += 1
                                        except sqlite3.IntegrityError:
                                            pass
                                    src_hier = src_conn.execute("SELECT * FROM hierarchical_facilities").fetchall()
                                    merged_h_count = 0
                                    for h in src_hier:
                                        exists = dest_conn.execute("SELECT 1 FROM hierarchical_facilities WHERE governorate=? AND authority=? AND center=? AND administration=? AND facility_name=?",
                                                                   (h["governorate"], h["authority"], h["center"], h["administration"], h["facility_name"])).fetchone()
                                        if not exists:
                                            dest_conn.execute("INSERT INTO hierarchical_facilities(governorate, authority, center, administration, facility_name, created_at, hidden) VALUES(?,?,?,?,?,?,?)",
                                                              (h["governorate"], h["authority"], h["center"], h["administration"], h["facility_name"], h["created_at"], h["hidden"] if h["hidden"] is not None else 0))
                                            merged_h_count += 1
                                # Do not reindex hierarchy IDs after commit: that was a second,
                                # independent write transaction which could fail after a successful
                                # merge and leave the UI reporting an error despite committed data.
                                src_conn.close()
                                src_conn = None
                                st.success(f"🎉 تم الدمج بنجاح! (تم إضافة {merged_q_count} سؤالاً، و {merged_h_count} وحدة متوطنة جديدة دون فقدان البيانات السابقة).")
                                if skipped_scoped_q_count:
                                    st.warning(f"تم تخطي {skipped_scoped_q_count} سؤالاً تابعاً لأقسام غير موجودة أو غير قابلة للمطابقة في قاعدة البيانات الحالية؛ لم يتم تحويلها إلى البنك العام حفاظاً على عزل البنوك.")
                                st.rerun()
                            except Exception as e:
                                st.error(f"خطأ أثناء الدمج: {e}. تم إلغاء تغييرات الدمج داخل المعاملة إن لم تكن قد اعتُمدت.")
                            finally:
                                if src_conn is not None:
                                    try:
                                        src_conn.close()
                                    except Exception:
                                        pass
                                if temp_db_path and os.path.exists(temp_db_path):
                                    try:
                                        os.remove(temp_db_path)
                                    except OSError:
                                        pass

    elif selected_menu == "👥 إدارة المستخدمين":
        if not is_owner():
            st.error("⛔ إدارة الحسابات والصلاحيات محصورة بمالك النظام فقط.")
            st.stop()
        st.subheader("👥 إدارة المستخدمين وصلاحياتهم وتعديل بيانات الاعتماد (مع إمكانية الحذف)")
        st.caption("تُطبّق الصلاحيات على مستوى القسم والتبويب، ويُقيَّد عرض البيانات بالهيكل الإداري المعيّن. لا تُمنح الصلاحيات تلقائيًا عند إنشاء حساب جديد.")
        selected_users_subtab = st.selectbox(
            "اختر قسم إدارة المستخدمين:",
            [":material/add_circle: إضافة مستخدم", ":material/settings: الصلاحيات والحذف", ":material/key: تعديل اسم وكلمة المرور", ":material/build: إدارة أسماء الصلاحيات"],
            key="users_subtab_selector_v1",
        )

        def _users_in_selected_hierarchy(user_rows, selected_scope):
            """Limit user-management lists to accounts assigned within the selected hierarchy path."""
            if not selected_scope or selected_scope.get("_scope_denied"):
                return []
            if selected_scope.get("scope_all") is True:
                return list(user_rows)
            path_keys = ("scope_authority", "scope_directorate_section", "scope_administration", "scope_administration_section", "scope_facility")
            selected = {k: str(selected_scope.get(k) or "").strip() for k in path_keys}
            if not any(selected.values()):
                return []
            matched = []
            for user_row in user_rows:
                try:
                    assigned = json.loads(user_row["hierarchy_scope_json"] or "{}")
                except Exception:
                    assigned = {}
                if assigned.get("scope_all") is True:
                    matched.append(user_row)
                    continue
                assigned_values = {k: str(assigned.get(k) or "").strip() for k in path_keys}
                # A user is in-scope when all hierarchy levels assigned to that account
                # agree with the selected path; deeper selections can narrow the list.
                assigned_levels = [(k, v) for k, v in assigned_values.items() if v]
                if not assigned_levels:
                    continue
                compatible = True
                for key, value in assigned_levels:
                    selected_value = selected.get(key, "")
                    if selected_value and selected_value != value:
                        compatible = False
                        break
                    # If the user has a narrower scope, the selected path must include it
                    # or be an ancestor level that matches one of the user's ancestors.
                    if not selected_value and any(selected.get(k) for k in path_keys[path_keys.index(key)+1:]):
                        compatible = False
                        break
                if compatible:
                    matched.append(user_row)
            return matched

        if selected_users_subtab == ":material/add_circle: إضافة مستخدم":
            if has_subtab_permission('👥 إدارة المستخدمين', '➕ إضافة مستخدم'):
                st.markdown("#### 🏥 اختر النطاق الإداري ثم اسم المستخدم ومهنته من قاعدة البيانات")
                add_user_scope = hierarchy_scope_widget("الهيكل الإداري الذي سيتبع له المستخدم (يمكن الاختيار عند أي مستوى من مستويات الهيكل):", "add_user_hierarchy_db", max_level=None)
                add_scope_valid = not bool(add_user_scope.get("_scope_denied"))
                hierarchy_rows_for_user = get_hierarchy_linked_projection_rows(include_hidden=False)
                if add_scope_valid:
                    if add_user_scope.get("scope_all") is True:
                        scoped_hierarchy_rows = hierarchy_rows_for_user
                    else:
                        scoped_hierarchy_rows = [rr for rr in hierarchy_rows_for_user
                            if all(not str(add_user_scope.get(sk) or "").strip() or str(rr.get(rk) or "").strip() == str(add_user_scope.get(sk) or "").strip()
                                   for sk, rk in (("scope_authority", "authority"),
                                                  ("scope_directorate_section", "directorate_section"),
                                                  ("scope_administration", "administration"),
                                                  ("scope_administration_section", "administration_section"),
                                                  ("scope_facility", "facility_name")))]
                    scoped_facilities = sorted({str(rr.get("facility_name") or "").strip() for rr in scoped_hierarchy_rows if str(rr.get("facility_name") or "").strip()}, key=str.casefold)
                    st.markdown("#### 👥 إضافة مستخدم من الهيكل الإداري")
                    st.caption("اختر شخصًا مسجلًا في الهيكل الوظيفي داخل النطاق أعلاه، أو أضف الشخص إلى الهيكل الوظيفي أولًا ثم أنشئ له حساب دخول.")
                    if not scoped_facilities:
                        st.warning("لا توجد منشآت مرتبطة بالنطاق الإداري المختار. راجع ربط الهيكل الإداري أولًا.")
                    # اختيار المهنة أولًا، ثم عرض الأفراد المسجلين بهذه المهنة داخل الإدارة المحددة.
                    with db() as c:
                        staff_records = [dict(r) for r in c.execute(
                            "SELECT id, name, profession, facility FROM functional_staff WHERE active=1 ORDER BY name COLLATE NOCASE, id"
                        ).fetchall()]
                        trainee_records = [dict(r) for r in c.execute(
                            "SELECT id, name, profession, facility FROM trainees WHERE COALESCE(hidden,0)=0 AND COALESCE(status,'') NOT IN ('rejected','deleted') ORDER BY name COLLATE NOCASE, id"
                        ).fetchall()]
                    # Match both a facility's leaf name and legacy full hierarchy paths.
                    # Older records may store e.g. "Directorate - Department - Facility"
                    # in functional_staff.facility or trainees.facility, so comparing only
                    # the complete value to the leaf facility name hides valid people.
                    def _user_facility_key(value):
                        return " ".join(str(value or "").split()).casefold()

                    scoped_facility_keys = {_user_facility_key(fac) for fac in scoped_facilities}

                    def _person_matches_user_scope(facility_value):
                        """Match staff/trainees whether facility is stored as a leaf or a path."""
                        fac = str(facility_value or "").strip()
                        if not fac:
                            return False
                        fac_key = _user_facility_key(fac)
                        if fac_key in scoped_facility_keys:
                            return True

                        # Some older staff/trainee records store the administrative
                        # unit itself (e.g. "إدارة أولاد صقر") in facility instead
                        # of a facility leaf or a full hierarchy path. Treat an exact
                        # match to any explicitly selected scope level as in-scope.
                        _selected_scope_values = [
                            _user_facility_key(add_user_scope.get(k))
                            for k in (
                                "scope_authority", "scope_directorate_section",
                                "scope_administration", "scope_administration_section",
                                "scope_facility",
                            )
                            if _user_facility_key(add_user_scope.get(k))
                        ]
                        if fac_key in _selected_scope_values:
                            return True
                        if any(value and value in fac_key for value in _selected_scope_values):
                            return True

                        def _path_parts(value):
                            raw = re.split(r"\s*(?:→|➜|>|/|\s-\s|—|–)\s*", str(value or ""))
                            return [_user_facility_key(part) for part in raw if _user_facility_key(part)]

                        stored_parts = _path_parts(fac)
                        for rr in scoped_hierarchy_rows:
                            facility_leaf = _user_facility_key(rr.get("facility_name"))
                            if not facility_leaf:
                                continue
                            # Exact leaf match handles records saved as a facility name.
                            if fac_key == facility_leaf:
                                return True
                            # Legacy staff rows may contain a longer label/path or extra text.
                            if facility_leaf in fac_key or fac_key in facility_leaf:
                                return True
                            if trainee_matches_hierarchy(fac, rr):
                                return True
                            expected = [
                                _user_facility_key(rr.get(k))
                                for k in ("authority", "directorate_section", "administration", "administration_section", "facility_name")
                                if _user_facility_key(rr.get(k))
                            ]
                            pos = 0
                            matched = bool(expected)
                            for part in expected:
                                try:
                                    pos = stored_parts.index(part, pos) + 1
                                except ValueError:
                                    matched = False
                                    break
                            if matched:
                                return True
                            # Imported legacy values may use commas or omit arrows/separators.
                            if expected and all(part in fac_key for part in expected[-2:]):
                                return True
                        return False

                    # اربط قائمة المهن بكامل المسار الإداري المختار من روابط المهن، ثم اعرض
                    # الأفراد المطابقين للمهنة والمسار بجميع مستوياته، لا الإدارة وحدها.
                    with db() as c:
                        _profession_links_for_users = [dict(r) for r in c.execute(
                            "SELECT profession, scope_authority, scope_directorate_section, scope_administration, scope_administration_section, scope_facility FROM profession_hierarchy_links ORDER BY profession"
                        ).fetchall()]
                    _scope_column_map = {
                        "scope_authority": "authority",
                        "scope_directorate_section": "directorate_section",
                        "scope_administration": "administration",
                        "scope_administration_section": "administration_section",
                        "scope_facility": "facility_name",
                    }
                    _linked_professions_in_scope = set()
                    # اقرأ روابط المهنة حسب المسار الإداري المختار، لا حسب وجود فرد
                    # مطابق مسبقًا؛ فربط المهنة بالمستوى يجب أن يجعلها تظهر تلقائيًا.
                    # افحص جميع مستويات المسار المختار، بما فيها قسم الإدارة والمنشأة؛
                    # ولا تتجاهل الروابط الأعمق عند اختيار مستوى إداري أدنى.
                    _user_path_order = [
                        "scope_authority", "scope_directorate_section", "scope_administration",
                        "scope_administration_section", "scope_facility",
                    ]
                    _selected_user_path = {
                        field: str(add_user_scope.get(field) or "").strip()
                        for field in _user_path_order
                    }
                    _selected_stop_level = str(add_user_scope.get("_scope_level") or "")
                    _level_rank = {
                        "scope_authority": 0,
                        "scope_directorate_section": 1,
                        "scope_administration": 2,
                        "scope_administration_section": 3,
                        "scope_facility": 4,
                    }
                    for _link in _profession_links_for_users:
                        _profession_name = str(_link.get("profession") or "").strip()
                        if not _profession_name:
                            continue
                        _link_fields = [k for k in _user_path_order if str(_link.get(k) or "").strip()]
                        if not _link_fields:
                            continue
                        # اعرض المهن المرتبطة بالمستوى المختار أو بأي مستوى تابع له.
                        # مثال: عند اختيار الإدارة، نقبل روابط الإدارة نفسها وروابط أقسامها
                        # ومنشآتها، بشرط تطابق الإدارة والآباء المتاحين في الرابط.
                        # لا نشترط أن ينتهي الرابط عند مستوى التوقف بالضبط.
                        _matches_selected_path = True
                        _has_common_selected_level = False
                        for _field in _user_path_order:
                            _selected_value = _selected_user_path.get(_field, "")
                            _link_value = str(_link.get(_field) or "").strip()
                            if _selected_value and _link_value:
                                _has_common_selected_level = True
                                if _link_value != _selected_value:
                                    _matches_selected_path = False
                                    break
                        # لا تقبل رابطًا عامًا لجهة أعلى إذا لم يحدد المستوى الذي
                        # اختاره المستخدم؛ يجب أن يحتوي الرابط على قيمة هذا المستوى.
                        _required_level_value = _selected_user_path.get(_selected_stop_level, "")
                        _required_level_matches = (
                            _selected_stop_level in ("", "all")
                            or not _required_level_value
                            or str(_link.get(_selected_stop_level) or "").strip() == _required_level_value
                        )
                        if _matches_selected_path and _has_common_selected_level and _required_level_matches:
                            _linked_professions_in_scope.add(_profession_name)
                    _people_professions_in_scope = {
                        str(person.get("profession") or "").strip()
                        for person in (staff_records + trainee_records)
                        if str(person.get("profession") or "").strip()
                        and _person_matches_user_scope(person.get("facility"))
                    }
                    # A saved hierarchy link alone must not show a profession unless there
                    # is at least one matching person in the selected administrative scope.
                    _linked_professions_in_scope = {
                        profession for profession in _linked_professions_in_scope
                        if any(
                            str(person.get("profession") or "").strip() == profession
                            and _person_matches_user_scope(person.get("facility"))
                            for person in (staff_records + trainee_records)
                        )
                    }
                    # اعرض المهن المرتبطة بالمسار من جدول الربط، وأضف المهن المسجلة
                    # فعليًا للأشخاص داخل النطاق عند غياب/نقص روابط المهن. في قواعد البيانات
                    # القديمة قد تكون بيانات الأشخاص صحيحة بينما جدول الربط غير مكتمل؛
                    # الاقتصار على جدول الربط كان يؤدي لقائمة مهن فارغة.
                    people_professions = sorted(
                        _linked_professions_in_scope | _people_professions_in_scope,
                        key=str.casefold,
                    )
                    selected_people_profession = st.selectbox(
                        "المهنة المطلوبة للمستخدم:",
                        ["— اختر المهنة —"] + people_professions,
                        key="add_user_people_profession_filter_v2",
                    )
                    people_choices = {}
                    for person in staff_records:
                        fac = str(person.get("facility") or "").strip()
                        if _person_matches_user_scope(fac) and selected_people_profession != "— اختر المهنة —" and str(person.get("profession") or "").strip() == selected_people_profession:
                            label = f"👤 {person.get('name') or 'بدون اسم'} — {fac} — عامل رقم {person['id']}"
                            people_choices[label] = {"name": str(person.get("name") or "").strip(), "profession": str(person.get("profession") or "").strip(), "facility": fac, "source": "functional_staff", "source_id": int(person["id"])}
                    for person in trainee_records:
                        fac = str(person.get("facility") or "").strip()
                        if _person_matches_user_scope(fac) and selected_people_profession != "— اختر المهنة —" and str(person.get("profession") or "").strip() == selected_people_profession:
                            label = f"🎓 {person.get('name') or 'بدون اسم'} — {fac} — متدرب رقم {person['id']}"
                            people_choices[label] = {"name": str(person.get("name") or "").strip(), "profession": str(person.get("profession") or "").strip(), "facility": fac, "source": "trainees", "source_id": int(person["id"])}
                    if people_choices:
                        selected_person_label = st.selectbox("اسم المستخدم ومهنته من قاعدة البيانات:", ["— اختر شخصًا —"] + list(people_choices.keys()), key="add_user_person_from_db")
                        selected_person = people_choices.get(selected_person_label)
                        if selected_person:
                            st.info(f"الاسم: **{selected_person['name']}**  |  المهنة: **{selected_person['profession'] or 'غير محددة'}**  |  المنشأة: **{selected_person['facility']}**")
                    else:
                        selected_person = None
                        if selected_people_profession == "— اختر المهنة —":
                            st.info("اختر المهنة أولًا لعرض أسماء الأفراد المطابقين لجميع مستويات الهيكل الإداري المحددة.")
                        else:
                            st.warning("لا توجد أسماء مسجلة بهذه المهنة داخل المسار الإداري المختار. راجع ربط المهنة بمستوى الهيكل الصحيح، وتأكد من تطابق مهنة الفرد وموقعه الإداري.")
                else:
                    selected_person = None
                    st.warning("حدد نطاقًا إداريًا صالحًا قبل اختيار اسم المستخدم ومهنته.")

                saved_auto_credentials = st.session_state.get("last_created_hierarchy_user_credentials")
                if saved_auto_credentials:
                    st.success("تم إنشاء الحساب. بيانات الدخول للحساب الذي أُنشئ أخيرًا:")
                    st.text_input("الاسم الظاهر:", value=saved_auto_credentials.get("display_name", ""), disabled=True, key="last_created_hierarchy_display_name")
                    st.text_input("اسم الدخول:", value=saved_auto_credentials.get("username", ""), disabled=True, key="last_created_hierarchy_username")
                    st.text_input("كلمة المرور:", value=saved_auto_credentials.get("password", ""), disabled=True, key="last_created_hierarchy_password")
                    if st.button("إخفاء بيانات الدخول المحفوظة من الشاشة", key="dismiss_last_created_hierarchy_credentials"):
                        st.session_state.pop("last_created_hierarchy_user_credentials", None)
                        st.rerun()

                # Generate login credentials from the selected hierarchy person.
                # Keep the generated password stable while the same person is selected.
                generated_u_name = ""
                generated_u_pass = ""
                if selected_person:
                    base_login = re.sub(r"[^\w.-]+", "_", str(selected_person.get("name") or "").strip(), flags=re.UNICODE).strip("_.-")
                    base_login = base_login or f"user_{selected_person.get('source_id', 'new')}"
                    base_login = base_login[:48]
                    generated_u_name = base_login
                    suffix = 2
                    with db() as c:
                        while c.execute("SELECT 1 FROM users WHERE lower(trim(username))=lower(?) LIMIT 1", (generated_u_name,)).fetchone():
                            tail = f"_{suffix}"
                            generated_u_name = base_login[:max(1, 48-len(tail))] + tail
                            suffix += 1
                    password_state_key = f"auto_user_password_{selected_person.get('source')}_{selected_person.get('source_id')}"
                    if not st.session_state.get(password_state_key):
                        st.session_state[password_state_key] = secrets.token_urlsafe(12)
                    generated_u_pass = str(st.session_state[password_state_key])
                    st.info("سيُنقل الاسم المختار تلقائيًا إلى الاسم الظاهر، وسيُنشأ اسم دخول فريد وكلمة مرور عشوائية قوية. احتفظ ببيانات الدخول المعروضة بعد الحفظ.")
                    st.text_input("الاسم الظاهر في الحساب:", value=selected_person["name"], disabled=True, key=f"auto_display_{selected_person.get('source')}_{selected_person.get('source_id')}")
                    _auto_login_widget_key = f"auto_login_{selected_person.get('source')}_{selected_person.get('source_id')}"
                    _auto_password_widget_key = f"auto_password_{selected_person.get('source')}_{selected_person.get('source_id')}"
                    st.text_input("اسم الدخول (يمكنك تعديله):", value=generated_u_name, disabled=False, key=_auto_login_widget_key)
                    st.text_input("كلمة المرور (يمكنك تعديلها):", value=generated_u_pass, type="password", disabled=False, key=_auto_password_widget_key)
                else:
                    _auto_login_widget_key = None
                    _auto_password_widget_key = None
                with st.form("add_user_form_v2_db_person", clear_on_submit=False):
                    new_u_name = str(st.session_state.get(_auto_login_widget_key, generated_u_name) if _auto_login_widget_key else generated_u_name).strip()
                    new_u_pass = str(st.session_state.get(_auto_password_widget_key, generated_u_pass) if _auto_password_widget_key else generated_u_pass)
                    # The displayed permission level follows the selected person's profession.
                    # Keep the internal technical role at viewer: actual access is governed
                    # by the explicit module/subtab permissions below, never by job title text.
                    selected_profession_level = str((selected_person or {}).get("profession") or "").strip()
                    st.text_input(
                        "مستوى الصلاحية (مهنة الشخص المختار من الهيكل الوظيفي):",
                        value=selected_profession_level or "مهنة غير محددة",
                        disabled=True,
                        key=f"new_user_profession_permission_level_{(selected_person or {}).get('source', 'none')}_{(selected_person or {}).get('source_id', 'none')}",
                    )
                    new_u_role = "viewer"
                    st.caption("تظل صلاحيات الدخول الفعلية محددة من مربعات صلاحيات الأقسام والتبويبات أدناه.")
                    st.markdown("#### صلاحيات الأقسام والتبويبات الداخلية")
                    selected_modules_checkboxes = {}
                    selected_subtabs_checkboxes = {}
                    for mod_key, mod_desc in ALL_MENU_MODULES.items():
                        with st.container():
                            selected_modules_checkboxes[mod_key] = st.checkbox(f"السماح بالقسم الرئيسي: {mod_key}", value=False, key=f"new_main_perm_{mod_key}")
                            for tab_label in SUBTAB_PERMISSION_CATALOG.get(mod_key, []):
                                selected_subtabs_checkboxes[subtab_permission_key(mod_key, tab_label)] = st.checkbox(f"تبويب: {tab_label}", value=False, key=f"new_sub_perm_{mod_key}_{tab_label}")
                    add_user_submit = st.form_submit_button("➕ إضافة المستخدم ومنحه الصلاحيات", use_container_width=True)
                if add_user_submit:
                    scope_keys = ("scope_governorate", "scope_authority", "scope_directorate_section", "scope_center", "scope_administration", "scope_administration_section", "scope_facility")
                    scope_has_target = bool(add_user_scope.get("scope_all")) or any(str(add_user_scope.get(k) or "").strip() for k in scope_keys)
                    if not selected_person:
                        st.error("اختر اسم المستخدم ومهنته من قاعدة البيانات قبل الحفظ.")
                    elif not new_u_name or not new_u_pass:
                        st.error("اكتب اسم الدخول وكلمة المرور؛ ويمكنك تعديل القيم المنشأة تلقائيًا قبل الحفظ.")
                    elif not scope_has_target or not add_scope_valid:
                        st.error("حدد نطاقًا إداريًا صالحًا قبل حفظ المستخدم.")
                    else:
                        assigned_perms = [k for k, v in selected_modules_checkboxes.items() if v] + [k for k, v in selected_subtabs_checkboxes.items() if v]
                        add_user_scope = dict(add_user_scope)
                        add_user_scope.pop("_scope_denied", None)
                        if not assigned_perms:
                            st.warning("لم تُمنح أي صلاحيات؛ سيُنشأ الحساب دون إمكانية دخول أقسام الإدارة حتى تحدد صلاحياته.")
                        with db() as c:
                            try:
                                c.execute("INSERT INTO users(username, display_name, job_title, password_hash, role, permissions_json, hierarchy_scope_json, active, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                          (new_u_name.strip(), selected_person["name"], selected_person["profession"], hash_password(new_u_pass), new_u_role, json.dumps(assigned_perms, ensure_ascii=False), json.dumps(add_user_scope, ensure_ascii=False), 1, now()))
                                c.execute("INSERT INTO audit_logs(actor, action, entity, details, created_at) VALUES(?,?,?,?,?)", (str(st.session_state.get("username") or "system"), "create_user", new_u_name.strip(), f"display_name={selected_person['name']}; job_title={selected_person['profession']}; person_source={selected_person['source']}:{selected_person['source_id']}; role={new_u_role}; scope={json.dumps(add_user_scope, ensure_ascii=False)}; permissions_count={len(assigned_perms)}", now()))
                                st.session_state["last_created_hierarchy_user_credentials"] = {"display_name": selected_person["name"], "username": new_u_name.strip(), "password": new_u_pass}
                                st.success("✅ تم إنشاء المستخدم وربط اسمه ومهنته ببيانات الشخص المختار من قاعدة البيانات.")
                                st.rerun()
                            except sqlite3.IntegrityError:
                                st.error("اسم الدخول مستخدم بالفعل؛ اختر اسمًا آخر.")
        if selected_users_subtab == ":material/settings: الصلاحيات والحذف":
            if has_subtab_permission('👥 إدارة المستخدمين', '⚙ الصلاحيات والحذف'):
                st.markdown("#### 🏢 حدد الهيكل الإداري لإدارة صلاحيات المستخدمين أو حذفهم")
                manage_user_scope = hierarchy_scope_widget("عرض المستخدمين التابعين للنطاق الإداري:", "manage_users_hierarchy_scope_v1", max_level=None)
                with db() as c:
                    all_users = c.execute("SELECT id, username, display_name, job_title, role, permissions_json, hierarchy_scope_json, active, last_login FROM users WHERE role != 'admin' ORDER BY username").fetchall()
                all_users = _users_in_selected_hierarchy(all_users, manage_user_scope)
                if manage_user_scope.get("_scope_denied"):
                    st.info("اختر مستوى الهيكل الإداري أولًا لعرض المستخدمين التابعين له.")
                elif not all_users:
                    st.info("لا يوجد مستخدمون مرتبطون بالنطاق الإداري المختار.")
                else:
                    user_map = {f"{(u['display_name'] or u['username'])} — دخول: {u['username']} — {'نشط' if int(u['active'] or 0) else 'موقوف'}": u for u in all_users}
                    sel_user_label = st.selectbox("اختر المستخدم:", list(user_map.keys()))
                    target_user = user_map[sel_user_label]
                    st.caption(f"الحالة: {'نشط' if int(target_user['active'] or 0) else 'موقوف'} | الدور: {role_label(target_user['role'])} | آخر دخول: {target_user['last_login'] or 'لم يسجل دخولًا بعد'}")
                    st.caption("مهم: منح القسم الرئيسي يسمح بجميع تبويباته. للحصول على صلاحية محددة، اترك القسم الرئيسي دون تحديد واختر التبويبات المطلوبة فقط.")
                    try:
                        curr_user_perms = json.loads(target_user["permissions_json"]) if target_user["permissions_json"] else []
                    except (TypeError, ValueError):
                        curr_user_perms = []
                    try:
                        curr_hierarchy_scope = json.loads(target_user["hierarchy_scope_json"] or "{}")
                    except Exception:
                        curr_hierarchy_scope = {}
                    st.markdown("#### 🏥 نطاق الهيكل الإداري المسموح للمستخدم")
                    edit_scope_rows = get_hierarchy_linked_projection_rows(include_hidden=False)
                    existing_scope_level = "كل الهيكل الإداري"
                    if curr_hierarchy_scope.get("scope_administration"):
                        # User access administration is intentionally managed only down to the administration level.
                        existing_scope_level = "الإدارة"
                    elif curr_hierarchy_scope.get("scope_directorate_section"):
                        existing_scope_level = "قسم داخل المديرية"
                    elif curr_hierarchy_scope.get("scope_authority"):
                        existing_scope_level = "المديرية / الجهة"
                    edit_scope_levels = ["كل الهيكل الإداري", "المديرية / الجهة", "قسم داخل المديرية", "الإدارة"]
                    edit_scope_level = st.selectbox("نطاق صلاحية المستخدم (حتى مستوى الإدارة):", edit_scope_levels, index=edit_scope_levels.index(existing_scope_level), key=f"edit_user_scope_level_{target_user['id']}")
                    edit_user_scope = {"scope_governorate":"", "scope_authority":"", "scope_center":"", "scope_administration":"", "scope_facility":"", "scope_directorate_section":"", "scope_administration_section":""}
                    if edit_scope_level != "كل الهيكل الإداري":
                        auth_vals = hierarchy_ordered_unique(rr.get("authority") for rr in edit_scope_rows if rr.get("authority"))
                        if auth_vals:
                            old_value = str(curr_hierarchy_scope.get("scope_authority") or "")
                            idx = auth_vals.index(old_value) if old_value in auth_vals else 0
                            chosen_auth = st.selectbox("المديرية / الجهة المسموح بها:", auth_vals, index=idx, key=f"edit_user_scope_{target_user['id']}_authority")
                            edit_user_scope["scope_authority"] = chosen_auth
                            auth_rows = [rr for rr in edit_scope_rows if str(rr.get("authority") or "").strip() == chosen_auth]
                            if edit_scope_level == "قسم داخل المديرية":
                                vals = hierarchy_ordered_unique(rr.get("directorate_section") for rr in auth_rows if rr.get("directorate_section"))
                                if vals:
                                    old_value = str(curr_hierarchy_scope.get("scope_directorate_section") or "")
                                    idx = vals.index(old_value) if old_value in vals else 0
                                    edit_user_scope["scope_directorate_section"] = st.selectbox("قسم المديرية المسموح به:", vals, index=idx, key=f"edit_user_scope_{target_user['id']}_directorate_section")
                            elif edit_scope_level == "الإدارة":
                                vals = hierarchy_ordered_unique(rr.get("administration") for rr in auth_rows if rr.get("administration"))
                                if vals:
                                    old_value = str(curr_hierarchy_scope.get("scope_administration") or "")
                                    idx = vals.index(old_value) if old_value in vals else 0
                                    chosen_admin = st.selectbox("الإدارة المسموح بها:", vals, index=idx, key=f"edit_user_scope_{target_user['id']}_administration")
                                    edit_user_scope["scope_administration"] = chosen_admin
                                    # Preserve any legacy narrower sub-scope only when the same administration remains selected,
                                    # so editing permissions cannot accidentally widen an existing user's access.
                                    if str(curr_hierarchy_scope.get("scope_administration") or "").strip() == chosen_admin:
                                        edit_user_scope["scope_administration_section"] = str(curr_hierarchy_scope.get("scope_administration_section") or "")
                                        edit_user_scope["scope_facility"] = str(curr_hierarchy_scope.get("scope_facility") or "")
                    with st.form(f"edit_user_perms_{target_user['id']}", clear_on_submit=True):
                        st.markdown("#### حالة الحساب")
                        edit_user_active = st.checkbox("الحساب نشط ويسمح له بتسجيل الدخول", value=bool(int(target_user["active"] or 0)), key=f"edit_user_active_{target_user['id']}")
                        st.caption("إلغاء التحديد يوقف تسجيل الدخول فورًا، دون حذف بيانات المستخدم أو سجلاته.")
                        st.markdown("#### صلاحيات الأقسام والتبويبات الداخلية")
                        edit_checkboxes = {}
                        for mod_key, mod_desc in ALL_MENU_MODULES.items():
                            with st.container():
                                edit_checkboxes[mod_key] = st.checkbox(f"السماح بالقسم الرئيسي: {mod_key}", value=(mod_key in curr_user_perms), key=f"mod_chk_{target_user['id']}_{mod_key}")
                                for tab_label in SUBTAB_PERMISSION_CATALOG.get(mod_key, []):
                                    sub_key = subtab_permission_key(mod_key, tab_label)
                                    edit_checkboxes[sub_key] = st.checkbox(f"تبويب: {tab_label}", value=(sub_key in curr_user_perms or mod_key in curr_user_perms), key=f"sub_chk_{target_user['id']}_{mod_key}_{tab_label}")
                        c_save, c_del = st.columns(2)
                        with c_save:
                            save_btn = st.form_submit_button("💾 حفظ", use_container_width=True)
                        with c_del:
                            del_btn = st.form_submit_button("🗑 حذف المستخدم", use_container_width=True)
                        if save_btn:
                            new_assigned = [k for k, v in edit_checkboxes.items() if v]
                            scope_keys = ("scope_governorate", "scope_authority", "scope_directorate_section", "scope_center", "scope_administration", "scope_administration_section", "scope_facility")
                            scope_has_target = any(str(edit_user_scope.get(k) or "").strip() for k in scope_keys)
                            if not scope_has_target and edit_scope_level != "كل الهيكل الإداري":
                                st.error("لم يتم تحديد نطاق إداري صالح. لم تُحفظ التغييرات.")
                            else:
                                edit_user_scope["scope_all"] = bool(edit_scope_level == "كل الهيكل الإداري")
                                with db() as c:
                                    c.execute("UPDATE users SET permissions_json=?, hierarchy_scope_json=?, active=? WHERE id=?", (json.dumps(new_assigned, ensure_ascii=False), json.dumps(edit_user_scope, ensure_ascii=False), 1 if edit_user_active else 0, target_user["id"]))
                                record_user_admin_audit("update_user_access", target_user["username"], f"active={bool(edit_user_active)}; scope={json.dumps(edit_user_scope, ensure_ascii=False)}; permissions_count={len(new_assigned)}")
                                st.success("✅ تم تحديث الصلاحيات والنطاق وحالة الحساب.")
                                st.rerun()
                        if del_btn:
                            with db() as c:
                                c.execute("DELETE FROM users WHERE id=?", (target_user["id"],))
                            record_user_admin_audit("delete_user", target_user["username"], "تم حذف حساب المستخدم من شاشة إدارة المستخدمين")
                            st.success("✅ تم الحذف بنجاح!")
                            st.rerun()
        if selected_users_subtab == ":material/key: تعديل اسم وكلمة المرور":
            if has_subtab_permission('👥 إدارة المستخدمين', '🔑 تعديل اسم وكلمة المرور'):
                st.markdown("#### 🔐 تعديل بيانات المالك والمستخدمين")
                st.warning("تنبيه أمني: لا يتم قبول كلمة مرور الحساب المستهدف بدلًا من كلمة مرورك. يجب أن تكون مسجلًا بحساب المالك، وتأكيد كلمة مرور حساب المالك الحالي. لا توجد كلمة مرور افتراضية أو استثناء ثابت داخل شاشة التعديل.")
                st.markdown("#### 🏢 حدد الهيكل الإداري لتعديل بيانات حسابات المستخدمين")
                credentials_scope = hierarchy_scope_widget("عرض حسابات المستخدمين التابعة للنطاق الإداري:", "edit_credentials_hierarchy_scope_v1", max_level=None)
                with db() as c:
                    all_sys_users = c.execute("SELECT id, username, display_name, job_title, role, hierarchy_scope_json FROM users ORDER BY CASE WHEN role='admin' THEN 0 ELSE 1 END, username").fetchall()
                all_sys_users = _users_in_selected_hierarchy(all_sys_users, credentials_scope)
                if credentials_scope.get("_scope_denied"):
                    st.info("اختر مستوى الهيكل الإداري أولًا لعرض الحسابات التابعة له.")
                elif not all_sys_users:
                    st.info("لا توجد حسابات مستخدمين مرتبطة بالنطاق الإداري المختار.")
                else:
                    sys_user_choices = {f"{(u['display_name'] or u['username'])} — دخول: {u['username']} — الوظيفة: {(u['job_title'] or role_label(u['role']))} — الصلاحية: {role_label(u['role'])}": u for u in all_sys_users}
                    with st.form("edit_credentials_form_v2", clear_on_submit=True):
                        sel_target_user_label = st.selectbox("اختر الحساب المراد تعديله:", list(sys_user_choices.keys()))
                        chosen_target = sys_user_choices[sel_target_user_label]
                        new_display_name = st.text_input("الاسم الظاهر:", value=(chosen_target["display_name"] or chosen_target["username"]))
                        new_username_input = st.text_input("اسم الدخول الجديد:", value=chosen_target["username"])
                        new_job_title_input = st.text_input("الوظيفة / المسمى الوظيفي:", value=(chosen_target["job_title"] or ""), placeholder="مثال: مدير إدارة، طبيب، فني معمل")
                        current_password_input = st.text_input("كلمة مرور حساب المالك المسجل دخوله حاليًا للتأكيد:", type="password", value="")
                        new_password_input = st.text_input("كلمة المرور الجديدة (اتركها فارغة للاحتفاظ بالحالية):", type="password", value="")
                        submit_credentials = st.form_submit_button("🔒 تحديث بيانات الحساب", use_container_width=True)
                    if submit_credentials:
                        new_display_clean = new_display_name.strip()
                        new_uname_clean = new_username_input.strip()
                        new_job_title_clean = new_job_title_input.strip()
                        if not current_password_input:
                            st.warning("يرجى إدخال كلمة مرور المالك الحالية للتأكيد.")
                        elif not new_display_clean or not new_uname_clean:
                            st.error("الاسم الظاهر واسم الدخول لا يمكن أن يكونا فارغين.")
                        elif new_password_input and len(new_password_input) < 8:
                            st.error("كلمة المرور الجديدة يجب ألا تقل عن 8 أحرف أو أرقام.")
                        else:
                            with db() as c:
                                actor_user = c.execute("SELECT * FROM users WHERE username=? AND active=1", (st.session_state.username,)).fetchone()


                                chosen_row = c.execute("SELECT * FROM users WHERE id=?", (chosen_target["id"],)).fetchone()
                                is_authorized_owner = bool(actor_user and actor_user["role"] == "admin" and verify_password(current_password_input, actor_user["password_hash"]))
                                if not is_authorized_owner:
                                    st.error("تعذر التحقق: كلمة مرور المالك الحالية غير صحيحة، أو أن الجلسة ليست جلسة مالك.")
                                elif not chosen_row:
                                    st.error("الحساب المحدد لم يعد موجودًا. حدّث الصفحة ثم أعد المحاولة.")
                                else:
                                    try:
                                        old_username_for_audit = str(chosen_row["username"])
                                        if new_password_input:
                                            c.execute("UPDATE users SET username=?, display_name=?, job_title=?, password_hash=? WHERE id=?", (new_uname_clean, new_display_clean, new_job_title_clean, hash_password(new_password_input), chosen_target["id"]))
                                        else:
                                            c.execute("UPDATE users SET username=?, display_name=?, job_title=? WHERE id=?", (new_uname_clean, new_display_clean, new_job_title_clean, chosen_target["id"]))
                                        c.commit()
                                        record_user_admin_audit("update_credentials", new_uname_clean, f"previous_username={old_username_for_audit}; display_name_updated=true; job_title_updated=true; password_changed={bool(new_password_input)}")
                                        is_editing_self = int(chosen_target["id"]) == int(actor_user["id"])
                                        if is_editing_self:
                                            st.session_state.logged_in = False
                                            st.session_state.username = ""
                                            st.session_state.role = ""
                                            st.session_state.permissions = []
                                            st.success("تم تحديث بيانات المالك بنجاح. سجّل الدخول باستخدام اسم الدخول وكلمة المرور الجديدة.")
                                            st.rerun()
                                        else:
                                            st.success("تم تحديث بيانات الحساب والوظيفة بنجاح. لم تتغير جلسة المالك.")
                                            st.rerun()
                                    except sqlite3.IntegrityError:
                                        st.error("اسم الدخول الجديد مستخدم بالفعل؛ اختر اسمًا آخر.")

        if selected_users_subtab == ":material/build: إدارة أسماء الصلاحيات":
            if has_subtab_permission('👥 إدارة المستخدمين', '🛠 إدارة أسماء الصلاحيات'):
                st.markdown("#### 🛠 تعديل اسم الصلاحية أو إضافة صلاحية جديدة")
                st.caption("تغيير الاسم هنا يغيّر الاسم الظاهر فقط، ولا يغيّر صلاحيات الوصول. صلاحيات الوصول الفعلية تُضبط من تبويب «الصلاحيات والحذف». لا يمكن إنشاء أو تعديل مفتاح مالك المنصة من هذه الشاشة.")
                role_labels_now = get_role_labels()
                editable_role_keys = [k for k in role_labels_now if k != "admin"]
                if editable_role_keys:
                    role_to_edit = st.selectbox("اختر الصلاحية لتعديل اسمها:", editable_role_keys, format_func=lambda k: role_labels_now.get(k, k), key="role_label_edit_select")
                    with st.form("edit_role_label_form"):
                        updated_role_label = st.text_input("اسم الصلاحية الجديد:", value=role_labels_now.get(role_to_edit, role_to_edit), max_chars=80)
                        save_role_label = st.form_submit_button("💾 حفظ اسم الصلاحية")
                    if save_role_label:
                        cleaned_label = updated_role_label.strip()
                        if not cleaned_label:
                            st.error("اكتب اسمًا للصلاحية.")
                        else:
                            with db() as c:
                                c.execute("INSERT INTO role_labels(role_key, role_label) VALUES(?, ?) ON CONFLICT(role_key) DO UPDATE SET role_label=excluded.role_label", (role_to_edit, cleaned_label))
                            st.success("تم تحديث اسم الصلاحية.")
                            st.rerun()
                else:
                    st.info("لا توجد صلاحيات قابلة للتعديل.")
                st.divider()
                st.markdown("##### ➕ إضافة صلاحية جديدة")
                with st.form("add_custom_role_form"):
                    new_role_label = st.text_input("اسم الصلاحية الجديدة:", placeholder="مثال: مشرف التدريب", max_chars=80)
                    st.caption("بعد إنشاء الصلاحية، اخترها عند إضافة المستخدم، ثم حدّد له الشاشات المسموح بها من تبويب «الصلاحيات والحذف».")
                    add_role_submit = st.form_submit_button("➕ إنشاء الصلاحية")
                if add_role_submit:
                    cleaned_new_label = new_role_label.strip()
                    existing_labels_norm = {v.strip().casefold() for v in role_labels_now.values()}
                    if not cleaned_new_label:
                        st.error("اكتب اسم الصلاحية الجديدة.")
                    elif cleaned_new_label.casefold() in existing_labels_norm:
                        st.error("اسم الصلاحية موجود بالفعل.")
                    else:
                        new_role_key = "custom_" + secrets.token_hex(6)
                        with db() as c:
                            c.execute("INSERT INTO role_labels(role_key, role_label) VALUES(?, ?)", (new_role_key, cleaned_new_label))
                        st.success("تم إنشاء الصلاحية. ستظهر في قائمة مستوى الصلاحية عند إضافة مستخدم جديد.")
                        st.rerun()

    elif selected_menu == "🧾 سجل التدقيق":
        st.subheader("🧾 سجل التدقيق")
        with db() as c:
            df_audit = _read_sql_query("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 100", c)
        st.dataframe(df_audit, use_container_width=True, hide_index=True)

def admin_dashboard():
    """Measure full admin-page render time to identify slow sections in Cloud logs."""
    _perf_started = time.perf_counter()
    _perf_section = str(
        st.session_state.get("active_admin_tab")
        or st.session_state.get("admin_selected_menu")
        or st.session_state.get("selected_menu")
        or "admin_dashboard"
    )[:80]
    try:
        return _admin_dashboard_impl()
    finally:
        _perf_elapsed = time.perf_counter() - _perf_started
        if _perf_elapsed >= 1.0:
            print(f"[PERF][RENDER] section={_perf_section!r} elapsed={_perf_elapsed:.2f}s")


def trainee_portal():
    with db() as c:
        tr = c.execute("SELECT * FROM trainees WHERE id=? AND hidden=0", (st.session_state.trainee_id,)).fetchone()
    if not tr:
        st.session_state.trainee_id = ""
        st.rerun()
    header()
    if tr["status"] == "pending":
        st.markdown("""
        <div style="background: linear-gradient(135deg, #064e3b, #047857); color: #ffffff; padding: 35px; border-radius: 16px; text-align: center; box-shadow: 0 4px 15px rgba(0,0,0,0.1); margin-top: 40px; font-family: 'Cairo', sans-serif;">
            <div style="font-size: 26px; font-weight: 900; margin-bottom: 10px;">⏳ حسابك في انتظار اعتماد الإدارة</div>
            <p style="font-size: 15px; color: #d1fae5;">جاري تحديث الصفحة تلقائياً حتى يتم اعتمادك وتفعيل الاختبار...</p>
        </div>
        """, unsafe_allow_html=True)


        if st.button("🔄 تحديث الصفحة يدوياً", use_container_width=True):
            st.rerun()
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("🚪 تسجيل الخروج", use_container_width=True):
            st.session_state.trainee_id = ""
            st.session_state.pop("trainee_template_override", None)
            st.rerun()
        return

    assigned_tpl_id = tr["assigned_template_id"]
    override_tpl_id = st.session_state.get("trainee_template_override")
    if str(st.session_state.get("trainee_id") or "") != str(tr["id"] or ""):
        override_tpl_id = None

    # Login may discover a valid scheduled template even when the trainee's
    # assigned_template_id is empty or stale. Honor that session-scoped discovery,
    # but re-check active status, profession, hierarchy and schedule on every rerun.
    effective_tpl_id = override_tpl_id or assigned_tpl_id
    with db() as c:
        matching_template = c.execute(
            "SELECT * FROM exam_templates WHERE id=? AND active=1",
            (effective_tpl_id,),
        ).fetchone() if effective_tpl_id else None

    trainee_schedule = None
    if matching_template:
        if (
            not template_matches_profession(dict(matching_template), tr["profession"])
            or not template_matches_trainee_hierarchy(dict(matching_template), tr["id"])
        ):
            matching_template = None
        else:
            trainee_schedule = get_schedule_for_trainee(tr["id"], matching_template["id"])
            if not trainee_schedule:
                matching_template = None

    # If the discovered override became invalid, try the database assignment as a
    # safe fallback. Never bypass the same profession/hierarchy/schedule checks.
    if matching_template is None and override_tpl_id and str(override_tpl_id) != str(assigned_tpl_id or "") and assigned_tpl_id:
        with db() as c:
            fallback_template = c.execute(
                "SELECT * FROM exam_templates WHERE id=? AND active=1",
                (assigned_tpl_id,),
            ).fetchone()
        if fallback_template and template_matches_profession(dict(fallback_template), tr["profession"]) and template_matches_trainee_hierarchy(dict(fallback_template), tr["id"]):
            fallback_schedule = get_schedule_for_trainee(tr["id"], fallback_template["id"])
            if fallback_schedule:
                matching_template = fallback_template
                trainee_schedule = fallback_schedule
                effective_tpl_id = assigned_tpl_id

    if matching_template:
        # Keep the selected, validated template consistent through Streamlit reruns.
        st.session_state["trainee_template_override"] = int(matching_template["id"])

    is_exam_open = False
    if matching_template:
        t_dict = dict(matching_template)
        start_t = trainee_schedule.get("start_time") if trainee_schedule else None
        end_t = trainee_schedule.get("end_time") if trainee_schedule else None
        if start_t and end_t:
            try:
                dt_now = now_cairo()
                dt_start = datetime.fromisoformat(str(start_t))
                dt_end = datetime.fromisoformat(str(end_t))

                if dt_start.tzinfo is None:
                    dt_start = dt_start.replace(tzinfo=CAIRO_TZ)
                else:
                    dt_start = dt_start.astimezone(CAIRO_TZ)
                if dt_end.tzinfo is None:
                    dt_end = dt_end.replace(tzinfo=CAIRO_TZ)
                else:
                    dt_end = dt_end.astimezone(CAIRO_TZ)
                if dt_start <= dt_now <= dt_end:
                    is_exam_open = True
            except (TypeError, ValueError):
                pass

    if not is_exam_open:

        upcoming_schedule = trainee_schedule if matching_template else None
        upcoming_start = None
        upcoming_end = None
        if matching_template:
            try:
                if upcoming_schedule and upcoming_schedule.get("start_time") and upcoming_schedule.get("end_time"):
                    upcoming_start = datetime.fromisoformat(str(upcoming_schedule["start_time"]))
                    upcoming_end = datetime.fromisoformat(str(upcoming_schedule["end_time"]))
                    if upcoming_start.tzinfo is None:
                        upcoming_start = upcoming_start.replace(tzinfo=CAIRO_TZ)
                    if upcoming_end.tzinfo is None:
                        upcoming_end = upcoming_end.replace(tzinfo=CAIRO_TZ)
            except Exception:
                upcoming_schedule = None
        if upcoming_start and upcoming_end and now_cairo() < upcoming_start:
            start_label = upcoming_start.astimezone(CAIRO_TZ).strftime("%Y-%m-%d %I:%M %p").replace("AM", "صباحاً").replace("PM", "مساءً")
            st.markdown(f"""
            <div style="background:linear-gradient(135deg,#1e3a8a,#2563eb);color:white;padding:32px;border-radius:16px;text-align:center;margin:35px auto;max-width:900px;font-family:'Cairo',sans-serif">
              <div style="font-size:28px;font-weight:900">⏳ الامتحان لم يبدأ بعد</div>
              <div style="font-size:18px;margin-top:12px">سيُفتح الامتحان تلقائياً في الموعد المحدد</div>
              <div style="font-size:17px;margin-top:8px">موعد البدء: <b>{esc(start_label)}</b> — بتوقيت مصر</div>
              <div style="margin-top:10px;font-size:14px">يمكنك تحديث الموعد يدويًا دون الحاجة إلى تسجيل الخروج.</div>
            </div>
            """, unsafe_allow_html=True)

            if st.button("🔄 تحديث الموعد", key="trainee_refresh_upcoming", use_container_width=True):
                st.rerun()
        elif upcoming_end and now_cairo() > upcoming_end:
            st.warning("انتهت فترة إتاحة الامتحان المحددة لهذا النموذج. يرجى مراجعة الإدارة.")

        else:
            st.markdown("""
            <div style="background: linear-gradient(135deg, #064e3b, #047857); color: #ffffff; padding: 45px; border-radius: 16px; text-align: center; box-shadow: 0 6px 20px rgba(0,0,0,0.15); border: 3px solid #059669; margin-top: 50px; margin-bottom: 30px; font-family: 'Cairo', sans-serif;">
                <div style="font-size: 34px; font-weight: 900; letter-spacing: 1px;">🚫 لا يوجد امتحانات متوفرة الان</div>
                <div style="font-size:16px;margin-top:12px">اضغط على «تحديث الصفحة الآن» للتحقق من الموعد مرة أخرى.</div>
            </div>
            """, unsafe_allow_html=True)


            refresh_col, home_col = st.columns(2)
            with refresh_col:
                if st.button("🔄 تحديث الصفحة الآن", key="trainee_refresh_no_exam", use_container_width=True):
                    st.rerun()
            with home_col:
                if st.button("🏠 العودة للشاشة الرئيسية", key="trainee_home_no_exam", use_container_width=True):
                    st.session_state.trainee_id = ""
                    st.session_state.pop("exam_session_id", None)
                    st.rerun()
    else:
        t_dict = dict(matching_template)
        tpl_name_str = t_dict.get("name", "اختبار معتمد")
        exam_type_str = t_dict.get("exam_type", "قبل التدريب")
        start_t = trainee_schedule.get("start_time") if trainee_schedule else None
        end_t = trainee_schedule.get("end_time") if trainee_schedule else None
        st.markdown(f"""
        <div style="background-color: #059669; color: #ffffff; padding: 20px; border-radius: 12px; text-align: center; box-shadow: 0 4px 15px rgba(0,0,0,0.1); margin: 15px auto; max-width: 900px; border: 2px solid #34d399;">
            <h2 style="margin: 0 0 6px 0; font-size: 20px; font-weight: 900; color: #ffffff;">نظام تقييم واختبار العاملين بالأمراض المتوطنة</h2>
            <p style="margin: 0; font-size: 14px; color: #d1fae5;">المتدرب: <b>{esc(tr["name"])}</b> &nbsp;|&nbsp; الوظيفة: <b>{esc(tr['profession'] if tr['profession'] is not None else '')}</b> &nbsp;|&nbsp; الاختبار المخصص: <b>{esc(tpl_name_str)}</b> [{esc(exam_type_str)}]</p>
        </div>
        """, unsafe_allow_html=True)
        with st.container(border=True):
            format_s = format_12h(start_t)
            format_e = format_12h(end_t)
            col_s1, col_s2 = st.columns(2)
            with col_s1:
                st.markdown(f"🟢 **وقت البدء:**\n`{format_s}`")
            with col_s2:
                st.markdown(f"🔴 **و وقت النهاية:**\n`{format_e}`")
        st.success("🟢 **الاختبار مفتوح ومتاح الآن للتنفيذ!**")
        exam_stage_choice = exam_type_str
        if exam_type_str == "قبل وبعد التدريب (نفس النموذج)":
            exam_stage_choice = st.radio("حدد مرحلة أداء النموذج نفسه:", ["قبل التدريب", "بعد التدريب"], horizontal=True, key=f"exam_stage_choice_{tr['id']}_{matching_template['id']}")
            st.caption("يمكن أداء النموذج نفسه قبل التدريب وبعده. تُسجَّل كل مرحلة منفصلة للمقارنة بين النتائج.")
        try:
            sid = start_session(tr["id"], matching_template["id"], exam_stage_choice)
            st.session_state.exam_session_id = sid
            st.rerun()
        except Exception as e:
            if "لديك اختبار نشط بالفعل" in str(e):
                with db() as c:
                    active_s = c.execute("SELECT id FROM exam_sessions WHERE trainee_id=? AND status='active' LIMIT 1", (tr["id"],)).fetchone()
                if active_s:
                    st.session_state.exam_session_id = active_s["id"]
                    st.rerun()
            else:
                st.error(str(e))
    st.markdown("<br>", unsafe_allow_html=True)
    col_space1, col_btn, col_space2 = st.columns([1, 2, 1])
    with col_btn:
        if st.button("🚪 تسجيل الخروج", use_container_width=True):
            st.session_state.trainee_id = ""
            st.session_state.pop("trainee_template_override", None)
            st.rerun()



# No forced periodic reruns: refresh only on user action or normal Streamlit interaction.

def render_readonly_trainee_exam_review(session_id):
    """Show the trainee's own submitted exam and selected answers read-only until review expiry; never expose answer key."""
    with db() as c:
        session = c.execute("SELECT s.*, t.name trainee_name, t.facility, e.name template_name FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id LEFT JOIN exam_templates e ON e.id=s.template_id WHERE s.id=? AND t.hidden=0", (int(session_id),)).fetchone()
        if not session:
            st.warning("نموذج المراجعة غير متاح.")
            return
        enforce_session_access_or_raise(session_id, c)
        expiry_raw = session["review_expires_at"]
        if not expiry_raw:

            try:
                tpl = c.execute("SELECT duration_minutes FROM exam_templates WHERE id=?", (session["template_id"],)).fetchone()
                mins = max(1, int(tpl["duration_minutes"] or 60)) if tpl else 60
                sub_dt = datetime.fromisoformat(session["submitted_at"] or session["expires_at"])
                if sub_dt.tzinfo is None: sub_dt = sub_dt.replace(tzinfo=CAIRO_TZ)
                expiry_raw = (sub_dt + timedelta(minutes=mins)).isoformat(timespec="seconds")
                c.execute("UPDATE exam_sessions SET review_expires_at=? WHERE id=? AND review_expires_at IS NULL", (expiry_raw, int(session_id)))
            except Exception:
                expiry_raw = None
        try:
            review_expiry = datetime.fromisoformat(expiry_raw) if expiry_raw else None
            if review_expiry and review_expiry.tzinfo is None: review_expiry = review_expiry.replace(tzinfo=CAIRO_TZ)
        except Exception:
            review_expiry = None
        if not review_expiry or now_cairo() >= review_expiry:
            st.info("انتهت مدة عرض نموذج الامتحان الخاص بك.")
            return
        rows = c.execute("SELECT eq.position, eq.selected_option, eq.is_correct, eq.option_order_json, q.question, q.options_json, q.answer FROM exam_questions eq JOIN questions q ON q.id=eq.question_id WHERE eq.session_id=? ORDER BY eq.position", (int(session_id),)).fetchall()
        trainee_name = session["trainee_name"]
        template_name = session["template_name"] or "الاختبار"
    remaining = max(0, int((review_expiry - now_cairo()).total_seconds()))
    st.markdown(f"""<div style="border:2px solid #0f766e;border-radius:12px;padding:16px;margin:12px 0;background:#f0fdfa;color:#134e4a;text-align:center">
    <h3>📘 مراجعة إجابات امتحانك</h3><b>المتدرب:</b> {esc(trainee_name)} &nbsp; | &nbsp; <b>النموذج:</b> {esc(template_name)}<br>
    <b>متبقي لعرض النموذج:</b> <span id="review-timer">{remaining // 60:02d}:{remaining % 60:02d}</span><br><small>الإجابة الخضراء صحيحة، والحمراء إجابتك الخاطئة.</small></div>""", unsafe_allow_html=True)

    components.html(f"""<script>(function(){{let s={remaining};const el=window.parent.document.getElementById('review-timer');function tick(){{if(s<=0){{if(el)el.textContent='00:00';return;}}if(el)el.textContent=String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0');s--;setTimeout(tick,1000);}}tick();}})();</script>""", height=0)
    for idx, row in enumerate(rows, start=1):
        try: opts = json.loads(row["options_json"] or "[]")
        except Exception: opts = []
        try: order = json.loads(row["option_order_json"] or "[]")
        except Exception: order = list(range(len(opts)))
        if sorted(order) != list(range(len(opts))): order = list(range(len(opts)))
        selected = row["selected_option"]
        try:
            correct_answer = int(row["answer"]) if row["answer"] is not None else None
        except Exception:
            correct_answer = None
        option_lines=[]
        for oi in order:
            chosen = selected is not None and int(oi) == int(selected)
            correct = correct_answer is not None and int(oi) == correct_answer
            if correct:
                bg, border, label = "#d1fae5", "#059669", "✓ الإجابة الصحيحة"
            elif chosen and not correct:
                bg, border, label = "#fee2e2", "#dc2626", "✗ إجابتك غير صحيحة"
            else:
                bg, border, label = "#fff", "#d1d5db", ""
            suffix = f" <b>— {label}</b>" if label else ""
            option_lines.append(f"<div style='padding:8px 10px;margin:4px 0;border:2px solid {border};border-radius:6px;background:{bg}'>{'☑' if chosen else '☐'} {esc(opts[oi] if oi < len(opts) else '')}{suffix}</div>")
        qtext = clean_question_text(row["question"] or "")
        status = "إجابة صحيحة" if int(row["is_correct"] or 0) == 1 else "إجابة خاطئة أو لم تتم الإجابة"
        status_color = "#047857" if int(row["is_correct"] or 0) == 1 else "#b91c1c"
        st.markdown(f"<div style='border:1px solid #cbd5e1;border-radius:10px;padding:12px;margin:10px 0'><b>السؤال {idx}:</b> {esc(qtext)}<div style='color:{status_color};font-weight:800;margin:6px 0'>{status}</div>{''.join(option_lines)}</div>", unsafe_allow_html=True)

@st.cache_data(ttl=3600, show_spinner=False, max_entries=5000)
def _cached_exam_question_payload(database_url, question_id):
    """Cache immutable question text/options by question ID across ALL exam sessions."""
    with db() as conn:
        row = conn.execute(
            "SELECT id, question, options_json FROM questions WHERE id=?",
            (int(question_id),),
        ).fetchone()
    return dict(row) if row else None


def exam_interface(session_id):
    header()
    with db() as c:
        session = c.execute("""SELECT s.*, t.facility, t.id AS scoped_trainee_id, t.name AS scoped_trainee_name,
                                    et.start_time AS legacy_scheduled_start_time, et.end_time AS legacy_scheduled_end_time
                             FROM exam_sessions s
                             JOIN trainees t ON t.id=s.trainee_id
                             LEFT JOIN exam_templates et ON et.id=s.template_id
                             WHERE s.id=? AND t.hidden=0""", (int(session_id),)).fetchone()
        if not session:
            st.error("جلسة الاختبار غير موجودة أو غير متاحة.")
            return

        enforce_session_access_or_raise(session_id, c)
        if session["status"] != "active":
            st.error("هذه الجلسة غير نشطة أو تم تسليمها بالفعل.")
            return

    # Reconcile the timer against the last server heartbeat before rendering.
    # If the deadline has passed, continue to the normal submit_session() branch below.
    heartbeat_state = _heartbeat_exam_session(session_id)
    with db() as c:
        session = c.execute("SELECT s.*, t.facility, t.id AS scoped_trainee_id, t.name AS scoped_trainee_name, et.start_time AS legacy_scheduled_start_time, et.end_time AS legacy_scheduled_end_time FROM exam_sessions s JOIN trainees t ON t.id=s.trainee_id LEFT JOIN exam_templates et ON et.id=s.template_id WHERE s.id=? AND t.hidden=0", (int(session_id),)).fetchone()
        if not session or session["status"] != "active":
            st.error("هذه الجلسة غير نشطة أو تم تسليمها بالفعل.")
            return

        # The schedule was validated before this active session was created. On resume,
        # do not re-check the schedule window: its end time must not invalidate an
        # already-started attempt. The persisted session expiry remains authoritative.
        try:
            exam_expiry = datetime.fromisoformat(session["expires_at"])
            if exam_expiry.tzinfo is None:
                exam_expiry = exam_expiry.replace(tzinfo=CAIRO_TZ)
        except Exception:
            exam_expiry = now_cairo() - timedelta(seconds=1)
        exam_is_expired = now_cairo() >= exam_expiry
        # Question text/options (including any Base64 image) are immutable during
        # an attempt, so load them once into Streamlit's shared server cache.
        # Read only the tiny selected-answer state on every rerun.
        answer_state_rows = c.execute(
            "SELECT id, question_id, position, option_order_json, selected_option "
            "FROM exam_questions WHERE session_id=? ORDER BY position",
            (int(session_id),),
        ).fetchall()

    # The payload cache is keyed by the BANK question ID, not the exam session.
    # If 50 trainees receive the same questions, each question image/text is fetched
    # from Supabase once per app worker/cache lifetime, not once per trainee.
    database_url = _supabase_db_url()
    rows = []
    for state_row in answer_state_rows:
        payload = _cached_exam_question_payload(database_url, int(state_row["question_id"]))
        if not payload:
            continue
        item = dict(state_row)
        item["question"] = payload.get("question") or ""
        item["options_json"] = payload.get("options_json") or "[]"
        rows.append(item)


    st.markdown(
        f"<div style='position:sticky;top:0;z-index:9999;background:rgba(255,255,255,.96);border:1px solid #b91c1c;color:#991b1b;padding:8px;text-align:center;font-weight:800;pointer-events:none;'>نسخة مخصصة للمتدرب: {esc(session['scoped_trainee_name'])} | رقم الجلسة: {int(session_id)} | يمنع تداول محتوى الاختبار</div>",
        unsafe_allow_html=True,
    )
    components.html("""<script>(function(){try{const d=window.parent.document;if(d.__examCopyGuard)return;d.__examCopyGuard=true;d.addEventListener('contextmenu',e=>e.preventDefault(),true);d.addEventListener('copy',e=>e.preventDefault(),true);d.addEventListener('cut',e=>e.preventDefault(),true);d.addEventListener('selectstart',e=>e.preventDefault(),true);d.addEventListener('keydown',e=>{if((e.ctrlKey||e.metaKey)&&['c','x','s','p','u','a'].includes((e.key||'').toLowerCase()))e.preventDefault();if(e.key==='PrintScreen'){e.preventDefault();}} ,true);const st=d.createElement('style');st.textContent='body{-webkit-user-select:none!important;user-select:none!important;-webkit-touch-callout:none!important} input,textarea{user-select:none!important}';d.head.appendChild(st);}catch(e){}})();</script>""", height=0)
    _deadline_iso = exam_expiry.isoformat(timespec="seconds")
    _render_exam_countdown(session_id, _deadline_iso)
    if exam_is_expired:
        st.warning("انتهى الوقت المحدد للاختبار. يتم الآن اعتماد الإجابات المحفوظة تلقائياً.")
        auto_result = submit_session(session_id)
        if auto_result is not None:
            st.session_state.last_result_id = int(session_id)
            st.session_state.exam_session_id = None
            st.rerun()
        return

    st.markdown("""<style>
    /* Keep every answer choice on its own vertical row in the live exam UI. */
    div[data-testid="stRadio"] [role="radiogroup"],
    div[data-testid="stRadio"] div[role="radiogroup"] {
        display: flex !important;
        flex-direction: column !important;
        align-items: stretch !important;
        gap: 0.35rem !important;
        width: 100% !important;
    }
    div[data-testid="stRadio"] [role="radiogroup"] > label,
    div[data-testid="stRadio"] [role="radiogroup"] label {
        display: flex !important;
        flex-direction: row !important;
        align-items: flex-start !important;
        width: 100% !important;
        max-width: 100% !important;
        white-space: normal !important;
        margin-inline: 0 !important;
    }
    div[data-testid="stRadio"] [role="radiogroup"] label > div:last-child,
    div[data-testid="stRadio"] [role="radiogroup"] label p {
        white-space: normal !important;
        overflow-wrap: anywhere !important;
        word-break: normal !important;
    }
    </style>""", unsafe_allow_html=True)
    answered = 0
    for idx, row in enumerate(rows, start=1):
        try:
            opts = json.loads(row["options_json"])
        except Exception:
            opts = ["نعم", "لا"]
        try:
            order = json.loads(row["option_order_json"])
            if sorted(order) != list(range(len(opts))):
                order = list(range(len(opts)))
        except Exception:
            order = list(range(len(opts)))
        disp_opts = [opts[i] for i in order]
        # Radio values are display positions, not option text. This prevents duplicate
        # option labels from mapping to the wrong original answer index.
        curr_idx = None
        if row["selected_option"] is not None:
            try:
                curr_idx = order.index(int(row["selected_option"]))
            except (ValueError, TypeError, OverflowError):
                curr_idx = None
        # Image questions are stored as IMAGE:<data-uri> followed optionally by the question text.
        # Never render the base64 payload as visible text in the exam interface.
        raw_question = str(row["question"] or "")
        image_src, image_question_text = split_image_question(raw_question)
        if raw_question.startswith("IMAGE:"):
            if image_src:
                st.markdown(
                    f'<div style="text-align:center;margin:10px 0 8px 0;">'
                    f'<img src="{esc(image_src)}" alt="صورة السؤال" '
                    f'style="display:block;max-width:100%;max-height:360px;height:auto;object-fit:contain;margin:0 auto;border-radius:8px;" />'
                    f'</div>',
                    unsafe_allow_html=True,
                )
            display_question_text = image_question_text
        else:
            display_question_text = raw_question
        question_text = esc(clean_question_text(display_question_text))
        if question_text:
            st.markdown(f'<div class="question"><strong style="color:#065f46;">({idx})</strong> {question_text}</div>', unsafe_allow_html=True)
        elif not (raw_question.startswith("IMAGE:") and image_src):
            st.markdown(f'<div class="question"><strong style="color:#065f46;">({idx})</strong> تعذر عرض نص السؤال.</div>', unsafe_allow_html=True)
        choice = st.radio(
            "اختر الإجابة:",
            options=list(range(len(disp_opts))),
            format_func=lambda display_index, _opts=disp_opts: str(_opts[display_index]),
            index=curr_idx,
            key=f"q_{row['id']}",
            label_visibility="collapsed",
            disabled=exam_is_expired,
            horizontal=False,
        )
        if choice is not None and not exam_is_expired:
            try:
                sel = int(order[int(choice)])
            except (IndexError, TypeError, ValueError, OverflowError):
                continue

            # Critical performance fix: Streamlit reruns the whole exam after each
            # radio selection. Only write to PostgreSQL when this answer actually
            # changed; the old code issued an UPDATE for every answered question on
            # every rerun, making large exams very slow and risking delayed saves.
            try:
                previous_sel = int(row["selected_option"]) if row["selected_option"] is not None else None
            except (TypeError, ValueError, OverflowError):
                previous_sel = None

            if previous_sel != sel:
                with db() as c:
                    c.execute("""UPDATE exam_questions
                                 SET selected_option=?, is_correct=CASE WHEN ?=(SELECT answer FROM questions WHERE id=question_id) THEN 1 ELSE 0 END
                                 WHERE id=? AND session_id=? AND EXISTS (
                                     SELECT 1 FROM exam_sessions s
                                     WHERE s.id=? AND s.status='active'
                                       AND julianday(s.expires_at) > julianday(?)
                                 )""", (sel, sel, int(row["id"]), int(session_id), int(session_id), now_cairo().isoformat(timespec="seconds")))
            answered += 1
    st.progress(answered / len(rows) if rows else 0)
    if st.button("تسليم الاختبار نهائياً", use_container_width=True):
        res = submit_session(session_id)
        if res is not None:
            st.session_state.last_result_id = int(session_id)
            st.session_state.exam_session_id = None
            st.rerun()





# --- Mandatory read-only Supabase startup validation -------------------------
# The production app must use one persistent database. These checks only read
# connection/schema metadata; they never create, reset, seed, or delete records.
if not _supabase_db_url():
    st.error(
        "إعداد SUPABASE_DB_URL غير موجود. تم إيقاف تشغيل البرنامج لمنع استخدام "
        "قاعدة محلية فارغة أو حفظ البيانات في مكان مختلف."
    )
    st.stop()

_validate_supabase_readonly()
try:
    init_db()
except Exception as _db_startup_error:
    st.error(
        "فشل فحص قاعدة Supabase أو الجداول المطلوبة. لم يتم تعديل البيانات، "
        "وتم إيقاف التشغيل لحمايتها."
    )
    st.code(str(_db_startup_error))
    st.stop()

# Isolate interactive pages as Streamlit fragments.
# On supported versions, changing a widget inside the active page reruns only that
# page instead of re-executing the entire 11k-line script and its startup/routing code.
# Explicit st.rerun() calls are intentionally preserved for login/logout, route changes,
# exam transitions, and operations that require a fresh full-page state.
if hasattr(st, "fragment"):
    # Do not wrap exam_interface in an outer fragment: it renders its own
    # timer fragment, and nesting the whole exam page can cause the exam route
    # to remain in a loading/rerun state on some deployed Streamlit versions.
    # Keep the other large pages isolated as fragments.
    admin_dashboard = st.fragment(admin_dashboard)
    trainee_portal = st.fragment(trainee_portal)
    verification_portal_view = st.fragment(verification_portal_view)
    login_portal = st.fragment(login_portal)

if st.session_state.get("show_verification_portal", False):
    verification_portal_view()

    if st.button("🔙 العودة للبوابة الرئيسية"):
        st.session_state.show_verification_portal = False
        st.rerun()

elif st.session_state.get("exam_session_id"):
    exam_interface(st.session_state.exam_session_id)

elif st.session_state.get("trainee_id") and not st.session_state.get("logged_in", False):
    if st.session_state.get("last_result_id"):
        sid = st.session_state.last_result_id

        try:
            enforce_session_access_or_raise(sid)
        except PermissionError:
            st.session_state.last_result_id = None
            st.error("لا يمكنك الوصول إلى نتيجة تخص متدربًا آخر.")
            st.stop()

        header()

        with db() as c:
            result_row = c.execute(
                """
                SELECT s.*, t.name AS trainee_name, e.duration_minutes
                FROM exam_sessions s
                JOIN trainees t ON t.id = s.trainee_id
                LEFT JOIN exam_templates e ON e.id = s.template_id
                WHERE s.id = ?
                """,
                (int(sid),)
            ).fetchone()

        if not result_row:
            st.error("تعذر العثور على نتيجة الاختبار.")
            st.stop()

        if int(result_row["passed"] or 0) == 1:
            st.success(
                f"🎉 ألف مبروك يا {esc(result_row['trainee_name'])}! "
                "لقد اجتزت الاختبار بنجاح."
            )
            st.balloons()
        else:
            st.warning(
                f"💪 حظ أوفر المرة القادمة يا "
                f"{esc(result_row['trainee_name'])}. "
                "لا تيأس، واصل التعلم والمحاولة."
            )

        st.caption(
            "تم تسليم الاختبار أو اعتماده تلقائيًا عند انتهاء الوقت. "
            "نموذج الامتحان التالي للعرض فقط، ولن يؤثر على النتيجة."
        )

        components.html(
            """<script>
            (function() {
                try {
                    const d = window.parent.document;
                    d.addEventListener('contextmenu', e => e.preventDefault(), true);
                    d.addEventListener('copy', e => e.preventDefault(), true);
                    d.addEventListener('cut', e => e.preventDefault(), true);
                    d.addEventListener('selectstart', e => e.preventDefault(), true);
                    d.addEventListener('keydown', e => {
                        if ((e.ctrlKey || e.metaKey) &&
                            ['c','x','s','p','u','a'].includes(
                                (e.key || '').toLowerCase()
                            )) {
                            e.preventDefault();
                        }
                        if (e.key === 'PrintScreen') e.preventDefault();
                    }, true);

                    const st = d.createElement('style');
                    st.textContent =
                        'body{-webkit-user-select:none!important;' +
                        'user-select:none!important;' +
                        '-webkit-touch-callout:none!important}';
                    d.head.appendChild(st);
                } catch (e) {}
            })();
            </script>""",
            height=0
        )

        render_readonly_trainee_exam_review(sid)

        score = float(result_row["score"] or 0)
        max_score = float(result_row["max_score"] or 0)
        percent = float(result_row["percent"] or 0)

        st.markdown(
            f"""
            <div style="
                border:3px solid #0e7490;
                border-radius:16px;
                padding:22px;
                margin:18px 0;
                text-align:center;
                background:linear-gradient(135deg,#ecfeff,#cffafe);
                color:#164e63;
            ">
                <div style="font-size:22px;font-weight:900">
                    النتيجة النهائية
                </div>
                <div style="font-size:30px;font-weight:900;margin:8px 0">
                    {score:g} / {max_score:g}
                </div>
                <div style="font-size:22px;font-weight:800">
                    النسبة: {percent:.1f}%
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        if st.button("العودة للرئيسية"):
            st.session_state.trainee_id = ""
            st.session_state.last_result_id = None
            st.rerun()

    else:
        trainee_portal()

elif not st.session_state.get("logged_in", False):
    login_portal()

else:
    admin_dashboard()

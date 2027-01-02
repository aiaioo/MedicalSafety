"""The single persistence boundary for case_manager.

Every other module (app.py above all) talks to *this* module only -- never
to psycopg2, SQL, or a filesystem path directly. In return, this module
promises to speak in the same plain dicts/lists/strings the rest of the app
already works with (the exact shapes storage/*.json used to hold), never in
rows, cursors, or paths. That's the whole point: swapping what's behind this
module (a different database, a different blob store) later means editing
this one file, not any of app.py's routes.

Two things live here, both "persistence":
  - structured data, in PostgreSQL (see db/schema.sql and db/migrations/
    for the tables) -- documents' metadata, annotations, snippet metadata,
    reports, cases, causes, allegations, and users with their sign-in
    sessions and per-object access roles.
  - the binary bytes for uploaded documents and cropped snippets, via
    db/storage_backend.py's swappable backend (local disk today) -- this
    module is the only thing that ever touches that backend, keyed by a
    storage key it derives from a row's own id columns (never a stored
    path -- see storage_backend.py's module docstring).

The docx->pdf render cache (rendering a Word doc as a PDF for viewing) is a
derived, disposable artifact, not data -- it lives in a plain local
directory here and is never modeled in PostgreSQL.

Every function below either returns plain JSON-shaped Python values (or
None / a bool for a not-found / existence check) or raises StorageError for
a genuine persistence-layer problem (no database configured, no PDF
conversion tool installed). Callers translate StorageError into whatever
HTTP error shape they want; this module doesn't know about Flask.
"""

from __future__ import annotations

import base64
import io
import json
import os
import secrets
import string
import uuid
from collections.abc import Collection
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

import encryptor
import psycopg2
import psycopg2.errors
import psycopg2.extensions
import psycopg2.extras
import split_plan
from psycopg2.pool import ThreadedConnectionPool

from db.storage_backend import (
    LocalFilesystemStorage, document_storage_key, get_storage_backend, owner_dir_name,
    snippet_storage_key,
)


class StorageError(Exception):
    """A persistence-layer problem, as opposed to a caller passing a bad id
    (those are reported via a None/False return, not an exception)."""


# ---------------------------------------------------------------------------
# Connection handling. One small pool for the whole process; every public
# function below opens a cursor, does its work as a single transaction, and
# gives the connection back -- callers never see a connection or cursor.
# ---------------------------------------------------------------------------

_pool: ThreadedConnectionPool | None = None
# Kept open while idle. A new connection works out the plans of the access views afresh, which takes tens of
# milliseconds; one in use has much of that to hand.
_POOL_KEPT, _POOL_MOST = 4, 10


class _Connection(psycopg2.extensions.connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.prepared = set()  # names of the statements this session has prepared (they outlast a rollback)


def _get_pool() -> ThreadedConnectionPool:
    global _pool
    if _pool is None:
        dsn = os.environ.get("DATABASE_URL", "postgresql:///case_manager")
        try:
            _pool = ThreadedConnectionPool(_POOL_KEPT, _POOL_MOST, dsn, connection_factory=_Connection)
        except psycopg2.OperationalError as exc:
            raise StorageError(f"Could not connect to the database ({dsn}): {exc}") from exc
    return _pool


class _Cursor:
    """`with _cursor() as cur:` runs one transaction: commits on a clean
    exit, rolls back on any exception, always returns the connection to the
    pool."""

    def __enter__(self):
        self._pool = _get_pool()
        self._conn = self._pool.getconn()
        self._conn.autocommit = False
        self._cur = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        return self._cur

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._cur.close()
            self._pool.putconn(self._conn)
        return False


def _cursor() -> _Cursor:
    return _Cursor()


class DocumentLocked(Exception):
    """A change refused because the document is being split into smaller ones (see split_document below);
    the message says so."""


def _require_unlocked(cur, document_id: str) -> None:
    """Raises DocumentLocked if the document is being split. Takes a shared lock on the document's row for the
    rest of the transaction: the job that starts a split updates that row, so it waits for changes already in
    flight, and any change that starts after it sees the flag. A change therefore can't slip in once the split
    has begun."""
    cur.execute("SELECT splitting FROM documents WHERE id = %s FOR SHARE", (document_id,))
    row = cur.fetchone()
    if row is not None and row["splitting"]:
        raise DocumentLocked("This document is being split into smaller documents, so it can't be changed right now.")


class DeleteBlocked(Exception):
    """A delete refused because something still depends on the object; the
    message says what. Every delete_* below checks this inside the same
    transaction as the delete, after locking the object's row (FOR UPDATE):
    a concurrent insert that references the row takes a conflicting lock via
    its foreign key, so the check and the delete can't be interleaved with
    a new dependent."""


def _item_creators(cur, table: str, parent_column: str, parent_id: str) -> dict[str, int | None]:
    """{item id: who added it} for a parent's existing items, read before a
    save rewrites them, so the rewrite can keep each item's creator."""
    cur.execute(f"SELECT id, created_by FROM {table} WHERE {parent_column} = %s", (parent_id,))  # noqa: S608 (fixed names)
    return {r["id"]: r["created_by"] for r in cur.fetchall()}


def _items_flagged(cur, flag: str, table: str, parent_column: str, parent_id: str) -> set[str]:
    cur.execute(f"SELECT id FROM {table} WHERE {parent_column} = %s AND {flag}", (parent_id,))  # noqa: S608 (fixed names)
    return {r["id"] for r in cur.fetchall()}


def user_names(user_ids) -> dict[int, str]:
    """{user id: full name, else email} for these (positive) user ids."""
    ids = [i for i in set(user_ids) if i and i > 0]
    if not ids:
        return {}
    with _cursor() as cur:
        cur.execute("SELECT id, full_name, email FROM users WHERE id = ANY(%s)", (ids,))
        return {u["id"]: _dec_text(u["full_name"]) or _dec_text(u["email"]) for u in cur.fetchall()}


def _lock(cur, table: str, object_id: str) -> bool:
    cur.execute(f"SELECT 1 FROM {table} WHERE id = %s FOR UPDATE", (object_id,))  # noqa: S608 (fixed table names)
    return cur.fetchone() is not None


def _refuse_if_any(cur, sql: str, params: tuple, message: str) -> None:
    cur.execute(sql, params)
    if cur.fetchone() is not None:
        raise DeleteBlocked(message)


def _iso(value) -> str:
    """A stored TIMESTAMPTZ comes back from psycopg2 as a datetime -- render
    it the same way app.py's own datetime.now(timezone.utc).isoformat()
    calls always have, so callers never see a shape difference from the old
    JSON files."""
    if value is None:
        return ""
    return value.isoformat()


def _doc_family(doc_type: str | None) -> str:
    """documents.doc_type distinguishes .doc/.docx on disk; every place that
    used to read this back out of JSON only ever saw the collapsed "pdf" /
    "docx" family (see app.py's own normalize_type), so that's what's
    reflected outward here too."""
    return "docx" if doc_type in ("doc", "docx") else "pdf"


def _exists(table: str, row_id: str) -> bool:
    with _cursor() as cur:
        cur.execute(f"SELECT 1 FROM {table} WHERE id = %s", (row_id,))  # noqa: S608 (table is always a literal below)
        return cur.fetchone() is not None


# The causes/cases a report or source is associated with (the report_causes /
# report_cases / source_causes / source_cases tables), as two id arrays --
# spliced into a SELECT over reports (alias r) or documents (alias d).
_LINKED_IDS_SQL = """
    ARRAY(SELECT l.cause_id FROM {table_prefix}_causes l WHERE l.{key} = {alias}.id ORDER BY l.created_at) AS cause_ids,
    ARRAY(SELECT l.case_id FROM {table_prefix}_cases l WHERE l.{key} = {alias}.id ORDER BY l.created_at) AS case_ids
"""


# ---------------------------------------------------------------------------
# Documents (metadata) + their bytes
# ---------------------------------------------------------------------------

def _document_location(document_id: str) -> tuple[str, str | None] | None:
    """(doc_type, storage owner folder) -- everything needed to build a
    document's or its snippets' storage keys -- or None if there's no such
    document."""
    with _cursor() as cur:
        cur.execute("SELECT doc_type, storage_owner FROM documents WHERE id = %s", (document_id,))
        row = cur.fetchone()
    return (row["doc_type"], row["storage_owner"]) if row else None


def _cause_owner_dir(cur, link: tuple[str, str], fallback_user_id: int) -> str:
    """The storage folder for a document uploaded for `link` = ("cause" |
    "case", id): the owner of that cause's users.storage_dir (of the case's
    cause). The uploader stands in only if the cause has no owner row."""
    kind, target_id = link
    cause_id = target_id
    if kind == "case":
        cur.execute("SELECT cause_id FROM cases WHERE id = %s", (target_id,))
        row = cur.fetchone()
        cause_id = row["cause_id"] if row else None
    cur.execute(
        """
        SELECT u.storage_dir FROM user_causes uc JOIN users u ON u.id = uc.user_id
        WHERE uc.cause_id = %s AND uc.role = 'owner' ORDER BY uc.created_at, u.id LIMIT 1
        """,
        (cause_id,),
    )
    row = cur.fetchone()
    if row is None:
        cur.execute("SELECT storage_dir FROM users WHERE id = %s", (fallback_user_id,))
        row = cur.fetchone()
    return row["storage_dir"]


def list_documents(user_id: int) -> list[dict]:
    """Every uploaded source document this user has any role on, id-sorted
    -- {"id", "type", "title", "description", "role", "created_by", "cause_ids", "case_ids", "snippet_count",
    "annotated"}."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT d.id, d.doc_type, d.title, d.description, d.rotation_rev, d.text_kind, d.created_by, us.role, {links},
                   (SELECT count(*) FROM snippets s WHERE s.document_id = d.id) AS snippet_count,
                   EXISTS (SELECT 1 FROM document_annotations a WHERE a.document_id = d.id) AS annotated
            FROM documents d JOIN eff_user_sources us ON us.document_id = d.id AND us.user_id = %s
            ORDER BY d.id
            """.format(links=_LINKED_IDS_SQL.format(table_prefix="source", key="document_id", alias="d")),
            (user_id,),
        )
        rows = cur.fetchall()
    return [
        {"id": r["id"], "type": r["doc_type"], "title": _dec_text(r["title"]), "description": _dec_text(r["description"]),
         "rev": r["rotation_rev"], "role": r["role"], "created_by": r["created_by"], "text_kind": r["text_kind"],
         "cause_ids": list(r["cause_ids"]), "case_ids": list(r["case_ids"]),
         "snippet_count": r["snippet_count"], "annotated": r["annotated"]}
        for r in rows
    ]


def added_since(document_ids, when: datetime) -> set[str]:
    """Those of these documents that were added after `when`."""
    with _cursor() as cur:
        cur.execute("SELECT id FROM documents WHERE id = ANY(%s) AND created_at > %s", (list(document_ids), when))
        return {r["id"] for r in cur.fetchall()}


def page_counts(document_ids) -> dict[str, int]:
    """{id: number of pages} of those that have been counted."""
    with _cursor() as cur:
        cur.execute("SELECT id, page_count FROM documents WHERE id = ANY(%s) AND page_count IS NOT NULL",
                    (list(document_ids),))
        return {r["id"]: r["page_count"] for r in cur.fetchall()}


def set_page_count(document_id: str, count: int) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE documents SET page_count = %s WHERE id = %s", (count, document_id))


def set_document_text_kind(document_id: str, kind: str, rev: int) -> None:
    """Records whether the document's PDF has text (see db/migrations/068). `rev` is get_document_rev() from before
    it was read, so that a file replaced meanwhile isn't labelled with what the old one was."""
    with _cursor() as cur:
        cur.execute("UPDATE documents SET text_kind = %s WHERE id = %s AND rotation_rev = %s", (kind, document_id, rev))


def get_document_rev(document_id: str) -> int:
    """How many page rotations the document has had (0 if none, or no such document)."""
    with _cursor() as cur:
        cur.execute("SELECT rotation_rev FROM documents WHERE id = %s", (document_id,))
        row = cur.fetchone()
        return row["rotation_rev"] if row else 0


def rotate_document_page(document_id: str, page: int, annotations: list) -> list:
    """Turns one page of the document's PDF by 180 degrees, in place. Everything stored as fractions of
    the displayed page moves with it: the page's annotations (returned, turned) and its snippets' crop
    rectangles, so each snippet still frames the same content. Bumps the document's rotation counter."""
    import pikepdf
    with _cursor() as cur:
        _require_unlocked(cur, document_id)
    key = _document_pdf_key(document_id)
    backend = get_storage_backend()
    with backend.open_read(key) as f, pikepdf.open(f) as pdf:
        if not 1 <= page <= len(pdf.pages):
            raise StorageError("Page out of range")
        pg = pdf.pages[page - 1]
        pg.obj["/Rotate"] = (int(pg.obj.get("/Rotate", 0)) + 180) % 360
        out = io.BytesIO()
        pdf.save(out)
    backend.write_bytes(key, out.getvalue())

    turned = []
    for a in annotations:
        a = dict(a)
        if a.get("kind") == "freehand":
            a["points"] = [[1 - px, 1 - py] for px, py in a["points"]]
        else:
            a["x"], a["y"] = 1 - a["x"] - a["w"], 1 - a["y"] - a["h"]
            if a.get("kind") == "text":
                a["rot"] = (a.get("rot", 0) + 180) % 360  # the writing turns with the page
        turned.append(a)
    set_page_annotations(document_id, page, turned)
    with _cursor() as cur:
        cur.execute(
            "UPDATE snippets SET rect_x = 1 - rect_x - rect_w, rect_y = 1 - rect_y - rect_h, "
            # A snippet turned to be upright stays upright: its print now runs the other way on the page.
            "turn = CASE WHEN turn = 0 THEN 0 ELSE (turn + 180) %% 360 END "
            "WHERE document_id = %s AND page_number = %s", (document_id, page))
        cur.execute("UPDATE documents SET rotation_rev = rotation_rev + 1 WHERE id = %s", (document_id,))
    return turned


def _pre_ocr_key(pdf_key: str) -> str:
    return pdf_key[:-len(".pdf")] + ".preocr.pdf"


def _blocks_key(pdf_key: str) -> str:
    return pdf_key[:-len(".pdf")] + ".blocks.json"


def get_ocr_blocks(document_id: str) -> dict:
    """The blocks OCR read, {0-based page as a string: {"rotation": ..., "blocks": [...]}}; empty if none."""
    backend = get_storage_backend()
    key = _blocks_key(_document_pdf_key(document_id))
    return json.loads(backend.read_bytes(key))["pages"] if backend.exists(key) else {}


def _ocr_output_key(document_id: str, name: str) -> str:
    return f"{_document_pdf_key(document_id)[:-len('.pdf')]}.ocr/{name}"


def ocr_output_write(document_id: str, name: str, data: bytes) -> None:
    """Stores one of the files OCR returned, encrypted."""
    get_storage_backend().write_bytes(_ocr_output_key(document_id, name), data)


def ocr_output_read(document_id: str, name: str) -> bytes:
    return get_storage_backend().read_bytes(_ocr_output_key(document_id, name))


def ocr_output_delete(document_id: str, names: list[str]) -> None:
    for name in names:
        get_storage_backend().delete(_ocr_output_key(document_id, name))


def ocr_output_names(document_id: str) -> list[str]:
    """The files kept from this document's OCR."""
    backend = get_storage_backend()
    key = _blocks_key(_document_pdf_key(document_id))
    return json.loads(backend.read_bytes(key)).get("files", []) if backend.exists(key) else []


def may_redo_ocr(document_id: str) -> bool:
    """For a document OCR'd before blocks were kept: it may be OCR'd once more, from its pre-OCR original."""
    return (has_pre_ocr_original(document_id)
            and not get_storage_backend().exists(_blocks_key(_document_pdf_key(document_id))))


def _ocr_temp_key(document_id: str, name: str) -> str:
    """A working file of an OCR job, in a temporary folder of the folder the document's files are kept under."""
    return f"{_document_pdf_key(document_id).rsplit('/documents/', 1)[0]}/ocr_tmp/{document_id}.{name}.pdf"


def ocr_temp_write(document_id: str, name: str, chunks) -> None:
    """Stores a working file of an OCR job, encrypted as the chunks arrive."""
    get_storage_backend().write_stream(_ocr_temp_key(document_id, name), chunks)


def ocr_temp_open(document_id: str, name: str):
    """The working file as a seekable decrypting file object (close it when done)."""
    return get_storage_backend().open_read(_ocr_temp_key(document_id, name))


def ocr_temp_delete(document_id: str, *names: str) -> None:
    for name in names:
        get_storage_backend().delete(_ocr_temp_key(document_id, name))


# The text of a document's pages, kept beside its PDF (encrypted like it) so that it is taken out only once. See
# ai_materials.page_texts, which says what is in it.
def _page_text_key(pdf_key: str) -> str:
    return f"{pdf_key[:-len('.pdf')]}.text.json"


def page_text_stamp(document_id: str) -> str:
    """Changes whenever the document's PDF does."""
    return get_storage_backend().stamp(_document_pdf_key(document_id))


def page_text_load(document_id: str) -> dict:
    key = _page_text_key(_document_pdf_key(document_id))
    backend = get_storage_backend()
    return json.loads(backend.read_bytes(key)) if backend.exists(key) else {}


def page_text_save(document_id: str, kept: dict) -> None:
    get_storage_backend().write_bytes(_page_text_key(_document_pdf_key(document_id)), json.dumps(kept).encode("utf-8"))


def page_text_delete(document_id: str) -> None:
    """Nothing to do for a document that has gone: delete_document removes its file."""
    location = _document_location(document_id)
    if location is not None and location[0] == "pdf":
        get_storage_backend().delete(_page_text_key(document_storage_key(document_id, "pdf", location[1])))


def _chunks(f):
    while chunk := f.read(1 << 20):
        yield chunk


def replace_document_pdf(document_id: str, temp_name: str, expected_rev: int, blocks: bytes) -> None:
    """Makes the OCR working file `temp_name` the document's PDF; it must have the same pages, as annotations and
    snippets are kept. `blocks` (see get_ocr_blocks) is stored beside it. The file it replaces is kept as the pre-OCR original (the first one only, if done again).
    Refused if the document has gone, is being split, or has had a page rotated since `expected_rev` was read. The
    row stays locked while the files are written, a chunk at a time, and each appears whole or not at all."""
    key = _document_pdf_key(document_id)
    backend = get_storage_backend()
    with _cursor() as cur:
        cur.execute("SELECT splitting, rotation_rev, pre_ocr_original FROM documents WHERE id = %s FOR UPDATE",
                    (document_id,))
        row = cur.fetchone()
        if row is None:
            raise StorageError("The document has been deleted")
        if row["splitting"] or row["rotation_rev"] != expected_rev:
            raise StorageError("The document was changed in the meantime, so it has been left as it was")
        if not row["pre_ocr_original"]:
            with backend.open_read(key) as old:
                backend.write_stream(_pre_ocr_key(key), _chunks(old))
        backend.write_bytes(_blocks_key(key), blocks)
        with ocr_temp_open(document_id, temp_name) as new:
            backend.write_stream(key, _chunks(new))
        cur.execute("UPDATE documents SET rotation_rev = rotation_rev + 1, pre_ocr_original = TRUE, text_kind = NULL WHERE id = %s",
                    (document_id,))


def has_pre_ocr_original(document_id: str) -> bool:
    with _cursor() as cur:
        cur.execute("SELECT pre_ocr_original FROM documents WHERE id = %s", (document_id,))
        row = cur.fetchone()
    return bool(row and row["pre_ocr_original"])


def open_pre_ocr_original(document_id: str):
    return get_storage_backend().open_read(_pre_ocr_key(_document_pdf_key(document_id)))


def document_exists(document_id: str) -> bool:
    return _exists("documents", document_id)


def get_document_type(document_id: str) -> str | None:
    with _cursor() as cur:
        cur.execute("SELECT doc_type FROM documents WHERE id = %s", (document_id,))
        row = cur.fetchone()
        return row["doc_type"] if row else None


def get_document_title(document_id: str) -> str:
    with _cursor() as cur:
        cur.execute("SELECT title FROM documents WHERE id = %s", (document_id,))
        row = cur.fetchone()
    return _dec_text(row["title"]) if row and row["title"] else document_id


def set_document_title(document_id: str, title: str) -> None:
    with _cursor() as cur:
        _require_unlocked(cur, document_id)
        cur.execute("UPDATE documents SET title = %s WHERE id = %s", (_enc_text(title), document_id))


def get_document_description(document_id: str) -> str:
    with _cursor() as cur:
        cur.execute("SELECT description FROM documents WHERE id = %s", (document_id,))
        row = cur.fetchone()
    return _dec_text(row["description"]) if row else ""


def set_document_description(document_id: str, description: str) -> None:
    with _cursor() as cur:
        _require_unlocked(cur, document_id)
        cur.execute("UPDATE documents SET description = %s WHERE id = %s", (_enc_text(description), document_id))


def create_document(document_id: str, doc_type: str, data: bytes, owner_id: int, link: tuple[str, str]) -> None:
    """Registers a freshly uploaded document: writes its bytes via the
    storage backend, then -- in one transaction -- its row (title defaults
    to its own id, matching the old doc_meta fallback; created by `owner_id`),
    its uploader's ownership, and its first association, `link` = ("cause" | "case", id).
    The bytes go under the owner of that cause (see _cause_owner_dir), a
    folder fixed on the row from then on."""
    with _cursor() as cur:
        owner = _cause_owner_dir(cur, link, owner_id)
    get_storage_backend().write_bytes(document_storage_key(document_id, doc_type, owner), data)
    with _cursor() as cur:
        cur.execute(
            "INSERT INTO documents (id, doc_type, title, storage_owner, created_by) VALUES (%s, %s, %s, %s, %s)",
            (document_id, doc_type, _enc_text(document_id), owner, owner_id),
        )
        _grant(cur, owner_id, "source", document_id, "owner")
        _link(cur, "source", document_id, *link)


def create_document_streaming(document_id: str, doc_type: str, chunks, owner_id: int, link: tuple[str, str],
                              validate=None, editor_id: int | None = None, title: str = "") -> None:
    """Like create_document, but the bytes arrive as an iterable of chunks and are encrypted as they
    come, so the file is never held whole in memory (or on disk unencrypted). `validate`, if given,
    is called with a seekable decrypting file object once everything is stored; if it raises, the
    stored file is removed and nothing is registered. `editor_id`, if given, is the uploader when the document is
    registered as owned by someone else: they are recorded as its creator and keep editing rights on it."""
    with _cursor() as cur:
        owner = _cause_owner_dir(cur, link, owner_id)
    backend = get_storage_backend()
    key = document_storage_key(document_id, doc_type, owner)
    backend.write_stream(key, chunks)
    try:
        if validate is not None:
            with backend.open_read(key) as f:
                validate(f)
        with _cursor() as cur:
            cur.execute(
                "INSERT INTO documents (id, doc_type, title, storage_owner, created_by) VALUES (%s, %s, %s, %s, %s)",
                (document_id, doc_type, _enc_text(title or document_id), owner,
                 owner_id if editor_id is None else editor_id),
            )
            _grant(cur, owner_id, "source", document_id, "owner")
            if editor_id is not None and editor_id != owner_id:
                _grant(cur, editor_id, "source", document_id, "editor")
            _link(cur, "source", document_id, *link)
    except BaseException:
        backend.delete(key)
        raise


def get_document_creator(document_id: str) -> int | None:
    """Id of the user who uploaded the document (a split document's parts keep it); None if unknown."""
    with _cursor() as cur:
        cur.execute("SELECT created_by FROM documents WHERE id = %s", (document_id,))
        row = cur.fetchone()
    return row["created_by"] if row else None


def document_cause_owner_ids(document_id: str) -> list[int]:
    """User ids of the owners of the causes the document sits under (directly, or through a case)."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT uc.user_id FROM user_causes uc WHERE uc.role = 'owner' AND uc.cause_id IN (
                SELECT cause_id FROM source_causes WHERE document_id = %s
                UNION SELECT c.cause_id FROM source_cases sc JOIN cases c ON c.id = sc.case_id WHERE sc.document_id = %s)
            """,
            (document_id, document_id),
        )
        return [r["user_id"] for r in cur.fetchall()]


def transfer_document_ownership(document_id: str, from_user_id: int, to_user_id: int) -> None:
    """Makes `to_user_id` the document's owner; the previous owner stays on as an editor."""
    with _cursor() as cur:
        _grant(cur, to_user_id, "source", document_id, "owner")
        _grant(cur, from_user_id, "source", document_id, "editor")


def delete_document(document_id: str) -> None:
    """Removes a document's row plus its file (and any docx->pdf render
    cache entry). Refused while it has annotations or snippets, is linked
    to a hearing, is the source of a report, or is in an annexure -- deleting it would
    silently cut those references."""
    location = _document_location(document_id)
    if location is None:
        return
    doc_type, owner = location
    # Found now, while the document's row still says where its files are.
    outputs = [_ocr_output_key(document_id, n) for n in ocr_output_names(document_id)] if doc_type == "pdf" else []
    with _cursor() as cur:
        if not _lock(cur, "documents", document_id):
            return
        _refuse_if_any(cur, "SELECT 1 FROM documents WHERE id = %s AND splitting", (document_id,),
                       "Cannot delete a document while it is being split.")
        _refuse_if_any(cur, "SELECT 1 FROM document_annotations WHERE document_id = %s LIMIT 1",
                       (document_id,), "Cannot delete a document that has annotations. Remove them first.")
        _refuse_if_any(cur, "SELECT 1 FROM snippets WHERE document_id = %s LIMIT 1", (document_id,),
                       "Cannot delete a document that has snippets. Remove them first.")
        _refuse_if_any(cur, "SELECT 1 FROM hearing_documents WHERE document_id = %s LIMIT 1", (document_id,),
                       "Cannot delete a document that is linked to a hearing")
        _refuse_if_any(cur, "SELECT 1 FROM reports WHERE source_document_id = %s LIMIT 1", (document_id,),
                       "Cannot delete a document that is the source of a report")
        _refuse_if_any(cur, "SELECT 1 FROM report_annexure_documents WHERE document_id = %s LIMIT 1", (document_id,),
                       "Cannot delete a document that is included in an annexure. Remove it from the annexure first.")
        cur.execute("DELETE FROM documents WHERE id = %s", (document_id,))
    # The row goes first: if that fails nothing is lost, and if the file
    # delete fails afterwards the worst case is a stray file, never a row
    # whose file is missing.
    get_storage_backend().delete(document_storage_key(document_id, doc_type, owner))
    if doc_type == "pdf":  # not there unless OCR replaced the file
        get_storage_backend().delete(_pre_ocr_key(document_storage_key(document_id, doc_type, owner)))
        get_storage_backend().delete(_blocks_key(document_storage_key(document_id, doc_type, owner)))
        get_storage_backend().delete(_page_text_key(document_storage_key(document_id, doc_type, owner)))
        for key in outputs:
            get_storage_backend().delete(key)


def _document_pdf_key(document_id: str) -> str:
    location = _document_location(document_id)
    if location is None:
        raise StorageError(f"No document with id {document_id!r}")
    doc_type, owner = location
    if doc_type != "pdf":
        raise StorageError(f"Document {document_id!r} is a .{doc_type} file; only PDFs are supported")
    return document_storage_key(document_id, "pdf", owner)


def get_document_pdf_bytes(document_id: str) -> bytes:
    """The document's whole PDF in memory. Only PDFs can be uploaded; a document of any other
    type is an error. Prefer open_document_pdf for anything that doesn't need every byte."""
    with get_storage_backend().open_read(_document_pdf_key(document_id)) as f:
        buf = bytearray(f.seek(0, io.SEEK_END))
        f.seek(0)
        f.readinto(buf)  # decrypted straight into one buffer: no list of chunks, no second joined copy
    return buf  # a bytearray: fitz.open(stream=...) and Response take it like bytes


def open_document_pdf(document_id: str):
    """The document's PDF as a seekable binary file object (close it when done). It is decrypted
    chunk by chunk as it is read, so a large document is never held whole in memory."""
    return get_storage_backend().open_read(_document_pdf_key(document_id))


# ---------------------------------------------------------------------------
# Per-page annotations
# ---------------------------------------------------------------------------

def _encrypt_shapes(shapes: list) -> bytes:
    return encryptor.encrypt_bytes(json.dumps(shapes, ensure_ascii=False).encode("utf-8"))


def _decrypt_shapes(blob) -> list:
    return [] if blob is None else json.loads(encryptor.decrypt_bytes(bytes(blob)).decode("utf-8"))


def get_all_annotations(document_id: str) -> dict:
    """{"1": [...shapes...], "2": [...]}, matching the old per-document JSON
    file's shape exactly (only pages that have any annotations appear)."""
    with _cursor() as cur:
        cur.execute("SELECT page_number, shapes_enc FROM document_annotations WHERE document_id = %s", (document_id,))
        rows = cur.fetchall()
    return {str(r["page_number"]): _decrypt_shapes(r["shapes_enc"]) for r in rows}


def get_page_annotations(document_id: str, page: int) -> list:
    with _cursor() as cur:
        cur.execute(
            "SELECT shapes_enc FROM document_annotations WHERE document_id = %s AND page_number = %s",
            (document_id, page),
        )
        row = cur.fetchone()
    return _decrypt_shapes(row["shapes_enc"]) if row else []


def document_has_annotations(document_id: str) -> bool:
    """Has any page of the document annotations? (A page has a row only while it has some.)"""
    with _cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM document_annotations WHERE document_id = %s) AS found", (document_id,))
        return cur.fetchone()["found"]


def set_page_annotations(document_id: str, page: int, annotations: list) -> None:
    with _cursor() as cur:
        _require_unlocked(cur, document_id)
        if annotations:
            cur.execute(
                """
                INSERT INTO document_annotations (document_id, page_number, shapes_enc)
                VALUES (%s, %s, %s)
                ON CONFLICT (document_id, page_number) DO UPDATE SET shapes_enc = EXCLUDED.shapes_enc, shapes = '[]'
                """,
                (document_id, page, _encrypt_shapes(annotations)),
            )
        else:
            cur.execute(
                "DELETE FROM document_annotations WHERE document_id = %s AND page_number = %s",
                (document_id, page),
            )


# ---------------------------------------------------------------------------
# Snippets (cropped page images)
# ---------------------------------------------------------------------------

def list_snippets(document_id: str, page: int | None = None, include_creator: bool = False) -> list[dict]:
    """`include_creator` adds "created_by_email" (None if unknown); leave it
    off anywhere the result could reach an export or a non-owner."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT s.id, s.page_number, s.filename, s.rect_x, s.rect_y, s.rect_w, s.rect_h, s.annotated,
                   s.turn, s.created_at, u.email AS creator_email
            FROM snippets s LEFT JOIN users u ON u.id = s.created_by
            WHERE s.document_id = %s AND (%s::int IS NULL OR s.page_number = %s)
            ORDER BY s.created_at
            """,
            (document_id, page, page),
        )
        rows = cur.fetchall()
    return [
        {
            "id": r["id"],
            "page": r["page_number"],
            "filename": r["filename"],
            "rect": {"x": r["rect_x"], "y": r["rect_y"], "w": r["rect_w"], "h": r["rect_h"]},
            "annotated": r["annotated"],
            "turn": r["turn"],
            "created_at": _iso(r["created_at"]),
            **({"created_by_email": _dec_text(r["creator_email"])} if include_creator else {}),
        }
        for r in rows
    ]


def create_snippet(document_id: str, page: int, rect: dict, annotated: bool, png_bytes: bytes,
                   created_by: int | None = None, turn: int = 0) -> dict:
    location = _document_location(document_id)
    if location is None:
        raise StorageError(f"No document with id {document_id!r}")
    doc_type, owner = location

    with _cursor() as cur:
        _require_unlocked(cur, document_id)  # before the image is written, so a refusal leaves nothing behind

    snippet_id = uuid.uuid4().hex[:12]
    filename = f"p{page}_{snippet_id}.png"
    key = snippet_storage_key(document_id, doc_type, filename, owner)
    get_storage_backend().write_bytes(key, png_bytes)

    created_at = datetime.now(timezone.utc).isoformat()
    try:
        with _cursor() as cur:
            _require_unlocked(cur, document_id)  # a split may have started while the image was being written
            cur.execute(
                """
                INSERT INTO snippets (id, document_id, page_number, filename, rect_x, rect_y, rect_w, rect_h,
                                       annotated, created_at, created_by, turn)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (snippet_id, document_id, page, filename, rect["x"], rect["y"], rect["w"], rect["h"],
                 annotated, created_at, created_by, turn),
            )
    except BaseException:
        get_storage_backend().delete(key)
        raise
    return {"id": snippet_id, "page": page, "filename": filename, "rect": rect, "annotated": annotated,
            "turn": turn, "created_at": created_at}


def replace_snippet_image(document_id: str, snippet: dict, annotated: bool, png_bytes: bytes) -> None:
    """Overwrites an existing snippet's PNG in place (same filename, so the
    URLs reports embed keep working) and refreshes its annotated flag."""
    location = _document_location(document_id)
    if location is None:
        raise StorageError(f"No document with id {document_id!r}")
    doc_type, owner = location
    get_storage_backend().write_bytes(snippet_storage_key(document_id, doc_type, snippet["filename"], owner), png_bytes)
    with _cursor() as cur:
        cur.execute("UPDATE snippets SET annotated = %s WHERE id = %s", (annotated, snippet["id"]))


def set_snippet_rect(document_id: str, snippet_id: str, rect: dict) -> bool:
    """Changes the area of the page a snippet is cut from. The image is re-rendered afterwards by the caller."""
    with _cursor() as cur:
        _require_unlocked(cur, document_id)
        cur.execute(
            "UPDATE snippets SET rect_x = %s, rect_y = %s, rect_w = %s, rect_h = %s WHERE id = %s AND document_id = %s",
            (rect["x"], rect["y"], rect["w"], rect["h"], snippet_id, document_id))
        return cur.rowcount > 0


def delete_snippet(document_id: str, snippet_id: str) -> bool:
    """Refused while a report's content embeds the snippet's image (reports
    reference it by URL; save_report mirrors those URLs into report_snippets)."""
    with _cursor() as cur:
        _require_unlocked(cur, document_id)
        cur.execute("SELECT filename FROM snippets WHERE id = %s AND document_id = %s", (snippet_id, document_id))
        row = cur.fetchone()
        if row is None:
            return False
        _refuse_if_any(cur, "SELECT 1 FROM report_snippets WHERE snippet_id = %s LIMIT 1", (snippet_id,),
                       "Cannot delete a snippet that is used in a report")
        cur.execute("DELETE FROM snippets WHERE id = %s", (snippet_id,))

    location = _document_location(document_id)
    if location is not None:
        doc_type, owner = location
        get_storage_backend().delete(snippet_storage_key(document_id, doc_type, row["filename"], owner))
    return True


def read_snippet_bytes(document_id: str, filename: str) -> bytes | None:
    location = _document_location(document_id)
    if location is None:
        return None
    doc_type, owner = location
    backend = get_storage_backend()
    key = snippet_storage_key(document_id, doc_type, filename, owner)
    if not backend.exists(key):
        return None
    return backend.read_bytes(key)


# ---------------------------------------------------------------------------
# Splitting a document into smaller ones (db/migrations/051_document_splits.sql).
#
# A split is a journalled job, so a crash part-way can be recovered from:
#   begin_split    one transaction: writes the plan to document_splits (status "building") and locks the
#                  document (documents.splitting) -- from then on no annotation, snippet, title or delete
#                  change is accepted for it.
#   (files)        the new PDFs and snippet images are written, encrypted, to their final places. Each write is
#                  atomic and skipped if already done, so the step can simply be run again.
#   commit_split   one transaction: creates the new documents and moves the annotations, snippets, report
#                  images, annexure entries, hearing links and report sources over to them. Status "committed".
#   finish_split   after the old snippet image files are deleted: status "done".
# cancel_split undoes a "building" split (the files are removed first, by the caller).
# ---------------------------------------------------------------------------

class SplitError(Exception):
    """A split refused because of the request itself (bad page numbers, already split, ...); the message says why."""


def _split_dict(row: dict) -> dict:
    return {"id": row["id"], "document_id": row["document_id"], "status": row["status"], "plan": row["plan"],
            "created_by": row["created_by"], "error": row["error"],
            "created_at": _iso(row["created_at"]), "updated_at": _iso(row["updated_at"])}


def is_document_splitting(document_id: str) -> bool:
    with _cursor() as cur:
        cur.execute("SELECT splitting FROM documents WHERE id = %s", (document_id,))
        row = cur.fetchone()
    return bool(row and row["splitting"])


def get_split(split_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT * FROM document_splits WHERE id = %s", (split_id,))
        row = cur.fetchone()
    return _split_dict(row) if row else None


def get_document_split(document_id: str) -> dict | None:
    """The split job of this document that has not been cancelled (there is at most one), or None."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM document_splits WHERE document_id = %s AND status <> 'cancelled'", (document_id,))
        row = cur.fetchone()
    return _split_dict(row) if row else None


def list_unfinished_splits() -> list[dict]:
    with _cursor() as cur:
        cur.execute("SELECT * FROM document_splits WHERE status IN ('building', 'committed') ORDER BY created_at")
        return [_split_dict(r) for r in cur.fetchall()]


def _unused_document_id(cur, base: str) -> str:
    candidate = base
    while True:
        cur.execute("SELECT 1 FROM documents WHERE id = %s", (candidate,))
        if cur.fetchone() is None:
            return candidate
        candidate = f"{base}-{uuid.uuid4().hex[:6]}"


def begin_split(document_id: str, points: list, page_count: int, user_id: int | None) -> dict:
    """Plans the split of `document_id` (which has `page_count` pages) at `points` -- the first page of each
    new document; page 1 is implied -- journals it and locks the document. Raises SplitError if it can't be done."""
    try:
        points = split_plan.normalize_points(points, page_count)
    except ValueError as exc:
        raise SplitError(str(exc)) from exc
    if len(points) < 2:
        raise SplitError("Add at least one split page after page 1.")
    with _cursor() as cur:
        cur.execute("SELECT doc_type, title FROM documents WHERE id = %s FOR UPDATE", (document_id,))
        doc = cur.fetchone()
        if doc is None:
            raise SplitError("No such document.")
        if doc["doc_type"] != "pdf":
            raise SplitError("Only PDF documents can be split.")
        cur.execute("SELECT status FROM document_splits WHERE document_id = %s AND status <> 'cancelled'", (document_id,))
        existing = cur.fetchone()
        if existing is not None:
            raise SplitError("This document has already been split." if existing["status"] == "done"
                             else "This document is already being split.")
        title = _dec_text(doc["title"]) or document_id
        count = len(points)
        ids = [_unused_document_id(cur, f"{document_id}-split-{i + 1}") for i in range(count)]
        titles = [f"{title} split {i + 1}" for i in range(count)]
        cur.execute("SELECT id, page_number AS page, filename FROM snippets WHERE document_id = %s", (document_id,))
        plan = split_plan.build_plan(page_count, points, ids, titles, cur.fetchall())
        split_id = uuid.uuid4().hex[:12]
        cur.execute(
            "INSERT INTO document_splits (id, document_id, status, plan, created_by) VALUES (%s, %s, 'building', %s, %s)",
            (split_id, document_id, psycopg2.extras.Json(plan), user_id),
        )
        cur.execute("UPDATE documents SET splitting = TRUE WHERE id = %s", (document_id,))
    return get_split(split_id)


def _split_owner(split: dict) -> str | None:
    location = _document_location(split["document_id"])
    if location is None:
        raise StorageError(f"No document with id {split['document_id']!r}")
    return location[1]


def _segment_key(split: dict, index: int, owner: str | None) -> str:
    return document_storage_key(split["plan"]["segments"][index]["id"], "pdf", owner)


def _snippet_keys(split: dict, sn: dict, owner: str | None) -> tuple[str, str]:
    """(old key, new key) of a snippet image that is moving."""
    old = snippet_storage_key(split["document_id"], "pdf", sn["filename"], owner)
    new = snippet_storage_key(split["plan"]["segments"][sn["segment"]]["id"], "pdf", sn["new_filename"], owner)
    return old, new


def split_open_source(split: dict):
    """The document being split, as a seekable decrypting file object (close it when done)."""
    return open_document_pdf(split["document_id"])


def split_segment_exists(split: dict, index: int) -> bool:
    return get_storage_backend().exists(_segment_key(split, index, _split_owner(split)))


def split_write_segment(split: dict, index: int, chunks) -> None:
    """Stores segment `index`'s PDF, encrypted as the chunks arrive; it appears whole or not at all."""
    get_storage_backend().write_stream(_segment_key(split, index, _split_owner(split)), chunks)


def split_open_segment(split: dict, index: int):
    return get_storage_backend().open_read(_segment_key(split, index, _split_owner(split)))


def split_copy_ocr_blocks(split: dict) -> None:
    """Gives each part the OCR blocks of its pages."""
    owner = _split_owner(split)
    blocks = get_ocr_blocks(split["document_id"])
    for index, seg in enumerate(split["plan"]["segments"]):
        part = {str(int(n) - seg["start"] + 1): page for n, page in blocks.items()
                if seg["start"] <= int(n) + 1 <= seg["end"]}
        if part:
            get_storage_backend().write_bytes(_blocks_key(_segment_key(split, index, owner)),
                                              json.dumps({"pages": part}).encode())


def split_copy_snippet_images(split: dict) -> None:
    """Writes each moving snippet's image to its new place (encrypted afresh). Skips one already there."""
    owner = _split_owner(split)
    backend = get_storage_backend()
    for sn in split["plan"]["snippets"]:
        old, new = _snippet_keys(split, sn, owner)
        if backend.exists(new):
            continue
        if backend.exists(old):
            backend.write_bytes(new, backend.read_bytes(old))


def split_remove_old_snippet_images(split: dict) -> None:
    owner = _split_owner(split)
    backend = get_storage_backend()
    for sn in split["plan"]["snippets"]:
        backend.delete(_snippet_keys(split, sn, owner)[0])


def split_discard_new_files(split: dict) -> None:
    """Removes whatever new files a split that never committed had written."""
    owner = _split_owner(split)
    backend = get_storage_backend()
    for index in range(len(split["plan"]["segments"])):
        backend.delete(_segment_key(split, index, owner))
        backend.delete(_blocks_key(_segment_key(split, index, owner)))
    for sn in split["plan"]["snippets"]:
        backend.delete(_snippet_keys(split, sn, owner)[1])


def commit_split(split_id: str) -> None:
    """Points the database at the new documents, all in one transaction: either everything below moves or
    nothing does. Does nothing if the split is no longer "building"."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM document_splits WHERE id = %s FOR UPDATE", (split_id,))
        row = cur.fetchone()
        if row is None or row["status"] != "building":
            return
        old, plan = row["document_id"], row["plan"]
        segs = plan["segments"]
        seg_ids = [s["id"] for s in segs]
        cur.execute("SELECT description, storage_owner, created_by FROM documents WHERE id = %s FOR UPDATE", (old,))
        doc = cur.fetchone()

        for seg in segs:
            cur.execute(
                "INSERT INTO documents (id, doc_type, title, description, storage_owner, created_by) "
                "VALUES (%s, 'pdf', %s, %s, %s, %s)",
                (seg["id"], _enc_text(seg["title"]), doc["description"], doc["storage_owner"], doc["created_by"]),
            )
            # Whoever could see or edit the document, and every cause and case it was filed under, gets the same on each part.
            cur.execute("INSERT INTO user_sources (user_id, document_id, role, created_at) "
                        "SELECT user_id, %s, role, created_at FROM user_sources WHERE document_id = %s", (seg["id"], old))
            cur.execute("INSERT INTO source_causes (document_id, cause_id, created_at) "
                        "SELECT %s, cause_id, created_at FROM source_causes WHERE document_id = %s", (seg["id"], old))
            cur.execute("INSERT INTO source_cases (document_id, case_id, created_at) "
                        "SELECT %s, case_id, created_at FROM source_cases WHERE document_id = %s", (seg["id"], old))
            # Annotations are per page: each goes to the part that now holds its page, renumbered.
            cur.execute(
                "UPDATE document_annotations SET document_id = %s, page_number = page_number - %s + 1 "
                "WHERE document_id = %s AND page_number BETWEEN %s AND %s",
                (seg["id"], seg["start"], old, seg["start"], seg["end"]),
            )
        # Snippets keep their ids (so a report's link to one holds); only their document, page and image name change.
        for sn in plan["snippets"]:
            cur.execute(
                "UPDATE snippets SET document_id = %s, page_number = %s, filename = %s WHERE id = %s AND document_id = %s",
                (segs[sn["segment"]]["id"], sn["new_page"], sn["new_filename"], sn["id"], old),
            )

        _split_reports(cur, old, plan, seg_ids)
        _split_annexures(cur, old, segs, seg_ids)
        _split_hearing_documents(cur, old, seg_ids)

        cur.execute("UPDATE documents SET splitting = FALSE WHERE id = %s", (old,))
        cur.execute("UPDATE document_splits SET status = 'committed', updated_at = now() WHERE id = %s", (split_id,))


def _split_reports(cur, old: str, plan: dict, seg_ids: list[str]) -> None:
    """Points the images inside reports, and each report's source document, at the new documents."""
    remap = split_plan.url_remapper(old, plan)
    cur.execute("SELECT id FROM reports")
    for report_id in [r["id"] for r in cur.fetchall()]:
        cur.execute("SELECT doc_enc, thumbnail_url, source_document_id FROM reports WHERE id = %s FOR UPDATE", (report_id,))
        r = cur.fetchone()
        new_blob, changed = r["doc_enc"], False
        if r["doc_enc"] is not None:
            doc, changed = split_plan.remap_json(_decrypt_report_doc(r["doc_enc"]), remap)
            if changed:
                new_blob = encrypt_report_doc(doc)
        thumb = remap(r["thumbnail_url"]) if r["thumbnail_url"] else r["thumbnail_url"]
        source = r["source_document_id"]
        if source == old:
            # The part holding most of the report's snippets; the first part if it has none from this document.
            cur.execute(
                "SELECT s.document_id FROM report_snippets rs JOIN snippets s ON s.id = rs.snippet_id "
                "WHERE rs.report_id = %s AND s.document_id = ANY(%s) GROUP BY s.document_id "
                "ORDER BY count(*) DESC, s.document_id LIMIT 1",
                (report_id, seg_ids),
            )
            best = cur.fetchone()
            source = best["document_id"] if best else seg_ids[0]
        if changed or thumb != r["thumbnail_url"] or source != r["source_document_id"]:
            cur.execute("UPDATE reports SET doc_enc = %s, thumbnail_url = %s, source_document_id = %s WHERE id = %s",
                        (new_blob, thumb, source, report_id))


def _split_annexures(cur, old: str, segs: list[dict], seg_ids: list[str]) -> None:
    """Replaces the old document in each report's annexure with the new ones, in its place, keeping what it
    showed: all pages -> every part; only the snippet pages -> the parts the report has snippets in; a custom
    page range -> the parts that range reaches, renumbered."""
    cur.execute("SELECT DISTINCT report_id FROM report_annexure_documents WHERE document_id = %s", (old,))
    for report_id in [r["report_id"] for r in cur.fetchall()]:
        cur.execute(
            "SELECT document_id, page_mode, page_range FROM report_annexure_documents "
            "WHERE report_id = %s ORDER BY position FOR UPDATE", (report_id,))
        rows = cur.fetchall()
        cur.execute(
            "SELECT DISTINCT s.document_id FROM report_snippets rs JOIN snippets s ON s.id = rs.snippet_id "
            "WHERE rs.report_id = %s AND s.document_id = ANY(%s)", (report_id, seg_ids))
        with_snippets = {r["document_id"] for r in cur.fetchall()}
        out: list[tuple[str, str, str]] = []
        for r in rows:
            if r["document_id"] != old:
                out.append((r["document_id"], r["page_mode"], r["page_range"]))
                continue
            for seg in segs:
                if r["page_mode"] == "custom":
                    pages = split_plan.map_page_range(r["page_range"], seg["start"], seg["end"])
                    if pages:
                        out.append((seg["id"], "custom", pages))
                elif r["page_mode"] == "snippets" and with_snippets:
                    if seg["id"] in with_snippets:
                        out.append((seg["id"], "snippets", ""))
                else:  # every page (also what "snippet pages" means when the report has no snippet from the document)
                    out.append((seg["id"], "all", ""))
        seen, position = set(), 0
        cur.execute("DELETE FROM report_annexure_documents WHERE report_id = %s", (report_id,))
        for doc_id, mode, page_range in out:
            if doc_id in seen:
                continue
            seen.add(doc_id)
            cur.execute(
                "INSERT INTO report_annexure_documents (report_id, document_id, position, page_mode, page_range) "
                "VALUES (%s, %s, %s, %s, %s)", (report_id, doc_id, position, mode, page_range))
            position += 1


def _split_hearing_documents(cur, old: str, seg_ids: list[str]) -> None:
    """A document submitted to / received at a hearing becomes all its parts, in the same place in the list."""
    cur.execute("SELECT id, hearing_id, direction, position FROM hearing_documents WHERE document_id = %s "
                "ORDER BY hearing_id, direction, position DESC", (old,))
    for r in cur.fetchall():
        cur.execute("UPDATE hearing_documents SET position = position + %s "
                    "WHERE hearing_id = %s AND direction = %s AND position > %s",
                    (len(seg_ids) - 1, r["hearing_id"], r["direction"], r["position"]))
        cur.execute("DELETE FROM hearing_documents WHERE id = %s", (r["id"],))
        for i, seg_id in enumerate(seg_ids):
            cur.execute(
                "INSERT INTO hearing_documents (id, hearing_id, direction, document_id, position) VALUES (%s, %s, %s, %s, %s)",
                (uuid.uuid4().hex[:12], r["hearing_id"], r["direction"], seg_id, r["position"] + i))


def finish_split(split_id: str) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE document_splits SET status = 'done', updated_at = now() WHERE id = %s AND status = 'committed'",
                    (split_id,))


def cancel_split(split_id: str, error: str) -> bool:
    """Gives up on a split that has not committed (its new files must already have been removed): the document
    is unlocked and the job kept, as "cancelled", only as a record. False if it had already committed."""
    with _cursor() as cur:
        cur.execute("UPDATE document_splits SET status = 'cancelled', error = %s, updated_at = now() "
                    "WHERE id = %s AND status = 'building' RETURNING document_id", (error[:500], split_id))
        row = cur.fetchone()
        if row is None:
            return False
        cur.execute("UPDATE documents SET splitting = FALSE WHERE id = %s", (row["document_id"],))
        return True


def split_media_target(document_id: str, filename: str) -> tuple[str, str] | None:
    """Where a snippet image of a document that has been split now lives: (new document id, new filename), for a
    `/media/snippets/<document id>/<filename>` address that was valid before the split; None if the document
    wasn't split or the file isn't one the split moved."""
    with _cursor() as cur:
        cur.execute("SELECT plan FROM document_splits WHERE document_id = %s AND status IN ('committed', 'done')",
                    (document_id,))
        row = cur.fetchone()
    if row is None:
        return None
    url = f"/media/snippets/{document_id}/{filename}"
    new = split_plan.url_remapper(document_id, row["plan"])(url)
    if new == url:
        return None
    _, _, new_doc, new_name = new.rsplit("/", 3)
    return new_doc, new_name


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

_TEXT_PREFIX = "enc1:"


def _enc_text(value):
    """Free text as 'enc1:<base64 ciphertext>' for a TEXT column. None and ''
    stay as they are (they carry no content)."""
    if not value:
        return value
    return _TEXT_PREFIX + base64.b64encode(encryptor.encrypt_bytes(value.encode("utf-8"))).decode("ascii")


def _dec_text(value):
    if not value:
        return value
    if not value.startswith(_TEXT_PREFIX):
        raise StorageError("A stored value is not encrypted; run db/encrypt_text_columns.py")
    return encryptor.decrypt_bytes(base64.b64decode(value[len(_TEXT_PREFIX):])).decode("utf-8")


def _first_image_src(node) -> str | None:
    """src of the first image in a Tiptap doc (document order), or None."""
    if isinstance(node, dict):
        if node.get("type") == "image" and (node.get("attrs") or {}).get("src"):
            return node["attrs"]["src"]
        for child in node.get("content") or []:
            if (src := _first_image_src(child)) is not None:
                return src
    return None


def encrypt_report_doc(doc: dict | None) -> bytes | None:
    """A report's ProseMirror JSON as encrypted bytes (None stays None: an
    old-format report that must be re-saved)."""
    return None if doc is None else encryptor.encrypt_bytes(json.dumps(doc, ensure_ascii=False).encode("utf-8"))


def _decrypt_report_doc(blob) -> dict | None:
    return None if blob is None else json.loads(encryptor.decrypt_bytes(bytes(blob)).decode("utf-8"))


_REPORT_COLUMNS = """
    r.id, r.name, r.doc_enc, r.source_document_id, d.doc_type AS source_doc_type,
    r.margins, r.page_numbers, r.created_at, r.updated_at,
""" + _LINKED_IDS_SQL.format(table_prefix="report", key="report_id", alias="r")


def _report_row_to_dict(row: dict) -> dict:
    source_doc = row["source_document_id"] or ""
    return {
        "id": row["id"],
        "name": _dec_text(row["name"]),
        "doc": _decrypt_report_doc(row["doc_enc"]),
        "source_doc": source_doc,
        "source_type": _doc_family(row["source_doc_type"]) if source_doc else "pdf",
        "cause_ids": list(row["cause_ids"]),
        "case_ids": list(row["case_ids"]),
        "margins": row["margins"],
        "pageNumbers": row["page_numbers"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


def list_reports(user_id: int) -> list[dict]:
    """The lightweight projection the reports list view needs, for the
    reports this user has any role on -- callers that need a report's full
    document tree use get_report instead, so listing every report never has
    to ship every report's (potentially large) content over the wire."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT r.id, r.name, r.source_document_id, d.doc_type AS source_doc_type,
                   r.created_at, r.updated_at, ur.role, {links},
                   (SELECT count(*) FROM report_snippets rs WHERE rs.report_id = r.id) AS snippet_count,
                   r.thumbnail_url, r.created_by
            FROM reports r
            JOIN eff_user_reports ur ON ur.report_id = r.id AND ur.user_id = %s
            LEFT JOIN documents d ON d.id = r.source_document_id
            """.format(links=_LINKED_IDS_SQL.format(table_prefix="report", key="report_id", alias="r")),
            (user_id,),
        )
        rows = cur.fetchall()
    items = []
    for r in rows:
        source_doc = r["source_document_id"] or ""
        items.append({
            "id": r["id"],
            "name": _dec_text(r["name"]),
            "source_doc": source_doc,
            "source_type": _doc_family(r["source_doc_type"]) if source_doc else "pdf",
            "cause_ids": list(r["cause_ids"]),
            "case_ids": list(r["case_ids"]),
            "role": r["role"],
            "created_by": r["created_by"],
            "snippet_count": r["snippet_count"],
            "thumbnail_url": r["thumbnail_url"],
            "created_at": _iso(r["created_at"]),
            "updated_at": _iso(r["updated_at"]),
        })
    return items


def get_report_creator(report_id: str) -> int | None:
    with _cursor() as cur:
        cur.execute("SELECT created_by FROM reports WHERE id = %s", (report_id,))
        row = cur.fetchone()
    return row["created_by"] if row else None


def report_exists(report_id: str) -> bool:
    return _exists("reports", report_id)


def get_report(report_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute(
            f"SELECT {_REPORT_COLUMNS} FROM reports r LEFT JOIN documents d ON d.id = r.source_document_id WHERE r.id = %s",
            (report_id,),
        )
        row = cur.fetchone()
    return _report_row_to_dict(row) if row else None


def _snippet_refs(node, found: set | None = None) -> set[tuple[str, str]]:
    """(document_id, filename) of every snippet a Tiptap doc embeds as an image."""
    found = set() if found is None else found
    if isinstance(node, dict):
        if node.get("type") == "image":
            parts = [p for p in urlsplit((node.get("attrs") or {}).get("src", "")).path.split("/") if p]
            if len(parts) >= 4 and parts[-3:-2] == ["snippets"] and parts[-4] == "media":
                found.add((parts[-2], parts[-1]))
        for child in node.get("content") or []:
            _snippet_refs(child, found)
    return found


def _heal_split_refs(cur, doc):
    """A report body (parsed JSON) with any image of a document that has since been split pointed at the new
    document -- for an editor that was open, with the old addresses, while the split ran."""
    if doc is None:
        return None
    cur.execute("SELECT document_id, plan FROM document_splits WHERE status IN ('committed', 'done')")
    splits = cur.fetchall()
    if not splits:
        return doc
    raw = json.dumps(doc, ensure_ascii=False)
    for sp in splits:
        if f"/media/snippets/{sp['document_id']}/" in raw:
            doc, _ = split_plan.remap_json(doc, split_plan.url_remapper(sp["document_id"], sp["plan"]))
    return doc


def save_report(report_id: str, data: dict, owner_id: int | None = None,
                link: tuple[str, str] | None = None, editor_id: int | None = None) -> None:
    """Creates or overwrites a report. `editor_id` is the creator when the report is registered as owned by
    someone else (a collaborator creating in the owner's workspace): they keep editing rights. When creating, pass `owner_id` and
    `link` (its first association, ("cause" | "case", id)) to record both in
    the same transaction. Associations are otherwise managed with
    link_to/unlink_from, never by a save."""
    with _cursor() as cur:
        data = {**data, "doc": _heal_split_refs(cur, data["doc"])}
        cur.execute(
            """
            INSERT INTO reports (id, name, doc_enc, thumbnail_url, source_document_id, margins, page_numbers, created_at, updated_at,
                                 created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name, doc_enc = EXCLUDED.doc_enc, thumbnail_url = EXCLUDED.thumbnail_url,
                doc = NULL, source_document_id = EXCLUDED.source_document_id,
                margins = EXCLUDED.margins, page_numbers = EXCLUDED.page_numbers, updated_at = EXCLUDED.updated_at
            """,
            (report_id, _enc_text(data["name"]), encrypt_report_doc(data["doc"]), _first_image_src(data["doc"]),
             data["source_doc"] or None,
             psycopg2.extras.Json(data["margins"]), psycopg2.extras.Json(data["pageNumbers"]),
             data["created_at"], data["updated_at"],
             editor_id if editor_id is not None else owner_id),  # only an insert records it: a save leaves it alone
        )
        # Refs to snippets that no longer exist (a broken image) are dropped by the join.
        refs = sorted(_snippet_refs(data["doc"]))
        cur.execute("DELETE FROM report_snippets WHERE report_id = %s", (report_id,))
        if refs:
            cur.execute(
                """
                INSERT INTO report_snippets (report_id, snippet_id)
                SELECT %s, s.id FROM snippets s
                JOIN unnest(%s::text[], %s::text[]) AS ref(document_id, filename)
                  ON s.document_id = ref.document_id AND s.filename = ref.filename
                """,
                (report_id, [r[0] for r in refs], [r[1] for r in refs]),
            )
        if owner_id is not None:
            _grant(cur, owner_id, "report", report_id, "owner")
            if editor_id is not None and editor_id != owner_id:
                _grant(cur, editor_id, "report", report_id, "editor")
        if link is not None:
            _link(cur, "report", report_id, *link)


def report_snippet_pages(report_id: str) -> dict[str, list[int]]:
    """{document_id: sorted page numbers} of the snippets a report embeds."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT s.document_id, s.page_number FROM report_snippets rs
            JOIN snippets s ON s.id = rs.snippet_id
            WHERE rs.report_id = %s ORDER BY s.document_id, s.page_number
            """,
            (report_id,),
        )
        rows = cur.fetchall()
    pages: dict[str, list[int]] = {}
    for r in rows:
        if r["page_number"] not in pages.setdefault(r["document_id"], []):
            pages[r["document_id"]].append(r["page_number"])
    return pages


def get_annexure(report_id: str) -> list[dict]:
    """[{"id": document id, "page_mode": "all" | "snippets" | "custom",
    "page_range": str}] in annexure order."""
    with _cursor() as cur:
        cur.execute(
            "SELECT document_id, page_mode, page_range FROM report_annexure_documents WHERE report_id = %s ORDER BY position",
            (report_id,),
        )
        return [{"id": r["document_id"], "page_mode": r["page_mode"], "page_range": r["page_range"]}
                for r in cur.fetchall()]


def save_annexure(report_id: str, documents: list[dict]) -> None:
    with _cursor() as cur:
        cur.execute("DELETE FROM report_annexure_documents WHERE report_id = %s", (report_id,))
        for position, d in enumerate(documents):
            cur.execute(
                "INSERT INTO report_annexure_documents (report_id, document_id, position, page_mode, page_range) VALUES (%s, %s, %s, %s, %s)",
                (report_id, d["id"], position, d["page_mode"], d["page_range"]),
            )


def get_annexure_page_numbers(report_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT annexure_page_numbers FROM reports WHERE id = %s", (report_id,))
        row = cur.fetchone()
    return row["annexure_page_numbers"] if row else None


def save_annexure_page_numbers(report_id: str, page_numbers: dict) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE reports SET annexure_page_numbers = %s WHERE id = %s",
                    (psycopg2.extras.Json(page_numbers), report_id))


def get_annexure_doc_numbers(report_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT annexure_doc_numbers FROM reports WHERE id = %s", (report_id,))
        row = cur.fetchone()
    return row["annexure_doc_numbers"] if row else None


def save_annexure_doc_numbers(report_id: str, doc_numbers: dict) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE reports SET annexure_doc_numbers = %s WHERE id = %s",
                    (psycopg2.extras.Json(doc_numbers), report_id))


def get_annexure_annotations(report_id: str) -> str:
    """'none', 'blackouts' or 'all'."""
    with _cursor() as cur:
        cur.execute("SELECT annexure_annotations FROM reports WHERE id = %s", (report_id,))
        row = cur.fetchone()
    return row["annexure_annotations"] if row else "none"


def save_annexure_annotations(report_id: str, mode: str) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE reports SET annexure_annotations = %s WHERE id = %s", (mode, report_id))


def get_annexure_list_of_documents(report_id: str) -> bool:
    with _cursor() as cur:
        cur.execute("SELECT annexure_list_of_documents FROM reports WHERE id = %s", (report_id,))
        row = cur.fetchone()
    return bool(row["annexure_list_of_documents"]) if row else False


def save_annexure_list_of_documents(report_id: str, enabled: bool) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE reports SET annexure_list_of_documents = %s WHERE id = %s", (bool(enabled), report_id))


def delete_report(report_id: str) -> None:
    """Refused while an allegation's evidence cites the report (the foreign
    key would otherwise just null the citation)."""
    with _cursor() as cur:
        if not _lock(cur, "reports", report_id):
            return
        _refuse_if_any(cur, "SELECT 1 FROM allegation_evidence WHERE report_id = %s LIMIT 1", (report_id,),
                       "Cannot delete a report that is cited in an allegation's evidence")
        cur.execute("DELETE FROM reports WHERE id = %s", (report_id,))


# ---------------------------------------------------------------------------
# Cases (+ hearings, + each hearing's linked documents)
# ---------------------------------------------------------------------------

def _hearing_doc_dict(row: dict) -> dict:
    return {"id": row["id"], "doc_id": row["document_id"], "doc_type": _doc_family(row["doc_type"])}


def _assemble_cases(case_rows, hearing_rows, doc_link_rows, roles=None) -> list[dict]:
    docs_by_hearing: dict[str, list] = {}
    for link in doc_link_rows:
        docs_by_hearing.setdefault(link["hearing_id"], []).append(link)

    hearings_by_case: dict[str, list] = {}
    for h in hearing_rows:
        links = docs_by_hearing.get(h["id"], [])
        hearings_by_case.setdefault(h["case_id"], []).append({
            "id": h["id"],
            "date": _dec_text(h["hearing_date"]),
            "title": _dec_text(h["title"]),
            "summary": _dec_text(h["summary"]),
            "order_text": _dec_text(h["order_text"]),
            "creator_id": h["created_by"],
            "submitted_docs": [_hearing_doc_dict(l) for l in links if l["direction"] == "submitted"],
            "received_docs": [_hearing_doc_dict(l) for l in links if l["direction"] == "received"],
        })

    return [
        {
            "id": c["id"],
            "name": _dec_text(c["name"]),
            "cause_id": c["cause_id"],
            "court": _dec_text(c["court"]),
            "case_number": _dec_text(c["case_number"]),
            "summary": _dec_text(c["summary"]),
            "court_location": _dec_text(c["court_location"]),
            "case_role": c["case_role"],
            "party_in_person": c["party_in_person"],
            "cause_title_template_id": c["cause_title_template_id"],
            "cause_title_font": c["cause_title_font"],
            "cause_title_font_size": c["cause_title_font_size"],
            "cause_title_one_line_parties": c["cause_title_one_line_parties"],
            "cause_title_doc": _dec_text(c["cause_title_doc"]),
            "tracker_dates": json.loads(c_dates) if (c_dates := _dec_text(c["tracker_dates"])) else None,  # None: the tracker's hearings have not been pulled in
            "hearings_edited": c["hearings_edited"],
            "hearings": hearings_by_case.get(c["id"], []),
            **({"role": roles[c["id"]]} if roles else {}),
            "created_at": _iso(c["created_at"]),
            "updated_at": _iso(c["updated_at"]),
        }
        for c in case_rows
    ]


_HEARING_DOC_JOIN = """
    SELECT hd.hearing_id, hd.id, hd.direction, hd.document_id, d.doc_type
    FROM hearing_documents hd
    JOIN documents d ON d.id = hd.document_id
"""


def list_cases(user_id: int) -> list[dict]:
    """The cases this user has any role on, each carrying that "role"."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.name, c.cause_id, c.court, c.case_number, c.summary, c.court_location, c.case_role, c.party_in_person,
                   c.cause_title_template_id, c.cause_title_font, c.cause_title_font_size, c.cause_title_one_line_parties, c.cause_title_doc, c.tracker_dates, c.hearings_edited, c.created_at, c.updated_at, uc.role
            FROM cases c JOIN eff_user_cases uc ON uc.case_id = c.id AND uc.user_id = %s
            """,
            (user_id,),
        )
        case_rows = cur.fetchall()
        case_ids = [c["id"] for c in case_rows]
        cur.execute(
            "SELECT id, case_id, hearing_date, title, summary, order_text, created_by FROM hearings WHERE case_id = ANY(%s) ORDER BY position",
            (case_ids,),
        )
        hearing_rows = cur.fetchall()
        cur.execute(
            _HEARING_DOC_JOIN + " JOIN hearings h ON h.id = hd.hearing_id WHERE h.case_id = ANY(%s) ORDER BY hd.position",
            (case_ids,),
        )
        doc_link_rows = cur.fetchall()
    return _assemble_cases(case_rows, hearing_rows, doc_link_rows, roles={c["id"]: c["role"] for c in case_rows})


def get_case_order(user_id: int) -> dict[str, int]:
    """{case id: position} of the cards this user has dragged into place on the Cases page."""
    with _cursor() as cur:
        cur.execute("SELECT case_id, position FROM user_case_order WHERE user_id = %s", (user_id,))
        return {r["case_id"]: r["position"] for r in cur.fetchall()}


def set_case_order(user_id: int, case_ids: list[str]) -> None:
    """Records the order of `case_ids` (all of which the caller has checked the user can see) as the user's own."""
    with _cursor() as cur:
        for index, case_id in enumerate(case_ids):
            cur.execute(
                "INSERT INTO user_case_order (user_id, case_id, position) VALUES (%s, %s, %s)"
                " ON CONFLICT (user_id, case_id) DO UPDATE SET position = EXCLUDED.position",
                (user_id, case_id, index),
            )


def case_exists(case_id: str) -> bool:
    return _exists("cases", case_id)


def get_case(case_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute(
            "SELECT id, name, cause_id, court, case_number, summary, court_location, case_role, party_in_person, cause_title_template_id,"
            " cause_title_font, cause_title_font_size, cause_title_one_line_parties, cause_title_doc, tracker_dates, hearings_edited, created_at, updated_at FROM cases WHERE id = %s",
            (case_id,),
        )
        case_row = cur.fetchone()
        if case_row is None:
            return None
        cur.execute("SELECT id, case_id, hearing_date, title, summary, order_text, created_by FROM hearings WHERE case_id = %s ORDER BY position", (case_id,))
        hearing_rows = cur.fetchall()
        cur.execute(_HEARING_DOC_JOIN + " JOIN hearings h ON h.id = hd.hearing_id WHERE h.case_id = %s ORDER BY hd.position", (case_id,))
        doc_link_rows = cur.fetchall()
        cur.execute("SELECT id, side, name FROM case_parties WHERE case_id = %s ORDER BY side, position", (case_id,))
        party_rows = cur.fetchall()
    case = _assemble_cases([case_row], hearing_rows, doc_link_rows)[0]
    case["parties"] = [{"id": p["id"], "side": p["side"], "name": _dec_text(p["name"])} for p in party_rows]
    return case


def save_case(case_id: str, data: dict, owner_id: int | None = None, actor_id: int | None = None) -> None:
    """Creates or overwrites a case. Pass `owner_id` when creating, to
    record the creator's ownership in the same transaction."""
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO cases (id, cause_id, name, court, case_number, summary, court_location, case_role, party_in_person,
                               cause_title_template_id, cause_title_font, cause_title_font_size, cause_title_one_line_parties, cause_title_doc,
                               tracker_dates, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                cause_id = EXCLUDED.cause_id, name = EXCLUDED.name, court = EXCLUDED.court,
                case_number = EXCLUDED.case_number, summary = EXCLUDED.summary,
                court_location = EXCLUDED.court_location, case_role = EXCLUDED.case_role, party_in_person = EXCLUDED.party_in_person, cause_title_template_id = EXCLUDED.cause_title_template_id,
                cause_title_font = EXCLUDED.cause_title_font, cause_title_font_size = EXCLUDED.cause_title_font_size,
                cause_title_one_line_parties = EXCLUDED.cause_title_one_line_parties,
                cause_title_doc = EXCLUDED.cause_title_doc, updated_at = EXCLUDED.updated_at
            """,
            (case_id, data["cause_id"], _enc_text(data["name"]), _enc_text(data["court"]), _enc_text(data["case_number"]),
             _enc_text(data["summary"]), _enc_text(data.get("court_location", "")), data.get("case_role", "Complainant"), bool(data.get("party_in_person", False)), data.get("cause_title_template_id"),
             data.get("cause_title_font", ""), data.get("cause_title_font_size", 0),
             bool(data.get("cause_title_one_line_parties", False)), _enc_text(data.get("cause_title_doc")),
             _enc_text(json.dumps(data["tracker_dates"])) if data.get("tracker_dates") else "",  # (not changed by a later save: see ON CONFLICT)
             data["created_at"], data["updated_at"]),
        )
        # Like hearings below, but only when the caller sent a parties list
        # (the cases workspace doesn't, and must not wipe them).
        if "parties" in data:
            cur.execute("DELETE FROM case_parties WHERE case_id = %s", (case_id,))
            counters = {"complainant": 0, "respondent": 0}
            for party in data["parties"]:
                cur.execute(
                    "INSERT INTO case_parties (id, case_id, side, position, name) VALUES (%s, %s, %s, %s, %s)",
                    (party["id"], case_id, party["side"], counters[party["side"]], _enc_text(party["name"])),
                )
                counters[party["side"]] += 1
        # A fresh DELETE + reinsert of every child row: exactly the "whole
        # record overwritten on every save" semantics the old JSON file had,
        # just spread across parent + child tables in one transaction.
        creators = _item_creators(cur, "hearings", "case_id", case_id)
        cur.execute("DELETE FROM hearings WHERE case_id = %s", (case_id,))  # cascades to hearing_documents
        for position, hearing in enumerate(data.get("hearings") or []):
            cur.execute(
                "INSERT INTO hearings (id, case_id, position, hearing_date, title, summary, order_text, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (hearing["id"], case_id, position, _enc_text(hearing.get("date", "")), _enc_text(hearing.get("title", "")),
                 _enc_text(hearing.get("summary", "")), _enc_text(hearing.get("order_text", "")), creators.get(hearing["id"], actor_id)),
            )
            for direction, key in (("submitted", "submitted_docs"), ("received", "received_docs")):
                for doc_position, doc_item in enumerate(hearing.get(key) or []):
                    cur.execute(
                        "INSERT INTO hearing_documents (id, hearing_id, direction, document_id, position) VALUES (%s, %s, %s, %s, %s)",
                        (doc_item["id"], hearing["id"], direction, doc_item["doc_id"], doc_position),
                    )
        if owner_id is not None:
            _grant(cur, owner_id, "case", case_id, "owner")


def apply_tracker_hearings(case_id: str, hearings: list[dict], tracker_dates: list[str], edited: bool | None = None) -> None:
    """Brings a case's hearings up to date with the case tracker's, touching nothing the user wrote. `hearings` is the case's
    whole list in its new order: a hearing already held gets only its order_text (and place in the list) written, a new
    one (an id not yet stored) is inserted with no creator; `tracker_dates` replaces the dates the tracker has been
    consulted about (even if none: it marks the hearings as pulled in, so they are kept in sync from then on), and, unless
    `edited` is None, whether the user has edited a hearing since the pull. Does not rewrite the case's other fields, its hearings' documents or any hearing it doesn't list."""
    with _cursor() as cur:
        cur.execute("SELECT 1 FROM cases WHERE id = %s FOR UPDATE", (case_id,))
        cur.execute("SELECT id FROM hearings WHERE case_id = %s", (case_id,))
        stored = {r["id"] for r in cur.fetchall()}
        for position, h in enumerate(hearings):
            if h["id"] in stored:
                cur.execute("UPDATE hearings SET position = %s, order_text = %s WHERE id = %s AND case_id = %s",
                            (position, _enc_text(h.get("order_text", "")), h["id"], case_id))
            else:
                cur.execute(
                    "INSERT INTO hearings (id, case_id, position, hearing_date, title, summary, order_text) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (h["id"], case_id, position, _enc_text(h.get("date", "")), _enc_text(h.get("title", "")),
                     _enc_text(h.get("summary", "")), _enc_text(h.get("order_text", ""))))
        cur.execute("UPDATE cases SET tracker_dates = %s WHERE id = %s", (_enc_text(json.dumps(sorted(tracker_dates))), case_id))
        if edited is not None:
            cur.execute("UPDATE cases SET hearings_edited = %s WHERE id = %s", (edited, case_id))


def delete_all_hearings(case_id: str) -> None:
    """Removes every hearing of the case (their document links go with them) and forgets any pull from the case tracker."""
    with _cursor() as cur:
        cur.execute("DELETE FROM hearings WHERE case_id = %s", (case_id,))  # cascades to hearing_documents
        cur.execute("UPDATE cases SET tracker_dates = '', hearings_edited = false WHERE id = %s", (case_id,))


def mark_hearings_edited(case_id: str) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE cases SET hearings_edited = true WHERE id = %s AND NOT hearings_edited", (case_id,))


def reset_tracker_dates(case_id: str) -> None:
    """Forgets that the case's hearings were pulled in from the case tracker (its number has changed), so that the user is
    offered the pull again."""
    with _cursor() as cur:
        cur.execute("UPDATE cases SET tracker_dates = '', hearings_edited = false WHERE id = %s", (case_id,))


def list_cause_title_templates() -> list[dict]:
    with _cursor() as cur:
        cur.execute("SELECT id, name, body FROM cause_title_templates ORDER BY created_at, id")
        return [dict(r) for r in cur.fetchall()]


def save_cause_title_template(template_id: str, name: str, body: str) -> None:
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO cause_title_templates (id, name, body) VALUES (%s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, body = EXCLUDED.body
            """,
            (template_id, name, body),
        )


def delete_cause_title_template(template_id: str) -> None:
    with _cursor() as cur:
        cur.execute("DELETE FROM cause_title_templates WHERE id = %s", (template_id,))
        cur.execute("UPDATE cases SET cause_title_template_id = NULL WHERE cause_title_template_id = %s", (template_id,))


def delete_case(case_id: str) -> None:
    """Refused while the case has hearings or allegations. Reports/sources
    associated only with this case move to its cause."""
    with _cursor() as cur:
        cur.execute("SELECT cause_id FROM cases WHERE id = %s FOR UPDATE", (case_id,))
        row = cur.fetchone()
        if row is None:
            return
        _refuse_if_any(cur, "SELECT 1 FROM hearings WHERE case_id = %s LIMIT 1", (case_id,),
                       "Cannot delete a case that still has hearings")
        _refuse_if_any(cur, "SELECT 1 FROM allegation_cases WHERE case_id = %s LIMIT 1", (case_id,),
                       "Cannot delete a case that still has allegations")
        _relink_orphans(cur, "case", case_id, row["cause_id"])
        cur.execute("DELETE FROM cases WHERE id = %s", (case_id,))


def count_allegations_by_case() -> dict:
    with _cursor() as cur:
        cur.execute("SELECT case_id, COUNT(*) AS n FROM allegation_cases GROUP BY case_id")
        return {r["case_id"]: r["n"] for r in cur.fetchall()}


def list_case_ids_by_cause(cause_id: str) -> list[str]:
    with _cursor() as cur:
        cur.execute("SELECT id FROM cases WHERE cause_id = %s", (cause_id,))
        return [r["id"] for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Causes (a title each)
# ---------------------------------------------------------------------------

def list_causes(user_id: int) -> list[dict]:
    """The causes this user has any role on, each carrying that "role"."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.title, c.created_at, c.updated_at, uc.role
            FROM causes c JOIN eff_user_causes uc ON uc.cause_id = c.id AND uc.user_id = %s
            """,
            (user_id,),
        )
        cause_rows = cur.fetchall()
    return [
        {
            "id": c["id"], "title": _dec_text(c["title"]),
            "role": c["role"],
            "created_at": _iso(c["created_at"]), "updated_at": _iso(c["updated_at"]),
        }
        for c in cause_rows
    ]


def list_cause_names_only(user_id: int) -> list[dict]:
    """Causes this user has no role on but that hold something they can see -- a case, allegation, report or
    document shared with them directly. They get to see the cause's name and nothing else (no role is granted, so
    nothing else in the cause opens up). Each is {"id", "title", "created_at", "updated_at"}."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.title, c.created_at, c.updated_at FROM causes c
            WHERE c.id NOT IN (SELECT cause_id FROM eff_user_causes WHERE user_id = %(u)s)
              AND c.id IN (
                SELECT k.cause_id FROM cases k WHERE k.id IN (SELECT case_id FROM eff_user_cases WHERE user_id = %(u)s)
                UNION SELECT a.cause_id FROM allegations a WHERE a.id IN (SELECT allegation_id FROM eff_user_allegations WHERE user_id = %(u)s)
                UNION SELECT rc.cause_id FROM report_causes rc WHERE rc.report_id IN (SELECT report_id FROM eff_user_reports WHERE user_id = %(u)s)
                UNION SELECT sc.cause_id FROM source_causes sc WHERE sc.document_id IN (SELECT document_id FROM eff_user_sources WHERE user_id = %(u)s))
            """,
            {"u": user_id},
        )
        rows = cur.fetchall()
    return [{"id": c["id"], "title": _dec_text(c["title"]),
             "created_at": _iso(c["created_at"]), "updated_at": _iso(c["updated_at"])} for c in rows]


def cause_exists(cause_id: str) -> bool:
    return _exists("causes", cause_id)


def get_cause(cause_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT title, created_at, updated_at FROM causes WHERE id = %s", (cause_id,))
        row = cur.fetchone()
        if row is None:
            return None
    return {
        "title": _dec_text(row["title"]),
        "created_at": _iso(row["created_at"]), "updated_at": _iso(row["updated_at"]),
    }


def save_cause(cause_id: str, data: dict, owner_id: int | None = None) -> None:
    """Creates or renames a cause. Pass `owner_id` when creating, to record
    the creator's ownership in the same transaction."""
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO causes (id, title, created_at, updated_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title, updated_at = EXCLUDED.updated_at
            """,
            (cause_id, _enc_text(data["title"]), data["created_at"], data["updated_at"]),
        )
        if owner_id is not None:
            _grant(cur, owner_id, "cause", cause_id, "owner")



def _relink_orphans(cur, gone_kind: str, gone_id: str, new_cause_id: str) -> None:
    """Called just before a cause or case (`gone_kind`) is deleted: every
    report and source whose *only* association is that cause/case gets
    `new_cause_id` instead, so none is left associated with nothing (the
    ON DELETE CASCADE on the link tables would otherwise drop the link
    silently)."""
    for table_prefix, key in (("report", "report_id"), ("source", "document_id")):
        own = f"{table_prefix}_{gone_kind}s"
        other = f"{table_prefix}_{'case' if gone_kind == 'cause' else 'cause'}s"
        cur.execute(
            f"""
            INSERT INTO {table_prefix}_causes ({key}, cause_id)
            SELECT o.{key}, %s FROM {own} o
            WHERE o.{gone_kind}_id = %s
              AND NOT EXISTS (SELECT 1 FROM {own} x WHERE x.{key} = o.{key} AND x.{gone_kind}_id <> %s)
              AND NOT EXISTS (SELECT 1 FROM {other} y WHERE y.{key} = o.{key})
            ON CONFLICT DO NOTHING
            """,  # noqa: S608 (table/column names are fixed above)
            (new_cause_id, gone_id, gone_id),
        )


def cause_delete_blocker(cause_id: str, user_id: int) -> str | None:
    """Why `delete_cause` would refuse right now (the same checks), or None if it would go ahead."""
    with _cursor() as cur:
        for sql, message in (
            ("SELECT 1 FROM cases WHERE cause_id = %s LIMIT 1", "Cannot delete a cause that still has cases"),
            ("SELECT 1 FROM allegations WHERE cause_id = %s LIMIT 1", "Cannot delete a cause that still has allegations"),
        ):
            cur.execute(sql, (cause_id,))
            if cur.fetchone() is not None:
                return message
        cur.execute("SELECT COUNT(*) AS n FROM user_causes WHERE user_id = %s AND role IN ('owner', 'editor')", (user_id,))
        if cur.fetchone()["n"] <= 1:
            return "Cannot delete your last remaining cause"
    return None


def delete_cause(cause_id: str, fallback_cause_id: str, user_id: int) -> None:
    """Refused while the cause has cases or allegations, or is
    `user_id`'s last cause they can edit. Otherwise, in one transaction:
    reports/sources associated only with it move to `fallback_cause_id`,
    and so does `user_id`'s default if it was this cause."""
    with _cursor() as cur:
        cur.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", (user_id,))  # serializes this user's cause deletes
        if not _lock(cur, "causes", cause_id):
            return
        _refuse_if_any(cur, "SELECT 1 FROM cases WHERE cause_id = %s LIMIT 1", (cause_id,),
                       "Cannot delete a cause that still has cases")
        _refuse_if_any(cur, "SELECT 1 FROM allegations WHERE cause_id = %s LIMIT 1", (cause_id,),
                       "Cannot delete a cause that still has allegations")
        cur.execute("SELECT COUNT(*) AS n FROM user_causes WHERE user_id = %s AND role IN ('owner', 'editor')", (user_id,))
        if cur.fetchone()["n"] <= 1:
            raise DeleteBlocked("Cannot delete your last remaining cause")
        _relink_orphans(cur, "cause", cause_id, fallback_cause_id)
        cur.execute(
            "UPDATE users SET default_cause_id = %s WHERE id = %s AND default_cause_id = %s",
            (fallback_cause_id, user_id, cause_id),
        )
        cur.execute("DELETE FROM causes WHERE id = %s", (cause_id,))


def create_general_cause(user_id: int) -> str:
    """Creates a "General" cause owned by this user and makes it their
    default -- every user starts with one, so they always have a default
    cause. Returns its id."""
    now = datetime.now(timezone.utc).isoformat()
    cause_id = f"general-{uuid.uuid4().hex[:6]}"
    save_cause(cause_id, {"title": "General",
                          "created_at": now, "updated_at": now}, owner_id=user_id)
    set_default_cause(user_id, cause_id)
    return cause_id


def most_recently_updated_creatable_cause_id(user_id: int, exclude: str | None = None, owned_only: bool = True) -> str | None:
    """The most recently updated cause this user can create things in -- one
    they have at least "View and create" on -- optionally skipping `exclude`.
    Normally only causes they own are considered: what a collaborator shared is worked in
    by choosing the collaborator's account in the title bar (`owned_only=False` for a guest's key session)."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT c.id FROM causes c
            JOIN eff_user_causes uc ON uc.cause_id = c.id AND uc.user_id = %s AND uc.role = ANY(%s)
            WHERE c.id IS DISTINCT FROM %s
            ORDER BY c.updated_at DESC LIMIT 1
            """,
            (user_id, ["owner"] if owned_only else ["owner", "editor", "creator"], exclude),
        )
        row = cur.fetchone()
        return row["id"] if row else None


def get_default_cause(user_id: int) -> str | None:
    with _cursor() as cur:
        cur.execute("SELECT default_cause_id FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        return row["default_cause_id"] if row else None


def set_default_cause(user_id: int, cause_id: str) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE users SET default_cause_id = %s WHERE id = %s", (cause_id, user_id))


def set_show_advanced(user_id: int, show: bool) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE users SET show_advanced = %s WHERE id = %s", (show, user_id))


# The documents a user last opened (db/migrations/076_document_views.sql).

def record_document_view(user_id: int, document_id: str) -> None:
    with _cursor() as cur:
        cur.execute("INSERT INTO document_views (user_id, document_id) VALUES (%s, %s) "
                    "ON CONFLICT (user_id, document_id) DO UPDATE SET viewed_at = now()", (user_id, document_id))


def recently_viewed_documents(user_id: int) -> list[str]:
    """The ids of the documents this user has opened, the latest first. Not a check of access: callers only pick
    these out of the documents they are already listing."""
    with _cursor() as cur:
        cur.execute("SELECT document_id FROM document_views WHERE user_id = %s ORDER BY viewed_at DESC, document_id",
                    (user_id,))
        return [r["document_id"] for r in cur.fetchall()]


# Bookmarked cases of the case tracker (db/migrations/063_case_bookmarks.sql).

def case_bookmarks(user_id: int) -> list[str]:
    """The keys of the tracker cases this user has bookmarked, the latest bookmark first."""
    with _cursor() as cur:
        cur.execute("SELECT case_key FROM case_bookmarks WHERE user_id = %s ORDER BY created_at DESC, case_key", (user_id,))
        return [r["case_key"] for r in cur.fetchall()]


def set_case_bookmark(user_id: int, case_key: str, on: bool) -> None:
    with _cursor() as cur:
        if on:
            cur.execute("INSERT INTO case_bookmarks (user_id, case_key) VALUES (%s, %s) ON CONFLICT DO NOTHING", (user_id, case_key))
        else:
            cur.execute("DELETE FROM case_bookmarks WHERE user_id = %s AND case_key = %s", (user_id, case_key))


# Hearing alerts (db/migrations/052_hearing_alerts.sql; the logic is in hearing_alerts.py).

def cases_with_numbers() -> list[dict]:
    """[{"id", "name", "case_number"}] of every case that has a case number (decrypted)."""
    with _cursor() as cur:
        cur.execute("SELECT id, name, case_number FROM cases WHERE case_number <> ''")
        rows = cur.fetchall()
    return [{"id": r["id"], "name": _dec_text(r["name"]), "case_number": _dec_text(r["case_number"])} for r in rows]


def alert_dates_seen(case_id: str) -> set[str] | None:
    """The ISO hearing dates already dealt with for a case, or None if its baseline has not been taken."""
    with _cursor() as cur:
        cur.execute("SELECT 1 FROM hearing_alert_baselines WHERE case_id = %s", (case_id,))
        if cur.fetchone() is None:
            return None
        cur.execute("SELECT hearing_date FROM hearing_alerts WHERE case_id = %s", (case_id,))
        return {r["hearing_date"].isoformat() for r in cur.fetchall()}


def take_alert_baseline(case_id: str, dates: list[str]) -> None:
    """Records `dates` as already known (not emailed) and the case's baseline as taken."""
    with _cursor() as cur:
        cur.execute("INSERT INTO hearing_alert_baselines (case_id) VALUES (%s) ON CONFLICT DO NOTHING", (case_id,))
        for d in dates:
            cur.execute("INSERT INTO hearing_alerts (case_id, hearing_date, emailed) VALUES (%s, %s, false) ON CONFLICT DO NOTHING",
                        (case_id, d))


def mark_hearing_alerted(case_id: str, date: str) -> None:
    with _cursor() as cur:
        cur.execute("INSERT INTO hearing_alerts (case_id, hearing_date, emailed) VALUES (%s, %s, true) "
                    "ON CONFLICT (case_id, hearing_date) DO UPDATE SET emailed = true", (case_id, date))


def reminder_sent(case_id: str, date: str, days_before: int) -> bool:
    with _cursor() as cur:
        cur.execute("SELECT 1 FROM hearing_reminders WHERE case_id = %s AND hearing_date = %s AND days_before = %s",
                    (case_id, date, days_before))
        return cur.fetchone() is not None


def mark_reminder_sent(case_id: str, date: str, days_before: int) -> None:
    with _cursor() as cur:
        cur.execute("INSERT INTO hearing_reminders (case_id, hearing_date, days_before) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                    (case_id, date, days_before))


def server_notices_sent() -> set[str]:
    """The keys of the notices about the server (os_support_notice.py) that have been sent."""
    with _cursor() as cur:
        cur.execute("SELECT notice_key FROM server_notices")
        return {r["notice_key"] for r in cur.fetchall()}


def mark_server_notice_sent(key: str) -> None:
    with _cursor() as cur:
        cur.execute("INSERT INTO server_notices (notice_key) VALUES (%s) ON CONFLICT DO NOTHING", (key,))


def alert_recipients(case_id: str) -> list[tuple[str, bool]]:
    """[(decrypted address, owns the case)] of the signed-up, verified users with access to the case who want hearing alerts, and
    have not switched them off for this case. Owning the case, or the cause it is under, counts as owning it; anyone else is a
    collaborator."""
    with _cursor() as cur:
        cur.execute(
            """SELECT u.email,
                      EXISTS (SELECT 1 FROM user_cases o WHERE o.user_id = u.id AND o.case_id = e.case_id AND o.role = 'owner')
                      OR EXISTS (SELECT 1 FROM cases c JOIN user_causes o ON o.cause_id = c.cause_id
                                 WHERE c.id = e.case_id AND o.user_id = u.id AND o.role = 'owner') AS owns
               FROM eff_user_cases e JOIN users u ON u.id = e.user_id
               WHERE e.case_id = %s AND e.user_id > 0 AND u.email_verified_at IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM user_case_alerts_off x WHERE x.user_id = u.id AND x.case_id = e.case_id)""",
            (case_id,),
        )
        return sorted((_dec_text(r["email"]), r["owns"]) for r in cur.fetchall())


def admin_emails() -> list[str]:
    """The decrypted addresses of the administrators whose address is verified, for notices about the server."""
    with _cursor() as cur:
        cur.execute("SELECT email FROM users WHERE is_admin AND email_verified_at IS NOT NULL ORDER BY id")
        return [a for a in (_dec_text(r["email"]) for r in cur.fetchall()) if a]


def case_alerts_off(user_id: int) -> set[str]:
    """The ids of the cases this user has switched hearing alerts off for."""
    with _cursor() as cur:
        cur.execute("SELECT case_id FROM user_case_alerts_off WHERE user_id = %s", (user_id,))
        return {r["case_id"] for r in cur.fetchall()}


def set_case_alerts(user_id: int, case_id: str, on: bool) -> None:
    with _cursor() as cur:
        if on:
            cur.execute("DELETE FROM user_case_alerts_off WHERE user_id = %s AND case_id = %s", (user_id, case_id))
        else:
            cur.execute("INSERT INTO user_case_alerts_off (user_id, case_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (user_id, case_id))


def get_report_sections(user_id: int) -> list:
    """The reports-page layout of this user's workspace: [{"id", "name", "reports": [...]}]."""
    with _cursor() as cur:
        cur.execute("SELECT report_sections FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    return row["report_sections"] if row else []


def set_report_sections(user_id: int, sections: list) -> None:
    with _cursor() as cur:
        cur.execute(
            "UPDATE users SET report_sections = %s::jsonb WHERE id = %s",
            (json.dumps(sections), user_id),
        )


def get_document_sections(user_id: int) -> list:
    """The documents-page layout of this user's workspace: [{"id", "name", "documents": [...]}]."""
    with _cursor() as cur:
        cur.execute("SELECT document_sections FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    return row["document_sections"] if row else []


def set_document_sections(user_id: int, sections: list) -> None:
    with _cursor() as cur:
        cur.execute(
            "UPDATE users SET document_sections = %s::jsonb WHERE id = %s",
            (json.dumps(sections), user_id),
        )


def get_profile(user_id: int) -> dict:
    """{"full_name", "city", "country", "has_photo"} for the account page."""
    with _cursor() as cur:
        cur.execute(
            "SELECT full_name, city, country, photo IS NOT NULL AS has_photo FROM users WHERE id = %s",
            (user_id,),
        )
        row = dict(cur.fetchone())
    row["full_name"] = _dec_text(row["full_name"])
    return row


def set_profile(user_id: int, full_name: str, city: str, country: str) -> None:
    with _cursor() as cur:
        cur.execute(
            "UPDATE users SET full_name = %s, city = %s, country = %s WHERE id = %s",
            (_enc_text(full_name), city, country, user_id),
        )


def get_photo(user_id: int) -> bytes | None:
    with _cursor() as cur:
        cur.execute("SELECT photo FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    return encryptor.decrypt_bytes(bytes(row["photo"])) if row and row["photo"] is not None else None


def set_photo(user_id: int, photo: bytes | None) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE users SET photo = %s WHERE id = %s",
                    (None if photo is None else encryptor.encrypt_bytes(photo), user_id))


# The certificates of users who say they are advocates or doctors (db/migrations/064_professional_certificates.sql).

def list_certificates(user_id: int) -> dict[str, list[dict]]:
    """{profession: [{"id", "pages"}, in the order uploaded]} for the professions this user has certificates for."""
    with _cursor() as cur:
        cur.execute("SELECT id, profession, pages FROM user_certificates WHERE user_id = %s ORDER BY id", (user_id,))
        found = {}
        for r in cur.fetchall():
            found.setdefault(r["profession"], []).append({"id": r["id"], "pages": r["pages"]})
    return found


def get_certificate(user_id: int, profession: str, certificate_id: int) -> tuple[bytes, int] | None:
    """(one of the user's certificates, its number of pages), or None if they have no such certificate."""
    with _cursor() as cur:
        cur.execute("SELECT certificate, pages FROM user_certificates WHERE id = %s AND user_id = %s AND profession = %s",
                    (certificate_id, user_id, profession))
        row = cur.fetchone()
    return (encryptor.decrypt_bytes(bytes(row["certificate"])), row["pages"]) if row else None


def add_certificates(user_id: int, profession: str, certificates: list[tuple[bytes, int]], max_pages: int) -> list[dict] | None:
    """Keeps the certificates [(data, pages)] the user has just affirmed (see the upload in app.py), beside any they
    have for this profession. Returns all of them as list_certificates does, or None, keeping none of the new ones,
    if that would be more than `max_pages` pages in all."""
    encrypted = [(encryptor.encrypt_bytes(data), pages) for data, pages in certificates]
    with _cursor() as cur:
        cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,))  # so that two uploads at once can't pass the limit
        cur.execute("SELECT COALESCE(sum(pages), 0) AS n FROM user_certificates WHERE user_id = %s AND profession = %s",
                    (user_id, profession))
        if cur.fetchone()["n"] + sum(pages for _, pages in encrypted) > max_pages:
            return None
        for data, pages in encrypted:
            cur.execute("INSERT INTO user_certificates (user_id, profession, certificate, pages) VALUES (%s, %s, %s, %s)",
                        (user_id, profession, data, pages))
        cur.execute("SELECT id, pages FROM user_certificates WHERE user_id = %s AND profession = %s ORDER BY id", (user_id, profession))
        return [dict(r) for r in cur.fetchall()]


def delete_certificates(user_id: int, profession: str, certificate_id: int | None = None) -> None:
    """Removes one of the user's certificates for a profession, or with no id all of them."""
    with _cursor() as cur:
        cur.execute("DELETE FROM user_certificates WHERE user_id = %s AND profession = %s AND (%s::bigint IS NULL OR id = %s)",
                    (user_id, profession, certificate_id, certificate_id))


def set_password_hash(user_id: int, password_hash: str, keep_token_hash: str) -> None:
    """Saves a new password hash and signs the user out everywhere else."""
    with _cursor() as cur:
        cur.execute("UPDATE users SET password_hash = %s WHERE id = %s", (password_hash, user_id))
        cur.execute(
            "DELETE FROM user_sessions WHERE user_id = %s AND token_hash <> %s", (user_id, keep_token_hash),
        )


# ---------------------------------------------------------------------------
# Emailed one-time links: email verification and password reset (see
# db/migrations/027_email_verification.sql). Only the token's hash is stored.
# ---------------------------------------------------------------------------

def create_email_token(user_id: int, purpose: str, token_hash: str, expires_at: datetime) -> None:
    """Records a new link token, replacing this user's earlier one for the
    same purpose and sweeping out expired ones while it's at it."""
    with _cursor() as cur:
        cur.execute(
            "DELETE FROM email_tokens WHERE expires_at <= now() OR (user_id = %s AND purpose = %s)",
            (user_id, purpose),
        )
        cur.execute(
            "INSERT INTO email_tokens (token_hash, user_id, purpose, expires_at) VALUES (%s, %s, %s, %s)",
            (token_hash, user_id, purpose, expires_at),
        )


def email_token_is_valid(token_hash: str, purpose: str) -> bool:
    """Whether the token exists and hasn't expired, without using it up."""
    with _cursor() as cur:
        cur.execute(
            "SELECT 1 FROM email_tokens WHERE token_hash = %s AND purpose = %s AND expires_at > now()",
            (token_hash, purpose),
        )
        return cur.fetchone() is not None


def take_email_token(token_hash: str, purpose: str) -> int | None:
    """Uses up a still-unexpired token and returns its user's id (None if it
    doesn't exist, was already used, or has expired)."""
    with _cursor() as cur:
        cur.execute(
            "DELETE FROM email_tokens WHERE token_hash = %s AND purpose = %s AND expires_at > now() RETURNING user_id",
            (token_hash, purpose),
        )
        row = cur.fetchone()
    return row["user_id"] if row else None


def mark_email_verified(user_id: int) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE users SET email_verified_at = COALESCE(email_verified_at, now()) WHERE id = %s", (user_id,))


def reset_password(user_id: int, password_hash: str) -> None:
    """Saves a new password hash after a reset link was used: signs the user
    out everywhere (whoever knew the old password included), and counts the
    email address as verified, since the link reached its owner."""
    with _cursor() as cur:
        cur.execute(
            "UPDATE users SET password_hash = %s, email_verified_at = COALESCE(email_verified_at, now()) WHERE id = %s",
            (password_hash, user_id),
        )
        cur.execute("DELETE FROM user_sessions WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM email_tokens WHERE user_id = %s AND purpose = 'reset'", (user_id,))


# ---------------------------------------------------------------------------
# Allegations (+ inculpatory/exculpatory evidence, + "to prove" items each
# optionally linking some of that evidence, + linked cases)
# ---------------------------------------------------------------------------

_TO_PROVE_QUERY = """
    SELECT tp.allegation_id, tp.id, tp.title, tp.summary, tp.position, tp.created_by, tp.by_ai, tp.ai_edited,
           COALESCE(array_agg(tpe.evidence_id ORDER BY tpe.position) FILTER (WHERE tpe.evidence_id IS NOT NULL), '{{}}') AS evidence_ids
    FROM allegation_to_prove tp
    LEFT JOIN allegation_to_prove_evidence tpe ON tpe.to_prove_id = tp.id
    {where}
    GROUP BY tp.allegation_id, tp.id, tp.title, tp.summary, tp.position, tp.created_by, tp.by_ai, tp.ai_edited
    ORDER BY tp.position
"""


def _evidence_dict(row: dict) -> dict:
    return {"id": row["id"], "text": _dec_text(row["text"]), "report_id": row["report_id"] or "",
            "creator_id": row["created_by"], "by_ai": row["by_ai"],
            "ai_edited": row["ai_edited"]}


def _to_prove_dict(row: dict) -> dict:
    return {"id": row["id"], "title": _dec_text(row["title"]), "summary": _dec_text(row["summary"]),
            "evidence_ids": list(row["evidence_ids"]), "creator_id": row["created_by"], "by_ai": row["by_ai"],
            "ai_edited": row["ai_edited"]}


def _assemble_allegations(allegation_rows, evidence_rows, to_prove_rows, case_rows) -> list[dict]:
    evidence_by_allegation: dict[str, list] = {}
    for r in evidence_rows:
        evidence_by_allegation.setdefault(r["allegation_id"], []).append(r)
    to_prove_by_allegation: dict[str, list] = {}
    for t in to_prove_rows:
        to_prove_by_allegation.setdefault(t["allegation_id"], []).append(t)
    cases_by_allegation: dict[str, list] = {}
    for r in case_rows:
        cases_by_allegation.setdefault(r["allegation_id"], []).append(r["case_id"])

    items = []
    for a in allegation_rows:
        evidence = evidence_by_allegation.get(a["id"], [])
        items.append({
            "id": a["id"],
            "title": _dec_text(a["title"]),
            "description": _dec_text(a["description"]),
            "cause_id": a["cause_id"],
            "by_ai": a["by_ai"],
            "ai_edited": a["ai_edited"],
            "to_prove": [_to_prove_dict(t) for t in to_prove_by_allegation.get(a["id"], [])],
            "inculpatory": [_evidence_dict(r) for r in evidence if r["kind"] == "inculpatory"],
            "exculpatory": [_evidence_dict(r) for r in evidence if r["kind"] == "exculpatory"],
            "case_ids": cases_by_allegation.get(a["id"], []),
            "created_at": _iso(a["created_at"]),
            "updated_at": _iso(a["updated_at"]),
        })
    return items


def list_allegations(cause_ids: Collection[str], allegation_ids: Collection[str] = ()) -> list[dict]:
    """In display order (allegations/allegation_order.json's old job is now
    just ORDER BY order_index -- see set_allegation_order). Only those under
    `cause_ids` or named in `allegation_ids` -- callers pass the causes and
    allegations the user may see."""
    with _cursor() as cur:
        cur.execute(
            "SELECT id, title, description, cause_id, created_at, updated_at, by_ai, ai_edited FROM allegations "
            "WHERE cause_id = ANY(%s) OR id = ANY(%s) ORDER BY order_index",
            (list(cause_ids), list(allegation_ids)),
        )
        allegation_rows = cur.fetchall()
        cur.execute("SELECT allegation_id, id, kind, text, report_id, created_by, by_ai, ai_edited FROM allegation_evidence ORDER BY position")
        evidence_rows = cur.fetchall()
        cur.execute(_TO_PROVE_QUERY.format(where=""))
        to_prove_rows = cur.fetchall()
        cur.execute("SELECT allegation_id, case_id FROM allegation_cases ORDER BY position")
        case_rows = cur.fetchall()
    return _assemble_allegations(allegation_rows, evidence_rows, to_prove_rows, case_rows)


def get_allegation(allegation_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT id, title, description, cause_id, created_at, updated_at, by_ai, ai_edited FROM allegations WHERE id = %s", (allegation_id,))
        allegation_row = cur.fetchone()
        if allegation_row is None:
            return None
        cur.execute("SELECT allegation_id, id, kind, text, report_id, created_by, by_ai, ai_edited FROM allegation_evidence WHERE allegation_id = %s ORDER BY position", (allegation_id,))
        evidence_rows = cur.fetchall()
        cur.execute(_TO_PROVE_QUERY.format(where="WHERE tp.allegation_id = %s"), (allegation_id,))
        to_prove_rows = cur.fetchall()
        cur.execute("SELECT allegation_id, case_id FROM allegation_cases WHERE allegation_id = %s ORDER BY position", (allegation_id,))
        case_rows = cur.fetchall()
    return _assemble_allegations([allegation_row], evidence_rows, to_prove_rows, case_rows)[0]


def allegation_saved_by_hand(allegation_id: str) -> bool:
    """Whether a person has ever saved a change to the allegation, going by the activity log (AI's own saves are marked)."""
    with _cursor() as cur:
        cur.execute("SELECT 1 FROM cause_activity WHERE resource_kind = 'allegation' AND resource_id = %s "
                    "AND action = 'save' AND detail NOT LIKE 'Changed by AI%%' LIMIT 1", (allegation_id,))
        return cur.fetchone() is not None


def save_allegation(allegation_id: str, data: dict, actor_id: int | None = None) -> None:
    """Creates or overwrites an allegation; evidence and "to prove" items not
    saved before are recorded as added by `actor_id`, the others keep their creator."""
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO allegations (id, cause_id, title, description, order_index, created_at, updated_at, by_ai, ai_edited)
            VALUES (%s, %s, %s, %s, (SELECT COALESCE(MAX(order_index), -1) + 1 FROM allegations), %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                cause_id = EXCLUDED.cause_id, title = EXCLUDED.title, description = EXCLUDED.description,
                updated_at = EXCLUDED.updated_at, ai_edited = allegations.ai_edited OR EXCLUDED.ai_edited
            """,
            (allegation_id, data["cause_id"], _enc_text(data["title"]), _enc_text(data["description"]),
             data["created_at"], data["updated_at"], bool(data.get("by_ai")),
             bool(data.get("ai_edited"))),
        )
        # who added each item is kept across the rewrite; the AI marks are only ever set by the AI's own tools
        flagged = {(flag, table): _items_flagged(cur, flag, table, "allegation_id", allegation_id)
                   for flag in ("by_ai", "ai_edited") for table in ("allegation_evidence", "allegation_to_prove")}
        evidence_creators = _item_creators(cur, "allegation_evidence", "allegation_id", allegation_id)
        to_prove_creators = _item_creators(cur, "allegation_to_prove", "allegation_id", allegation_id)
        cur.execute("DELETE FROM allegation_evidence WHERE allegation_id = %s", (allegation_id,))  # cascades to allegation_to_prove_evidence
        for kind in ("inculpatory", "exculpatory"):
            for position, item in enumerate(data.get(kind) or []):
                cur.execute(
                    "INSERT INTO allegation_evidence (id, allegation_id, kind, text, report_id, position, created_by, by_ai, ai_edited) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (item["id"], allegation_id, kind, _enc_text(item.get("text", "")), item.get("report_id") or None, position,
                     evidence_creators.get(item["id"], actor_id),
                     item["id"] in flagged["by_ai", "allegation_evidence"] or bool(item.get("by_ai")),
                     item["id"] in flagged["ai_edited", "allegation_evidence"] or bool(item.get("ai_edited"))),
                )
        cur.execute("DELETE FROM allegation_to_prove WHERE allegation_id = %s", (allegation_id,))  # cascades to allegation_to_prove_evidence
        for position, item in enumerate(data.get("to_prove") or []):
            cur.execute(
                "INSERT INTO allegation_to_prove (id, allegation_id, title, summary, position, created_by, by_ai, ai_edited) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (item["id"], allegation_id, _enc_text(item.get("title", "")), _enc_text(item.get("summary", "")), position,
                 to_prove_creators.get(item["id"], actor_id), item["id"] in flagged["by_ai", "allegation_to_prove"] or bool(item.get("by_ai")),
                 item["id"] in flagged["ai_edited", "allegation_to_prove"] or bool(item.get("ai_edited"))),
            )
            for link_position, evidence_id in enumerate(item.get("evidence_ids") or []):
                cur.execute(
                    "INSERT INTO allegation_to_prove_evidence (to_prove_id, evidence_id, position) VALUES (%s, %s, %s)",
                    (item["id"], evidence_id, link_position),
                )
        cur.execute("DELETE FROM allegation_cases WHERE allegation_id = %s", (allegation_id,))
        for position, case_id in enumerate(data.get("case_ids") or []):
            cur.execute(
                "INSERT INTO allegation_cases (allegation_id, case_id, position) VALUES (%s, %s, %s)",
                (allegation_id, case_id, position),
            )


def delete_allegation(allegation_id: str) -> None:
    """Refused while any of its evidence has a report linked."""
    with _cursor() as cur:
        if not _lock(cur, "allegations", allegation_id):
            return
        _refuse_if_any(cur, "SELECT 1 FROM allegation_evidence WHERE allegation_id = %s AND report_id IS NOT NULL LIMIT 1",
                       (allegation_id,), "Cannot delete an allegation that still has reports linked to its evidence")
        cur.execute("DELETE FROM allegations WHERE id = %s", (allegation_id,))


def set_allegation_order(order: list[str]) -> list[str]:
    """Persists a new display order. `order` need not mention every
    allegation -- anything left unmentioned keeps its place, appended after
    the ones just reordered, in its previous relative order."""
    with _cursor() as cur:
        cur.execute("SELECT id FROM allegations ORDER BY order_index")
        current_order = [r["id"] for r in cur.fetchall()]
        existing_ids = set(current_order)

        seen: list[str] = []
        for allegation_id in order:
            if allegation_id in existing_ids and allegation_id not in seen:
                seen.append(allegation_id)
        seen_set = set(seen)
        seen += [allegation_id for allegation_id in current_order if allegation_id not in seen_set]

        for index, allegation_id in enumerate(seen):
            cur.execute("UPDATE allegations SET order_index = %s WHERE id = %s", (index, allegation_id))
    return seen


# ---------------------------------------------------------------------------
# Users and their sign-in sessions. Only a password *hash* ever reaches this
# module (see auth.py's User class) -- never the password itself -- and only
# a session token's SHA-256, never the token the browser holds.
# ---------------------------------------------------------------------------

def _email_hash(email: str) -> str:
    """Lookup key for an email (emails are stored encrypted): a keyed hash of
    the lowercased address."""
    return encryptor.blind_index(email.strip().lower())


def create_user(email: str, password_hash: str) -> dict | None:
    """{"id", "email", "password_hash"} for the new user, or None if that
    email (case-insensitively) is already registered."""
    try:
        with _cursor() as cur:
            cur.execute(
                "INSERT INTO users (email, email_hash, password_hash, storage_dir) VALUES (%s, %s, %s, %s) RETURNING id, password_hash",
                (_enc_text(email), _email_hash(email), password_hash, owner_dir_name(email)),
            )
            return {**cur.fetchone(), "email": email}
    except psycopg2.errors.UniqueViolation:
        return None


def get_user_by_email(email: str) -> dict | None:
    with _cursor() as cur:
        cur.execute(
            "SELECT id, email, password_hash, is_admin, is_content_creator, ai_user, agent_user, email_verified_at FROM users WHERE email_hash = %s",
            (_email_hash(email),),
        )
        row = cur.fetchone()
    return {**row, "email": _dec_text(row["email"])} if row else None


def create_session(user_id: int, token_hash: str, expires_at: datetime) -> None:
    """Records a new sign-in, clearing out any of this user's sessions that
    have already expired while it's at it."""
    with _cursor() as cur:
        cur.execute("DELETE FROM user_sessions WHERE user_id = %s AND expires_at <= now()", (user_id,))
        cur.execute(
            "INSERT INTO user_sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
            (token_hash, user_id, expires_at),
        )


def get_session_user(token_hash: str) -> dict | None:
    """{"id", "email", "password_hash"} of the user a still-unexpired
    session belongs to, else None. Also notes that they were just active, at
    most once a minute so that most requests write nothing."""
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE users u SET last_active_at = now()
            FROM user_sessions s
            WHERE s.token_hash = %s AND s.expires_at > now() AND u.id = s.user_id
              AND (u.last_active_at IS NULL OR u.last_active_at < now() - interval '1 minute')
            """,
            (token_hash,),
        )
        cur.execute(
            """
            SELECT u.id, u.email, u.password_hash, u.show_advanced, u.is_admin, u.is_content_creator, u.ai_user, u.agent_user, u.email_verified_at
            FROM user_sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = %s AND s.expires_at > now()
            """,
            (token_hash,),
        )
        row = cur.fetchone()
    return {**row, "email": _dec_text(row["email"])} if row else None


def delete_session(token_hash: str) -> None:
    with _cursor() as cur:
        cur.execute("DELETE FROM user_sessions WHERE token_hash = %s", (token_hash,))


def record_signup_attempt(ip: str, limit: int, window_seconds: int) -> bool:
    """Counts a sign-up attempt from `ip` unless it already made `limit`
    within the last `window_seconds`; returns whether it was allowed.
    Refused attempts aren't recorded, so the window slides rather than
    extending itself."""
    ip = encryptor.blind_index(ip)  # keys can embed email addresses, so never store them as given
    with _cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (ip,))  # serialize this IP's checks across workers
        cur.execute("DELETE FROM signup_attempts WHERE attempted_at <= now() - make_interval(secs => %s)", (window_seconds,))
        cur.execute("SELECT count(*) AS n FROM signup_attempts WHERE ip = %s", (ip,))
        if cur.fetchone()["n"] >= limit:
            return False
        cur.execute("INSERT INTO signup_attempts (ip) VALUES (%s)", (ip,))
    return True


def get_key_vault_admin_password_hash() -> str | None:
    """The key vault admin's own password hash (see key_gate.py), or None if
    the password has never been changed from the built-in default."""
    with _cursor() as cur:
        cur.execute("SELECT password_hash FROM key_vault_admin WHERE id = 1")
        row = cur.fetchone()
    return row["password_hash"] if row else None


def set_key_vault_admin_password_hash(password_hash: str) -> None:
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO key_vault_admin (id, password_hash) VALUES (1, %s)
            ON CONFLICT (id) DO UPDATE SET password_hash = EXCLUDED.password_hash, changed_at = now()
            """,
            (password_hash,),
        )


def create_signup_captcha(captcha_id: str, answer: str, expires_at: datetime) -> None:
    """Records a captcha challenge, sweeping out expired ones while it's at it."""
    with _cursor() as cur:
        cur.execute("DELETE FROM signup_captchas WHERE expires_at <= now()")
        cur.execute(
            "INSERT INTO signup_captchas (id, answer, expires_at) VALUES (%s, %s, %s)",
            (captcha_id, answer, expires_at),
        )


def take_signup_captcha_answer(captcha_id: str) -> str | None:
    """Removes a still-unexpired captcha challenge and returns its answer
    (None if it doesn't exist, was already used, or has expired), so each
    challenge can be answered only once."""
    with _cursor() as cur:
        cur.execute(
            "DELETE FROM signup_captchas WHERE id = %s AND expires_at > now() RETURNING answer",
            (captcha_id,),
        )
        row = cur.fetchone()
    return row["answer"] if row else None


# ---------------------------------------------------------------------------
# Per-object access roles (owner / editor / viewer) -- one association table
# per kind of object, see db/migrations/001_users_and_access.sql. A user with
# no row for an object has no access to it at all.
# ---------------------------------------------------------------------------

_ACCESS_TABLES = {
    "cause": ("user_causes", "cause_id"),
    "case": ("user_cases", "case_id"),
    "report": ("user_reports", "report_id"),
    "source": ("user_sources", "document_id"),
    "allegation": ("user_allegations", "allegation_id"),
}


def _grant(cur, user_id: int, kind: str, object_id: str, role: str) -> None:
    table, column = _ACCESS_TABLES[kind]
    cur.execute(
        f"""
        INSERT INTO {table} (user_id, {column}, role) VALUES (%s, %s, %s)
        ON CONFLICT (user_id, {column}) DO UPDATE SET role = EXCLUDED.role
        """,  # noqa: S608 (table/column come from _ACCESS_TABLES, never from input)
        (user_id, object_id, role),
    )


def get_role(user_id: int, kind: str, object_id: str) -> str | None:
    """"owner" / "editor" / "viewer", or None if this user has no access to
    that object (including when it doesn't exist). Counts access inherited
    from parent objects -- see db/migrations/016_inherited_access.sql."""
    table, column = _ACCESS_TABLES[kind]
    name = f"role_of_{kind}"
    with _cursor() as cur:
        # Prepared, with one plan for all values: planning a query on these views of views takes many times as long
        # as running it. The plan is kept, not the answer.
        if name not in cur.connection.prepared:
            cur.execute(f"PREPARE {name} AS SELECT role FROM eff_{table} WHERE user_id = $1 AND {column} = $2")  # noqa: S608
            cur.connection.prepared.add(name)
        cur.execute(f"SET LOCAL plan_cache_mode = force_generic_plan; EXECUTE {name}(%s, %s)", (user_id, object_id))  # noqa: S608
        row = cur.fetchone()
    return row["role"] if row else None


def has_other_users(kind: str, object_id: str, user_id: int) -> bool:
    """Whether anyone besides this user has a role on the object."""
    table, column = _ACCESS_TABLES[kind]
    with _cursor() as cur:
        cur.execute(f"SELECT 1 FROM eff_{table} WHERE {column} = %s AND user_id <> %s LIMIT 1", (object_id, user_id))  # noqa: S608
        return cur.fetchone() is not None


def can_open_all(user_id: int, kind: str, object_ids) -> bool:
    """Whether the user has a role on every one of them: one query, where get_role for each takes seconds on a case's
    worth of documents."""
    wanted = set(object_ids)
    return not wanted or wanted <= accessible_ids(user_id, kind)


def accessible_ids(user_id: int, kind: str) -> set[str]:
    """Ids of every object of this kind the user has any role on (direct or inherited)."""
    table, column = _ACCESS_TABLES[kind]
    with _cursor() as cur:
        cur.execute(f"SELECT {column} AS id FROM eff_{table} WHERE user_id = %s", (user_id,))  # noqa: S608
        return {r["id"] for r in cur.fetchall()}


def owner_names(kind: str, object_ids: list[str]) -> dict[str, tuple[int, str]]:
    """{object id: (owner's user id, owner's name)} for these objects -- the
    earliest owner if several -- naming them by full name, else email."""
    if not object_ids:
        return {}
    table, column = _ACCESS_TABLES[kind]
    with _cursor() as cur:
        cur.execute(
            f"SELECT DISTINCT ON (a.{column}) a.{column} AS object_id, u.id AS user_id, u.full_name, u.email "  # noqa: S608
            f"FROM {table} a JOIN users u ON u.id = a.user_id WHERE a.role = 'owner' AND a.{column} = ANY(%s) "
            f"ORDER BY a.{column}, a.created_at, u.id",
            (list(object_ids),),
        )
        return {r["object_id"]: (r["user_id"], _dec_text(r["full_name"]) or _dec_text(r["email"])) for r in cur.fetchall()}


def document_annexed_in_viewable_report(user_id: int, document_id: str) -> bool:
    """Whether the document is annexed in a report the user can view, so they may see its whole pages there."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT EXISTS(SELECT 1 FROM report_annexure_documents rad
                          JOIN eff_user_reports ur ON ur.report_id = rad.report_id
                          WHERE ur.user_id = %s AND rad.document_id = %s) AS ok
            """,
            (user_id, document_id),
        )
        return bool(cur.fetchone()["ok"])


def can_view_snippet_images(user_id: int, document_id: str) -> bool:
    """Snippet PNGs get embedded in reports, so they're visible to anyone
    who can view either their source document or a report drawing on that
    document -- otherwise sharing a report would show its reader broken
    images."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT EXISTS(SELECT 1 FROM eff_user_sources WHERE user_id = %s AND document_id = %s)
                OR EXISTS(SELECT 1 FROM reports r JOIN eff_user_reports ur ON ur.report_id = r.id
                          WHERE ur.user_id = %s AND r.source_document_id = %s) AS ok
            """,
            (user_id, document_id, user_id, document_id),
        )
        return cur.fetchone()["ok"]


# ---------------------------------------------------------------------------
# Collaborations (db/migrations/015_collaborations.sql): one row per pair of
# users, created by an invitation and confirmed when the invitee accepts.
# Between confirmed collaborators, an owner shares objects by adding
# viewer/editor rows to the access tables above.
# ---------------------------------------------------------------------------

# kind -> (object table, display-title column)
_OBJECT_TITLES = {
    "cause": ("causes", "title"),
    "case": ("cases", "name"),
    "allegation": ("allegations", "title"),
    "report": ("reports", "name"),
    "source": ("documents", "title"),
}
# Every kind's title column is stored encrypted, so it can be neither read nor
# ordered by in SQL -- the listings below decrypt and sort in Python.
SHARE_KINDS = tuple(_OBJECT_TITLES)


def share_roles(kind: str) -> tuple[str, ...]:
    """The roles an owner can grant on this kind of object. "creator" (View
    and create) only makes sense on a cause, the one object things are
    created under."""
    return ("viewer", "creator", "editor") if kind == "cause" else ("viewer", "editor")


def key_permissions(kind: str) -> tuple[str, ...]:
    """What a Share link can allow. Anyone may hold a link, so a link can
    only let its holder view -- except for a report or document, which it can
    let them edit (a report's link covers its documents)."""
    return ("viewer", "editor") if kind in ("report", "source") else ("viewer",)


def find_collaboration(user_a: int, user_b: int) -> dict | None:
    """The collaboration between two users, whoever invited whom."""
    with _cursor() as cur:
        cur.execute(
            "SELECT id, inviter_id, invitee_id, status FROM collaborations "
            "WHERE (inviter_id = %s AND invitee_id = %s) OR (inviter_id = %s AND invitee_id = %s)",
            (user_a, user_b, user_b, user_a),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def create_collaboration(inviter_id: int, invitee_id: int) -> int | None:
    """Id of the new pending invitation, or None if these two already have one."""
    try:
        with _cursor() as cur:
            cur.execute(
                "INSERT INTO collaborations (inviter_id, invitee_id) VALUES (%s, %s) RETURNING id",
                (inviter_id, invitee_id),
            )
            return cur.fetchone()["id"]
    except psycopg2.errors.UniqueViolation:
        return None


def get_collaboration(collaboration_id: int) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT id, inviter_id, invitee_id, status FROM collaborations WHERE id = %s", (collaboration_id,))
        row = cur.fetchone()
    return dict(row) if row else None


def list_collaborations(user_id: int) -> list[dict]:
    """Every collaboration this user is part of, most recent activity first:
    {"id", "other_id", "email", "status" ("sent" / "received" / "confirmed"),
    "at", "is_new"}. `is_new` marks an invitation just received, or an
    acceptance the user has yet to see."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.inviter_id, c.status, c.inviter_seen,
                   COALESCE(c.responded_at, c.created_at) AS at,
                   o.id AS other_id, o.email
            FROM collaborations c
            JOIN users o ON o.id = CASE WHEN c.inviter_id = %s THEN c.invitee_id ELSE c.inviter_id END
            WHERE c.inviter_id = %s OR c.invitee_id = %s
            ORDER BY at DESC, c.id DESC
            """,
            (user_id, user_id, user_id),
        )
        rows = cur.fetchall()
    items = []
    for r in rows:
        mine = r["inviter_id"] == user_id
        status = "confirmed" if r["status"] == "confirmed" else ("sent" if mine else "received")
        items.append({
            "id": r["id"], "other_id": r["other_id"], "email": _dec_text(r["email"]), "status": status, "at": _iso(r["at"]),
            "is_new": status == "received" or (status == "confirmed" and mine and not r["inviter_seen"]),
        })
    return items


def accept_collaboration(collaboration_id: int, user_id: int) -> bool:
    """Confirms a pending invitation addressed to `user_id`."""
    with _cursor() as cur:
        cur.execute(
            "UPDATE collaborations SET status = 'confirmed', responded_at = now() "
            "WHERE id = %s AND invitee_id = %s AND status = 'pending' RETURNING inviter_id",
            (collaboration_id, user_id),
        )
        row = cur.fetchone()
        if row is None:
            return False
        _grant_approved_invitations(cur, row["inviter_id"], user_id)
        return True


def delete_pending_collaboration(collaboration_id: int, user_id: int) -> bool:
    """Withdraws an invitation the user sent, or declines one they received."""
    with _cursor() as cur:
        cur.execute(
            "DELETE FROM collaborations WHERE id = %s AND status = 'pending' AND (inviter_id = %s OR invitee_id = %s) "
            "RETURNING inviter_id, invitee_id",
            (collaboration_id, user_id, user_id),
        )
        row = cur.fetchone()
        if row is None:
            return False
        # What the owner had approved must not come back with a later invitation.
        _cancel_invitations(cur, row["inviter_id"], row["invitee_id"], ("approved",))
        return True


def end_collaboration(collaboration_id: int, user_a: int, user_b: int) -> None:
    """Ends a confirmed collaboration and, with it, all sharing between the
    two: every role either holds on the other's objects is removed, in one
    transaction with the collaboration itself."""
    with _cursor() as cur:
        for kind, (table, column) in _ACCESS_TABLES.items():
            for owner, other in ((user_a, user_b), (user_b, user_a)):
                cur.execute(
                    f"DELETE FROM {table} WHERE user_id = %s AND role <> 'owner' "  # noqa: S608 (fixed names)
                    f"AND {column} IN (SELECT {column} FROM {table} WHERE user_id = %s AND role = 'owner')",
                    (other, owner),
                )
        cur.execute("DELETE FROM collaborations WHERE id = %s AND status = 'confirmed'", (collaboration_id,))
        _cancel_invitations(cur, user_a, user_b, ("requested", "approved"))


def count_notifications(user_id: int) -> int:
    """Invitations awaiting this user's answer, their invitations that were
    accepted and they haven't looked at yet, and admins' invitations on their
    behalf awaiting approval."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT (SELECT count(*) FROM collaborations
                    WHERE (invitee_id = %s AND status = 'pending')
                       OR (inviter_id = %s AND status = 'confirmed' AND NOT inviter_seen))
                 + (SELECT count(*) FROM admin_invitations WHERE owner_id = %s AND status = 'requested') AS n
            """,
            (user_id, user_id, user_id),
        )
        return cur.fetchone()["n"]


def mark_acceptances_seen(user_id: int) -> None:
    with _cursor() as cur:
        cur.execute(
            "UPDATE collaborations SET inviter_seen = TRUE WHERE inviter_id = %s AND status = 'confirmed' AND NOT inviter_seen",
            (user_id,),
        )


def list_owned_objects(user_id: int) -> dict[str, list[dict]]:
    """kind -> [{"id", "title"}] of everything this user owns (and so can share)."""
    result = {}
    with _cursor() as cur:
        for kind, (table, column) in _ACCESS_TABLES.items():
            obj_table, title_col = _OBJECT_TITLES[kind]
            cur.execute(
                f"SELECT o.id, o.{title_col} AS title FROM {obj_table} o "  # noqa: S608 (fixed names)
                f"JOIN {table} a ON a.{column} = o.id AND a.user_id = %s AND a.role = 'owner'",
                (user_id,),
            )
            rows = [(_dec_text(r["title"]), r["id"]) for r in cur.fetchall()]
            rows.sort(key=lambda t: (t[0].lower(), t[1]))
            result[kind] = [{"id": i, "title": title or i} for title, i in rows]
    return result


def list_shared_objects(owner_id: int, collaborator_id: int) -> dict[str, list[dict]]:
    """kind -> [{"id", "title", "role", "direct"}]: the objects `owner_id`
    owns that `collaborator_id` can reach without owning. "role" is their
    effective role; "direct" the role granted on the object itself, or None
    when it's reached only through a parent."""
    result = {}
    with _cursor() as cur:
        for kind, (table, column) in _ACCESS_TABLES.items():
            obj_table, title_col = _OBJECT_TITLES[kind]
            cur.execute(
                f"SELECT o.id, o.{title_col} AS title, e.role, d.role AS direct FROM {obj_table} o "  # noqa: S608 (fixed names)
                f"JOIN {table} a ON a.{column} = o.id AND a.user_id = %s AND a.role = 'owner' "
                f"JOIN eff_{table} e ON e.{column} = o.id AND e.user_id = %s AND e.role <> 'owner' "
                f"LEFT JOIN {table} d ON d.{column} = o.id AND d.user_id = %s",
                (owner_id, collaborator_id, collaborator_id),
            )
            rows = [({**r, "title": _dec_text(r["title"])}) for r in cur.fetchall()]
            rows.sort(key=lambda r: (r["title"].lower(), r["id"]))
            result[kind] = [
                {"id": r["id"], "title": r["title"] or r["id"], "role": r["role"], "direct": r["direct"]}
                for r in rows
            ]
    return result


def set_shared_objects(owner_id: int, collaborator_id: int, grants: dict[str, dict[str, str]]) -> None:
    """Makes the collaborator's roles on the owner's objects of each kind
    named in `grants` ({kind: {object_id: "viewer" | "creator" | "editor"}}) exactly
    those: objects not listed lose the collaborator's access. Only objects
    the owner owns are touched, and a role of "owner" is never granted,
    changed or removed."""
    with _cursor() as cur:
        for kind, wanted in grants.items():
            table, column = _ACCESS_TABLES[kind]
            cur.execute(f"SELECT {column} AS id FROM {table} WHERE user_id = %s AND role = 'owner'", (owner_id,))  # noqa: S608
            owned = {r["id"] for r in cur.fetchall()}
            keep = [oid for oid in wanted if oid in owned]
            cur.execute(
                f"DELETE FROM {table} WHERE user_id = %s AND role <> 'owner' "  # noqa: S608
                f"AND {column} = ANY(%s) AND NOT ({column} = ANY(%s))",
                (collaborator_id, list(owned), keep),
            )
            for oid in keep:
                cur.execute(
                    f"INSERT INTO {table} (user_id, {column}, role) VALUES (%s, %s, %s) "  # noqa: S608
                    f"ON CONFLICT (user_id, {column}) DO UPDATE SET role = EXCLUDED.role WHERE {table}.role <> 'owner'",
                    (collaborator_id, oid, wanted[oid]),
                )


def change_access(owner_id: int, collaborator_id: int, changes: dict[str, dict[str, str]]) -> list[tuple]:
    """Sets the collaborator's direct role on just the objects named ({kind: {object_id: role, or "" for none}}),
    leaving the rest alone. Only objects `owner_id` owns are touched, and never a role of "owner". Returns what
    actually changed, as (kind, object_id, old role or "", new role or "")."""
    done = []
    with _cursor() as cur:
        for kind, wanted in changes.items():
            table, column = _ACCESS_TABLES[kind]
            for object_id, role in wanted.items():
                cur.execute(f"SELECT 1 FROM {table} WHERE user_id = %s AND {column} = %s AND role = 'owner'",  # noqa: S608
                            (owner_id, object_id))
                if cur.fetchone() is None:
                    continue
                cur.execute(f"SELECT role FROM {table} WHERE user_id = %s AND {column} = %s FOR UPDATE",  # noqa: S608
                            (collaborator_id, object_id))
                row = cur.fetchone()
                old = row["role"] if row else ""
                if old == "owner" or old == role:
                    continue
                if role:
                    cur.execute(
                        f"INSERT INTO {table} (user_id, {column}, role) VALUES (%s, %s, %s) "  # noqa: S608
                        f"ON CONFLICT (user_id, {column}) DO UPDATE SET role = EXCLUDED.role WHERE {table}.role <> 'owner'",
                        (collaborator_id, object_id, role),
                    )
                else:
                    cur.execute(f"DELETE FROM {table} WHERE user_id = %s AND {column} = %s AND role <> 'owner'",  # noqa: S608
                                (collaborator_id, object_id))
                done.append((kind, object_id, old, role))
    return done


# ---------------------------------------------------------------------------
# Admin invitations (db/migrations/075_admin_invitations.sql): a site admin
# with edit access invites someone to another user's object; the owner
# approves, the invitee accepts the owner's collaboration, and only then is
# the role granted.
# ---------------------------------------------------------------------------

_ROLE_ORDER = "CASE {} WHEN 'owner' THEN 4 WHEN 'editor' THEN 3 WHEN 'creator' THEN 2 ELSE 1 END"


def object_owner(kind: str, object_id: str) -> int | None:
    table, column = _ACCESS_TABLES[kind]
    with _cursor() as cur:
        cur.execute(f"SELECT user_id FROM {table} WHERE {column} = %s AND role = 'owner' ORDER BY user_id LIMIT 1",  # noqa: S608
                    (object_id,))
        row = cur.fetchone()
    return row["user_id"] if row else None


def object_title(kind: str, object_id: str) -> str:
    table, column = _OBJECT_TITLES[kind]
    with _cursor() as cur:
        cur.execute(f"SELECT {column} AS title FROM {table} WHERE id = %s", (object_id,))  # noqa: S608 (fixed names)
        row = cur.fetchone()
    return (_dec_text(row["title"]) if row else None) or object_id


def create_admin_invitation(owner_id: int, invitee_id: int, proposer_id: int, kind: str, object_id: str,
                            role: str, token_hash: str, token_expires_at: datetime) -> int | None:
    """Id of the new invitation, or None if this person already has an open one for this object."""
    try:
        with _cursor() as cur:
            cur.execute(
                "INSERT INTO admin_invitations (owner_id, invitee_id, proposer_id, kind, object_id, role, token_hash, "
                "token_expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (owner_id, invitee_id, proposer_id, kind, object_id, role, token_hash, token_expires_at),
            )
            return cur.fetchone()["id"]
    except psycopg2.errors.UniqueViolation:
        return None


def get_admin_invitation(invitation_id: int) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT id, owner_id, invitee_id, proposer_id, kind, object_id, role, status "
                    "FROM admin_invitations WHERE id = %s", (invitation_id,))
        row = cur.fetchone()
    return dict(row) if row else None


def get_admin_invitation_by_token(token_hash: str) -> dict | None:
    """The invitation an emailed approval link is for, while it is still waiting for the owner and the link is fresh."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM admin_invitations WHERE token_hash = %s AND status = 'requested' "
                    "AND token_expires_at > now()", (token_hash,))
        row = cur.fetchone()
    return dict(row) if row else None


def user_email(user_id: int) -> str | None:
    with _cursor() as cur:
        cur.execute("SELECT email FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    return _dec_text(row["email"]) if row else None


def describe_admin_invitation(row: dict) -> dict:
    return _described([row])[0]


def _described(rows) -> list[dict]:
    """Invitation rows with the people and the object named."""
    names = user_names([r[k] for r in rows for k in ("owner_id", "proposer_id")])
    with _cursor() as cur:
        cur.execute("SELECT id, email FROM users WHERE id = ANY(%s)", ([r["invitee_id"] for r in rows],))
        emails = {u["id"]: _dec_text(u["email"]) for u in cur.fetchall()}
    return [{"id": r["id"], "kind": r["kind"], "object_id": r["object_id"], "role": r["role"], "status": r["status"],
             "at": _iso(r["created_at"]), "email": emails.get(r["invitee_id"], ""),
             "owner": names.get(r["owner_id"], ""), "proposer": names.get(r["proposer_id"], ""),
             "title": object_title(r["kind"], r["object_id"])} for r in rows]


def list_invitations_to_approve(owner_id: int) -> list[dict]:
    """Invitations awaiting this owner's answer, oldest first. Those for objects they no longer own are left out."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM admin_invitations WHERE owner_id = %s AND status = 'requested' ORDER BY id", (owner_id,))
        rows = cur.fetchall()
    return _described([r for r in rows if object_owner(r["kind"], r["object_id"]) == owner_id])


def list_invitations_made(proposer_id: int, kind: str, object_id: str) -> list[dict]:
    """This admin's invitations to this object, newest first."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM admin_invitations WHERE proposer_id = %s AND kind = %s AND object_id = %s "
                    "ORDER BY id DESC LIMIT 20", (proposer_id, kind, object_id))
        rows = cur.fetchall()
    return _described(rows)


def close_admin_invitation(invitation_id: int, status: str) -> bool:
    """Declines or cancels an invitation not yet granted."""
    with _cursor() as cur:
        cur.execute("UPDATE admin_invitations SET status = %s, decided_at = now() "
                    "WHERE id = %s AND status IN ('requested', 'approved')", (status, invitation_id))
        return cur.rowcount == 1


def approve_admin_invitation(invitation_id: int, owner_id: int) -> str | None:
    """The owner's approval. "granted" if the two already collaborate; "invited" if the invitee has yet to accept the
    owner's invitation (created here if there is none); None if there was nothing to approve."""
    with _cursor() as cur:
        cur.execute(
            "UPDATE admin_invitations SET status = 'approved', decided_at = now() "
            "WHERE id = %s AND owner_id = %s AND status = 'requested' RETURNING invitee_id",
            (invitation_id, owner_id),
        )
        row = cur.fetchone()
        if row is None:
            return None
        invitee_id = row["invitee_id"]
        cur.execute(
            "INSERT INTO collaborations (inviter_id, invitee_id) VALUES (%s, %s) "
            "ON CONFLICT (LEAST(inviter_id, invitee_id), GREATEST(inviter_id, invitee_id)) DO NOTHING",
            (owner_id, invitee_id),
        )
        # An invitation the invitee had sent the owner is their consent already.
        cur.execute(
            "UPDATE collaborations SET status = 'confirmed', responded_at = now() "
            "WHERE inviter_id = %s AND invitee_id = %s AND status = 'pending'",
            (invitee_id, owner_id),
        )
        cur.execute(
            "SELECT status FROM collaborations WHERE (inviter_id = %s AND invitee_id = %s) "
            "OR (inviter_id = %s AND invitee_id = %s) FOR UPDATE",
            (owner_id, invitee_id, invitee_id, owner_id),
        )
        if cur.fetchone()["status"] != "confirmed":
            return "invited"
        _grant_approved_invitations(cur, owner_id, invitee_id)
        return "granted"


def _grant_approved_invitations(cur, user_a: int, user_b: int) -> None:
    """Gives the roles approved between two people who are now collaborating. A role already higher is kept, and
    nothing is given on an object the approver no longer owns."""
    cur.execute(
        "SELECT id, owner_id, invitee_id, kind, object_id, role FROM admin_invitations WHERE status = 'approved' "
        "AND ((owner_id = %s AND invitee_id = %s) OR (owner_id = %s AND invitee_id = %s)) ORDER BY id",
        (user_a, user_b, user_b, user_a),
    )
    for r in cur.fetchall():
        table, column = _ACCESS_TABLES[r["kind"]]
        cur.execute(f"SELECT 1 FROM {table} WHERE user_id = %s AND {column} = %s AND role = 'owner'",  # noqa: S608
                    (r["owner_id"], r["object_id"]))
        owned = cur.fetchone() is not None
        if owned:
            cur.execute(
                f"INSERT INTO {table} (user_id, {column}, role) VALUES (%s, %s, %s) "  # noqa: S608
                f"ON CONFLICT (user_id, {column}) DO UPDATE SET role = EXCLUDED.role "
                f"WHERE {_ROLE_ORDER.format(table + '.role')} < {_ROLE_ORDER.format('EXCLUDED.role')}",
                (r["invitee_id"], r["object_id"], r["role"]),
            )
        cur.execute("UPDATE admin_invitations SET status = %s WHERE id = %s",
                    ("granted" if owned else "cancelled", r["id"]))


def _cancel_invitations(cur, user_a: int, user_b: int, statuses: tuple[str, ...]) -> None:
    cur.execute(
        "UPDATE admin_invitations SET status = 'cancelled', decided_at = now() WHERE status = ANY(%s) "
        "AND ((owner_id = %s AND invitee_id = %s) OR (owner_id = %s AND invitee_id = %s))",
        (list(statuses), user_a, user_b, user_b, user_a),
    )


# ---------------------------------------------------------------------------
# Secret keys (db/migrations/018_secret_keys.sql): an owner shares an object
# with whoever holds one of its keys. Entering a key records a redemption for
# the key session; the eff_user_* views turn redemptions of active keys into
# viewer/editor access, which cascades to child objects like any other role.
# ---------------------------------------------------------------------------

_KEY_TABLES = {
    "cause": ("cause_keys", "cause_id"),
    "case": ("case_keys", "case_id"),
    "allegation": ("allegation_keys", "allegation_id"),
    "report": ("report_keys", "report_id"),
    "source": ("document_keys", "document_id"),
}


def create_key(owner_id: int, kind: str, object_id: str, permission: str) -> dict:
    """Adds an active 32-character key to the object; the caller has already
    checked that `owner_id` owns it."""
    table, column = _KEY_TABLES[kind]
    # Letters and digits only, so that a double click selects the whole key wherever it has been pasted.
    key = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    with _cursor() as cur:
        cur.execute(
            f"INSERT INTO {table} (owner_id, {column}, key, permission) VALUES (%s, %s, %s, %s) "  # noqa: S608 (fixed names)
            "RETURNING id",
            (owner_id, object_id, key, permission),
        )
        return {"id": cur.fetchone()["id"], "key": key}




def list_object_keys(kind: str, object_id: str) -> list[dict]:
    """[{"id", "key", "permission", "active"}] of every key on this object, oldest first."""
    table, column = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(
            f"SELECT id, key, permission, active FROM {table} WHERE {column} = %s ORDER BY id",  # noqa: S608 (fixed names)
            (object_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def get_key_object(kind: str, key_id: int) -> str | None:
    """The id of the object this key is on, or None if there is no such key."""
    table, column = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(f"SELECT {column} AS object_id FROM {table} WHERE id = %s", (key_id,))  # noqa: S608 (fixed names)
        row = cur.fetchone()
    return row["object_id"] if row else None


def key_reach(kind: str, object_id: str) -> set[str]:
    """Ids of the reports beneath a cause, case or allegation -- those a link
    on it covers and so can be given edit access individually: reports
    associated with it or (for a cause) its cases, or cited by its allegations."""
    queries = {
        "cause": [
            "SELECT report_id AS id FROM report_causes WHERE cause_id = %(o)s",
            "SELECT rc.report_id AS id FROM report_cases rc JOIN cases c ON c.id = rc.case_id WHERE c.cause_id = %(o)s",
            "SELECT ae.report_id AS id FROM allegation_evidence ae JOIN allegations a ON a.id = ae.allegation_id "
            "WHERE a.cause_id = %(o)s AND ae.report_id IS NOT NULL",
        ],
        "case": [
            "SELECT report_id AS id FROM report_cases WHERE case_id = %(o)s",
            "SELECT ae.report_id AS id FROM allegation_evidence ae JOIN allegation_cases ac ON ac.allegation_id = ae.allegation_id "
            "WHERE ac.case_id = %(o)s AND ae.report_id IS NOT NULL",
        ],
        "allegation": [
            "SELECT report_id AS id FROM allegation_evidence WHERE allegation_id = %(o)s AND report_id IS NOT NULL",
        ],
    }.get(kind, [])
    found: set[str] = set()
    with _cursor() as cur:
        for sql in queries:
            cur.execute(sql, {"o": object_id})
            found |= {r["id"] for r in cur.fetchall()}
    return found


def get_key_children(kind: str, key_id: int) -> list[dict]:
    """[{"kind": "report", "id"}] the key lets its holders edit beneath its object."""
    table, _ = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(
            f"SELECT g.kind, g.object_id FROM key_child_access g JOIN {table} k ON k.key = g.key WHERE k.id = %s "  # noqa: S608
            "ORDER BY g.kind, g.object_id",
            (key_id,),
        )
        return [{"kind": r["kind"], "id": r["object_id"]} for r in cur.fetchall()]


def set_key_children(kind: str, key_id: int, children: list[tuple[str, str]]) -> None:
    """Makes the key's edit grants exactly these (kind, id) pairs (kind is always "report")."""
    table, _ = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(f"SELECT key FROM {table} WHERE id = %s", (key_id,))  # noqa: S608
        row = cur.fetchone()
        if row is None:
            return
        cur.execute("DELETE FROM key_child_access WHERE key = %s", (row["key"],))
        for child_kind, child_id in children:
            cur.execute("INSERT INTO key_child_access (key, kind, object_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                        (row["key"], child_kind, child_id))


def delete_key_by_id(kind: str, key_id: int) -> bool:
    """Deletes the key, so the object is no longer shared by it; the caller has already checked they may manage
    the object's keys. Redemptions of it are kept (they no longer grant anything) so its holders can be told the
    key was deleted -- see has_deleted_key."""
    table, _ = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(f"DELETE FROM key_child_access WHERE key IN (SELECT key FROM {table} WHERE id = %s)", (key_id,))  # noqa: S608
        cur.execute(f"DELETE FROM {table} WHERE id = %s", (key_id,))  # noqa: S608
        return cur.rowcount == 1








def object_has_keys(kind: str, object_id: str) -> bool:
    """Whether anyone has shared this object by key (active or not) -- i.e.
    whether a signed-out visitor should be offered the key prompt."""
    table, column = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(f"SELECT EXISTS(SELECT 1 FROM {table} WHERE {column} = %s) AS ok", (object_id,))  # noqa: S608
        return cur.fetchone()["ok"]


def find_key(kind: str, object_id: str, key: str) -> dict | None:
    """{"active", "permission"} for this object's key, else None."""
    table, column = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(f"SELECT active, permission FROM {table} WHERE {column} = %s AND key = %s", (object_id, key))  # noqa: S608
        row = cur.fetchone()
    return dict(row) if row else None


def redeem_key(session_id: int, kind: str, key: str) -> None:
    table, column = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(
            f"INSERT INTO key_redemptions (session_id, kind, key, object_id) "  # noqa: S608
            f"SELECT %s, %s, key, {column} FROM {table} WHERE key = %s ON CONFLICT DO NOTHING",
            (session_id, kind, key),
        )


def has_deactivated_key(session_id: int, kind: str, object_id: str) -> bool:
    """Whether this key session got into the object with a key its owner has
    since switched off."""
    table, column = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(
            f"SELECT EXISTS(SELECT 1 FROM key_redemptions r JOIN {table} k ON k.key = r.key "  # noqa: S608
            f"WHERE r.session_id = %s AND r.kind = %s AND k.{column} = %s AND NOT k.active) AS ok",
            (session_id, kind, object_id),
        )
        return cur.fetchone()["ok"]


def has_deleted_key(session_id: int, kind: str, object_id: str) -> bool:
    """Whether this key session got into the object with a key its owner has
    since deleted."""
    table, _ = _KEY_TABLES[kind]
    with _cursor() as cur:
        cur.execute(
            f"SELECT EXISTS(SELECT 1 FROM key_redemptions r WHERE r.session_id = %s AND r.kind = %s "  # noqa: S608
            f"AND r.object_id = %s AND NOT EXISTS(SELECT 1 FROM {table} k WHERE k.key = r.key)) AS ok",
            (session_id, kind, object_id),
        )
        return cur.fetchone()["ok"]


def create_key_session(token_hash: str, expires_at: datetime) -> int:
    """Starts a session for someone using keys without an account -- no user
    row; the keys they enter are recorded against it. Expired key sessions
    (and their redemptions) are swept out here."""
    with _cursor() as cur:
        cur.execute("DELETE FROM key_sessions WHERE expires_at <= now()")
        cur.execute(
            "INSERT INTO key_sessions (token_hash, expires_at) VALUES (%s, %s) RETURNING id",
            (token_hash, expires_at),
        )
        return cur.fetchone()["id"]


def get_key_session(token_hash: str) -> int | None:
    """Id of a still-unexpired key session, else None."""
    with _cursor() as cur:
        cur.execute("SELECT id FROM key_sessions WHERE token_hash = %s AND expires_at > now()", (token_hash,))
        row = cur.fetchone()
    return row["id"] if row else None


def delete_key_session(token_hash: str) -> None:
    with _cursor() as cur:
        cur.execute("DELETE FROM key_sessions WHERE token_hash = %s", (token_hash,))


def grant_owner(kind: str, object_id: str, user_id: int) -> None:
    with _cursor() as cur:
        _grant(cur, user_id, kind, object_id, "owner")



# ---------------------------------------------------------------------------
# Associations between reports/sources and the causes/cases they relate to
# (many-to-many -- see db/migrations/001_users_and_access.sql). Who may add
# or remove one is app.py's decision; these just record it.
# ---------------------------------------------------------------------------

_LINK_TABLES = {
    ("report", "cause"): ("report_causes", "report_id", "cause_id"),
    ("report", "case"): ("report_cases", "report_id", "case_id"),
    ("source", "cause"): ("source_causes", "document_id", "cause_id"),
    ("source", "case"): ("source_cases", "document_id", "case_id"),
}


def _link(cur, kind: str, object_id: str, target_kind: str, target_id: str) -> None:
    table, key, target_key = _LINK_TABLES[(kind, target_kind)]
    cur.execute(
        f"INSERT INTO {table} ({key}, {target_key}) VALUES (%s, %s) ON CONFLICT DO NOTHING",  # noqa: S608 (from _LINK_TABLES)
        (object_id, target_id),
    )


def link_to(kind: str, object_id: str, target_kind: str, target_id: str) -> None:
    """Associates a report or source (`kind`) with a cause or case."""
    with _cursor() as cur:
        _link(cur, kind, object_id, target_kind, target_id)


def unlink_from(kind: str, object_id: str, target_kind: str, target_id: str) -> bool:
    """Removes that association; False if there wasn't one."""
    table, key, target_key = _LINK_TABLES[(kind, target_kind)]
    with _cursor() as cur:
        cur.execute(f"DELETE FROM {table} WHERE {key} = %s AND {target_key} = %s", (object_id, target_id))  # noqa: S608
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Admin: every registered user, with the role flags and per-kind ownership
# counts the admin page's Users tab shows, plus how much disk space their
# files use (see db/migrations/022_content_platform.sql). Only ever read by
# an admin -- app.py enforces that, this module just answers the query.
# ---------------------------------------------------------------------------

def _disk_usage_bytes(storage_dir: str) -> int | None:
    """Total bytes on disk (encrypted files, as stored) under this user's
    storage/<storage_dir>/ folder, or None if the active backend isn't local
    disk (e.g. S3 -- there's no cheap way to sum an object store's sizes here,
    so the admin page just shows "n/a")."""
    backend = get_storage_backend()
    # get_storage_backend() always wraps the real backend in EncryptedStorage.
    backend = getattr(backend, "inner", backend)
    if not isinstance(backend, LocalFilesystemStorage):
        return None
    root = backend.root / "storage" / storage_dir
    if not root.is_dir():
        return 0
    return sum(f.stat().st_size for f in root.rglob("*") if f.is_file())


def admin_list_users() -> list[dict]:
    """Every user, oldest first, with {"id", "email", "is_admin",
    "is_content_creator", "ai_user", "agent_user", "created_at", "last_active_at", "causes", "cases", "allegations",
    "documents", "reports", "disk_usage_bytes"} -- the counts are of objects
    this user owns (not merely shared with them), matching list_owned_objects."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT u.id, u.email, u.is_admin, u.is_content_creator, u.ai_user, u.agent_user, u.storage_dir, u.created_at, u.last_active_at,
                   (SELECT count(*) FROM user_causes uc WHERE uc.user_id = u.id AND uc.role = 'owner') AS causes,
                   (SELECT count(*) FROM user_cases uc WHERE uc.user_id = u.id AND uc.role = 'owner') AS cases,
                   (SELECT count(*) FROM user_allegations ua WHERE ua.user_id = u.id AND ua.role = 'owner') AS allegations,
                   (SELECT count(*) FROM user_sources us WHERE us.user_id = u.id AND us.role = 'owner') AS documents,
                   (SELECT count(*) FROM user_reports ur WHERE ur.user_id = u.id AND ur.role = 'owner') AS reports
            FROM users u
            ORDER BY u.created_at, u.id
            """
        )
        rows = cur.fetchall()
    return [
        {
            "id": r["id"], "email": _dec_text(r["email"]), "is_admin": r["is_admin"], "is_content_creator": r["is_content_creator"],
            "ai_user": r["ai_user"], "agent_user": r["agent_user"],
            "created_at": _iso(r["created_at"]), "last_active_at": _iso(r["last_active_at"]),
            "causes": r["causes"], "cases": r["cases"], "allegations": r["allegations"],
            "documents": r["documents"], "reports": r["reports"],
            "disk_usage_bytes": _disk_usage_bytes(r["storage_dir"]),
        }
        for r in rows
    ]


def count_admins() -> int:
    with _cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM users WHERE is_admin")
        return cur.fetchone()["n"]


def set_user_roles(user_id: int, is_admin: bool, is_content_creator: bool, ai_user: bool, agent_user: bool) -> None:
    with _cursor() as cur:
        cur.execute(
            "UPDATE users SET is_admin = %s, is_content_creator = %s, ai_user = %s, agent_user = %s WHERE id = %s",
            (is_admin, is_content_creator, ai_user, agent_user, user_id),
        )


# ---------------------------------------------------------------------------
# Websites and their sections (db/migrations/022_content_platform.sql). An
# admin manages these; a content creator only picks among them for an
# article (see articles below).
# ---------------------------------------------------------------------------

def list_websites() -> list[dict]:
    """Every website, with its tagline and its sections ({"id", "title",
    "description", "position", "kind"}) in display order -- for the admin/
    content-creator Websites tab and the article editor's section picker.
    "kind" is "legal_tools" for the one special, always-present section
    shown in the public page's sign-in panel (see
    db/migrations/023_legal_tools_section.sql), "section" for an ordinary one."""
    with _cursor() as cur:
        cur.execute("SELECT id, domain, name, tagline FROM websites ORDER BY name")
        sites = cur.fetchall()
        cur.execute(
            "SELECT id, website_id, title, description, position, kind FROM website_sections ORDER BY website_id, position, id"
        )
        sections = cur.fetchall()
    by_site: dict[str, list] = {}
    for s in sections:
        by_site.setdefault(s["website_id"], []).append(
            {"id": s["id"], "title": s["title"], "description": s["description"], "position": s["position"], "kind": s["kind"]}
        )
    return [
        {"id": s["id"], "domain": s["domain"], "name": s["name"], "tagline": s["tagline"], "sections": by_site.get(s["id"], [])}
        for s in sites
    ]


def get_website_by_domain(domain: str) -> dict | None:
    """The website served on this host (see app.py's inject_site_name),
    with its sections, or None for an unrecognized host."""
    sites = list_websites()
    return next((s for s in sites if s["domain"].lower() == domain.lower()), None)


def website_exists(website_id: str) -> bool:
    return _exists("websites", website_id)


def section_exists(section_id: str) -> bool:
    return _exists("website_sections", section_id)


def create_website(website_id: str, domain: str, name: str, tagline: str = "") -> None:
    with _cursor() as cur:
        cur.execute(
            "INSERT INTO websites (id, domain, name, tagline) VALUES (%s, %s, %s, %s)",
            (website_id, domain, name, tagline),
        )
        # Every website gets its "legal tools" panel section too (see
        # db/migrations/023_legal_tools_section.sql) -- the public page
        # always has one to show its sign-in box in, not just the two seeded
        # at install.
        cur.execute(
            "INSERT INTO website_sections (id, website_id, title, position, kind) VALUES (%s, %s, %s, %s, 'legal_tools')",
            (f"{website_id}-legal-tools", website_id, "Legal tools", 99),
        )


def update_website(website_id: str, name: str, tagline: str) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE websites SET name = %s, tagline = %s WHERE id = %s", (name, tagline, website_id))


def delete_website(website_id: str) -> None:
    with _cursor() as cur:
        if not _lock(cur, "websites", website_id):
            return
        _refuse_if_any(cur, "SELECT 1 FROM website_sections WHERE website_id = %s LIMIT 1", (website_id,),
                       "Cannot delete a website that still has buckets")
        cur.execute("DELETE FROM websites WHERE id = %s", (website_id,))


def create_section(section_id: str, website_id: str, title: str, description: str, position: int) -> None:
    with _cursor() as cur:
        cur.execute(
            "INSERT INTO website_sections (id, website_id, title, description, position) VALUES (%s, %s, %s, %s, %s)",
            (section_id, website_id, title, description, position),
        )


def update_section(section_id: str, title: str, description: str, position: int) -> None:
    with _cursor() as cur:
        cur.execute(
            "UPDATE website_sections SET title = %s, description = %s, position = %s WHERE id = %s",
            (title, description, position, section_id),
        )


def delete_section(section_id: str) -> None:
    with _cursor() as cur:
        # An article that would be left with no section at all can't stay
        # published -- articles still placed in at least one other section
        # keep their published flag. This has to run before the DELETE,
        # while article_sections still holds this section's rows (deleting
        # the section cascades and removes them).
        cur.execute(
            """
            UPDATE articles SET published = FALSE WHERE id IN (
                SELECT article_id FROM article_sections WHERE section_id = %s
            ) AND id NOT IN (
                SELECT article_id FROM article_sections WHERE section_id <> %s
            )
            """,
            (section_id, section_id),
        )
        cur.execute("DELETE FROM website_sections WHERE id = %s", (section_id,))


def reorder_sections(website_id: str, section_ids: list[str]) -> None:
    """Sets the display order of this website's ordinary sections to
    `section_ids` (ids not belonging to the website are ignored)."""
    with _cursor() as cur:
        for position, section_id in enumerate(section_ids):
            cur.execute(
                "UPDATE website_sections SET position = %s WHERE id = %s AND website_id = %s AND kind = 'section'",
                (position, section_id, website_id),
            )


def admin_website_layout(website_id: str) -> dict:
    """What the administrator's editing view of the public page needs for
    one website: every section (ordinary ones in display order, plus the
    "legal tools" one) with all the articles placed in it -- drafts too,
    flagged via "published" -- and "unplaced", every article by anyone that
    is in none of this website's sections (the tray to drag from)."""
    with _cursor() as cur:
        cur.execute(
            "SELECT id, title, description, kind FROM website_sections WHERE website_id = %s ORDER BY position, id",
            (website_id,),
        )
        sections = cur.fetchall()
        cur.execute(
            "SELECT id, title, summary, published, thumbnail_image_id, updated_at FROM articles "
            "ORDER BY position, updated_at DESC"
        )
        articles = cur.fetchall()
        cur.execute(
            "SELECT asec.article_id, asec.section_id FROM article_sections asec "
            "JOIN website_sections ws ON ws.id = asec.section_id JOIN articles a ON a.id = asec.article_id "
            "WHERE ws.website_id = %s ORDER BY asec.position, a.position, a.updated_at DESC",
            (website_id,),
        )
        placements = cur.fetchall()
    card = lambda a: {
        "id": a["id"], "title": a["title"] or a["id"], "summary": a["summary"], "published": a["published"],
        "thumbnail_image_id": a["thumbnail_image_id"], "updated_at": _iso(a["updated_at"]),
    }
    by_section: dict[str, list] = {}
    placed = set()
    cards = {a["id"]: card(a) for a in articles}
    for p in placements:
        by_section.setdefault(p["section_id"], []).append(p["article_id"])
        placed.add(p["article_id"])
    return {
        "sections": [
            {"id": s["id"], "title": s["title"], "description": s["description"], "kind": s["kind"],
             "articles": [cards[i] for i in by_section.get(s["id"], [])]}
            for s in sections
        ],
        "unplaced": [c for i, c in cards.items() if i not in placed],
    }


def is_legal_tools_section(section_id: str) -> bool:
    with _cursor() as cur:
        cur.execute("SELECT 1 FROM website_sections WHERE id = %s AND kind = 'legal_tools'", (section_id,))
        return cur.fetchone() is not None


def _place_article(cur, article_id: str, section_id: str) -> None:
    """Puts the article in the bucket, at the top, unless it is there already."""
    cur.execute(
        "INSERT INTO article_sections (article_id, section_id, position) "
        "SELECT %s, %s, COALESCE(MIN(position), 0) - 1 FROM article_sections WHERE section_id = %s "
        "ON CONFLICT DO NOTHING",
        (article_id, section_id, section_id),
    )


def reorder_articles(section_id: str, article_ids: list[str]) -> None:
    """Sets the order of a bucket's cards to `article_ids` (ids not in the bucket are ignored)."""
    with _cursor() as cur:
        for position, article_id in enumerate(article_ids):
            cur.execute("UPDATE article_sections SET position = %s WHERE section_id = %s AND article_id = %s",
                        (position, section_id, article_id))


def move_article(article_id: str, to_section_id: str | None, from_section_id: str | None) -> None:
    """Drag-and-drop on the public page: places the article in
    `to_section_id` and/or takes it out of `from_section_id`. An article
    left in no section at all can't stay published (same rule as
    delete_section)."""
    with _cursor() as cur:
        if from_section_id:
            cur.execute("DELETE FROM article_sections WHERE article_id = %s AND section_id = %s",
                        (article_id, from_section_id))
        if to_section_id:
            _place_article(cur, article_id, to_section_id)
        cur.execute(
            "UPDATE articles SET published = FALSE WHERE id = %s "
            "AND NOT EXISTS (SELECT 1 FROM article_sections WHERE article_id = %s)",
            (article_id, article_id),
        )


# ---------------------------------------------------------------------------
# Articles: a content creator's own webpages (db/migrations/022_content_
# platform.sql). Ownership is the single author_id column, not the shared
# user_* access tables another kind here uses -- an article is never
# collaboratively edited.
# ---------------------------------------------------------------------------

def _set_article_sections(cur, article_id: str, section_ids: list[str]) -> None:
    """Makes this article's section placements exactly `section_ids`
    (de-duplicated, order-preserving) -- called from create_article/
    save_article inside the same transaction as the article row write."""
    # A placement that stays keeps its position, so saving an article doesn't move its card.
    cur.execute("DELETE FROM article_sections WHERE article_id = %s AND NOT section_id = ANY(%s::text[])",
                (article_id, list(section_ids)))
    for section_id in dict.fromkeys(section_ids):
        _place_article(cur, article_id, section_id)


def list_articles(user_id: int) -> list[dict]:
    """This author's own articles, most recently updated first, each with
    "sections": [{"section_title", "website_name"}, ...] for every section
    it's placed in (possibly across several websites, possibly none)."""
    with _cursor() as cur:
        cur.execute(
            "SELECT id, title, summary, published, thumbnail_image_id, created_at, updated_at FROM articles "
            "WHERE author_id = %s ORDER BY updated_at DESC",
            (user_id,),
        )
        rows = cur.fetchall()
        if not rows:
            return []
        cur.execute(
            """
            SELECT asec.article_id, ws.title AS section_title, w.name AS website_name
            FROM article_sections asec
            JOIN website_sections ws ON ws.id = asec.section_id
            JOIN websites w ON w.id = ws.website_id
            WHERE asec.article_id = ANY(%s)
            ORDER BY w.name, ws.position
            """,
            ([r["id"] for r in rows],),
        )
        section_rows = cur.fetchall()
    by_article: dict[str, list] = {}
    for s in section_rows:
        by_article.setdefault(s["article_id"], []).append(
            {"section_title": s["section_title"], "website_name": s["website_name"]}
        )
    return [
        {
            "id": r["id"], "title": r["title"], "summary": r["summary"], "published": r["published"],
            "thumbnail_image_id": r["thumbnail_image_id"], "sections": by_article.get(r["id"], []),
            "created_at": _iso(r["created_at"]), "updated_at": _iso(r["updated_at"]),
        }
        for r in rows
    ]


def article_exists(article_id: str) -> bool:
    return _exists("articles", article_id)


def get_article(article_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute(
            "SELECT id, title, doc, summary, published, thumbnail_image_id, author_id, created_at, updated_at "
            "FROM articles WHERE id = %s",
            (article_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        cur.execute("SELECT section_id FROM article_sections WHERE article_id = %s", (article_id,))
        section_ids = [r["section_id"] for r in cur.fetchall()]
    return {
        "id": row["id"], "title": row["title"], "doc": row["doc"], "summary": row["summary"],
        "published": row["published"], "thumbnail_image_id": row["thumbnail_image_id"], "section_ids": section_ids,
        "author_id": row["author_id"], "created_at": _iso(row["created_at"]), "updated_at": _iso(row["updated_at"]),
    }


def create_article(article_id: str, data: dict, author_id: int) -> None:
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO articles (id, title, doc, summary, published, thumbnail_image_id, author_id, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (article_id, data["title"], psycopg2.extras.Json(data["doc"]), data.get("summary", ""),
             data.get("published", False), data.get("thumbnail_image_id"), author_id,
             data["created_at"], data["updated_at"]),
        )
        _set_article_sections(cur, article_id, data.get("section_ids") or [])


def save_article(article_id: str, data: dict) -> None:
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE articles SET title = %s, doc = %s, summary = %s, published = %s, thumbnail_image_id = %s, updated_at = %s
            WHERE id = %s
            """,
            (data["title"], psycopg2.extras.Json(data["doc"]), data.get("summary", ""),
             data.get("published", False), data.get("thumbnail_image_id"), data["updated_at"], article_id),
        )
        _set_article_sections(cur, article_id, data.get("section_ids") or [])


def delete_article(article_id: str) -> None:
    with _cursor() as cur:
        cur.execute("DELETE FROM articles WHERE id = %s", (article_id,))


def create_article_image(article_id: str, image_id: str, content_type: str, data: bytes) -> None:
    with _cursor() as cur:
        cur.execute(
            "INSERT INTO article_images (id, article_id, content_type, data) VALUES (%s, %s, %s, %s)",
            (image_id, article_id, content_type, data),
        )


def get_article_image(image_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT article_id, content_type, data FROM article_images WHERE id = %s", (image_id,))
        row = cur.fetchone()
    return dict(row) if row else None


def create_report_image(report_id: str, image_id: str, content_type: str, data: bytes) -> None:
    with _cursor() as cur:
        cur.execute(
            "INSERT INTO report_images (id, report_id, content_type, data) VALUES (%s, %s, %s, %s)",
            (image_id, report_id, content_type, encryptor.encrypt_bytes(data)),
        )


def get_report_image(image_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT report_id, content_type, data FROM report_images WHERE id = %s", (image_id,))
        row = cur.fetchone()
    if not row:
        return None
    return {**row, "data": encryptor.decrypt_bytes(bytes(row["data"]))}


def list_article_images(article_id: str) -> list[dict]:
    """{"id"} of every image uploaded into this article, oldest first --
    for the editor's thumbnail picker (see app.py's api_article_images)."""
    with _cursor() as cur:
        cur.execute("SELECT id FROM article_images WHERE article_id = %s ORDER BY created_at", (article_id,))
        return [{"id": r["id"]} for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# The public side: published articles grouped by section, for the content
# aggregation page (see app.py's public_view) -- draft articles (published =
# FALSE, or placed in no section) never appear here.
# ---------------------------------------------------------------------------

def public_sections(website_id: str) -> list[dict]:
    """This website's ordinary sections (excluding its "legal tools" one,
    see public_legal_tools_section) in display order, each with its
    description and its published articles ({"id", "title", "summary",
    "thumbnail_image_id", "updated_at"}, newest first)."""
    with _cursor() as cur:
        cur.execute(
            "SELECT id, title, description FROM website_sections WHERE website_id = %s AND kind = 'section' ORDER BY position, id",
            (website_id,),
        )
        sections = cur.fetchall()
        cur.execute(
            """
            SELECT a.id, a.title, a.summary, a.thumbnail_image_id, a.updated_at, asec.section_id
            FROM articles a
            JOIN article_sections asec ON asec.article_id = a.id
            JOIN website_sections ws ON ws.id = asec.section_id AND ws.website_id = %s AND ws.kind = 'section'
            WHERE a.published
            ORDER BY asec.position, a.position, a.updated_at DESC
            """,
            (website_id,),
        )
        articles = cur.fetchall()
    by_section: dict[str, list] = {}
    for a in articles:
        by_section.setdefault(a["section_id"], []).append({
            "id": a["id"], "title": a["title"] or a["id"], "summary": a["summary"],
            "thumbnail_image_id": a["thumbnail_image_id"], "updated_at": _iso(a["updated_at"]),
        })
    return [
        {"id": s["id"], "title": s["title"], "description": s["description"], "articles": by_section.get(s["id"], [])}
        for s in sections
    ]


def public_legal_tools_section(website_id: str) -> dict | None:
    """This website's "legal tools" section ({"id", "title", "description",
    "articles"}), for the public page's top-right sign-in panel -- None
    only if the website predates db/migrations/023_legal_tools_section.sql
    and hasn't been re-migrated."""
    with _cursor() as cur:
        cur.execute(
            "SELECT id, title, description FROM website_sections WHERE website_id = %s AND kind = 'legal_tools'",
            (website_id,),
        )
        section = cur.fetchone()
        if section is None:
            return None
        cur.execute(
            """
            SELECT a.id, a.title, a.summary, a.thumbnail_image_id, a.updated_at
            FROM articles a JOIN article_sections asec ON asec.article_id = a.id
            WHERE asec.section_id = %s AND a.published
            ORDER BY asec.position, a.position, a.updated_at DESC
            """,
            (section["id"],),
        )
        articles = cur.fetchall()
    return {
        "id": section["id"], "title": section["title"], "description": section["description"],
        "articles": [
            {"id": a["id"], "title": a["title"] or a["id"], "summary": a["summary"],
             "thumbnail_image_id": a["thumbnail_image_id"], "updated_at": _iso(a["updated_at"])}
            for a in articles
        ],
    }


def get_published_article(article_id: str) -> dict | None:
    """The article plus every section/website it's placed in, only if it's
    actually published -- the read-only public view uses this, never
    get_article. None if published but (e.g. through a race with a section
    being deleted) it ended up placed in no section at all."""
    with _cursor() as cur:
        cur.execute(
            "SELECT id, title, doc, summary, thumbnail_image_id, updated_at FROM articles WHERE id = %s AND published",
            (article_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        cur.execute(
            """
            SELECT ws.title AS section_title, w.id AS website_id, w.name AS website_name
            FROM article_sections asec
            JOIN website_sections ws ON ws.id = asec.section_id
            JOIN websites w ON w.id = ws.website_id
            WHERE asec.article_id = %s
            ORDER BY w.name, ws.position
            """,
            (article_id,),
        )
        placements = cur.fetchall()
    if not placements:
        return None
    return {
        "id": row["id"], "title": row["title"], "doc": row["doc"], "summary": row["summary"],
        "thumbnail_image_id": row["thumbnail_image_id"], "updated_at": _iso(row["updated_at"]),
        "placements": [
            {"section_title": p["section_title"], "website_id": p["website_id"], "website_name": p["website_name"]}
            for p in placements
        ],
    }


# ---------------------------------------------------------------------------
# Cause activity log (db/migrations/045_cause_activity.sql): downloads, the
# first view per day, and saves, recorded against every cause a resource sits
# under.
# ---------------------------------------------------------------------------

ACTIVITY_ACTIONS = ("download", "view", "save")
ACTIVITY_DAYS_PER_PAGE = 50


def _causes_of(cur, kind: str, object_id: str) -> list[str]:
    """Every cause `object_id` sits under: itself for a cause, its cause for a
    case or allegation, and for a report or source its direct causes plus
    those of the cases it is linked to."""
    if kind == "cause":
        cur.execute("SELECT id AS cause_id FROM causes WHERE id = %s", (object_id,))
    elif kind in ("case", "allegation"):
        table = "cases" if kind == "case" else "allegations"
        cur.execute(f"SELECT cause_id FROM {table} WHERE id = %s", (object_id,))  # noqa: S608 (fixed names)
    else:
        prefix, key = ("report", "report_id") if kind == "report" else ("source", "document_id")
        cur.execute(
            f"SELECT cause_id FROM {prefix}_causes WHERE {key} = %s "  # noqa: S608 (fixed names)
            f"UNION SELECT c.cause_id FROM {prefix}_cases l JOIN cases c ON c.id = l.case_id WHERE l.{key} = %s",
            (object_id, object_id),
        )
    return sorted({r["cause_id"] for r in cur.fetchall()})


def log_activity(action: str, kind: str, object_id: str, actor_id: int, detail: str = "") -> None:
    """Records `action` on a resource against each cause it is under. A "view"
    is recorded once per actor, resource and cause per (UTC) day."""
    if action not in ACTIVITY_ACTIONS:
        raise ValueError(f"Unknown activity action: {action!r}")
    with _cursor() as cur:
        for cause_id in _causes_of(cur, kind, object_id):
            cur.execute(
                """
                INSERT INTO cause_activity (cause_id, action, resource_kind, resource_id, actor_id, detail)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (cause_id, action, kind, object_id, actor_id, detail),
            )


def list_cause_activity(cause_id: str, page: int = 1, tz: str = "Asia/Kolkata") -> dict:
    """One page of a cause's activity, newest day first: {"days": [{"date",
    "entries": [{"time", "action", "kind", "resource_id", "resource", "actor",
    "detail"}]}], "page", "pages"}. A page holds ACTIVITY_DAYS_PER_PAGE days that
    have activity; names are resolved here, since stored titles are encrypted.
    Days and times are in the IANA zone `tz`."""
    zone = ZoneInfo(tz)
    local_day = "(occurred_at AT TIME ZONE %s)::date"
    with _cursor() as cur:
        cur.execute(f"SELECT count(DISTINCT {local_day}) AS n FROM cause_activity WHERE cause_id = %s", (tz, cause_id))
        pages = max(1, -(-cur.fetchone()["n"] // ACTIVITY_DAYS_PER_PAGE))
        page = min(max(page, 1), pages)
        cur.execute(
            f"SELECT DISTINCT {local_day} AS day FROM cause_activity WHERE cause_id = %s ORDER BY day DESC LIMIT %s OFFSET %s",
            (tz, cause_id, ACTIVITY_DAYS_PER_PAGE, (page - 1) * ACTIVITY_DAYS_PER_PAGE),
        )
        days = [r["day"] for r in cur.fetchall()]
        rows = []
        if days:
            cur.execute(
                f"""
                SELECT occurred_at, action, resource_kind, resource_id, actor_id, detail
                FROM cause_activity WHERE cause_id = %s AND {local_day} BETWEEN %s AND %s
                ORDER BY occurred_at DESC, id DESC
                """,
                (cause_id, tz, days[-1], days[0]),
            )
            rows = cur.fetchall()
        titles: dict[tuple[str, str], str] = {}
        for kind in {r["resource_kind"] for r in rows}:
            table, title_col = _OBJECT_TITLES[kind]
            cur.execute(
                f"SELECT id, {title_col} AS title FROM {table} WHERE id = ANY(%s)",  # noqa: S608 (fixed names)
                ([r["resource_id"] for r in rows if r["resource_kind"] == kind],),
            )
            titles.update({(kind, t["id"]): _dec_text(t["title"]) or t["id"] for t in cur.fetchall()})
        cur.execute(
            "SELECT id, email, full_name FROM users WHERE id = ANY(%s)",
            ([r["actor_id"] for r in rows if r["actor_id"] > 0],),
        )
        people = {u["id"]: _dec_text(u["full_name"]) or _dec_text(u["email"]) for u in cur.fetchall()}
    by_day: dict = {d: [] for d in days}
    for r in rows:
        actor = people.get(r["actor_id"], "A deleted user") if r["actor_id"] > 0 else f"Share-link visitor #{-r['actor_id']}"
        local = r["occurred_at"].astimezone(zone)
        by_day[local.date()].append({
            "time": local.strftime("%H:%M:%S"),
            "action": r["action"], "kind": r["resource_kind"], "resource_id": r["resource_id"],
            "resource": titles.get((r["resource_kind"], r["resource_id"]), "(deleted)"),
            "actor": actor, "detail": r["detail"],
        })
    return {"days": [{"date": d.isoformat(), "entries": by_day[d]} for d in days], "page": page, "pages": pages}


# ---------------------------------------------------------------------------
# AI workspace jobs (db/migrations/069): a row for the job's state, and its content in an encrypted file in the
# folder of the workspace's owner.
# ---------------------------------------------------------------------------

def cause_owner_dir(cause_id: str, fallback_user_id: int) -> str:
    with _cursor() as cur:
        return _cause_owner_dir(cur, ("cause", cause_id), fallback_user_id)


def _ai_job_key(storage_owner: str, job_id: str) -> str:
    return f"storage/{storage_owner}/ai/{job_id}.json"


_AI_USAGE_KEY = "storage/ai_usage.json"


def ai_usage_save(usage: dict) -> None:
    """The Claude allowances as last reported (see ai_jobs): one for the whole site, as there is one sign-in."""
    get_storage_backend().write_bytes(_AI_USAGE_KEY, json.dumps(usage).encode("utf-8"))


def ai_usage() -> dict | None:
    backend = get_storage_backend()
    return json.loads(backend.read_bytes(_AI_USAGE_KEY)) if backend.exists(_AI_USAGE_KEY) else None


def is_agent_user(user_id: int) -> bool:
    """May run the multi-agent full analysis: ticked "Agent user" as well as "AI user"."""
    with _cursor() as cur:
        cur.execute("SELECT ai_user AND agent_user AS ok FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    return bool(row and row["ok"])


def is_ai_user(user_id: int) -> bool:
    with _cursor() as cur:
        cur.execute("SELECT ai_user FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    return bool(row and row["ai_user"])


def ai_job_create(job_id: str, user_id: int, storage_owner: str, content: dict) -> None:
    get_storage_backend().write_bytes(_ai_job_key(storage_owner, job_id), json.dumps(content).encode("utf-8"))
    with _cursor() as cur:
        cur.execute("INSERT INTO ai_jobs (id, user_id, storage_owner, state) VALUES (%s, %s, %s, 'queued')",
                    (job_id, user_id, storage_owner))


def ai_run_save(job_id: str, user_id: int, state: str, started_at: datetime, stats: dict) -> None:
    """The lasting record of a full analysis (see the admin page): numbers only."""
    ended = state in ("done", "failed", "stopped")
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO ai_runs (job_id, user_id, state, started_at, ended_at, stats)
            VALUES (%s, %s, %s, %s, CASE WHEN %s THEN now() END, %s)
            ON CONFLICT (job_id) DO UPDATE SET state = EXCLUDED.state, stats = EXCLUDED.stats, updated_at = now(),
                ended_at = CASE WHEN %s THEN COALESCE(ai_runs.ended_at, now()) END
            """,
            (job_id, user_id, state, started_at, ended, psycopg2.extras.Json(stats), ended))


def ai_runs(limit: int = 100) -> list[dict]:
    """Everyone's full analyses, newest first, each with who ran it."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM ai_runs ORDER BY started_at DESC LIMIT %s", (limit,))
        rows = [dict(r) for r in cur.fetchall()]
    names = user_names([r["user_id"] for r in rows])
    return [{**r, "user": names.get(r["user_id"], str(r["user_id"]))} for r in rows]


def ai_job_row(job_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT * FROM ai_jobs WHERE id = %s", (job_id,))
        row = cur.fetchone()
    return dict(row) if row else None


def ai_job_rows(user_id: int, limit: int = 30) -> list[dict]:
    with _cursor() as cur:
        cur.execute("SELECT * FROM ai_jobs WHERE user_id = %s ORDER BY created_at DESC LIMIT %s", (user_id, limit))
        return [dict(r) for r in cur.fetchall()]


def ai_job_rows_of_others(storage_owner: str, user_id: int) -> list[dict]:
    """What other users have asked about causes kept in this folder, newest first."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM ai_jobs WHERE storage_owner = %s AND user_id <> %s ORDER BY created_at DESC",
                    (storage_owner, user_id))
        return [dict(r) for r in cur.fetchall()]


def ai_job_content(row: dict) -> dict:
    return json.loads(get_storage_backend().read_bytes(_ai_job_key(row["storage_owner"], row["id"])))


def ai_job_save_content(row: dict, content: dict) -> None:
    get_storage_backend().write_bytes(_ai_job_key(row["storage_owner"], row["id"]), json.dumps(content).encode("utf-8"))


def ai_job_set_state(job_id: str, state: str, resume_at: datetime | None = None, only_from: tuple = ()) -> bool:
    """Moves the job to `state`; with `only_from`, only if it is in one of those states. Whether it moved."""
    sql = "UPDATE ai_jobs SET state = %s, resume_at = %s, updated_at = now() WHERE id = %s"
    params = [state, resume_at, job_id]
    if only_from:
        sql += " AND state = ANY(%s)"
        params.append(list(only_from))
    with _cursor() as cur:
        cur.execute(sql, params)
        return cur.rowcount > 0


def ai_job_next_due() -> dict | None:
    """The oldest job that can be run now: queued, or paused until a time that has come."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM ai_jobs WHERE state = 'queued' OR (state = 'paused' AND resume_at <= now()) "
                    "ORDER BY updated_at LIMIT 1")  # so a long analysis takes turns with others
        row = cur.fetchone()
    return dict(row) if row else None


def ai_jobs_carrying_on() -> list[dict]:
    """Everyone's jobs that are under way or will carry on by themselves: not those waiting for their user."""
    with _cursor() as cur:
        cur.execute("SELECT * FROM ai_jobs WHERE state IN ('queued', 'running') "
                    "OR (state = 'paused' AND resume_at IS NOT NULL) ORDER BY created_at")
        return [dict(r) for r in cur.fetchall()]


def ai_jobs_requeue_interrupted() -> None:
    """After a restart: what was running when the process ended goes back in the queue."""
    with _cursor() as cur:
        cur.execute("UPDATE ai_jobs SET state = 'queued', updated_at = now() WHERE state = 'running'")


def _ai_record_key(row: dict, number: int) -> str:
    return f"storage/{row['storage_owner']}/ai/{row['id']}.activity.{number}.json"


def ai_record_write(row: dict, number: int, entries: list) -> None:
    """A piece of the job's record (see ai_record)."""
    get_storage_backend().write_bytes(_ai_record_key(row, number), json.dumps(entries).encode("utf-8"))


def ai_record_read(row: dict, number: int) -> list | None:
    backend = get_storage_backend()
    key = _ai_record_key(row, number)
    return json.loads(backend.read_bytes(key)) if backend.exists(key) else None


def ai_record_exists(row: dict) -> bool:
    return get_storage_backend().exists(_ai_record_key(row, 0))


def ai_job_delete(row: dict) -> None:
    number = 0
    while get_storage_backend().exists(_ai_record_key(row, number)):
        get_storage_backend().delete(_ai_record_key(row, number))
        number += 1
    with _cursor() as cur:
        cur.execute("DELETE FROM ai_jobs WHERE id = %s", (row["id"],))
    get_storage_backend().delete(_ai_job_key(row["storage_owner"], row["id"]))

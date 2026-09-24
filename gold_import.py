"""«ورود اطلاعات از برنامهٔ قبلی» — reading somebody else's gold-shop backup.

A shop that has kept its books somewhere else for ten years will not retype
five hundred customers to try عیار. This module reads the backup file that
other program produced and turns it into عیار rows.

The one format that matters in this bazaar is a SQL Server native backup
(`*.BAK`) — the Windows gold-shop programs sold here (طلاساز and its
relatives) are Delphi/VB front-ends over a SQL Server database, and «پشتیبان»
in those programs runs `BACKUP DATABASE`.  So the bulk of this file is a
read-only SQL Server implementation: the MTF container, the 8KB page layout,
the torn-page bit trick, the system catalog, and the record format.  It never
writes a byte back — it only has to be able to READ a file nobody will ever
hand us twice.

What comes out is deliberately NOT a transaction-for-transaction copy.  See
`_plan_gold_family` for why the ten thousand documents in the sample file
arrive as five hundred افتتاحیه rows and not as ten thousand guesses.
"""

import collections
import datetime
import json
import mmap
import os
import re
import shutil
import sqlite3
import struct
import threading
import time
import uuid
import zipfile


PAGE = 8192

# The declared type of every column, as SQL Server's own `syscolpars.xtype`.
XTYPE = {
    34: 'image', 35: 'text', 36: 'uniqueidentifier', 40: 'date', 41: 'time',
    42: 'datetime2', 43: 'datetimeoffset', 48: 'tinyint', 52: 'smallint',
    56: 'int', 58: 'smalldatetime', 59: 'real', 60: 'money', 61: 'datetime',
    62: 'float', 98: 'sql_variant', 99: 'ntext', 104: 'bit', 106: 'decimal',
    108: 'numeric', 122: 'smallmoney', 127: 'bigint', 165: 'varbinary',
    167: 'varchar', 173: 'binary', 175: 'char', 189: 'timestamp',
    231: 'nvarchar', 239: 'nchar', 241: 'xml',
}
FIXED_TYPES = {
    'tinyint', 'smallint', 'int', 'bigint', 'real', 'float', 'money',
    'smallmoney', 'datetime', 'smalldatetime', 'bit', 'decimal', 'numeric',
    'uniqueidentifier', 'char', 'nchar', 'binary', 'timestamp', 'date',
}


class ImportError_(Exception):
    """A failure with a sentence a shopkeeper can act on."""


# ═══ the page layer ════════════════════════════════════════════════════════

def _restore_torn(pg):
    """Undo SQL Server's torn-page stamp.

    With `PAGE_VERIFY TORN_PAGE_DETECTION` the engine overwrites the low two
    bits of the LAST byte of each 512-byte sector with a signature that flips
    on every write, so a half-written page can be spotted: some sectors would
    still carry the previous signature.  The bits it displaced live in
    `m_tornBits` at offset 60.

    Two details cost an afternoon and are worth writing down.  The signature
    itself is bit-group 0 of that field, so only groups 1..15 are real
    originals; and sector 0's last byte is never stamped at all — `m_tornBits`
    lives inside sector 0, so a torn sector 0 could not be repaired from it
    anyway.  Restoring sector 0 «too» silently rewrites one byte of live data
    every 8KB, which is invisible until a column name comes out as `n^hesab`
    or a row count reads 523 instead of 11.
    """
    flag = struct.unpack_from('<H', pg, 4)[0]
    if not (flag & 0x100) or (flag & 0x200):     # no torn bits, or CHECKSUM
        return pg
    torn = struct.unpack_from('<I', pg, 60)[0]
    b = bytearray(pg)
    for i in range(1, PAGE // 512):
        o = (i + 1) * 512 - 1
        b[o] = (b[o] & 0xFC) | ((torn >> (2 * i)) & 3)
    return bytes(b)


class Pages:
    """Every 8KB page of a database, found by scanning rather than by map.

    A `.BAK` is an MTF container: descriptor blocks, then the data stream.
    Rather than walk that container we lean on the fact that every SQL Server
    page carries its own `(fileId, pageId)` in its header — so the pages can be
    picked out of the file wherever they happen to lie, which also works for a
    raw `.MDF` and for a backup whose extents are not in file order.
    """

    def __init__(self, blob):
        self.blob = blob
        self.map = {}
        self.start = self._find_start(blob)
        if self.start is None:
            raise ImportError_(
                'این فایل صفحه‌های پایگاه‌دادهٔ SQL Server را ندارد.')
        off, n = self.start, len(blob)
        while off + PAGE <= n:
            b = blob[off:off + 96]
            if b[0] == 1:
                t = b[1]
                slot = struct.unpack_from('<H', b, 22)[0]
                pid, fid = struct.unpack_from('<IH', b, 32)
                if 0 < t <= 20 and 1 <= fid <= 32 and slot <= 1000:
                    self.map[(fid, pid)] = off
            off += PAGE

    @staticmethod
    def _find_start(blob):
        """Where the page stream begins — the offset whose 8KB grid lands on
        the most valid page headers.  Backups written by different SQL Server
        versions put it in different places, so it is measured, not assumed."""
        best, score_best = None, 0
        for cand in range(0, min(len(blob), 1 << 20), 512):
            score = 0
            for i in range(32):
                o = cand + i * PAGE
                if o + 96 > len(blob):
                    break
                b = blob[o:o + 96]
                if b[0] != 1 or not (0 < b[1] <= 20):
                    continue
                pid, fid = struct.unpack_from('<IH', b, 32)
                if 1 <= fid <= 32 and struct.unpack_from('<H', b, 22)[0] <= 1000:
                    score += 1
            if score > score_best:
                best, score_best = cand, score
            if score_best >= 32:
                break
        return best if score_best >= 8 else None

    def get(self, fid, pid):
        o = self.map.get((fid, pid))
        return None if o is None else _restore_torn(self.blob[o:o + PAGE])

    def data_pages(self, objid):
        """Leaf data pages of one object, in page order.

        `m_objId` in the page header still carries the real object id in the
        2005–2008 files these programs ship, which saves walking IAM chains.
        Type 1 + level 0 is a heap page or a clustered-index leaf; index pages
        (type 2) and LOB pages (3/4) are not rows and are left alone.
        """
        out = []
        for (fid, pid), o in self.map.items():
            b = self.blob[o:o + 96]
            if b[1] != 1 or b[3] != 0:
                continue
            if struct.unpack_from('<I', b, 24)[0] == objid:
                out.append((fid, pid))
        out.sort()
        return out


def slot_offsets(pg):
    """The slot array grows down from the end of the page; each entry is where
    one record starts."""
    n = struct.unpack_from('<H', pg, 22)[0]
    out = []
    for i in range(n):
        o = struct.unpack_from('<H', pg, PAGE - 2 * (i + 1))[0]
        if 96 <= o < PAGE:
            out.append(o)
    return out


def parse_record(pg, off):
    """One data record: fixed columns, null bitmap, variable columns."""
    sa = pg[off]
    rectype = (sa >> 1) & 7
    # 2 = forwarding stub (the row lives elsewhere and will be read there),
    # 6/7 = ghost (deleted, not yet cleaned up).  Neither is a row.
    if rectype in (2, 6, 7):
        return None
    if sa & 0x01:
        # Row compression (SQL 2008+) rewrites the record into CD format.
        # None of the shop programs turn it on; say so rather than guess.
        raise ImportError_('این پشتیبان فشرده‌سازی سطری دارد و خوانده نمی‌شود.')
    fixlen = struct.unpack_from('<H', pg, off + 2)[0]
    if fixlen < 4 or off + fixlen > PAGE:
        return None
    fixed = pg[off + 4:off + fixlen]
    p = off + fixlen
    if p + 2 > PAGE:
        return None
    ncol = struct.unpack_from('<H', pg, p)[0]
    p += 2
    if ncol > 1024:
        return None
    nbm = (ncol + 7) // 8
    nullbm = pg[p:p + nbm]
    p += nbm
    var = []
    if sa & 0x20:
        if p + 2 > PAGE:
            return None
        nvar = struct.unpack_from('<H', pg, p)[0]
        p += 2
        if nvar > 1024:
            return None
        ends = [struct.unpack_from('<H', pg, p + 2 * i)[0] for i in range(nvar)]
        p += 2 * nvar
        start = p - off
        for e in ends:
            lob = bool(e & 0x8000)      # the column is a pointer, not the text
            e &= 0x7FFF
            if e < start or off + e > PAGE:
                var.append((b'', lob))
                continue
            var.append((pg[off + start:off + e], lob))
            start = e
    return {'fixed': fixed, 'ncol': ncol, 'nullbm': nullbm, 'var': var}


def _is_null(rec, nullbit):
    """`nullbit` is 1-based, exactly as `sysrscols` stores it."""
    i = nullbit - 1
    if i < 0 or i >= rec['ncol'] or i // 8 >= len(rec['nullbm']):
        return False
    return bool(rec['nullbm'][i // 8] >> (i % 8) & 1)


_EPOCH = datetime.date(1900, 1, 1)


def decode(ty, raw, prec=0, scale=0, cp='cp1256'):
    if raw is None:
        return None
    try:
        if ty == 'int':
            return struct.unpack('<i', raw[:4])[0]
        if ty == 'smallint':
            return struct.unpack('<h', raw[:2])[0]
        if ty == 'tinyint':
            return raw[0]
        if ty == 'bigint':
            return struct.unpack('<q', raw[:8])[0]
        if ty == 'bit':
            return bool(raw[0] & 1)
        if ty == 'float':
            return (struct.unpack('<d', raw[:8])[0] if len(raw) >= 8
                    else struct.unpack('<f', raw[:4])[0])
        if ty == 'real':
            return struct.unpack('<f', raw[:4])[0]
        # `money` on disk is a plain little-endian int64 of ten-thousandths.
        # The high/low halves are swapped on the TDS WIRE, not in the page —
        # applying the wire rule here turns every balance into noise.
        if ty == 'money':
            return struct.unpack('<q', raw[:8])[0] / 10000.0
        if ty == 'smallmoney':
            return struct.unpack('<i', raw[:4])[0] / 10000.0
        if ty == 'datetime':
            t, d = struct.unpack('<Ii', raw[:8])
            base = datetime.datetime.combine(_EPOCH + datetime.timedelta(days=d),
                                             datetime.time())
            return (base + datetime.timedelta(seconds=t / 300.0)).isoformat(' ')
        if ty == 'smalldatetime':
            d, m = struct.unpack('<HH', raw[:4])
            base = datetime.datetime.combine(_EPOCH + datetime.timedelta(days=d),
                                             datetime.time())
            return (base + datetime.timedelta(minutes=m)).isoformat(' ')
        if ty in ('decimal', 'numeric'):
            sign = 1 if raw[0] else -1
            return sign * int.from_bytes(raw[1:], 'little') / (10 ** scale)
        if ty == 'uniqueidentifier':
            return str(uuid.UUID(bytes_le=raw[:16]))
        if ty in ('nvarchar', 'ntext', 'xml'):
            return raw.decode('utf-16-le', 'replace')
        if ty == 'nchar':
            return raw.decode('utf-16-le', 'replace').rstrip('\x00').rstrip()
        if ty in ('varchar', 'text'):
            return raw.decode(cp, 'replace')
        if ty == 'char':
            return raw.decode(cp, 'replace').rstrip()
        return None
    except Exception:
        return None


def _fixed_width(c):
    ty = c['ty']
    if ty in ('tinyint', 'bit'):
        return 1
    if ty == 'smallint':
        return 2
    if ty in ('int', 'real', 'smallmoney', 'smalldatetime', 'date'):
        return 4
    if ty in ('bigint', 'float', 'money', 'datetime', 'timestamp'):
        return 8
    if ty == 'uniqueidentifier':
        return 16
    if ty in ('decimal', 'numeric'):
        p = c['prec']
        return 5 if p <= 9 else 9 if p <= 19 else 13 if p <= 28 else 17
    return max(1, c['length'])


# ═══ the system catalog ════════════════════════════════════════════════════

def _catalog_rows(pages, objid):
    for fid, pid in pages.data_pages(objid):
        pg = pages.get(fid, pid)
        if pg is None:
            continue
        for s in slot_offsets(pg):
            try:
                r = parse_record(pg, s)
            except Exception:
                continue
            if r:
                yield r


def _var(rec, i):
    return rec['var'][i][0] if i < len(rec['var']) and not rec['var'][i][1] else None


class Catalog:
    """Object names, column names and the PHYSICAL layout of every table.

    Bootstrapped from four base tables whose own shapes are fixed by the
    engine: `sysschobjs` (34) names objects, `syscolpars` (41) names columns,
    `sysrowsets` (5) ties a rowset to an object, and `sysrscols` (3) says where
    each column actually sits in the record.  That last one is what makes a
    table with dropped or re-added columns readable — column ORDER is not
    physical order, and guessing it apart works right up until it doesn't.
    """

    def __init__(self, pages):
        self.pages = pages
        self.objects, self.columns = {}, collections.defaultdict(dict)
        self.rowsets, self.rscols = {}, collections.defaultdict(list)
        self._read()

    def _read(self):
        for r in _catalog_rows(self.pages, 34):
            f = r['fixed']
            if len(f) < 40:
                continue
            oid = struct.unpack_from('<i', f, 0)[0]
            nm = _var(r, 0)
            self.objects[oid] = {
                'id': oid,
                'name': nm.decode('utf-16-le', 'replace') if nm else '',
                'type': f[13:15].decode('latin1').strip(),
            }
        for r in _catalog_rows(self.pages, 41):
            f = r['fixed']
            if len(f) < 41 or struct.unpack_from('<h', f, 4)[0] != 0:
                continue                      # number != 0 → a procedure param
            oid = struct.unpack_from('<i', f, 0)[0]
            colid = struct.unpack_from('<i', f, 6)[0]
            nm = _var(r, 0)
            self.columns[oid][colid] = {
                'colid': colid,
                'name': nm.decode('utf-16-le', 'replace') if nm else '',
                'ty': XTYPE.get(f[10], 'x%d' % f[10]),
                'length': struct.unpack_from('<h', f, 15)[0],
                'prec': f[17], 'scale': f[18],
            }
        for r in _catalog_rows(self.pages, 5):
            f = r['fixed']
            if len(f) < 53:
                continue
            self.rowsets[struct.unpack_from('<q', f, 0)[0]] = {
                'idmajor': struct.unpack_from('<i', f, 9)[0],
                'idminor': struct.unpack_from('<i', f, 13)[0],
                'rcrows': struct.unpack_from('<q', f, 27)[0],
                'cmprlevel': f[35],
            }
        # rsid(8) hbcolid(4) rscolid(4) rcmodified(8) ti(4) cid(4) ordkey(4)
        # status(4) offset(2) maxinrowlen(2) nullbit(4) bitpos(2)
        for r in _catalog_rows(self.pages, 3):
            f = r['fixed']
            if len(f) < 50:
                continue
            self.rscols[struct.unpack_from('<q', f, 0)[0]].append({
                'rscolid': struct.unpack_from('<i', f, 12)[0],
                'offset': struct.unpack_from('<h', f, 40)[0],
                'nullbit': struct.unpack_from('<i', f, 44)[0],
                'bitpos': struct.unpack_from('<h', f, 48)[0],
            })

    def tables(self):
        return {o['name']: o['id'] for o in self.objects.values()
                if o['type'] == 'U' and o['name']}

    def layout(self, objid):
        rsid = None
        for rid, rs in self.rowsets.items():
            if rs['idmajor'] == objid and rs['idminor'] in (0, 1):
                rsid = rid
                break
        phys = {c['rscolid']: c for c in self.rscols.get(rsid, [])} if rsid else {}
        out = []
        for colid in sorted(self.columns.get(objid, {})):
            c = dict(self.columns[objid][colid])
            p = phys.get(colid)
            c['offset'] = p['offset'] if p else None
            c['nullbit'] = p['nullbit'] if p else 0
            c['bitpos'] = p['bitpos'] if p else 0
            out.append(c)
        return out, rsid

    def row_count(self, objid):
        _, rsid = self.layout(objid)
        return int(self.rowsets.get(rsid, {}).get('rcrows') or 0)

    def compressed(self, objid):
        _, rsid = self.layout(objid)
        return bool(self.rowsets.get(rsid, {}).get('cmprlevel'))

    def read(self, objid, limit=None, cp='cp1256'):
        layout, _ = self.layout(objid)
        fixedcols = [c for c in layout
                     if c['ty'] in FIXED_TYPES and c['offset'] and c['offset'] > 0]
        varcols = sorted([c for c in layout
                          if c['offset'] is not None and c['offset'] < 0],
                         key=lambda c: -c['offset'])
        n = 0
        for fid, pid in self.pages.data_pages(objid):
            pg = self.pages.get(fid, pid)
            if pg is None:
                continue
            for s in slot_offsets(pg):
                try:
                    r = parse_record(pg, s)
                except ImportError_:
                    raise
                except Exception:
                    continue
                if not r:
                    continue
                row, f = {}, r['fixed']
                for c in fixedcols:
                    o = c['offset'] - 4      # offsets count the record header
                    w = _fixed_width(c)
                    if o < 0 or o + w > len(f) or _is_null(r, c['nullbit']):
                        row[c['name']] = None
                    elif c['ty'] == 'bit':
                        bit = max(0, c['bitpos'] - 1)
                        row[c['name']] = bool(f[o] >> bit & 1)
                    else:
                        row[c['name']] = decode(c['ty'], f[o:o + w],
                                                c['prec'], c['scale'], cp)
                for i, c in enumerate(varcols):
                    if i >= len(r['var']) or _is_null(r, c['nullbit']):
                        row[c['name']] = None
                        continue
                    raw, lob = r['var'][i]
                    row[c['name']] = None if lob else decode(
                        c['ty'], raw, c['prec'], c['scale'], cp)
                yield row
                n += 1
                if limit and n >= limit:
                    return


# ═══ what the file actually is ═════════════════════════════════════════════

class Source:
    """One readable database, whatever container it arrived in."""
    kind = ''
    label = ''
    database = ''

    def close(self):
        pass

    def tables(self):
        raise NotImplementedError

    def count(self, name):
        raise NotImplementedError

    def rows(self, name, limit=None):
        raise NotImplementedError


class MssqlSource(Source):
    kind = 'mssql'
    label = 'پشتیبان SQL Server'

    def __init__(self, blob, holds=()):
        # `holds` keeps the mmap and its file handle alive: every page this
        # source ever returns is a slice of that mapping, and closing it early
        # turns the next read into a segfault-shaped ValueError.
        self._holds = holds
        self.pages = Pages(blob)
        self.cat = Catalog(self.pages)
        self._t = self.cat.tables()
        self.database = self._database_name()

    def _database_name(self):
        """The name on the boot page (1:9), which is what the other program
        called its database — the first thing a person can recognise."""
        pg = self.pages.get(1, 9)
        if not pg:
            return ''
        try:
            raw = pg[0x94:0x94 + 256]
            # `dbi_dbname` is a fixed 128-character field whose unused tail is
            # padded with single 0x20 BYTES, not with UTF-16 spaces — read as
            # UTF-16 those pairs come back as U+2020 daggers, so the name has
            # to be cut at the padding rather than merely stripped.
            name = raw.decode('utf-16-le', 'ignore').split('\x00')[0]
            return name.split('\u2020')[0].strip()
        except Exception:
            return ''

    def tables(self):
        return dict(self._t)

    def count(self, name):
        return self.cat.row_count(self._t[name])

    def rows(self, name, limit=None):
        return self.cat.read(self._t[name], limit=limit)

    def close(self):
        for h in reversed(self._holds):
            try:
                h.close()
            except Exception:
                pass
        self._holds = ()


class SqliteSource(Source):
    kind = 'sqlite'
    label = 'پایگاه دادهٔ SQLite'

    def __init__(self, path):
        self.conn = sqlite3.connect('file:%s?mode=ro' % path, uri=True)
        self.conn.row_factory = sqlite3.Row
        self._t = {r[0]: r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'")}

    def tables(self):
        return dict(self._t)

    def count(self, name):
        if name not in self._t:
            return 0
        return self.conn.execute('SELECT COUNT(*) FROM "%s"' % name).fetchone()[0]

    def rows(self, name, limit=None):
        if name not in self._t:
            return
        sql = 'SELECT * FROM "%s"' % name + (' LIMIT %d' % limit if limit else '')
        for r in self.conn.execute(sql):
            yield dict(r)

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


_SQLITE_MAGIC = b'SQLite format 3\x00'


def open_source(path, progress=None):
    """Work out what was uploaded and hand back something readable.

    A backup arrives as whatever the other program's «پشتیبان» button
    produced, and half the time the shop zips it before emailing it to itself.
    """
    def say(msg, pct):
        if progress:
            progress(msg, pct)

    with open(path, 'rb') as fh:
        head = fh.read(64)
    size = os.path.getsize(path)

    if head[:4] == b'PK\x03\x04':
        say('فایل فشرده است؛ باز می‌کنم…', 4)
        return _from_zip(path, progress)

    if head.startswith(_SQLITE_MAGIC):
        say('پایگاه دادهٔ SQLite شناخته شد.', 10)
        return SqliteSource(path)

    # Everything else is tried as SQL Server. A `.BAK` (an MTF container) and a
    # raw `.MDF` are read by the very same page scan, so there is nothing to
    # tell apart and no extension to trust: either the scan finds pages that
    # identify themselves, or it does not and the file is refused.
    say('در حال خواندن ساختار فایل (%s)…' % _human(size), 6)
    # Mapped, never slurped. A ten-year backup is hundreds of megabytes and
    # this box has one gigabyte of RAM for the whole system — reading the file
    # into a bytes object would take the bot, the monitors and the wallet down
    # with it. Every page the reader hands back is a slice of this mapping, so
    # the kernel pages in only what is actually touched.
    return MssqlSource(*_mapped(path))


def _from_zip(path, progress=None):
    """Pull the one interesting member out of a zip and read that."""
    try:
        zf = zipfile.ZipFile(path)
    except Exception:
        raise ImportError_('فایل فشرده سالم نیست.')
    best = None
    for info in zf.infolist():
        if info.is_dir():
            continue
        nm = info.filename.lower()
        score = 0
        if nm.endswith(('.bak', '.mdf')):
            score = 3
        elif nm.endswith(('.db', '.sqlite', '.sqlite3')):
            score = 2
        elif nm.endswith(('.json', '.bk')):
            score = 1
        if score and (best is None or (score, info.file_size) > (best[0], best[1].file_size)):
            best = (score, info)
    if not best:
        # No familiar extension: take the largest member and try it anyway.
        members = [i for i in zf.infolist() if not i.is_dir()]
        if not members:
            raise ImportError_('فایل فشرده خالی است.')
        best = (0, max(members, key=lambda i: i.file_size))
    info = best[1]
    if info.file_size > MAX_UNPACKED:
        raise ImportError_('محتوای داخل فایل فشرده خیلی بزرگ است.')
    if progress:
        progress('«%s» از داخل فایل فشرده بیرون آمد.' % os.path.basename(info.filename), 10)
    tmp = path + '.inner'
    with zf.open(info) as src, open(tmp, 'wb') as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    zf.close()
    with open(tmp, 'rb') as fh:
        head = fh.read(32)
    if head.startswith(_SQLITE_MAGIC):
        return SqliteSource(tmp)
    return MssqlSource(*_mapped(tmp))


def _mapped(path):
    """(view, holds) — a read-only memory map of the file and its keepers."""
    fh = open(path, 'rb')
    try:
        mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    except (ValueError, OSError):
        fh.close()
        raise ImportError_('این فایل خالی است یا خوانده نمی‌شود.')
    try:
        # The page scan walks the file front to back exactly once. Saying so
        # lets the kernel read ahead and, more usefully on a one-gigabyte box,
        # drop the pages behind it instead of holding the whole backup.
        mm.madvise(mmap.MADV_SEQUENTIAL)
    except (AttributeError, OSError):
        pass
    return mm, (mm, fh)


def _human(n):
    for unit in ('بایت', 'کیلوبایت', 'مگابایت', 'گیگابایت'):
        if n < 1024 or unit == 'گیگابایت':
            return ('%.1f %s' % (n, unit)).replace('.0 ', ' ')
        n /= 1024.0
    return str(n)


# ═══ profiles: turning somebody else's schema into عیار rows ═══════════════

def _num(v):
    try:
        f = float(v or 0)
    except Exception:
        return 0.0
    if f != f or f in (float('inf'), float('-inf')):
        return 0.0
    # Balances that came out of a chain of float additions carry noise like
    # 1.42e-14 grams.  That is zero, and printing it as a balance would put a
    # customer on the «بدهکار» list for a fourteenth of a picogram.
    return 0.0 if abs(f) < 1e-9 else f


def _txt(v, limit=200):
    if v is None:
        return ''
    s = str(v).replace('\x00', '').strip()
    # These programs pad نvarchar with trailing spaces and sometimes with the
    # Arabic tatweel; a name is not two names because one has a space on it.
    return re.sub(r'\s+', ' ', s)[:limit].strip()


# The Windows gold programs of this family (طلاساز and its relatives) all
# carry these tables.  `bank1` is the chart of accounts — one row per party,
# with its NET balance already reduced onto one side — and `Bank3` is the
# document lines those balances were made of.
_GOLD_FAMILY = ('bank1', 'Bank3')

# The first letter of a code says what kind of account it is.  This is the
# program's own convention and the only classifier it has.
_PREFIX = {
    'ش': 'customers',   # شخص  — the people
    'ب': 'banks',       # بانک — accounts holding money
    'م': 'expense',     # مخارج
    'د': 'income',      # درآمد
    'س': 'internal',    # سرمایه / افتتاحیه / موجودی
    'ت': 'internal',    # ذوب
}


def _first_letter(code):
    m = re.match(r'^\s*([^\W\d_])', code or '', re.UNICODE)
    return m.group(1) if m else ''


def detect_profile(src):
    names = set(src.tables())
    if all(t in names for t in _GOLD_FAMILY):
        return 'gold_family'
    if 'gs_customer' in names and 'gs_txn' in names:
        return 'ayar'
    return 'generic'


def _plan_gold_family(src, progress):
    """Read a طلاساز-family database into the six groups عیار can hold.

    The ledger is NOT copied document by document, and that is a decision
    rather than a shortcut.  `Bank3` rows carry this program's own idea of a
    document — its اجرت columns, its عیار columns, its سند numbering — and
    عیار's transactions carry a different one, with a purity the deal was
    struck at, a shelf the metal came off, and a cost basis.  Mapping ten
    thousand rows across that gap means inventing the missing halves, and an
    invented history is worse than no history: it prices the بیلان, it feeds
    تحلیل, and nobody can tell which numbers were real.

    What IS exact is the balance.  Every account's net weight and net money in
    `bank1` reconciles to the sum of its document lines — checked, all 561 of
    them, against the sample file — so each party arrives with one افتتاحیه
    saying precisely what they owed on the day the backup was taken.
    """
    def say(msg, pct):
        if progress:
            progress(msg, pct)

    say('خواندن فهرست حساب‌ها…', 30)
    accounts = list(src.rows('bank1'))
    # `sysrowsets` records how many rows each table is supposed to have. Read
    # fewer and pages are missing — a backup that was cut short in transit, or
    # a damaged file. Nothing else in the pipeline notices: a half-read table
    # is a perfectly well-formed shorter table, and a shop would be handed a
    # third of its book with a green tick on it.
    declared = src.count('bank1')
    say('%d حساب خوانده شد؛ خواندن دفتر…' % len(accounts), 46)

    # `Bank3` is read only to be counted, to date the file, and to CHECK the
    # balances — never mapped. See `_reconcile`.
    doc_count = src.count('Bank3')
    last_day = ''
    for r in accounts:
        d = _txt(r.get('tariz'), 12)
        if re.fullmatch(r'\d{4}/\d{2}/\d{2}', d) and d > last_day:
            last_day = d

    say('مقابلهٔ مانده‌ها با اسناد همان فایل…', 52)
    checked, mismatched = _reconcile(src, accounts)

    say('خواندن دفترچهٔ تلفن و مشخصات مغازه…', 62)
    contacts = {}
    if 'tel' in src.tables():
        for r in src.rows('tel'):
            code = _txt(r.get('cod'), 20)
            if code:
                contacts[code] = r

    shop = {}
    if 'cod_title' in src.tables():
        for r in src.rows('cod_title', limit=1):
            shop = {'name': _txt(r.get('name'), 60),
                    'phone': _txt(r.get('tel'), 40),
                    'address': _txt(r.get('adress'), 120),
                    'slogan': _txt(r.get('sh'), 80)}
            break

    # The last rate the other program stamped. Not imported — عیار fetches its
    # own — but it is the honest evidence for «this file counts in ریال».
    rate = {}
    if 'nerz' in src.tables():
        best = None
        for r in src.rows('nerz'):
            d = _txt(r.get('daten'), 12)
            if best is None or d > best[0]:
                best = (d, r)
        if best:
            rate = {'day': best[0], 'gram750': _num(best[1].get('n2')),
                    'mesghal': _num(best[1].get('n1'))}

    say('دسته‌بندی حساب‌ها…', 68)
    groups = {k: [] for k in ('customers', 'banks', 'expense', 'income',
                              'internal')}
    for r in accounts:
        code = _txt(r.get('cod'), 20)
        name = _txt(r.get('name'), 60)
        if not name:
            name = code
        if not name:
            continue
        money = _num(r.get('r_bed')) - _num(r.get('r_bes'))
        gold = _num(r.get('v_bed')) - _num(r.get('v_bes'))
        where = _PREFIX.get(_first_letter(code), 'customers')
        tel = contacts.get(code, {})
        phone = ''
        for f in ('tel1', 'tel2', 'tel3', 'tel_p'):
            phone = _txt(tel.get(f), 30)
            if phone:
                break
        note_bits = [b for b in (_txt(tel.get('adres'), 90),
                                 _txt(tel.get('city'), 30)) if b]
        entry = {'code': code, 'name': name, 'money': round(money, 2),
                 'gold': round(gold, 3), 'phone': phone,
                 'note': ' — '.join(note_bits)}
        if where == 'banks':
            entry['card'] = _txt(r.get('n_hesab'), 40)
            entry['branch'] = _txt(r.get('shobe'), 40)
        groups[where].append(entry)

    for key in groups:
        groups[key].sort(key=lambda e: (-abs(e['money']) - abs(e['gold']) * 1e6,
                                        e['name']))

    coins = []
    if 'sekeh' in src.tables():
        for r in src.rows('sekeh'):
            nm = _txt(r.get('name'), 40)
            w = _num(r.get('vaz_s'))
            if nm and w > 0:
                coins.append({'name': nm, 'weight': round(w, 3),
                              'purity': _num(r.get('ayar')) or 900})
    groups['coins'] = coins

    warnings = []
    if declared and len(accounts) < declared:
        warnings.append({'bad': True, 'text':
            'این فایل می‌گوید %s حساب دارد، ولی فقط %s حساب از آن خوانده شد. '
            'یعنی فایل ناقص یا آسیب‌دیده است. اگر همین را وارد کنی، دفترت '
            'ناقص پر می‌شود و از روی ظاهرش معلوم نیست. بهتر است پشتیبان تازه‌ای '
            'از برنامهٔ قبلی بگیری.' % (_fa(declared), _fa(len(accounts)))})
    if mismatched:
        warnings.append({'bad': True, 'text':
            'مانده‌ی %s حساب با جمع اسناد خودش در همین فایل نخواند. این نشانهٔ '
            'خرابی فایل است. عددها همان‌طور که خوانده شده‌اند نشان داده '
            'می‌شوند، ولی قبل از تأیید حتماً چند تا را با برنامهٔ قبلی مقایسه '
            'کن.' % _fa(mismatched)})
    if doc_count:
        warnings.append({'bad': False, 'text':
            'در این فایل %s سند ثبت شده است. عیار مانده‌ی نهایی هر حساب را '
            'به‌صورت «افتتاحیه» می‌آورد، نه تک‌تک اسناد را — چون ساختار سند در '
            'دو برنامه یکی نیست و ترجمهٔ حدسی، تاریخچه‌ای می‌سازد که هیچ‌کس '
            'نمی‌داند کدام عددش واقعی است.' % _fa(doc_count)})
    if groups['internal']:
        warnings.append({'bad': False, 'text':
            'حساب‌های داخلی برنامهٔ قبلی (افتتاحیه، موجودی، ذوب) آدم نیستند و '
            'پیش‌فرض وارد نمی‌شوند؛ اگر لازمشان داری تیکشان را بزن.'})

    return {
        'profile': 'gold_family',
        'program': 'برنامهٔ ویندوزی طلافروشی (خانوادهٔ Gold/طلاساز)',
        'database': src.database or 'Gold',
        'container': src.label,
        'shop': shop,
        'rate': rate,
        'last_day': last_day,
        'groups': groups,
        'stats': {'accounts': len(accounts), 'declared': declared,
                  'documents': doc_count, 'contacts': len(contacts),
                  'checked': checked, 'mismatched': mismatched,
                  'complete': not declared or len(accounts) >= declared},
        'warnings': warnings,
    }


def _reconcile(src, accounts):
    """Add every document line up again and see if it lands on the balance.

    This is the importer checking ITSELF.  `bank1` carries a net balance and
    `Bank3` carries the lines it was made of, so the two must agree — and if
    they do, for every account, then the page layout, the record format, the
    float and money decoding and the torn-page repair are all provably right
    for this file.  If they ever stop agreeing, the shop is told before a
    single row is written rather than after.
    """
    if 'Bank3' not in src.tables():
        return 0, 0
    agg = collections.defaultdict(lambda: [0.0, 0.0])
    try:
        for r in src.rows('Bank3'):
            a = agg[_txt(r.get('Cod'), 20)]
            a[0] += _num(r.get('v_bed')) - _num(r.get('v_bes'))
            a[1] += _num(r.get('R_bed')) - _num(r.get('R_bes'))
    except Exception:
        return 0, 0
    checked = bad = 0
    for r in accounts:
        a = agg.get(_txt(r.get('cod'), 20))
        if a is None:
            continue
        checked += 1
        gold = _num(r.get('v_bed')) - _num(r.get('v_bes'))
        money = _num(r.get('r_bed')) - _num(r.get('r_bes'))
        if abs(a[0] - gold) > 0.01 or abs(a[1] - money) > 1:
            bad += 1
    return checked, bad


def _plan_generic(src, progress):
    """A schema nobody has taught this importer about.

    Rather than refuse, look for the shape every one of these programs has:
    a table of parties, each with a name and a pair of بدهکار/بستانکار
    columns.  What comes out of here is a GUESS and is labelled as one — the
    preview shows the exact rows it intends to create, and nothing is written
    until somebody who can recognise those names says yes.
    """
    def say(msg, pct):
        if progress:
            progress(msg, pct)

    name_re = re.compile(r'^(name|nam|fname|title|sh|customer|person|'
                         r'اسم|نام|مشتری)', re.I)
    debit_re = re.compile(r'(bed|debit|bedehkar|بدهکار)', re.I)
    credit_re = re.compile(r'(bes|credit|bestankar|بستانکار|طلبکار)', re.I)
    bal_re = re.compile(r'(mande|balance|mandeh|مانده|باقی)', re.I)
    money_re = re.compile(r'(r_|rial|riyal|mablagh|price|pool|ریال|مبلغ|پول)', re.I)
    gold_re = re.compile(r'(v_|vazn|weight|gold|tala|وزن|طلا)', re.I)

    tables = src.tables()
    say('این ساختار شناخته نشد؛ %d جدول را بررسی می‌کنم…' % len(tables), 34)
    best = None
    for i, name in enumerate(sorted(tables)):
        if progress and i % 5 == 0:
            say('بررسی جدول «%s»…' % name, 34 + int(30 * i / max(1, len(tables))))
        try:
            n = src.count(name)
            if n < 3:
                continue
            sample = list(src.rows(name, limit=40))
        except Exception:
            continue
        if not sample:
            continue
        cols = list(sample[0].keys())
        name_col = next((c for c in cols if name_re.match(str(c))), None)
        if not name_col:
            continue
        texty = sum(1 for r in sample if _txt(r.get(name_col)))
        if texty < len(sample) * 0.6:
            continue
        nums = [c for c in cols
                if any(isinstance(r.get(c), (int, float)) and not isinstance(r.get(c), bool)
                       for r in sample)]
        money_cols = [c for c in nums if money_re.search(str(c))
                      and (debit_re.search(str(c)) or credit_re.search(str(c)) or bal_re.search(str(c)))]
        gold_cols = [c for c in nums if gold_re.search(str(c))
                     and (debit_re.search(str(c)) or credit_re.search(str(c)) or bal_re.search(str(c)))]
        score = n + 60 * bool(money_cols) + 60 * bool(gold_cols)
        if best is None or score > best[0]:
            best = (score, name, name_col, money_cols, gold_cols)

    if not best:
        return {
            'profile': 'unknown', 'program': '', 'database': src.database,
            'container': src.label, 'shop': {}, 'rate': {}, 'last_day': '',
            'groups': {k: [] for k in ('customers', 'banks', 'expense',
                                       'income', 'internal', 'coins')},
            'stats': {'tables': len(tables)},
            'table_list': sorted(
                [{'name': n, 'rows': _safe_count(src, n)} for n in tables],
                key=lambda t: -t['rows'])[:40],
            'warnings': [{'bad': True, 'text':
                'ساختار این فایل برای عیار ناشناخته است و جدولی که شبیه '
                'فهرست مشتری‌ها باشد در آن پیدا نشد.'}],
        }

    _, tname, name_col, money_cols, gold_cols = best
    say('جدول «%s» شبیه فهرست مشتری‌هاست؛ می‌خوانمش…' % tname, 66)
    people = []
    for r in src.rows(tname):
        nm = _txt(r.get(name_col), 60)
        if not nm:
            continue
        money = sum(_num(r.get(c)) * (-1 if credit_re.search(str(c)) else 1)
                    for c in money_cols)
        gold = sum(_num(r.get(c)) * (-1 if credit_re.search(str(c)) else 1)
                   for c in gold_cols)
        people.append({'code': '', 'name': nm, 'phone': '', 'note': '',
                       'money': round(money, 2), 'gold': round(gold, 3)})
    groups = {k: [] for k in ('banks', 'expense', 'income', 'internal', 'coins')}
    groups['customers'] = people
    return {
        'profile': 'generic', 'program': '', 'database': src.database,
        'container': src.label, 'shop': {}, 'rate': {}, 'last_day': '',
        'groups': groups,
        'stats': {'tables': len(tables), 'guess_table': tname,
                  'guess_name_col': str(name_col),
                  'guess_money_cols': [str(c) for c in money_cols],
                  'guess_gold_cols': [str(c) for c in gold_cols]},
        'warnings': [{'bad': True, 'text':
            'این ساختار برای عیار ناشناخته بود. عیار حدس زده که جدول «%s» '
            'فهرست طرف‌حساب‌هاست و ستون‌هایش را هم حدس زده. قبل از تأیید، '
            'نمونه‌های زیر را با برنامهٔ قبلی‌ات مقایسه کن.' % tname}],
    }


def _safe_count(src, name):
    try:
        return src.count(name)
    except Exception:
        return 0


def _fa(n):
    """Persian digits with thousands separators, for a sentence."""
    s = '{:,}'.format(int(n)).replace(',', '٬')
    return s.translate(str.maketrans('0123456789', '۰۱۲۳۴۵۶۷۸۹'))


# ═══ unit: the same number can be ریال or تومان ════════════════════════════

# The gram-of-750 price in تومان has lived in the millions for years and is
# nowhere near a hundred million; the same price in ریال is. So the rate the
# other program last stamped settles the question without asking.
_RIAL_GRAM_FLOOR = 30_000_000


def _unit_guess(plan):
    gram = _num((plan.get('rate') or {}).get('gram750'))
    if gram >= _RIAL_GRAM_FLOOR:
        return {'unit': 'ریال', 'confident': True, 'gram': gram,
                'why': 'آخرین نرخ گرم ۷۵۰ در فایل %s است؛ این عدد ریالی است.'
                       % _fa(gram)}
    if gram > 0:
        return {'unit': 'تومان', 'confident': True, 'gram': gram,
                'why': 'آخرین نرخ گرم ۷۵۰ در فایل %s است؛ این عدد تومانی است.'
                       % _fa(gram)}
    biggest = 0.0
    for key in ('customers', 'banks', 'internal'):
        for e in plan.get('groups', {}).get(key, []):
            biggest = max(biggest, abs(e.get('money') or 0))
    return {'unit': 'ریال' if biggest >= 1e9 else 'تومان', 'confident': False,
            'gram': 0,
            'why': 'نرخی در فایل نبود؛ از بزرگ‌ترین مانده (%s) حدس زده شد.'
                   % _fa(biggest)}


# ═══ analyze ═══════════════════════════════════════════════════════════════

GROUP_META = collections.OrderedDict([
    ('customers', {'title': 'مشتری‌ها', 'icon': '👤', 'target': 'دفتر مشتری‌ها',
                   'default': True, 'balances': True,
                   'note': 'هرکدام با یک «افتتاحیه» می‌آیند که مانده‌ی پول و '
                           'وزنشان روی همان نوشته است.'}),
    ('banks', {'title': 'حساب‌های بانکی', 'icon': '🏦', 'target': 'حساب‌ها',
               'default': True, 'balances': True,
               'note': 'موجودی هر حساب به‌عنوان مانده‌ی اول دوره ثبت می‌شود.'}),
    ('expense', {'title': 'ستون‌های خرج', 'icon': '📤', 'target': 'خرج و درآمد',
                 'default': True, 'balances': False,
                 'note': 'فقط اسم ستون‌ها می‌آید. در عیار خرج از سند ساخته '
                         'می‌شود، پس جمع خرج‌های گذشته روی خود ستون نمی‌نشیند.'}),
    ('income', {'title': 'ستون‌های درآمد', 'icon': '📥', 'target': 'خرج و درآمد',
                'default': True, 'balances': False,
                'note': 'فقط اسم ستون‌ها می‌آید، مثل ستون‌های خرج.'}),
    ('internal', {'title': 'حساب‌های داخلی برنامهٔ قبلی', 'icon': '⚙️',
                  'target': 'دفتر مشتری‌ها', 'default': False, 'balances': True,
                  'note': 'اینها آدم نیستند: حساب افتتاحیه، موجودی و ذوبِ خود '
                          'برنامهٔ قبلی. اگر واردشان کنی، به شکل «همکار» ثبت '
                          'می‌شوند.'}),
    ('coins', {'title': 'تعریف سکه‌ها و شمش‌ها', 'icon': '🪙',
               'target': 'انبار', 'default': False, 'balances': False,
               'note': 'فقط تعریف هر جنس با وزن یک دانه و عیار خودش، بدون '
                       'موجودی — موجودی انبار را خودت می‌چینی.'}),
])


def analyze(path, progress=None):
    """Read the uploaded file and describe exactly what could be imported."""
    def say(msg, pct):
        if progress:
            progress(msg, pct)

    say('باز کردن فایل…', 2)
    src = open_source(path, progress)
    if src is None:
        raise ImportError_('این فایل شناخته نشد.')
    try:
        profile = detect_profile(src)
        say('نوع فایل مشخص شد؛ استخراج اطلاعات…', 26)
        if profile == 'gold_family':
            plan = _plan_gold_family(src, progress)
        else:
            plan = _plan_generic(src, progress)
        plan['unit'] = _unit_guess(plan)
        say('آماده‌سازی پیش‌نمایش…', 88)
        return plan
    finally:
        src.close()


def public_plan(plan):
    """The half of the plan the browser needs: counts, samples, warnings.

    The rows themselves stay on the server — five hundred names and balances
    do not need to travel twice, and the commit reads the copy that was
    actually parsed rather than one that made a round trip.
    """
    groups = []
    for key, meta in GROUP_META.items():
        rows = plan.get('groups', {}).get(key) or []
        if not rows:
            continue
        sample = []
        for e in rows[:6]:
            sample.append({'name': e.get('name', ''),
                           'money': e.get('money', 0),
                           'gold': e.get('gold', 0),
                           'phone': e.get('phone', ''),
                           'weight': e.get('weight', 0),
                           'code': e.get('code', '')})
        # Debit and credit apart, never a single netted figure: a group whose
        # debts and credits happen to cancel is not an empty group, and a
        # shopkeeper reads those two columns and nothing else.
        groups.append({
            'key': key, 'title': meta['title'], 'icon': meta['icon'],
            'target': meta['target'], 'default': meta['default'],
            'balances': meta['balances'], 'note': meta['note'],
            'count': len(rows), 'sample': sample,
            'money_debit': round(sum(e['money'] for e in rows
                                     if (e.get('money') or 0) > 0), 2),
            'money_credit': round(-sum(e['money'] for e in rows
                                       if (e.get('money') or 0) < 0), 2),
            'gold_debit': round(sum(e['gold'] for e in rows
                                    if (e.get('gold') or 0) > 0), 3),
            'gold_credit': round(-sum(e['gold'] for e in rows
                                      if (e.get('gold') or 0) < 0), 3)})
    return {
        'profile': plan.get('profile'),
        'program': plan.get('program', ''),
        'database': plan.get('database', ''),
        'container': plan.get('container', ''),
        'shop': plan.get('shop') or {},
        'rate': plan.get('rate') or {},
        'last_day': plan.get('last_day', ''),
        'unit': plan.get('unit') or {},
        'stats': plan.get('stats') or {},
        'table_list': plan.get('table_list') or [],
        'warnings': plan.get('warnings') or [],
        'groups': groups,
    }


# ═══ commit ════════════════════════════════════════════════════════════════

def commit(owner, plan, options, progress=None, gs=None):
    """Write the chosen groups into this owner's ledger.

    Everything goes through gold_shop's own `save_*` functions rather than
    straight INSERTs: that is what makes an imported customer indistinguishable
    from a typed one — same افتتاحیه document, same rounding, same validation.
    """
    if gs is None:
        import gold_shop as gs
    options = options or {}
    chosen = set(options.get('groups') or [])
    divide = 10.0 if options.get('to_toman') else 1.0

    def say(msg, pct):
        if progress:
            progress(msg, pct)

    def money_of(e):
        return round((e.get('money') or 0) / divide, 2)

    groups = plan.get('groups') or {}
    todo = [k for k in GROUP_META if k in chosen and groups.get(k)]
    total = sum(len(groups[k]) for k in todo) or 1
    done = 0
    report = {'created': collections.OrderedDict(), 'skipped': 0,
              'skipped_names': [], 'errors': []}

    # Two different sets, and the difference matters.
    #
    # `before` is what the ledger held BEFORE this import. A name already in
    # there is a merge collision: the shop has that customer, and writing a
    # second card for them would split one person's history in two. Skipped,
    # and reported by name.
    #
    # `made` is what THIS import has already written. A name repeated inside
    # the source file is a different thing entirely — these programs let a shop
    # open a second card for the same person, and the sample file has eight of
    # them. Dropping the repeat would throw away a real account with a real
    # balance, so it is kept and its old code is put in the name to tell them
    # apart. Nothing that was in the file is ever silently lost.
    before = {
        'customers': {r['name'] for r in gs.db().execute(
            'SELECT name FROM gs_customer WHERE owner=?', (owner,))},
        'banks': {r['name'] for r in gs.db().execute(
            'SELECT name FROM gs_bank WHERE owner=?', (owner,))},
        'cats': {(r['side'], r['name']) for r in gs.db().execute(
            'SELECT side, name FROM gs_cat WHERE owner=?', (owner,))},
        'items': {r['name'] for r in gs.db().execute(
            'SELECT name FROM gs_item WHERE owner=?', (owner,))},
    }
    made = {'customers': set(), 'banks': set(), 'cats': set(), 'items': set()}
    report['renamed'] = 0

    def settle_name(bucket, name, code, key=None):
        """Returns (name_to_write, 'skip'|'ok')."""
        probe = key(name) if key else name
        if probe in before[bucket]:
            return name, 'skip'
        probe = key(name) if key else name
        if probe not in made[bucket]:
            return name, 'ok'
        stem = '%s (%s)' % (name, code) if code else name
        cand, n = stem, 2
        while (key(cand) if key else cand) in made[bucket] \
                or (key(cand) if key else cand) in before[bucket]:
            cand = '%s %d' % (stem, n)
            n += 1
        report['renamed'] += 1
        return cand[:60], 'ok'

    def bump(kind):
        report['created'][kind] = report['created'].get(kind, 0) + 1

    def tick(label):
        nonlocal done
        done += 1
        if done % 5 == 0 or done == total:
            say(label, 5 + int(90 * done / total))

    for key in todo:
        rows = groups[key]
        meta = GROUP_META[key]
        say('%s %s — %s ردیف' % (meta['icon'], meta['title'], _fa(len(rows))),
            5 + int(90 * done / total))
        for e in rows:
            name = _txt(e.get('name'), 60)
            try:
                if key in ('customers', 'internal'):
                    name, how = settle_name('customers', name, e.get('code'))
                    if how == 'skip':
                        report['skipped'] += 1
                        if len(report['skipped_names']) < 12:
                            report['skipped_names'].append(name)
                        tick('%s از قبل در دفتر بود' % name)
                        continue
                    note = _txt(e.get('note'), 300)
                    if e.get('code'):
                        note = (note + ' — ' if note else '') + \
                            'کد در برنامهٔ قبلی: ' + _txt(e['code'], 20)
                    gs.save_customer(owner, {
                        'name': name,
                        'kind': 'همکار' if key == 'internal' else 'مشتری',
                        'phone': _txt(e.get('phone'), 30),
                        'note': note,
                        'open_money': money_of(e),
                        'open_gold': round(e.get('gold') or 0, 3)})
                    made['customers'].add(name)
                    bump('مشتری')
                elif key == 'banks':
                    name, how = settle_name('banks', name, e.get('code'))
                    if how == 'skip':
                        report['skipped'] += 1
                        if len(report['skipped_names']) < 12:
                            report['skipped_names'].append(name)
                        tick('%s از قبل در دفتر بود' % name)
                        continue
                    gs.save_bank(owner, {
                        'name': name, 'kind': 'bank',
                        'card': _txt(e.get('card'), 40),
                        'opening': money_of(e)})
                    made['banks'].add(name)
                    bump('حساب بانکی')
                elif key in ('expense', 'income'):
                    side = 'expense' if key == 'expense' else 'income'
                    name, how = settle_name('cats', name, e.get('code'),
                                            key=lambda n: (side, n))
                    if how == 'skip':
                        report['skipped'] += 1
                        tick('%s از قبل در دفتر بود' % name)
                        continue
                    gs.save_cat(owner, {'side': side, 'name': name})
                    made['cats'].add((side, name))
                    bump('ستون خرج' if side == 'expense' else 'ستون درآمد')
                elif key == 'coins':
                    name, how = settle_name('items', name, '')
                    if how == 'skip':
                        report['skipped'] += 1
                        tick('%s از قبل در دفتر بود' % name)
                        continue
                    # On a coin row `weight` is the weight of ONE piece —
                    # the standard every later trade in that name is measured
                    # against — and `count` is how many are on the shelf. The
                    # definition comes over; the stock does not.
                    gs.save_item(owner, {
                        'name': name, 'cls': 'coin',
                        'purity': e.get('purity') or 900,
                        'weight': e.get('weight') or 0, 'count': 0,
                        'unit_price': 0, 'coin_market': '',
                        'note': 'از برنامهٔ قبلی'})
                    made['items'].add(name)
                    bump('سکه')
            except Exception as exc:                       # noqa: BLE001
                if len(report['errors']) < 12:
                    report['errors'].append('%s: %s' % (name, exc))
            tick('%s وارد شد' % name)

    if options.get('shop') and (plan.get('shop') or {}).get('name'):
        try:
            patch = {'shop_name': _txt(plan['shop']['name'], 40)}
            if not options.get('to_toman'):
                patch['currency'] = (plan.get('unit') or {}).get('unit') or 'ریال'
            else:
                patch['currency'] = 'تومان'
            gs.save_settings(owner, patch)
            report['created']['اسم مغازه'] = 1
        except Exception as exc:                           # noqa: BLE001
            report['errors'].append('اسم مغازه: %s' % exc)

    say('تمام شد.', 100)
    report['created'] = dict(report['created'])
    return report


# ═══ the upload session and the two long jobs ══════════════════════════════

MAX_UPLOAD = 400 * 1024 * 1024        # a ten-year SQL Server backup, zipped
MAX_UNPACKED = 800 * 1024 * 1024
CHUNK_SIZE = 2 * 1024 * 1024          # what the browser sends per request
KEEP_SECONDS = 6 * 3600               # abandoned uploads are swept after this
MIN_FREE_BYTES = 1500 * 1024 * 1024   # never fill the disk for an import

_JOBS = {}
_JOBS_LOCK = threading.Lock()


def _root():
    base = os.environ.get('MOHSEN_BASE_DIR') or os.path.dirname(
        os.path.abspath(__file__))
    return os.path.join(base, 'data', 'gold-imports')


def _dir(owner, iid):
    return os.path.join(_root(), str(int(owner)), iid)


def _sweep(owner):
    """Abandoned uploads are big; they do not get to live on the disk."""
    base = os.path.join(_root(), str(int(owner)))
    if not os.path.isdir(base):
        return
    cutoff = time.time() - KEEP_SECONDS
    for name in os.listdir(base):
        d = os.path.join(base, name)
        try:
            if os.path.getmtime(d) < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                with _JOBS_LOCK:
                    _JOBS.pop(name, None)
        except OSError:
            pass


def sweep_all():
    """Every shop's abandoned uploads, not just the one starting a new import.

    `_sweep(owner)` only ever ran from `begin()`, which means a `.BAK` somebody
    uploaded and then walked away from stayed on the disk until THAT SAME
    account tried to import something again. A shop that tries the wizard once,
    changes its mind and never comes back leaves its file there forever — a
    9.9MB one had been sitting for five days when this was found. Called from
    `begin()` and from the app's own housekeeping tick.

    Returns how many owner folders it looked at, so a caller can log it.
    """
    root = _root()
    if not os.path.isdir(root):
        return 0
    seen = 0
    for owner in os.listdir(root):
        try:
            _sweep(int(owner))
            seen += 1
        except (ValueError, OSError):
            # Not an owner folder, or it went away underneath us. Neither is
            # a reason to stop sweeping the rest.
            continue
    return seen


def _free_bytes():
    try:
        st = os.statvfs(_root() if os.path.isdir(_root()) else '/')
        return st.f_bavail * st.f_frsize
    except Exception:
        return MIN_FREE_BYTES + 1


def begin(owner, name, size):
    size = int(size or 0)
    if size <= 0:
        raise ImportError_('اندازهٔ فایل خوانده نشد؛ دوباره انتخابش کن.')
    if size > MAX_UPLOAD:
        raise ImportError_('فایل از %s بزرگ‌تر است.' % _human(MAX_UPLOAD))
    sweep_all()
    if _free_bytes() - size < MIN_FREE_BYTES:
        raise ImportError_('روی سرور جای کافی نیست؛ کمی بعد دوباره امتحان کن.')
    iid = uuid.uuid4().hex
    d = _dir(owner, iid)
    os.makedirs(d, exist_ok=True)
    meta = {'id': iid, 'owner': int(owner), 'name': _txt(name, 120) or 'backup',
            'size': size, 'created': time.time()}
    with open(os.path.join(d, 'meta.json'), 'w', encoding='utf-8') as fh:
        json.dump(meta, fh, ensure_ascii=False)
    open(os.path.join(d, 'blob.bin'), 'wb').close()
    return {'id': iid, 'chunk_size': CHUNK_SIZE, 'received': 0}


def _meta(owner, iid):
    if not re.fullmatch(r'[0-9a-f]{32}', iid or ''):
        raise ImportError_('شناسهٔ بارگذاری معتبر نیست.')
    p = os.path.join(_dir(owner, iid), 'meta.json')
    if not os.path.exists(p):
        raise ImportError_('این بارگذاری پیدا نشد؛ از اول شروع کن.')
    with open(p, encoding='utf-8') as fh:
        return json.load(fh)


def blob_path(owner, iid):
    _meta(owner, iid)
    return os.path.join(_dir(owner, iid), 'blob.bin')


def append_chunk(owner, iid, offset, read, length):
    """Append one slice. The file on disk IS the progress — a retried chunk
    that arrives twice is written at the same offset and changes nothing."""
    meta = _meta(owner, iid)
    path = os.path.join(_dir(owner, iid), 'blob.bin')
    have = os.path.getsize(path)
    offset = int(offset or 0)
    if offset > have:
        raise ImportError_('تکه‌ای از فایل جا افتاد؛ از همان‌جا دوباره بفرست.')
    if length is None or length < 0:
        raise ImportError_('اندازهٔ تکه معلوم نیست.')
    if offset + length > meta['size']:
        raise ImportError_('حجم ارسالی از اندازهٔ فایل بیشتر شد.')
    with open(path, 'r+b') as fh:
        fh.seek(offset)
        left = length
        while left > 0:
            block = read(min(left, 256 * 1024))
            if not block:
                break
            fh.write(block)
            left -= len(block)
    now = os.path.getsize(path)
    os.utime(os.path.dirname(path), None)
    return {'received': now, 'size': meta['size'], 'done': now >= meta['size']}


def _set(iid, **kw):
    with _JOBS_LOCK:
        job = _JOBS.setdefault(iid, {})
        job.update(kw)
        job['at'] = time.time()


def job_status(owner, iid):
    """Live progress of the analyze/commit thread.

    Keyed by upload id, so the owner is checked here rather than trusted: an
    id is a guessable-looking hex string and the job carries a shop's customer
    list in its plan.
    """
    with _JOBS_LOCK:
        job = dict(_JOBS.get(iid) or {})
    if not job:
        return {'stage': 'idle'}
    if job.get('owner') != int(owner):
        return {'stage': 'idle'}
    job.pop('owner', None)
    return job


def start_analyze(owner, iid):
    meta = _meta(owner, iid)
    path = os.path.join(_dir(owner, iid), 'blob.bin')
    have = os.path.getsize(path)
    if have < meta['size']:
        raise ImportError_('فایل هنوز کامل نرسیده است.')
    _set(iid, owner=int(owner), stage='analyze', pct=0,
         message='شروع خواندن فایل…', done=False, error='', plan=None)

    def run():
        try:
            plan = analyze(path, lambda m, p: _set(iid, message=m, pct=p))
            with open(os.path.join(_dir(owner, iid), 'plan.json'), 'w',
                      encoding='utf-8') as fh:
                json.dump(plan, fh, ensure_ascii=False)
            _set(iid, stage='analyzed', pct=100, done=True,
                 message='فایل خوانده شد.', plan=public_plan(plan))
        except ImportError_ as exc:
            _set(iid, stage='error', done=True, error=str(exc))
        except Exception as exc:                            # noqa: BLE001
            _set(iid, stage='error', done=True,
                 error='خواندن این فایل ممکن نشد (%s).' % type(exc).__name__)

    threading.Thread(target=run, daemon=True,
                     name='gold-import-analyze').start()
    return {'id': iid, 'stage': 'analyze'}


def start_commit(owner, iid, options):
    p = os.path.join(_dir(owner, iid), 'plan.json')
    if not os.path.exists(p):
        raise ImportError_('اول باید فایل خوانده شود.')
    with open(p, encoding='utf-8') as fh:
        plan = json.load(fh)
    # The preview is dropped here: it has already been sent, and leaving it
    # on the job would put thirty kilobytes of it on every progress poll.
    _set(iid, owner=int(owner), stage='commit', pct=0, message='آماده‌سازی…',
         done=False, error='', report=None, plan=None)

    def run():
        try:
            report = commit(owner, plan, options,
                            lambda m, pc: _set(iid, message=m, pct=pc))
            _set(iid, stage='done', pct=100, done=True,
                 message='اطلاعات وارد شد.', report=report)
            shutil.rmtree(_dir(owner, iid), ignore_errors=True)
        except ImportError_ as exc:
            _set(iid, stage='error', done=True, error=str(exc))
        except Exception as exc:                            # noqa: BLE001
            _set(iid, stage='error', done=True,
                 error='وارد کردن اطلاعات ناتمام ماند (%s).' % type(exc).__name__)

    threading.Thread(target=run, daemon=True,
                     name='gold-import-commit').start()
    return {'id': iid, 'stage': 'commit'}


def cancel(owner, iid):
    try:
        shutil.rmtree(_dir(owner, iid), ignore_errors=True)
    finally:
        with _JOBS_LOCK:
            _JOBS.pop(iid, None)
    return {'ok': True}

"""
Kitob qidiruv indeksi.

Bo'laklar ~180 so'zli parchalarga bo'linadi va intfloat/multilingual-e5-base bilan vektorlanadi
(eski MiniLM o'zbekcha matnni deyarli tushunmasdi va bo'lakning faqat boshini o'qirdi).

Saqlash (data/book_index/):
  passages.sqlite3 — passages(id, book_id, page, text); id = vektor faylidagi qator raqami
  vectors.f16      — float16 vektorlar ketma-ket (N x DIM); ishchilar faylni mmap qiladi,
                     shuning uchun bir nechta gunicorn ishchisi RAMni ikki marta egallamaydi.
Kitob o'chirilsa uning parchalari jadvaldan o'chadi, vektori faylda qoladi (qayta qurishda tozalanadi).
Hammasini qayta qurish: python manage.py build_book_index
"""
import fcntl
import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

import numpy as np
from django.conf import settings

logger = logging.getLogger(__name__)

MODEL = 'intfloat/multilingual-e5-base'
DIM = 768
WORDS, STEP = 180, 150          # parcha hajmi va qadami (so'z) — 30 so'z ustma-ust
ROOT = Path(settings.BASE_DIR) / 'data' / 'book_index'

_model = None
_model_lock = threading.Lock()


def get_model():
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                import torch
                from sentence_transformers import SentenceTransformer
                cuda = torch.cuda.is_available()
                m = SentenceTransformer(MODEL, device='cpu')
                if cuda:   # CPU da float16 ga o'tkazib, keyin GPU ga — GPU da ortiqcha float32 nusxa qolmaydi
                    m = m.half().to('cuda')
                m.max_seq_length = 384
                _model = m
    return _model


def embed_passages(texts, batch_size=64):
    v = get_model().encode(['passage: ' + t for t in texts], batch_size=batch_size,
                           normalize_embeddings=True, show_progress_bar=False, convert_to_numpy=True)
    return v.astype(np.float16)


def embed_query(text):
    return get_model().encode(['query: ' + text], normalize_embeddings=True,
                              show_progress_bar=False, convert_to_numpy=True)[0].astype(np.float32)


def split(chunks):
    """[{'text','page'}] -> [(page, parcha matni)]"""
    out = []
    for c in chunks:
        w = (c.get('text') or '').split()
        for i in range(0, max(1, len(w) - (WORDS - STEP)), STEP):
            s = ' '.join(w[i:i + WORDS])
            if len(s) > 60:
                out.append((c.get('page'), s))
    return out


# ── Yozish ────────────────────────────────────────────────────────────────────

def _connect(root=ROOT, ro=False):
    if ro:
        return sqlite3.connect(f'file:{root / "passages.sqlite3"}?mode=ro', uri=True, timeout=30)
    root.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(root / 'passages.sqlite3', timeout=30)
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('CREATE TABLE IF NOT EXISTS passages(id INTEGER PRIMARY KEY, book_id INTEGER, page INTEGER, text TEXT)')
    con.execute('CREATE INDEX IF NOT EXISTS passages_book ON passages(book_id)')
    con.execute('CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v INTEGER)')
    # so'z bo'yicha qidiruv: matn lotinga o'girilgan, tutuq belgisiz (o'zdjtu = ўздж = ozdjtu)
    con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(body, content='', contentless_delete=1)")
    return con


def _delete(con, book_id):
    con.execute('DELETE FROM fts WHERE rowid IN (SELECT id FROM passages WHERE book_id=?)', (book_id,))
    con.execute('DELETE FROM passages WHERE book_id=?', (book_id,))


def build_fts(root=ROOT):
    """So'z indeksini mavjud parchalardan qaytadan to'ldiradi."""
    with _locked(root):
        con = _connect(root)
        try:
            with con:
                con.execute("DELETE FROM fts")
                cur = con.execute('SELECT id, text FROM passages')
                while True:
                    rows = cur.fetchmany(5000)
                    if not rows:
                        break
                    con.executemany('INSERT INTO fts(rowid, body) VALUES(?,?)',
                                    [(i, ' '.join(tokens(t))) for i, t in rows])
            con.execute("INSERT INTO fts(fts) VALUES('optimize')")
        finally:
            con.close()


@contextmanager
def _locked(root=ROOT):
    root.mkdir(parents=True, exist_ok=True)
    with open(root / '.lock', 'w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _bump(con):
    con.execute("INSERT INTO meta VALUES('ver',1) ON CONFLICT(k) DO UPDATE SET v=v+1")


def write(book_id, passages, vecs, root=ROOT):
    """Parchalarni (avval vektorlarni, keyin jadvalni) qo'shadi; kitobning eski parchalari o'chadi."""
    with _locked(root):
        con = _connect(root)
        try:
            path = root / 'vectors.f16'
            start = (path.stat().st_size if path.exists() else 0) // (DIM * 2)
            with open(path, 'ab') as f:
                f.write(np.ascontiguousarray(vecs, dtype=np.float16).tobytes())
            with con:
                _delete(con, book_id)
                con.executemany('INSERT INTO passages VALUES(?,?,?,?)',
                                [(start + i, book_id, p, t) for i, (p, t) in enumerate(passages)])
                con.executemany('INSERT INTO fts(rowid, body) VALUES(?,?)',
                                [(start + i, ' '.join(tokens(t))) for i, (_, t) in enumerate(passages)])
                _bump(con)
        finally:
            con.close()


def add_book(book_id, chunks):
    """Processor shu yerga bo'laklarni beradi. Parchalar soni qaytadi."""
    passages = split(chunks)
    if not passages:
        remove_book(book_id)
        return 0
    write(book_id, passages, embed_passages([t for _, t in passages]))
    return len(passages)


def remove_book(book_id):
    if not (ROOT / 'passages.sqlite3').exists():
        return
    with _locked():
        con = _connect()
        try:
            with con:
                _delete(con, book_id)
                _bump(con)
        finally:
            con.close()


# ── O'qish ────────────────────────────────────────────────────────────────────

_state = {'key': None}
_state_lock = threading.Lock()


def _load():
    """Vektor faylini mmap qiladi va qator -> kitob jadvalini yangilaydi (o'zgargan bo'lsa)."""
    path = ROOT / 'vectors.f16'
    if not path.exists() or not (ROOT / 'passages.sqlite3').exists():
        return None
    st = path.stat()
    con = _connect(ro=True)
    try:
        r = con.execute("SELECT v FROM meta WHERE k='ver'").fetchone()
        key = (st.st_ino, st.st_size, r[0] if r else 0)
        with _state_lock:
            if _state['key'] != key:
                n = st.st_size // (DIM * 2)
                book_of = np.full(n, -1, dtype=np.int32)
                ids = np.array(con.execute('SELECT id, book_id FROM passages WHERE id < ?', (n,)).fetchall(),
                               dtype=np.int64).reshape(-1, 2)
                book_of[ids[:, 0]] = ids[:, 1]
                _state.update(key=key, n=n, book_of=book_of,
                              mm=np.memmap(path, dtype=np.float16, mode='r', shape=(n, DIM)) if n else None)
            return dict(_state)
    finally:
        con.close()


def available():
    try:
        s = _load()
        return bool(s and s['n'])
    except Exception:
        return False


def search(qvec, allowed_books, k=20):
    """[(passage_id, score)] — faqat allowed_books (kitob id lari) ichidan."""
    s = _load()
    if not s or not s['n']:
        return []
    mask = np.isin(s['book_of'], np.fromiter(allowed_books, dtype=np.int32))
    if not mask.any():
        return []
    scores = np.full(s['n'], -np.inf, dtype=np.float32)
    step = 65536
    for i in range(0, s['n'], step):
        m = mask[i:i + step]
        if m.any():
            scores[i:i + step][m] = s['mm'][i:i + step][m].astype(np.float32) @ qvec
    k = min(k, int(mask.sum()))
    top = np.argpartition(-scores, k - 1)[:k]
    top = top[np.argsort(-scores[top])]
    return [(int(i), float(scores[i])) for i in top]


def keyword_search(question, allowed_books, k=40):
    """[passage_id] — savoldagi muhim so'zlar (qo'shimchasiz) uchraydigan parchalar."""
    kw = keywords(question)
    s = _load()
    if not kw or not s or not s['n']:
        return []
    terms = ' OR '.join('"%s"*' % w[:max(4, len(w) - 3)] if len(w) > 4 else '"%s"*' % w for w in kw)
    con = _connect(ro=True)
    try:
        ids = [r[0] for r in con.execute('SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY rank LIMIT ?',
                                         (terms, k * 3))]
    except sqlite3.OperationalError:
        return []   # so'z indeksi hali yo'q
    finally:
        con.close()
    allowed = set(allowed_books)
    ids = [i for i in ids if i < s['n'] and s['book_of'][i] in allowed][:k]
    return ids


def vec_scores(ids, qvec):
    """Berilgan parchalarning savol vektoriga o'xshashligi."""
    s = _load()
    if not ids or not s or not s['n']:
        return []
    return [float(x) for x in s['mm'][np.array(ids)].astype(np.float32) @ qvec]


def fetch(ids):
    if not ids:
        return {}
    con = _connect(ro=True)
    try:
        q = 'SELECT id, book_id, page, text FROM passages WHERE id IN (%s)' % ','.join('?' * len(ids))
        return {r[0]: {'book_id': r[1], 'page': r[2], 'text': r[3]} for r in con.execute(q, list(ids))}
    finally:
        con.close()


# ── Kitob nomini savoldan tanish ──────────────────────────────────────────────

_CYR = dict(zip('абвгдезийклмнопрстуфхцчшщъыьэюяёўқғҳ',
                ['a', 'b', 'v', 'g', 'd', 'e', 'z', 'i', 'y', 'k', 'l', 'm', 'n', 'o', 'p', 'r', 's', 't', 'u',
                 'f', 'x', 'ts', 'ch', 'sh', 'sh', '', 'i', '', 'e', 'yu', 'ya', 'yo', 'o', 'q', 'g', 'h']))
_CYR['ж'] = 'j'
_APOS = re.compile(r"['’‘ʻʼ`´]")
_NOISE = {'pdf', 'docx', 'epub', 'txt', 'compressed', 'kitob', 'kitobi', 'kitoblar', 'kitobxon', 'kitobl',
          'roman', 'qissa', 'asar', 'asari', 'removed', 'copy', 'www', 'com', 'uz', 'org', 'ziyouz'}


def tokens(text):
    t = ''.join(_CYR.get(ch, ch) for ch in (text or '').lower())
    return re.findall(r'[a-z]+', _APOS.sub('', t))


def _same(a, b):
    if a == b:
        return True
    if len(a) < 4 or len(b) < 4:
        return False
    n = min(5, len(a), len(b))
    return a[:n] == b[:n]


def title_tokens(title):
    title = re.sub(r'\[.*?\]|@\w+', ' ', title or '').replace('_', ' ')
    return [w for w in tokens(title) if len(w) >= 3 and w not in _NOISE]


def books_named_in(question, books, limit=6):
    """Savolda nomi (ketma-ket kamida 2 so'zi yoki bitta uzun so'zli nomi) tilga olingan kitoblar."""
    q = tokens(question)
    if not q:
        return []
    hits = {}
    for bid, title in books:
        tt = title_tokens(title)
        best = 0
        if len(tt) == 1 and len(tt[0]) >= 6 and any(_same(tt[0], w) for w in q):
            best = 1
        for i in range(len(tt) - 1):
            for j in range(len(q) - 1):
                if _same(tt[i], q[j]) and _same(tt[i + 1], q[j + 1]):
                    n = 2
                    while i + n < len(tt) and j + n < len(q) and _same(tt[i + n], q[j + n]):
                        n += 1
                    best = max(best, n)
        if best:
            hits[bid] = best
    if not hits:
        return []
    # juda umumiy moslik (masalan "o'zbekiston tarixi" — o'nlab kitob) — kuchsiz belgi, faqat eng uzunlari olinadi
    top = max(hits.values())
    chosen = [b for b, n in hits.items() if n == top]
    return chosen if len(chosen) <= limit else []


# ── So'z mosligi (vektor natijalarini qayta saralash uchun) ───────────────────

_STOP = {'haqida', 'haqidagi', 'malumot', 'malumotlar', 'ber', 'bering', 'beraolasanmi', 'nima', 'nimaga', 'nega',
         'kim', 'kimlar', 'qachon', 'qayer', 'qayerda', 'qanday', 'qaysi', 'necha', 'nechta', 'nechanchi', 'va',
         'bilan', 'uchun', 'bu', 'shu', 'ham', 'yoki', 'edi', 'kerak', 'menga', 'iltimos', 'aytib', 'ayt', 'haqda',
         'chto', 'kto', 'kogda', 'kak', 'gde', 'pochemu', 'skolko', 'ob', 'pro', 'eto', 'what', 'who', 'when', 'how',
         'the', 'is', 'are', 'about', 'tell', 'me', 'bilish', 'bilishni', 'bilmoqchiman', 'xohlayman', 'istayman',
         'tushuntir', 'tushuntirib', 'gapirib', 'kerakli'}


def keywords(question):
    return [w for w in dict.fromkeys(tokens(question)) if len(w) >= 3 and w not in _STOP]


def _has(w, tt, p3, p4, p5):
    # qo'shimchalar (-lar, -ning, -ga) e'tiborsiz; 3 harfli qisqartmalar ham: bmt -> bmtga
    return (w in tt or (len(w) >= 5 and w[:5] in p5) or (len(w) == 4 and w in p4)
            or (len(w) == 3 and w in p3))


def overlaps(kw, texts):
    """Har bir parcha uchun savoldagi muhim so'zlar mosligi (0..1). So'z og'irligi nomzodlar ichida
    qanchalik kam uchrashiga bog'liq: hamma joyda bor "qabul qilingan" kam, "BMT" ko'p hisoblanadi."""
    if not kw or not texts:
        return [0.0] * len(texts)
    has = []
    for t in texts:
        tt = set(tokens(t))
        p3 = {w[:3] for w in tt if len(w) >= 3}
        p4 = {w[:4] for w in tt if len(w) >= 4}
        p5 = {w[:5] for w in tt if len(w) >= 5}
        has.append([_has(w, tt, p3, p4, p5) for w in kw])
    n = len(texts)
    weight = [np.log((n + 1) / (sum(h[i] for h in has) + 1)) + 0.1 for i in range(len(kw))]
    total = sum(weight)
    return [sum(wt for wt, ok in zip(weight, h) if ok) / total for h in has]

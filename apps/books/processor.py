"""
Kitobni qayta ishlash: matn → bo'laklash → embedding → saqlash
"""
import logging
import os
import threading
from django.conf import settings
from django.db import close_old_connections, connection, transaction

# ── Model keshi — bir marta yuklanadi, xotirada saqlanadi ─────
_embed_model_cache = {}
_embed_model_lock  = threading.Lock()   # warmup + bir nechta upload bir vaqtda yuklamasin

# Bir worker ichida bir vaqtda faqat 1 ta kitob qayta ishlanadi (CPU/RAM va SQLite yozuv
# raqobatini kamaytiradi). Qolganlari navbatda kutadi.
_process_sem = threading.BoundedSemaphore(1)


def _get_embed_model(model_name: str):
    m = _embed_model_cache.get(model_name)
    if m is not None:
        return m
    with _embed_model_lock:
        if model_name not in _embed_model_cache:
            from sentence_transformers import SentenceTransformer
            _embed_model_cache[model_name] = SentenceTransformer(model_name)
        return _embed_model_cache[model_name]

logger = logging.getLogger(__name__)


def resume_pending():
    """Ishchi qayta ishga tushganda (gunicorn --max-requests) fon oqimi o'ladi va kitob "navbatda"
    qotib qoladi. Ishga tushishda shunday kitoblar qayta o'qiladi; buni bitta ishchi bajaradi."""
    import fcntl
    from apps.books import index
    from apps.books.models import Book
    index.ROOT.mkdir(parents=True, exist_ok=True)
    f = open(index.ROOT / '.resume.lock', 'w')
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return
    try:
        close_old_connections()
        ids = list(Book.objects.filter(is_processed=False, processing_error='').values_list('id', flat=True))
        if ids:
            logger.info('Navbatda qolgan %s ta kitob qayta o\'qiladi', len(ids))
        for i in ids:
            _run(i)
    finally:
        f.close()


def process_async(book_id: int):
    t = threading.Thread(target=_run, args=(book_id,), daemon=True)
    t.start()


def _run(book_id):
    from apps.books.models import Book
    close_old_connections()
    try:
        with _process_sem:
            book = Book.objects.get(pk=book_id)
            _process(book)
        logger.info(f'Book {book_id} "{book.title}" muvaffaqiyatli qayta ishlandi')
    except Exception as e:
        import traceback
        err = traceback.format_exc()
        logger.error(f'Book {book_id} xatosi:\n{err}')
        try:
            from apps.books.models import Book
            Book.objects.filter(pk=book_id).update(
                processing_error=str(e)[:800],
                is_processed=False,
            )
        except Exception:
            pass
    finally:
        # Fon oqimidagi DB ulanishini yopamiz (aks holda ochiq qolib ketadi)
        connection.close()


def _process(book):
    from apps.books.models import BookChunk

    # 1. Matn ajratish
    pages = _extract(book)
    if not pages:
        raise ValueError('Fayldan matn ajratib bo\'lmadi (fayl bo\'sh yoki format noto\'g\'ri)')

    # 2. Bo'laklash
    chunks = _chunk(pages)
    if not chunks:
        raise ValueError('Bo\'laklash natija bermadi (matn juda qisqa)')

    # 3. Qidiruv indeksiga qo'shish (parchalar + vektorlar — apps/books/index.py)
    from apps.books import index
    try:
        index.add_book(book.id, chunks)
    except Exception as e:
        raise ValueError(f'Indekslash xatosi: {e}')
    embeddings = [None] * len(chunks)   # eski MiniLM vektorlari endi kerak emas

    # 4. Saqlash — bitta tranzaksiyada (qayta ishlash bir vaqtda ikki marta ketsa ham
    # bo'laklar takrorlanmaydi, xato bo'lsa eski bo'laklar saqlanib qoladi)
    objs = [
        BookChunk(
            book=book,
            text=c['text'],
            page=c.get('page'),
            chunk_index=i,
            embedding=e,
        )
        for i, (c, e) in enumerate(zip(chunks, embeddings))
    ]
    with transaction.atomic():
        BookChunk.objects.filter(book=book).delete()
        BookChunk.objects.bulk_create(objs, batch_size=200)

        book.chunk_count = len(objs)
        book.is_processed = True
        book.processing_error = ''
        book.save(update_fields=['chunk_count', 'is_processed', 'processing_error'])


# ── Matn ajratish ─────────────────────────────────────────────────────────────

def _extract(book):
    ext = book.file_type.lower()
    path = book.file.path

    extractors = {
        'pdf':  _pdf,
        'docx': _docx,
        'txt':  _txt,
        'md':   _txt,
        'epub': _epub,
    }
    fn = extractors.get(ext)
    if not fn:
        raise ValueError(f'"{ext}" fayl turi qo\'llab-quvvatlanmaydi')
    return fn(path, book)


def _pdf(path, book):
    try:
        import PyPDF2
    except ImportError:
        raise ValueError('PyPDF2 o\'rnatilmagan: pip install PyPDF2')
    try:
        pages = []
        with open(path, 'rb') as f:
            reader = PyPDF2.PdfReader(f)
            total = len(reader.pages)
            for i, page in enumerate(reader.pages):
                try:
                    text = page.extract_text() or ''
                    if text.strip():
                        pages.append({'text': text, 'page': i + 1})
                except Exception:
                    continue
    except Exception as e:
        # PyPDF2 ocha olmagan (oxiri buzilgan va h.k.) fayllarni poppler ko'pincha o'qiydi
        logger.warning('PyPDF2 xatosi (%s), pdftotext bilan urinamiz', e)
        pages, total = _pdf_poppler(path)
        if total is None:
            raise ValueError(f'PDF o\'qish xatosi: {e}')
    book.page_count = total
    book.save(update_fields=['page_count'])
    # Skanerlangan PDF: matn qatlami yo'q yoki faqat sahifa raqami/suv belgisi kabi qisqa matn bor —
    # bunday sahifalar OCR bilan o'qiladi
    good = {p['page'] for p in pages if len(p['text'].strip()) >= 50}
    if total and len(good) < total * 0.3:
        pages = [p for p in pages if p['page'] in good]
        pages += _ocr_pdf(path, [i for i in range(1, total + 1) if i not in good])
        pages.sort(key=lambda p: p['page'])
    return pages


def _pdf_poppler(path):
    import subprocess
    try:
        out = subprocess.run(['pdftotext', '-enc', 'UTF-8', path, '-'], capture_output=True, timeout=600).stdout
    except Exception:
        return [], None
    parts = out.decode('utf-8', 'replace').split('\f')
    if parts and not parts[-1].strip():
        parts.pop()
    if not parts:
        return [], None
    return [{'text': t, 'page': i + 1} for i, t in enumerate(parts) if t.strip()], len(parts)


# Yozuv (script) bo'yicha tillar — aralash tillar harflarni chalkashtiradi
OCR_LANGS_BY_SCRIPT = {
    'Latin':    'uzb+eng+spa+fra+deu+tur',
    'Cyrillic': 'uzb_cyrl+rus',
    'Arabic':   'ara',
}
OCR_LANGS_DEFAULT = 'uzb_cyrl+uzb+rus+eng'
OCR_DPI     = 200
OCR_WORKERS = 6


def _ocr_pdf(path, page_numbers):
    """Rasm ko'rinishidagi sahifalarni Tesseract bilan o'qiydi"""
    if not page_numbers:
        return []
    try:
        import pytesseract
        from pdf2image import convert_from_path
    except ImportError:
        logger.warning('OCR uchun pytesseract/pdf2image o\'rnatilmagan')
        return []
    from concurrent.futures import ThreadPoolExecutor
    os.environ.setdefault('OMP_THREAD_LIMIT', '1')   # har bir tesseract 1 yadro

    def render(n):
        return convert_from_path(path, dpi=OCR_DPI, first_page=n, last_page=n)[0]

    # Kitob yozuvini bir nechta sahifa bo'yicha ko'pchilik ovozi bilan aniqlaymiz
    from collections import Counter
    votes = Counter()
    step = max(1, len(page_numbers) // 6)
    for n in page_numbers[step // 2::step][:6]:
        try:
            votes[pytesseract.image_to_osd(render(n), output_type=pytesseract.Output.DICT).get('script')] += 1
        except Exception:
            continue
    script = votes.most_common(1)[0][0] if votes else None
    lang = OCR_LANGS_BY_SCRIPT.get(script, OCR_LANGS_DEFAULT)
    logger.info('OCR yozuvi: %s %s -> %s', script, dict(votes), lang)

    def one(n):
        try:
            img = render(n)
            text = pytesseract.image_to_string(img, lang=lang)
            return {'text': text, 'page': n} if text.strip() else None
        except Exception as e:
            logger.warning('OCR xatosi (%s-sahifa): %s', n, e)
            return None

    logger.info('OCR boshlandi: %s sahifa', len(page_numbers))
    with ThreadPoolExecutor(max_workers=OCR_WORKERS) as ex:
        result = [r for r in ex.map(one, page_numbers) if r]
    logger.info('OCR tugadi: %s/%s sahifadan matn olindi', len(result), len(page_numbers))
    return result


def _docx(path, book):
    try:
        from docx import Document
        from docx.oxml.ns import qn
        doc = Document(path)
        paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        # Jadvallarni ham doim qo'shamiz (avval faqat paragraf bo'lmasa olinardi)
        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    if cell.text.strip():
                        paragraphs.append(cell.text.strip())
        # Matn qutilari (text box / shakllar) — taqdimotdan o'tkazilgan DOCX larda butun
        # matn shu yerda bo'ladi. mc:Fallback ichidagi nusxa takror bo'lmasligi uchun o'tkaziladi.
        fallback_tag = '{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback'
        seen = set(paragraphs)
        for txbx in doc.element.body.iter(qn('w:txbxContent')):
            if any(a.tag == fallback_tag for a in txbx.iterancestors()):
                continue
            for p in txbx.iter(qn('w:p')):
                t = ''.join(x.text or '' for x in p.iter(qn('w:t'))).strip()
                if t and t not in seen:
                    seen.add(t)
                    paragraphs.append(t)
        text = '\n'.join(paragraphs)
        return [{'text': text, 'page': None}] if text else []
    except ImportError:
        raise ValueError('python-docx o\'rnatilmagan: pip install python-docx')
    except Exception as e:
        raise ValueError(f'DOCX o\'qish xatosi: {e}')


def _txt(path, book):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
        return [{'text': text, 'page': None}] if text.strip() else []
    except Exception as e:
        raise ValueError(f'Fayl o\'qish xatosi: {e}')


def _epub(path, book):
    try:
        import ebooklib
        from ebooklib import epub
        from bs4 import BeautifulSoup
        bk = epub.read_epub(path)
        pages = []
        for item in bk.get_items_of_type(ebooklib.ITEM_DOCUMENT):
            text = BeautifulSoup(item.get_content(), 'html.parser').get_text()
            if text.strip():
                pages.append({'text': text, 'page': None})
        return pages
    except ImportError:
        raise ValueError('ebooklib yoki beautifulsoup4 o\'rnatilmagan')
    except Exception as e:
        raise ValueError(f'EPUB o\'qish xatosi: {e}')


# ── Bo'laklash ────────────────────────────────────────────────────────────────

def _chunk(pages):
    try:
        from apps.core.models import SiteSettings
        cfg = SiteSettings.get()
        sz, ov = cfg.chunk_size, cfg.chunk_overlap
    except Exception:
        sz  = getattr(settings, 'CHUNK_SIZE',    800)
        ov  = getattr(settings, 'CHUNK_OVERLAP', 150)
    chunks = []
    for p in pages:
        words = p['text'].split()
        if not words:
            continue
        i = 0
        while i < len(words):
            txt = ' '.join(words[i:i + sz])
            if len(txt) > 60:
                chunks.append({'text': txt, 'page': p.get('page')})
            i += max(1, sz - ov)
    return chunks


# ── Embedding ─────────────────────────────────────────────────────────────────

def _embed(texts: list[str]) -> list:
    use_local = getattr(settings, 'USE_LOCAL_EMBEDDINGS', True)
    provider  = getattr(settings, 'LLM_PROVIDER', 'groq').lower()

    # Groq, Anthropic, DeepSeek, Together, OpenRouter, Ollama — embedding bermaydi
    no_embed_providers = {'groq', 'anthropic', 'deepseek', 'together', 'openrouter', 'ollama'}

    if use_local or provider in no_embed_providers:
        return _embed_local(texts)

    # OpenAI embedding
    try:
        from openai import OpenAI
        api_key = getattr(settings, 'OPENAI_API_KEY', '')
        if not api_key or api_key.startswith('sk-...') or api_key == 'sk-':
            raise ValueError('OPENAI_API_KEY sozlanmagan')
        client = OpenAI(api_key=api_key)
        model  = getattr(settings, 'EMBED_MODEL', 'text-embedding-3-small')
        out = []
        for i in range(0, len(texts), 100):
            r = client.embeddings.create(model=model, input=texts[i:i+100])
            out.extend([x.embedding for x in r.data])
        return out
    except Exception as e:
        logger.warning(f'OpenAI embed xatosi, lokal fallbackga o\'tildi: {e}')
        return _embed_local(texts)


def _embed_local(texts: list[str]) -> list:
    """sentence-transformers bilan lokal embedding (keshdan)"""
    try:
        model_name = getattr(settings, 'LOCAL_EMBED_MODEL',
                             'paraphrase-multilingual-MiniLM-L12-v2')
        model = _get_embed_model(model_name)
        return model.encode(texts, show_progress_bar=False, batch_size=32).tolist()
    except ImportError:
        raise ValueError(
            'sentence-transformers o\'rnatilmagan!\n'
            'Hal qilish: pip install sentence-transformers'
        )
    except Exception as e:
        raise ValueError(f'Lokal embedding xatosi: {e}')
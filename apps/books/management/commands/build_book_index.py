import shutil
import time

from django.core.management.base import BaseCommand

from apps.books import index
from apps.books.models import Book, BookChunk


def _chunks(book_id):
    return list(BookChunk.objects.filter(book_id=book_id).order_by('chunk_index').values('text', 'page'))


class Command(BaseCommand):
    help = "Kitob qidiruv indeksini qayta quradi (OCR qayta qilinmaydi — saqlangan bo'laklardan)"

    def add_arguments(self, p):
        p.add_argument('--missing', action='store_true', help="faqat indeksda yo'q kitoblarni qo'shish")

    def handle(self, *a, missing=False, **kw):
        if missing:
            return self._missing()
        new = index.ROOT.with_name('book_index.new')
        shutil.rmtree(new, ignore_errors=True)
        ids = list(Book.objects.filter(is_processed=True).order_by('id').values_list('id', flat=True))
        t, total = time.time(), 0
        for n, bid in enumerate(ids, 1):
            passages = index.split(_chunks(bid))
            if passages:
                index.write(bid, passages, index.embed_passages([s for _, s in passages]), root=new)
                total += len(passages)
            if n % 25 == 0 or n == len(ids):
                self.stdout.write(f'{n}/{len(ids)} kitob, {total} parcha, {time.time() - t:.0f}s', ending='\n')
                self.stdout.flush()
        old = index.ROOT.with_name('book_index.old')
        shutil.rmtree(old, ignore_errors=True)
        if index.ROOT.exists():
            index.ROOT.rename(old)
        new.rename(index.ROOT)
        shutil.rmtree(old, ignore_errors=True)
        self._missing()   # qurish davomida yuklangan kitoblar

    def _missing(self):
        con = index._connect()
        have = {r[0] for r in con.execute('SELECT DISTINCT book_id FROM passages')}
        con.close()
        todo = [b for b in Book.objects.filter(is_processed=True).values_list('id', flat=True) if b not in have]
        for bid in todo:
            index.add_book(bid, _chunks(bid))
        self.stdout.write(f"Indeksga qo'shildi: {len(todo)} kitob")

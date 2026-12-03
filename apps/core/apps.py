from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = 'apps.core'

    def ready(self):
        # Server ishga tushganda DBdan sozlamalarni yuklaymiz
        try:
            from apps.core.settings_loader import load
            load()
        except Exception:
            pass

        # Embedding modelini oldindan yuklaymiz (birinchi so'rov tez bo'lsin)
        import threading
        def warmup():
            try:
                from apps.books import index
                if index.available():
                    index.get_model()
                else:   # yangi indeks hali qurilmagan — eski qidiruv modeli
                    from django.conf import settings
                    from apps.books.processor import _get_embed_model
                    _get_embed_model(getattr(settings, 'LOCAL_EMBED_MODEL',
                                             'paraphrase-multilingual-MiniLM-L12-v2'))
            except Exception:
                pass
            try:
                import sys
                if 'gunicorn' in sys.argv[0]:   # manage.py buyruqlarida emas — ular tez tugaydi
                    from apps.books.processor import resume_pending
                    resume_pending()
            except Exception:
                pass
        threading.Thread(target=warmup, daemon=True).start()
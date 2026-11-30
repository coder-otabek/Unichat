from django.db import models


class FallbackProvider(models.Model):
    """
    Asosiy provayder (SiteSettings) ishlamay qolganda navbat bilan
    sinab ko'riladigan zaxira AI provayderlar. Hammasi OpenAI-mos API.
    """
    name     = models.CharField(max_length=60, verbose_name='Nomi')
    base_url = models.CharField(max_length=200, verbose_name='API manzili')
    api_key  = models.CharField(max_length=300, blank=True, default='',
                 verbose_name='API kalit', help_text="Bo'sh bo'lsa bu provayder o'tkazib yuboriladi")
    model    = models.CharField(max_length=120, verbose_name='Model')
    priority = models.IntegerField(default=10, verbose_name='Navbat',
                 help_text='Kichik raqam — birinchi sinaladi')
    enabled  = models.BooleanField(default=True, verbose_name='Yoqilgan')
    timeout  = models.IntegerField(default=25, verbose_name='Timeout (soniya)')
    signup_url = models.CharField(max_length=200, blank=True, default='',
                 verbose_name='Kalit olish manzili')

    last_ok_at    = models.DateTimeField(null=True, blank=True, verbose_name='Oxirgi muvaffaqiyat')
    last_error_at = models.DateTimeField(null=True, blank=True, verbose_name='Oxirgi xato vaqti')
    last_error    = models.TextField(blank=True, default='', verbose_name='Oxirgi xato')

    class Meta:
        ordering = ['priority', 'id']
        verbose_name        = 'Zaxira AI provayder'
        verbose_name_plural = 'Zaxira AI provayderlar'

    def __str__(self):
        return f'{self.name} / {self.model}'

    @property
    def usable(self):
        return self.enabled and bool(self.api_key)


class LLMIncident(models.Model):
    """Asosiy provayder to'xtagan davr — admin panelda ko'rsatiladi."""
    provider    = models.CharField(max_length=40, verbose_name='Provayder')
    model       = models.CharField(max_length=120, blank=True, default='')
    started_at  = models.DateTimeField(auto_now_add=True, verbose_name='Boshlangan')
    resolved_at = models.DateTimeField(null=True, blank=True, verbose_name='Tiklangan')
    last_error  = models.TextField(blank=True, default='', verbose_name='Xato')
    fail_count     = models.IntegerField(default=0, verbose_name='Xatolar soni')
    fallback_count = models.IntegerField(default=0, verbose_name='Zaxira javoblar')
    lost_count     = models.IntegerField(default=0, verbose_name='Javobsiz qolgan')
    served_by   = models.CharField(max_length=120, blank=True, default='',
                    verbose_name='Oxirgi javob bergan zaxira')

    class Meta:
        ordering = ['-started_at']
        verbose_name        = 'AI uzilish'
        verbose_name_plural = 'AI uzilishlar'

    def __str__(self):
        return f'{self.provider} — {self.started_at:%Y-%m-%d %H:%M}'

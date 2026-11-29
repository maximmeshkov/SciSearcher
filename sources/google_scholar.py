from .browser import website

SPEC = website("google_scholar", "Google Scholar", "Открывает поиск по фразе библиотеки в браузере.",
               template="https://scholar.google.com/scholar?q={query}")

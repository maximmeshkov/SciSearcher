from .browser import website

SPEC = website("sci_hub", "Sci-Hub", "Открывает DOI выбранной статьи на сайте. Адрес можно изменить.",
               template="https://sci-hub.ru/{query}", lookup="doi", customizable=True)

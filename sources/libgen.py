from .browser import website

SPEC = website("libgen", "LibGen", "Открывает форму поиска Library Genesis по ключевой фразе.",
               template="https://libgen.bz/index.php?req={query}")

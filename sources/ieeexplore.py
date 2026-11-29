from .browser import website

SPEC = website("ieeexplore", "IEEE Xplore · в браузере",
               "Открывает поиск в браузере, где действует ваш университетский доступ.",
               template="https://ieeexplore.ieee.org/search/searchresult.jsp?newsearch=true&queryText={query}")

Использование
=============

.. _installation:

Установка
---------

Чтобы использовать библиотеку, установите её с `GitHub <https://github.com/alleexxeeyy/PlayerokAPI>`_:

.. code-block:: console

   (.venv) $ pip install git+https://github.com/alleexxeeyy/PlayerokAPI.git

.. warning::

   Пакет ``playerokapi`` на PyPI — чужая библиотека с тем же именем, не ставьте его вместо этой.

Нужен Python 3.11+. Старая синхронная 1.x:

.. code-block:: console

   (.venv) $ pip install git+https://github.com/alleexxeeyy/PlayerokAPI.git@v1

Вход в аккаунт
--------------

По API-ключу (рекомендуется): выпустите его на `playerok.com/api-keys <https://playerok.com/api-keys>`_ и передайте в ``api_key``.
Куки, User-Agent и привязка к IP не нужны. Если страница не открывается, доступ к API для аккаунта ещё не включён: напишите в поддержку Playerok.

.. code-block:: python

   client = Client(api_key="plk_...")

По кукам — работает до 31 января 2027 года включительно, потом Playerok отключит этот способ:

.. code-block:: python

   client = Client(cookies="token=...; __ddg1_=...", user_agent="Mozilla/5.0 ...")

Если переданы и ключ, и куки, работает ключ. Старый ``Account`` тоже принимает ``api_key``.

По ключу WebSocket Playerok подключается, но события может не присылать (проверено 23.12.2026). Поэтому ``Dispatcher`` и ``client.listen()`` раз в 5 секунд сами проверяют чаты, и сообщения приходят с задержкой до 5–10 секунд.

Готово! Теперь вы можете пользоваться библиотекой.
Посетите раздел :doc:`examples`, чтобы приступить к работе
# -*- coding: utf-8 -*-
"""`python -m kb.web` — то же, что `python -m kb.web.server`."""
from .server import main

raise SystemExit(main())

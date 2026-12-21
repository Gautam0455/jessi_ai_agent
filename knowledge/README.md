# Trading Knowledge Folder

Put only your own, legal, or free educational material here (for example: Zerodha Varsity notes, NSE Academy modules, SEBI investor education PDFs, or your own notes).

Supported formats:
- `.pdf`
- `.txt`
- `.md`

To ingest/re-index everything into ChromaDB collection `trading_kb` (chunk size `900`, overlap `150`, embedding `intfloat/multilingual-e5-small`):

```powershell
venv\Scripts\python.exe -m server.trading.kb
```

Re-running is safe and updates changed files automatically.
